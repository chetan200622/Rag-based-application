"""
Deterministic HR policy rules for Asterbridge Technologies (effective 2027-01-01).

All numbers and conditions here mirror the authoritative policy PDFs:
  - HR-01: Leave and Time-Off Policy (v1.0)
  - HR-02: Hybrid Work and Remote Work Policy (v1.0)
  - HR-05: Employment, Probation and Onboarding (v1.0)
  - HR-06: Payroll, Expenses and Benefits (v1.0)
  - HR-07: Performance, Learning and Career Development (v1.0)
  - HR-10: Resignation, Notice Period and Offboarding (v1.0)
  - HR-11: HR Service Desk and Approval Workflow (v1.0)
  - HR-12: 2027 Office Holiday Calendar (v1.0)

This module is pure Python (no DB or LLM calls) so onboarding, seeding,
and eligibility verification share a single deterministic source of truth.
"""
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

POLICY_EFFECTIVE_DATE = date(2027, 1, 1)

LEAVE_POLICY_RULES: Dict[str, Any] = {
    "effective_date": "2027-01-01",
    "sources": ["HR-01 v1.0", "HR-02 v1.0", "HR-05 v1.0", "HR-11 v1.0", "HR-12 v1.0"],
    "permanent": {
        "EL": {
            "annual_entitlement": 18.0,
            "accrual_per_completed_month": 1.5,
            "credit_mode": "monthly_accrual",
            "max_carry_forward": 10.0,
            "half_day_allowed": True,
            "policy_ref": "HR-01 §1.1, §1.5, §1.6",
        },
        "SL": {
            "annual_entitlement": 8.0,
            "credit_mode": "start_of_year_prorated",
            "max_carry_forward": 0.0,
            "medical_cert_consecutive_days": 3,
            "half_day_allowed": True,
            "policy_ref": "HR-01 §1.1, §1.3, §1.5, §1.6",
        },
        "CL": {
            "annual_entitlement": 6.0,
            "credit_mode": "start_of_year_prorated",
            "max_carry_forward": 0.0,
            "max_consecutive_days": 2.0,
            "half_day_allowed": True,
            "policy_ref": "HR-01 §1.1, §1.4, §1.5, §1.6",
        },
    },
    "intern": {
        "EL": {"annual_entitlement": 0.0, "credit_mode": "none", "policy_ref": "HR-01 §1.1"},
        "SL": {"annual_entitlement": 0.0, "credit_mode": "none", "policy_ref": "HR-01 §1.1"},
        "CL": {
            "annual_entitlement": 12.0,
            "accrual_per_completed_month": 1.0,
            "credit_mode": "monthly_accrual",
            "max_consecutive_days": 2.0,
            "policy_ref": "HR-01 §1.1, §1.4",
        },
    },
    "wfh": {
        "max_routine_days_per_week": 2,
        "requires_permanent": True,
        "requires_confirmed_probation": True,
        "requires_remote_compatible": True,
        "policy_ref": "HR-02 §2.1, §2.2, §2.4; HR-05 §5.3",
    },
    "probation_days": 90,
    "probation_max_extension_days": 30,
    "probation_policy_ref": "HR-05 §5.2, §5.3",
}

COMMON_HOLIDAYS_2027: Dict[date, str] = {
    date(2027, 1, 1): "New Year",
    date(2027, 1, 26): "Republic Day",
    date(2027, 4, 14): "Company Spring Holiday",
    date(2027, 5, 1): "Company Holiday",
    date(2027, 8, 16): "Company Observance",
    date(2027, 9, 10): "Company Holiday",
    date(2027, 10, 4): "Company Observance",
    date(2027, 11, 5): "Company Festival Holiday",
    date(2027, 12, 24): "Year-end Holiday",
}

OFFICE_LOCAL_HOLIDAYS_2027: Dict[str, Dict[date, str]] = {
    "visakhapatnam": {
        date(2027, 1, 15): "Regional Holiday (Visakhapatnam)",
        date(2027, 7, 19): "Local Company Holiday (Visakhapatnam)",
    },
    "hyderabad": {
        date(2027, 1, 14): "Regional Holiday (Hyderabad)",
        date(2027, 7, 26): "Local Company Holiday (Hyderabad)",
    },
}


def round_to_half_day(value: float) -> float:
    """Round a day count to the nearest 0.5 days per HR-01 §1.6."""
    return round(float(value) * 2.0) / 2.0


def is_valid_half_day_increment(days: float) -> bool:
    return days > 0 and abs(days * 2.0 - round(days * 2.0)) < 1e-6


def completed_months_between(start: date, end: date) -> int:
    if end <= start:
        return 0
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(0, months)


def prorated_remaining_months_in_year(joining_date: date, leave_year: int) -> int:
    if joining_date.year < leave_year:
        return 12
    if joining_date.year > leave_year:
        return 0
    return (12 - joining_date.month) + (1 if joining_date.day == 1 else 0)


