"""
SQLAlchemy ORM models.

- `documents`: the enterprise knowledge base (chunk content + pgvector
  embedding + metadata).
- `users`: employees. `role` is one of hr | manager | employee.
- `tasks`: work items assigned to a user by another user (or by the chatbot on
  someone's behalf). This replaces the old SQLite "tickets" table so the whole
  app lives in one database and can be deployed statelessly.
- `notifications`: in-app inbox. Created whenever a task is assigned/updated.
- `threads` + `messages`: chat history, scoped per user.
"""
import uuid
from datetime import date, datetime
from typing import Any, Optional

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import settings

ROLES = ("hr_admin", "dept_hr", "manager", "employee")
EMPLOYMENT_TYPES = ("permanent", "fixed_term", "intern")
EMPLOYMENT_STATUSES = ("pending_onboarding", "probation", "confirmed", "not_applicable", "inactive")
PROBATION_STATUSES = ("pending", "on_probation", "completed", "not_applicable")
LEAVE_TYPES = ("EL", "SL", "CL", "LWP", "CO")
LEAVE_REQUEST_STATUSES = ("pending", "approved", "rejected", "cancelled")
WFH_REQUEST_TYPES = ("routine", "emergency", "extended")
WFH_REQUEST_STATUSES = ("pending", "approved", "rejected", "cancelled")
COMP_OFF_CLAIM_STATUSES = ("pending", "approved", "rejected", "cancelled")
LEARNING_APPROVAL_STATUSES = ("pending", "approved", "rejected", "cancelled", "fulfilled", "expired")
REIMBURSEMENT_CLAIM_STATUSES = ("pending", "approved", "rejected", "cancelled")
REIMBURSEMENT_CATEGORIES = ("learning",)  # internet enabled in Phase 3B
APPROVAL_STAGES = (
    "pending_manager",
    "pending_dept_hr",
    "pending_hr_admin",
    "pending_hr",
    "completed",
    "rejected",
    "cancelled",
    "cancellation_pending_manager",
    "cancellation_pending_dept_hr",
    "cancellation_pending_hr_admin",
)
TASK_STATUSES = ("todo", "in_progress", "done")
TASK_PRIORITIES = ("low", "medium", "high", "urgent")


class Base(DeclarativeBase):
    pass


def _uuid() -> str:
    return str(uuid.uuid4())


