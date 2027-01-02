# IntelliHR — AI-Powered Employee Operations Assistant

An intelligent HR operations assistant built with **RAG (Retrieval-Augmented Generation)**, **MCP (Model Context Protocol)**, and **LangGraph**. IntelliHR bridges unstructured company HR policy documents and live PostgreSQL employee records with deterministic eligibility rules and confirmation-gated leave & task workflows inside a role-based web workspace.

*(Extended from the [Enterprise Knowledge Copilot](https://github.com/ash-iiiiish/Enterprise-Knowledge-Copilot) foundation.)*

## Screenshots

### Public Landing Page
![IntelliHR Landing Page](docs/screenshots/landing_page.png)

### AI Assistant (RAG + MCP Eligibility & Live Queries)
![IntelliHR AI Assistant](docs/screenshots/ai_assistant.png)

---

## Problem Statement & Why Both RAG and MCP Are Needed

In most organizations, answering a simple HR question requires combining two different sources of truth:

- **Unstructured policy knowledge (PDFs):** Leave entitlements, notice periods, carry-forward rules, WFH policy, travel/reimbursement limits, holiday calendars, and approval hierarchies.
- **Structured live data (PostgreSQL):** An employee's department, reporting manager, joining date, probation status, live leave balances, pending requests, assigned tasks, and notifications.

A standard RAG chatbot can explain what a policy *says*, but it cannot reliably check an employee's current leave balance, verify department-scoped permissions, or submit/approve a leave request. IntelliHR connects **RAG** (what the company allows) + **MCP Read** (what is true for this user right now) + **Deterministic Policy Rules** (eligibility & working-day math) + **MCP Write** (confirmation-gated actions executed in PostgreSQL).

---

## Key Features & Four-Role Architecture

IntelliHR enforces **four mutually exclusive roles** with fixed department-scoped assignments and no public self-registration (`ALLOW_SIGNUP=false`):

```text
HR Admin (hr_admin)
├── Department A  ──  Assigned Department HR (dept_hr)
│                     ├── Manager 1 (manager) ── Assigned Employees (employee)
│                     └── Manager 2 (manager) ── Assigned Employees (employee)
└── Department B  ──  Assigned Department HR (dept_hr)
                      └── Manager 1 (manager) ── Assigned Employees (employee)
```

- **HR Admin (`hr_admin`):** Creates departments, creates & assigns Department HR accounts, views organization-wide records/approvals/audit logs, manages the HR Knowledge Base, and records own leave directly (`Record My Leave`).
- **Department HR (`dept_hr`):** Manages only assigned departments, creates managers & employees within those departments, handles Stage 2 extended leave approvals for employees and Stage 1 approvals for managers.
- **Manager (`manager`):** Views direct reports, approves/rejects normal employee leave and Stage 1 extended leave, and assigns/tracks team tasks.
- **Employee (`employee`):** Views profile, balances, leave history, notifications, tasks, submits/cancels own leave requests, and uses the AI Assistant.

### Leave, WFH, Comp-Off & Learning Allowance Hierarchy (`HR-01` v1.1, `HR-06` v1.1, `HR-11` v1.2)

| Applicant | Normal Leave / WFH / Comp-Off | Extended Leave (`EL > 5d` / `LWP`) / Extended WFH | Learning Course Approval | Learning Reimbursement |
|---|---|---|---|---|
| Employee | Assigned Manager | Manager → Department HR | Assigned Manager | HR Admin |
| Manager | Assigned Department HR | Department HR → HR Admin | Assigned Department HR | HR Admin |
| Department HR | HR Admin | HR Admin | HR Admin | HR Admin |
| HR Admin | Direct validated & audited recording | Direct validated & audited recording | Independent HR Admin | Independent HR Admin |

*(Internet Allowance, Salary/Payslips, Health Insurance claims, and Travel Reimbursement remain RAG-only policy topics.)*

---

## Technology Stack

- **Backend:** FastAPI, SQLAlchemy (async), Pydantic Settings, PyJWT, `hashlib.scrypt`
- **Database:** PostgreSQL 16 + `pgvector`
- **AI & Orchestration:** LangGraph, Groq LLM (configurable primary + fallback, e.g. `qwen/qwen3.8-27b` + `openai/gpt-oss-120b`), FastEmbed (`sentence-transformers/all-MiniLM-L6-v2`, 384-dim ONNX)
- **Tools Protocol:** FastMCP (in-process server, **45 tools: 21 Read + 24 Write**, bounded multi-tool client)
- **Frontend:** Vanilla HTML, CSS, and JavaScript (Taskora-inspired warm peach/orange theme, `marked` + `DOMPurify`)
- **Containerization:** Docker & Docker Compose

---

## System Workflows

```text
User Query
   │
   ▼
LangGraph Router (app/api/routes_chat.py → graph/)
   ├── Greeting / Direct Answer ─────────► Zero-LLM / direct reply
   ├── Policy Question (RAG) ────────────► Hybrid pgvector + keyword search (12 PDFs, 126 chunks)
   │                                       → Cited answer with clickable View PDF cards
   ├── Live Data (MCP Read) ─────────────► Authenticated FastMCP read tools (21 tools, incl. consolidated requests)
   │                                       → Role- and department-scoped PostgreSQL summary
   ├── Eligibility (RAG + MCP) ──────────► Policy clauses + live records
   │                                       → Deterministic Python evaluator (core/leave_policy.py)
   └── Action Request (MCP Write) ───────► Eligibility & RBAC check → Preview
                                           → Single-use Confirmation (24 confirmation-gated write tools)
                                           → Atomic PostgreSQL transaction + notifications + audit logs
```

---

## Database Overview (18 Tables)

- `departments` & `users` — 4 mutually exclusive roles (`ck_users_role`), `employee_id`, `department_id`, `manager_id`, `must_change_password`, Google Sign-In/linking (`google_sub`), `token_version`, `is_active`.
- `documents` — **126** section- and page-aligned `pgvector` chunks (`HR-01` v1.1, `HR-06` v1.1, `HR-11` v1.2; `HR-02`–`HR-05`, `HR-07`–`HR-10`, `HR-12` v1.0).
- `leave_balances` & `leave_requests` — Annual EL/SL/CL balances, multi-stage approvals, and `CO` Comp-off allocation references.
- `wfh_requests` — Full-day WFH requests (`routine`/`emergency`/`extended`) with row-locked 2-day/week Monday–Sunday limits.
- `holiday_work_authorizations`, `comp_off_claims`, & `comp_off_credits` — Prior holiday-work authorizations (`HWA-*`), claims (`CO-*`), and unique exact-once credits with dynamic 60-day expiry.
- `learning_approval_requests`, `reimbursement_claims`, & `reimbursement_attachments` — Prior course approvals (`LRN-*`), integer-paise ₹12,000/yr learning reimbursements (`RMB-*`), and private PDF/PNG/JPG receipt metadata (`RCP-*`, stored separately from RAG).
- `pending_action_confirmations` — Single-use confirmation records bound to `(user_id, thread_id)` with TTL and replay protection.
- `tasks` & `notifications` — Role-scoped task assignment/completion and deduplicated in-app notifications.
- `threads` & `messages` — Per-user isolated conversation history.
- `audit_logs` — Sensitive org/user/leave/WFH/Comp-off/reimbursement administrative events (never stores passwords or receipt contents).

---

## Repository Structure

| Path | Purpose |
|---|---|
| `app/` | FastAPI entry point, config, JWT/RBAC security, and REST API routes |
| `core/` | Groq LLM fallback wrapper, FastEmbed, timezone/date parser, deterministic leave policy |
| `db/` | SQLAlchemy models, schema init, org/user/leave/task/vector repositories |
| `graph/` | LangGraph workflow, router, relevance grading, and response synthesis |
| `ingestion/` | Section- and page-aware PDF/TXT/MD chunking and vector ingestion |
| `mcp_server/` | FastMCP server (**45 tools: 21 Read + 24 Write**) and bounded multi-tool client |
| `frontend/` | Public landing page and role-based vanilla JS workspace |
| `intellihr_data/` | 12 HR policy PDFs (`HR-01`–`HR-12`), manifest, and 17+ RAG eval cases |
| `scripts/` | `init_db.py`, `bootstrap_hr_admin.py`, `reset_app_data.py`, `ingest_hr_policies.py` |
| `tests/` | Automated unit, RBAC, org, workflow, RAG, MCP, security, and validation tests |
| `Dockerfile` / `docker-compose.yml` | Containerized FastAPI + PostgreSQL 16 (`pgvector`) runtime |

---

## Prerequisites

- Docker & Docker Compose (recommended)
- Or Python 3.11+ with PostgreSQL 16 + `pgvector` and Node.js (for JS syntax checks)
- A valid [Groq API key](https://console.groq.com)

---

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env`:
   ```powershell
   Copy-Item .env.example .env
   ```
   *(macOS/Linux: `cp .env.example .env`)*
2. Set `GROQ_API_KEY`, a strong 32+ character `SECRET_KEY` (`python -c "import secrets; print(secrets.token_urlsafe(48))"`), `ADMIN_EMAIL`, and `ADMIN_PASSWORD` in `.env`.
3. Start the stack:
   ```sh
   docker compose up --build -d
   ```
4. Initialize the HR policy knowledge base (first run on an empty DB):
   ```sh
   docker compose exec app python -m scripts.ingest_hr_policies
   ```
5. Open <http://localhost:8000> (API docs at <http://localhost:8000/docs>, health check at <http://localhost:8000/health>).
6. Sign in with `ADMIN_EMAIL` / `ADMIN_PASSWORD`. You will be prompted to change the initial password on first login.

### Local Development Setup

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
docker compose up -d db
python -m scripts.bootstrap_hr_admin
python -m scripts.ingest_hr_policies
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> **Note:** `scripts/bootstrap_hr_admin.py` is idempotent—repeated runs never reset data or create duplicate admin accounts. Never commit `.env` or `backups/`.

---

## Example AI Assistant Queries

- **RAG (Policy):** *"Who approves my normal earned leave versus more than 5 days?"* / *"What is our learning allowance policy?"*
- **MCP Read:** *"What is my employee ID and who is my manager?"* / *"How many WFH days have I used this week?"* / *"How much Comp-off balance do I have?"*
- **Consolidated Requests & History:** *"What applications of mine are still waiting for approval?"* / *"Give me a summary of the approvals I made this month."*
- **Multi-Intent & Combined RAG + MCP:** *"How much earned leave and learning allowance do I have remaining?"* / *"Am I eligible for 3 days of casual leave?"*
- **MCP Write (Confirmation-Gated):**
  - *"Apply for 1 day of casual leave on 2026-12-28 for dentist visit"* → `confirm`
  - *"Apply for WFH on 2027-02-09 for home maintenance"* → `confirm`
  - *"I worked 8 hours on 2026-12-26 with authorization HWA-26006. Submit my Comp-off claim."* → `confirm`
  - *"Request approval for a Python certification course costing ₹3,000."* → `confirm`
  - *"Approve leave request LV-XXXXX with remarks Approved"* → `confirm`
  - *"Assign a task titled Security Audit to PE1XXXX"* / *"Mark my API testing task as completed"* → `confirm`

---

## Testing

Always run automated tests against an isolated PostgreSQL + `pgvector` test database (`ekc_test`), **never** against your live `ai_db`:

```powershell
$env:TEST_DATABASE_URL="postgresql+asyncpg://postgres:postgres@localhost:5432/ekc_test"
pytest tests/test_db.py tests/test_security.py tests/test_google_auth.py tests/test_domain_restriction.py tests/test_tasks.py tests/test_phase_b_c_org.py tests/test_phase_f_rag_mcp_llm.py tests/test_phase1_mcp_enhancements.py tests/test_phase2b_wfh_and_tasks.py tests/test_phase3a_reimbursements.py tests/test_consolidated_requests.py -k "not live_classifier" -q
```
*(59 active 4-role deterministic/mocked tests; live LLM classifier tests are deselected so the suite consumes 0 Groq API calls.)*

Syntax-check frontend JS:
```powershell
Get-ChildItem frontend\js\*.js | ForEach-Object { node --check $_.FullName }
```

---

## Google Sign-In & First-Login Activation (Optional)

IntelliHR supports optional **Google Identity Services (GIS)** sign-in using the JavaScript callback flow with server-side ID token verification (`google-auth`). No Client Secret, redirect URI, or extra Google API scopes are required.

1. In **Google Cloud Console → Google Auth Platform**, create an **OAuth Client ID** of type **Web application**.
2. Add your Authorized JavaScript origins:
   - Local development: `http://localhost`, `http://localhost:8000`, `http://127.0.0.1:8000`
   - Production deployment: register your actual **HTTPS** origin.
3. Set `GOOGLE_CLIENT_ID=<your-client-id>` in `.env` (leave blank to keep password-only authentication).
4. **First-login activation flow:** After HR creates an account, the user signs in once with their registered email and temporary password, then chooses either:
   - **Continue with Google:** verifies the Google ID token, enforces an exact match with the registered IntelliHR email, links the unique `google_sub`, disables the temporary password permanently, and issues a fresh IntelliHR session token.
   - **Create a password instead:** uses the standard password-change screen with complexity rules.
5. **Existing users:** Already-activated users of any role can link Google from **My Profile → Sign-in methods** after verifying their current IntelliHR password.
6. **Subsequent logins:** Linked users can click **Continue with Google** directly on the login page. Unknown or unlinked Google accounts are rejected (no auto-signup or email-only auto-linking).
7. **Recovery:** HR can issue a password reset (`reset-password`), which sets a new temporary password and requires re-activation (via password or re-linking Google).

---

## Cloud Deployment Readiness (Railway / Render)

The existing `Dockerfile` is cloud-ready:
- Listens on `${PORT:-8000}` bound to `0.0.0.0` (non-root user `uid 1000`).
- Bakes the `fastembed` ONNX model into `/opt/fastembed` during build for fast cold starts.
- `app/config.py` automatically normalizes `postgres://` and `postgresql://` URLs to `postgresql+asyncpg://` and handles `sslmode=require`.
- Frontend calls relative `/api/v1/...` routes (no hardcoded `localhost`).
- Health check endpoint: `GET /health` → `200 {"status": "ok"}`.

**Before deploying:**
1. Provision a persistent PostgreSQL 16 service with the `pgvector` extension enabled.
2. Set `DATABASE_URL`, `GROQ_API_KEY`, a 32+ character `SECRET_KEY`, `ALLOW_SIGNUP=false`, `SEED_DEMO_USERS=false`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`, and optionally restrict `CORS_ORIGINS` to your deployed origin.
3. Run `python -m scripts.ingest_hr_policies` once against the production database.
4. Confirm data persists across redeploys.

---

## Known Limitations

- In-app notifications only (optional SMTP email vars are supported in `.env.example`, disabled by default).
- Public self-registration is intentionally disabled; accounts are created by `hr_admin` or `dept_hr`.
- Internet Allowance, Salary/Payslips, Health Insurance claims, and Business Travel reimbursement are intentionally RAG-only policy topics (no personal records or submission workflows).
- Legacy pre-Phase-B test files (`test_hr_reporting_manager_approvals.py`, `test_security_hardening.py`, `test_phase3_hr.py`, `test_phase4_mcp_read.py`, `test_phase5_eligibility_and_multitool.py`, `test_phase6_leave_workflow.py`) remain in `tests/` for history and target the superseded centralized `role="hr"` model.
- `demo_documents/` holds legacy upstream sample files not used by IntelliHR.

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE).