def compute_initial_leave_entitlements(
    *,
    employment_type: str,
    joining_date: date,
    leave_year: int,
    as_of: date,
) -> Dict[str, Dict[str, Optional[float]]]:
    """Deterministically compute initial EL, SL, CL balances for onboarding."""
    etype = (employment_type or "permanent").strip().lower()
    if etype == "intern":
        completed_total = completed_months_between(joining_date, as_of)
        cl_accrued = float(min(completed_total, 12)) if joining_date.year <= leave_year else 0.0
        return {
            "EL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "SL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "CL": {"allocated_days": cl_accrued, "used_days": 0.0, "remaining_days": cl_accrued, "reserved_days": 0.0},
        }

    if etype == "fixed_term":
        return {
            "EL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "SL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "CL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
        }

    if joining_date.year > leave_year:
        return {
            "EL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "SL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "CL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
        }

    accrual_start = joining_date if joining_date.year >= leave_year - 1 else date(leave_year, 1, 1)
    el_months = completed_months_between(accrual_start, min(as_of, date(leave_year, 12, 31)))
    el_accrued = min(18.0, round_to_half_day(el_months * 1.5))

    prorated_months = prorated_remaining_months_in_year(joining_date, leave_year)
    sl_alloc = round_to_half_day(8.0 * (prorated_months / 12.0))
    cl_alloc = round_to_half_day(6.0 * (prorated_months / 12.0))

    return {
        "EL": {"allocated_days": el_accrued, "used_days": 0.0, "remaining_days": el_accrued, "reserved_days": 0.0},
        "SL": {"allocated_days": sl_alloc, "used_days": 0.0, "remaining_days": sl_alloc, "reserved_days": 0.0},
        "CL": {"allocated_days": cl_alloc, "used_days": 0.0, "remaining_days": cl_alloc, "reserved_days": 0.0},
    }


def get_office_holidays_for_year(
    year: int, office: Optional[str]
) -> Tuple[Dict[date, str], Optional[str]]:
    """Return applicable company holidays for `year` and `office` per HR-12."""
    if year != 2027:
        return {}, f"No company holiday calendar is published for {year} (only 2027 calendar HR-12 exists)."
    holidays = dict(COMMON_HOLIDAYS_2027)
    off = (office or "").strip().lower()
    if off in OFFICE_LOCAL_HOLIDAYS_2027:
        holidays.update(OFFICE_LOCAL_HOLIDAYS_2027[off])
        return holidays, None
    return (
        holidays,
        "Employee office location is not assigned or recognized; only common company holidays could be applied.",
    )


def calculate_working_days(
    start_date: date,
    end_date: date,
    office: Optional[str] = None,
) -> Dict[str, Any]:
    """Count scheduled working days in [start_date, end_date] excluding Sat/Sun & office holidays (HR-12 §12.6)."""
    if end_date < start_date:
        raise ValueError("start_date cannot be after end_date.")

    holidays_by_year: Dict[int, Dict[date, str]] = {}
    warnings: List[str] = []
    for yr in range(start_date.year, end_date.year + 1):
        hmap, warn = get_office_holidays_for_year(yr, office)
        holidays_by_year[yr] = hmap
        if warn and warn not in warnings:
            warnings.append(warn)

    working = 0
    weekends = 0
    excluded_holidays: List[Dict[str, str]] = []
    cur = start_date
    total_calendar = (end_date - start_date).days + 1
    while cur <= end_date:
        if cur.weekday() >= 5:
            weekends += 1
        elif cur in holidays_by_year.get(cur.year, {}):
            excluded_holidays.append(
                {"date": cur.isoformat(), "name": holidays_by_year[cur.year][cur]}
            )
        else:
            working += 1
        cur += timedelta(days=1)

    return {
        "working_days": float(working),
        "calendar_days": total_calendar,
        "excluded_weekends": weekends,
        "excluded_holidays": excluded_holidays,
        "office_used": office or None,
        "warnings": warnings,
        "policy_ref": "HR-01 §1.6; HR-12 §12.2–§12.6",
    }


def working_days_notice_between(
    from_date: date,
    start_date: date,
    office: Optional[str] = None,
) -> int:
    """Working days of advance notice from `from_date` up to (excluding) `start_date`."""
    if start_date <= from_date:
        return 0
    res = calculate_working_days(from_date, start_date - timedelta(days=1), office=office)
    return int(res["working_days"])


def is_extended_leave(leave_type: str, requested_days: Optional[float]) -> bool:
    """Return True for EL > 5 working days or LWP (extended/two-stage approval)."""
    lt = (leave_type or "").upper()
    if lt == "LWP":
        return True
    if lt == "EL" and requested_days is not None and float(requested_days) > 5.0:
        return True
    return False


