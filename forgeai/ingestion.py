"""Document ingestion, source-metadata-preserving chunking, and BM25/optional-hybrid retrieval."""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pandas as pd
from docx import Document as DocxDocument
from pydantic import BaseModel, Field
from pypdf import PdfReader
from rank_bm25 import BM25Okapi

from forgeai.schemas import (
    DocumentChunk,
    DocumentInventoryItem,
    IngestionResult,
    RetrievalConfig,
    SkippedFile,
)

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".csv", ".txt", ".md", ".markdown"}

_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "could", "did", "do", "does",
        "for", "from", "had", "has", "have", "how", "i", "if", "in", "into", "is", "it", "its",
        "may", "me", "my", "no", "not", "of", "on", "or", "our", "out", "please", "shall",
        "should", "so", "tell", "that", "the", "their", "them", "then", "there", "these",
        "they", "this", "to", "us", "was", "we", "were", "what", "when", "where", "which",
        "who", "why", "will", "with", "would", "you", "your",
    }
)


@dataclass
class ParsedUnit:
    """Intermediate extracted unit (page, section, or CSV row) before chunking."""

    document: str
    file_type: str
    text: str
    page: int | None = None
    section: str | None = None
    row_id: int | None = None


class RetrievedChunk(BaseModel):
    """Chunk paired with normalized relevance score and citation label."""

    chunk: DocumentChunk
    score: float = Field(..., ge=0.0, le=1.0)
    raw_bm25: float = 0.0
    term_coverage: float = 0.0
    rank: int = 1

    def location_label(self) -> str:
        parts: list[str] = []
        if self.chunk.page is not None:
            parts.append(f"page {self.chunk.page}")
        if self.chunk.row_id is not None:
            parts.append(f"row {self.chunk.row_id}")
        elif self.chunk.row_range:
            parts.append(f"rows {self.chunk.row_range}")
        if self.chunk.section:
            parts.append(f"section '{self.chunk.section}'")
        return ", ".join(parts) if parts else "full text"


def tokenize(text: str, drop_stopwords: bool = False) -> list[str]:
    """Tokenize text into lowercase alphanumeric/code tokens for BM25."""
    tokens = re.findall(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*", text.lower())
    if not drop_stopwords:
        return tokens
    filtered = [t for t in tokens if t not in _STOPWORDS and len(t) > 1]
    return filtered or tokens


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:32] or "sec"


