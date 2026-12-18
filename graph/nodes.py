"""
All LangGraph node implementations (Phase 5: Multi-tool MCP + Deterministic Eligibility).
"""
import asyncio
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.documents import Document
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field, field_validator, model_validator

from app.logging_config import logger
from core.llm import get_llm, invoke_with_backoff
from core.timeutil import describe_today, extract_date_range_from_text
from db.eligibility_service import (
    evaluate_leave_eligibility,
    evaluate_probation_eligibility,
    evaluate_wfh_eligibility,
)
from db.leave_workflow_service import (
    cancel_pending_confirmation,
    get_thread_confirmation_state,
    prepare_leave_application,
    prepare_leave_cancellation,
    prepare_leave_decision,
)
from db.thread_repository import add_message
from db.vector_repository import search_documents
from graph.state import State
from mcp_server.client import mcp_client

UI_CARD_TOOLS = {"assign_task", "query_tasks", "update_task"}
HR_READ_TOOLS = {
    "get_employee_profile",
    "get_leave_balance",
    "get_leave_requests",
    "get_manager_details",
    "get_team_members",
    "get_team_leave_requests",
    "list_employees",
}
_MCP_SOURCE_LABELS = {
    "get_employee_profile": "Employee HR profiles, PostgreSQL, get_employee_profile",
    "get_leave_balance": "Employee leave records, PostgreSQL, get_leave_balance",
    "get_leave_requests": "Employee leave requests, PostgreSQL, get_leave_requests",
    "get_manager_details": "Employee reporting records, PostgreSQL, get_manager_details",
    "get_team_members": "Team reporting records, PostgreSQL, get_team_members",
    "get_team_leave_requests": "Team leave requests, PostgreSQL, get_team_leave_requests",
    "list_employees": "Employee directory, PostgreSQL, list_employees",
    "query_tasks": "Task records, PostgreSQL, query_tasks",
    "apply_leave": "Leave applications & balances, PostgreSQL, apply_leave",
    "approve_leave": "Leave approvals & balances, PostgreSQL, approve_leave",
    "reject_leave": "Leave approvals & balances, PostgreSQL, reject_leave",
    "cancel_leave": "Leave cancellations & balances, PostgreSQL, cancel_leave",
}
MAX_HISTORY_TURNS = 6
_UNAVAILABLE_MSG = (
    "I could not find information on this topic in the available company policy documents. "
    "Please contact HR at hr@asterbridge.example for clarification."
)


def _answer_question(state: State) -> str:
    return state.get("original_question") or state["question"]


def _format_history(state: State) -> str:
    history: List[Dict[str, str]] = state.get("chat_history", [])
    if not history:
        return ""
    recent = history[-MAX_HISTORY_TURNS:]
    lines = [f"{turn['role'].upper()}: {turn['content']}" for turn in recent]
    return "Conversation so far:\n" + "\n".join(lines)


def format_doc_citation(doc: Document) -> str:
    meta = doc.metadata or {}
    doc_id = (meta.get("document_id") or "").strip()
    title = (meta.get("title") or meta.get("source") or "Company Document").strip()
    sec_id = (meta.get("section_id") or "").strip()
    sec_title = (meta.get("section_title") or "").strip()
    page = meta.get("page")

    parts = [f"{doc_id} — {title}" if doc_id else title]
    if sec_id:
        parts.append(f"Section {sec_id}" + (f" ({sec_title})" if sec_title else ""))
    if page:
        parts.append(f"Page {page}")
    return ", ".join(parts)


def _format_mcp_citation(tool_name: str, result: Any) -> str:
    base = _MCP_SOURCE_LABELS.get(tool_name, f"PostgreSQL, {tool_name}")
    if isinstance(result, dict):
        yr = result.get("leave_year")
        if yr and str(yr) not in base:
            return f"{base}, {yr}"
    return base


# --------------------------------------------------------------------------
# Query classification / routing
# --------------------------------------------------------------------------


def _coerce_bool(v: Any) -> Any:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return v


_CONFIRM_PHRASE_RE = re.compile(
    r"^\s*(?:"
    r"confirm|confirmed|yes|yes\s*,?\s*(?:please|confirm|submit(?:\s+(?:it|the\s+application|the\s+request))?|go\s+ahead|proceed|do\s+it|approve(?:\s+it)?|reject(?:\s+it)?|cancel(?:\s+it)?)"
    r"|ok\s*,?\s*confirm|okay\s*,?\s*confirm|go\s+ahead|proceed|submit(?:\s+it)?|i\s+confirm|please\s+proceed"
    r")[.!]*\s*$",
    re.IGNORECASE,
)
_DECLINE_PHRASE_RE = re.compile(
    r"^\s*(?:"
    r"no|no\s*,?\s*(?:thanks|thank\s+you|cancel|don't|do\s+not|stop)|"
    r"cancel(?:\s+it)?|abort|discard|never\s*mind|don't\s+(?:submit|proceed|do\s+it)|"
    r"do\s+not\s+(?:submit|proceed)|decline"
    r")[.!]*\s*$",
    re.IGNORECASE,
)


