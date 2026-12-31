"""
LLM access layer with environment-driven primary + fallback model selection,
error classification, bounded backoff, and secret-free per-request observability.

Primary:  GROQ_PRIMARY_MODEL or GROQ_MODEL (default: openai/gpt-oss-120b)
Fallback: GROQ_FALLBACK_MODEL (default: openai/gpt-oss-20b)
"""
import asyncio
from contextvars import ContextVar, Token
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple, Type

from langchain_groq import ChatGroq
from pydantic import BaseModel

from app.config import settings
from app.logging_config import logger


class LLMUnavailableError(RuntimeError):
    """Raised when primary (and fallback, if eligible) LLM models cannot fulfill a call."""

    def __init__(self, message: str, *, status_code: int = 503, category: str = "unavailable"):
        super().__init__(message)
        self.status_code = status_code
        self.category = category


_TRACE_VAR: ContextVar[Optional[Dict[str, Any]]] = ContextVar("ihr_llm_trace", default=None)


def begin_llm_trace() -> Tuple[Dict[str, Any], Token]:
    trace: Dict[str, Any] = {
        "llm_calls": 0,
        "models_used": [],
        "fallback_used": False,
        "fallback_reason": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "attempts": [],
    }
    token = _TRACE_VAR.set(trace)
    return trace, token


def end_llm_trace(token: Token) -> None:
    _TRACE_VAR.reset(token)


def get_llm_trace() -> Optional[Dict[str, Any]]:
    return _TRACE_VAR.get()


def _record_trace(
    *,
    model: str,
    ok: bool,
    fallback: bool = False,
    reason: Optional[str] = None,
    response: Any = None,
) -> None:
    trace = _TRACE_VAR.get()
    if trace is None:
        return
    if ok:
        trace["llm_calls"] += 1
        if model not in trace["models_used"]:
            trace["models_used"].append(model)
    if fallback:
        trace["fallback_used"] = True
        if reason and not trace["fallback_reason"]:
            trace["fallback_reason"] = reason
    usage = getattr(response, "usage_metadata", None) or {}
    if isinstance(usage, dict):
        trace["input_tokens"] += int(usage.get("input_tokens") or 0)
        trace["output_tokens"] += int(usage.get("output_tokens") or 0)
    trace["attempts"].append({"model": model, "ok": ok, "fallback": fallback, "reason": reason})


def classify_llm_error(exc: Exception) -> str:
    """Classify an LLM exception into fallback-eligible vs non-fallback categories.

    Returns one of:
      'auth'        -> invalid key / 401 / 403 (NO retry, NO fallback)
      'bad_request' -> invalid request / validation / permission (NO retry, NO fallback)
      'daily_quota' -> TPD / RPD daily limit reached (NO repeat primary retries -> immediate fallback)
      'rate_limit'  -> HTTP 429 RPM/TPM transient rate limit (bounded retry then fallback)
      'json'        -> structured output / json validation failure (1 retry then fallback)
      'transient'   -> timeout / 5xx / connection / unavailable (bounded retry then fallback)
    """
    if isinstance(exc, (PermissionError,)):
        return "auth"
    if isinstance(exc, (ValueError, TypeError)) and "json" not in str(exc).lower():
        return "bad_request"

    status = getattr(exc, "status_code", None)
    msg = str(exc).lower()

    if status in (401, 403) or any(
        k in msg for k in ("invalid_api_key", "invalid api key", "authentication", "unauthorized", "permission denied")
    ):
        return "auth"

    if any(
        k in msg
        for k in (
            "json_validate_failed",
            "failed to validate json",
            "output_parsing_failure",
            "failed to parse",
        )
    ):
        return "json"

    if status == 400 or "invalid_request_error" in msg or "unprocessable" in msg:
        return "bad_request"

    if any(
        k in msg
        for k in (
            "tokens per day",
            "requests per day",
            "daily limit",
            "daily quota",
            "quota exceeded",
            "quota exhausted",
            "tpd",
            "rpd",
        )
    ):
        return "daily_quota"

    if status == 429 or any(k in msg for k in ("429", "rate_limit", "rate limit", "too many requests")):
        return "rate_limit"

    if (isinstance(status, int) and status >= 500) or any(
        k in msg
        for k in (
            "timeout",
            "timed out",
            "temporarily unavailable",
            "service unavailable",
            "overloaded",
            "bad gateway",
            "connection error",
            "connecterror",
            "502",
            "503",
            "504",
        )
    ):
        return "transient"

    return "bad_request"


@lru_cache
def get_llm(temperature: float = 0.0, model: Optional[str] = None) -> ChatGroq:
    """Return a cached ChatGroq client for the specified or configured primary model."""
    chosen = (model or settings.primary_llm_model).strip()
    return ChatGroq(
        model=chosen,
        temperature=temperature,
        api_key=settings.groq_api_key,
        max_retries=0,  # bounded retries & fallback are controlled explicitly below
    )


