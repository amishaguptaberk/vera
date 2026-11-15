# Evidence-aware retrieval over cardholder documents

> Cardholders can upload receipts, shipping confirmations and correspondence (PDF, PNG, JPEG).
> Vera stores each file as an immutable evidence version, extracts its text with page
> references, and indexes it in Postgres. The response reviewer can search those passages and
> cite them. A finding counts only if every citation resolves to a passage that the same step
> retrieved, on the record's current version. Documents are data. The deterministic policy and
> the reviewer approval decide money; nothing in a document can authorize a credit.

All examples and evaluation data are synthetic.

## Data flow

```
cardholder reply (POST /api/requests/{id}/responses, attachments[] with content_base64)
  │  documents.decode_upload: allowed type, strict base64, ≤10 MB, size + SHA-256 match,
  │  magic bytes match the declared type                     → 422 with a stable error code
  ▼
documents.record_upload  (one transaction)
  │  original → FileSystemDocumentStore (content-addressed by SHA-256, mode 0600, atomic write)
  │  evidence record DOC-… v1 (kind = document type, sha256 is a MATERIAL field)
  │  attachments row (case, uploader, record, version, storage key)
  │  document_extractions row (queued) + job "document_extraction"   ← idempotent per
  ▼                                                                     (attachment, parser)
worker → documents.run_extraction
  │  PDF text layer (pypdf) per page; a page with <20 chars of text goes to OCR
  │  images → OCR (replay: evals/recordings/ocr/{sha}.json; live: vision model)
  │  chunk on blank lines/lines (≤280 chars), char offsets kept
  │  document_passages: page, index, offsets, text, sha256(text), embedding, tsvector (generated)
  │  status succeeded | failed(reason); never "succeeded" with zero passages
  ▼
comms.start_review_when_documents_ready → response reviewer (prompt v1-docs), once per reply
  │  tools: read_field, search_case_documents, read_document_passage, get_document_metadata
  │  all bound to the case and the reply's document records by the gateway, not by the model
  │  budget per step: 8 calls, 12,000 returned characters, 10 s
  ▼
validate_grounding: every citation "passage:<id>" with value = content hash must have been
  │  returned to this step, belong to the cited record, and be on its current version
  ▼
_store_document_findings → record_finding via the command gateway
     supports → note · contradicts → conflict (blocks policy) · insufficient → discrepancy
     links store passage:<id>@<hash prefix> and the exact record version
```

## What enforces what

| Guarantee | Where |
|---|---|
| Real file type, size and integrity | `documents.decode_upload` |
| Access control on originals and passages | `GET /api/cases/{case}/documents/{record}` and `…/original/{attachment}`: staff only, case-checked, `no-store`, `nosniff` |
| Case isolation | `retrieval.search` takes the case from the caller's binding; every query filters `case_id`; `get_passage` returns nothing for another case's passage id; the gateway scope rejects out-of-scope record ids |
| Only current versions are searched | join on `max(evidence_versions.version)` per record |
| Cannot cite what was not retrieved | `DocumentTools.resolve`, used by the gateway's `read_field` for `passage:` fields; a failure is logged as `citation_rejected` and fails grounding |
| Retrieval is bounded | `retrieval.Budget`; the runner's existing `MAX_TOOL_ROUNDS` also applies |
| Injected instructions stay data | passages reach the model only as tool results; the prompt names them untrusted; the reviewer's allowed tools contain no command; money still needs the deterministic policy and a reviewer approval (scenario D) |
| Reindexing does not touch approvals | a new parser version writes new passages for the same evidence version; nothing material changes (scenario F) |
| A changed document invalidates approvals | replacing a file appends a new evidence version; `sha256` is material, so the existing stale-approval hook fires (scenario F) |
| No document text in logs | tool calls record tool, record id, outcome, result count and latency; the extraction error stores a reason code and a short message |

## Retrieval

Hybrid by default: Postgres full-text search (`websearch_to_tsquery` over the content words,
`ts_rank_cd`) fused by reciprocal rank (k = 60) with cosine similarity from a deterministic
hashing embedder (words + character 4-grams, 256 dimensions, `hash-ngram-v1`). Search reports
one of four statuses:

- `ok`: at least one passage shares at least half of the question's content words.
- `weak_match`: there are hits, but none reaches that bar. The passages are returned with a
  message telling the model to treat the question as unanswered unless a passage really answers
  it.
- `insufficient_evidence`: the case has documents but nothing matches.
- `no_documents`: the filters leave no extracted document.

Scores are rank-fusion values, labeled "not a probability". The UI shows no confidence numbers.

**Why there is no pgvector.** The Postgres here doesn't ship it. Search is always scoped to one
case, which holds a handful of documents and tens of passages, so cosine over that set in
Python takes milliseconds (p95 under 10 ms below). Embeddings are stored as `real[]` with the
embedder name, and `Embedder` is a protocol. If a learned embedding model or cross-case search
is ever needed, moving that column to `vector` with an index is a contained, additive
migration. Nothing today requires it.

## Results (`uv run python -m evals.rag_eval`)

