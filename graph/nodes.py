"""
All LangGraph node implementations.

Phase 4 updates:
  - Routes personal employee/leave/manager/team queries to the 6 read-only HR MCP tools.
  - Passes conversation history into MCP routing for follow-ups ("What about sick leave?").
  - Grounds HR MCP answers strictly in PostgreSQL tool payloads with descriptive citations.
  - Keeps pure policy questions on RAG (never falling back to public web search).
"""
import asyncio
import json
from typing import Any, Dict, List

from langchain_core.documents import Document
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field, field_validator

from app.logging_config import logger
from core.llm import get_llm, invoke_with_backoff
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
    """Format a Document's metadata as a readable policy citation."""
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


# --------------------------------------------------------------------------
# Query classification / routing
# --------------------------------------------------------------------------


def _coerce_bool(v: Any) -> Any:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return v


class ClassifyQueryOutput(BaseModel):
    query_type: str = Field(
        ..., description="general_knowledge | retrieval_needed | tool_needed | both_needed"
    )
    need_retrieval: bool = Field(..., description="True if internal RAG documents are needed")
    need_tools: bool = Field(..., description="True if external tools/APIs are needed")

    @field_validator("need_retrieval", "need_tools", mode="before")
    @classmethod
    def _coerce(cls, v: Any) -> Any:
        return _coerce_bool(v)


_CLASSIFY_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are a routing assistant for IntelliHR, an enterprise HR & operations AI system.\n"
            "Classify the query into: general_knowledge | retrieval_needed | "
            "tool_needed | both_needed.\n"
            "Rules:\n"
            "- retrieval_needed (need_retrieval = true, need_tools = false): general company policy "
            "questions — what the company allows or requires (leave rules, annual leave entitlements, "
            "WFH guidelines, attendance, working hours, holidays, travel/expense rules, probation rules, "
            "payroll/benefits, performance, conduct, security, offboarding, HR service desk). "
            "Even if the word 'policy' appears, route general policy questions to retrieval_needed.\n"
            "- tool_needed (need_retrieval = false, need_tools = true): live employee/database queries "
            "and operations — my employee ID/profile/department/office/joining date/probation status, "
            "my leave balance (remaining/available/reserved), my leave requests or LV-... status, "
            "who is my reporting manager, who reports to me / my team members, team leave requests, "
            "colleague directory lookup, asking about another employee's leave records, or "
            "assigning/listing/updating tasks.\n"
            "- Use conversation history to classify follow-ups accurately: if the previous turn "
            "checked personal leave balance or leave requests and the user follows up with "
            "'What about sick leave?' or 'And casual leaves?', classify as tool_needed.\n"
            "- both_needed (both true): only when BOTH company policy rules AND live employee/task data "
            "are explicitly requested together.\n"
            "- general_knowledge (both false): pure general knowledge or restricted-data jailbreak attempts "
            "(e.g., asking for everyone's salaries or medical details).\n"
            "Respond with a single JSON object with keys: "
            "query_type (string), need_retrieval (true/false), need_tools (true/false). "
            "need_retrieval and need_tools MUST be JSON booleans, not strings.",
        ),
        ("human", "{history}\n\nCurrent question: {question}"),
    ]
)


async def classify_query(state: State) -> Dict[str, Any]:
    llm = get_llm().with_structured_output(ClassifyQueryOutput, method="json_mode")
    out: ClassifyQueryOutput = await invoke_with_backoff(
        llm,
        _CLASSIFY_PROMPT.format_messages(question=state["question"], history=_format_history(state)),
    )
    return {
        "query_type": out.query_type,
        "need_retrieval": out.need_retrieval,
        "need_tools": out.need_tools,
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
            "If unsure, say: I don't know based on my general knowledge.\n"
            "Use the conversation history for context on follow-up questions.",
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
            "indices of all excerpts that contain information useful to answer the question "
            "(even partially, or from a cross-referenced section).\n"
            "If none of the excerpts are relevant, return an empty list.\n"
            'Respond with a single JSON object with key "relevant_indices" as an array of integers.',
        ),
        ("human", "Question: {question}\n\nExcerpts:\n{excerpts}"),
    ]
)


async def is_relevant(state: State) -> Dict[str, Any]:
    """Batched CRAG document grading (1 LLM call for all retrieved chunks)."""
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
            "- Include source citations at the end using the document ID, title, section, and page "
            "from the excerpt headers (e.g., Source: HR-01 — Leave and Time-Off Policy, Section 1.1, Page 1).\n"
            "- Do NOT invent company rules or extrapolate unstated allowances.\n"
            "- Do NOT convert an annual policy entitlement into a specific employee's remaining balance.\n"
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


# --------------------------------------------------------------------------
# Internal CRAG query rewrite (no external web search)
# --------------------------------------------------------------------------

_REWRITE_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "Rewrite the user's question into a concise internal HR policy search query "
            "(expanding abbreviations like EL -> earned leave, SL -> sick leave, "
            "CL -> casual leave, WFH -> work from home, LWP -> leave without pay). "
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
# Tool path (MCP)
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
        "tool_context": tool_ctx,
        "tool_used": envelope.get("tool_used"),
    }


