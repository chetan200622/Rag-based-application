# IntelliHR sample knowledge base
## Fictional company: Asterbridge Technologies
This is a synthetic educational dataset, not actual HR guidance or legal advice. All policy limits, names, dates, email addresses and records are fabricated for the application. The policy version is effective 2027-01-01; the simulated live-data snapshot is 2027-01-08. Use that date for evaluations involving current balances or upcoming dates.
 
## Contents and ingestion
- knowledge_base/: 12 text-native PDF documents, 24 pages total; ingest ONLY this folder into the RAG pipeline.
- document_manifest.json: file names, policy IDs, versions, effective dates and classifications. Use for metadata, not knowledge chunks.
- mcp_seed_data/synthetic_hr_records.json: 10 fictional employee profiles, 30 leave-balance rows, 6 requests, 2 learning allowances, 1 expense claim. Map these fields to your existing database schema; do not index them as public RAG content.
- evaluation/rag_mcp_test_cases.json: 36 test cases covering policy retrieval, live records, multi-source questions, unavailable facts, authorization and confirmed actions. Keep these out of the retrieval index; they are expected-answer fixtures, not evidence.
 
## RAG setup
1. Extract PDF text page by page (no OCR required). Preserve the filename, document_id, page, section_id, version and effective_date with each chunk.
2. Prefer section-aware splitting; alternatively start with 400-600 token chunks, 60-100 token overlap. Keep a clause intact whenever possible.
3. Use semantic search and optionally lexical/hybrid retrieval for policy IDs and terms such as EL, WFH, LWP and reimbursement. Start with top-k=5 and tune by retrieval tests.
4. Cite document title + section + PDF page. Refuse unsupported answers; do not convert an annual allowance into an individual remaining balance.
5. For dates, use the simulated 2027-01-08 reference date and the user's assigned office; never assume the user's office from their name.

## RAG vs MCP
- RAG: What does the company permit? Policy rules, limits, notice, approval requirements.
- MCP: What is true for this authenticated employee right now? Current database record.
- RAG+MCP: Compare live facts with policy criteria and report both sources. Example: "Can I take 7 days of earned leave?" E1001 has 6 available, while HR-01 requires notice and approval for 7 days.
- MCP actions: verify identity and authorization server-side; validate policy and dates, show a summary and obtain explicit user confirmation before writing. Never imply that a simulated action actually occurred.
 
## Seed data mapping
employees.employee_id is the primary key. manager_id self-references employees. leave_balances is keyed by employee_id/year/leave_type. available_days = remaining_days - reserved_days. Requests reference employee_id and role-authorized approver IDs. Travel request TR-27001 has a separate Finance Controller approver for its second stage. The same approval must not count for both stages. Map the example states to your repository's enums rather than assuming its DB schema matches. No passwords, payroll amounts, medical records or bank details are included.
 
## Evaluation
Run tests against fresh seed data before modifying it. Test cases tagged ACTION should stop for clarification/confirmation unless a test harness supplies the approval explicitly; reset the fixture between mutation tests. AUTH cases test server authorization and refusal, not an LLM-only prompt guard. Record retrieval recall, policy citation accuracy, live data accuracy, route selection and unauthorized-tool denial. These are handcrafted cases, not a completed benchmark run.