10 synthetic documents (the 3 CHG-1042 uploads plus 7 distractors with overlapping vocabulary),
18 answerable and 6 unanswerable questions, run through the real upload, extraction and search.
Full output: [`artifacts/rag-eval.md`](../artifacts/rag-eval.md).

| Metric | Hybrid (default) | Keyword only (baseline) |
|---|---|---|
| Recall@1 | 0.833 | 0.889 |
| Recall@3 / @5 | 1.0 / 1.0 | 1.0 / 1.0 |
| MRR | 0.907 | 0.944 |
| Answer support@3 (gold fact text in top 3) | 0.944 | 0.944 |
| Citation correctness (provenance re-checked in DB) | 1.0 | 1.0 |
| Unanswerable not reported `ok` | 6/6 | 6/6 |
| Answerable not reported `ok` (flagged `weak_match`) | 2/18 | 2/18 |
| Search latency p50 / p95 (this machine) | ~3.6 / ~9 ms | ~3.6 / ~5 ms |

Pipeline: 10/10 extractions succeeded, 12 passages; extraction p50/p95 1 / 70 ms; indexing
2 / 5 ms.

**Reading this honestly.** On this set, hybrid ranking does not beat the keyword baseline. It is
slightly worse at rank 1, because two queries swap their top two results. The hashing embedder
is lexical: it tolerates spelling and word-form variation, but it doesn't understand paraphrase.
Before the abstention rule, 3 of the 6 unanswerable questions returned `ok` on shared words
("date of birth", "social security number", "tip amount"). The `weak_match` status fixes that,
at the cost of flagging 2 answerable questions ("tracking number for the shipment", "delivery
signature confirmation"). Their gold passage is still returned at rank 1 or 2. The set is small
and was written by the same author as the code, so treat these numbers as regression gates, not
as estimates of real-world quality. `tests/evals/test_rag_eval.py` asserts them.

## Operations

```bash
uv run python -m vera_api.document_metrics   # extraction counts, failures by reason, retries,
                                             # p50/p95 timings, tool outcomes, citations rejected
```

This summary reads `document_extractions` and the tool calls stored on `workflow_steps`. It adds
no tables and no endpoint.

| Setting | Default | Notes |
|---|---|---|
| `VERA_DOCUMENT_ROOT` | `var/documents` | originals; mount durable, access-restricted storage in a deployment |
| `VERA_VISION_MODEL_ID` | `meta/llama-3.2-11b-vision-instruct` | live OCR only, via `VERA_BASE_URL` with `NVIDIA_API_KEY` |
| `VERA_EXECUTION_MODE` | `replay` | replay OCR and model recordings; no key or network needed |

Failed extractions keep their reason (`ocr_unavailable`, `no_text`, `unreadable`, `encrypted`,
…). The job queue retries them. A worker that dies mid-extraction resumes without duplicating
passages. A reply whose documents all finished, successfully or not, starts its review. An
unreadable file therefore can't block the case forever.

## Tests

| Scenario | Test |
|---|---|
| A grounding, storage, original download, 403 for cardholder | `tests/integration/test_document_rag.py::test_a_*` |
| B contradiction → conflict → policy blocked | `test_b_*` |
| C missing evidence | `test_c_*` |
| D prompt injection (live-provider stub calls `approve_credit`) | `test_d_*` |
| E cross-case isolation (API, search, forged scope) | `test_e_*` |
| F reindex keeps approval; replacement stales it and blocks credit | `test_f_*` |
| G citation integrity (unretrieved, nonexistent, superseded; end-to-end rejection) | `test_g_*` |
| H duplicate upload, worker crash, explicit failure | `test_h_*` |
| Upload validation, retrieval budget, metrics | remaining tests in that file |
| I retrieval regression vs keyword baseline | `tests/evals/test_rag_eval.py` |
| Extraction, chunking, embedder and fact parsing (no DB) | `tests/unit/test_documents_unit.py` |
| UI: document section, passage focus, citation chips | `apps/web/tests/unit/evidence-documents.test.tsx` |

## Limitations

- **Live OCR has never run against a real provider.** `VisionOcr` exists, but every test and
  eval uses replayed transcriptions written by hand. OCR quality on real scans is unmeasured.
- The reviewer's document behavior is checked against one hand-written replay recording (plus
  stubbed misbehaving models). No live-model evaluation of document reasoning was run.
- The embedder is a deterministic hashing model, chosen so CI is reproducible without a paid
  API. It adds no measurable benefit over keyword search on the current set.
- Fact hints compare simple "Qty"/"Total" patterns with the purchase order, delivery record and
  charge. Other layouts are left to the model, and its claims are still checked by citation.
- Originals live on the local filesystem behind a `DocumentStore` protocol. A production
  deployment needs durable, encrypted object storage behind the same interface, plus a
  retention policy. Neither exists yet.
- There is no malware scanning, and no rendering of PDF pages in the UI. "Open original" serves
  the stored file with `nosniff`.
- The PDF writer in `evals/synthetic_docs.py` produces simple text-layer PDFs. Complex layouts
  (tables, multi-column text, rotated scans) are untested.