def _role_approvers(
    applicant_role: Optional[str], *, extended: bool
) -> List[str]:
    if not applicant_role:
        return ["manager", "hr"] if extended else ["manager"]
    role = applicant_role.strip().lower()
    if role == "hr_admin":
        return ["direct_record"]
    if role == "dept_hr":
        return ["hr_admin"]
    if role == "manager":
        return ["dept_hr", "hr_admin"] if extended else ["dept_hr"]
    return ["manager", "dept_hr"] if extended else ["manager"]


def required_notice_and_approval(
    leave_type: str,
    requested_days: Optional[float],
    *,
    applicant_role: Optional[str] = None,
) -> Dict[str, Any]:
    """Return required advance working-day notice, approval chain, and special constraints."""
    lt = (leave_type or "").upper()
    days = float(requested_days) if requested_days is not None else None

    if lt == "EL":
        if days is None:
            return {
                "required_notice_working_days": None,
                "notice_rule": "1-2 working days: >=2 working days; 3-5 working days: >=5 working days; >5 working days: >=10 working days (HR-01 §1.2)",
                "required_approvers": (
                    _role_approvers(applicant_role, extended=False)
                    if applicant_role
                    else ["manager (plus HR if > 5 working days)"]
                ),
                "policy_ref": "HR-01 §1.2; HR-11 §11.2",
            }
        if days <= 2.0:
            notice, ext = 2, False
        elif days <= 5.0:
            notice, ext = 5, False
        else:
            notice, ext = 10, True
        return {
            "required_notice_working_days": notice,
            "notice_rule": f"{notice} working days in advance required (HR-01 §1.2)",
            "required_approvers": _role_approvers(applicant_role, extended=ext),
            "extended_approval": ext,
            "policy_ref": "HR-01 §1.2; HR-11 §11.2",
        }

    if lt == "CL":
        return {
            "required_notice_working_days": 1,
            "notice_rule": "At least 1 working day in advance when foreseeable; urgent requests may be submitted same day (HR-01 §1.4)",
            "max_consecutive_days": 2.0,
            "required_approvers": _role_approvers(applicant_role, extended=False),
            "extended_approval": False,
            "policy_ref": "HR-01 §1.4; HR-11 §11.2",
        }

    if lt == "SL":
        med_cert = days is not None and days >= 3.0
        return {
            "required_notice_working_days": 0,
            "notice_rule": "No advance submission required; notify manager as soon as practicable (HR-01 §1.3)",
            "medical_certificate_required": med_cert,
            "required_approvers": _role_approvers(applicant_role, extended=False),
            "extended_approval": False,
            "policy_ref": "HR-01 §1.3; HR-11 §11.2",
        }

    if lt == "LWP":
        return {
            "required_notice_working_days": 0,
            "notice_rule": "Available when paid leave is insufficient; requires two-stage approval where applicable (HR-01 §1.7)",
            "required_approvers": _role_approvers(applicant_role, extended=True),
            "extended_approval": True,
            "policy_ref": "HR-01 §1.7; HR-11 §11.2",
        }

    return {
        "required_notice_working_days": None,
        "required_approvers": _role_approvers(applicant_role, extended=False),
        "policy_ref": "HR-01; HR-11 §11.2",
    }


def detect_policy_rule_conflicts(policy_texts: List[str]) -> List[str]:
    """Check retrieved HR-01/HR-02 chunks for numeric discrepancies vs configured rules."""
    conflicts: List[str] = []
    joined = "\n".join(policy_texts)
    m_el = re.search(r"(\d+)\s+days\s+of\s+earned\s+leave\s*\(EL\)", joined, re.IGNORECASE)
    if m_el and float(m_el.group(1)) != LEAVE_POLICY_RULES["permanent"]["EL"]["annual_entitlement"]:
        conflicts.append(
            f"Retrieved policy text states {m_el.group(1)} EL days/year, "
            f"whereas configured rules use {LEAVE_POLICY_RULES['permanent']['EL']['annual_entitlement']}."
        )
    m_cl_consec = re.search(r"up\s+to\s+(\d+)\s+consecutive\s+working\s+days\s+of\s+CL", joined, re.IGNORECASE)
    if m_cl_consec and float(m_cl_consec.group(1)) != LEAVE_POLICY_RULES["permanent"]["CL"]["max_consecutive_days"]:
        conflicts.append(
            f"Retrieved policy text states max {m_cl_consec.group(1)} consecutive CL days, "
            f"whereas configured rules use {LEAVE_POLICY_RULES['permanent']['CL']['max_consecutive_days']}."
        )
    m_wfh = re.search(r"up\s+to\s+(\d+)\s+scheduled\s+working\s+days\s+per\s+Monday", joined, re.IGNORECASE)
    if m_wfh and int(m_wfh.group(1)) != LEAVE_POLICY_RULES["wfh"]["max_routine_days_per_week"]:
        conflicts.append(
            f"Retrieved WFH policy states {m_wfh.group(1)} days/week, "
            f"whereas configured rules use {LEAVE_POLICY_RULES['wfh']['max_routine_days_per_week']}."
        )
    return conflicts
