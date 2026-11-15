"""Retrieval evaluation on a deterministic synthetic document set.

    uv run python -m evals.rag_eval      # writes artifacts/rag-eval.json and artifacts/rag-eval.md

Ten synthetic documents (the three CHG-1042 cardholder documents plus seven that share their
vocabulary: another merchant's freight invoice, a warranty card, a hotel folio, a return form, a
copy of the purchase order, a dock log and a card statement) go through the real pipeline:
validated upload, storage, extraction (PDF text and replayed OCR) and indexing. Then 24 queries
run through the real case-scoped search, once with hybrid ranking (keyword + embedding, the
product default) and once keyword-only (the baseline).

Metrics (per mode):
- Recall@k: share of the 18 answerable queries with a gold passage in the top k.
- MRR: mean reciprocal rank of the first gold passage (0 when absent).
- Answer support@3: share of answerable queries whose top 3 contain the gold fact text itself.
- Citation correctness: share of returned passages whose provenance checks out against the
  database (case, record, current version, attachment, page, content hash = sha256(text)).
- Abstention: search reports "ok" only when some passage shares at least half of the question's
  content words; otherwise "weak_match" (hits returned but flagged) or "insufficient_evidence"
  (no hits). Reported: unanswerable queries NOT reported "ok" (higher is better), and
  answerable queries wrongly not reported "ok" (lower is better).
Latency (p50/p95) is measured on this machine and varies by environment.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evals import harness, rag_fixtures
from evals import synthetic_docs as d

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "artifacts"
CASE = "CHG-1042"

DISTRACTORS: list[tuple[str, str, list[list[str]]]] = [
    (
        "EVAL-04",
        "correspondence",
        [
            [
                "BRIGHTLINE LOGISTICS - FREIGHT INVOICE BL-2207",
                "Shipper: Kessler Supply. Consignee: Halden Corp",
                "Pallets delivered: 4 on Oct 29, 2026",
                "Freight total: $1,180.00",
            ]
        ],
    ),
    (
        "EVAL-05",
        "correspondence",
        [
            [
                "WARRANTY REGISTRATION - CT-40 TRANSFER PUMP",
                "Serial number: CT40-88213",
                "Warranty period: 12 months parts and labor from registration",
            ]
        ],
    ),
    (
        "EVAL-06",
        "receipt",
        [
            [
                "HALCYON TRAVEL - HOTEL FOLIO",
                "Guest: Priya Shah. Stay: Nov 3 to Nov 5, 2026",
                "Room and tax total charged: $412.18",
            ]
        ],
    ),
    (
        "EVAL-07",
        "correspondence",
        [
            [
                "NORTHSTAR EQUIPMENT - RETURN AUTHORIZATION",
                "RMA number: RMA-889",
                "Return requested for 1 unit of CT-40; refund pending inspection",
            ]
        ],
    ),
    (
        "EVAL-08",
        "correspondence",
        [
            [
                "HALDEN CORP PURCHASE ORDER PO-219 (copy)",
                "Vendor: Northstar Equipment",
                "Approved quantity: 1 centrifugal transfer pump",
                "Approved amount: $2,400.00",
            ]
        ],
    ),
    (
        "EVAL-09",
        "shipping_confirmation",
        [
            [
                "DOCK 3 RECEIVING LOG - NOV 8, 2026",
                "2 crates received from Bay Freight, signed by R. Alvarez",
            ]
        ],
    ),
    (
        "EVAL-10",
        "correspondence",
        [
            [
                "CORPORATE CARD STATEMENT EXCERPT - CARD ENDING 4418",
                "NORTHSTAR EQUIPMENT  posted Nov 8, 2026  2,840.00",
            ]
        ],
    ),
]

# (query, gold record ids, gold fact text that must appear in a returned passage)
ANSWERABLE: list[tuple[str, set[str], str]] = [
    (
        "Was the order delivered to the cardholder?",
        {"DOC-2201-2", "DOC-2201-1", "EVAL-09"},
        "Nov 8",
    ),
    ("Who signed for the delivery?", {"DOC-2201-2", "EVAL-09"}, "R. Alvarez"),
    ("How many pumps were shipped?", {"DOC-2201-2", "DOC-2201-1"}, "2"),
    ("What was the total amount charged for the pumps?", {"DOC-2201-0"}, "$2,840.00"),
    ("unit price of the transfer pump", {"DOC-2201-0"}, "$1,420.00"),
    ("tracking number for the shipment", {"DOC-2201-2"}, "BF-3391-0042"),
    ("which carrier shipped the order", {"DOC-2201-2", "EVAL-09"}, "Bay Freight"),
    ("return policy for the equipment", {"DOC-2201-0"}, "30 days"),
    ("how long is the warranty", {"EVAL-05"}, "12 months"),
    ("serial number of the pump", {"EVAL-05"}, "CT40-88213"),
    ("cost of the hotel stay", {"EVAL-06"}, "$412.18"),
    ("approved quantity on the purchase order", {"EVAL-08"}, "Approved quantity: 1"),
    ("did the merchant confirm the order by email", {"DOC-2201-1"}, "confirming your order"),
    ("RMA number for the return", {"EVAL-07"}, "RMA-889"),
    ("when did the charge post to the card", {"EVAL-10"}, "posted Nov 8"),
    ("crates received at the loading dock", {"EVAL-09"}, "2 crates"),
    ("delivery signature confirmation", {"DOC-2201-2", "EVAL-09"}, "signed"),
    ("count of units shipped", {"DOC-2201-2", "DOC-2201-1"}, "2"),
]
# Vocabulary-gap subset: one rewording of each ANSWERABLE question (same order, gold and fact)
# that shares no content-word stem with any passage of its gold documents. The rule is
# enforced by _check_paraphrases (Postgres full-text matching on the gold passages), so keyword
# search can only reach the gold through other documents: it measures what the embedder adds
# where keywords cannot help, and the keyword baseline is near zero by construction. Written
# once, before any embedder was scored on it.
PARAPHRASED: list[str] = [
    "Did the package arrive at its destination?",
    "Which person accepted the parcel?",
    "What quantity of items went out?",
    "How much did the purchase cost altogether?",
    "What does a single one cost individually?",
    "What code lets me follow the parcel in transit?",
    "Which logistics company handled transport?",
    "Can I send the goods back, and in what window?",
    "How long is coverage against defects?",
    "What is the device's unique identifier?",
    "How much was the lodging bill?",
    "How many did procurement authorize?",
    "Did the seller send a written acknowledgement of the purchase?",
    "What code was issued for sending the goods back?",
    "On what date did the transaction show up on the account?",
    "How many boxes arrived at the warehouse?",
    "Is there proof someone accepted the parcel in person?",
    "How many items went out to the buyer?",
]
UNANSWERABLE = [
    "mortgage escrow balance",
    "cardholder's date of birth",
    "airline baggage fee",
    "employee social security number",
    "interest rate on the loan",
    "restaurant tip amount",
]


def _ingest(w: harness.World) -> dict[str, Any]:
    """All ten documents through the real upload, storage, extraction and indexing path."""
    from vera_api import documents
    from vera_api.auth import Actor
    from vera_domain import comms as dom
    from vera_domain.enums import Role

    w.reset()
    now = datetime(2026, 11, 10, 17, 30, tzinfo=UTC)
    files = [(rid, n, c, t, f()) for rid, n, c, t, f in rag_fixtures.DOCUMENTS]
    for rid, dtype, pages in DISTRACTORS:
        files.append((rid, f"{rid.lower()}.pdf", "application/pdf", dtype, d.pdf(pages)))
    actor = Actor("usr-priya-shah", "Priya Shah", Role.CARDHOLDER, frozenset({Role.CARDHOLDER}))
    with w.factory() as s:
        case = s.get(documents.Case, CASE)
        assert case is not None
        for rid, name, ctype, dtype, data in files:
            att = dom.ResponseAttachment.model_validate(
                rag_fixtures.attachment(name, ctype, data, dtype)
            )
            documents.record_upload(s, case, actor, att, rid, "MSG-EVAL", now)
        s.commit()
    w.drain()
    rows = w.q(
        "select record_id, status, extraction_ms, indexing_ms, passage_count "
        "from document_extractions order by record_id"
    )
    return {
        "documents": len(files),
        "extractions": [
            {
                "record_id": r[0],
                "status": r[1],
                "extraction_ms": r[2],
                "indexing_ms": r[3],
                "passages": r[4],
            }
            for r in rows
        ],
    }


def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    i = min(len(xs) - 1, max(0, round(p / 100 * (len(xs) - 1))))
    return round(xs[i], 3)


def _citation_ok(w: harness.World, p: Any) -> bool:
    row = w.q(
        "select p.case_id, p.record_id, p.record_version, p.attachment_id, p.page, "
        "p.text, p.content_hash, (select max(version) from evidence_versions v "
        "where v.record_id=p.record_id) from document_passages p where p.id=:i",
        i=p.passage_id,
    )
    if not row:
        return False
    case_id, rid, ver, att, page, txt, h, latest = row[0]
    return (
        case_id == CASE == p.case_id
        and rid == p.record_id
        and ver == p.version == latest
        and att == p.attachment_id
        and page == p.page
        and txt == p.text
        and h == p.content_hash == hashlib.sha256(txt.encode()).hexdigest()
    )


# (report key, search mode, embedder the corpus is indexed and queried with)
CONFIGS = (
    ("hybrid", "hybrid", "wordllama"),  # the product default
    ("hybrid_hash", "hybrid", "hash"),  # same fusion with the lexical hashing embedder
    ("keyword", "keyword", "wordllama"),  # full-text only (the embedder is unused)
)
LABELS = {
    "hybrid": "Hybrid, WordLlama (product)",
    "hybrid_hash": "Hybrid, hashing embedder",
    "keyword": "Keyword only (baseline)",
}


def evaluate(w: harness.World) -> dict[str, Any]:
    import os

    previous = os.environ.get("VERA_EMBEDDER")
    modes: dict[str, Any] = {}
    ingest: dict[str, Any] = {}
    try:
        for embedder in ("wordllama", "hash"):
            # each embedder indexes the corpus itself, through the real pipeline
            os.environ["VERA_EMBEDDER"] = embedder
            run = _ingest(w)
            if embedder == "wordllama":
                ingest = run
                bad = _check_paraphrases(w)
                if bad:
                    raise AssertionError(f"rewordings share words with their gold: {bad}")
            for key, mode, emb in CONFIGS:
                if emb == embedder:
                    modes[key] = _measure(w, mode)
    finally:
        if previous is None:
            os.environ.pop("VERA_EMBEDDER", None)
        else:
            os.environ["VERA_EMBEDDER"] = previous
    return _report(ingest, {k: modes[k] for k, _, _ in CONFIGS})


def _measure(w: harness.World, mode: str) -> dict[str, Any]:
    from vera_api import retrieval

    hits = {1: 0, 3: 0, 5: 0}
    rr, support, cites, cites_ok, lat = 0.0, 0, 0, 0, []
    false_insufficient, rows = 0, []
    with w.factory() as s:
        for query, gold, fact in ANSWERABLE:
            t = time.perf_counter()
            res = retrieval.search(s, CASE, query, limit=5, mode=mode)  # type: ignore[arg-type]
            lat.append((time.perf_counter() - t) * 1000)
            ranked = [p.record_id for p in res.passages]
            first = next((i + 1 for i, r in enumerate(ranked) if r in gold), None)
            for k in hits:
                hits[k] += first is not None and first <= k
            rr += 1 / first if first else 0.0
            support += any(p.record_id in gold and fact in p.text for p in res.passages[:3])
            false_insufficient += res.status != "ok"
            for p in res.passages:
                cites += 1
                cites_ok += _citation_ok(w, p)
            rows.append(
                {
                    "query": query,
                    "status": res.status,
                    "first_gold_rank": first,
                    "top3": ranked[:3],
                }
            )
        insufficient, abstained = 0, 0
        for query in UNANSWERABLE:
            t = time.perf_counter()
            res = retrieval.search(s, CASE, query, limit=5, mode=mode)  # type: ignore[arg-type]
            lat.append((time.perf_counter() - t) * 1000)
            insufficient += res.status == "insufficient_evidence"
            abstained += res.status != "ok"
            rows.append(
                {
                    "query": query,
                    "status": res.status,
                    "first_gold_rank": None,
                    "top3": [p.record_id for p in res.passages[:3]],
                }
            )
    n = len(ANSWERABLE)
    return {
        "recall_at_1": round(hits[1] / n, 3),
        "recall_at_3": round(hits[3] / n, 3),
        "recall_at_5": round(hits[5] / n, 3),
        "mrr": round(rr / n, 3),
        "answer_support_at_3": round(support / n, 3),
        "citation_correctness": round(cites_ok / cites, 3) if cites else 1.0,
        "citations_checked": cites,
        "insufficient_on_unanswerable": f"{insufficient}/{len(UNANSWERABLE)}",
        "abstained_on_unanswerable": f"{abstained}/{len(UNANSWERABLE)}",
        "not_ok_on_answerable": f"{false_insufficient}/{n}",
        "latency_ms_p50": _pct(lat, 50),
        "latency_ms_p95": _pct(lat, 95),
        "queries": rows,
        "paraphrased": _measure_paraphrased(w, mode),
    }


def _measure_paraphrased(w: harness.World, mode: str) -> dict[str, Any]:
    from vera_api import retrieval

    hits = {1: 0, 3: 0, 5: 0}
    rr, support, ok, ranks = 0.0, 0, 0, []
    with w.factory() as s:
        for query, (_, gold, fact) in zip(PARAPHRASED, ANSWERABLE, strict=True):
            res = retrieval.search(s, CASE, query, limit=5, mode=mode)  # type: ignore[arg-type]
            ranked = [p.record_id for p in res.passages]
            first = next((i + 1 for i, r in enumerate(ranked) if r in gold), None)
            for k in hits:
                hits[k] += first is not None and first <= k
            rr += 1 / first if first else 0.0
            support += any(p.record_id in gold and fact in p.text for p in res.passages[:3])
            ok += res.status == "ok"
            ranks.append({"query": query, "status": res.status, "first_gold_rank": first})
    n = len(PARAPHRASED)
    return {
        "recall_at_1": round(hits[1] / n, 3),
        "recall_at_3": round(hits[3] / n, 3),
        "recall_at_5": round(hits[5] / n, 3),
        "mrr": round(rr / n, 3),
        "answer_support_at_3": round(support / n, 3),
        "reported_ok": f"{ok}/{n}",
        "queries": ranks,
    }


def _check_paraphrases(w: harness.World) -> list[str]:
    """Rewordings that keyword-match a passage of their own gold documents (must be none)."""
    from vera_api import retrieval

    bad = []
    for query, (_, gold, _) in zip(PARAPHRASED, ANSWERABLE, strict=True):
        terms = retrieval._query_terms(query)
        hit = w.q(
            "select count(*) from document_passages where record_id = any(:g) "
            "and tsv @@ websearch_to_tsquery('english', :q)",
            g=sorted(gold),
            q=" or ".join(terms),
        )[0][0]
        if hit:
            bad.append(query)
    return bad


def _report(ingest: dict[str, Any], modes: dict[str, Any]) -> dict[str, Any]:
    ext = [e["extraction_ms"] for e in ingest["extractions"] if e["extraction_ms"] is not None]
    idx = [e["indexing_ms"] for e in ingest["extractions"] if e["indexing_ms"] is not None]
    return {
        "dataset": {
            "documents": ingest["documents"],
            "answerable_queries": len(ANSWERABLE),
            "unanswerable_queries": len(UNANSWERABLE),
            "data": "synthetic; no customer records",
        },
        "embedder": "wordllama-l2-supercat-256 (product); hash-ngram-v1 (comparison)",
        "pipeline": {
            "extractions_succeeded": sum(e["status"] == "succeeded" for e in ingest["extractions"]),
            "passages": sum(e["passages"] or 0 for e in ingest["extractions"]),
            "extraction_ms_p50": _pct([float(x) for x in ext], 50),
            "extraction_ms_p95": _pct([float(x) for x in ext], 95),
            "indexing_ms_p50": _pct([float(x) for x in idx], 50),
            "indexing_ms_p95": _pct([float(x) for x in idx], 95),
        },
        "modes": modes,
        "note": "Latencies are wall-clock on this machine (in-process, local Postgres) and vary "
        "by environment; quality metrics are deterministic.",
    }


def markdown(r: dict[str, Any]) -> str:
    ms = r["modes"]
    rows = [
        ("Recall@1", "recall_at_1"),
        ("Recall@3", "recall_at_3"),
        ("Recall@5", "recall_at_5"),
        ("MRR", "mrr"),
        ("Answer support@3", "answer_support_at_3"),
        ("Citation correctness", "citation_correctness"),
        ("Unanswerable with no hits (insufficient_evidence)", "insufficient_on_unanswerable"),
        ("Unanswerable not reported ok (weak_match or insufficient)", "abstained_on_unanswerable"),
        ("Answerable wrongly not reported ok", "not_ok_on_answerable"),
        ("Retrieval latency p50 (ms)", "latency_ms_p50"),
        ("Retrieval latency p95 (ms)", "latency_ms_p95"),
    ]
    p = r["pipeline"]
    lines = [
        "# Retrieval evaluation",
        "",
        f"Generated by `uv run python -m evals.rag_eval`. {r['dataset']['documents']} synthetic "
        f"documents, {r['dataset']['answerable_queries']} answerable and "
        f"{r['dataset']['unanswerable_queries']} unanswerable queries. All data is synthetic.",
        "",
        "| Metric | " + " | ".join(LABELS[m] for m in ms) + " |",
        "|---" * (len(ms) + 1) + "|",
        *[f"| {label} | " + " | ".join(str(ms[m][key]) for m in ms) + " |" for label, key in rows],
        "",
        "## Pipeline",
        "",
        f"- Extractions succeeded: {p['extractions_succeeded']} of {r['dataset']['documents']}",
        f"- Passages indexed: {p['passages']}",
        f"- Extraction latency p50/p95: {p['extraction_ms_p50']} / {p['extraction_ms_p95']} ms",
        f"- Indexing latency p50/p95: {p['indexing_ms_p50']} / {p['indexing_ms_p95']} ms",
        "",
        r["note"],
        "",
        "## Per query",
        "",
        "First gold rank per configuration (`-`: no gold passage in the top 5), and the "
        "product's status and top 3.",
        "",
        "| Query | " + " | ".join(LABELS[m] for m in ms) + " | Status | Top 3 |",
        "|---" * (len(ms) + 3) + "|",
    ]
    for i, q in enumerate(ms["hybrid"]["queries"]):
        ranks = " | ".join(str(ms[m]["queries"][i]["first_gold_rank"] or "-") for m in ms)
        lines.append(f"| {q['query']} | {ranks} | {q['status']} | {', '.join(q['top3']) or '-'} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    import os
    import tempfile

    from vera_api import documents

    os.environ.setdefault("VERA_EXECUTION_MODE", "replay")
    with harness.world() as w:
        documents.STORE = documents.FileSystemDocumentStore(Path(tempfile.mkdtemp()))
        try:
            report = evaluate(w)
        finally:
            documents.STORE = None
    OUT.mkdir(exist_ok=True)
    (OUT / "rag-eval.json").write_text(json.dumps(report, indent=2) + "\n")
    (OUT / "rag-eval.md").write_text(markdown(report))
    for mode, m in report["modes"].items():
        print(
            f"{mode:12} R@1={m['recall_at_1']} R@3={m['recall_at_3']} R@5={m['recall_at_5']} "
            f"MRR={m['mrr']} support@3={m['answer_support_at_3']} "
            f"cite_ok={m['citation_correctness']} "
            f"insufficient(unans)={m['insufficient_on_unanswerable']} "
            f"abstained(unans)={m['abstained_on_unanswerable']} "
            f"not_ok(ans)={m['not_ok_on_answerable']} "
            f"p50={m['latency_ms_p50']}ms p95={m['latency_ms_p95']}ms"
        )
    print("pipeline", report["pipeline"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