class Document(Base):
    """A single embedded chunk of an ingested enterprise document."""

    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    content: Mapped[str] = mapped_column(Text)
    embedding: Mapped[Any] = mapped_column(Vector(settings.embedding_dim))
    doc_metadata: Mapped[Any] = mapped_column("metadata", JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Department(Base):
    """Organizational department with one assigned primary Department HR (`dept_hr`)."""

    __tablename__ = "departments"
    __table_args__ = (
        UniqueConstraint("code", name="uq_departments_code"),
        UniqueConstraint("name", name="uq_departments_name"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    code: Mapped[str] = mapped_column(String, index=True)
    name: Mapped[str] = mapped_column(String)
    hr_user_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("users.id", use_alter=True, name="fk_departments_hr_user_id"),
        nullable=True,
        index=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("users.id", use_alter=True, name="fk_departments_created_by"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("employee_id", name="uq_users_employee_id"),
        CheckConstraint(
            "role IN ('hr_admin', 'dept_hr', 'manager', 'employee')",
            name="ck_users_role",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    employee_id: Mapped[str] = mapped_column(String, index=True)  # E1001, E2001 ...
    name: Mapped[str] = mapped_column(String)
    email: Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String)
    role: Mapped[str] = mapped_column(String, default="employee")
    department_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("departments.id", use_alter=True, name="fk_users_department_id"),
        nullable=True,
        index=True,
    )
    department: Mapped[str] = mapped_column(String, default="General")
    job_title: Mapped[str] = mapped_column(String, default="")
    manager_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("users.employee_id"), nullable=True, index=True
    )
    office: Mapped[str] = mapped_column(String, default="")
    employment_type: Mapped[str] = mapped_column(String, default="permanent")
    employment_status: Mapped[str] = mapped_column(String, default="pending_onboarding")
    probation_status: Mapped[str] = mapped_column(String, default="pending")
    joining_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    remote_compatible: Mapped[bool] = mapped_column(Boolean, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    password_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    google_sub: Mapped[Optional[str]] = mapped_column(String, unique=True, index=True, nullable=True)
    google_linked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LeaveBalance(Base):
    """Per-employee, per-year, per-leave-type balance snapshot & tracking."""

    __tablename__ = "leave_balances"
    __table_args__ = (
        UniqueConstraint("employee_id", "leave_year", "leave_type", name="uq_leave_balance_emp_year_type"),
        CheckConstraint("remaining_days >= 0", name="ck_leave_balance_remaining_nonneg"),
        CheckConstraint("reserved_days >= 0", name="ck_leave_balance_reserved_nonneg"),
        CheckConstraint("reserved_days <= remaining_days", name="ck_leave_balance_reserved_le_remaining"),
        CheckConstraint("allocated_days IS NULL OR allocated_days >= 0", name="ck_leave_balance_allocated_nonneg"),
        CheckConstraint("used_days IS NULL OR used_days >= 0", name="ck_leave_balance_used_nonneg"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    leave_type: Mapped[str] = mapped_column(String)
    leave_year: Mapped[int] = mapped_column(Integer)
    allocated_days: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    used_days: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    remaining_days: Mapped[float] = mapped_column(Float, default=0.0)
    reserved_days: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    @property
    def available_days(self) -> float:
        return round(float(self.remaining_days) - float(self.reserved_days), 2)


class LeaveRequest(Base):
    """Leave requests submitted by employees and routed to their assigned approver."""

    __tablename__ = "leave_requests"
    __table_args__ = (
        CheckConstraint("start_date <= end_date", name="ck_leave_request_dates"),
        CheckConstraint("working_days > 0", name="ck_leave_request_days_pos"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')",
            name="ck_leave_request_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String, unique=True, index=True)  # LV-27001 ...
    employee_id: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    applicant_role: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    department_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("departments.id", use_alter=True, name="fk_leave_requests_department_id"),
        nullable=True,
        index=True,
    )
    manager_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("users.employee_id"), nullable=True, index=True
    )
    hr_approver_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("users.employee_id", use_alter=True, name="fk_leave_requests_hr_approver_id"),
        nullable=True,
        index=True,
    )
    admin_approver_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("users.employee_id", use_alter=True, name="fk_leave_requests_admin_approver_id"),
        nullable=True,
        index=True,
    )
    leave_type: Mapped[str] = mapped_column(String)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    working_days: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    manager_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    requires_hr_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    approval_stage: Mapped[str] = mapped_column(String, default="pending_manager", index=True)
    manager_decision: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    manager_decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    manager_decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    hr_decision: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    hr_decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    hr_decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    hr_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    admin_decision: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    admin_decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    admin_decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    admin_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    comp_off_allocations: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    submitted_date: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WfhRequest(Base):
    """Work-from-home request record (full-day only; weekly capacity computed live from rows)."""

    __tablename__ = "wfh_requests"
    __table_args__ = (
        CheckConstraint(
            "request_type IN ('routine', 'emergency', 'extended')",
            name="ck_wfh_requests_type",
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')",
            name="ck_wfh_requests_status",
        ),
    )

    request_id: Mapped[str] = mapped_column(String, primary_key=True)  # WFH-27001 ...
    employee_id: Mapped[str] = mapped_column(
        String, ForeignKey("users.employee_id"), index=True
    )
    applicant_role: Mapped[str] = mapped_column(String, default="employee")
    department_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("departments.id", use_alter=True, name="fk_wfh_requests_department_id"),
        nullable=True,
        index=True,
    )
    manager_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("users.employee_id"), nullable=True, index=True
    )
    hr_approver_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("users.employee_id", use_alter=True, name="fk_wfh_requests_hr_approver_id"),
        nullable=True,
        index=True,
    )
    admin_approver_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("users.employee_id", use_alter=True, name="fk_wfh_requests_admin_approver_id"),
        nullable=True,
        index=True,
    )
    start_date: Mapped[date] = mapped_column(Date, index=True)
    end_date: Mapped[date] = mapped_column(Date, index=True)
    working_days: Mapped[float] = mapped_column(Float)
    request_type: Mapped[str] = mapped_column(String, default="routine", index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    approval_stage: Mapped[str] = mapped_column(String, default="pending_manager", index=True)
    manager_decision: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    manager_decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    manager_decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    manager_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    hr_decision: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    hr_decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    hr_decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    hr_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    admin_decision: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    admin_decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    admin_decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    admin_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cancellation_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    submitted_date: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class HolidayWorkAuthorization(Base):
    """Prior authorization for weekend or published-holiday work (HR-03 §3.6, HR-12 §12.9)."""

    __tablename__ = "holiday_work_authorizations"

    auth_id: Mapped[str] = mapped_column(String, primary_key=True)  # HWA-27001 ...
    employee_id: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    department_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("departments.id", use_alter=True, name="fk_hwa_department_id"), nullable=True, index=True
    )
    work_date: Mapped[date] = mapped_column(Date, index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    authorized_by: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    authorized_by_role: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="authorized", index=True)  # authorized | used | cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CompOffClaim(Base):
    """Compensatory off claim submitted after authorized weekend/holiday work (HR-03 §3.6)."""

    __tablename__ = "comp_off_claims"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')",
            name="ck_comp_off_claims_status",
        ),
    )

    claim_id: Mapped[str] = mapped_column(String, primary_key=True)  # CO-27001 ...
    employee_id: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    applicant_role: Mapped[str] = mapped_column(String, default="employee")
    department_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("departments.id", use_alter=True, name="fk_co_claim_department_id"), nullable=True, index=True
    )
    work_date: Mapped[date] = mapped_column(Date, index=True)
    authorization_ref: Mapped[str] = mapped_column(String, ForeignKey("holiday_work_authorizations.auth_id"), index=True)
    hours_worked: Mapped[float] = mapped_column(Float)
    calculated_entitlement: Mapped[float] = mapped_column(Float)  # 0.5 or 1.0
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    approval_stage: Mapped[str] = mapped_column(String, default="pending_manager", index=True)
    reviewer_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)
    decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    submitted_date: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CompOffCredit(Base):
    """Earned Comp-off credit with individual 60-day expiry (unique per approved claim)."""

    __tablename__ = "comp_off_credits"
    __table_args__ = (
        UniqueConstraint("source_claim_id", name="uq_comp_off_credits_claim"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    source_claim_id: Mapped[str] = mapped_column(String, ForeignKey("comp_off_claims.claim_id"), index=True)
    work_date: Mapped[date] = mapped_column(Date)
    credited_days: Mapped[float] = mapped_column(Float)
    remaining_days: Mapped[float] = mapped_column(Float)
    reserved_days: Mapped[float] = mapped_column(Float, default=0.0)
    used_days: Mapped[float] = mapped_column(Float, default=0.0)
    approved_date: Mapped[date] = mapped_column(Date)
    expires_at: Mapped[date] = mapped_column(Date, index=True)  # approved_date + 60 calendar days
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LearningApprovalRequest(Base):
    """Prior course/certification approval request (HR-06 §6.4). Amounts stored in integer paise."""

    __tablename__ = "learning_approval_requests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled', 'fulfilled', 'expired')",
            name="ck_learning_approvals_status",
        ),
    )

    request_id: Mapped[str] = mapped_column(String, primary_key=True)  # LRN-26001 ...
    employee_id: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    applicant_role: Mapped[str] = mapped_column(String, default="employee")
    department_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("departments.id", use_alter=True, name="fk_lrn_department_id"), nullable=True, index=True
    )
    course_name: Mapped[str] = mapped_column(String)
    provider: Mapped[str] = mapped_column(String, default="")
    purpose: Mapped[str] = mapped_column(Text, default="")
    estimated_amount_paise: Mapped[int] = mapped_column(Integer)
    approved_amount_paise: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    allowance_year: Mapped[int] = mapped_column(Integer, index=True)
    expected_purchase_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    approval_stage: Mapped[str] = mapped_column(String, default="pending_manager", index=True)
    reviewer_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)
    decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cancellation_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ReimbursementAttachment(Base):
    """Private receipt attachment stored on persistent disk separate from RAG policy PDFs."""

    __tablename__ = "reimbursement_attachments"

    attachment_id: Mapped[str] = mapped_column(String, primary_key=True)  # RCP-uuid8
    owner_user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    owner_employee_id: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    safe_filename: Mapped[str] = mapped_column(String, unique=True)
    original_filename: Mapped[str] = mapped_column(String)
    mime_type: Mapped[str] = mapped_column(String)
    file_size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String, index=True)
    claim_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReimbursementClaim(Base):
    """Common reimbursement claim table (Phase 3A: learning; Phase 3B reuses for internet)."""

    __tablename__ = "reimbursement_claims"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')",
            name="ck_reimb_claims_status",
        ),
    )

    claim_id: Mapped[str] = mapped_column(String, primary_key=True)  # RMB-26001 ...
    employee_id: Mapped[str] = mapped_column(String, ForeignKey("users.employee_id"), index=True)
    applicant_role: Mapped[str] = mapped_column(String, default="employee")
    department_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("departments.id", use_alter=True, name="fk_rmb_department_id"), nullable=True, index=True
    )
    category: Mapped[str] = mapped_column(String, default="learning", index=True)
    learning_approval_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("learning_approval_requests.request_id"), nullable=True, index=True
    )
    claimed_amount_paise: Mapped[int] = mapped_column(Integer)
    approved_amount_paise: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    expense_date: Mapped[date] = mapped_column(Date)
    allowance_period: Mapped[str] = mapped_column(String, index=True)  # e.g. "2026" for learning
    receipt_number: Mapped[str] = mapped_column(String, default="")
    attachment_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("reimbursement_attachments.attachment_id"), nullable=True, index=True
    )
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    reviewer_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)
    decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cancellation_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    submitted_date: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String)
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="todo", index=True)
    priority: Mapped[str] = mapped_column(String, default="medium")
    due_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    created_by: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    assigned_to: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    via_chatbot: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_reminded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_user_read", "user_id", "is_read"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String, default="info")  # task_assigned | task_updated | task_done | reminder
    title: Mapped[str] = mapped_column(String)
    body: Mapped[str] = mapped_column(Text, default="")
    task_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reference_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)
    dedup_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Thread(Base):
    """One chat conversation. Shown in the sidebar history list."""

    __tablename__ = "threads"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    title: Mapped[str] = mapped_column(String, default="New chat")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Message(Base):
    """One turn (user question or assistant answer) inside a thread."""

    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    thread_id: Mapped[str] = mapped_column(String, ForeignKey("threads.id"), index=True)
    role: Mapped[str] = mapped_column(String)  # "user" | "assistant"
    content: Mapped[str] = mapped_column(Text)
    sources: Mapped[Any] = mapped_column(JSON, default=list)
    verification: Mapped[str] = mapped_column(String, default="")
    tool_used: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    tool_result: Mapped[Any] = mapped_column(JSON, nullable=True)  # task cards survive reloads
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PendingActionConfirmation(Base):
    """Single-use, time-bounded server-side confirmation state for write actions."""

    __tablename__ = "pending_action_confirmations"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    thread_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("threads.id"), nullable=True, index=True
    )
    action_type: Mapped[str] = mapped_column(String)
    payload_json: Mapped[Any] = mapped_column(JSON, default=dict)
    payload_hash: Mapped[str] = mapped_column(String, index=True)
    preview_text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    result_json: Mapped[Any] = mapped_column(JSON, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    """Lightweight audit log for sensitive administration, department, and password operations."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    actor_user_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("users.id"), nullable=True, index=True
    )
    target_user_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("users.id"), nullable=True, index=True
    )
    target_department_id: Mapped[Optional[str]] = mapped_column(
        String,
        ForeignKey("departments.id", use_alter=True, name="fk_audit_logs_target_department_id"),
        nullable=True,
        index=True,
    )
    entity_type: Mapped[str] = mapped_column(String, default="user")
    entity_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    action: Mapped[str] = mapped_column(String, index=True)
    changes: Mapped[Any] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
