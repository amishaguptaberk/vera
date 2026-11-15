"""Case-scoped retrieval over extracted document passages, and the tools specialists use.

Ranking: Postgres full-text search (tsvector, English stemming, GIN index) for keyword matches
and pgvector cosine distance (`<=>`, HNSW index) over passage embeddings for wording that
differs from the query; the two rankings are fused by reciprocal rank (RRF). Both run in one
SQL query, scoped to the case.

The default embedder is WordLlama l2_supercat (256 dimensions): static token embeddings
distilled from an LLM, average-pooled. Its weights ship inside the `wordllama` wheel, so it runs
on CPU in milliseconds with no network and no provider key, and the same model serves CI,
replay and production. VERA_EMBEDDER=hash selects the hashing embedder kept as the measured
lexical comparison in evals/rag_eval.py. A hosted embedding model can implement `Embedder`.

Every result carries its provenance: case, evidence record and version, attachment, page,
passage, content hash and the text. Only passages of a record's CURRENT version are returned:
a superseded document version is not current evidence.

Retrieved text is untrusted data. Nothing here interprets it as instructions, and nothing
derived from it reaches the Policy Controller except through findings that the grounding
validator accepted and that can only block (an open conflict), never authorize.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from vera_api.models_evidence import (
    Attachment,
    DocumentExtraction,
    DocumentPassage,
    EvidenceRecord,
    EvidenceVersion,
)

# ---- embeddings -------------------------------------------------------------------------------

_WORD = re.compile(r"[a-z0-9]+(?:[.,][0-9]+)*")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "what",
        "when",
        "which",
        "who",
        "with",
        "you",
        "your",
        "me",
        "my",
        "we",
        "our",
        "any",
    ]
)


class Embedder(Protocol):
    name: str
    dim: int
    min_similarity: float

    def embed(self, text: str) -> list[float]: ...


class HashingEmbedder:
    """Deterministic feature-hashing embedding: words plus character 4-grams of each word (so
    'delivered' and 'delivery' share features). Not a learned semantic model; it recovers
    morphology and partial-word overlap that exact keyword matching misses."""

    name = "hash-ngram-v1"
    dim = 256
    min_similarity = 0.25  # below this a cosine is noise for this embedder

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for feat, weight in _features(text):
            h = hashlib.blake2b(feat.encode(), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "big") % self.dim
            vec[idx] += weight if h[4] & 1 else -weight
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [round(v / norm, 6) for v in vec]


def _features(text: str) -> Iterable[tuple[str, float]]:
    for w in _WORD.findall(text.lower()):
        if w in _STOP:
            continue
        yield f"w:{w}", 1.0
        if len(w) >= 4:
            padded = f"<{w}>"
            for i in range(len(padded) - 3):
                yield f"g:{padded[i : i + 4]}", 0.5


class WordLlamaEmbedder:
    """WordLlama l2_supercat, 256 dimensions, loaded from the files bundled in the wheel
    (downloads disabled: a missing file is an error, never a silent network fetch)."""

    name = "wordllama-l2-supercat-256"
    dim = 256
    # Unrelated text scores around 0 to 0.1 with this model; paraphrases from about 0.25.
    min_similarity = 0.2

    def __init__(self) -> None:
        from pathlib import Path

        import wordllama

        self._model = wordllama.WordLlama.load(
            dim=self.dim, cache_dir=Path(wordllama.__file__).parent, disable_download=True
        )

    def embed(self, text: str) -> list[float]:
        vec = self._model.embed([text], norm=True)[0]
        return [round(float(v), 6) for v in vec]


EMBEDDERS: dict[str, type[HashingEmbedder] | type[WordLlamaEmbedder]] = {
    "wordllama": WordLlamaEmbedder,
    "hash": HashingEmbedder,
}
_LOADED: dict[str, Embedder] = {}


def embedder_named(key: str) -> Embedder:
    if key not in EMBEDDERS:
        raise ValueError(f"unknown embedder {key!r}; expected one of {sorted(EMBEDDERS)}")
    if key not in _LOADED:
        _LOADED[key] = EMBEDDERS[key]()
    return _LOADED[key]


def default_embedder() -> Embedder:
    """The embedder new passages are indexed with and queries are embedded with."""
    import os

    return embedder_named(os.environ.get("VERA_EMBEDDER", "wordllama"))


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


# ---- search -----------------------------------------------------------------------------------

RRF_K = 60
# A passage with no keyword match counts as a semantic hit only at or above the embedder's
# min_similarity (cosine of normalized vectors).
MAX_LIMIT = 8

Mode = Literal["hybrid", "keyword"]


@dataclass(frozen=True)
class Passage:
    passage_id: str
    case_id: str
    record_id: str
    version: int
    attachment_id: int
    document_type: str | None
    file_name: str
    page: int
    passage_index: int
    content_hash: str
    text: str
    method: str
    score: float = 0.0
    keyword_rank: int | None = None
    semantic_rank: int | None = None
    matched_terms: tuple[str, ...] = ()

    def provenance(self) -> dict[str, Any]:
        return {
            "passage_id": self.passage_id,
            "case_id": self.case_id,
            "record_id": self.record_id,
            "version": self.version,
            "attachment_id": self.attachment_id,
            "document_type": self.document_type,
            "file_name": self.file_name,
            "page": self.page,
            "passage_index": self.passage_index,
            "content_hash": self.content_hash,
            "extraction_method": self.method,
        }


@dataclass
class SearchResult:
    status: Literal["ok", "weak_match", "insufficient_evidence", "no_documents"]
    passages: list[Passage]
    searched_documents: int
    reason: str = ""
    latency_ms: float = 0.0


def _current_versions(session: Session, case_id: str) -> Any:
    return (
        select(EvidenceVersion.record_id, func.max(EvidenceVersion.version).label("v"))
        .join(EvidenceRecord, EvidenceRecord.id == EvidenceVersion.record_id)
        .where(EvidenceRecord.case_id == case_id)
        .group_by(EvidenceVersion.record_id)
        .subquery()
    )


def _query_terms(query: str) -> list[str]:
    seen: list[str] = []
    for w in _WORD.findall(query.lower()):
        if len(w) > 1 and w not in _STOP and w not in seen:
            seen.append(w)
    return seen[:16]


def search(
    session: Session,
    case_id: str,
    query: str,
    *,
    limit: int = 5,
    record_ids: Iterable[str] | None = None,
    document_types: Iterable[str] | None = None,
    mode: Mode = "hybrid",
    embedder: Embedder | None = None,
) -> SearchResult:
    """Passages of the case's current document versions that answer `query`, best first.

    The case id comes from the caller's binding (the specialist's case), never from a model
    argument; record_ids and document_types only narrow within the case."""
    started = time.perf_counter()
    limit = max(1, min(int(limit), MAX_LIMIT))
    emb = embedder or default_embedder()
    qvec = emb.embed(query)
    current = _current_versions(session, case_id)
    terms = _query_terms(query)
    tsq = func.websearch_to_tsquery("english", " or ".join(terms) if terms else "")
    stmt = (
        select(
            DocumentPassage,
            Attachment.document_type,
            Attachment.file_name,
            func.ts_rank_cd(DocumentPassage.tsv, tsq).label("kw"),
            DocumentPassage.tsv.op("@@")(tsq).label("matched"),
            (1 - DocumentPassage.embedding.cosine_distance(qvec)).label("sim"),
            (DocumentPassage.embedder == emb.name).label("same_embedder"),
            *(
                DocumentPassage.tsv.op("@@")(func.plainto_tsquery("english", t)).label(f"t{i}")
                for i, t in enumerate(terms)
            ),
        )
        .join(Attachment, Attachment.id == DocumentPassage.attachment_id)
        .join(
            current,
            (current.c.record_id == DocumentPassage.record_id)
            & (current.c.v == DocumentPassage.record_version),
        )
        .where(DocumentPassage.case_id == case_id)
    )
    if record_ids is not None:
        stmt = stmt.where(DocumentPassage.record_id.in_(list(record_ids)))
    if document_types is not None:
        stmt = stmt.where(Attachment.document_type.in_(list(document_types)))
    rows = session.execute(stmt).all()
    documents = len({r[0].record_id for r in rows})
    if not rows:
        return SearchResult(
            "no_documents",
            [],
            0,
            "No extracted documents match these filters.",
            _ms(started),
        )
    scored = []
    hits: dict[str, tuple[str, ...]] = {}
    for row in rows:
        p, dtype, fname, kw, matched, sim, same = row[:7]
        hits[p.id] = tuple(t for t, hit in zip(terms, row[7:], strict=True) if hit)
        # a vector written by another embedder lives in a different space: no semantic score
        sem = float(sim) if same and sim is not None else 0.0
        scored.append((p, dtype, fname, float(kw or 0.0), bool(matched), sem))
    kw_order = sorted((s for s in scored if s[4]), key=lambda s: (-s[3], s[0].id))
    sem_order = sorted(
        (s for s in scored if s[5] >= emb.min_similarity), key=lambda s: (-s[5], s[0].id)
    )
    kw_rank = {s[0].id: i + 1 for i, s in enumerate(kw_order)}
    sem_rank = {s[0].id: i + 1 for i, s in enumerate(sem_order)}
    out: list[Passage] = []
    for p, dtype, fname, kw, _matched, _sem in scored:
        kr, sr = kw_rank.get(p.id), sem_rank.get(p.id)
        if mode == "keyword":
            if kr is None:
                continue
            score = kw
        else:
            if kr is None and sr is None:
                continue
            score = (1 / (RRF_K + kr) if kr else 0.0) + (1 / (RRF_K + sr) if sr else 0.0)
        out.append(_passage(p, dtype, fname, round(score, 6), kr, sr, hits.get(p.id, ())))
    out.sort(key=lambda x: (-x.score, x.passage_id))
    if not out:
        return SearchResult(
            "insufficient_evidence",
            [],
            documents,
            "No passage in the case's documents matches this question.",
            _ms(started),
        )
    # A passage "answers" only if it shares at least half of the question's content words.
    # Below that the hits are returned (the model may still read them) but flagged, so a
    # question nothing in the case answers is not presented as answered.
    need = max(1, -(-len(terms) // 2))
    if not any(len(x.matched_terms) >= need for x in out):
        return SearchResult(
            "weak_match",
            out[:limit],
            documents,
            "These passages share only some words with the question. Treat the question as "
            "unanswered unless one of them actually answers it.",
            _ms(started),
        )
    return SearchResult("ok", out[:limit], documents, "", _ms(started))


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 3)


def _passage(
    p: DocumentPassage,
    dtype: str | None,
    fname: str,
    score: float = 0.0,
    kr: int | None = None,
    sr: int | None = None,
    terms: tuple[str, ...] = (),
) -> Passage:
    return Passage(
        passage_id=p.id,
        case_id=p.case_id,
        record_id=p.record_id,
        version=p.record_version,
        attachment_id=p.attachment_id,
        document_type=dtype,
        file_name=fname,
        page=p.page,
        passage_index=p.passage_index,
        content_hash=p.content_hash,
        text=p.text,
        method=p.method,
        score=score,
        keyword_rank=kr,
        semantic_rank=sr,
        matched_terms=terms,
    )


def get_passage(session: Session, case_id: str, passage_id: str) -> tuple[Passage, bool] | None:
    """(passage, is_current) for a passage of THIS case, or None (also for another case's id)."""
    row = session.execute(
        select(DocumentPassage, Attachment.document_type, Attachment.file_name)
        .join(Attachment, Attachment.id == DocumentPassage.attachment_id)
        .where(DocumentPassage.id == passage_id, DocumentPassage.case_id == case_id)
    ).first()
    if row is None:
        return None
    p, dtype, fname = row
    latest = session.scalar(
        select(func.max(EvidenceVersion.version)).where(EvidenceVersion.record_id == p.record_id)
    )
    return _passage(p, dtype, fname), p.record_version == latest


# ---- document facts and conflict hints (deterministic, never decisive) ------------------------

# Facts are read line by line ([ \t], never across a line break), so "card ending 4418" followed
# by an "Item:" line is not read as 4418 items.
_QTY = re.compile(
    r"\b(?:qty|quantity|units?[ \t]+shipped|units?[ \t]+delivered)[ \t]*[:=]?[ \t]*(\d{1,4})\b"
    r"|\b(\d{1,4})[ \t]+(?:units?|pumps?|items?)\b"
    r"|\border(?:ed)?[ \t]+of[ \t]+(\d{1,4})\b",
    re.IGNORECASE,
)
_AMOUNT = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?)")
_TOTAL = re.compile(r"\b(?:total|charged|amount|for)\b", re.IGNORECASE)