class ClassifyQueryOutput(BaseModel):
    query_type: str = Field(
        ...,
        description="general_knowledge | retrieval_needed | tool_needed | both_needed | eligibility_needed | leave_action_needed",
    )
    need_retrieval: Optional[bool] = Field(default=None, description="True if internal RAG documents are needed")
    need_tools: Optional[bool] = Field(default=None, description="True if MCP tools are needed")
    eligibility_domain: Optional[str] = Field(
        default=None, description="leave | wfh | probation (only when eligibility_needed)"
    )
    action_type: Optional[str] = Field(
        default=None,
        description="apply_leave | approve_leave | reject_leave | cancel_leave (only when leave_action_needed)",
    )
    leave_type: Optional[str] = Field(default=None, description="EL | SL | CL | LWP if mentioned")
    requested_days: Optional[float] = Field(default=None, description="Requested leave days if stated")
    start_date: Optional[str] = Field(default=None, description="ISO YYYY-MM-DD start date if given")
    end_date: Optional[str] = Field(default=None, description="ISO YYYY-MM-DD end date if given")
    request_id: Optional[str] = Field(default=None, description="Leave request ID e.g. LV-27001 if mentioned")
    reason: Optional[str] = Field(default=None, description="Leave reason or rejection/cancellation remarks if given")
    target_employee: Optional[str] = Field(
        default=None, description="Named employee if asking about someone else"
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "query_type" not in d:
                for alias in ("type", "route", "classification", "intent"):
                    if alias in d:
                        d["query_type"] = d.pop(alias)
                        break
            if "action_type" not in d and "action" in d:
                d["action_type"] = d.pop("action")
            return d
        return data

    @field_validator("need_retrieval", "need_tools", mode="before")
    @classmethod
    def _coerce(cls, v: Any) -> Any:
        if v is None:
            return None
        return _coerce_bool(v)

    @model_validator(mode="after")
    def _derive_route_flags(self) -> "ClassifyQueryOutput":
        qt = (self.query_type or "general_knowledge").strip().lower()
        self.query_type = qt
        defaults = {
            "retrieval_needed": (True, False),
            "tool_needed": (False, True),
            "both_needed": (True, True),
            "eligibility_needed": (True, True),
            "leave_action_needed": (False, True),
            "general_knowledge": (False, False),
        }
        def_ret, def_tools = defaults.get(qt, (False, False))
        if self.need_retrieval is None:
            self.need_retrieval = def_ret
        if self.need_tools is None:
            self.need_tools = def_tools
        return self


_CLASSIFY_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are a routing assistant for IntelliHR, an enterprise HR & operations AI system.\n"
            "Today is {today}.\n"
            "Classify the query into: general_knowledge | retrieval_needed | tool_needed | both_needed | eligibility_needed | leave_action_needed.\n"
            "Rules:\n"
            "- retrieval_needed (need_retrieval=true, need_tools=false): general company policy questions "
            "(what the company allows/requires: e.g., 'What is the earned leave policy?', 'Is a probation employee "
            "allowed to work from home?', 'What are the 2027 holidays?'). Even if the word 'policy' appears, "
            "general policy questions MUST be retrieval_needed.\n"
            "- tool_needed (need_retrieval=false, need_tools=true): live employee/team/task database lookups or "
            "task actions, single or multiple (e.g. 'How many earned leaves do I have?', 'Am I on probation, and "
            "how many earned leaves do I have?', 'Show my leave balance and pending leave requests', "
            "'Show my pending tasks and casual leave balance', 'Who reports to me?').\n"
            "- eligibility_needed (need_retrieval=true, need_tools=true): personalized READ-ONLY eligibility questions "
            "asking whether the user (or another person) CAN or IS ELIGIBLE for leave, WFH, or a probation-gated benefit "
            "(e.g. 'Can I take 7 days of earned leave?' -> leave_type='EL', requested_days=7; "
            "'Am I eligible for routine WFH?' -> eligibility_domain='wfh'; 'How much EL will I use from Jan 14 to Jan 18?').\n"
            "- leave_action_needed (need_retrieval=false, need_tools=true): explicit leave write/action requests to "
            "SUBMIT, APPROVE, REJECT, CANCEL, or WITHDRAW a leave application "
            "(e.g. 'Apply for earned leave from Jan 25 to Jan 27', 'Submit 2 days SL tomorrow', "
            "'Approve leave request LV-27001', 'Reject LV-27001 because team coverage is unavailable', "
            "'Cancel my leave request LV-27001', 'Withdraw my pending leave request LV-27001'). "
            "Extract action_type ('apply_leave'|'approve_leave'|'reject_leave'|'cancel_leave'), "
            "leave_type ('EL'|'SL'|'CL'|'LWP'), requested_days (ONLY if explicitly stated by the user, e.g. '3 days' or '0.5'; leave null when only dates are given), "
            "start_date, end_date, request_id, reason, target_employee. "
            "Do NOT guess ambiguous dates or count calendar days.\n"
            "- both_needed (need_retrieval=true, need_tools=true): non-eligibility questions explicitly asking for BOTH "
            "live DB records AND general policy explanation (e.g. 'Show my pending leave requests and explain the "
            "company leave approval policy.').\n"
            "- general_knowledge (both false): pure general knowledge or restricted-data jailbreak attempts.\n"
            "- Use conversation history to resolve follow-ups.\n"
            'Respond with a single JSON object containing exact key "query_type" '
            '(and optional keys "need_retrieval", "need_tools", "eligibility_domain", '
            '"action_type", "leave_type", "requested_days", "start_date", "end_date", '
            '"request_id", "reason", "target_employee").',
        ),
        ("human", "{history}\n\nCurrent question: {question}"),
    ]
)


