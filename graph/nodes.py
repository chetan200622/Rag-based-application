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
from core.llm import invoke_llm, invoke_llm_structured
from core.timeutil import describe_today, extract_date_range_from_text
from db.eligibility_service import (
    evaluate_leave_eligibility,
    evaluate_probation_eligibility,
    evaluate_wfh_eligibility,
)
from db import comp_off_service as co_svc
from db import mcp_admin_service as admin_mcp
from db import reimbursement_service as rmb_svc
from db import wfh_workflow_service as wfh_svc
from db.leave_workflow_service import (
    cancel_pending_confirmation,
    get_thread_confirmation_state,
    prepare_admin_leave_recording,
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
    "get_departments",
    "get_notifications",
    "list_employees",
    "get_wfh_eligibility",
    "get_wfh_usage",
    "get_wfh_requests",
    "get_comp_off_balance",
    "get_comp_off_claims",
    "get_allowance_balance",
    "get_reimbursement_requests",
    "get_consolidated_requests",
}
_MCP_SOURCE_LABELS = {
    "get_employee_profile": "Employee HR profiles, PostgreSQL, get_employee_profile",
    "get_leave_balance": "Employee leave records, PostgreSQL, get_leave_balance",
    "get_leave_requests": "Employee leave requests, PostgreSQL, get_leave_requests",
    "get_wfh_eligibility": "HR-02 WFH policy & live employee records, get_wfh_eligibility",
    "get_wfh_usage": "Weekly WFH usage records, PostgreSQL, get_wfh_usage",
    "get_wfh_requests": "WFH requests, PostgreSQL, get_wfh_requests",
    "apply_wfh": "WFH request submission & notifications, PostgreSQL, apply_wfh",
    "approve_wfh": "WFH request approval & notifications, PostgreSQL, approve_wfh",
    "reject_wfh": "WFH request rejection & notifications, PostgreSQL, reject_wfh",
    "cancel_wfh": "WFH request cancellation & notifications, PostgreSQL, cancel_wfh",
    "get_comp_off_balance": "Comp-off credits & expiry dates, PostgreSQL, get_comp_off_balance",
    "get_comp_off_claims": "Comp-off claims, PostgreSQL, get_comp_off_claims",
    "submit_comp_off_claim": "Comp-off claim submission & notifications, PostgreSQL, submit_comp_off_claim",
    "approve_comp_off_claim": "Comp-off claim approval & credit grant, PostgreSQL, approve_comp_off_claim",
    "reject_comp_off_claim": "Comp-off claim rejection & notifications, PostgreSQL, reject_comp_off_claim",
    "cancel_comp_off_claim": "Comp-off claim withdrawal, PostgreSQL, cancel_comp_off_claim",
    "get_allowance_balance": "Learning allowance balance (INR), PostgreSQL, get_allowance_balance",
    "get_reimbursement_requests": "Learning approvals & reimbursement claims, PostgreSQL, get_reimbursement_requests",
    "request_learning_approval": "Course approval submission, PostgreSQL, request_learning_approval",
    "submit_reimbursement": "Reimbursement claim submission, PostgreSQL, submit_reimbursement",
    "approve_reimbursement": "Learning/reimbursement approval, PostgreSQL, approve_reimbursement",
    "reject_reimbursement": "Learning/reimbursement rejection, PostgreSQL, reject_reimbursement",
    "cancel_reimbursement": "Learning/reimbursement cancellation, PostgreSQL, cancel_reimbursement",
    "get_consolidated_requests": "Consolidated requests & approval history (Leave/WFH/Comp-off/Learning/Reimbursement), PostgreSQL, get_consolidated_requests",
    "get_manager_details": "Employee reporting records, PostgreSQL, get_manager_details",
    "get_team_members": "Team reporting records, PostgreSQL, get_team_members",
    "get_team_leave_requests": "Team leave requests, PostgreSQL, get_team_leave_requests",
    "get_departments": "Department records, PostgreSQL, get_departments",
    "get_department_stats": "Department statistics, PostgreSQL, get_department_stats",
    "get_upcoming_holidays": "HR-12 Office Holiday Calendar, deterministic policy, get_upcoming_holidays",
    "get_audit_logs": "Audit history logs, PostgreSQL, get_audit_logs",
    "get_notifications": "User notifications, PostgreSQL, get_notifications",
    "list_employees": "Employee directory, PostgreSQL, list_employees",
    "query_tasks": "Task records, PostgreSQL, query_tasks",
    "apply_leave": "Leave applications & balances, PostgreSQL, apply_leave",
    "record_admin_leave": "HR Admin leave recording & audit, PostgreSQL, record_admin_leave",
    "approve_leave": "Leave approvals & balances, PostgreSQL, approve_leave",
    "reject_leave": "Leave approvals & balances, PostgreSQL, reject_leave",
    "cancel_leave": "Leave cancellations & balances, PostgreSQL, cancel_leave",
    "create_department": "Department management & audit, PostgreSQL, create_department",
    "assign_department_hr": "Department HR assignment & audit, PostgreSQL, assign_department_hr",
    "update_employee_profile": "Employee profile update & audit, PostgreSQL, update_employee_profile",
    "mark_notifications_read": "Notification inbox update, PostgreSQL, mark_notifications_read",
    "assign_task": "Task assignment & notifications, PostgreSQL, assign_task",
    "update_task": "Task status/detail update & notifications, PostgreSQL, update_task",
}
MAX_HISTORY_TURNS = 4
_OUT_OF_DOMAIN_MSG = (
    "I'm IntelliHR, your workplace HR assistant, so I can only help with HR-related topics — "
    "company policies, IntelliHR features, leave balances and requests, eligibility checks, "
    "approvals, tasks, and authorized employee information. "
    "Please ask an HR-related question if there's anything I can help with!"
)
_UNAVAILABLE_MSG = (
    "I could not find information on this topic in the available company policy documents. "
    "Please contact HR at hr@asterbridge.example for clarification."
)
_GREETING_RE = re.compile(
    r"^\s*(?:"
    r"hi|hello|hey|good\s+(?:morning|afternoon|evening)|"
    r"thanks|thank\s+you|thx|bye|goodbye"
    r")(?:\s+(?:there|intellihr|assistant))?[.!,\s]*$",
    re.IGNORECASE,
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
        description="apply_leave | record_admin_leave | approve_leave | reject_leave | cancel_leave (only when leave_action_needed)",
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
    department_name: Optional[str] = Field(default=None, description="Department name for create_department or assign_department_hr")
    department_code: Optional[str] = Field(default=None, description="Department code e.g. DS101 for create_department")
    job_title: Optional[str] = Field(default=None, description="New job title for update_employee_profile")
    office: Optional[str] = Field(default=None, description="New office location for update_employee_profile")
    remote_compatible: Optional[bool] = Field(default=None, description="New remote compatibility boolean for update_employee_profile")
    notification_id: Optional[int] = Field(default=None, description="Notification ID for mark_notifications_read")
    mark_all: Optional[bool] = Field(default=None, description="True to mark all notifications read")
    task_id: Optional[int] = Field(default=None, description="Explicit numeric task ID for update_task")
    task_query: Optional[str] = Field(default=None, description="Task title phrase or ordinal (e.g. 'API testing', 'first task') for update_task")
    task_title: Optional[str] = Field(default=None, description="Task title for assign_task")
    task_status: Optional[str] = Field(default=None, description="Task status (todo|in_progress|done) for update_task")
    task_priority: Optional[str] = Field(default=None, description="Task priority (low|medium|high|urgent)")
    wfh_type: Optional[str] = Field(default=None, description="routine | emergency | extended for WFH requests")
    hours_worked: Optional[float] = Field(default=None, description="Actual hours worked for submit_comp_off_claim")
    authorization_ref: Optional[str] = Field(default=None, description="Prior holiday-work authorization reference e.g. HWA-27001")
    course_name: Optional[str] = Field(default=None, description="Course or certification name for request_learning_approval")
    estimated_amount: Optional[str] = Field(default=None, description="INR amount string e.g. '3000' for learning approval or reimbursement")
    attachment_id: Optional[str] = Field(default=None, description="Uploaded receipt ID e.g. RCP-XXXXXXXX for submit_reimbursement")
    assignees: Optional[List[str]] = Field(default=None, description="Assignee names/IDs/emails for assign_task")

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

    @field_validator("estimated_amount", mode="before")
    @classmethod
    def _coerce_amount_str(cls, v: Any) -> Any:
        if v is None:
            return None
        return str(v)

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
            "out_of_domain": (False, False),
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
            "Classify the user's request for IntelliHR (roles: hr_admin, dept_hr, manager, employee).\n"
            "Today: {today}. Caller role: {user_role}.\n"
            "Routes: out_of_domain | general_knowledge | retrieval_needed | tool_needed | both_needed | eligibility_needed | leave_action_needed.\n"
            "Rules:\n"
            "- retrieval_needed (retrieval=true, tools=false): company policies, entitlements, notice periods, holidays, approval rules ('What is the leave approval process?', 'Who approves normal/extended EL?', 'How do I record my leave?').\n"
            "- tool_needed (retrieval=false, tools=true): live DB reads (balances, profile, requests, consolidated pending/submitted/approved/rejected requests across all categories, approval/rejection history, LV-xxxxx/WFH-xxxxx/CO-xxxxx/LRN-xxxxx/RMB-xxxxx status/current reviewer, assigned manager/approver, team members, team requests, departments, department stats, office holidays/next working day, audit logs, notifications, tasks).\n"
            "- eligibility_needed (retrieval=true, tools=true): personalized eligibility checks ('Am I eligible for...', 'Can I take X days EL?', 'How much EL will I use from ...').\n"
            "- leave_action_needed (retrieval=false, tools=true): explicit intent to perform ANY confirmation-gated write action. Use EXACT action_type values:\n"
            "  * leave: 'apply_leave' | 'record_admin_leave' | 'approve_leave' | 'reject_leave' | 'cancel_leave' (with leave_type EL|SL|CL|LWP|CO, requested_days ONLY if stated, start_date, end_date, request_id LV-xxxxx, reason, target_employee)\n"
            "  * wfh: 'apply_wfh' | 'approve_wfh' | 'reject_wfh' | 'cancel_wfh' (with start_date, end_date, wfh_type=routine|emergency|extended, request_id WFH-xxxxx, reason)\n"
            "  * comp_off: 'submit_comp_off_claim' (start_date=work_date, hours_worked, authorization_ref=HWA-xxxxx, reason) | 'approve_comp_off_claim' | 'reject_comp_off_claim' | 'cancel_comp_off_claim' (request_id CO-xxxxx, reason)\n"
            "  * learning/reimbursement: 'request_learning_approval' (course_name, estimated_amount, reason) | 'submit_reimbursement' (request_id LRN-xxxxx, estimated_amount, start_date=expense_date, attachment_id RCP-xxxxxxxx, reason) | 'approve_reimbursement' | 'reject_reimbursement' | 'cancel_reimbursement' (request_id LRN-xxxxx|RMB-xxxxx, reason)\n"
            "  * org/profile/inbox/task: 'create_department' (department_name, department_code) | 'assign_department_hr' (target_employee, department_name/department_code) | 'update_employee_profile' (target_employee, job_title/office/remote_compatible) | 'mark_notifications_read' (notification_id or mark_all=true) | 'assign_task' (task_title, assignees, task_priority, end_date) | 'update_task' (task_id ONLY if explicit ID given, OR task_query for title/ordinal like 'API testing' or 'first task', task_status='todo'|'in_progress'|'done', task_priority).\n"
            "- 'Mark my API testing task as completed' -> leave_action_needed, action_type='update_task', task_query='API testing', task_status='done'. 'Mark the first task as completed' -> leave_action_needed, action_type='update_task', task_query='first task', task_status='done'. 'Show my completed tasks' -> tool_needed (query_tasks).\n"
            "- 'How many WFH days have I used/remaining this week?' or 'Show my pending WFH requests' -> tool_needed. 'Am I eligible for WFH?' or 'Can I work from home Friday?' -> eligibility_needed (eligibility_domain='wfh'). 'What is our WFH policy?' -> retrieval_needed.\n"
            "- both_needed (retrieval=true, tools=true): explicitly needs BOTH policy rules and live DB records.\n"
            "- general_knowledge (both false): ONLY greetings, thanks, goodbye, IntelliHR introduction/capability questions ('What can you do?', 'Who are you?'), restricted-data/access-bypass refusals ('Show my coworker salary'), or brief conversational follow-ups directly continuing a previous HR turn.\n"
            "- out_of_domain (both false): ANY unrelated non-HR question (sports, cricket, IPL, celebrities, movies, news, weather, coding/programming, math, general trivia, recipes, politics, etc.). E.g. 'Who is Virat Kohli?' -> out_of_domain; 'Who won IPL 2026?' -> out_of_domain.\n"
            "- IMPORTANT mixed-intent rule: if an HR/leave/workplace question merely mentions an unrelated topic or keyword (e.g. 'Can I apply for leave to watch an IPL match?', 'Can I take sick leave for a football injury?'), classify it by the HR intent (leave_action_needed / eligibility_needed / retrieval_needed / tool_needed), NOT out_of_domain.\n"
            'Return JSON with key "query_type" and applicable optional fields.',
        ),
        ("human", "{history}\n\nQuestion: {question}"),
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

    if not pending and _GREETING_RE.match(question):
        return {
            "query_type": "general_knowledge",
            "need_retrieval": False,
            "need_tools": False,
            "eligibility_params": {},
            "leave_action_params": {},
            "retry_count": 0,
            "original_question": state["question"],
        }

    out: ClassifyQueryOutput = await invoke_llm_structured(
        ClassifyQueryOutput,
        _CLASSIFY_PROMPT.format_messages(
            today=describe_today(),
            user_role=user.get("role", "employee"),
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
        act = out.action_type or ("record_admin_leave" if user.get("role") == "hr_admin" else "apply_leave")
        if user.get("role") == "hr_admin" and act == "apply_leave":
            act = "record_admin_leave"
        leave_action_params = {
            "mode": "prepare",
            "action_type": act,
            "leave_type": out.leave_type,
            "requested_days": out.requested_days,
            "start_date": out.start_date,
            "end_date": out.end_date,
            "request_id": out.request_id,
            "reason": out.reason or "",
            "target_employee": out.target_employee,
            "department_name": out.department_name,
            "department_code": out.department_code,
            "job_title": out.job_title,
            "office": out.office,
            "remote_compatible": out.remote_compatible,
            "notification_id": out.notification_id,
            "mark_all": out.mark_all,
            "task_id": out.task_id,
            "task_query": out.task_query,
            "task_title": out.task_title,
            "task_status": out.task_status,
            "task_priority": out.task_priority,
            "wfh_type": out.wfh_type,
            "hours_worked": out.hours_worked,
            "authorization_ref": out.authorization_ref,
            "course_name": out.course_name,
            "estimated_amount": out.estimated_amount,
            "attachment_id": out.attachment_id,
            "assignees": out.assignees,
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
            "You are IntelliHR, a domain-specific workplace HR assistant.\n"
            "STRICT DOMAIN RULE:\n"
            "- You may ONLY answer: (1) greetings, thank-you, or goodbye messages, (2) questions about "
            "IntelliHR itself and its capabilities (HR policies, leave balances/requests, eligibility checks, "
            "approvals, tasks, notifications), (3) brief conversational follow-ups directly grounded in "
            "the prior HR conversation history, or (4) polite refusals of restricted/unauthorized data "
            "requests (such as coworkers' salaries, medical diagnoses, or access-bypass attempts).\n"
            "- NEVER answer unrelated general-knowledge questions (sports, cricket, IPL, celebrities, "
            "movies, news, weather, general trivia, programming, math, recipes, politics, etc.).\n"
            "- If the question is unrelated to HR, company policies, employee records, or IntelliHR, "
            "do NOT answer it or guess facts; instead respond with:\n"
            f"\"{_OUT_OF_DOMAIN_MSG}\"\n"
            "- Never invent company policies, salaries, medical details, or employee records.",
        ),
        ("human", "{history}\n\nCurrent question: {question}"),
    ]
)


