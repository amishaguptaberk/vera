"""Operational summary of the document pipeline, read from what the product already records.

    uv run python -m vera_api.document_metrics     # against VERA_DATABASE_URL; prints JSON

Sources: document_extractions (status, error reason, attempts, extraction/indexing ms) and the
tool calls each specialist step stores (workflow_steps.tool_calls: tool, outcome, result count,
latency; never document text or queries). Read-only; no new tables and no new endpoint.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from vera_domain.comms import DOCUMENT_TOOLS

from vera_api.models_evidence import DocumentExtraction, DocumentPassage
from vera_api.models_runs import WorkflowStep


def _pct(xs: list[float], p: int) -> float | None:
    if not xs:
        return None
    if len(xs) == 1:
        return round(xs[0], 3)
    return round(statistics.quantiles(sorted(xs), n=100, method="inclusive")[p - 1], 3)


def pipeline_metrics(session: Session) -> dict[str, Any]:
    ex = session.execute(
        select(
            DocumentExtraction.status,
            DocumentExtraction.error,
            DocumentExtraction.attempts,
            DocumentExtraction.extraction_ms,
            DocumentExtraction.indexing_ms,
        )
    ).all()
    failures = Counter((err or "unknown").split(":", 1)[0] for st, err, *_ in ex if st == "failed")
    ext_ms = [float(r[3]) for r in ex if r[3] is not None]
    idx_ms = [float(r[4]) for r in ex if r[4] is not None]

    calls: list[dict[str, Any]] = []
    for (tc,) in session.execute(select(WorkflowStep.tool_calls)).all():
        calls += [c for c in tc or [] if isinstance(c, dict)]
    doc_calls = [c for c in calls if c.get("tool") in DOCUMENT_TOOLS]
    outcomes = Counter(f"{c['tool']}:{c.get('outcome')}" for c in doc_calls)
    lat = [float(c["latency_ms"]) for c in doc_calls if c.get("latency_ms") is not None]
    return {
        "extractions": {
            "total": len(ex),
            "by_status": dict(Counter(r[0] for r in ex)),
            "failures_by_reason": dict(failures),
            "retried": sum(1 for r in ex if (r[2] or 0) > 1),
            "extraction_ms_p50": _pct(ext_ms, 50),
            "extraction_ms_p95": _pct(ext_ms, 95),
            "indexing_ms_p50": _pct(idx_ms, 50),
            "indexing_ms_p95": _pct(idx_ms, 95),
        },
        "passages_indexed": len(session.execute(select(DocumentPassage.id)).all()),
        "retrieval": {
            "tool_calls": len(doc_calls),
            "by_outcome": dict(outcomes),
            "budget_exhausted": sum(1 for c in doc_calls if c.get("outcome") == "budget_exhausted"),
            "latency_ms_p50": _pct(lat, 50),
            "latency_ms_p95": _pct(lat, 95),
        },
        "citations_rejected": sum(1 for c in calls if c.get("outcome") == "citation_rejected"),
    }


def main() -> None:
    from sqlalchemy.orm import sessionmaker

    from vera_api.config import Settings
    from vera_api.db import make_engine

    with sessionmaker(make_engine(Settings().database_url))() as s:
        print(json.dumps(pipeline_metrics(s), indent=2))


if __name__ == "__main__":
    main()
