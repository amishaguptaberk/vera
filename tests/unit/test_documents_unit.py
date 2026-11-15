"""Pure pieces of the document pipeline: extraction, chunking, embedding, fact parsing."""

import pytest
from vera_api import documents, retrieval

from evals import synthetic_docs


class NoOcr:
    def ocr(self, data: bytes, key: str, content_type: str) -> str:
        raise documents.ExtractionError("ocr_unavailable", f"no OCR for {key}")


class FixedOcr:
    def __init__(self, text: str) -> None:
        self.text, self.keys = text, []

    def ocr(self, data: bytes, key: str, content_type: str) -> str:
        self.keys.append(key)
        return self.text


def test_pdf_text_layer_is_extracted_per_page_without_ocr() -> None:
    data = synthetic_docs.receipt_pdf()
    pages = documents.extract_pages(data, "application/pdf", "s", NoOcr())
    assert [p.method for p in pages] == ["pdf_text"] * len(pages)
    assert any("Total charged: $2,840.00" in p.text for p in pages)


def test_image_goes_to_ocr_keyed_by_hash_and_empty_ocr_is_an_error_not_silence() -> None:
    ocr = FixedOcr("Hello")
    pages = documents.extract_pages(b"\x89PNG", "image/png", "abc", ocr)
    assert (pages[0].method, pages[0].text, ocr.keys) == ("ocr", "Hello", ["abc"])
    with pytest.raises(documents.ExtractionError) as exc:
        documents.extract_pages(b"\x89PNG", "image/png", "abc", FixedOcr("   "))
    assert exc.value.reason == "no_text"


def test_scanned_pdf_page_without_text_layer_is_sent_to_ocr() -> None:
    data = synthetic_docs.pdf([[""]])
    ocr = FixedOcr("Scanned page text")
    pages = documents.extract_pages(data, "application/pdf", "sha", ocr)
    assert (pages[0].method, ocr.keys) == ("ocr", ["sha.p1"])


def test_unparseable_pdf_fails_explicitly() -> None:
    with pytest.raises(documents.ExtractionError) as exc:
        documents.extract_pages(b"%PDF-1.4 garbage", "application/pdf", "s", NoOcr())
    assert exc.value.reason in {"unreadable", "empty"}


def test_chunk_offsets_point_back_into_the_page_and_respect_the_limit() -> None:
    text = "Qty: 2\nItem: pump\n\n" + "\n".join(f"line {i} " + "x" * 40 for i in range(12))
    page = documents.PageText(1, text, "pdf_text")
    parts = documents.chunk(page)
    assert parts[0][2] == "Qty: 2\nItem: pump"
    for start, end, body in parts:
        assert body == text[start:end].strip()
        assert len(body) <= documents.PASSAGE_MAX
    assert len(parts) > 2


def test_embedder_is_deterministic_and_ranks_related_text_higher() -> None:
    e = retrieval.HashingEmbedder()
    a, b = e.embed("units shipped and delivered"), e.embed("units shipped and delivered")
    assert a == b and len(a) == e.dim
    q = e.embed("how many units were shipped")
    near = e.embed("Units shipped: 2")
    far = e.embed("Hotel folio room service")
    assert retrieval.cosine(q, near) > retrieval.cosine(q, far)


def test_document_facts_read_quantities_and_amounts_one_line_at_a_time() -> None:
    facts = retrieval.document_facts("Qty: 2\nItem 4418\nTotal charged: $2,840.00\nUnit CT-40")
    assert facts == {"quantity": [2], "amount_cents": [284000]}


def test_query_terms_drop_stopwords_and_single_letters() -> None:
    assert retrieval._query_terms("What is the a total of R. charges?") == ["total", "charges"]


def test_wordllama_loads_from_the_wheel_offline_and_is_deterministic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # any network attempt would go to an unreachable proxy and fail the load
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    retrieval._LOADED.pop("wordllama", None)
    e = retrieval.embedder_named("wordllama")
    a = e.embed("when did the package arrive")
    assert a == e.embed("when did the package arrive") and len(a) == e.dim == 256
    assert abs(sum(v * v for v in a) - 1.0) < 1e-4  # normalized: inner product is cosine


def test_wordllama_relates_paraphrases_the_hashing_embedder_cannot() -> None:
    q, near, far = (
        "when did the package arrive",
        "Delivered Nov 8, signed by R. Alvarez at dock 3",
        "Card statement interest rate 24.99%",
    )
    wl = retrieval.embedder_named("wordllama")
    sim = retrieval.cosine
    assert sim(wl.embed(q), wl.embed(near)) >= wl.min_similarity > sim(wl.embed(q), wl.embed(far))
    h = retrieval.embedder_named("hash")
    assert sim(h.embed(q), h.embed(near)) < h.min_similarity  # no shared words, no signal


def test_an_unknown_embedder_is_refused() -> None:
    with pytest.raises(ValueError):
        retrieval.embedder_named("nope")