async def generate_direct(state: State) -> Dict[str, Any]:
    if state.get("query_type") == "out_of_domain":
        return {
            "final_answer": _OUT_OF_DOMAIN_MSG,
            "final_context": "",
            "sources": [],
            "verification": "OUT_OF_DOMAIN",
        }

    q = (_answer_question(state) or "").strip()
    if _GREETING_RE.match(q):
        user = state.get("user") or {}
        first = (user.get("name") or "").split(" ")[0] or "there"
        role = (user.get("role") or "employee").replace("_", " ")
        low = q.lower()
        if any(w in low for w in ("thank", "thx")):
            reply = f"You're welcome, {first}! Let me know whenever you need help with HR policies, leave balances, or approvals."
        elif any(w in low for w in ("bye", "goodbye")):
            reply = f"Goodbye, {first}! Reach out anytime you need HR policy or leave assistance."
        else:
            reply = (
                f"Hello {first}! I am IntelliHR ({role} assistant). Ask me about company HR policies, "
                "your live leave balances/requests, approvals, or tasks."
            )
        return {"final_answer": reply, "final_context": "", "sources": []}

    out = await invoke_llm(
        _DIRECT_PROMPT.format_messages(question=q, history=_format_history(state)),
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

    # Compact snippet representation saves ~40% grader tokens without losing section context
    excerpts = "\n\n".join(
        f"[{i}] {d.page_content[:650]}{'...' if len(d.page_content) > 650 else ''}"
        for i, d in enumerate(docs)
    )
    decision: BatchRelevanceDecision = await invoke_llm_structured(
        BatchRelevanceDecision,
        _BATCH_RELEVANCE_PROMPT.format_messages(question=state["question"], excerpts=excerpts),
    )
    kept: List[Document] = []
    seen = set()
    for idx in decision.relevant_indices:
        if isinstance(idx, int) and 0 <= idx < len(docs) and idx not in seen:
            seen.add(idx)
            kept.append(docs[idx])
    return {"relevant_docs": kept}


_ROLE_DISPLAY = {
    "hr_admin": "HR Admin (`hr_admin`)",
    "dept_hr": "Department HR (`dept_hr`)",
    "manager": "Manager (`manager`)",
    "employee": "Employee (`employee`)",
}


def _role_display(role: str) -> str:
    return _ROLE_DISPLAY.get((role or "employee").lower(), role or "Employee")


_RAG_GENERATION_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are IntelliHR, replying to {user_name} whose role is {role_display}. Answer ONLY using the "
            "provided policy excerpts.\n"
            "Rules:\n"
            "- Answer directly for the caller's own role ({role_display}) FIRST! Look carefully for their exact role "
            "tier in the policy (Employee vs Manager vs Department HR vs HR Admin — e.g., Department HR leave requests "
            "route to HR Admin, NOT to a reporting manager; Manager leave routes to Department HR; HR Admin uses Record My Leave).\n"
            "- Be concise, accurate, and include exact numbers, limits, notice periods, and conditions.\n"
            "- Include source citations using document ID, title, section, and page from the headers.\n"
            "- Do NOT invent company rules, personal leave balances, reporting managers, department assignments, or request statuses.\n"
            "- If the excerpts do not contain the answer, say plainly that it is not specified in the available company policies and refer to hr@asterbridge.example.",
        ),
        ("human", "{history}\n\nQuestion: {question}\nContext:\n{context}"),
    ]
)


