"""
Deterministic, strictly read-only personalized eligibility service (Phase 5).

Combines:
  - Retrieved HR policy chunks (RAG evidence + citations)
  - Live PostgreSQL records fetched via FastMCP read tools (MCP)
  - Pure Python business rules in core/leave_policy.py

Never writes to the database and never fabricates missing records.
"""
import asyncio
import re
from datetime import date
from typing import Any, Dict, List, Optional

from langchain_core.documents import Document

from core.leave_policy import (
    calculate_working_days,
    detect_policy_rule_conflicts,
    is_valid_half_day_increment,
    required_notice_and_approval,
    working_days_notice_between,
)
from core.timeutil import extract_date_range_from_text, parse_date, reference_today
from db.leave_repository import normalize_leave_type
from mcp_server.client import mcp_client


def _format_rag_citations(docs: Optional[List[Document]]) -> List[str]:
    citations: List[str] = []
    seen = set()
    for d in docs or []:
        meta = d.metadata or {}
        doc_id = (meta.get("document_id") or "").strip()
        title = (meta.get("title") or meta.get("source") or "Company Policy").strip()
        sec_id = (meta.get("section_id") or "").strip()
        sec_title = (meta.get("section_title") or "").strip()
        page = meta.get("page")
        parts = [f"{doc_id} — {title}" if doc_id else title]
        if sec_id:
            parts.append(f"Section {sec_id}" + (f" ({sec_title})" if sec_title else ""))
        if page:
            parts.append(f"Page {page}")
        label = ", ".join(parts)
        if label not in seen:
            seen.add(label)
            citations.append(label)
    return citations


def _is_self_ref(actor: Dict[str, Any], target_employee: Optional[str]) -> bool:
    if not target_employee or not target_employee.strip():
        return True
    low = target_employee.strip().lower().lstrip("@")
    return low in (
        "me",
        "myself",
        "self",
        "i",
        "my",
        (actor.get("employee_id") or "").lower(),
        (actor.get("name") or "").lower(),
    )


def _extract_leave_type_and_days_from_text(text: str) -> tuple[Optional[str], Optional[float]]:
    low = (text or "").lower()
    lt = None
    if re.search(r"\b(?:earned\s+leave|el)\b", low):
        lt = "EL"
    elif re.search(r"\b(?:sick\s+leave|medical\s+leave|sl)\b", low):
        lt = "SL"
    elif re.search(r"\b(?:casual\s+leave|cl)\b", low):
        lt = "CL"
    elif re.search(r"\b(?:leave\s+without\s+pay|unpaid\s+leave|lwp)\b", low):
        lt = "LWP"

    days: Optional[float] = None
    m_d = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:working\s*)?days?\b", low)
    if m_d:
        days = float(m_d.group(1))
    elif re.search(r"\bhalf[\s-]?day\b", low):
        days = 0.5
    return lt, days


