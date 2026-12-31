"""
MCP routing client (Phase 5: bounded multi-tool planning & execution).

`route()` uses a single structured LLM planning call to select 1..N read tools
(up to `settings.max_mcp_tools_per_turn`, default 5), validates arguments against
each tool's live FastMCP schema, deduplicates identical calls, executes
independent read tools concurrently (and dependent tools sequentially), and
aggregates all results without discarding partial successes.

Identity: every call injects `actor_id` from the authenticated session and hides
it from the LLM. Multi-tool plans are strictly read-only.
"""
import asyncio
import json
import re
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastmcp import Client
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from app.config import settings
from app.logging_config import logger
from core.llm import get_llm, invoke_llm_structured
from core.text_processing import stem_tokens, stem_word
from core.timeutil import describe_today, today_local
from mcp_server.server import LEAVE_WRITE_TOOLS, WRITE_TOOLS, mcp

_HIDDEN_PARAMS = {"actor_id", "confirmation_id"}

_STATUS_STEMS = {
    stem_word("done"): "done",
    stem_word("completed"): "done",
    stem_word("finished"): "done",
    stem_word("progress"): "in_progress",
    stem_word("pending"): "todo",
    stem_word("open"): "todo",
    stem_word("todo"): "todo",
}
_PRIORITY_STEMS = {
    stem_word("urgent"): "urgent",
    stem_word("high"): "high",
    stem_word("medium"): "medium",
    stem_word("low"): "low",
}
_ASSIGNED_BY_ME = re.compile(
    r"(assign(ed)?|given|gave|created|sent)\s+(by|from)\s+me\b|\bi\s+assigned\b",
    re.IGNORECASE,
)
_REQ_ID_RE = re.compile(r"\b(LV-\d+)\b", re.IGNORECASE)


class PlannedToolCall(BaseModel):
    tool_name: str = Field(..., description="Name of the MCP tool to call")
    arguments: Dict[str, Any] = Field(default_factory=dict)
    depends_on_previous: bool = Field(
        default=False,
        description="True only if this call must wait for an earlier call in the list",
    )


class MultiToolPlan(BaseModel):
    calls: List[PlannedToolCall] = Field(
        default_factory=list,
        description="Ordered list of 1 to 5 tool calls needed to answer the request",
    )