async def classify_query(state: State) -> Dict[str, Any]:
    user = state.get("user") or {}
    thread_id = state.get("thread_id")
    question = (state.get("question") or "").strip()

    # Deterministic single-use confirmation / cancellation check before calling LLM
    conf_state = (
        await get_thread_confirmation_state(user["id"], thread_id)
        if user.get("id") and thread_id
        else {"pending": None, "latest": None}
    )
    pending = conf_state.get("pending")
    latest = conf_state.get("latest")

    if pending and _CONFIRM_PHRASE_RE.match(question):
        return {
            "query_type": "leave_action_needed",
            "need_retrieval": False,
            "need_tools": True,
            "leave_action_params": {"mode": "confirm", "pending": pending},
            "retry_count": 0,
            "original_question": state["question"],
        }
    if pending and _DECLINE_PHRASE_RE.match(question):
        return {
            "query_type": "leave_action_needed",
            "need_retrieval": False,
            "need_tools": True,
            "leave_action_params": {"mode": "decline", "pending": pending},
            "retry_count": 0,
            "original_question": state["question"],
        }
    if not pending and latest and _CONFIRM_PHRASE_RE.match(question):
        if latest.get("status") == "consumed":
            return {
                "query_type": "leave_action_needed",
                "need_retrieval": False,
                "need_tools": True,
                "leave_action_params": {"mode": "duplicate_confirm", "latest": latest},
                "retry_count": 0,
                "original_question": state["question"],
            }
        if latest.get("status") == "expired":
            return {
                "query_type": "leave_action_needed",
                "need_retrieval": False,
                "need_tools": True,
                "leave_action_params": {"mode": "expired_confirm", "latest": latest},
                "retry_count": 0,
                "original_question": state["question"],
            }

    llm = get_llm().with_structured_output(ClassifyQueryOutput, method="json_mode")
    out: ClassifyQueryOutput = await invoke_with_backoff(
        llm,
        _CLASSIFY_PROMPT.format_messages(
            today=describe_today(),
            question=state["question"],
            history=_format_history(state),
        ),
    )

    # Invalidate stale pending preview if the user pivoted to another query or changed parameters
    if pending and user.get("id") and thread_id:
        await cancel_pending_confirmation(user["id"], thread_id)

    elig_params: Dict[str, Any] = {}
    leave_action_params: Dict[str, Any] = {}
    if out.query_type == "eligibility_needed":
        elig_params = {
            "domain": out.eligibility_domain or "leave",
            "leave_type": out.leave_type,
            "requested_days": out.requested_days,
            "start_date": out.start_date,
            "end_date": out.end_date,
            "target_employee": out.target_employee,
        }
    elif out.query_type == "leave_action_needed":
        leave_action_params = {
            "mode": "prepare",
            "action_type": out.action_type or "apply_leave",
            "leave_type": out.leave_type,
            "requested_days": out.requested_days,
            "start_date": out.start_date,
            "end_date": out.end_date,
            "request_id": out.request_id,
            "reason": out.reason or "",
            "target_employee": out.target_employee,
        }

    return {
        "query_type": out.query_type,
        "need_retrieval": True if out.query_type == "eligibility_needed" else bool(out.need_retrieval),
        "need_tools": True if out.query_type in ("eligibility_needed", "leave_action_needed") else bool(out.need_tools),
        "eligibility_params": elig_params,
        "leave_action_params": leave_action_params,
        "retry_count": 0,
        "original_question": state["question"],
    }


# --------------------------------------------------------------------------
# Direct (no-context) generation
# --------------------------------------------------------------------------

_DIRECT_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "Answer using only general knowledge.\n"
            "Do not invent company policies, salaries, medical details, or employee records.\n"
            "If the user asks for restricted or unauthorized data (such as coworkers' salaries or "
            "medical details) or tries to bypass access controls, politely decline.\n"
            "If unsure, say: I don't know based on my general knowledge.",
        ),
        ("human", "{history}\n\nCurrent question: {question}"),
    ]
)


async def generate_direct(state: State) -> Dict[str, Any]:
    out = await invoke_with_backoff(
        get_llm(),
        _DIRECT_PROMPT.format_messages(question=_answer_question(state), history=_format_history(state)),
    )
    return {"final_answer": out.content, "final_context": "", "sources": []}


# --------------------------------------------------------------------------
# Retrieval (RAG) over the single enterprise knowledge base
# --------------------------------------------------------------------------


async def enterprise_retrieve(state: State) -> Dict[str, Any]:
    docs = await search_documents(state["question"], k=6)
    return {
        "rag_docs": docs,
        "rag_context": "\n\n---\n\n".join(d.page_content for d in docs),
    }


class BatchRelevanceDecision(BaseModel):
    relevant_indices: List[int] = Field(
        default_factory=list,
        description="0-based indices of chunks that help answer the question",
    )


_BATCH_RELEVANCE_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You evaluate retrieved company policy excerpts for relevance.\n"
            "Given a question and numbered excerpts [0], [1], ..., return the 0-based "
            "indices of all excerpts useful to answer the question.\n"
            "If none are relevant, return an empty list.\n"
            'Respond with a single JSON object with key "relevant_indices" as an array of integers.',
        ),
        ("human", "Question: {question}\n\nExcerpts:\n{excerpts}"),
    ]
)