def document_facts(text_: str) -> dict[str, list[int]]:
    """Quantities and charge-level amounts (in cents) stated in a passage."""
    qty: list[int] = []
    amounts: list[int] = []
    for line in text_.splitlines():
        qty += [int(next(g for g in m.groups() if g)) for m in _QTY.finditer(line)]
        if _TOTAL.search(line):
            amounts += [round(float(a.replace(",", "")) * 100) for a in _AMOUNT.findall(line)]
    return {"quantity": sorted(set(qty)), "amount_cents": sorted(set(amounts))}


# (fact, record kind, field)
_COMPARE = (
    ("quantity", "purchase_order", "approved_quantity"),
    ("quantity", "delivery_record", "received_quantity"),
    ("amount_cents", "charge", "amount_cents"),
    ("amount_cents", "purchase_order", "approved_amount_cents"),
)


def fact_hints(session: Session, case_id: str, passages: list[Passage]) -> list[dict[str, Any]]:
    """Where a retrieved passage states a quantity or amount, compare it with the case's typed
    records. A hint is data for the specialist (agrees or differs); it decides nothing."""
    current = _current_versions(session, case_id)
    rows = session.execute(
        select(
            EvidenceRecord.id, EvidenceRecord.kind, EvidenceVersion.version, EvidenceVersion.fields
        )
        .join(EvidenceVersion, EvidenceVersion.record_id == EvidenceRecord.id)
        .join(
            current,
            (current.c.record_id == EvidenceVersion.record_id)
            & (current.c.v == EvidenceVersion.version),
        )
        .where(EvidenceRecord.case_id == case_id)
    ).all()
    by_kind: dict[str, list[tuple[str, int, dict[str, Any]]]] = {}
    for rid, kind, ver, fields in rows:
        by_kind.setdefault(kind, []).append((rid, ver, dict(fields)))
    hints: list[dict[str, Any]] = []
    for p in passages:
        facts = document_facts(p.text)
        for fact, kind, fld in _COMPARE:
            for value in facts[fact]:
                for rid, ver, fields in by_kind.get(kind, []):
                    if fld not in fields:
                        continue
                    hints.append(
                        {
                            "fact": fact,
                            "document_value": value,
                            "passage_id": p.passage_id,
                            "record_id": rid,
                            "record_version": ver,
                            "field": fld,
                            "record_value": fields[fld],
                            "agrees": fields[fld] == value,
                        }
                    )
    return hints


