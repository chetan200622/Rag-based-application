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

ROLES = ("hr", "manager", "employee")
EMPLOYMENT_TYPES = ("permanent", "fixed_term", "intern")
EMPLOYMENT_STATUSES = ("pending_onboarding", "probation", "confirmed", "not_applicable", "inactive")
PROBATION_STATUSES = ("pending", "on_probation", "completed", "not_applicable")
LEAVE_TYPES = ("EL", "SL", "CL", "LWP")
LEAVE_REQUEST_STATUSES = ("pending", "approved", "rejected", "cancelled")
APPROVAL_STAGES = (
    "pending_manager",
    "pending_hr",
    "completed",
    "rejected",
    "cancelled",
    "cancellation_pending_manager",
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


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("employee_id", name="uq_users_employee_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    employee_id: Mapped[str] = mapped_column(String, index=True)  # E1001, E2001 ...
    name: Mapped[str] = mapped_column(String)
    email: Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String)
    role: Mapped[str] = mapped_column(String, default="employee")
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
    manager_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("users.employee_id"), nullable=True, index=True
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
    """Lightweight audit log for sensitive employee administration operations."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    actor_user_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("users.id"), nullable=True, index=True
    )
    target_user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    action: Mapped[str] = mapped_column(String, index=True)
    changes: Mapped[Any] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