_ROUTING_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are the tool-planning step of IntelliHR (roles: hr_admin, dept_hr, manager, employee).\n"
            "Select 1..{max_tools} read tools (or single task write tool) to answer the request.\n"
            "Today: {today}. Caller: {user_name} ({user_eid}, role={user_role}). 'me'/'my' = this caller.\n\n"
            "Tools:\n{tool_catalog}\n\n"
            "Rules:\n"
            "- Multiple read calls allowed when multiple facts are needed (e.g., 'earned leave and learning allowance' -> call BOTH get_leave_balance and get_allowance_balance; 'my pending requests and tasks to finish' -> call BOTH get_consolidated_requests and query_tasks; 'WFH requests I approved this week and team overdue tasks' -> call BOTH get_consolidated_requests(scope='decided_by_me', categories='wfh', decision='approved', date_range='this_week') and query_tasks(scope='assigned_by_me', overdue=true)).\n"
            "- Never call write tools (apply_leave, record_admin_leave, approve_leave, reject_leave, cancel_leave, apply_wfh, approve_wfh, reject_wfh, cancel_wfh, submit_comp_off_claim, approve_comp_off_claim, reject_comp_off_claim, cancel_comp_off_claim, request_learning_approval, submit_reimbursement, approve_reimbursement, reject_reimbursement, cancel_reimbursement, create_department, assign_department_hr, update_employee_profile, mark_notifications_read, assign_task, update_task) from this read planner.\n"
            "- Use get_consolidated_requests for general cross-category requests AND approval/rejection history across Leave, WFH, Comp-off, Learning Approvals & Reimbursements:\n"
            "  * scope='my_pending' (my outstanding/waiting applications) | 'my_submitted' (all my applications) | 'my_approved_apps' (my applications accepted/approved by others) | 'my_rejected_apps' (my applications rejected)\n"
            "  * scope='awaiting_my_approval' (requests I can currently approve/reject) | 'team_pending' (my team's / dept's pending requests)\n"
            "  * scope='decided_by_me' with decision='approved'|'rejected' (historical decisions PERSONALLY made by me as reviewer; includes Stage-1 decisions)\n"
            "  * scope='pending_combined' (when a reviewer asks generally for 'pending requests' without specifying 'my' vs 'to approve')\n"
            "  * date_range: today|yesterday|this_week|last_week|this_month|last_month|last_7_days|recent|last_30_days|this_year\n"
            "  * categories: optional comma-separated subset (leave,wfh,comp_off,learning_approval,reimbursement)\n"
            "- Use get_employee_profile for identity, probation, department, joining date, status.\n"
            "- Use get_leave_balance for EL/SL/CL balances (`employee` only if another person is named).\n"
            "- Use get_allowance_balance for learning allowance entitlement, reserved, utilized, and available INR amounts.\n"
            "- Use get_reimbursement_requests for personal/team/pending course approvals (LRN-xxxxx) and reimbursement claims (RMB-xxxxx).\n"
            "- Use get_comp_off_balance for Comp-off (compensatory off) balance, available/reserved/expired days, and expiry dates.\n"
            "- Use get_comp_off_claims for personal/team/pending approval Comp-off claims (scope='mine'|'approvals'|'team').\n"
            "- Use get_leave_requests (with request_id if LV-xxxxx given) to check leave status or current reviewer.\n"
            "- Use get_wfh_eligibility for WFH/remote/hybrid eligibility questions.\n"
            "- Use get_wfh_usage for weekly WFH days used, pending, or remaining capacity (pass week_of ISO date for next/specific week).\n"
            "- Use get_wfh_requests for personal/team/pending approval WFH requests (scope='mine'|'approvals'|'team', status, start_date, end_date).\n"
            "- Use get_manager_details for who approves/handles the caller's own requests.\n"
            "- Use get_team_members / get_team_leave_requests (omit `department` and `employee` unless a specific department or person is named; set actionable_only=true if 'needs my review/approval').\n"
            "- Use get_departments for assigned/company departments; get_department_stats for department summaries, headcount, managers, employees, pending leave counts, or comparisons (omit `department` for all authorized, or comma-separated names to compare).\n"
            "- Use get_upcoming_holidays for office holidays, monthly calendars, next working day, or Hyderabad vs Visakhapatnam differences.\n"
            "- Use get_audit_logs (HR Admin only) for who created/assigned/updated departments, employees, or leave actions.\n"
            "- Use get_notifications for inbox/alerts.\n"
            "- Use query_tasks to answer ANY question about assigned tasks, pending/completed/todo/in-progress tasks, overdue tasks, tasks due today, who assigned a task, or tasks assigned to a team (scope='mine' for caller's tasks, scope='assigned_by_me' for tasks caller assigned to their team, scope='all' for HR Admin/Dept HR; status='todo'|'in_progress'|'done'; overdue=true for overdue; due_from=due_to=today for 'due today'; assigned_to for a specific person).\n"
            "- Never include actor_id or confirmation_id.\n"
            'Return JSON: {{"calls": [{{"tool_name": str, "arguments": dict, "depends_on_previous": bool}}]}}.',
        ),
        ("human", "{history}\n\nRequest: {query}"),
    ]
)


def _format_history(chat_history: Optional[List[Dict[str, str]]]) -> str:
    if not chat_history:
        return ""
    recent = chat_history[-4:]
    return "Recent conversation:\n" + "\n".join(
        f"{t['role'].upper()}: {t['content']}" for t in recent
    )


def _coerce_arg(value: Any, schema_info: Dict[str, Any]) -> Any:
    if value is None:
        return None
    target_type = schema_info.get("type")
    if not target_type and "anyOf" in schema_info:
        types = [s.get("type") for s in schema_info["anyOf"] if s.get("type") and s.get("type") != "null"]
        target_type = types[0] if types else None
    if target_type == "integer" and isinstance(value, str):
        return int(value.strip())
    if target_type == "boolean" and isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return value


