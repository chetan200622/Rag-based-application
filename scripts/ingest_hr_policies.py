"""
Idempotent CLI script to ingest all HR policy PDFs in intellihr_data/knowledge_base/.

Run with:  python -m scripts.ingest_hr_policies
"""
import asyncio

from app.logging_config import logger
from db.bootstrap import init_schema
from ingestion.pdf_ingestor import ingest_knowledge_base_directory


async def main() -> None:
    await init_schema()
    results = await ingest_knowledge_base_directory()
    total = sum(r["chunks_ingested"] for r in results)
    for r in results:
        logger.info(
            f"{r['filename']}: {r['chunks_ingested']} chunks "
            f"(replaced_previous={r['replaced_previous']})"
        )
    logger.info(f"Completed HR knowledge base ingestion: {len(results)} PDFs, {total} total chunks.")


if __name__ == "__main__":
    asyncio.run(main())
