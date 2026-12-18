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
from core.llm import get_llm, invoke_with_backoff
from core.text_processing import stem_tokens, stem_word
from core.timeutil import describe_today, today_local
from mcp_server.server import WRITE_TOOLS, mcp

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
            "You are the tool-planning step of IntelliHR, an enterprise HR & task assistant.\n"
            "Select the minimal list of MCP tool calls (1 to {max_tools}) needed to answer the user's request.\n\n"
            "Today is {today}. The signed-in user is {user_name} (employee id "
            "{user_eid}, role: {user_role}). 'me'/'my'/'I' always refer to this user.\n\n"
            "Available tools:\n{tool_catalog}\n\n"
            "Tool planning rules:\n"
            "- Use multiple read tools in `calls` whenever the user asks multiple questions in one message "
            "(e.g. 'Am I on probation and how many earned leaves do I have?' -> "
            "[get_employee_profile(), get_leave_balance(leave_type='EL')]; "
            "'Show my pending tasks and earned leave balance' -> "
            "[query_tasks(status='todo'), get_leave_balance(leave_type='EL')]; "
            "'Show my leave balance and pending leave requests' -> "
            "[get_leave_balance(), get_leave_requests(status='pending')]).\n"
            "- Write tools (assign_task, update_task) may ONLY be planned as a single-item plan.\n"
            "- Employee profile ('employee ID', 'when did I join', 'am I on probation', 'department/office', "
            "'employment status', 'my profile', or colleague lookup) -> get_employee_profile.\n"
            "- Leave balance ('leaves/earned/sick/casual remaining/available/reserved') -> get_leave_balance "
            "(pass leave_type='EL'|'SL'|'CL' if specified; pass `employee` ONLY if another person is named).\n"
            "- Own leave requests ('leave requests', 'LV-27001', 'approved/rejected') -> get_leave_requests.\n"
            "- Reporting manager ('who is my reporting manager') -> get_manager_details.\n"
            "- Manager/HR team queries ('who reports to me', 'team members') -> get_team_members (omit `employee` for own team).\n"
            "- Manager/HR team leave requests -> get_team_leave_requests.\n"
            "- Directory list -> list_employees. Tasks -> assign_task / query_tasks / update_task.\n"
            "- Set `depends_on_previous: true` ONLY if a later call depends on an earlier call's output.\n"
            "- Never include `actor_id` in arguments.\n"
            'Respond with a single JSON object with key "calls": an array of objects, each having '
            '"tool_name" (string), "arguments" (object), and "depends_on_previous" (boolean).',
        ),
        ("human", "{history}\n\nCurrent request: {query}"),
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
        catalog_text = "\n".join(f"- {t['name']}({t['params']}): {t['description']}" for t in catalog)
        valid_names = {t["name"] for t in catalog}

        llm = get_llm().with_structured_output(MultiToolPlan, method="json_mode")
        plan: MultiToolPlan = await invoke_with_backoff(
            llm,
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
        if (has("team") or "direct report" in low or "reports to me" in low) and not has("task"):
            if has("leav") or has("request") or has("pending"):
                args: Dict[str, Any] = {}
                if has("pending"):
                    args["status"] = "pending"
                elif has("approv"):
                    args["status"] = "approved"
                elif has("reject"):
                    args["status"] = "rejected"
                calls.append(PlannedToolCall(tool_name="get_team_leave_requests", arguments=args))
            else:
                calls.append(PlannedToolCall(tool_name="get_team_members", arguments={}))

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
                args["created_from"] = args["created_to"] = today_local().isoformat()
            elif has("yesterday"):
                y = (today_local() - timedelta(days=1)).isoformat()
                args["created_from"] = args["created_to"] = y
            calls.append(PlannedToolCall(tool_name="query_tasks", arguments=args))

        if not calls:
            calls.append(PlannedToolCall(tool_name="web_search", arguments={"query": query}))

        return await self.execute_plan(calls, actor)


mcp_client = EnterpriseMCPClient()
