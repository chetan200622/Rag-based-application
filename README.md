# IntelliHR — AI-Powered Employee Operations Assistant

An intelligent HR operations assistant built with **RAG (Retrieval-Augmented Generation)**, **MCP (Model Context Protocol)**, and **LangGraph**. IntelliHR connects unstructured company HR policy documents with live PostgreSQL employee records, deterministic eligibility verification, and confirmation-gated leave workflows through a clean web workspace.

Built on **FastAPI**, **LangGraph**, **FastMCP**, **PostgreSQL + pgvector**, **FastEmbed**, and vanilla **HTML, CSS, and JavaScript**. *(Extended from the [Enterprise Knowledge Copilot](https://github.com/ash-iiiiish/Enterprise-Knowledge-Copilot) foundation.)*

## Screenshots

### Public Landing Page
![IntelliHR Landing Page](docs/screenshots/landing_page.png)

### AI Assistant (RAG + MCP Eligibility & Live Queries)
![IntelliHR AI Assistant](docs/screenshots/ai_assistant.png)

## Core Modules & Capabilities

- **Company Policy Assistant (RAG):** Hybrid semantic (`pgvector`) + lexical retrieval over 12 Asterbridge HR policy PDFs (`HR-01`–`HR-12`, 122 section- and page-aware chunks) with grounded citations (`Document ID, Section, Page`).
- **Live Employee Information (MCP Read Tools):** Session-authenticated FastMCP tools (`get_employee_profile`, `get_leave_balance`, `get_leave_requests`, `get_manager_details`, `get_team_members`, `get_team_leave_requests`) supporting concurrent multi-tool execution (up to 5 tools/turn).
- **Personalized Eligibility Verification (RAG + MCP):** Combines policy clauses with live employee records and deterministic Python business rules (`core/leave_policy.py`, `db/eligibility_service.py`) for Leave (`EL`/`SL`/`CL`/`LWP`), Work From Home (`HR-02`), probation checks, notice tiers, weekends, and office-specific holidays (`HR-12`).
- **Controlled Leave Workflows (MCP Actions & UI):** Confirmation-gated submission, single-stage Manager approval, two-stage Manager + HR approval (`>5` days EL / LWP), rejection with required reason, withdrawal, and approved leave cancellation (`apply_leave`, `approve_leave`, `reject_leave`, `cancel_leave`) with atomic PostgreSQL row locking and `available_days = remaining_days - reserved_days` accounting.
- **Role-Based Dashboards & Security Hardening:**
  - **Employee:** Dashboard, AI Assistant, My Leaves, Notifications, My Profile, and secondary Tasks.
  - **Manager:** Direct-report directory, team leave queue, and stage-aware approval/rejection modals.
  - **HR Admin:** Pending-onboarding workflow, leave balance initialization, Employee Management, Knowledge Base PDF upload/replacement/deletion, and protected initial HR Admin governance with `audit_logs`.

## Quick Start

### Docker Compose

1. Copy `.env.example` to `.env`:
   - PowerShell: `Copy-Item .env.example .env`
   - macOS/Linux: `cp .env.example .env`
2. Configure `GROQ_API_KEY`, `SECRET_KEY`, `ADMIN_EMAIL`, and `ADMIN_PASSWORD` in `.env` (for the Asterbridge demo dataset, also set `SEED_DEMO_USERS=true`, `DEMO_PASSWORD=DemoPass123!`, and optionally `REFERENCE_DATE=2027-01-08`).
3. Start the services:
   ```sh
   docker compose up --build
   ```
4. Open <http://localhost:8000>. Interactive API docs are at <http://localhost:8000/docs>.

### Local Python

Requires Python 3.11+ and PostgreSQL 16 with `pgvector` (`docker compose up -d db` starts the database container).

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Set GROQ_API_KEY, DATABASE_URL, SECRET_KEY, ADMIN_EMAIL, ADMIN_PASSWORD in .env
python -m scripts.ingest_hr_policies
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

For macOS/Linux, activate with `source .venv/bin/activate` and copy with `cp .env.example .env`.

## Accounts & Role Governance

- **Initial HR Admin (`ADMIN_EMAIL` / `ADMIN_PASSWORD`):** Ensured active on startup (`role="hr"`). Protected against demotion or deactivation by any account; only this account can create new HR users, promote users to HR, or modify another HR account's role/active status.
- **Self-Registration (`#/login?mode=register`):** Creates `employee` accounts in `pending_onboarding` status until HR configures joining date, reporting manager, employment type/status, and leave balances. Set `ALLOW_SIGNUP=false` to disable self-registration.
- **Demo Accounts (`SEED_DEMO_USERS=true`):**
  - **Employee (`E1001` — Ananya Rao):** `e1001@asterbridge.example`
  - **Manager (`E2001` — Neha Iyer):** `e2001@asterbridge.example`
  - **HR Admin (`E2002` — Sahil Verma):** `e2002@asterbridge.example`

## Configuration

See [`.env.example`](.env.example) for all options (`GROQ_API_KEY`, `GROQ_MODEL`, `DATABASE_URL`, `SECRET_KEY`, `APP_TIMEZONE`, `REFERENCE_DATE`, `SEED_DEMO_USERS`, `DEMO_PASSWORD`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`, and optional SMTP notification settings). Never commit `.env` or real credentials.

## Tests

Run the full automated suite against an isolated PostgreSQL + pgvector test database (`ekc_test`):

```powershell
$env:TEST_DATABASE_URL="postgresql+asyncpg://postgres:postgres@localhost:5432/ekc_test"
pytest -v
```

*(Never point `TEST_DATABASE_URL` at your live `ai_db` database.)*

## Project Structure

| Directory | Purpose |
|---|---|
| `app/` | FastAPI entry point, configuration, JWT/RBAC security, and REST/SSE routes |
| `core/` | LLM backoff wrapper, embeddings, timezone/date parser, and deterministic HR policy rules |
| `db/` | SQLAlchemy models, bootstrap/migrations, repositories, eligibility & transactional leave services |
| `graph/` | LangGraph workflow, query router, retrieval grading, and action orchestration |
| `ingestion/` | Section- and page-aware PDF/TXT/MD chunking and FastEmbed ingestion pipeline |
| `mcp_server/` | In-process FastMCP server tools and bounded multi-tool MCP client |
| `frontend/` | Taskora-themed landing page (`#landingRoot`) and role-based vanilla JS workspace |
| `intellihr_data/` | Asterbridge 12-PDF HR knowledge base, manifest, seed records, and evaluation cases |
| `scripts/` | Database initialization, HR policy ingestion, and document reset utilities |
| `tests/` | Automated unit, RBAC, RAG, MCP, concurrency, and workflow test suite |

## License

This project is licensed under the MIT License — see the [LICENSE](LICENSE) file for details.