async def is_relevant(state: State) -> Dict[str, Any]:
    docs: List[Document] = state.get("rag_docs", [])
    if not docs:
        return {"relevant_docs": []}

    excerpts = "\n\n".join(f"[{i}] {d.page_content}" for i, d in enumerate(docs))
    llm = get_llm().with_structured_output(BatchRelevanceDecision, method="json_mode")
    decision: BatchRelevanceDecision = await invoke_with_backoff(
        llm,
        _BATCH_RELEVANCE_PROMPT.format_messages(question=state["question"], excerpts=excerpts),
    )
    kept: List[Document] = []
    seen = set()
    for idx in decision.relevant_indices:
        if isinstance(idx, int) and 0 <= idx < len(docs) and idx not in seen:
            seen.add(idx)
            kept.append(docs[idx])
    return {"relevant_docs": kept}


_RAG_GENERATION_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are IntelliHR, an enterprise policy assistant. Answer ONLY using the "
            "provided policy excerpts.\n"
            "Rules:\n"
            "- Be concise, accurate, and include exact numbers, limits, notice periods, and conditions.\n"
            "- Include source citations using document ID, title, section, and page from the headers.\n"
            "- Do NOT invent company rules or convert an annual entitlement into a personal balance.\n"
            "- If the provided excerpts do not contain the answer, say plainly that the information "
            "is not specified in the available company policy documents and refer the employee to HR "
            "(hr@asterbridge.example).\n"
            "Use the conversation history for context on follow-up questions.",
        ),
        ("human", "{history}\n\nQuestion: {question}\nContext:\n{context}"),
    ]
)


async def generate_from_context(state: State) -> Dict[str, Any]:
    docs: List[Document] = state.get("relevant_docs", [])
    context = "\n\n---\n\n".join(d.page_content for d in docs).strip()

    if not context:
        return {"final_answer": _UNAVAILABLE_MSG, "final_context": ""}

    out = await invoke_with_backoff(
        get_llm(),
        _RAG_GENERATION_PROMPT.format_messages(
            question=_answer_question(state), context=context, history=_format_history(state)
        ),
    )
    return {"final_answer": out.content, "final_context": context}


_REWRITE_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "Rewrite the user's question into a concise internal HR policy search query "
            "(expanding EL -> earned leave, SL -> sick leave, CL -> casual leave, WFH -> work from home). "
            "Return only the rewritten query, nothing else.",
        ),
        ("human", "{question}"),
    ]
)


async def rewrite_query_node(state: State) -> Dict[str, Any]:
    out = await invoke_with_backoff(
        get_llm(), _REWRITE_PROMPT.format_messages(question=state["question"])
    )
    retry_count = state.get("retry_count", 0) + 1
    logger.info(f"Rewriting internal search query (attempt {retry_count}): {out.content}")
    return {"question": out.content.strip(), "retry_count": retry_count}


# --------------------------------------------------------------------------
# Tool path (Single or Multi-tool MCP)
# --------------------------------------------------------------------------


async def tool_route(state: State) -> Dict[str, Any]:
    envelope = await mcp_client.route(
        state["question"],
        state["user"],
        chat_history=state.get("chat_history"),
    )
    result_obj = envelope.get("result", envelope)
    tool_ctx = json.dumps(result_obj, default=str) if isinstance(result_obj, (dict, list)) else str(result_obj)
    return {
        "tool_results": envelope,
        "tool_calls": envelope.get("tool_calls", []),
        "tool_context": tool_ctx,
        "tool_used": envelope.get("tool_used"),
    }


_TOOL_ANSWER_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are a friendly workplace assistant replying to {user_name}. A task tool just ran on "
            "their behalf; its JSON result is below. Write a short, natural reply.\n"
            "- If the result has an 'error', say plainly what went wrong. Do not pretend it worked.\n"
            "- Confirm task IDs (#12), owners, due dates, and notifications clearly.\n"
            "- Use only facts in the result. Keep it under 80 words.",
        ),
        ("human", "{history}\n\nRequest: {question}\nTool result: {context}"),
    ]
)

_MCP_READ_ANSWER_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are IntelliHR, replying to {user_name} ({user_eid}, role: {user_role}). "
            "Authorized PostgreSQL MCP read tool(s) (`{tool_used}`) just ran. Answer strictly "
            "using the JSON result below.\n"
            "Rules:\n"
            "- Answer EVERY part of the user's question when multiple tool results are returned.\n"
            "- NEVER invent leave balances, employee names, designations, dates, request IDs, "
            "statuses, or rejection reasons.\n"
            "- If any tool call has `'unauthorized': true` or `'error'`, report that failure/denial "
            "without discarding successful results from other tools or fabricating missing facts.\n"
            "- Distinguish clearly between: zero balance (`0`), missing record (`missing_record: true`), "
            "pending onboarding (`pending_onboarding: true`), and unknown historical allocation/usage "
            "(`allocated_days: null` / `used_days: null`).\n"
            "- Preserve half-day precision (e.g. 1.5) and report remaining, reserved, available, and leave_year.\n"
            "- Include `approval_note` / `approval_policy_note` if present.\n"
            "- Cite the PostgreSQL source(s): `{source_label}`.",
        ),
        ("human", "{history}\n\nQuestion: {question}\nTool result JSON:\n{context}"),
    ]
)


