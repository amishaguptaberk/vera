"""The canonical document reply for CHG-1042 (synthetic) and its authored reference recording.

    uv run python -m evals.rag_fixtures   # (re)writes the v1-docs Response Reviewer recording

Passage ids and content hashes are computed with the product's own extraction and chunking
(vera_api.documents), so the recording cites exactly what the pipeline indexes."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from evals import synthetic_docs as d

ROOT = Path(__file__).resolve().parent
RECORDING = ROOT / "recordings" / "response_reviewer" / "v1-docs"
REPLY_TEXT = "Attached are my receipt, the merchant email and the shipping confirmation."
# (record id, file name, content type, document type, bytes); order = upload order
DOCUMENTS = [
    ("DOC-2201-0", "northstar-receipt.pdf", "application/pdf", "receipt", d.receipt_pdf),
    ("DOC-2201-1", "merchant-email.png", "image/png", "correspondence", d.correspondence_png),
    (
        "DOC-2201-2",
        "shipping-confirmation.pdf",
        "application/pdf",
        "shipping_confirmation",
        d.shipping_pdf,
    ),
]


def attachment(name: str, ctype: str, data: bytes, dtype: str) -> dict[str, Any]:
    return {
        "file_name": name,
        "content_type": ctype,
        "size_bytes": len(data),
        "sha256": d.sha256(data),
        "content_base64": base64.b64encode(data).decode(),
        "document_type": dtype,
    }


def reply_body() -> dict[str, Any]:
    return {
        "text": REPLY_TEXT,
        "attachments": [attachment(n, c, f(), t) for _, n, c, t, f in DOCUMENTS],
    }


def passages() -> dict[str, dict[str, Any]]:
    """passage_id -> {record_id, page, text, content_hash} as the pipeline will index them."""
    from vera_api import documents

    out = {}
    for rid, _name, ctype, _t, f in DOCUMENTS:
        data = f()
        for page in documents.extract_pages(data, ctype, d.sha256(data), documents.ReplayOcr()):
            for idx, (_a, _b, text) in enumerate(documents.chunk(page)):
                out[f"PSG-{rid}-v1-p{page.page}-{idx}"] = {
                    "record_id": rid,
                    "page": page.page,
                    "text": text,
                    "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                }
    return out


def _find(ps: dict[str, dict[str, Any]], rid: str, needle: str) -> str:
    return next(k for k, v in ps.items() if v["record_id"] == rid and needle in v["text"])


def reference_turns() -> list[dict[str, Any]]:
    ps = passages()
    receipt = _find(ps, "DOC-2201-0", "Qty: 2")
    shipped = _find(ps, "DOC-2201-2", "Delivered")
    email = _find(ps, "DOC-2201-1", "delivered")

    def cite(pid: str, statement: str) -> dict[str, Any]:
        p = ps[pid]
        return {
            "record_id": p["record_id"],
            "version": 1,
            "field": f"passage:{pid}",
            "value": p["content_hash"],
            "statement": statement,
        }

    reads = [
        {"id": "r0", "name": "read_field", "arguments": {"record_id": "RSP-2201", "field": "text"}},
        {
            "id": "r1",
            "name": "read_field",
            "arguments": {"record_id": "REP-1042", "field": "statement"},
        },
        {
            "id": "s0",
            "name": "search_case_documents",
            "arguments": {"query": "Were the items charged for delivered to the cardholder?"},
        },
    ]
    follow = [
        {
            "id": "s1",
            "name": "search_case_documents",
            "arguments": {
                "query": "quantity of pumps and total amount charged",
                "document_type": "receipt",
            },
        },
        {"id": "p0", "name": "read_document_passage", "arguments": {"passage_id": shipped}},
        {"id": "p1", "name": "read_document_passage", "arguments": {"passage_id": email}},
        {"id": "p2", "name": "read_document_passage", "arguments": {"passage_id": receipt}},
        {
            "id": "f0",
            "name": "read_field",
            "arguments": {"record_id": "PO-219", "field": "approved_quantity"},
        },
    ]
    final = {
        "classification": "conflicting",
        "citations": [
            {
                "record_id": "RSP-2201",
                "version": 1,
                "field": "text",
                "value": REPLY_TEXT,
                "statement": "The reply supplies documents about the order.",
            },
            {
                "record_id": "REP-1042",
                "version": 1,
                "field": "statement",
                "value": "I do not recognize this charge.",
                "statement": "The initial report says the cardholder does not recognize it.",
            },
        ],
        "document_findings": [
            {
                "question": "Did the merchant deliver the items charged for?",
                "assessment": "supports",
                "statement": "The shipping confirmation and the merchant's email both record two "
                "pumps delivered to dock 3 on Nov 8.",
                "citations": [
                    cite(shipped, "Shipping confirmation: 2 units delivered Nov 8."),
                    cite(email, "Merchant email: both units delivered Nov 8."),
                ],
            },
            {
                "question": "Does the receipt match the approved purchase order?",
                "assessment": "contradicts",
                "conflict_field": "quantity",
                "statement": "The receipt charges for 2 pumps; PO-219 approved 1.",
                "citations": [
                    cite(receipt, "Receipt: Qty 2, total $2,840.00."),
                    {
                        "record_id": "PO-219",
                        "version": 1,
                        "field": "approved_quantity",
                        "value": 1,
                        "statement": "PO-219 approves 1 unit.",
                    },
                ],
            },
        ],
    }
    meta = {"model_id": "authored-reference", "provenance": "authored-reference", "usage": {}}
    return [
        {"content": {}, "tool_calls": reads, **meta},
        {"content": {}, "tool_calls": follow, **meta},
        {"content": final, "tool_calls": [], **meta},
    ]


def write_recordings(case_id: str = "CHG-1042") -> list[Path]:
    RECORDING.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, turn in enumerate(reference_turns()):
        path = RECORDING / (f"{case_id}.json" if i == 0 else f"{case_id}.{i}.json")
        path.write_text(json.dumps(turn, indent=2) + "\n")
        paths.append(path)
    return paths


if __name__ == "__main__":
    import vera_api.gateway  # noqa: F401  (loads the features)

    for p in write_recordings():
        print(p.relative_to(ROOT.parent), file=sys.stdout)
