from pensionpal.db.models import Chunk, Document
from scripts.prepare_bge_benchmark import _chunk_row, _document_row


def test_benchmark_export_preserves_json_metadata_keys():
    document = Document(
        id=1,
        external_id="doc-1",
        title="EPFO transfer FAQ",
        source_url="https://example.test/faq.pdf",
        licence="public",
        doc_type="guidance",
        published_on=None,
        sha256="d" * 64,
        metadata_={"source": "official"},
    )
    chunk = Chunk(
        id=2,
        document_id=1,
        strategy="structure",
        ordinal=0,
        kind="leaf",
        page_no=1,
        page_end=1,
        headings=["Transfer"],
        metadata_={"path": "faq-transfer.pdf"},
        tokens=8,
        sha256="c" * 64,
        text="Transfer instructions.",
    )

    assert _document_row(document)["metadata_"] == {"source": "official"}
    assert _chunk_row(chunk)["metadata_"] == {"path": "faq-transfer.pdf"}