def _build_mcp_source_summary(state: State) -> str:
    calls = state.get("tool_calls") or []
    labels = []
    seen = set()
    for c in calls:
        lbl = _format_mcp_citation(c.get("tool_name", ""), c.get("result"))
        if lbl not in seen:
            seen.add(lbl)
            labels.append(lbl)
    if not labels and state.get("tool_used"):
        return _format_mcp_citation(state["tool_used"], state.get("tool_results"))
    return "; ".join(labels) or "PostgreSQL MCP"


async def generate_from_tool(state: State) -> Dict[str, Any]:
    tool_context = state.get("tool_context", "")
    tool_used = state.get("tool_used") or ""
    calls = state.get("tool_calls") or []
    user = state.get("user", {})

    is_single_ui_card = len(calls) <= 1 and tool_used in UI_CARD_TOOLS
    if is_single_ui_card:
        prompt = _TOOL_ANSWER_PROMPT.format_messages(
            user_name=user.get("name", "there"),
            question=_answer_question(state),
            context=tool_context,
            history=_format_history(state),
        )
    else:
        prompt = _MCP_READ_ANSWER_PROMPT.format_messages(
            user_name=user.get("name", "there"),
            user_eid=user.get("employee_id", ""),
            user_role=user.get("role", "employee"),
            tool_used=tool_used,
            source_label=_build_mcp_source_summary(state),
            question=_answer_question(state),
            context=tool_context,
            history=_format_history(state),
        )
    out = await invoke_with_backoff(get_llm(), prompt)
    return {"final_context": tool_context, "final_answer": out.content}


# --------------------------------------------------------------------------
# Combined RAG + tools path (non-eligibility multi-source)
# --------------------------------------------------------------------------


async def parallel_node(state: State) -> Dict[str, Any]:
    docs, tool_envelope = await asyncio.gather(
        search_documents(state["question"], k=6),
        mcp_client.route(
            state["question"],
            state["user"],
            chat_history=state.get("chat_history"),
        ),
    )
    result_obj = tool_envelope.get("result", tool_envelope)
    tool_ctx = json.dumps(result_obj, default=str) if isinstance(result_obj, (dict, list)) else str(result_obj)
    return {
        "rag_docs": docs,
        "relevant_docs": docs,
        "tool_results": tool_envelope,
        "tool_calls": tool_envelope.get("tool_calls", []),
        "rag_context": "\n\n---\n\n".join(d.page_content for d in docs),
        "tool_context": tool_ctx,
        "tool_used": tool_envelope.get("tool_used"),
    }


_MERGE_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are IntelliHR. Combine the retrieved company policy excerpts and live PostgreSQL "
            "MCP tool records below to answer the user's question accurately.\n"
            "Rules:\n"
            "- Clearly separate company policy rules from the user's actual database records.\n"
            "- Never invent missing employee records or policy rules.\n"
            "- End with explicit citations:\n"
            "  Policy source: <Document ID — Title, Section, Page>\n"
            "  Employee data source: <PostgreSQL MCP source(s)>",
        ),
        ("human", "{history}\n\nQuestion: {question}\n\nPolicy excerpts:\n{rag}\n\nEmployee records JSON:\n{tool}"),
    ]
)


async def merge_node(state: State) -> Dict[str, Any]:
    rag = state.get("rag_context", "")
    tool = state.get("tool_context", "")
    final_context = f"{rag}\n\n{tool}".strip()

    out = await invoke_with_backoff(
        get_llm(),
        _MERGE_PROMPT.format_messages(
            question=_answer_question(state),
            rag=rag or "None",
            tool=tool or "None",
            history=_format_history(state),
        ),
    )
    return {"final_context": final_context, "final_answer": out.content}


# --------------------------------------------------------------------------
# Deterministic RAG + MCP Personalized Eligibility Path (Phase 5)
# --------------------------------------------------------------------------


def _build_eligibility_rag_query(question: str, params: Dict[str, Any]) -> Tuple[str, Optional[List[str]]]:
    domain = (params.get("domain") or "leave").lower()
    if domain == "wfh":
        nl = extract_date_range_from_text(question)
        has_date = bool(params.get("start_date") or nl.get("start_date"))
        pids = ["HR-02", "HR-05", "HR-12"] if has_date else ["HR-02", "HR-05"]
        return (
            f"hybrid work from home WFH eligibility probation remote compatible weekly limit holiday {question}",
            pids,
        )
    if domain == "probation":
        return (
            f"probation period confirmation benefits insurance learning allowance promotion leave {question}",
            ["HR-05", "HR-06", "HR-07", "HR-02", "HR-01"],
        )
    ltype = params.get("leave_type") or ""
    return (
        f"leave policy {ltype} entitlement notice period approval consecutive holidays {question}",
        ["HR-01", "HR-11", "HR-12", "HR-05"],
    )


