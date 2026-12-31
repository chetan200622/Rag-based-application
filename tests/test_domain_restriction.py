"""Regression tests for IntelliHR domain restriction & out-of-domain redirect."""
from unittest.mock import AsyncMock, patch

import pytest

from graph.nodes import (
    _DIRECT_PROMPT,
    _OUT_OF_DOMAIN_MSG,
    _UNAVAILABLE_MSG,
    ClassifyQueryOutput,
    generate_direct,
    generate_from_context,
)
from graph.routing import route_decision, verify_answer_function
from tests.conftest import needs_db

ALL_ROLES = ("hr_admin", "dept_hr", "manager", "employee")


def test_out_of_domain_classification_model_and_routing():
    out = ClassifyQueryOutput(query_type="out_of_domain")
    assert out.query_type == "out_of_domain"
    assert out.need_retrieval is False
    assert out.need_tools is False
    assert route_decision(out.model_dump()) == "direct_path"
    assert verify_answer_function({"verification": "OUT_OF_DOMAIN"}) == "verified"


def test_direct_prompt_forbids_general_knowledge_answers():
    rendered = " ".join(m.content for m in _DIRECT_PROMPT.format_messages(question="test", history=""))
    assert "answer using only general knowledge" not in rendered.lower()
    assert "strict domain rule" in rendered.lower()
    assert "never answer unrelated general-knowledge questions" in rendered.lower()


@pytest.mark.parametrize("role", ALL_ROLES)
async def test_out_of_domain_redirects_with_zero_llm_calls_all_roles(role):
    state = {
        "question": "Who is Virat Kohli?",
        "original_question": "Who is Virat Kohli?",
        "query_type": "out_of_domain",
        "user": {"id": "u1", "name": "Test User", "role": role},
        "history": [],
    }
    with patch("graph.nodes.invoke_llm", new_callable=AsyncMock) as mock_llm:
        res = await generate_direct(state)
    assert mock_llm.await_count == 0
    assert res["final_answer"] == _OUT_OF_DOMAIN_MSG
    assert res["verification"] == "OUT_OF_DOMAIN"
    assert res["sources"] == []


@pytest.mark.parametrize("role", ALL_ROLES)
async def test_greetings_and_thanks_allowed_zero_llm_all_roles(role):
    for q in ("Hello", "Thank you!", "Goodbye"):
        state = {
            "question": q,
            "original_question": q,
            "query_type": "general_knowledge",
            "user": {"id": "u1", "name": "Asha Rao", "role": role},
            "history": [],
        }
        with patch("graph.nodes.invoke_llm", new_callable=AsyncMock) as mock_llm:
            res = await generate_direct(state)
        assert mock_llm.await_count == 0
        assert "IntelliHR" in res["final_answer"] or "welcome" in res["final_answer"].lower() or "goodbye" in res["final_answer"].lower()


async def test_missing_policy_context_returns_unavailable_without_hallucinating():
    state = {
        "question": "What is our pet adoption reimbursement policy?",
        "original_question": "What is our pet adoption reimbursement policy?",
        "relevant_docs": [],
        "user": {"id": "u1", "name": "Asha", "role": "employee"},
        "history": [],
    }
    with patch("graph.nodes.invoke_llm", new_callable=AsyncMock) as mock_llm:
        res = await generate_from_context(state)
    assert mock_llm.await_count == 0
    assert res["final_answer"] == _UNAVAILABLE_MSG
    assert "could not find information" in res["final_answer"].lower()


@pytest.mark.parametrize(
    "question,expected_not_ood",
    [
        ("Who is Virat Kohli?", False),
        ("Who won IPL 2026?", False),
        ("Can I apply for leave to watch an IPL match?", True),
        ("What is the earned leave notice period?", True),
        ("What can you help me with?", True),
    ],
)
async def test_live_classifier_domain_and_mixed_intent(question, expected_not_ood):
    """Live LLM classification test (skipped gracefully if Groq is rate-limited)."""
    from core.llm import LLMUnavailableError
    from graph.nodes import classify_query

    state = {
        "question": question,
        "user": {"role": "employee", "name": "Test"},
        "history": [],
    }
    try:
        res = await classify_query(state)
    except LLMUnavailableError:
        pytest.skip("Groq LLM unavailable / rate-limited during test run")

    if expected_not_ood:
        assert res["query_type"] != "out_of_domain", f"Wrongly rejected HR/meta query: {question} -> {res}"
    else:
        assert res["query_type"] == "out_of_domain", f"Failed to block unrelated query: {question} -> {res}"