# ---- the specialist tools ---------------------------------------------------------------------

TOOL_NAMES = frozenset({"search_case_documents", "read_document_passage", "get_document_metadata"})
PASSAGE_PREFIX = "passage:"


@dataclass
class Budget:
    """Bounds on one specialist step's retrieval: calls, returned characters, wall time."""

    max_calls: int = 8
    max_chars: int = 12_000
    max_seconds: float = 10.0
    calls: int = 0
    chars: int = 0
    seconds: float = 0.0

    def exhausted(self) -> str | None:
        if self.calls >= self.max_calls:
            return f"retrieval call limit ({self.max_calls}) reached"
        if self.chars >= self.max_chars:
            return f"retrieved text limit ({self.max_chars} characters) reached"
        if self.seconds >= self.max_seconds:
            return f"retrieval time limit ({self.max_seconds:.0f}s) reached"
        return None


PASSAGE_CHARS = 600  # longest passage text handed to the model in one result


@dataclass
class DocumentTools:
    """The document tools of one specialist step, bound to one case and one scope of records.

    `retrieved` holds every passage the specialist was shown (search results and reads); a
    citation of any other passage is rejected by the grounding validator."""

    session: Session
    case_id: str
    record_ids: frozenset[str]
    budget: Budget = field(default_factory=Budget)
    retrieved: dict[str, str] = field(default_factory=dict)  # passage_id -> content_hash
    log: list[dict[str, Any]] = field(default_factory=list)

    def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        reason = self.budget.exhausted()
        if reason is not None:
            self.log.append({"tool": tool, "outcome": "budget_exhausted"})
            return {"error": "budget_exhausted", "message": reason}
        started = time.perf_counter()
        self.budget.calls += 1
        try:
            if tool == "search_case_documents":
                out = self._search(args)
            elif tool == "read_document_passage":
                out = self._read(args)
            else:
                out = self._metadata(args)
        finally:
            self.budget.seconds += time.perf_counter() - started
        return out

    def _scope(self, record_id: Any) -> str | None:
        rid = str(record_id) if record_id is not None else None
        if rid is not None and rid not in self.record_ids:
            return None
        return rid

    def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()[:500]
        if not query:
            return {"error": "query_required"}
        rid = args.get("record_id")
        if rid is not None and self._scope(rid) is None:
            return {"error": "not_found"}
        types = [str(args["document_type"])] if args.get("document_type") else None
        res = search(
            self.session,
            self.case_id,
            query,
            limit=int(args.get("limit") or 5),
            record_ids=[str(rid)] if rid else sorted(self.record_ids),
            document_types=types,
        )
        results = []
        for p in res.passages:
            snippet = p.text[:PASSAGE_CHARS]
            self.retrieved[p.passage_id] = p.content_hash
            self.budget.chars += len(snippet)
            results.append(
                {
                    **p.provenance(),
                    "score": p.score,
                    "matched_terms": list(p.matched_terms),
                    "text": snippet,
                }
            )
        self.log.append(
            {
                "tool": "search_case_documents",
                "outcome": res.status,
                "results": len(results),
                "latency_ms": res.latency_ms,
            }
        )
        out: dict[str, Any] = {
            "status": res.status,
            "results": results,
            "documents_searched": res.searched_documents,
            "score_meaning": "reciprocal-rank fusion of keyword and embedding rankings; "
            "higher ranks first; not a probability",
        }
        if res.reason:
            out["message"] = res.reason
        if res.passages:
            out["fact_hints"] = fact_hints(self.session, self.case_id, res.passages)
        return out

    def _read(self, args: dict[str, Any]) -> dict[str, Any]:
        pid = str(args.get("passage_id") or "")
        found = get_passage(self.session, self.case_id, pid)
        if found is None or found[0].record_id not in self.record_ids:
            self.log.append({"tool": "read_document_passage", "outcome": "not_found"})
            return {"error": "not_found"}
        p, current = found
        self.retrieved[p.passage_id] = p.content_hash
        self.budget.chars += len(p.text[: PASSAGE_CHARS * 2])
        self.log.append({"tool": "read_document_passage", "outcome": "ok"})
        return {**p.provenance(), "current_version": current, "text": p.text[: PASSAGE_CHARS * 2]}

    def _metadata(self, args: dict[str, Any]) -> dict[str, Any]:
        rid = self._scope(args.get("record_id"))
        if rid is None:
            self.log.append({"tool": "get_document_metadata", "outcome": "not_found"})
            return {"error": "not_found"}
        self.log.append({"tool": "get_document_metadata", "outcome": "ok"})
        return document_metadata(self.session, self.case_id, rid) or {"error": "not_found"}

    def resolve(self, record_id: str, field_: str) -> tuple[Any, int]:
        """read_field for a passage citation: (content_hash, version) of a passage that THIS
        step retrieved, of THIS case and record. Anything else is not citable."""
        pid = field_.removeprefix(PASSAGE_PREFIX).split("@", 1)[0]
        if pid not in self.retrieved:
            raise LookupError(f"passage {pid} was not retrieved in this step")
        found = get_passage(self.session, self.case_id, pid)
        if found is None or found[0].record_id != record_id:
            raise LookupError(f"passage {pid} is not part of {record_id}")
        p, current = found
        if not current:
            raise LookupError(f"passage {pid} belongs to a superseded version of {record_id}")
        return p.content_hash, p.version


