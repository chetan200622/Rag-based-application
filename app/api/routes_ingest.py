"""Knowledge base: upload/replace documents (HR Admin), list, view original PDF, and remove."""
import mimetypes
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

from app.api.schemas import IngestResponse
from app.config import settings
from app.security import get_current_user, require_roles
from db.models import User
from db.vector_repository import delete_source, list_sources
from ingestion.pdf_ingestor import ingest_pdf

router = APIRouter(tags=["ingest"])

_ALLOWED = {".pdf", ".txt", ".md"}
_MAX_BYTES = 15 * 1024 * 1024


def _data_root() -> Path:
    base = Path(settings.intellihr_data_dir)
    if not base.is_absolute():
        base = Path(__file__).resolve().parent.parent.parent / base
    return base.resolve()


def _kb_dir() -> Path:
    return (_data_root() / "knowledge_base").resolve()


def _uploads_dir() -> Path:
    p = (_data_root() / "uploads").resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_filename(name: str) -> str:
    """Strip any directory components and reject path traversal attempts."""
    raw = (name or "").strip()
    if not raw or ".." in raw or "/" in raw or "\\" in raw or "\x00" in raw:
        raise HTTPException(400, "Invalid document identifier.")
    clean = Path(raw).name
    if not clean or clean != raw:
        raise HTTPException(400, "Invalid document identifier.")
    return clean


def _find_original_file(identifier: str) -> Optional[Path]:
    """Locate an original document strictly inside `uploads/` or `knowledge_base/`."""
    safe = _safe_filename(identifier)
    search_dirs = (_uploads_dir(), _kb_dir())

    # 1. Exact filename match
    for d in search_dirs:
        candidate = (d / safe).resolve()
        if candidate.parent == d and candidate.is_file() and candidate.suffix.lower() in _ALLOWED:
            return candidate

    # 2. Policy ID prefix match (e.g. "HR-01" -> "HR-01_leave_policy.pdf")
    low = safe.lower()
    if low.startswith("hr-") and len(low) <= 6:
        for d in search_dirs:
            if not d.exists():
                continue
            for p in sorted(d.iterdir()):
                if p.is_file() and p.resolve().parent == d and p.suffix.lower() in _ALLOWED:
                    if p.name.lower().startswith(f"{low}_") or p.stem.lower() == low:
                        return p.resolve()
    return None


@router.post("/ingest", response_model=List[IngestResponse])
async def ingest(files: List[UploadFile] = File(...), user: User = Depends(require_roles("hr_admin"))):
    """Ingest once, available to everyone. Uploading a file whose name already exists
    replaces the old version (new chunks go in first, then the old ones are removed).
    Original files are persisted in `intellihr_data/uploads/` for authenticated viewing."""
    responses: List[IngestResponse] = []
    for upload in files:
        name = _safe_filename(upload.filename or "document.pdf")
        suffix = Path(name).suffix.lower()
        if suffix not in _ALLOWED:
            raise HTTPException(400, f"{name}: only PDF, TXT and MD files are supported.")
        data = await upload.read()
        if not data or not data.strip():
            raise HTTPException(400, f"{name}: file is empty.")
        if len(data) > _MAX_BYTES:
            raise HTTPException(413, f"{name} is larger than 15 MB.")
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(data)
            tmp_path = tmp.name
        started = datetime.now(timezone.utc)
        try:
            count = await ingest_pdf(tmp_path, source_name=name, uploaded_by=user.name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, f"{name}: failed to parse document content.") from exc
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

        # Persist original file only after ingestion succeeds so failed replacements never clobber it.
        if count > 0:
            dest = (_uploads_dir() / name).resolve()
            if dest.parent == _uploads_dir():
                dest.write_bytes(data)

        replaced = (await delete_source(name, before=started) > 0) if count > 0 else False
        responses.append(IngestResponse(filename=name, chunks_ingested=count, replaced=replaced))
    return responses


@router.get("/documents")
async def documents(_: User = Depends(get_current_user)) -> dict:
    items = await list_sources()
    for it in items:
        src = it.get("source") or ""
        pid = it.get("document_id") or ""
        has_file = False
        try:
            has_file = bool(_find_original_file(src) or (pid and _find_original_file(pid)))
        except HTTPException:
            has_file = False
        it["file_available"] = has_file
    return {"documents": items}


@router.get("/documents/{source}/file")
async def view_document_file(source: str, _: User = Depends(get_current_user)) -> FileResponse:
    """Serve the original policy PDF/TXT/MD securely to authenticated users."""
    path = _find_original_file(source)
    if not path:
        raise HTTPException(404, f"Original file for '{source}' is not available.")
    mime_map = {
        ".pdf": "application/pdf",
        ".txt": "text/plain; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
    }
    media_type = mime_map.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Content-Disposition": f'inline; filename="{path.name}"'},
    )


@router.delete("/documents")
async def remove_document(source: str, _: User = Depends(require_roles("hr_admin"))) -> dict:
    deleted = await delete_source(source)
    # Remove stored upload copy (never delete built-in knowledge_base seed PDFs).
    try:
        safe = _safe_filename(source)
        up_path = (_uploads_dir() / safe).resolve()
        if up_path.parent == _uploads_dir() and up_path.is_file():
            up_path.unlink()
    except HTTPException:
        pass
    return {"deleted_chunks": deleted}