def _split_text_with_overlap(text: str, chunk_size: int, overlap: int) -> list[str]:
    """Split text cleanly at sentence/word boundaries with character overlap."""
    clean = re.sub(r"\r\n?", "\n", text).strip()
    if not clean:
        return []
    if len(clean) <= chunk_size:
        return [clean]

    effective_overlap = min(overlap, max(0, chunk_size // 2))
    chunks: list[str] = []
    start = 0
    n = len(clean)

    while start < n:
        end = min(n, start + chunk_size)
        if end < n:
            # Prefer breaking on paragraph, sentence, or whitespace boundary
            window = clean[start:end]
            split_pos = max(
                window.rfind("\n\n"),
                window.rfind(". "),
                window.rfind("\n"),
                window.rfind(" "),
            )
            if split_pos > int(chunk_size * 0.45):
                end = start + split_pos + 1
        piece = clean[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        next_start = max(start + 1, end - effective_overlap)
        start = next_start
    return chunks


# ---------------------------------------------------------------------------
# File Parsers
# ---------------------------------------------------------------------------


def _parse_pdf(path: Path, rel_name: str) -> tuple[list[ParsedUnit], list[str], int]:
    warnings: list[str] = []
    units: list[ParsedUnit] = []
    reader = PdfReader(str(path))
    num_pages = len(reader.pages)
    empty_pages = 0

    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if not txt:
            empty_pages += 1
            continue
        units.append(
            ParsedUnit(
                document=rel_name,
                file_type="pdf",
                text=txt,
                page=idx,
            )
        )

    if num_pages > 0 and empty_pages == num_pages:
        warnings.append(
            f"PDF '{rel_name}' has {num_pages} page(s) with no extractable text (possibly scanned/image-only)."
        )
    elif empty_pages > 0:
        warnings.append(
            f"PDF '{rel_name}' has {empty_pages}/{num_pages} page(s) without extractable text."
        )
    return units, warnings, num_pages


def _parse_docx(path: Path, rel_name: str) -> tuple[list[ParsedUnit], list[str], int]:
    doc = DocxDocument(str(path))
    warnings: list[str] = []
    units: list[ParsedUnit] = []
    current_section = "Document Start"
    buffer: list[str] = []

    def _flush() -> None:
        nonlocal buffer
        body = "\n".join(buffer).strip()
        if body:
            units.append(
                ParsedUnit(
                    document=rel_name,
                    file_type="docx",
                    text=body,
                    section=current_section,
                )
            )
        buffer = []

    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        style_name = (para.style.name or "").lower() if para.style else ""
        if "heading" in style_name or "title" in style_name:
            _flush()
            current_section = txt[:120]
        else:
            buffer.append(txt)

    # Also extract table rows cleanly so DOCX tables are not lost
    for t_idx, table in enumerate(doc.tables, start=1):
        rows_txt: list[str] = []
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            if any(cells):
                rows_txt.append(" | ".join(cells))
        if rows_txt:
            units.append(
                ParsedUnit(
                    document=rel_name,
                    file_type="docx",
                    text="\n".join(rows_txt),
                    section=f"Table {t_idx}",
                )
            )

    _flush()
    if not units:
        warnings.append(f"DOCX '{rel_name}' contains no extractable text.")
    return units, warnings, len(units)


def _parse_csv(path: Path, rel_name: str) -> tuple[list[ParsedUnit], list[str], int]:
    warnings: list[str] = []
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    if df.empty:
        warnings.append(f"CSV '{rel_name}' has 0 data rows.")
        return [], warnings, 0

    units: list[ParsedUnit] = []
    cols = [str(c).strip() for c in df.columns]
    for idx, row in df.iterrows():
        row_num = int(idx) + 1  # 1-based data row index
        pairs = [f"{col}: {str(row[col]).strip()}" for col in df.columns if str(row[col]).strip() != ""]
        if not pairs:
            continue
        row_text = f"Row {row_num} | " + " | ".join(pairs)
        units.append(
            ParsedUnit(
                document=rel_name,
                file_type="csv",
                text=row_text,
                row_id=row_num,
                section=", ".join(cols[:4]),
            )
        )
    return units, warnings, len(df)


def _parse_text_or_md(path: Path, rel_name: str, file_type: str) -> tuple[list[ParsedUnit], list[str], int]:
    warnings: list[str] = []
    raw = path.read_text(encoding="utf-8", errors="replace")
    if not raw.strip():
        warnings.append(f"File '{rel_name}' is empty.")
        return [], warnings, 0

    lines = raw.splitlines()
    units: list[ParsedUnit] = []
    current_section = "Overview"
    buffer: list[str] = []

    def _flush() -> None:
        nonlocal buffer
        body = "\n".join(buffer).strip()
        if body:
            units.append(
                ParsedUnit(
                    document=rel_name,
                    file_type=file_type,
                    text=body,
                    section=current_section,
                )
            )
        buffer = []

    for line in lines:
        stripped = line.strip()
        heading_match = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if heading_match:
            _flush()
            current_section = heading_match.group(2).strip()[:120]
        elif file_type == "txt" and stripped.endswith(":") and len(stripped) <= 80 and not stripped.startswith("-"):
            _flush()
            current_section = stripped.rstrip(":")[:120]
        else:
            buffer.append(line)
    _flush()

    if not units and raw.strip():
        units.append(
            ParsedUnit(
                document=rel_name,
                file_type=file_type,
                text=raw.strip(),
                section=current_section,
            )
        )
    return units, warnings, len(units)


# ---------------------------------------------------------------------------
# Ingestion & Chunking
# ---------------------------------------------------------------------------


def load_documents(docs_dir: Path) -> tuple[list[ParsedUnit], IngestionResult]:
    """Scan and parse all supported files in `docs_dir`, skipping corrupt/unsupported ones safely."""
    docs_dir = Path(docs_dir)
    if not docs_dir.exists() or not docs_dir.is_dir():
        return [], IngestionResult(
            docs_dir=str(docs_dir),
            warnings=[f"Documents directory does not exist or is not a directory: {docs_dir}"],
        )

    all_units: list[ParsedUnit] = []
    inventory: list[DocumentInventoryItem] = []
    skipped: list[SkippedFile] = []
    global_warnings: list[str] = []
    total_chars = 0

    files = sorted([p for p in docs_dir.rglob("*") if p.is_file()])
    if not files:
        global_warnings.append(f"No files found in documents folder: {docs_dir}")
        return [], IngestionResult(docs_dir=str(docs_dir), warnings=global_warnings)

    for path in files:
        rel_name = path.relative_to(docs_dir).as_posix()
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            skipped.append(SkippedFile(filename=rel_name, reason=f"Unsupported file type '{ext or 'none'}'"))
            continue

        try:
            size_bytes = path.stat().st_size
            if size_bytes == 0:
                skipped.append(SkippedFile(filename=rel_name, reason="Empty file (0 bytes)"))
                continue

            if ext == ".pdf":
                units, file_warns, unit_count = _parse_pdf(path, rel_name)
                ftype = "pdf"
            elif ext == ".docx":
                units, file_warns, unit_count = _parse_docx(path, rel_name)
                ftype = "docx"
            elif ext == ".csv":
                units, file_warns, unit_count = _parse_csv(path, rel_name)
                ftype = "csv"
            else:
                ftype = "md" if ext in {".md", ".markdown"} else "txt"
                units, file_warns, unit_count = _parse_text_or_md(path, rel_name, ftype)

            global_warnings.extend(file_warns)
            if not units:
                skipped.append(
                    SkippedFile(
                        filename=rel_name,
                        reason="; ".join(file_warns) if file_warns else "No extractable text",
                    )
                )
                continue

            char_count = sum(len(u.text) for u in units)
            total_chars += char_count
            if ftype == "csv":
                preview_text = re.sub(r"\s+", " ", units[0].text).strip()[:280]
            else:
                per_unit_snippets = [
                    re.sub(r"\s+", " ", u.text).strip()[:140] for u in units[:4]
                ]
                preview_text = " ... ".join(s for s in per_unit_snippets if s)[:480]
            inventory.append(
                DocumentInventoryItem(
                    filename=rel_name,
                    file_type=ftype,
                    size_bytes=size_bytes,
                    unit_count=unit_count,
                    char_count=char_count,
                    preview=preview_text,
                    warnings=file_warns,
                )
            )
            all_units.extend(units)
        except Exception as exc:
            reason = f"Failed to parse ({type(exc).__name__}): {exc}"
            skipped.append(SkippedFile(filename=rel_name, reason=reason))
            global_warnings.append(f"Skipped '{rel_name}': {reason}")

    result = IngestionResult(
        docs_dir=str(docs_dir),
        inventory=inventory,
        skipped_files=skipped,
        warnings=global_warnings,
        total_chars=total_chars,
    )
    return all_units, result


def chunk_units(
    units: list[ParsedUnit],
    chunk_size: int = 600,
    overlap: int = 80,
) -> list[DocumentChunk]:
    """Chunk parsed units while strictly preserving page numbers, row IDs, and section headings."""
    chunks: list[DocumentChunk] = []
    per_doc_counter: dict[str, int] = {}

    for unit in units:
        # CSV rows are already atomic structured records; keep each row intact with its exact row_id
        # unless a single row exceeds chunk_size * 2.
        if unit.file_type == "csv" and len(unit.text) <= max(chunk_size * 2, 800):
            pieces = [unit.text]
        else:
            pieces = _split_text_with_overlap(unit.text, chunk_size=chunk_size, overlap=overlap)

        for piece in pieces:
            idx = per_doc_counter.get(unit.document, 0) + 1
            per_doc_counter[unit.document] = idx

            if unit.page is not None:
                loc_tag = f"p{unit.page}"
            elif unit.row_id is not None:
                loc_tag = f"r{unit.row_id}"
            elif unit.section:
                loc_tag = f"s_{_slug(unit.section)}"
            else:
                loc_tag = "u"

            chunk_id = f"{unit.document}::{loc_tag}::c{idx}"
            chunks.append(
                DocumentChunk(
                    chunk_id=chunk_id,
                    document=unit.document,
                    file_type=unit.file_type,
                    text=piece,
                    page=unit.page,
                    section=unit.section,
                    row_id=unit.row_id,
                    row_range=str(unit.row_id) if unit.row_id is not None else None,
                    token_count=len(tokenize(piece)),
                )
            )
    return chunks


def recommend_retrieval_config(ingestion: IngestionResult) -> RetrievalConfig:
    """Choose sensible retrieval defaults from the actual document inventory."""
    if not ingestion.inventory:
        return RetrievalConfig()

    file_types = {item.file_type for item in ingestion.inventory}
    avg_chars_per_unit = sum(item.char_count for item in ingestion.inventory) / max(
        1, sum(item.unit_count for item in ingestion.inventory)
    )

    if "csv" in file_types and len(file_types) == 1:
        chunk_size = 350
        overlap = 0
        top_k = 8
    elif "csv" in file_types:
        chunk_size = 450
        overlap = 60
        top_k = 6
    elif avg_chars_per_unit > 1400:
        chunk_size = 800
        overlap = 120
        top_k = 5
    else:
        chunk_size = 550
        overlap = 80
        top_k = 5

    return RetrievalConfig(
        chunk_size=chunk_size,
        overlap=overlap,
        top_k=top_k,
        strategy="bm25",
        similarity_threshold=0.22,
    )


# ---------------------------------------------------------------------------
# Retriever (BM25 baseline + optional sentence-transformers hybrid)
# ---------------------------------------------------------------------------


def is_sentence_transformers_available() -> bool:
    return importlib.util.find_spec("sentence_transformers") is not None


class DocumentRetriever:
    """BM25 retriever with optional sentence-transformers hybrid scoring and normalized scores."""

    def __init__(
        self,
        chunks: list[DocumentChunk],
        strategy: Literal["bm25", "hybrid"] = "bm25",
        embed_model_name: str = "all-MiniLM-L6-v2",
    ) -> None:
        self.chunks = chunks
        self.requested_strategy = strategy
        self.warnings: list[str] = []

        if strategy == "hybrid" and not is_sentence_transformers_available():
            self.strategy: Literal["bm25", "hybrid"] = "bm25"
            self.warnings.append(
                "Hybrid retrieval requested, but sentence-transformers is not installed; falling back to BM25."
            )
        else:
            self.strategy = strategy

        self._tokenized_corpus = [tokenize(c.text, drop_stopwords=False) for c in chunks]
        self._token_sets = [set(toks) for toks in self._tokenized_corpus]
        self._bm25 = BM25Okapi(self._tokenized_corpus) if chunks else None
        if self._bm25 is not None:
            # Prevent negative/zero IDF on small corpora or terms in >50% of chunks
            self._bm25.idf = {k: max(0.1, float(v)) for k, v in self._bm25.idf.items()}

        self._embed_model: Any = None
        self._chunk_embeddings: Any = None
        if self.strategy == "hybrid" and chunks:
            try:
                from sentence_transformers import SentenceTransformer

                self._embed_model = SentenceTransformer(embed_model_name)
                self._chunk_embeddings = self._embed_model.encode(
                    [c.text for c in chunks], normalize_embeddings=True
                )
            except Exception as exc:
                self.strategy = "bm25"
                self.warnings.append(
                    f"Failed to initialize sentence-transformers ({exc}); using BM25."
                )

    def retrieve(
        self,
        query: str,
        top_k: int = 5,
        similarity_threshold: float = 0.0,
    ) -> list[RetrievedChunk]:
        """Return top-k chunks passing the per-query normalized relevance threshold."""
        if not self.chunks or self._bm25 is None:
            return []

        content_terms = tokenize(query, drop_stopwords=True)
        if not content_terms:
            return []

        raw_scores = self._bm25.get_scores(content_terms)
        pos_scores = [max(0.0, float(s)) for s in raw_scores]
        max_bm25 = max(pos_scores) if pos_scores else 0.0

        dense_scores: list[float] | None = None
        if self.strategy == "hybrid" and self._embed_model is not None and self._chunk_embeddings is not None:
            q_emb = self._embed_model.encode([query], normalize_embeddings=True)[0]
            sims = (self._chunk_embeddings @ q_emb).tolist()
            dense_scores = [max(0.0, min(1.0, (float(s) + 1.0) / 2.0)) for s in sims]

        content_set = set(content_terms)
        scored: list[tuple[float, float, float, int]] = []

        for idx, raw_s in enumerate(pos_scores):
            matched = len(content_set & self._token_sets[idx])
            coverage = matched / len(content_set) if content_set else 0.0

            # Per-query normalized BM25 weighted by content-term coverage so out-of-scope
            # queries matching 1 generic word don't inflate to 1.0.
            rel_bm25 = (raw_s / max_bm25) if max_bm25 > 0.0 else 0.0
            bm25_norm = rel_bm25 * coverage

            if dense_scores is not None:
                final_score = 0.5 * bm25_norm + 0.5 * dense_scores[idx]
            else:
                final_score = bm25_norm

            final_score = round(max(0.0, min(1.0, final_score)), 4)
            if final_score >= similarity_threshold and final_score > 0.0:
                scored.append((final_score, raw_s, coverage, idx))

        scored.sort(key=lambda item: (-item[0], -item[1], item[3]))
        results: list[RetrievedChunk] = []
        for rank, (final_score, raw_s, coverage, idx) in enumerate(scored[:top_k], start=1):
            results.append(
                RetrievedChunk(
                    chunk=self.chunks[idx],
                    score=final_score,
                    raw_bm25=round(raw_s, 4),
                    term_coverage=round(coverage, 4),
                    rank=rank,
                )
            )
        return results


def format_retrieved_passages(results: list[RetrievedChunk]) -> str:
    """Format retrieved chunks inside strict untrusted-data delimiters."""
    if not results:
        return "(No supporting passages retrieved.)"
    blocks: list[str] = []
    for item in results:
        c = item.chunk
        blocks.append(
            f'<untrusted_passage rank="{item.rank}" chunk_id="{c.chunk_id}" '
            f'document="{c.document}" location="{item.location_label()}" score="{item.score:.3f}">\n'
            f"{c.text}\n"
            f"</untrusted_passage>"
        )
    return "\n\n".join(blocks)
