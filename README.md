# Salesforce Helper Agent

A single-user Windows application for inspecting and administering Salesforce from a local Gradio chat. In live mode, OpenAI proposes operations and the app validates their parameters. Read-only operations run immediately. Every write pauses for approval and the app reads the result back from Salesforce.

## Run the demo

1. Install Git and Python 3.13 for Windows. Open PowerShell and run the following commands.

   ```powershell
   git clone https://github.com/avi-sh712/Salesforce-helper-agent.git
   cd Salesforce-helper-agent
   py -3.13 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. Start a simulated session. The demo uses a local planner and needs no API keys.

   ```powershell
   $env:MOCK_MODE = "true"
   .\start.bat
   ```

3. Open [the local workspace](http://127.0.0.1:7860) and check for **DEMO · SIMULATED**. Send `List Salesforce objects`. Then try `Create a custom object called Reading List`. Review the proposed operation and select **Approve** or **Cancel**.

4. Press **Ctrl+C** in the launcher terminal to stop. Use `.\stop.bat` to stop a background copy of this project. Pending approvals and chat workflow state expire when the app stops.

## Connect a Salesforce org

1. Stop the demo. If you used the PowerShell command above, remove the session override with `Remove-Item Env:MOCK_MODE`, or use a fresh terminal.
2. Open the local `.env` created by the launcher. If you have never run the launcher, copy `.env.example` to `.env`. Set `MOCK_MODE=false`, `OPENAI_API_KEY` and `OPENAI_MODEL`. Choose a model available to your account that supports structured output with Chat Completions.
3. Choose one Salesforce connection method from the table below. The authenticated user needs API access and the permissions for the requested operations.
4. Run `.\start.bat` and check for **LIVE API MODE**. Select **Check connection** to run a read-only Salesforce organization query. Then send `Describe Account and list its fields` to exercise live planning. Restart the app after editing the configuration.

| Connection method | Setup |
| --- | --- |
| Username and security token | Set `SALESFORCE_USERNAME`, `SALESFORCE_PASSWORD` and `SALESFORCE_SECURITY_TOKEN`. Use `SALESFORCE_DOMAIN=test` for a sandbox or `login` for production and Developer Edition. |
| Existing session | Set `SALESFORCE_INSTANCE_URL` and `SALESFORCE_SESSION_ID` for an API-enabled session. Renew expired tokens manually. |
| Manual browser login | Install Chromium with `.\.venv\Scripts\python.exe -m playwright install chromium`. In **Salesforce browser**, select **Open manual login**, complete Salesforce login and MFA, then select **Connect browser session**. Salesforce must allow the browser session to use the API. |

## Review a live plan

- Inspect the target, exact parameters and affected users or profiles. Select **Approve** to execute the displayed batch. Sensitive changes also require the confirmation checkbox. **Cancel** discards a pending plan.
- Each batch contains at most five operations. Login restrictions, org security settings and custom-object deletion have individual approval steps. **Next batch** requests a fresh plan for the remaining work.
- The app checks org identity again before execution. A failure or unverified read-back stops subsequent steps. Earlier writes can remain in place. Inspect Salesforce before retrying an unverified change.
- For the bundled membership example, include `Security POC` in the initial request to begin with a read-only inventory. Continue with **Next batch**. [Example prompts](POC_PROMPTS.md)

## Supported work and limits

| Area | Supported operations |
| --- | --- |
| Inventory | Describe objects and fields. List users, profiles, licenses and permission sets. Inspect permission sources, login settings and available Salesforce-computed access flags. |
| Metadata | Create custom objects and fields. Make supported same-type field updates, update Name metadata and adjust an existing Auto Number format. Deleting an unmanaged custom object requires sensitive approval and a record-count recheck. |
| Users and permissions | Create active or inactive users, update compatible profile assignments, clone profiles, configure supported grants, and assign or remove reviewed permission assignments. |
| Security settings | Inspect and configure allowlisted profile login hours, login IP ranges and selected org password and session settings. |

The application binds to loopback and keeps approvals in memory. User deactivation, field deletion, arbitrary Setup automation and automatic rollback are unsupported. Login, MFA and actual user access testing remain manual. A missing access result means the app could not verify that permission.

## Data and configuration

Live planning sends your instruction and selected org context to OpenAI. User and security tasks can include usernames, IDs, profile assignments and security configuration. Enter credentials only in the local configuration or the Salesforce login window. Git ignores local environment files, inspection reports, browser state, logs and demo screenshots.

The read-only inventory CLI uses a live Salesforce connection and writes sensitive org data to `local_reports/poc-inspection.json`. Run `.\.venv\Scripts\python.exe inspect_poc.py` for inventory, or add `--check-access` for access checks. It does not call OpenAI.

See [.env.example](.env.example) for model, API timeout, token, input-size and cost settings. The estimated dollar cap requires positive input and output prices for the selected model.

## Verify the installation

Run these commands from the project folder. The test suite uses API doubles and blocks external HTTP. The browser smoke test uses visible Chromium and a separate simulated app on port 7861.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe smoke_ui.py
```

A passing suite verifies local behavior and the simulated workflows. Acceptance of live metadata changes depends on the target org, privileges and Salesforce configuration.
