"""Pydantic request/response models for the FastAPI layer."""
from typing import Any, List, Optional

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    thread_id: Optional[str] = None  # omit to start a new thread


class ChatResponse(BaseModel):
    question: str
    answer: str
    sources: List[str] = []
    tool_used: Optional[str] = None
    tool_result: Any = None
    pending_confirmation: Any = None
    verification: str = ""
    thread_id: str


class IngestResponse(BaseModel):
    filename: str
    chunks_ingested: int
    replaced: bool = False


class ThreadSummary(BaseModel):
    id: str
    title: str
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class MessageOut(BaseModel):
    id: str
    role: str
    content: str
    sources: List[str] = []
    verification: str = ""
    tool_used: Optional[str] = None
    tool_result: Any = None
    created_at: Optional[str] = None


class RenameThreadRequest(BaseModel):
    title: str


class LoginRequest(BaseModel):
    email: str
    password: str


class GoogleCredentialRequest(BaseModel):
    credential: str = Field(..., min_length=10, max_length=8192)


class GoogleLinkPrepareRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=256)


class GoogleLinkConfirmRequest(BaseModel):
    credential: str = Field(..., min_length=10, max_length=8192)
    link_token: str = Field(..., min_length=10, max_length=4096)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=8, max_length=128)


class RegisterRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    email: str = Field(..., min_length=5, max_length=120)
    password: str = Field(..., min_length=6, max_length=128)
    department: str = "General"


class CreateDepartmentRequest(BaseModel):
    code: str = Field(..., min_length=2, max_length=24)
    name: str = Field(..., min_length=2, max_length=100)
    hr_user_id: Optional[str] = None


class AssignDepartmentHRRequest(BaseModel):
    hr_user_id: str = Field(..., min_length=1)


class BalanceOverrideItem(BaseModel):
    remaining_days: float = Field(..., ge=0)
    reserved_days: float = Field(0.0, ge=0)
    allocated_days: Optional[float] = Field(None, ge=0)
    used_days: Optional[float] = Field(None, ge=0)


class CreateUserRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    employee_id: str = Field(..., min_length=2, max_length=32)
    email: str = Field(..., min_length=5, max_length=120)
    role: str = Field(..., min_length=2, max_length=32)
    department_id: Optional[str] = None
    department_ids: Optional[List[str]] = None
    manager_id: Optional[str] = None
    joining_date: str
    employment_type: str = "permanent"
    employment_status: str = "probation"
    probation_status: Optional[str] = None
    job_title: str = ""
    office: str = ""
    remote_compatible: bool = True
    leave_year: Optional[int] = None
    balances: Optional[dict[str, BalanceOverrideItem]] = None


class UpdateUserRequest(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    department_id: Optional[str] = None
    department: Optional[str] = None
    job_title: Optional[str] = None
    manager_id: Optional[str] = None
    office: Optional[str] = None
    employment_type: Optional[str] = None
    employment_status: Optional[str] = None
    probation_status: Optional[str] = None
    joining_date: Optional[str] = None
    remote_compatible: Optional[bool] = None
    is_active: Optional[bool] = None


class DeactivateUserRequest(BaseModel):
    emergency_suspend: bool = False
    reason: str = ""


class ReactivateUserRequest(BaseModel):
    employment_status: Optional[str] = None


class OnboardEmployeeRequest(BaseModel):
    joining_date: str  # YYYY-MM-DD
    employment_type: str = "permanent"
    employment_status: str = "probation"
    probation_status: Optional[str] = None
    manager_id: Optional[str] = None
    department: Optional[str] = None
    job_title: Optional[str] = None
    office: Optional[str] = None
    remote_compatible: Optional[bool] = None
    leave_year: Optional[int] = None
    balances: Optional[dict[str, BalanceOverrideItem]] = None


class CreateTaskRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = ""
    assignee_ids: List[str] = []  # user ids
    department: Optional[str] = None  # or a whole team / "everyone"
    priority: str = "medium"
    due_date: Optional[str] = None  # YYYY-MM-DD


class UpdateTaskRequest(BaseModel):
    status: Optional[str] = None
    priority: Optional[str] = None
    due_date: Optional[str] = None
    clear_due_date: bool = False
    title: Optional[str] = None
    description: Optional[str] = None
    assignee_id: Optional[str] = None


class LeaveApplyRequest(BaseModel):
    leave_type: str = Field(..., min_length=1, max_length=32)
    start_date: str
    end_date: Optional[str] = None
    working_days: Optional[float] = Field(None, gt=0)
    reason: str = ""
    confirmed: bool = False
    confirmation_id: Optional[str] = None


class LeaveApproveRequest(BaseModel):
    remarks: str = ""
    expected_stage: Optional[str] = None
    confirmed: bool = False
    confirmation_id: Optional[str] = None


class LeaveRejectRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)
    expected_stage: Optional[str] = None
    confirmed: bool = False
    confirmation_id: Optional[str] = None


class LeaveDecisionPreviewRequest(BaseModel):
    request_id: str = Field(..., min_length=1, max_length=32)
    action: str = Field(..., pattern="^(approve_leave|reject_leave)$")
    remarks: str = ""


class LeaveCancelPreviewRequest(BaseModel):
    request_id: str = Field(..., min_length=1, max_length=32)
    reason: str = ""


class LeaveCancelRequest(BaseModel):
    reason: str = ""
    expected_mode: Optional[str] = None
    confirmed: bool = False
    confirmation_id: Optional[str] = None