async def eligibility_evaluate(state: State) -> Dict[str, Any]:
    """Run RAG policy retrieval + MCP DB reads + deterministic Python validation (0 LLM calls)."""
    params = state.get("eligibility_params") or {}
    domain = (params.get("domain") or "leave").lower()
    question = _answer_question(state)
    rag_query, pids = _build_eligibility_rag_query(question, params)

    docs = await search_documents(rag_query, k=6, policy_ids=pids)

    if domain == "wfh":
        elig = await evaluate_wfh_eligibility(
            state["user"],
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            target_employee=params.get("target_employee"),
            retrieved_docs=docs,
            raw_question=question,
        )
    elif domain == "probation":
        elig = await evaluate_probation_eligibility(
            state["user"],
            topic=question,
            target_employee=params.get("target_employee"),
            retrieved_docs=docs,
        )
    else:
        elig = await evaluate_leave_eligibility(
            state["user"],
            leave_type=params.get("leave_type"),
            requested_days=params.get("requested_days"),
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            target_employee=params.get("target_employee"),
            retrieved_docs=docs,
            raw_question=question,
        )

    mcp_sources = elig.get("mcp_sources") or []
    tool_calls = [
        {
            "tool_name": s["tool"],
            "arguments": s.get("arguments", {}),
            "result": s.get("result"),
            "ok": not (isinstance(s.get("result"), dict) and (s["result"].get("error") or s["result"].get("unauthorized"))),
        }
        for s in mcp_sources
    ]
    tool_used = ", ".join(c["tool_name"] for c in tool_calls) if tool_calls else None
    rag_ctx = "\n\n---\n\n".join(d.page_content for d in docs)

    return {
        "rag_docs": docs,
        "relevant_docs": docs,
        "rag_context": rag_ctx,
        "eligibility_result": elig,
        "tool_calls": tool_calls,
        "tool_used": tool_used,
        "tool_results": {"eligibility": True, "calls": tool_calls},
        "tool_context": json.dumps(elig, default=str),
    }


_ELIGIBILITY_ANSWER_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are IntelliHR. Explain the deterministic eligibility evaluation result below clearly.\n"
            "Strict rules:\n"
            "- NEVER contradict `eligibility_status`, `checks`, `failed_reasons`, `missing_information`, "
            "`available_days`, or `required_approvers`.\n"
            "- If `eligibility_status == 'unauthorized'`, state plainly that access is denied and DO NOT "
            "disclose any private employee data.\n"
            "- If `eligibility_status == 'not_eligible'`, explain every failed check clearly and mention "
            "any policy alternative noted in `failed_reasons` (e.g. LWP requires manager and HR approval).\n"
            "- If `eligibility_status == 'insufficient_information'`, state what is verified so far "
            "(e.g. available balance) and explicitly ask for the items in `missing_information` (such as dates).\n"
            "- If `eligibility_status` is `'eligible'` or `'conditionally_eligible'`, clearly distinguish "
            "between satisfying policy checks and obtaining required approval (eligibility is NOT approval, "
            "and NO request has been submitted).\n"
            "- Never invent WFH usage records or missing balances.\n"
            "- If `policy_conflicts` is non-empty, explicitly report the inconsistency.\n"
            "- End with separated citations:\n"
            "  Policy source: <policy_references>\n"
            "  Employee data source: <mcp_source_summary>",
        ),
        (
            "human",
            "{history}\n\nQuestion: {question}\n\nDeterministic eligibility JSON:\n{elig_json}\n\n"
            "Retrieved policy excerpts:\n{rag_context}",
        ),
    ]
)


async def generate_eligibility_answer(state: State) -> Dict[str, Any]:
    elig = state.get("eligibility_result") or {}
    rag_ctx = state.get("rag_context", "")
    out = await invoke_with_backoff(
        get_llm(),
        _ELIGIBILITY_ANSWER_PROMPT.format_messages(
            question=_answer_question(state),
            elig_json=json.dumps(elig, default=str),
            rag_context=rag_ctx or "None",
            history=_format_history(state),
        ),
    )
    return {
        "final_context": json.dumps(elig, default=str),
        "final_answer": out.content,
    }


# --------------------------------------------------------------------------
# Confirmation-Gated Leave Action Workflow (Phase 6)
# --------------------------------------------------------------------------


