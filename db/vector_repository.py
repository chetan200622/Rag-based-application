"""
Async repository for document/vector operations (hybrid pgvector + lexical +
cross-reference search) over the single enterprise knowledge base.
"""
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from langchain_core.documents import Document as LCDocument
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.embeddings import embed_query
from db.models import Document
from db.session import get_session

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-.][a-z0-9]+)*")
_POLICY_ID_RE = re.compile(r"\b(HR-\d{2})\b", re.IGNORECASE)
_SEC_REF_RE = re.compile(r"\bsection\s+(\d+\.\d+)\b", re.IGNORECASE)

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for",
    "from", "how", "i", "if", "in", "is", "it", "may", "me", "my", "need", "of",
    "on", "or", "the", "to", "what", "when", "where", "which", "who", "will", "with",
}

_LEXICAL_SYNONYMS: Dict[str, Tuple[str, ...]] = {
    "earned": ("el",),
    "el": ("earned",),
    "sick": ("sl",),
    "sl": ("sick",),
    "casual": ("cl",),
    "cl": ("casual",),
    "wfh": ("remote", "hybrid"),
    "remote": ("wfh",),
    "lwp": ("unpaid",),
}


def _query_terms(query: str) -> List[str]:
    tokens = _TOKEN_RE.findall(query.lower())
    base = [t for t in tokens if len(t) >= 2 and t not in _STOPWORDS]
    expanded: List[str] = []
    seen: Set[str] = set()
    for t in base:
        if t not in seen:
            seen.add(t)
            expanded.append(t)
        for syn in _LEXICAL_SYNONYMS.get(t, ()):
            if syn not in seen:
                seen.add(syn)
                expanded.append(syn)
    return expanded


async def store_document(session: AsyncSession, content: str, metadata: Optional[dict] = None) -> int:
    vector = await embed_query(content)
    doc = Document(content=content, embedding=vector, doc_metadata=metadata or {})
    session.add(doc)
    await session.flush()
    return doc.id


async def store_documents_bulk(content_metadata: List[Dict[str, Any]]) -> List[int]:
    """Embed + insert many chunks in one transaction."""
    ids: List[int] = []
    async with get_session() as session:
        for item in content_metadata:
            doc_id = await store_document(session, content=item["content"], metadata=item.get("metadata"))
            ids.append(doc_id)
    return ids


