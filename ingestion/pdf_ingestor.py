"""
Async ingestion pipeline: page-by-page & section-aware load -> chunk -> embed -> pgvector.

Supports PDF, TXT, and MD. Reads document_manifest.json (when present) to enrich
policy chunks with document_id, title, version, effective_date, classification,
section_id, section_title, and page number for accurate source citations.
"""
import asyncio
import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from langchain_text_splitters import RecursiveCharacterTextSplitter
from pypdf import PdfReader

from app.config import settings
from app.logging_config import logger
from db.vector_repository import delete_source, store_documents_bulk

_SECTION_RE = re.compile(r"^(\d+\.\d+)\s+(.+?)\s*$")
_BOILERPLATE_PATTERNS = (
    re.compile(r"^ASTERBRIDGE TECHNOLOGIES FICTIONAL DEMO POLICY\s*$", re.IGNORECASE),
    re.compile(r"^HR-\d+\s*\|\s*Version\s+[\d.]+\s*\|\s*Effective\s+.*$", re.IGNORECASE),
    re.compile(r"^People Operations\s*\|\s*Synthetic training corpus.*$", re.IGNORECASE),
)


@lru_cache
def _load_manifest() -> Dict[str, Dict[str, Any]]:
    base = Path(settings.intellihr_data_dir)
    if not base.is_absolute():
        base = Path(__file__).resolve().parent.parent / base
    manifest_path = base / "document_manifest.json"
    if not manifest_path.exists():
        return {}
    try:
        items = json.loads(manifest_path.read_text(encoding="utf-8"))
        return {entry["filename"]: entry for entry in items if "filename" in entry}
    except Exception:
        logger.warning(f"Failed to parse document manifest at {manifest_path}")
        return {}


def reload_manifest() -> Dict[str, Dict[str, Any]]:
    """Clear the cached manifest so targeted re-indexing picks up updated versions."""
    _load_manifest.cache_clear()
    return _load_manifest()


def _clean_page_lines(raw_text: str, doc_title: str = "") -> List[str]:
    lines: List[str] = []
    for raw in (raw_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if doc_title and line.lower() == doc_title.lower():
            continue
        if any(pat.match(line) for pat in _BOILERPLATE_PATTERNS):
            continue
        lines.append(line)
    return lines


def _extract_pdf_sections(
    file_path: str,
    source: str,
    manifest_meta: Dict[str, Any],
    chunk_size: int,
    chunk_overlap: int,
) -> List[Dict[str, Any]]:
    reader = PdfReader(file_path)
    doc_id = manifest_meta.get("document_id", "")
    title = manifest_meta.get("title") or source
    splitter = RecursiveCharacterTextSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)

    chunks: List[Dict[str, Any]] = []
    for page_num, page in enumerate(reader.pages, start=1):
        lines = _clean_page_lines(page.extract_text() or "", doc_title=title)
        sections: List[Dict[str, Any]] = []
        current_sec_id = ""
        current_sec_title = ""
        current_body: List[str] = []

        def flush_section() -> None:
            text = " ".join(current_body).strip()
            if text:
                sections.append(
                    {
                        "section_id": current_sec_id,
                        "section_title": current_sec_title,
                        "text": text,
                    }
                )

        for line in lines:
            m = _SECTION_RE.match(line)
            if m:
                flush_section()
                current_sec_id = m.group(1)
                current_sec_title = m.group(2)
                current_body = []
            else:
                current_body.append(line)
        flush_section()

        # Fallback if a PDF has no numbered X.Y headings
        if not sections and lines:
            sections.append({"section_id": "", "section_title": "", "text": " ".join(lines)})

        for sec in sections:
            body_text = sec["text"]
            sub_chunks = (
                [body_text]
                if len(body_text) <= max(chunk_size, 1600)
                else [c for c in splitter.split_text(body_text) if c.strip()]
            )
            for sub in sub_chunks:
                header_parts = [p for p in (doc_id, title) if p]
                sec_label = (
                    f"Section {sec['section_id']}: {sec['section_title']}"
                    if sec["section_id"]
                    else sec["section_title"]
                )
                if sec_label:
                    header_parts.append(sec_label)
                header_parts.append(f"Page {page_num}")
                formatted = f"[{' | '.join(header_parts)}]\n{sub}"

                chunks.append(
                    {
                        "content": formatted,
                        "page": page_num,
                        "section_id": sec["section_id"],
                        "section_title": sec["section_title"],
                    }
                )
    return chunks