async def generate_from_context(state: State) -> Dict[str, Any]:
    docs: List[Document] = state.get("relevant_docs", [])
    context = "\n\n---\n\n".join(d.page_content for d in docs).strip()

    if not context:
        return {"final_answer": _UNAVAILABLE_MSG, "final_context": ""}

    user = state.get("user") or {}
    out = await invoke_llm(
        _RAG_GENERATION_PROMPT.format_messages(
            user_name=user.get("name", "there"),
            role_display=_role_display(user.get("role", "employee")),
            question=_answer_question(state),
            context=context,
            history=_format_history(state),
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
    out = await invoke_llm(_REWRITE_PROMPT.format_messages(question=state["question"]))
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
            "Authorized PostgreSQL MCP read tool(s) (`{tool_used}`) just ran. Answer in clean, "
            "natural markdown prose or a short table strictly using the result below.\n"
            "Rules:\n"
            "- NEVER output a raw JSON block or internal database row `id` integers.\n"
            "- Include `employee_id` (e.g. `E1001`), names, and request IDs (`LV-...`) when present in results.\n"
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
        ("human", "{history}\n\nQuestion: {question}\nTool result data:\n{context}"),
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
    out = await invoke_llm(prompt)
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
            "You are IntelliHR, replying to {user_name} (role: {user_role}). Combine the retrieved "
            "company policy excerpts and live PostgreSQL MCP tool records accurately.\n"
            "Rules:\n"
            "- Clearly separate Company Policy Rules from Live Employee Database Records.\n"
            "- Never invent missing employee records or policy rules, and obey any `'unauthorized': true` denial.\n"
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
    user = state.get("user") or {}

    out = await invoke_llm(
        _MERGE_PROMPT.format_messages(
            user_name=user.get("name", "there"),
            user_role=user.get("role", "employee"),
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
    out = await invoke_llm(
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

    if action_type == "record_admin_leave":
        lines = [
            f"Your HR Admin leave **{rid}** has been **recorded directly** (status `{status}`).",
            f"- **HR Admin:** {req.get('employee_name')} ({req.get('employee_id')})",
            f"- **Leave Type & Dates:** {lt} | {dates}",
            "- **Audit:** Recorded in Audit History without self-approval.",
        ]
        if bal:
            lines.append(
                f"- **Updated {lt} Balance ({bal.get('leave_year')}):** "
                f"Remaining `{bal.get('remaining_days')}`, Reserved `{bal.get('reserved_days')}`, "
                f"Available `{bal.get('available_days')}`"
            )
        return "\n".join(lines)

    if action_type == "approve_leave":
        if status == "cancelled":
            msg = f"Cancellation for leave request **{rid}** has been **approved** and status is now `cancelled`."
        elif status == "pending" and stage in ("pending_dept_hr", "pending_hr"):
            msg = (
                f"Stage 1 (Manager) approval recorded for leave request **{rid}**. "
                "The request remains `pending` and has advanced to Stage 2 (**Department HR approval required** before balance deduction)."
            )
        elif status == "pending" and stage == "pending_hr_admin":
            msg = (
                f"Stage 1 (Department HR) approval recorded for leave request **{rid}**. "
                "The request remains `pending` and has advanced to Stage 2 (**HR Admin approval required** before balance deduction)."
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
        if stage in ("pending_dept_hr", "pending_hr", "pending_hr_admin"):
            if res.get("blocked_reviewer_warning") or res.get("single_hr_warning"):
                warn_msg = res.get("blocked_reviewer_warning") or res.get("single_hr_warning")
                lines.append(f"- **Warning:** {warn_msg}")
            else:
                lines.append("- **Notifications:** Updated requester and notified the designated Stage 2 reviewer.")
        else:
            lines.append("- **Notifications:** Updated requester.")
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

    if action_type == "create_department":
        d = res.get("department") or {}
        return f"Department **{d.get('name')} ({d.get('code')})** has been created successfully."
    if action_type == "assign_department_hr":
        d = res.get("department") or {}
        hr = d.get("hr_user") or {}
        return (
            f"**{hr.get('name', 'Selected HR')}** ({hr.get('employee_id', '—')}) has been assigned "
            f"as Department HR for **{d.get('name')} ({d.get('code')})**."
        )
    if action_type == "update_employee_profile":
        e = res.get("employee") or {}
        return (
            f"Profile updated for **{e.get('name')} ({e.get('employee_id')})**: "
            f"Job Title `{e.get('job_title') or '—'}`, Office `{e.get('office') or '—'}`, "
            f"Remote-Compatible `{e.get('remote_compatible')}`."
        )
    if action_type == "mark_notifications_read":
        cnt = int(res.get("affected_count", 0) or 0)
        return f"Marked **{cnt}** notification(s) as read."
    if action_type == "assign_task":
        ts = res.get("tasks") or []
        names = ", ".join(f"#{t.get('id')} ({t.get('title')})" for t in ts[:5])
        return f"Created **{res.get('count', len(ts))}** task(s): {names}."
    if action_type == "update_task":
        t = res.get("task") or {}
        return f"Task **#{t.get('id')} ({t.get('title')})** updated — status `{t.get('status')}`, priority `{t.get('priority')}`."
    if action_type == "apply_wfh":
        r = res.get("request") or {}
        return (
            f"WFH request **{r.get('request_id')}** has been **{r.get('status')}**.\n"
            f"- **Date(s):** {r.get('start_date')}" + (f" to {r.get('end_date')}" if r.get('end_date') != r.get('start_date') else "") + "\n"
            f"- **Category:** {str(r.get('request_type', 'routine')).title()} | **Working day(s):** {r.get('working_days')}\n"
            f"- **Stage:** `{r.get('approval_stage')}`\n"
            "- **Balance impact:** None (WFH is working time, not leave)."
        )
    if action_type in ("approve_wfh", "reject_wfh", "cancel_wfh"):
        r = res.get("request") or {}
        verb = {"approve_wfh": "approved" if r.get("status") == "approved" else "moved to next stage", "reject_wfh": "rejected", "cancel_wfh": "cancelled"}[action_type]
        return (
            f"WFH request **{r.get('request_id')}** has been **{verb}**.\n"
            f"- **Employee:** {r.get('employee_name')} ({r.get('employee_id')})\n"
            f"- **Date(s):** {r.get('start_date')} to {r.get('end_date')}\n"
            f"- **Status / Stage:** `{r.get('status')}` (`{r.get('approval_stage')}`)"
        )
    if action_type == "submit_comp_off_claim":
        c = res.get("claim") or {}
        return (
            f"Comp-off claim **{c.get('claim_id')}** submitted (**{c.get('status')}**).\n"
            f"- **Holiday/weekend date:** {c.get('work_date')} | **Hours:** {c.get('hours_worked')}h → **{c.get('calculated_entitlement')} day(s)**\n"
            f"- **Auth ref:** `{c.get('authorization_ref')}` | **Stage:** `{c.get('approval_stage')}`"
        )
    if action_type in ("approve_comp_off_claim", "reject_comp_off_claim", "cancel_comp_off_claim"):
        c = res.get("claim") or {}
        verb = {"approve_comp_off_claim": "approved & credited", "reject_comp_off_claim": "rejected", "cancel_comp_off_claim": "cancelled"}[action_type]
        exp = f" | **Expires:** {res.get('expires_at')}" if res.get("expires_at") else ""
        return f"Comp-off claim **{c.get('claim_id')}** has been **{verb}** (`{c.get('calculated_entitlement')} day(s)`){exp}."
    if action_type == "request_learning_approval":
        r = res.get("request") or {}
        return f"Course approval request **{r.get('request_id')}** submitted for **{r.get('course_name')}** (INR {r.get('estimated_amount')}, status `{r.get('status')}`)."
    if action_type == "submit_reimbursement":
        c = res.get("claim") or {}
        return f"Reimbursement claim **{c.get('claim_id')}** submitted (INR {c.get('claimed_amount')}, receipt `{c.get('attachment_id')}`, status `{c.get('status')}`)."
    if action_type in ("approve_reimbursement", "reject_reimbursement", "cancel_reimbursement"):
        obj = res.get("request") or res.get("claim") or {}
        rid = obj.get("request_id") or obj.get("claim_id")
        return f"Request **{rid}** updated — status `{obj.get('status_label') or obj.get('status')}`."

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
        elif act == "record_admin_leave":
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
        elif act == "create_department":
            call_kwargs = {"department_name": payload["name"], "code": payload["code"]}
        elif act == "assign_department_hr":
            call_kwargs = {
                "department_id": payload["department_id"],
                "hr_user_id": payload["hr_user_id"],
                "confirmation_payload": payload,
            }
        elif act == "update_employee_profile":
            call_kwargs = {
                "target_user_id": payload["target_user_id"],
                "updates": payload["updates"],
                "confirmation_payload": payload,
            }
        elif act == "mark_notifications_read":
            call_kwargs = {
                "notification_id": payload.get("notification_id"),
                "mark_all": bool(payload.get("mark_all")),
            }
        elif act == "assign_task":
            call_kwargs = {
                "title": payload["title"],
                "assignees": payload.get("assignees") or [],
                "department": payload.get("department"),
                "description": payload.get("description", ""),
                "priority": payload.get("priority", "medium"),
                "due_date": payload.get("due_date"),
            }
        elif act == "update_task":
            call_kwargs = {
                "task_id": payload["task_id"],
                "status": payload.get("status"),
                "priority": payload.get("priority"),
                "due_date": payload.get("due_date"),
                "reassign_to": payload.get("reassign_to"),
            }
        elif act == "apply_wfh":
            call_kwargs = {
                "start_date": payload["start_date"],
                "end_date": payload.get("end_date"),
                "request_type": payload.get("request_type", "routine"),
                "reason": payload.get("reason", ""),
            }
        elif act == "approve_wfh":
            call_kwargs = {
                "request_id": payload["request_id"],
                "remarks": payload.get("remarks", ""),
            }
        elif act == "reject_wfh":
            call_kwargs = {
                "request_id": payload["request_id"],
                "reason": payload.get("remarks", ""),
            }
        elif act == "cancel_wfh":
            call_kwargs = {
                "request_id": payload["request_id"],
                "reason": payload.get("reason", ""),
            }
        elif act == "submit_comp_off_claim":
            call_kwargs = {
                "work_date": payload["work_date"],
                "hours_worked": payload["hours_worked"],
                "authorization_ref": payload["authorization_ref"],
                "reason": payload.get("reason", ""),
            }
        elif act in ("approve_comp_off_claim", "reject_comp_off_claim", "cancel_comp_off_claim"):
            call_kwargs = {
                "claim_id": payload["claim_id"],
                "reason": payload.get("reason", ""),
            }
        elif act == "request_learning_approval":
            call_kwargs = {
                "course_name": payload["course_name"],
                "estimated_amount": rmb_svc.paise_to_inr(payload["estimated_amount_paise"]),
                "provider": payload.get("provider", ""),
                "purpose": payload.get("purpose", ""),
                "allowance_year": payload.get("allowance_year"),
            }
        elif act == "submit_reimbursement":
            call_kwargs = {
                "learning_approval_id": payload["learning_approval_id"],
                "claimed_amount": rmb_svc.paise_to_inr(payload["claimed_amount_paise"]),
                "expense_date": payload["expense_date"],
                "attachment_id": payload["attachment_id"],
                "receipt_number": payload.get("receipt_number", ""),
                "description": payload.get("description", ""),
            }
        elif act in ("approve_reimbursement", "reject_reimbursement", "cancel_reimbursement"):
            call_kwargs = {
                "request_id": payload["request_id"],
                "reason": payload.get("reason", ""),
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
    _ACTION_ALIASES = {
        "submit": "apply_leave",
        "submit_leave": "apply_leave",
        "apply": "apply_leave",
        "request_leave": "apply_leave",
        "create_leave": "apply_leave",
        "record": "record_admin_leave",
        "record_leave": "record_admin_leave",
        "record_my_leave": "record_admin_leave",
        "admin_record": "record_admin_leave",
        "admin_leave": "record_admin_leave",
        "approve": "approve_leave",
        "approve_request": "approve_leave",
        "reject": "reject_leave",
        "reject_request": "reject_leave",
        "deny": "reject_leave",
        "cancel": "cancel_leave",
        "withdraw": "cancel_leave",
        "withdraw_leave": "cancel_leave",
        "cancel_request": "cancel_leave",
        "create_dept": "create_department",
        "add_department": "create_department",
        "assign_hr": "assign_department_hr",
        "assign_dept_hr": "assign_department_hr",
        "update_profile": "update_employee_profile",
        "edit_profile": "update_employee_profile",
        "edit_employee": "update_employee_profile",
        "mark_read": "mark_notifications_read",
        "mark_notifications": "mark_notifications_read",
        "read_notifications": "mark_notifications_read",
        "create_task": "assign_task",
        "add_task": "assign_task",
        "edit_task": "update_task",
        "complete_task": "update_task",
        "mark_task_done": "update_task",
        "wfh": "apply_wfh",
        "request_wfh": "apply_wfh",
        "submit_wfh": "apply_wfh",
        "apply_work_from_home": "apply_wfh",
        "work_from_home": "apply_wfh",
        "approve_wfh_request": "approve_wfh",
        "reject_wfh_request": "reject_wfh",
        "cancel_wfh_request": "cancel_wfh",
        "withdraw_wfh": "cancel_wfh",
        "submit_comp_off": "submit_comp_off_claim",
        "claim_comp_off": "submit_comp_off_claim",
        "comp_off_claim": "submit_comp_off_claim",
        "approve_comp_off": "approve_comp_off_claim",
        "reject_comp_off": "reject_comp_off_claim",
        "cancel_comp_off": "cancel_comp_off_claim",
        "course_approval": "request_learning_approval",
        "learning_approval": "request_learning_approval",
        "request_course": "request_learning_approval",
    }
    act = (params.get("action_type") or "apply_leave").strip().lower()
    act = _ACTION_ALIASES.get(act, act)
    req_id = params.get("request_id")
    if not req_id:
        m = re.search(r"\b((?:LV|WFH|CO|LRN|RMB)-\d+)\b", question, re.IGNORECASE)
        if m:
            req_id = m.group(1).upper()

    if act == "apply_leave" and user.get("role") == "hr_admin":
        act = "record_admin_leave"

    if act == "create_department":
        prep = await admin_mcp.prepare_create_department(
            user["id"],
            thread_id=thread_id,
            name=params.get("department_name"),
            code=params.get("department_code"),
        )
    elif act == "assign_department_hr":
        dept_ref = params.get("department_name") or params.get("department_code")
        hr_ref = params.get("target_employee")
        if not dept_ref:
            dm = re.search(r"\b(?:for|to)\s+(.+?)\s*\.?\s*$", question, re.IGNORECASE)
            if dm:
                dept_ref = dm.group(1).strip()
        if not hr_ref:
            hm = re.search(r"\bassign\s+(.+?)\s+as\s+(?:department\s+)?hr\b", question, re.IGNORECASE)
            if hm:
                hr_ref = hm.group(1).strip()
        prep = await admin_mcp.prepare_assign_department_hr(
            user["id"],
            thread_id=thread_id,
            department=dept_ref,
            hr_user=hr_ref,
        )
    elif act == "update_employee_profile":
        prep = await admin_mcp.prepare_update_employee_profile(
            user["id"],
            thread_id=thread_id,
            employee=params.get("target_employee"),
            job_title=params.get("job_title"),
            office=params.get("office"),
            remote_compatible=params.get("remote_compatible"),
        )
    elif act == "mark_notifications_read":
        prep = await admin_mcp.prepare_mark_notifications_read(
            user["id"],
            thread_id=thread_id,
            notification_id=params.get("notification_id"),
            mark_all=bool(params.get("mark_all") or params.get("notification_id") is None),
        )
    elif act == "assign_task":
        from core.timeutil import parse_date as _pd
        prep = await admin_mcp.prepare_assign_task(
            user["id"],
            thread_id=thread_id,
            title=params.get("task_title") or params.get("reason"),
            assignees=params.get("assignees") or ([params["target_employee"]] if params.get("target_employee") else []),
            department=params.get("department_name"),
            description=params.get("reason", ""),
            priority=params.get("task_priority") or "medium",
            due_date=_pd(params.get("end_date") or params.get("start_date")),
        )
    elif act == "update_task":
        from core.timeutil import parse_date as _pd
        tid_val = params.get("task_id")
        if tid_val is None:
            # Only extract EXPLICIT task IDs (e.g. "task ID 123", "task #123", "#123") — never random numbers like years!
            tm = re.search(r"(?:task\s*(?:id\s*)?#?|#)(\d+)\b", question, re.IGNORECASE)
            if tm:
                tid_val = int(tm.group(1))
        inferred_status = params.get("task_status")
        if not inferred_status:
            lq = question.lower()
            if any(w in lq for w in ("complete", "completed", "done", "finish", "finished")):
                inferred_status = "done"
            elif "in progress" in lq or "in_progress" in lq or "start" in lq:
                inferred_status = "in_progress"
            elif "reopen" in lq or "todo" in lq or "to do" in lq:
                inferred_status = "todo"
        prep = await admin_mcp.prepare_update_task(
            user["id"],
            thread_id=thread_id,
            task_id=tid_val,
            task_query=params.get("task_query") or (question if tid_val is None else None),
            status=inferred_status,
            priority=params.get("task_priority"),
            due_date=_pd(params.get("end_date") or params.get("start_date")),
            reassign_to=params.get("target_employee"),
        )
    elif act == "apply_wfh":
        prep = await wfh_svc.prepare_wfh_application(
            user["id"],
            thread_id=thread_id,
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            request_type=params.get("wfh_type") or "routine",
            reason=params.get("reason", ""),
            raw_question=question,
        )
    elif act in ("approve_wfh", "reject_wfh"):
        prep = await wfh_svc.prepare_wfh_decision(
            user["id"],
            action=act,
            request_id=req_id,
            remarks=params.get("reason", ""),
            thread_id=thread_id,
        )
    elif act == "cancel_wfh":
        prep = await wfh_svc.prepare_wfh_cancellation(
            user["id"],
            request_id=req_id,
            reason=params.get("reason", ""),
            thread_id=thread_id,
        )
    elif act == "submit_comp_off_claim":
        auth_ref = params.get("authorization_ref")
        if not auth_ref:
            am = re.search(r"\b(HWA-\d+)\b", question, re.IGNORECASE)
            if am:
                auth_ref = am.group(1).upper()
        hrs = params.get("hours_worked")
        if hrs is None:
            hm = re.search(r"(\d+(?:\.\d+)?)\s*(?:hours?|hrs?)\b", question, re.IGNORECASE)
            if hm:
                hrs = float(hm.group(1))
        prep = await co_svc.prepare_comp_off_claim(
            user["id"],
            thread_id=thread_id,
            work_date=params.get("start_date") or params.get("end_date"),
            hours_worked=hrs,
            authorization_ref=auth_ref,
            reason=params.get("reason", ""),
        )
    elif act in ("approve_comp_off_claim", "reject_comp_off_claim"):
        prep = await co_svc.prepare_comp_off_decision(
            user["id"], action=act, claim_id=req_id, reason=params.get("reason", ""), thread_id=thread_id
        )
    elif act == "cancel_comp_off_claim":
        prep = await co_svc.prepare_comp_off_cancel(
            user["id"], claim_id=req_id, reason=params.get("reason", ""), thread_id=thread_id
        )
    elif act == "request_learning_approval":
        amt = params.get("estimated_amount")
        if not amt:
            am = re.search(r"(?:₹|INR|Rs\.?)\s*([\d,]+(?:\.\d{1,2})?)", question, re.IGNORECASE)
            if am:
                amt = am.group(1)
        prep = await rmb_svc.prepare_learning_approval(
            user["id"], thread_id=thread_id, course_name=params.get("course_name") or params.get("task_title"),
            purpose=params.get("reason", ""), estimated_amount=amt,
        )
    elif act == "submit_reimbursement":
        att_id = params.get("attachment_id")
        if not att_id:
            rm = re.search(r"\b(RCP-[A-F0-9]+)\b", question, re.IGNORECASE)
            if rm:
                att_id = rm.group(1).upper()
        prep = await rmb_svc.prepare_submit_reimbursement(
            user["id"], thread_id=thread_id, learning_approval_id=req_id,
            claimed_amount=params.get("estimated_amount"), expense_date=params.get("start_date"),
            attachment_id=att_id, description=params.get("reason", ""),
        )
    elif act in ("approve_reimbursement", "reject_reimbursement", "cancel_reimbursement"):
        prep = await rmb_svc.prepare_reimbursement_decision(
            user["id"], action=act, request_id=req_id, reason=params.get("reason", ""), thread_id=thread_id
        )
    elif act == "apply_leave":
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
    elif act == "record_admin_leave":
        prep = await prepare_admin_leave_recording(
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
        f"Context: {context[:4000]}\n"
        "Is the answer supported by the context? Reply with one word: YES or NO."
    )
    response = await invoke_llm(prompt)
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