def document_metadata(session: Session, case_id: str, record_id: str) -> dict[str, Any] | None:
    row = session.execute(
        select(EvidenceRecord, EvidenceVersion)
        .join(EvidenceVersion, EvidenceVersion.record_id == EvidenceRecord.id)
        .where(EvidenceRecord.id == record_id, EvidenceRecord.case_id == case_id)
        .order_by(EvidenceVersion.version.desc())
    ).first()
    if row is None:
        return None
    rec, ver = row
    att = session.scalars(
        select(Attachment).where(Attachment.record_id == rec.id, Attachment.version == ver.version)
    ).first()
    ext = None
    if att is not None:
        ext = session.scalars(
            select(DocumentExtraction)
            .where(DocumentExtraction.attachment_id == att.id)
            .order_by(DocumentExtraction.id.desc())
        ).first()
    return {
        "record_id": rec.id,
        "version": ver.version,
        "kind": rec.kind,
        "status": rec.status,
        "file_name": att.file_name if att else None,
        "content_type": att.content_type if att else None,
        "document_type": att.document_type if att else None,
        "stored": bool(att and att.storage_key),
        "extraction": None
        if ext is None
        else {
            "status": ext.status,
            "method": ext.method,
            "page_count": ext.page_count,
            "passage_count": ext.passage_count,
            "error": ext.error,
            "parser_version": ext.parser_version,
        },
    }


def passages_count(session: Session, case_id: str) -> int:
    return int(
        session.scalar(
            text("select count(*) from document_passages where case_id=:c"), {"c": case_id}
        )
        or 0
    )
