"""
MCP routing client.

`route()` is LLM-driven: the model picks a tool and fills in arguments from a
live catalog pulled off the FastMCP server, validating arguments against the
tool's schema before execution.

Identity: every call is made on behalf of the signed-in user (`actor`). The
client injects `actor_id` into each tool call itself and hides that parameter
from the LLM, so a prompt cannot impersonate anyone.

A deterministic, RBAC-safe router (`_stem_route`) is the fallback when the LLM
call fails. It is strictly read-only.
"""
import json
import re
from datetime import timedelta
from typing import Any, Dict, List, Optional

from fastmcp import Client
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from app.logging_config import logger
from core.llm import get_llm, invoke_with_backoff
from core.text_processing import stem_tokens, stem_word
from core.timeutil import describe_today, today_local
from mcp_server.server import mcp

_HIDDEN_PARAMS = {"actor_id"}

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


class ToolCallDecision(BaseModel):
    tool_name: str = Field(..., description="Name of the MCP tool to call")
    arguments: Dict[str, Any] = Field(default_factory=dict)


_ROUTING_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are the tool-routing step of IntelliHR, an enterprise HR & task assistant.\n"
            "Choose exactly ONE tool and the minimal arguments to pass it.\n\n"
            "Today is {today}. The signed-in user is {user_name} (employee id "
            "{user_eid}, role: {user_role}). 'me'/'my'/'I' always refer to this user.\n\n"
            "Available tools:\n{tool_catalog}\n\n"
            "Tool selection rules:\n"
            "- Employee profile ('what is my employee ID', 'when did I join', 'am I on probation', "
            "'which department/office am I in', 'my profile', or looking up a colleague) -> get_employee_profile.\n"
            "- Leave balance ('how many leaves/earned/sick/casual leaves do I have', 'available/remaining/reserved leave', "
            "or a manager/HR asking about a specific employee's balance) -> get_leave_balance. "
            "Use leave_type='EL'|'SL'|'CL' if specified; pass `employee` ONLY if another person is named.\n"
            "- Own leave requests ('show my leave requests', 'status of LV-27001', 'was my leave approved', "
            "'why was my leave rejected') -> get_leave_requests. Pass `request_id` if an LV-... ID is given.\n"
            "- Reporting manager ('who is my reporting manager', 'who handles my leave requests') -> get_manager_details.\n"
            "- Team members (manager/HR asking 'who reports to me', 'show my team', 'how many in my team') -> get_team_members.\n"
            "- Team leave requests (manager/HR asking 'pending leave requests from my team', "
            "'requests waiting for my review', or a manager asking for a direct report's leave requests) -> get_team_leave_requests.\n"
            "- Listing directory -> list_employees.\n"
            "- Assigning/reminding tasks -> assign_task. Listing tasks -> query_tasks. Updating tasks -> update_task.\n"
            "- Use conversation history to resolve follow-ups (e.g. 'What about sick leave?' after checking leave balance -> "
            "get_leave_balance with leave_type='SL').\n"
            "- Only include arguments that the chosen tool accepts; NEVER include actor_id.\n"
            "- Use web_search ONLY for external non-company general web queries.\n"
            "Respond with a single JSON object with keys: tool_name (string) and arguments (JSON object).",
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
        for hidden in _HIDDEN_PARAMS:
            kwargs.pop(hidden, None)  # never trust the model for identity
        await self._load_tool_catalog()
        call_args = {**kwargs, "actor_id": actor["id"]} if name in self._tool_tools_set() else dict(kwargs)
        async with self._client:
            result = await self._client.call_tool(name, call_args)
        data = getattr(result, "data", None)
        if data is None:
            try:
                data = json.loads(result.content[0].text)
            except Exception:
                data = {"result": str(result)}
        logger.info(f"MCP tool invoked: {name}({kwargs}) as {actor.get('employee_id')}")
        return {"tool_used": name, "arguments": kwargs, "result": data}

    def _tool_tools_set(self) -> set:
        return self._actor_tools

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

    async def _llm_decide(
        self,
        query: str,
        actor: Dict[str, Any],
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> Optional[ToolCallDecision]:
        """Ask the LLM which tool to call. Returns None if it picked nothing usable."""
        catalog = await self._load_tool_catalog()
        catalog_text = "\n".join(f"- {t['name']}({t['params']}): {t['description']}" for t in catalog)
        valid_names = {t["name"] for t in catalog}

        llm = get_llm().with_structured_output(ToolCallDecision, method="json_mode")
        decision: ToolCallDecision = await invoke_with_backoff(
            llm,
            _ROUTING_PROMPT.format_messages(
                today=describe_today(),
                user_name=actor["name"],
                user_eid=actor["employee_id"],
                user_role=actor["role"],
                tool_catalog=catalog_text,
                history=_format_history(chat_history),
                query=query,
            ),
        )
        if decision.tool_name not in valid_names:
            logger.warning(f"LLM router chose unknown tool {decision.tool_name!r}; using fallback router")
            return None
        decision.arguments = self._validate_arguments(decision.tool_name, decision.arguments)
        return decision

    async def route(
        self,
        query: str,
        actor: Dict[str, Any],
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        decision: Optional[ToolCallDecision] = None
        try:
            decision = await self._llm_decide(query, actor, chat_history=chat_history)
        except Exception:
            logger.exception("LLM tool routing failed; falling back to stemming router")

        if decision is not None:
            try:
                return await self.call_tool(decision.tool_name, actor, **decision.arguments)
            except Exception as exc:
                logger.exception(f"Tool {decision.tool_name} failed")
                return {
                    "tool_used": decision.tool_name,
                    "arguments": decision.arguments,
                    "result": {"error": f"The {decision.tool_name} tool failed: {exc}"},
                }
        try:
            return await self._stem_route(query, actor)
        except Exception as exc:
            logger.exception("Stemming fallback router also failed")
            return {"tool_used": None, "arguments": {}, "error": str(exc)}

    async def _stem_route(self, query: str, actor: Dict[str, Any]) -> Dict[str, Any]:
        """Deterministic, strictly read-only fallback enforcing the same RBAC tools."""
        stems = stem_tokens(query)
        low = query.lower()

        def has(k: str) -> bool:
            return stem_word(k) in stems

        # Leave request ID lookup (e.g. LV-27001)
        m_req = _REQ_ID_RE.search(query)
        if m_req:
            return await self.call_tool("get_leave_requests", actor, request_id=m_req.group(1).upper())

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
                return await self.call_tool("get_team_leave_requests", actor, **args)
            return await self.call_tool("get_team_members", actor)

        # Reporting manager queries
        if has("manager") or "reports to" in low or "who handles my" in low:
            return await self.call_tool("get_manager_details", actor)

        # Leave balance queries
        if has("balanc") or has("remain") or has("avail") or has("reserv") or ("how many" in low and has("leav")):
            args = {}
            if has("earned") or " el " in f" {low} ":
                args["leave_type"] = "EL"
            elif has("sick") or " sl " in f" {low} ":
                args["leave_type"] = "SL"
            elif has("casual") or " cl " in f" {low} ":
                args["leave_type"] = "CL"
            return await self.call_tool("get_leave_balance", actor, **args)

        # Leave request queries
        if has("leav") and (has("request") or has("applic") or has("status") or has("pending") or has("approv") or has("reject")):
            args = {}
            if has("pending"):
                args["status"] = "pending"
            elif has("approv"):
                args["status"] = "approved"
            elif has("reject"):
                args["status"] = "rejected"
            return await self.call_tool("get_leave_requests", actor, **args)

        # Employee profile queries
        if has("profil") or has("probat") or has("join") or "employee id" in low or has("depart"):
            return await self.call_tool("get_employee_profile", actor)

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
            return await self.call_tool("query_tasks", actor, **args)

        return await self.call_tool("web_search", actor, query=query)


mcp_client = EnterpriseMCPClient()
