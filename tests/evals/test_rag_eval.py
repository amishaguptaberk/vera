"""Scenario I: retrieval regression on the deterministic synthetic set (evals/rag_eval.py).

Thresholds sit at today's measured values so a regression fails; they are not aspirational.
Latency is reported by the eval but not asserted (it depends on the machine)."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from evals import harness, rag_eval


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    from vera_api import documents

    with harness.world() as w:
        documents.STORE = documents.FileSystemDocumentStore(Path(tmp_path_factory.mktemp("docs")))
        try:
            yield rag_eval.evaluate(w)
        finally:
            documents.STORE = None


def _frac(s: str) -> float:
    a, b = s.split("/")
    return int(a) / int(b)


def test_every_document_is_extracted_and_indexed(report: dict[str, Any]) -> None:
    p = report["pipeline"]
    assert p["extractions_succeeded"] == report["dataset"]["documents"]
    assert p["passages"] >= report["dataset"]["documents"]


@pytest.mark.parametrize("mode", ["hybrid", "hybrid_hash", "keyword"])
def test_recall_support_and_citations(report: dict[str, Any], mode: str) -> None:
    m = report["modes"][mode]
    assert m["recall_at_3"] >= 0.95
    assert m["recall_at_5"] >= 0.95
    assert m["answer_support_at_3"] >= 0.9
    assert m["citation_correctness"] == 1.0
    assert m["citations_checked"] > 0


def test_hybrid_is_not_worse_than_the_keyword_baseline_at_k3(report: dict[str, Any]) -> None:
    h, k = report["modes"]["hybrid"], report["modes"]["keyword"]
    assert h["recall_at_3"] >= k["recall_at_3"]
    assert h["answer_support_at_3"] >= k["answer_support_at_3"]
    # Not asserted, because it is not true today: hybrid is behind keyword at rank 1 on this
    # set (see docs/document-rag.md).


def test_the_embedder_finds_answers_that_share_no_words_with_the_question(
    report: dict[str, Any],
) -> None:
    """Vocabulary-gap rewordings: keyword search cannot reach the gold by construction; the
    learned embedder reaches some of it, the lexical hashing embedder none."""
    para = {m: report["modes"][m]["paraphrased"] for m in report["modes"]}
    assert para["keyword"]["recall_at_5"] == 0.0
    assert para["hybrid"]["recall_at_3"] >= 0.2
    assert para["hybrid"]["recall_at_3"] > para["hybrid_hash"]["recall_at_3"]


def test_unanswerable_questions_are_never_reported_as_answered(report: dict[str, Any]) -> None:
    m = report["modes"]["hybrid"]
    assert _frac(m["abstained_on_unanswerable"]) == 1.0
    assert _frac(m["not_ok_on_answerable"]) <= 2 / 18