async def search_documents(
    query: str,
    k: int = 6,
    policy_ids: Optional[List[str]] = None,
) -> List[LCDocument]:
    """Hybrid pgvector semantic search + precise lexical + related-section retrieval."""
    query_vector = await embed_query(query)
    candidate_limit = max(k * 4, 20)
    terms = _query_terms(query)
    explicit_pids = {p.upper() for p in (policy_ids or [])} | {
        m.upper() for m in _POLICY_ID_RE.findall(query)
    }

    async with get_session() as session:
        stmt = select(Document, Document.embedding.l2_distance(query_vector).label("dist"))
        if explicit_pids:
            stmt = stmt.where(Document.doc_metadata["document_id"].as_string().in_(sorted(explicit_pids)))
        vec_rows = (await session.execute(stmt.order_by("dist").limit(candidate_limit))).all()

        if not vec_rows and explicit_pids:
            vec_rows = (
                await session.execute(
                    select(Document, Document.embedding.l2_distance(query_vector).label("dist"))
                    .order_by("dist")
                    .limit(candidate_limit)
                )
            ).all()

        lex_rows: List[Document] = []
        if terms:
            lex_stmt = (
                select(Document)
                .where(
                    text(
                        "to_tsvector('english', content) @@ websearch_to_tsquery('english', :q)"
                    )
                )
                .params(q=query)
                .limit(10)
            )
            lex_rows = list((await session.execute(lex_stmt)).scalars().all())

        scored: Dict[int, Dict[str, Any]] = {}
        for rank, (row, dist) in enumerate(vec_rows):
            sem_score = 1.0 / (1.0 + float(dist))
            scored[row.id] = {"row": row, "score": sem_score + (0.12 / (rank + 1))}

        for rank, row in enumerate(lex_rows):
            entry = scored.setdefault(row.id, {"row": row, "score": 0.0})
            entry["score"] += 0.25 + (0.10 / (rank + 1))

        if terms:
            for entry in scored.values():
                row = entry["row"]
                meta = row.doc_metadata or {}
                low = row.content.lower()
                hits = sum(1 for t in terms if re.search(rf"\b{re.escape(t)}\b", low))
                if hits:
                    entry["score"] += 0.06 * (hits / len(terms)) + 0.02 * min(hits, 4)
                sec_title = (meta.get("section_title") or "").lower()
                if "worked example" not in sec_title:
                    entry["score"] += 0.025
                if explicit_pids and (meta.get("document_id") or "").upper() in explicit_pids:
                    entry["score"] += 0.15

        prelim = sorted(scored.values(), key=lambda e: e["score"], reverse=True)

        # Related-section expansion (0 LLM calls): resolve explicit `section X.Y` links
        # and foundational eligibility / approval-matrix sections from top matched policies.
        if prelim:
            top_score = prelim[0]["score"]
            top_meta = prelim[0]["row"].doc_metadata or {}
            top_doc_id = top_meta.get("document_id") or ""
            top_docs = {
                (e["row"].doc_metadata or {}).get("document_id") or ""
                for e in prelim[:4]
            }
            wanted_secs: Set[str] = set()
            for e in prelim[:3]:
                for m in _SEC_REF_RE.findall(e["row"].content):
                    wanted_secs.add(m)
            if top_doc_id.startswith("HR-"):
                doc_num = top_doc_id.split("-")[1].lstrip("0") or "1"
                wanted_secs.add(f"{doc_num}.1")
            if "HR-11" in top_docs or (
                "HR-01" in top_docs
                and any(t in {"el", "earned", "lwp", "approval", "approve", "approves", "approver"} for t in terms)
            ):
                wanted_secs.add("11.2")

            if wanted_secs:
                ref_rows = (
                    await session.execute(
                        select(Document).where(
                            Document.doc_metadata["section_id"].as_string().in_(sorted(wanted_secs))
                        )
                    )
                ).scalars().all()
                for row in ref_rows:
                    if row.id not in scored:
                        scored[row.id] = {"row": row, "score": max(0.55, top_score - 0.08)}
                    else:
                        scored[row.id]["score"] += 0.08

    ranked = sorted(scored.values(), key=lambda e: e["score"], reverse=True)[:k]
    return [
        LCDocument(page_content=e["row"].content, metadata=e["row"].doc_metadata or {})
        for e in ranked
    ]


async def list_sources() -> List[Dict[str, Any]]:
    """Distinct ingested files with chunk counts and manifest metadata."""
    async with get_session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT metadata->>'source' AS source, "
                    "count(*) AS chunks, "
                    "max(created_at) AS added, "
                    "max(metadata->>'uploaded_by') AS uploaded_by, "
                    "max(metadata->>'document_id') AS document_id, "
                    "max(metadata->>'title') AS title, "
                    "max(metadata->>'version') AS version, "
                    "max(metadata->>'effective_date') AS effective_date "
                    "FROM documents GROUP BY 1 ORDER BY added DESC"
                )
            )
        ).all()
    return [
        {
            "source": r.source or "unknown",
            "chunks": r.chunks,
            "added": r.added.isoformat() if r.added else None,
            "uploaded_by": r.uploaded_by,
            "document_id": r.document_id or "",
            "title": r.title or r.source or "unknown",
            "version": r.version or "",
            "effective_date": r.effective_date or "",
        }
        for r in rows
    ]


async def delete_source(source: str, before: Optional[datetime] = None) -> int:
    """Remove a document's chunks. With `before`, only chunks older than that moment go."""
    sql = "DELETE FROM documents WHERE metadata->>'source' = :s"
    params: Dict[str, Any] = {"s": source}
    if before is not None:
        sql += " AND created_at < :before"
        params["before"] = before
    async with get_session() as session:
        res = await session.execute(text(sql), params)
        return res.rowcount or 0