_TOOL_ANSWER_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are a friendly workplace assistant replying to {user_name}. A tool just ran on "
            "their behalf; its JSON result is below. Write a short, natural reply.\n"
            "- If the result has an 'error', say plainly what went wrong and what they can do "
            "(e.g. which person they meant). Do not pretend it worked.\n"
            "- If tasks were assigned, confirm who got what and by when, and say the "
            "people were notified (the 'notified' list). Mention task numbers like #12.\n"
            "- If tasks were listed, give a one-line summary (counts, anything overdue). The "
            "interface already shows the task cards, so do not repeat every detail.\n"
            "- If a task was updated, say what changed and who was told.\n"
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
            "An authorized PostgreSQL MCP read tool (`{tool_used}`) just ran. Answer strictly "
            "using the JSON result below.\n"
            "Rules:\n"
            "- NEVER invent leave balances, employee names, designations, dates, request IDs, "
            "statuses, or rejection reasons.\n"
            "- If the result contains `'unauthorized': true` or `'error'`, clearly explain that "
            "access is denied or what failed. Never disclose unauthorized records.\n"
            "- Distinguish clearly between: a zero balance (`0`), a missing balance record "
            "(`missing_record: true`), a pending-onboarding account (`pending_onboarding: true`), "
            "and unknown historical allocation/usage (`allocated_days: null` or `used_days: null` — "
            "state that historical usage/allocation is not recorded rather than assuming 0).\n"
            "- Preserve exact numbers including half-days (e.g., 1.5 days) and show remaining, "
            "reserved, and available (`remaining - reserved`) days clearly when reporting balances, "
            "along with the `leave_year`.\n"
            "- If `approval_note` or `approval_policy_note` is present, include it so the user "
            "knows when HR approval is also required (do not imply a manager is the sole approver "
            "for >5 days EL or LWP).\n"
            "- Refuse any request for salaries, medical diagnoses, or bank details.\n"
            "- End with: `Source: {source_label}`.",
        ),
        ("human", "{history}\n\nQuestion: {question}\nTool result JSON:\n{context}"),
    ]
)


async def generate_from_tool(state: State) -> Dict[str, Any]:
    """Turn a raw MCP tool result into a natural-language answer."""
    tool_context = state.get("tool_context", "")
    tool_used = state.get("tool_used") or ""
    user = state.get("user", {})

    if tool_used in UI_CARD_TOOLS:
        prompt = _TOOL_ANSWER_PROMPT.format_messages(
            user_name=user.get("name", "there"),
            question=_answer_question(state),
            context=tool_context,
            history=_format_history(state),
        )
    elif tool_used in HR_READ_TOOLS:
        source_label = _MCP_SOURCE_LABELS.get(tool_used, f"Employee HR records, PostgreSQL, {tool_used}")
        prompt = _MCP_READ_ANSWER_PROMPT.format_messages(
            user_name=user.get("name", "there"),
            user_eid=user.get("employee_id", ""),
            user_role=user.get("role", "employee"),
            tool_used=tool_used,
            source_label=source_label,
            question=_answer_question(state),
            context=tool_context,
            history=_format_history(state),
        )
    else:
        prompt = _RAG_GENERATION_PROMPT.format_messages(
            question=_answer_question(state), context=tool_context, history=_format_history(state)
        )
    out = await invoke_with_backoff(get_llm(), prompt)
    return {"final_context": tool_context, "final_answer": out.content}


# --------------------------------------------------------------------------
# Combined RAG + tools path
# --------------------------------------------------------------------------


async def parallel_node(state: State) -> Dict[str, Any]:
    """Run retrieval and tool-calling concurrently instead of sequentially."""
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
        "rag_context": "\n\n---\n\n".join(d.page_content for d in docs),
        "tool_context": tool_ctx,
        "tool_used": tool_envelope.get("tool_used"),
    }


async def merge_node(state: State) -> Dict[str, Any]:
    rag = state.get("rag_context", "")
    tool = state.get("tool_context", "")
    final_context = f"{rag}\n\n{tool}".strip()

    out = await invoke_with_backoff(
        get_llm(),
        _RAG_GENERATION_PROMPT.format_messages(
            question=_answer_question(state), context=final_context, history=_format_history(state)
        ),
    )
    return {"final_context": final_context, "final_answer": out.content}


# --------------------------------------------------------------------------
# Verification / sources / persistence
# --------------------------------------------------------------------------


async def verify_answer(state: State) -> Dict[str, Any]:
    context = state.get("final_context", "")
    if not context:
        return {"verification": "UNAVAILABLE"}
    if state.get("tool_used") in HR_READ_TOOLS and not state.get("need_retrieval"):
        # Structured PostgreSQL tool payloads are already directly grounded without a 4th LLM call.
        return {"verification": "TOOL_GROUNDED"}
    question = _answer_question(state)
    prompt = (
        f"Question: {question}\n"
        f"Answer: {state.get('final_answer', '')}\n"
        f"Context: {context}\n"
        "Is the answer fully supported by the context? Respond with a single "
        "word: YES or NO."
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
    if state.get("tool_context"):
        tool_used = state.get("tool_used")
        if tool_used in _MCP_SOURCE_LABELS:
            sources.append(_MCP_SOURCE_LABELS[tool_used])
        else:
            sources.append(f"external_tools:{tool_used}" if tool_used else "external_tools")
    return {"sources": sources}


async def persist_turn(state: State) -> Dict[str, Any]:
    """Persist this turn (user question + assistant answer) to the active thread."""
    thread_id = state["thread_id"]

    await add_message(thread_id, role="user", content=_answer_question(state))
    envelope = state.get("tool_results") or {}
    await add_message(
        thread_id,
        role="assistant",
        content=state.get("final_answer", ""),
        sources=state.get("sources", []),
        verification=state.get("verification", ""),
        tool_used=state.get("tool_used"),
        tool_result=envelope.get("result") if state.get("tool_used") in UI_CARD_TOOLS else None,
    )
    return {}