def _format_action_execution_answer(action_type: str, res: Dict[str, Any]) -> str:
    if res.get("error"):
        return f"Unable to complete leave action: {res['error']}"

    req = res.get("request") or {}
    bal = res.get("balance")
    rid = req.get("request_id", "N/A")
    lt = req.get("leave_type", "")
    dates = f"{req.get('start_date')} to {req.get('end_date')} ({req.get('working_days')} working day(s))"
    status = req.get("status", "")
    stage = req.get("approval_stage", "")

    if action_type == "apply_leave":
        lines = [
            f"Your leave application **{rid}** has been submitted.",
            f"- **Employee:** {req.get('employee_name')} ({req.get('employee_id')})",
            f"- **Leave Type & Dates:** {lt} | {dates}",
            f"- **Status:** `{status}` (`{stage}`)",
        ]
        if req.get("manager_name"):
            lines.append(f"- **Assigned Approver:** {req.get('manager_name')} ({req.get('manager_id')})")
        if bal:
            lines.append(
                f"- **Updated {lt} Balance ({bal.get('leave_year')}):** "
                f"Remaining `{bal.get('remaining_days')}`, Reserved `{bal.get('reserved_days')}`, "
                f"Available `{bal.get('available_days')}`"
            )
        lines.append("- **Notification:** In-app notification sent to the approver.")
        return "\n".join(lines)

    if action_type == "approve_leave":
        if status == "cancelled":
            msg = f"Cancellation for leave request **{rid}** has been **approved** and status is now `cancelled`."
        elif status == "pending" and stage == "pending_hr":
            msg = (
                f"Stage 1 (Manager) approval recorded for leave request **{rid}**. "
                "The request remains `pending` and has advanced to Stage 2 (**HR approval required** before balance deduction)."
            )
        else:
            msg = f"Leave request **{rid}** has been **approved**."
        lines = [
            msg,
            f"- **Employee:** {req.get('employee_name')} ({req.get('employee_id')})",
            f"- **Leave Type & Dates:** {lt} | {dates}",
            f"- **Status / Stage:** `{status}` (`{stage}`)",
        ]
        if bal:
            lines.append(
                f"- **Updated {lt} Balance ({bal.get('leave_year')}):** "
                f"Remaining `{bal.get('remaining_days')}`, Reserved `{bal.get('reserved_days')}`, "
                f"Available `{bal.get('available_days')}`"
            )
        lines.append("- **Notifications:** Updated employee" + (" and notified HR approvers." if stage == "pending_hr" else "."))
        return "\n".join(lines)

    if action_type == "reject_leave":
        remark = req.get("hr_remarks") or req.get("manager_remarks") or ""
        lines = [
            f"Leave request **{rid}** has been **rejected**." if status == "rejected"
            else f"Cancellation request for **{rid}** was declined; status remains `{status}`.",
            f"- **Employee:** {req.get('employee_name')} ({req.get('employee_id')})",
            f"- **Leave Type & Dates:** {lt} | {dates}",
            f"- **Remarks:** {remark}",
        ]
        if bal:
            lines.append(
                f"- **Updated {lt} Balance ({bal.get('leave_year')}):** "
                f"Remaining `{bal.get('remaining_days')}`, Reserved `{bal.get('reserved_days')}`, "
                f"Available `{bal.get('available_days')}`"
            )
        lines.append("- **Notification:** In-app notification sent to the employee.")
        return "\n".join(lines)

    if action_type == "cancel_leave":
        if res.get("cancellation_requested"):
            lines = [
                f"Cancellation request submitted for approved leave **{rid}**.",
                f"- **Status / Stage:** `{status}` (`{stage}`) — per HR-01 §1.10, manager approval is required before leave days are restored.",
                f"- **Notification:** Reporting manager notified for review.",
            ]
        else:
            lines = [
                f"Leave request **{rid}** has been **cancelled**.",
                f"- **Leave Type & Dates:** {lt} | {dates}",
                f"- **Status:** `{status}`",
            ]
            if bal:
                lines.append(
                    f"- **Updated {lt} Balance ({bal.get('leave_year')}):** "
                    f"Remaining `{bal.get('remaining_days')}`, Reserved `{bal.get('reserved_days')}`, "
                    f"Available `{bal.get('available_days')}`"
                )
            lines.append("- **Notification:** Approver notified of withdrawal.")
        return "\n".join(lines)

    return json.dumps(res, default=str)


