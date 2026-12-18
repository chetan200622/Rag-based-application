"""
LLM access layer.

Wraps langchain-groq's ChatGroq with lightweight rate-limit and JSON-validation
backoff so free-tier Groq RPM limits (429) and occasional structured-output hiccups
are handled gracefully without paid dependencies.
"""
import asyncio
from functools import lru_cache
from typing import Any

from langchain_groq import ChatGroq

from app.config import settings
from app.logging_config import logger


@lru_cache
def get_llm(temperature: float = 0.0) -> ChatGroq:
    """Return a cached ChatGroq client."""
    return ChatGroq(
        model=settings.groq_model,
        temperature=temperature,
        api_key=settings.groq_api_key,
        max_retries=1,
    )


async def invoke_with_backoff(runnable: Any, messages: Any, max_attempts: int = 3) -> Any:
    """Invoke an async LangChain runnable with bounded backoff on 429 and JSON errors."""
    delay = 3.0
    for attempt in range(1, max_attempts + 1):
        try:
            logger.info(f"LLM invoke attempt={attempt} model={settings.groq_model}")
            return await runnable.ainvoke(messages)
        except Exception as exc:
            msg = str(exc).lower()
            is_rate_limit = "429" in msg or "rate_limit" in msg or "rate limit" in msg
            is_json_err = (
                "json_validate_failed" in msg
                or "failed to validate json" in msg
                or "output_parsing_failure" in msg
                or "failed to parse" in msg
            )
            if is_rate_limit and attempt < max_attempts:
                logger.warning(f"Groq rate limit hit (attempt {attempt}/{max_attempts}); retrying in {delay:.1f}s")
                await asyncio.sleep(delay)
                delay *= 2.0
                continue
            if is_json_err and attempt < max_attempts:
                logger.warning(f"Groq json_validate_failed (attempt {attempt}/{max_attempts}); retrying")
                await asyncio.sleep(0.5)
                continue
            raise
