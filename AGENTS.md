# AGENTS.md — Salesforce AI Admin Agent

## Purpose and architecture

Extend the existing lightweight, single-user Python application. Do not rebuild its
Gradio Blocks UI or introduce servers/databases/frontend frameworks. Read README.md
for the supported operations, authentication options and limitations.

- `app.py`: Gradio 6 message-format chat, per-chat `gr.State` task ID, exact plan
  parameters, streaming status, Approve/Cancel, extra sensitive confirmation,
  connection checks and manual browser controls. Launch is loopback-only, share=False.
- `agent.py`: retained LangGraph pipeline plus validation:
  parse_task → inspect_org → generate_plan → validate_plan → request_approval
  → execute_plan → verify_result → generate_report. Errors route directly to the
  report. `interrupt()` (no static interrupt_before) pauses writes. Read-only plans
  auto-execute. `MemorySaver` is intentional; restarts invalidate pending plans.
- `ui.css`: scoped responsive styling and local system fonts; no external frontend framework.
- `start.bat`: Windows/Antigravity launcher; uses the venv and opens the local app.
- `stop.bat`: stops only the verified project server on port 7860, including background instances.
- `models.py`: shared Pydantic models, statuses, plan questions/usage, results.
- `operations.py`: strict operation-specific Pydantic parameter contracts, API-name
  validation, deterministic risk/approval policy and dependency ordering.
- `planner.py`: one bounded structured OpenAI Chat Completions request, using
  OPENAI_MODEL. JSON parameters are validated deterministically afterward. Unknown
  or invalid plans never fall back to mocks in live mode. User data must be supplied.
- `salesforce_tools.py`: retained ABC/mock adapter plus real REST/SOQL and Metadata
  API implementation, preflight, duplicate detection, independent read-back comparison.
- `config.py`: cached `.env` settings, finite HTTP timeouts, URL checks and redacted
  errors. No credentials required merely to construct the UI. MOCK_MODE defaults false.
- `browser_tools.py`: visible manual login and an optional memory-only API session
  bridge, validated by an Organization query. A single worker owns Playwright objects
  to maintain thread affinity. Only an observed Setup link is followed. No browser writes. Chromium must remain visible; never use headless launches.
  Show/reopen preserves an active login. Availability checks must not launch hidden browsers.
- `tests/`: offline tests with blocked external HTTP and isolated settings. Real API
  code is exercised against doubles; this is not live integration verification.
- `smoke_ui.py`: opt-in actual local browser smoke test, always credential-free demo, with visible Chromium on port 7861.

## Invariants

1. Every write waits for human approval. Permission/user/login-hour changes also
   require the explicit confirmation checkbox. The model cannot lower this risk.
2. Execute only the deterministic allowlist. No eval, exec, arbitrary shell, LLM SQL,
   or guessed API endpoints/UI selectors.
3. Inspect before writing, verify after writing. Success requires actual returned
   state to match expected properties. Accepted writes with unavailable/mismatched
   read-back are unverified; they may have changed the org.
4. `OperationResult.is_mock` stays True until real Salesforce confirms the result;
   `TaskReport.is_mock` is True if any result is not confirmed real. Do not label
   failed live writes as simulated or claim no changes solely from this flag.
5. Stop dependent steps after failure. No blind write retries or automatic rollback.
   Check org identity again after approval. Repeated approval must not rerun writes.
6. Never pass Salesforce passwords, tokens, cookies or adapter/session objects to
   OpenAI or graph checkpoints. Model context is a small allowlisted catalog.
7. Never commit `.env` or browser state. Do not print secrets in logs/errors.
8. Keep login/MFA/CAPTCHA manual. Browser sessions can lack API privileges; fail
   clearly and do not bypass Salesforce policies. No automatic token refresh.
9. Do not modify the authenticated user's own profile login hours. Login IP writes refuse the connected user's own profile; org-wide password/session writes require sensitive confirmation. State permission grant scope honestly.
10. Do not push or perform live test writes without explicit user authorization.

## Testing