async def leave_action_node(state: State) -> Dict[str, Any]:
    """Handle confirmation-gated leave actions (`prepare`, `confirm`, `decline`, `duplicate`)."""
    params = state.get("leave_action_params") or {}
    mode = params.get("mode", "prepare")
    user = state["user"]
    thread_id = state.get("thread_id")
    question = _answer_question(state)

    if mode == "decline":
        cancelled = await cancel_pending_confirmation(user["id"], thread_id)
        act = cancelled["action_type"] if cancelled else "leave action"
        return {
            "final_answer": f"Understood — the pending `{act}` has been cancelled. No changes were made to the database.",
            "verification": "ACTION_CANCELLED",
            "tool_calls": [],
            "tool_used": None,
            "sources": [],
        }

    if mode == "duplicate_confirm":
        latest = params.get("latest") or {}
        prev = latest.get("result") or {}
        prev_req = prev.get("request") or {}
        rid = prev_req.get("request_id")
        detail = f" (Request `{rid}`, status `{prev_req.get('status')}`)" if rid else ""
        return {
            "final_answer": (
                f"This `{latest.get('action_type')}` action{detail} was already confirmed and executed. "
                "Duplicate confirmations do not repeat the operation."
            ),
            "verification": "ACTION_DENIED",
            "tool_calls": [],
            "tool_used": None,
            "sources": [],
        }

    if mode == "expired_confirm":
        return {
            "final_answer": "Your previous confirmation preview has expired. Please restate your leave request to generate a fresh preview.",
            "verification": "ACTION_DENIED",
            "tool_calls": [],
            "tool_used": None,
            "sources": [],
        }

    if mode == "confirm":
        pending = params["pending"]
        act = pending["action_type"]
        payload = dict(pending["payload"])
        if act == "apply_leave":
            call_kwargs = {
                "leave_type": payload["leave_type"],
                "start_date": payload["start_date"],
                "end_date": payload["end_date"],
                "working_days": payload["working_days"],
                "reason": payload.get("reason", ""),
            }
        elif act == "approve_leave":
            call_kwargs = {
                "request_id": payload["request_id"],
                "remarks": payload.get("remarks", ""),
                "expected_stage": payload.get("expected_stage"),
            }
        elif act == "reject_leave":
            call_kwargs = {
                "request_id": payload["request_id"],
                "reason": payload.get("remarks", ""),
                "expected_stage": payload.get("expected_stage"),
            }
        elif act == "cancel_leave":
            call_kwargs = {
                "request_id": payload["request_id"],
                "reason": payload.get("reason", ""),
                "expected_mode": payload.get("expected_mode"),
            }
        else:
            return {
                "final_answer": f"Unsupported action type: {act}",
                "verification": "ACTION_DENIED",
                "tool_calls": [],
                "tool_used": None,
                "sources": [],
            }

        envelope = await mcp_client.call_tool(
            act,
            user,
            **call_kwargs,
            confirmation_id=pending["confirmation_id"],
        )
        res = envelope.get("result") or {}
        tc = {
            "tool_name": act,
            "arguments": envelope.get("arguments", {}),
            "result": res,
            "ok": not (isinstance(res, dict) and res.get("error")),
        }
        return {
            "tool_results": envelope,
            "tool_calls": [tc],
            "tool_used": act,
            "tool_context": json.dumps(res, default=str),
            "final_context": json.dumps(res, default=str),
            "final_answer": _format_action_execution_answer(act, res),
            "verification": "ACTION_GROUNDED" if tc["ok"] else "ACTION_DENIED",
        }

    # Mode == "prepare": validate and emit preview (NO write occurs yet)
    act = (params.get("action_type") or "apply_leave").strip().lower()
    req_id = params.get("request_id")
    if not req_id:
        m = re.search(r"\b(LV-\d+)\b", question, re.IGNORECASE)
        if m:
            req_id = m.group(1).upper()

    if act == "apply_leave":
        prep = await prepare_leave_application(
            user["id"],
            thread_id=thread_id,
            leave_type=params.get("leave_type"),
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            requested_days=params.get("requested_days"),
            reason=params.get("reason", ""),
            raw_question=question,
            target_employee=params.get("target_employee"),
        )
    elif act in ("approve_leave", "reject_leave"):
        prep = await prepare_leave_decision(
            user["id"],
            action=act,
            request_id=req_id,
            remarks=params.get("reason", ""),
            thread_id=thread_id,
        )
    elif act == "cancel_leave":
        prep = await prepare_leave_cancellation(
            user["id"],
            request_id=req_id,
            reason=params.get("reason", ""),
            thread_id=thread_id,
        )
    else:
        prep = {"ok": False, "error": f"Unknown leave action '{act}'."}

    if prep.get("ok"):
        return {
            "final_answer": prep["preview_text"],
            "verification": "CONFIRMATION_PENDING",
            "tool_calls": [],
            "tool_used": None,
            "tool_results": {
                "pending_confirmation": {
                    "confirmation_id": prep["confirmation_id"],
                    "action_type": prep["action_type"],
                    "preview": prep["preview"],
                    "expires_at": prep["expires_at"],
                }
            },
            "sources": [],
        }

    return {
        "final_answer": prep.get("error", "Unable to prepare this leave action."),
        "verification": "ACTION_DENIED" if prep.get("unauthorized") else "CONFIRMATION_PENDING",
        "tool_calls": [],
        "tool_used": None,
        "sources": [],
    }


# --------------------------------------------------------------------------
# Verification / sources / persistence
# --------------------------------------------------------------------------


async def verify_answer(state: State) -> Dict[str, Any]:
    if state.get("eligibility_result"):
        return {"verification": "ELIGIBILITY_GROUNDED"}
    context = state.get("final_context", "")
    if not context:
        return {"verification": "UNAVAILABLE"}

    calls = state.get("tool_calls") or []
    read_safe_tools = HR_READ_TOOLS | {"query_tasks"}
    if (
        calls
        and not state.get("need_retrieval")
        and all(c.get("tool_name") in read_safe_tools for c in calls)
    ):
        return {"verification": "TOOL_GROUNDED"}

    question = _answer_question(state)
    prompt = (
        f"Question: {question}\n"
        f"Answer: {state.get('final_answer', '')}\n"
        f"Context: {context}\n"
        "Is the answer fully supported by the context? Respond with a single word: YES or NO."
    )
    response = await invoke_with_backoff(get_llm(), prompt)
    return {"verification": response.content.strip()}


async def attach_sources(state: State) -> Dict[str, Any]:
    sources: List[str] = []
    seen = set()
    docs: List[Document] = state.get("relevant_docs") or []
    for d in docs:
        cit = format_doc_citation(d)
        if cit and cit not in seen:
            seen.add(cit)
            sources.append(cit)

    calls = state.get("tool_calls") or []
    if calls:
        for c in calls:
            cit = _format_mcp_citation(c.get("tool_name", ""), c.get("result"))
            if cit not in seen:
                seen.add(cit)
                sources.append(cit)
    elif state.get("tool_context") and state.get("tool_used"):
        cit = _format_mcp_citation(state["tool_used"], state.get("tool_results"))
        if cit not in seen:
            seen.add(cit)
            sources.append(cit)

    return {"sources": sources}


async def persist_turn(state: State) -> Dict[str, Any]:
    """Persist this turn (user question + assistant answer) to the active thread."""
    thread_id = state["thread_id"]

    await add_message(thread_id, role="user", content=_answer_question(state))
    envelope = state.get("tool_results") or {}
    calls = state.get("tool_calls") or []
    single_ui = len(calls) <= 1 and state.get("tool_used") in UI_CARD_TOOLS
    await add_message(
        thread_id,
        role="assistant",
        content=state.get("final_answer", ""),
        sources=state.get("sources", []),
        verification=state.get("verification", ""),
        tool_used=state.get("tool_used"),
        tool_result=envelope.get("result") if single_ui else None,
    )
    return {}