class EnterpriseMCPClient:
    def __init__(self) -> None:
        self._client = Client(mcp)
        self._tool_catalog: Optional[List[Dict[str, Any]]] = None
        self._tool_schemas: Dict[str, Dict[str, Any]] = {}
        self._actor_tools: set = set()

    async def _load_tool_catalog(self) -> List[Dict[str, Any]]:
        if self._tool_catalog is not None:
            return self._tool_catalog
        async with self._client:
            tools = await self._client.list_tools()
        catalog = []
        schemas: Dict[str, Dict[str, Any]] = {}
        actor_tools: set = set()
        for t in tools:
            schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
            props = schema.get("properties", {})
            required = set(schema.get("required", []))
            visible_props = {k: v for k, v in props.items() if k not in _HIDDEN_PARAMS}
            params = ", ".join(
                f"{name}{'*' if name in required else ''}: {info.get('type', 'any')}"
                for name, info in visible_props.items()
            ) or "(no parameters)"
            if "actor_id" in props:
                actor_tools.add(t.name)
            schemas[t.name] = visible_props
            catalog.append(
                {"name": t.name, "description": (t.description or "").strip(), "params": params}
            )
        self._actor_tools = actor_tools
        self._tool_schemas = schemas
        self._tool_catalog = catalog
        return catalog

    async def call_tool(self, name: str, actor: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
        kwargs.pop("actor_id", None)
        await self._load_tool_catalog()
        call_args = {**kwargs, "actor_id": actor["id"]} if name in self._actor_tools else dict(kwargs)
        async with self._client:
            result = await self._client.call_tool(name, call_args)
        data = getattr(result, "data", None)
        if data is None:
            try:
                data = json.loads(result.content[0].text)
            except Exception:
                data = {"result": str(result)}
        safe_log = {k: v for k, v in kwargs.items() if k != "confirmation_id"}
        logger.info(f"MCP tool invoked: {name}({safe_log}) as {actor.get('employee_id')}")
        return {"tool_used": name, "arguments": safe_log, "result": data}

    def _validate_arguments(self, tool_name: str, raw_args: Dict[str, Any]) -> Dict[str, Any]:
        allowed_props = self._tool_schemas.get(tool_name, {})
        cleaned: Dict[str, Any] = {}
        for k, v in (raw_args or {}).items():
            if k in _HIDDEN_PARAMS or k not in allowed_props:
                continue
            if v in (None, "", []):
                continue
            if (
                tool_name in ("get_team_members", "get_team_leave_requests")
                and k in ("department", "employee")
                and isinstance(v, str)
                and v.strip().lower() in ("me", "my", "mine", "myself", "self", "my team")
            ):
                continue
            try:
                cleaned[k] = _coerce_arg(v, allowed_props[k])
            except (ValueError, TypeError):
                continue
        return cleaned

    def _prepare_calls(
        self, raw_calls: List[PlannedToolCall], valid_names: set
    ) -> List[PlannedToolCall]:
        """Validate, deduplicate, cap to max_mcp_tools_per_turn, and keep multi-tool read-only."""
        deduped: List[PlannedToolCall] = []
        seen_keys: set = set()
        for call in raw_calls:
            if call.tool_name not in valid_names:
                logger.warning(f"Skipping unknown planned tool {call.tool_name!r}")
                continue
            if call.tool_name in LEAVE_WRITE_TOOLS:
                logger.warning(f"Blocking unconfirmed leave write tool {call.tool_name!r} in planner")
                continue
            cleaned_args = self._validate_arguments(call.tool_name, call.arguments)
            sig = (call.tool_name, json.dumps(cleaned_args, sort_keys=True, default=str))
            if sig in seen_keys:
                continue
            seen_keys.add(sig)
            deduped.append(
                PlannedToolCall(
                    tool_name=call.tool_name,
                    arguments=cleaned_args,
                    depends_on_previous=bool(call.depends_on_previous),
                )
            )
            if len(deduped) >= settings.max_mcp_tools_per_turn:
                break

        if len(deduped) > 1:
            # Multi-tool execution in Phase 5 is strictly read-only.
            read_only = [c for c in deduped if c.tool_name not in WRITE_TOOLS]
            if read_only:
                deduped = read_only
            else:
                deduped = deduped[:1]
        return deduped

    async def execute_plan(
        self, calls: List[PlannedToolCall], actor: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute a validated list of tool calls (concurrent independent batches + sequential deps)."""
        await self._load_tool_catalog()
        valid_names = set(self._tool_schemas.keys())
        prepared = self._prepare_calls(calls, valid_names)
        if not prepared:
            return {"tool_used": None, "arguments": {}, "result": {"error": "No valid tool calls planned."}, "tool_calls": []}

        # Partition into batches: consecutive calls with depends_on_previous=False run together.
        batches: List[List[PlannedToolCall]] = []
        for c in prepared:
            if not batches or c.depends_on_previous:
                batches.append([c])
            else:
                batches[-1].append(c)

        executed: List[Dict[str, Any]] = []

        async def _run_one(call: PlannedToolCall) -> Dict[str, Any]:
            try:
                env = await self.call_tool(call.tool_name, actor, **call.arguments)
                res = env.get("result")
                ok = not (isinstance(res, dict) and (res.get("error") or res.get("unauthorized")))
                return {
                    "tool_name": call.tool_name,
                    "arguments": call.arguments,
                    "result": res,
                    "ok": ok,
                }
            except Exception as exc:
                logger.exception(f"Tool {call.tool_name} failed")
                return {
                    "tool_name": call.tool_name,
                    "arguments": call.arguments,
                    "result": {"error": f"The {call.tool_name} tool failed: {exc}"},
                    "ok": False,
                }

        for batch in batches:
            if len(batch) == 1:
                executed.append(await _run_one(batch[0]))
            else:
                results = await asyncio.gather(*[_run_one(c) for c in batch])
                executed.extend(results)

        if len(executed) == 1:
            single = executed[0]
            return {
                "tool_used": single["tool_name"],
                "arguments": single["arguments"],
                "result": single["result"],
                "tool_calls": executed,
            }

        return {
            "tool_used": ", ".join(e["tool_name"] for e in executed),
            "arguments": {},
            "result": {
                "multi_tool": True,
                "count": len(executed),
                "calls": executed,
            },
            "tool_calls": executed,
        }

    async def _llm_plan(
        self,
        query: str,
        actor: Dict[str, Any],
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> Optional[List[PlannedToolCall]]:
        """Ask the LLM for 1..N MCP tool calls in a single structured call."""
        catalog = await self._load_tool_catalog()
        catalog = [t for t in catalog if t["name"] not in LEAVE_WRITE_TOOLS]
        catalog_text = "\n".join(f"- {t['name']}({t['params']}): {t['description']}" for t in catalog)
        valid_names = {t["name"] for t in catalog}

        plan: MultiToolPlan = await invoke_llm_structured(
            MultiToolPlan,
            _ROUTING_PROMPT.format_messages(
                max_tools=settings.max_mcp_tools_per_turn,
                today=describe_today(),
                user_name=actor["name"],
                user_eid=actor["employee_id"],
                user_role=actor["role"],
                tool_catalog=catalog_text,
                history=_format_history(chat_history),
                query=query,
            ),
        )
        prepared = self._prepare_calls(plan.calls, valid_names)
        if not prepared:
            logger.warning("LLM planner produced no valid tool calls; using fallback router")
            return None
        return prepared

    async def route(
        self,
        query: str,
        actor: Dict[str, Any],
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        planned: Optional[List[PlannedToolCall]] = None
        try:
            planned = await self._llm_plan(query, actor, chat_history=chat_history)
        except Exception:
            logger.exception("LLM tool planning failed; falling back to deterministic router")

        if planned is not None:
            return await self.execute_plan(planned, actor)

        try:
            return await self._stem_route(query, actor)
        except Exception as exc:
            logger.exception("Stemming fallback router also failed")
            return {"tool_used": None, "arguments": {}, "error": str(exc), "tool_calls": []}

    async def _stem_route(self, query: str, actor: Dict[str, Any]) -> Dict[str, Any]:
        """Deterministic, strictly read-only multi-tool fallback enforcing RBAC."""
        stems = stem_tokens(query)
        low = query.lower()

        def has(k: str) -> bool:
            return stem_word(k) in stems

        calls: List[PlannedToolCall] = []

        # Leave request ID lookup (e.g. LV-27001)
        m_req = _REQ_ID_RE.search(query)
        if m_req:
            calls.append(PlannedToolCall(tool_name="get_leave_requests", arguments={"request_id": m_req.group(1).upper()}))

        # Team queries
        if (has("team") or "direct report" in low or "reports to me" in low or "assigned approvals" in low or "awaiting my" in low) and not has("task"):
            if has("leav") or has("request") or has("pending") or has("approv") or has("awaiting"):
                args: Dict[str, Any] = {}
                if has("pending"):
                    args["status"] = "pending"
                elif has("approv"):
                    args["status"] = "approved"
                elif has("reject"):
                    args["status"] = "rejected"
                if "my approval" in low or "awaiting my" in low or "my review" in low:
                    args["actionable_only"] = True
                    args.pop("status", None)
                calls.append(PlannedToolCall(tool_name="get_team_leave_requests", arguments=args))
            else:
                calls.append(PlannedToolCall(tool_name="get_team_members", arguments={}))

        # Department queries
        if has("depart") and ("assigned" in low or "all department" in low or "my department" in low or "departments" in low):
            calls.append(PlannedToolCall(tool_name="get_departments", arguments={}))

        # Notifications
        if has("notif") or "unread" in low or "inbox" in low:
            calls.append(PlannedToolCall(tool_name="get_notifications", arguments={"unread_only": "unread" in low}))

        # Reporting manager queries
        if has("manager") or "reports to" in low or "who handles my" in low:
            calls.append(PlannedToolCall(tool_name="get_manager_details", arguments={}))

        # Leave balance queries
        if has("balanc") or has("remain") or has("avail") or has("reserv") or ("how many" in low and has("leav")):
            args = {}
            if has("earned") or " el " in f" {low} ":
                args["leave_type"] = "EL"
            elif has("sick") or " sl " in f" {low} ":
                args["leave_type"] = "SL"
            elif has("casual") or " cl " in f" {low} ":
                args["leave_type"] = "CL"
            calls.append(PlannedToolCall(tool_name="get_leave_balance", arguments=args))

        # Leave request queries
        if not m_req and has("leav") and (has("request") or has("applic") or has("status") or has("pending") or has("approv") or has("reject")):
            args = {}
            if has("pending"):
                args["status"] = "pending"
            elif has("approv"):
                args["status"] = "approved"
            elif has("reject"):
                args["status"] = "rejected"
            calls.append(PlannedToolCall(tool_name="get_leave_requests", arguments=args))

        # Employee profile queries
        if has("profil") or has("probat") or has("join") or "employee id" in low or has("depart") or "employment status" in low:
            calls.append(PlannedToolCall(tool_name="get_employee_profile", arguments={}))

        # Existing task queries
        if has("task") or has("ticket") or has("assignment") or has("todo"):
            args = {}
            if _ASSIGNED_BY_ME.search(query):
                args["scope"] = "assigned_by_me"
            for stem, status in _STATUS_STEMS.items():
                if stem in stems:
                    args["status"] = status
                    break
            for stem, pr in _PRIORITY_STEMS.items():
                if stem in stems:
                    args["priority"] = pr
                    break
            if has("overdue") or has("late"):
                args["overdue"] = True
            if has("today"):
                if "due" in query.lower() or "complete" in query.lower() or "finish" in query.lower():
                    args["due_from"] = args["due_to"] = today_local().isoformat()
                else:
                    args["created_from"] = args["created_to"] = today_local().isoformat()
            elif has("yesterday"):
                y = (today_local() - timedelta(days=1)).isoformat()
                args["created_from"] = args["created_to"] = y
            calls.append(PlannedToolCall(tool_name="query_tasks", arguments=args))

        if not calls:
            ql = query.lower()
            if "audit" in ql or "history" in ql:
                calls.append(PlannedToolCall(tool_name="get_audit_logs", arguments={}))
            elif "holiday" in ql:
                calls.append(PlannedToolCall(tool_name="get_upcoming_holidays", arguments={}))
            elif "stat" in ql or ("department" in ql and ("summary" in ql or "count" in ql or "compare" in ql)):
                calls.append(PlannedToolCall(tool_name="get_department_stats", arguments={}))

        return await self.execute_plan(calls, actor)


mcp_client = EnterpriseMCPClient()