Use the existing Python 3.13 venv:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe smoke_ui.py
```

Windows sandbox loopback restrictions can hang asyncio/Gradio construction. Tests
need local socket access, but conftest blocks external HTTP calls. Do not remove
that guard to make an integration test pass. No real writes belong in automated tests.

## Remaining work / deliberate limits

Live org/API validation requires user credentials and explicit approval for each
write test. Read-only live inspection was validated on 12 November 2026. Validate the
actual org's metadata and browser behavior before expanding capabilities.

Optional future work: persistent checkpoint storage, OAuth refresh/PKCE, effective
permission analysis, narrowly observed/verifiable Setup UI write flows, richer
field catalogs for very large orgs, and broader metadata operations. Current
unsupported features include destructive operations, user deactivation and arbitrary Setup automation.
POC additions support existing Name-field updates, profile cloning, profile object grants,
login IP ranges, password policies and selected session settings; see POC_PROMPTS.md.
Keep real login/MFA/effective-access acceptance testing manual.

The original foundation's mock planner/adapter and workflow tests remain usable by
explicitly passing `use_mock=True`. Demo and live execution must stay distinct.

POC clarification policy: planner context carries prior clarification questions and
bounded allowlisted user-directory data for user/profile tasks. Prefer ordinary
POC defaults over optional questions, showing all proposed values before approval.
User technical defaults are permitted by deterministic provenance checks; identity
and profile selection are still validated against supplied text and inspected IDs.
Never treat directory visibility as proof of effective permissions. Tests: 152 offline
cases passed after this change; no live write validation performed.

## Security POC staged execution

`security_inspection.py` owns the read-only inventory, assigned permission/group
source inspection, and Salesforce-computed user access checks. `inspect_poc.py` is
a read-only CLI; local reports are ignored. Tooling metadata IDs are resolved at
runtime before querying UserEntityAccess/UserFieldAccess. The actual API field is
IsCreatable (not IsCreateable). Missing flags, wrong user/metadata IDs, API errors
and absent rows never verify access or denial. Effective flags are compared with
the POC matrix only for the relevant named profiles. Login tests remain manual.

First Security POC request is inspection-only. Next batch carries the original
objective, explicit answers, earlier result outcomes and pending work. Fresh org
inspection precedes each new POC plan. Enforce max 5 displayed operations; later
work is unapproved and replanned. Login/org security operations get single-step
approval batches. Protect existing Text Name, connected administrator and System
Administrator profile. Strictly additive admin FLS grants are allowed. Changing a
second admin's user profile requires exact username/explicit flag provenance and
retained admin verification. Compatible profile assignment, safe same-type field
updates, format-only Auto Number updates and assignment removal have deterministic
preflight and read-back checks. No automatic permission-group/muting rewrites.

Live read-only validation now exists (12 November 2026); no live writes were tested.
If the inspected timezone differs from the requested login-hour timezone, block the step
for timezone resolution. Do not silently change org timezone or ignore DST. An
existing Text Name is preserved; existing Auto Number counters are never reset by
format-only updates. Existing null startingNumber means unknown, not verified 1.

Context/deletion update: configurable app character limits replace the 60k guard
(300k context / 64k instruction defaults; 8k completion tokens). This is not a model
context-window change. Deduplicate history already held in the objective. Only
explicit continuation/clarification carries an old objective, not every standalone
request after a POC. Standalone login/profile requests inspect timezone/hours.
`delete_object` is now supported only for unmanaged custom objects, with separate
sensitive approval, inspected record count, execution-time count recheck and dual
metadata/catalog absence verification. No live deletion tests. Other destructive
operations remain unsupported. POC continuation still forbids deletion.

13 November: distinguish empty proposals from oversized execution batches. Validate
large proposals before taking the existing five-operation approval batch; never
execute deferred steps under an earlier approval. Empty plans cannot claim success.
UserParameters now supports IsActive (default true); inactive requests must use
false at creation and verification. Skip only the active-seat gate for inactive
creation; retain profile/type/identity checks. No live user-creation tests.

Profile-catalog regression: normalize INSPECT_PROFILE ALL/* to LIST_PROFILES in
validate_operation, and refresh dispatch kind after normalization. Keep profile
UserLicenseId and license Id in planner context; do not truncate license rows to
15. Inactive planning must not ask for free active seats or switch license types
solely for that reason. Surface actual OperationResult errors in report/chat.
Explicitly delegated profile choice still needs an inspected ID and sensitive
approval; administrator-named profiles require explicit user selection.
