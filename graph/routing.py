"""Pure routing/decision functions for the LangGraph conditional edges.
Kept separate from graph/nodes.py so the branching logic is easy to unit test."""
from app.config import settings
from graph.state import State
from mcp_server.server import WRITE_TOOLS


def route_decision(state: State) -> str:
    """First fork after classify_query: decides which sub-graph to enter."""
    qt = state.get("query_type")
    if qt == "leave_action_needed":
        return "leave_action_path"
    if qt == "eligibility_needed":
        return "eligibility_path"

    need_retrieval = state.get("need_retrieval", False)
    need_tools = state.get("need_tools", False)

    if need_retrieval and need_tools:
        return "both_path"
    if need_retrieval:
        return "retrieval_path"
    if need_tools:
        return "tool_path"
    return "direct_path"


def route_after_relevance(state: State) -> str:
    """CRAG-style fork: if no relevant docs were found (and we still have
    retries left), fall back to internal query rewrite + retrieve."""
    relevant_docs = state.get("relevant_docs", [])
    retry_count = state.get("retry_count", 0)

    if relevant_docs:
        return "valid"
    if retry_count >= settings.max_verification_retries:
        return "valid"
    return "invalid"


def verify_answer_function(state: State) -> str:
    """Self-RAG verification fork: accept the answer, or loop back to
    rewrite/retry if the LLM says the answer isn't grounded in context."""
    if state.get("tool_used") in WRITE_TOOLS:
        return "verified"
    if state.get("eligibility_result"):
        return "verified"
    if state.get("final_context") and state.get("tool_used") and not state.get("need_retrieval"):
        return "verified"

    verification = state.get("verification", "").lower()
    retry_count = state.get("retry_count", 0)

    if verification in (
        "unavailable",
        "out_of_domain",
        "tool_grounded",
        "eligibility_grounded",
        "action_grounded",
        "confirmation_pending",
        "action_cancelled",
        "action_denied",
    ):
        return "verified"
    if "yes" in verification:
        return "verified"
    if retry_count >= settings.max_verification_retries:
        return "verified"
    return "not_verified"
