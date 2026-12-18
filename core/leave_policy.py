"""
Deterministic leave policy rules for Asterbridge Technologies (effective 2027-01-01).

All numbers and conditions here mirror the authoritative policy PDFs:
  - HR-01: Leave and Time-Off Policy (v1.0)
  - HR-05: Employment, Probation and Onboarding (v1.0)

This module is pure Python (no DB or LLM calls) so both onboarding/seeding
and future eligibility validation share a single deterministic source of truth.
"""
from datetime import date
from typing import Dict, Optional

POLICY_EFFECTIVE_DATE = date(2027, 1, 1)

LEAVE_POLICY_RULES = {
    "effective_date": "2027-01-01",
    "sources": ["HR-01 v1.0", "HR-05 v1.0"],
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
            "max_consecutive_days": 2,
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
            "policy_ref": "HR-01 §1.1",
        },
    },
    "probation_days": 90,
    "probation_max_extension_days": 30,
    "probation_policy_ref": "HR-05 §5.2, §5.3",
}


def round_to_half_day(value: float) -> float:
    """Round a day count to the nearest 0.5 days per HR-01 §1.6."""
    return round(float(value) * 2.0) / 2.0


def completed_months_between(start: date, end: date) -> int:
    """Full calendar months completed between `start` and `end` (inclusive of day boundary)."""
    if end <= start:
        return 0
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(0, months)


def prorated_remaining_months_in_year(joining_date: date, leave_year: int) -> int:
    """Full calendar months covered in `leave_year` for a new hire (HR-01 §1.1)."""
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
    """Deterministically compute initial EL, SL, CL balances for onboarding.

    Returns a dict keyed by leave_type ("EL", "SL", "CL") with:
      {"allocated_days": float, "used_days": float, "remaining_days": float, "reserved_days": float}
    """
    etype = (employment_type or "permanent").strip().lower()
    if etype == "intern":
        completed_total = completed_months_between(joining_date, as_of)
        # Interns earn 1 CL per completed month, no EL (HR-01 §1.1) and no SL.
        cl_accrued = float(min(completed_total, 12)) if joining_date.year <= leave_year else 0.0
        return {
            "EL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "SL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "CL": {"allocated_days": cl_accrued, "used_days": 0.0, "remaining_days": cl_accrued, "reserved_days": 0.0},
        }

    if etype == "fixed_term":
        # HR-05 §5.1: Fixed-term benefits follow written engagement terms; do not invent defaults.
        return {
            "EL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "SL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "CL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
        }

    # Permanent full-time employee (HR-01 §1.1)
    if joining_date.year > leave_year:
        return {
            "EL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "SL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
            "CL": {"allocated_days": 0.0, "used_days": 0.0, "remaining_days": 0.0, "reserved_days": 0.0},
        }

    # EL accrues at 1.5 days per completed month (capped at 18/year).
    # For employees who joined in the current year (or late in the immediately preceding year
    # with no prior-year usage), measure completed months from joining_date up to as_of;
    # otherwise accrue within the current leave_year unless HR supplies an opening balance.
    if joining_date.year >= leave_year - 1:
        accrual_start = joining_date
    else:
        accrual_start = date(leave_year, 1, 1)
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