async def _run_on_model(
    model_name: str,
    messages: Any,
    *,
    temperature: float = 0.0,
    structured_schema: Optional[Type[BaseModel]] = None,
    runnable_override: Any = None,
    max_attempts: int = 2,
) -> Any:
    runnable = runnable_override
    if runnable is None:
        base = get_llm(temperature=temperature, model=model_name)
        runnable = base.with_structured_output(structured_schema, method="json_mode") if structured_schema else base

    delay = 1.5
    last_exc: Optional[Exception] = None
    last_cat = "transient"
    for attempt in range(1, max_attempts + 1):
        try:
            logger.info(f"LLM invoke attempt={attempt} model={model_name}")
            res = await runnable.ainvoke(messages)
            _record_trace(model=model_name, ok=True, response=res)
            return res
        except Exception as exc:
            last_exc = exc
            cat = classify_llm_error(exc)
            last_cat = cat
            _record_trace(model=model_name, ok=False, reason=cat)

            if cat in ("auth", "bad_request"):
                # Never retry or fallback on invalid credentials or malformed application requests.
                raise
            if cat == "daily_quota":
                # Daily quota is exhausted — do NOT waste calls retrying primary repeatedly.
                logger.warning(f"Daily quota reached on model={model_name}; skipping primary retries")
                raise
            if attempt < max_attempts:
                sleep_s = 0.4 if cat == "json" else delay
                logger.warning(f"LLM {cat} on model={model_name} (attempt {attempt}/{max_attempts}); retrying in {sleep_s:.1f}s")
                await asyncio.sleep(sleep_s)
                delay *= 2.0
                continue
            raise

    assert last_exc is not None
    raise last_exc


async def _invoke_core(
    messages: Any,
    *,
    temperature: float = 0.0,
    structured_schema: Optional[Type[BaseModel]] = None,
    runnable: Any = None,
    max_attempts_primary: int = 2,
) -> Any:
    primary = settings.primary_llm_model
    fallback = settings.fallback_llm_model

    try:
        return await _run_on_model(
            primary,
            messages,
            temperature=temperature,
            structured_schema=structured_schema,
            runnable_override=runnable,
            max_attempts=max_attempts_primary,
        )
    except Exception as primary_exc:
        cat = classify_llm_error(primary_exc)
        if cat in ("auth", "bad_request"):
            raise
        if not fallback:
            raise LLMUnavailableError(
                "The AI assistant is temporarily unavailable. Please try again shortly.",
                status_code=429 if cat in ("rate_limit", "daily_quota") else 503,
                category=cat,
            ) from primary_exc

        logger.warning(f"Falling back from primary={primary} to fallback={fallback} (reason={cat})")
        try:
            fb_res = await _run_on_model(
                fallback,
                messages,
                temperature=temperature,
                structured_schema=structured_schema,
                runnable_override=None,
                max_attempts=2,
            )
            trace = _TRACE_VAR.get()
            if trace is not None:
                trace["fallback_used"] = True
                trace["fallback_reason"] = cat
            return fb_res
        except Exception as fb_exc:
            fb_cat = classify_llm_error(fb_exc)
            if fb_cat == "auth":
                raise fb_exc
            raise LLMUnavailableError(
                "Both primary and fallback AI models are currently unavailable or rate-limited. Please wait a moment and try again.",
                status_code=429 if fb_cat in ("rate_limit", "daily_quota") else 503,
                category=fb_cat,
            ) from fb_exc


async def invoke_llm(
    messages: Any,
    *,
    temperature: float = 0.0,
    max_attempts_primary: int = 2,
) -> Any:
    """Invoke primary chat LLM with bounded backoff and automatic fallback on eligible failures."""
    return await _invoke_core(
        messages,
        temperature=temperature,
        structured_schema=None,
        max_attempts_primary=max_attempts_primary,
    )


async def invoke_llm_structured(
    schema: Type[BaseModel],
    messages: Any,
    *,
    temperature: float = 0.0,
    max_attempts_primary: int = 2,
) -> Any:
    """Invoke primary LLM in JSON structured-output mode with model-aware fallback."""
    return await _invoke_core(
        messages,
        temperature=temperature,
        structured_schema=schema,
        max_attempts_primary=max_attempts_primary,
    )


async def invoke_with_backoff(runnable: Any, messages: Any, max_attempts: int = 2) -> Any:
    """Backward-compatible wrapper supporting arbitrary runnables plus fallback for ChatGroq."""
    if isinstance(runnable, ChatGroq):
        return await _invoke_core(
            messages,
            temperature=getattr(runnable, "temperature", 0.0),
            structured_schema=None,
            runnable=runnable,
            max_attempts_primary=max_attempts,
        )
    primary = settings.primary_llm_model
    return await _run_on_model(
        primary,
        messages,
        runnable_override=runnable,
        max_attempts=max_attempts,
    )