async def evaluate_leave_eligibility(
    actor: Dict[str, Any],
    *,
    leave_type: Optional[str] = None,
    requested_days: Optional[float] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    leave_year: Optional[int] = None,
    target_employee: Optional[str] = None,
    retrieved_docs: Optional[List[Document]] = None,
    raw_question: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically evaluate leave eligibility using FastMCP read tools + policy rules."""
    policy_citations = _format_rag_citations(retrieved_docs)
    conflicts = detect_policy_rule_conflicts([d.page_content for d in (retrieved_docs or [])])

    # Quick authorization gate when an employee asks about someone else's eligibility
    if not _is_self_ref(actor, target_employee) and actor.get("role") == "employee":
        # Still run get_leave_balance so server-side MCP RBAC records the denial cleanly
        denied = await mcp_client.call_tool("get_leave_balance", actor, employee=target_employee)
        return {
            "domain": "leave",
            "eligibility_status": "unauthorized",
            "employee_id": None,
            "failed_reasons": [denied["result"].get("error", "Unauthorized access denied.")],
            "missing_information": [],
            "checks": [],
            "policy_references": policy_citations,
            "mcp_sources": [
                {"tool": "get_leave_balance", "result": denied["result"]}
            ],
            "policy_conflicts": conflicts,
            "read_only": True,
        }

    # Deterministic extraction safety net when an LLM classifier omits optional fields
    if raw_question and (not leave_type or requested_days is None):
        det_lt, det_days = _extract_leave_type_and_days_from_text(raw_question)
        if not leave_type and det_lt:
            leave_type = det_lt
        if requested_days is None and det_days is not None:
            requested_days = det_days

    # Normalize leave type if supplied
    norm_lt: Optional[str] = None
    lt_error: Optional[str] = None
    if leave_type:
        try:
            norm_lt = normalize_leave_type(leave_type, allow_lwp=True)
        except Exception as exc:
            lt_error = str(exc)

    # Parse dates (explicit first, then deterministic natural-language date extraction)
    parsed_start: Optional[date] = None
    parsed_end: Optional[date] = None
    date_error: Optional[str] = None
    date_clarification: Optional[str] = None

    nl_dates = extract_date_range_from_text(raw_question or "") if raw_question else None
    if nl_dates and nl_dates.get("ambiguous"):
        date_clarification = nl_dates.get("clarification")
    else:
        try:
            parsed_start = parse_date(start_date)
            parsed_end = parse_date(end_date)
            if not parsed_start and nl_dates and nl_dates.get("start_date"):
                parsed_start = nl_dates["start_date"]
                parsed_end = nl_dates["end_date"] or parsed_start
            if parsed_start and not parsed_end:
                parsed_end = parsed_start
            if parsed_start and parsed_end and parsed_end < parsed_start:
                date_error = "start_date cannot be after end_date."
        except ValueError as exc:
            date_error = f"Invalid date provided: {exc}"

    target_yr = leave_year
    if target_yr is None and parsed_start is not None:
        target_yr = parsed_start.year

    # Concurrent read-only FastMCP calls
    prof_coro = mcp_client.call_tool("get_employee_profile", actor, employee=target_employee)
    req_coro = mcp_client.call_tool("get_leave_requests", actor, employee=target_employee)
    bal_kwargs: Dict[str, Any] = {}
    if target_employee:
        bal_kwargs["employee"] = target_employee
    if norm_lt in ("EL", "SL", "CL"):
        bal_kwargs["leave_type"] = norm_lt
    if target_yr is not None:
        bal_kwargs["leave_year"] = target_yr

    if norm_lt == "LWP":
        prof_env, req_env = await asyncio.gather(prof_coro, req_coro)
        bal_env = None
    else:
        prof_env, bal_env, req_env = await asyncio.gather(
            prof_coro,
            mcp_client.call_tool("get_leave_balance", actor, **bal_kwargs),
            req_coro,
        )

    mcp_sources = [
        {"tool": "get_employee_profile", "arguments": prof_env.get("arguments", {}), "result": prof_env["result"]},
        {"tool": "get_leave_requests", "arguments": req_env.get("arguments", {}), "result": req_env["result"]},
    ]
    if bal_env is not None:
        mcp_sources.append(
            {"tool": "get_leave_balance", "arguments": bal_env.get("arguments", {}), "result": bal_env["result"]}
        )

    # Check authorization errors returned by MCP tools (e.g. unrelated manager)
    for src in mcp_sources:
        if src["result"].get("unauthorized"):
            return {
                "domain": "leave",
                "eligibility_status": "unauthorized",
                "employee_id": None,
                "failed_reasons": [src["result"].get("error", "Unauthorized access denied.")],
                "missing_information": [],
                "checks": [],
                "policy_references": policy_citations,
                "mcp_sources": mcp_sources,
                "policy_conflicts": conflicts,
                "read_only": True,
            }

    prof_res = prof_env["result"]
    if prof_res.get("error") or prof_res.get("scope") != "hr_profile":
        return {
            "domain": "leave",
            "eligibility_status": "unauthorized" if prof_res.get("scope") == "public_directory_only" else "insufficient_information",
            "employee_id": None,
            "failed_reasons": [prof_res.get("error") or prof_res.get("notice") or "Unable to access full HR profile."],
            "missing_information": [],
            "checks": [],
            "policy_references": policy_citations,
            "mcp_sources": mcp_sources,
            "policy_conflicts": conflicts,
            "read_only": True,
        }

    emp = prof_res["employee"]
    emp_id = emp["employee_id"]

    # Fetch designated first-level reviewer details when querying own eligibility
    mgr_info: Optional[Dict[str, Any]] = None
    emp_role = emp.get("role", "employee")
    if _is_self_ref(actor, target_employee) and emp_role != "hr_admin":
        mgr_env = await mcp_client.call_tool("get_manager_details", actor)
        mcp_sources.append({"tool": "get_manager_details", "arguments": {}, "result": mgr_env["result"]})
        mgr_info = mgr_env["result"].get("manager")
    elif emp.get("manager_id"):
        mgr_info = {"manager_id": emp["manager_id"], "name": emp.get("manager_name")}

    checks: List[Dict[str, Any]] = []
    failed_reasons: List[str] = []
    missing_info: List[str] = []
    conditions: List[str] = []

    if emp.get("pending_onboarding"):
        return {
            "domain": "leave",
            "eligibility_status": "insufficient_information",
            "employee_id": emp_id,
            "employee_name": emp["name"],
            "leave_type": norm_lt,
            "checks": [],
            "failed_reasons": [],
            "missing_information": ["Employee HR onboarding has not been completed; leave balances and joining profile are not configured."],
            "required_approvers": [],
            "approver": mgr_info,
            "policy_references": policy_citations,
            "mcp_sources": mcp_sources,
            "policy_conflicts": conflicts,
            "read_only": True,
        }

    if lt_error:
        failed_reasons.append(lt_error)
    if date_error:
        failed_reasons.append(date_error)

    if not norm_lt and not lt_error:
        missing_info.append("Specify the leave type (EL, SL, CL, or LWP).")

    # Working-day calculation from dates when valid dates are provided
    calc_days_info: Optional[Dict[str, Any]] = None
    effective_days: Optional[float] = float(requested_days) if requested_days is not None else None
    if parsed_start and parsed_end and not date_error:
        calc_days_info = calculate_working_days(parsed_start, parsed_end, office=emp.get("office"))
        checks.append({
            "name": "working_days_calculation",
            "passed": calc_days_info["working_days"] > 0,
            "detail": (
                f"{calc_days_info['working_days']} working day(s) between {parsed_start.isoformat()} and "
                f"{parsed_end.isoformat()} for {emp.get('office') or 'unassigned'} office "
                f"(excluded {calc_days_info['excluded_weekends']} weekend day(s), "
                f"{len(calc_days_info['excluded_holidays'])} holiday(s))."
            ),
            "policy_ref": "HR-01 §1.6; HR-12 §12.6",
        })
        if calc_days_info["warnings"]:
            conditions.extend(calc_days_info["warnings"])
        if calc_days_info["working_days"] <= 0:
            failed_reasons.append("The selected date range contains 0 scheduled working days (only weekends/holidays).")
        elif effective_days is None:
            effective_days = calc_days_info["working_days"]
        elif effective_days != calc_days_info["working_days"]:
            # Allow 0.5-day request on a single working day per HR-01 §1.6
            if not (calc_days_info["working_days"] == 1.0 and effective_days == 0.5):
                conditions.append(
                    f"User stated {effective_days} day(s), while calendar working days in range = {calc_days_info['working_days']}."
                )

    if effective_days is not None and not is_valid_half_day_increment(effective_days):
        failed_reasons.append("Requested leave duration must be a positive multiple of 0.5 days (HR-01 §1.6).")

    # Employment type & probation checks
    etype = emp.get("employment_type", "permanent")
    pstatus = emp.get("probation_status", "completed")
    if etype == "intern" and norm_lt in ("EL", "SL"):
        checks.append({
            "name": "employment_type_eligibility",
            "passed": False,
            "detail": f"Interns receive 1 CL day per completed month and no {norm_lt} (HR-01 §1.1).",
            "policy_ref": "HR-01 §1.1",
        })
        failed_reasons.append(f"Interns are not eligible for {norm_lt} under HR-01 §1.1 (CL only).")
    elif etype == "fixed_term":
        checks.append({
            "name": "employment_type_eligibility",
            "passed": True,
            "detail": "Fixed-term leave terms follow written engagement agreement (HR-05 §5.1).",
            "policy_ref": "HR-05 §5.1",
        })
        conditions.append("Fixed-term staff entitlements depend on written engagement terms (HR-05 §5.1).")
    else:
        checks.append({
            "name": "employment_type_eligibility",
            "passed": True,
            "detail": f"Employment type '{etype}' is eligible to apply for {norm_lt or 'standard leave'}.",
            "policy_ref": "HR-01 §1.1",
        })

    if pstatus == "on_probation":
        checks.append({
            "name": "probation_status",
            "passed": True,
            "detail": (
                "Employee is currently on probation (HR-05 §5.2–5.3). Note: HR-01 does not prohibit "
                "permanent employees on probation from using accrued/credited EL, SL, or CL (unlike routine WFH under HR-02 §2.1)."
            ),
            "policy_ref": "HR-05 §5.2–5.3; HR-01 §1.1",
        })
        conditions.append("Employee is on probation; manager review applies.")

    # CL consecutive limit check (HR-01 §1.4)
    if norm_lt == "CL" and effective_days is not None and effective_days > 2.0:
        checks.append({
            "name": "cl_consecutive_limit",
            "passed": False,
            "detail": f"Requested {effective_days} days exceeds maximum 2 consecutive working days per CL request (HR-01 §1.4).",
            "policy_ref": "HR-01 §1.4",
        })
        failed_reasons.append("Casual Leave (CL) is capped at 2 consecutive working days per request (HR-01 §1.4).")

    # Balance check (HR-01 §1.7)
    avail_days: Optional[float] = None
    rem_days: Optional[float] = None
    res_days: Optional[float] = None
    bal_year: Optional[int] = target_yr

    if bal_env is not None and norm_lt in ("EL", "SL", "CL"):
        bal_res = bal_env["result"]
        bal_year = bal_res.get("leave_year") or target_yr
        rows = bal_res.get("balances", [])
        match_row = next((r for r in rows if r["leave_type"] == norm_lt), None)
        if not match_row:
            checks.append({
                "name": "leave_balance",
                "passed": False,
                "detail": bal_res.get("message", f"No {norm_lt} balance record found for {emp_id}."),
                "policy_ref": "HR-01 §1.12",
            })
            failed_reasons.append(f"No {norm_lt} balance record exists for {emp_id} in {bal_year}.")
        else:
            rem_days = float(match_row["remaining_days"])
            res_days = float(match_row["reserved_days"])
            avail_days = float(match_row["available_days"])
            if effective_days is not None:
                sufficient = avail_days >= effective_days
                checks.append({
                    "name": "leave_balance",
                    "passed": sufficient,
                    "detail": (
                        f"Available {norm_lt} = {avail_days} days (remaining {rem_days} - reserved {res_days}) "
                        f"for {bal_year}; requested = {effective_days} days."
                    ),
                    "policy_ref": "HR-01 §1.7, §1.9",
                })
                if not sufficient:
                    failed_reasons.append(
                        f"Insufficient available {norm_lt} balance: {avail_days} days available "
                        f"({rem_days} remaining, {res_days} reserved), {effective_days} days requested. "
                        f"Leave balances may not become negative; LWP may be requested separately with manager and HR approval (HR-01 §1.7)."
                    )
            else:
                checks.append({
                    "name": "leave_balance",
                    "passed": avail_days > 0,
                    "detail": f"Available {norm_lt} = {avail_days} days (remaining {rem_days} - reserved {res_days}) in {bal_year}.",
                    "policy_ref": "HR-01 §1.7",
                })
    elif bal_env is not None and not norm_lt:
        bal_year = bal_env["result"].get("leave_year")

    # Notice period & role-specific approval chain
    notice_info = required_notice_and_approval(
        norm_lt or "", effective_days, applicant_role=emp.get("role")
    )
    req_notice = notice_info.get("required_notice_working_days")
    if parsed_start and not date_error and norm_lt:
        ref_today = reference_today()
        if parsed_start < ref_today and norm_lt != "SL":
            failed_reasons.append(
                f"Start date {parsed_start.isoformat()} is in the past relative to reference date {ref_today.isoformat()}."
            )
        elif req_notice is not None and req_notice > 0:
            actual_notice = working_days_notice_between(ref_today, parsed_start, office=emp.get("office"))
            notice_ok = actual_notice >= req_notice
            checks.append({
                "name": "advance_notice",
                "passed": notice_ok,
                "detail": (
                    f"{actual_notice} working day(s) notice from {ref_today.isoformat()} to "
                    f"{parsed_start.isoformat()}; policy requires >= {req_notice} working day(s)."
                ),
                "policy_ref": notice_info.get("policy_ref"),
            })
            if not notice_ok:
                if norm_lt == "CL":
                    conditions.append(
                        f"CL normally requires 1 working day advance notice; same-day urgent requests are permitted (HR-01 §1.4)."
                    )
                else:
                    failed_reasons.append(
                        f"Insufficient advance notice: {actual_notice} working day(s) provided, "
                        f"while {norm_lt} of {effective_days} day(s) requires at least {req_notice} working day(s) ({notice_info.get('policy_ref')})."
                    )
        if notice_info.get("medical_certificate_required"):
            conditions.append("Medical certificate required for sick leave of 3 or more consecutive working days (submitted privately to HR per HR-01 §1.3).")

    # Overlap check against existing pending/approved leave requests (HR-11 §11.8)
    if parsed_start and parsed_end and not date_error:
        existing_reqs = req_env["result"].get("requests", [])
        overlaps = []
        for r in existing_reqs:
            if r.get("status") not in ("pending", "approved"):
                continue
            r_s = parse_date(r.get("start_date"))
            r_e = parse_date(r.get("end_date"))
            if r_s and r_e and r_s <= parsed_end and r_e >= parsed_start:
                overlaps.append(f"{r['request_id']} ({r['leave_type']} {r['start_date']} to {r['end_date']}, {r['status']})")
        checks.append({
            "name": "overlapping_requests",
            "passed": len(overlaps) == 0,
            "detail": "No overlapping pending/approved leave requests found." if not overlaps else f"Overlaps with: {', '.join(overlaps)}",
            "policy_ref": "HR-11 §11.8",
        })
        if overlaps:
            failed_reasons.append(f"Overlaps with existing leave request(s): {', '.join(overlaps)} (HR-11 §11.8).")

    # Missing fields check when dates or duration were omitted or ambiguous
    if date_clarification:
        missing_info.append(date_clarification)
    if effective_days is None:
        missing_info.append("Specify the number of working days or start/end dates.")
    if (not parsed_start or not parsed_end) and not date_clarification:
        missing_info.append("Provide start and end dates to verify exact office holidays, advance notice, and overlapping leave requests.")
    if emp.get("role", "employee") == "employee" and not emp.get("manager_id"):
        conditions.append("No reporting manager is assigned in your profile; reporting manager configuration is required.")

    # Final deterministic verdict
    if conflicts:
        eligibility_status = "insufficient_information"
        conditions.append("Policy rule conflict detected between retrieved documents and configured rules.")
    elif failed_reasons:
        eligibility_status = "not_eligible"
    elif missing_info:
        eligibility_status = "insufficient_information"
    elif conditions:
        eligibility_status = "conditionally_eligible"
    else:
        eligibility_status = "eligible"

    return {
        "domain": "leave",
        "eligibility_status": eligibility_status,
        "employee_id": emp_id,
        "employee_name": emp["name"],
        "office": emp.get("office"),
        "employment_type": etype,
        "probation_status": pstatus,
        "leave_type": norm_lt,
        "leave_year": bal_year,
        "snapshot_date": reference_today().isoformat(),
        "start_date": parsed_start.isoformat() if parsed_start else None,
        "end_date": parsed_end.isoformat() if parsed_end else None,
        "requested_working_days": effective_days,
        "remaining_days": rem_days,
        "reserved_days": res_days,
        "available_days": avail_days,
        "working_days_breakdown": calc_days_info,
        "checks": checks,
        "failed_reasons": failed_reasons,
        "missing_information": missing_info,
        "conditions": conditions,
        "required_approvers": notice_info.get("required_approvers", []),
        "approver": mgr_info,
        "policy_references": policy_citations,
        "mcp_sources": mcp_sources,
        "policy_conflicts": conflicts,
        "read_only": True,
    }


async def evaluate_wfh_eligibility(
    actor: Dict[str, Any],
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    target_employee: Optional[str] = None,
    retrieved_docs: Optional[List[Document]] = None,
    raw_question: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically evaluate routine WFH eligibility against HR-02, HR-12 & profile."""
    policy_citations = _format_rag_citations(retrieved_docs)
    conflicts = detect_policy_rule_conflicts([d.page_content for d in (retrieved_docs or [])])

    if not _is_self_ref(actor, target_employee) and actor.get("role") == "employee":
        return {
            "domain": "wfh",
            "eligibility_status": "unauthorized",
            "employee_id": None,
            "failed_reasons": ["Unauthorized: employees can only check their own WFH eligibility."],
            "missing_information": [],
            "checks": [],
            "policy_references": policy_citations,
            "mcp_sources": [],
            "policy_conflicts": conflicts,
            "read_only": True,
        }

    prof_env = await mcp_client.call_tool("get_employee_profile", actor, employee=target_employee)
    mcp_sources = [{"tool": "get_employee_profile", "arguments": prof_env.get("arguments", {}), "result": prof_env["result"]}]
    res = prof_env["result"]
    if res.get("error") or res.get("scope") != "hr_profile":
        return {
            "domain": "wfh",
            "eligibility_status": "unauthorized" if res.get("scope") == "public_directory_only" else "insufficient_information",
            "employee_id": None,
            "failed_reasons": [res.get("error") or res.get("notice") or "Unable to access full HR profile."],
            "missing_information": [],
            "checks": [],
            "policy_references": policy_citations,
            "mcp_sources": mcp_sources,
            "policy_conflicts": conflicts,
            "read_only": True,
        }

    emp = res["employee"]
    if emp.get("pending_onboarding"):
        return {
            "domain": "wfh",
            "eligibility_status": "insufficient_information",
            "employee_id": emp["employee_id"],
            "employee_name": emp["name"],
            "missing_information": ["Employee HR onboarding is pending; employment and remote-compatibility status are not configured."],
            "checks": [],
            "failed_reasons": [],
            "policy_references": policy_citations,
            "mcp_sources": mcp_sources,
            "policy_conflicts": conflicts,
            "read_only": True,
        }

    etype = emp.get("employment_type", "permanent")
    estatus = emp.get("employment_status", "")
    pstatus = emp.get("probation_status", "")
    remote_ok = bool(emp.get("remote_compatible", False))

    # Resolve any requested WFH date(s) to check HR-12 weekends / office-specific holidays
    parsed_start: Optional[date] = None
    parsed_end: Optional[date] = None
    date_clarification: Optional[str] = None
    nl_dates = extract_date_range_from_text(raw_question or "") if raw_question else None
    if nl_dates and nl_dates.get("ambiguous"):
        date_clarification = nl_dates.get("clarification")
    else:
        try:
            parsed_start = parse_date(start_date)
            parsed_end = parse_date(end_date)
            if not parsed_start and nl_dates and nl_dates.get("start_date"):
                parsed_start = nl_dates["start_date"]
                parsed_end = nl_dates["end_date"] or parsed_start
            if parsed_start and not parsed_end:
                parsed_end = parsed_start
        except ValueError:
            parsed_start = None
            parsed_end = None

    checks = [
        {
            "name": "permanent_employee",
            "passed": etype == "permanent",
            "detail": f"Employment type is '{etype}' (routine WFH requires permanent employee per HR-02 §2.1).",
            "policy_ref": "HR-02 §2.1",
        },
        {
            "name": "probation_completed",
            "passed": estatus == "confirmed" and pstatus == "completed",
            "detail": f"Employment status is '{estatus}', probation status is '{pstatus}' (HR-02 §2.1; HR-05 §5.3).",
            "policy_ref": "HR-02 §2.1; HR-05 §5.3",
        },
        {
            "name": "remote_compatible_role",
            "passed": remote_ok,
            "detail": f"Role remote_compatible = {remote_ok} (on-site roles are ineligible for routine WFH per HR-02 §2.1).",
            "policy_ref": "HR-02 §2.1",
        },
    ]

    holiday_info: Optional[Dict[str, Any]] = None
    if parsed_start and parsed_end and parsed_end >= parsed_start:
        holiday_info = calculate_working_days(parsed_start, parsed_end, office=emp.get("office"))
        non_working = holiday_info["working_days"] == 0
        hols = holiday_info.get("excluded_holidays", [])
        if non_working:
            hol_desc = ", ".join(f"{h['date']} ({h['name']})" for h in hols)
            detail_msg = (
                f"Requested date(s) {parsed_start.isoformat()} to {parsed_end.isoformat()} fall entirely on "
                + (f"assigned office holiday(s): {hol_desc}" if hols else "a weekend")
                + f" for the {emp.get('office') or 'company'} office calendar (HR-12 §12.4, §12.6). "
                "No routine WFH is needed for a standard work schedule; confirm with your manager if exceptional holiday coverage is required."
            )
            checks.append({
                "name": "office_holiday_or_weekend",
                "passed": False,
                "detail": detail_msg,
                "policy_ref": "HR-12 §12.4, §12.6",
            })
        else:
            checks.append({
                "name": "office_holiday_or_weekend",
                "passed": True,
                "detail": (
                    f"{holiday_info['working_days']} scheduled working day(s) between "
                    f"{parsed_start.isoformat()} and {parsed_end.isoformat()} for {emp.get('office') or 'assigned'} office."
                ),
                "policy_ref": "HR-12 §12.6",
            })

    failed = [c["detail"] for c in checks if not c["passed"] and c["name"] != "office_holiday_or_weekend"]
    holiday_non_working = any(not c["passed"] for c in checks if c["name"] == "office_holiday_or_weekend")
    missing: List[str] = []
    conditions: List[str] = []
    if date_clarification:
        missing.append(date_clarification)

    if failed:
        status = "not_eligible"
        approvers = ["manager", "hr (only if applying for an exceptional arrangement under HR-02 §2.1/§2.4)"]
    elif holiday_non_working:
        status = "not_applicable_holiday"
        conditions.append(
            "Requested date is a weekend or assigned office holiday; routine WFH is unnecessary unless manager requests holiday coverage."
        )
        approvers = ["manager (confirm schedule only if exceptional holiday coverage is needed)"]
    else:
        # Check live WFH weekly usage and leave conflicts via the WFH service
        from db.wfh_workflow_service import get_wfh_eligibility as _live_wfh_check

        live = await _live_wfh_check(
            actor["id"],
            start_date=parsed_start,
            end_date=parsed_end,
            request_type="routine",
            target_employee=target_employee,
        )
        if live.get("error"):
            status = "not_eligible"
            failed.append(live["error"])
            approvers = ["manager"]
        else:
            status = live["eligibility_status"]
            checks = live.get("checks", checks)
            failed = live.get("failed_reasons", [])
            conditions.extend(live.get("warnings", []))
            approvers = live.get("required_approvers", ["manager"])
            wk_list = live.get("weekly_usage") or []
            if wk_list:
                mcp_sources.append({
                    "tool": "get_wfh_usage",
                    "arguments": {"week_of": wk_list[0]["week_start"]},
                    "result": wk_list[0],
                })
        missing = [date_clarification] if date_clarification else []

    return {
        "domain": "wfh",
        "eligibility_status": status,
        "employee_id": emp["employee_id"],
        "employee_name": emp["name"],
        "office": emp.get("office"),
        "employment_type": etype,
        "employment_status": estatus,
        "probation_status": pstatus,
        "remote_compatible": remote_ok,
        "start_date": parsed_start.isoformat() if parsed_start else None,
        "end_date": parsed_end.isoformat() if parsed_end else None,
        "working_days_breakdown": holiday_info,
        "checks": checks,
        "failed_reasons": failed,
        "missing_information": missing,
        "conditions": conditions,
        "required_approvers": approvers,
        "approver": {"manager_id": emp.get("manager_id"), "name": emp.get("manager_name")} if emp.get("manager_id") else None,
        "policy_references": policy_citations,
        "mcp_sources": mcp_sources,
        "policy_conflicts": conflicts,
        "read_only": True,
    }


async def evaluate_probation_eligibility(
    actor: Dict[str, Any],
    *,
    topic: Optional[str] = None,
    target_employee: Optional[str] = None,
    retrieved_docs: Optional[List[Document]] = None,
) -> Dict[str, Any]:
    """Evaluate probation-gated benefits/policies using employee profile + HR policy rules."""
    policy_citations = _format_rag_citations(retrieved_docs)
    if not _is_self_ref(actor, target_employee) and actor.get("role") == "employee":
        return {
            "domain": "probation",
            "eligibility_status": "unauthorized",
            "failed_reasons": ["Unauthorized: employees can only check their own probation eligibility."],
            "checks": [],
            "missing_information": [],
            "policy_references": policy_citations,
            "mcp_sources": [],
            "read_only": True,
        }

    prof_env = await mcp_client.call_tool("get_employee_profile", actor, employee=target_employee)
    mcp_sources = [{"tool": "get_employee_profile", "arguments": prof_env.get("arguments", {}), "result": prof_env["result"]}]
    res = prof_env["result"]
    if res.get("error") or res.get("scope") != "hr_profile":
        return {
            "domain": "probation",
            "eligibility_status": "unauthorized" if res.get("scope") == "public_directory_only" else "insufficient_information",
            "failed_reasons": [res.get("error") or res.get("notice") or "Unable to access full HR profile."],
            "checks": [],
            "missing_information": [],
            "policy_references": policy_citations,
            "mcp_sources": mcp_sources,
            "read_only": True,
        }

    emp = res["employee"]
    on_prob = emp.get("probation_status") == "on_probation" or emp.get("employment_status") == "probation"
    etype = emp.get("employment_type", "permanent")
    low_t = (topic or "").lower()

    checks = [
        {
            "name": "probation_status",
            "passed": not on_prob,
            "detail": (
                f"Joining date: {emp.get('joining_date')}, employment type: {etype}, "
                f"employment status: {emp.get('employment_status')}, probation status: {emp.get('probation_status')} (HR-05 §5.2–5.3)."
            ),
            "policy_ref": "HR-05 §5.2–5.3",
        }
    ]

    # Map known probation-gated benefits from HR-02 / HR-06 / HR-07 / HR-10
    if any(w in low_t for w in ("insurance", "medical", "health")):
        eligible = etype == "permanent"
        status = "eligible" if eligible else "not_eligible"
        failed = [] if eligible else ["Group medical insurance covers confirmed and probationary permanent employees (HR-06 §6.3)."]
    elif any(w in low_t for w in ("learning", "course", "certification", "allowance")):
        eligible = etype == "permanent" and not on_prob
        status = "eligible" if eligible else "not_eligible"
        failed = [] if eligible else ["Learning allowance (INR 12,000/year) is restricted to confirmed permanent employees (HR-06 §6.4)."]
    elif "promot" in low_t:
        eligible = etype == "permanent" and not on_prob
        status = "conditionally_eligible" if eligible else "not_eligible"
        failed = [] if eligible else ["Promotion consideration requires confirmed employment status (HR-07 §7.4)."]
    else:
        # General probation benefits summary
        status = "conditionally_eligible"
        failed = []

    return {
        "domain": "probation",
        "eligibility_status": status,
        "employee_id": emp["employee_id"],
        "employee_name": emp["name"],
        "joining_date": emp.get("joining_date"),
        "employment_type": etype,
        "employment_status": emp.get("employment_status"),
        "probation_status": emp.get("probation_status"),
        "checks": checks,
        "failed_reasons": failed,
        "missing_information": [],
        "benefit_summary": {
            "group_medical_insurance": "Eligible from joining for permanent probationary and confirmed staff (HR-06 §6.3)",
            "routine_wfh": "Not eligible during probation without HR + manager exception (HR-02 §2.1, HR-05 §5.3)",
            "learning_allowance": "Requires confirmed permanent status (HR-06 §6.4)",
            "promotion": "Requires confirmed status + 12 months in level + rating 4/5 (HR-07 §7.4)",
            "notice_period": "15 calendar days during probation vs 60 days confirmed (HR-10 §10.1)",
        },
        "policy_references": policy_citations,
        "mcp_sources": mcp_sources,
        "read_only": True,
    }