def _extract_plain_chunks(file_path: str, chunk_size: int, chunk_overlap: int) -> List[Dict[str, Any]]:
    text = Path(file_path).read_text(encoding="utf-8", errors="ignore")
    splitter = RecursiveCharacterTextSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    return [
        {"content": c, "page": 1, "section_id": "", "section_title": ""}
        for c in splitter.split_text(text)
        if c.strip()
    ]


def _load_and_split(
    file_path: str,
    source: str,
    manifest_meta: Dict[str, Any],
    chunk_size: int,
    chunk_overlap: int,
) -> List[Dict[str, Any]]:
    if Path(file_path).suffix.lower() == ".pdf":
        return _extract_pdf_sections(file_path, source, manifest_meta, chunk_size, chunk_overlap)
    return _extract_plain_chunks(file_path, chunk_size, chunk_overlap)


async def ingest_pdf(
    file_path: str,
    source_name: Optional[str] = None,
    chunk_size: int = 1000,
    chunk_overlap: int = 200,
    uploaded_by: Optional[str] = None,
) -> int:
    """Ingest one file and return the number of chunks stored."""
    source = source_name or Path(file_path).name
    manifest = _load_manifest()
    meta = manifest.get(source, {})

    chunk_items = await asyncio.to_thread(
        _load_and_split, file_path, source, meta, chunk_size, chunk_overlap
    )
    if not chunk_items:
        raise ValueError(f"{source}: no readable text content found.")
    payload = [
        {
            "content": item["content"],
            "metadata": {
                "source": source,
                "filename": source,
                "document_id": meta.get("document_id", ""),
                "title": meta.get("title", source),
                "version": meta.get("version", ""),
                "effective_date": meta.get("effective_date", ""),
                "classification": meta.get("classification", "internal"),
                "page": item["page"],
                "section_id": item["section_id"],
                "section_title": item["section_title"],
                "chunk_index": i,
                "uploaded_by": uploaded_by,
            },
        }
        for i, item in enumerate(chunk_items)
    ]
    ids = await store_documents_bulk(payload)
    logger.info(f"Ingested {len(ids)} chunks from {source}")
    return len(ids)


async def reingest_policy_files(
    filenames: List[str],
    kb_dir: Optional[Path] = None,
    uploaded_by: str = "HR Admin",
) -> List[Dict[str, Any]]:
    """Re-index only the specified policy PDF filenames, replacing their old chunks."""
    if kb_dir is None:
        base = Path(settings.intellihr_data_dir)
        if not base.is_absolute():
            base = Path(__file__).resolve().parent.parent / base
        kb_dir = base / "knowledge_base"
    reload_manifest()
    results: List[Dict[str, Any]] = []
    for name in filenames:
        pdf_path = kb_dir / name
        if not pdf_path.exists():
            raise FileNotFoundError(f"Policy file not found: {pdf_path}")
        started = datetime.now(timezone.utc)
        count = await ingest_pdf(str(pdf_path), source_name=pdf_path.name, uploaded_by=uploaded_by)
        replaced_chunks = await delete_source(pdf_path.name, before=started)
        results.append(
            {
                "filename": pdf_path.name,
                "chunks_ingested": count,
                "removed_old_chunks": replaced_chunks,
                "replaced_previous": replaced_chunks > 0,
            }
        )
    return results


async def ingest_knowledge_base_directory(
    kb_dir: Optional[Path] = None,
    uploaded_by: str = "HR Admin",
) -> List[Dict[str, Any]]:
    """Idempotently ingest all PDFs inside the knowledge_base/ directory only."""
    if kb_dir is None:
        base = Path(settings.intellihr_data_dir)
        if not base.is_absolute():
            base = Path(__file__).resolve().parent.parent / base
        kb_dir = base / "knowledge_base"
    if not kb_dir.exists():
        raise FileNotFoundError(f"Knowledge base directory not found: {kb_dir}")

    reload_manifest()
    results: List[Dict[str, Any]] = []
    for pdf_path in sorted(kb_dir.glob("*.pdf")):
        started = datetime.now(timezone.utc)
        count = await ingest_pdf(str(pdf_path), source_name=pdf_path.name, uploaded_by=uploaded_by)
        replaced_chunks = await delete_source(pdf_path.name, before=started)
        results.append(
            {
                "filename": pdf_path.name,
                "chunks_ingested": count,
                "replaced_previous": replaced_chunks > 0,
            }
        )
    return results
