"""Phase 2 unit tests: PDF/DOCX/CSV/MD/TXT ingestion, chunking metadata, robustness, and BM25."""

from __future__ import annotations

from pathlib import Path

from docx import Document as DocxDocument
from reportlab.pdfgen import canvas

from forgeai.ingestion import (
    DocumentRetriever,
    chunk_units,
    format_retrieved_passages,
    load_documents,
    recommend_retrieval_config,
)


def _make_pdf(path: Path, pages: list[str]) -> None:
    c = canvas.Canvas(str(path))
    for page_text in pages:
        text_obj = c.beginText(72, 750)
        for line in page_text.splitlines():
            text_obj.textLine(line)
        c.drawText(text_obj)
        c.showPage()
    c.save()


def test_parsers_preserve_source_metadata_and_skip_corrupt_files(tmp_path: Path) -> None:
    # 1. Multi-page PDF
    _make_pdf(
        tmp_path / "policy.pdf",
        [
            "Shore staff annual leave is 24 working days per calendar year.",
            "Medical leave requires a doctor certificate after 2 consecutive days.",
        ],
    )
    # 2. Blank/scanned PDF (no text)
    _make_pdf(tmp_path / "scanned.pdf", ["", ""])
    # 3. Corrupt PDF
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.4\nnot-a-valid-pdf-stream-%%%")
    # 4. Unsupported extension
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n")
    # 5. Empty file
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")
    # 6. CSV with explicit rows
    (tmp_path / "spares.csv").write_text(
        "part_no,description,stock,unit_usd,location\n"
        "SP-101,Fuel Injector Nozzle,12,145.00,Bin-A1\n"
        "SP-102,Bilge Pump Impeller,4,89.50,Bin-B4\n",
        encoding="utf-8",
    )
    # 7. Markdown with section headings
    (tmp_path / "notes.md").write_text(
        "# Safety Rules\nWear PPE in the engine room.\n\n## Overtime\nOvertime requires supervisor approval.\n",
        encoding="utf-8",
    )
    # 8. DOCX with heading
    docx_doc = DocxDocument()
    docx_doc.add_heading("Travel Allowance", level=1)
    docx_doc.add_paragraph("Per diem for port visits is 65 USD per day.")
    docx_doc.save(str(tmp_path / "travel.docx"))

    units, ingestion = load_documents(tmp_path)
    loaded_names = {item.filename for item in ingestion.inventory}
    assert loaded_names == {"policy.pdf", "spares.csv", "notes.md", "travel.docx"}

    skipped_names = {s.filename: s.reason for s in ingestion.skipped_files}
    assert "broken.pdf" in skipped_names
    assert "scanned.pdf" in skipped_names
    assert "image.png" in skipped_names
    assert "empty.txt" in skipped_names
    assert any("no extractable text" in w.lower() for w in ingestion.warnings)

    chunks = chunk_units(units, chunk_size=300, overlap=50)
    pdf_p2 = [c for c in chunks if c.document == "policy.pdf" and c.page == 2]
    assert len(pdf_p2) == 1
    assert "doctor certificate" in pdf_p2[0].text

    csv_r2 = [c for c in chunks if c.document == "spares.csv" and c.row_id == 2]
    assert len(csv_r2) == 1
    assert "Bilge Pump Impeller" in csv_r2[0].text

    md_ot = [c for c in chunks if c.document == "notes.md" and c.section == "Overtime"]
    assert len(md_ot) == 1
    assert "supervisor approval" in md_ot[0].text

    docx_sec = [c for c in chunks if c.document == "travel.docx" and c.section == "Travel Allowance"]
    assert len(docx_sec) == 1
    assert "65 USD" in docx_sec[0].text


def test_empty_folder_handled_gracefully(tmp_path: Path) -> None:
    units, ingestion = load_documents(tmp_path)
    assert units == []
    assert ingestion.inventory == []
    assert any("No files found" in w for w in ingestion.warnings)


def test_bm25_retrieval_normalized_scores_and_threshold(tmp_path: Path) -> None:
    (tmp_path / "hr.md").write_text(
        "# Leave Policy\nShore staff receive 24 days of annual leave each year.\n\n"
        "# Working Hours\nStandard shore working hours are 09:00 to 17:30 Monday to Friday.\n",
        encoding="utf-8",
    )
    (tmp_path / "catalog.csv").write_text(
        "part_no,description,stock\n"
        "VLV-900,High Pressure Relief Valve,7\n"
        "GSK-210,Exhaust Manifold Gasket,25\n",
        encoding="utf-8",
    )
    units, ingestion = load_documents(tmp_path)
    rec_cfg = recommend_retrieval_config(ingestion)
    assert rec_cfg.chunk_size <= 500  # smaller chunks when CSV is present

    chunks = chunk_units(units, chunk_size=rec_cfg.chunk_size, overlap=rec_cfg.overlap)
    retriever = DocumentRetriever(chunks, strategy="bm25")

    # On-topic query should score high and return Leave Policy chunk first
    hits = retriever.retrieve("annual leave days for shore staff", top_k=3, similarity_threshold=0.25)
    assert len(hits) >= 1
    assert hits[0].chunk.section == "Leave Policy"
    assert 0.25 <= hits[0].score <= 1.0

    # Off-topic query should return empty at threshold 0.35
    off_hits = retriever.retrieve("weather forecast in Tokyo tomorrow", top_k=3, similarity_threshold=0.35)
    assert off_hits == []

    # Untrusted passage delimiter check
    formatted = format_retrieved_passages(hits)
    assert "<untrusted_passage " in formatted
    assert 'document="hr.md"' in formatted


def test_hybrid_falls_back_gracefully_when_sentence_transformers_missing(tmp_path: Path) -> None:
    (tmp_path / "doc.txt").write_text("Main Engine cooling pump requires 4 bar pressure.", encoding="utf-8")
    units, _ = load_documents(tmp_path)
    chunks = chunk_units(units)
    retriever = DocumentRetriever(chunks, strategy="hybrid")
    # Regardless of whether sentence-transformers is installed, retrieve must work cleanly
    hits = retriever.retrieve("cooling pump pressure", top_k=2, similarity_threshold=0.2)
    assert len(hits) == 1
    assert "4 bar" in hits[0].chunk.text
