"""Local Gradio interface. Live writes always require review and approval."""

from __future__ import annotations

import argparse
import html
import json
import os
from functools import partial
from pathlib import Path

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")

import gradio as gr

from agent import resume_task_events, start_task_events, task_state
from browser_tools import browser_action
from config import get_settings, safe_error
from models import ExecutionPlan
from planner import normalize_user_history
from salesforce_tools import get_adapter


def _format_messages(messages):
    return "\n\n".join(messages) if messages else ""


def _short(text, limit=200):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def _details(title, text):
    return f"<details><summary>{html.escape(title)}</summary><pre>{html.escape(str(text))}</pre></details>"


def _problem(state):
    plan = state.get("plan_dict") or {}
    unsupported = [op for op in plan.get("operations", []) if op["operation_type"] == "unsupported"]
    if unsupported:
        targets = ", ".join(op["target_resource"] for op in unsupported)
        return f"Blocked: unsupported step for {_short(targets, 100)}. Remove or change that step and resend. Nothing was executed."
    return _short(
        state.get("error") or (state.get("report_dict") or {}).get("summary", "Task failed.")
    )


def _chat_summary(state):
    if state.get("error"):
        return _problem(state)
    report = state.get("report_dict")
    if report:
        return _short(report["summary"])
    if state.get("task_dict", {}).get("status") == "awaiting_approval":
        return "Plan ready. Review the steps, then approve or cancel."
    return _short((state.get("messages") or ["Planning…"])[-1])


def _format_plan(plan, status=None, problem=None):
    if plan is None:
        return "No plan generated yet."
    unsupported = any(op.operation_type.value == "unsupported" for op in plan.operations)
    blocked = unsupported or status in {"failed", "unsupported", "needs_input", "unverified"}
    lines = [
        f"**{problem or ('Unsupported operation in this plan.' if unsupported else 'Task stopped. See the operation error below.')}**"
        if blocked
        else f"**{len(plan.operations)} planned steps**"
    ]
    for i, op in enumerate(plan.operations, 1):
        lines.append(
            f"{i}. **{op.operation_type.value.replace('_', ' ').title()}** · `{op.target_resource}`"
        )
        lines.append(
            _details(
                "View parameters & details",
                op.description + "\n" + json.dumps(op.parameters, indent=2),
            )
        )
    if plan.questions:
        lines += ["**Needed:**", *[f"- {_short(q)}" for q in plan.questions]]
    if any(op.operation_type.value == "delete_object" for op in plan.operations):
        lines.append(
            "**Destructive change:** deletes the named custom object, its fields and records. Recovery is not guaranteed. Review the inspected record count before confirming."
        )
    if plan.remaining_tasks:
        lines.append(_details("Pending work / limitations", "\n".join(plan.remaining_tasks)))
    if plan.requires_confirmation and not blocked:
        lines.append(
            "**Sensitive change:** review the access/login risk and check the confirmation box."
        )
    if not blocked and status == "awaiting_approval":
        lines.append("Awaiting approval. No writes have run.")
    return "\n\n".join(lines)


def _sf_status():
    settings = get_settings()
    if settings.mock_mode:
        return "DEMO mode — simulated results only; no Salesforce changes."
    if settings.has_salesforce_credentials():
        return "Credentials configured. Click Check connection to verify."
    return "Not connected. Configure .env or log in manually using the browser buttons."


def check_connection():
    try:
        info = get_adapter(mock=get_settings().mock_mode).get_org_info()
        return f"{'DEMO' if info['is_mock'] else 'Connected and verified'}: {info['org_name']}"
    except Exception as exc:
        return "Connection failed: " + safe_error(exc)


def _format_results(report, use_mock=False):
    if not report:
        return "No results yet."
    lines = [f"**{report['status'].replace('_', ' ').title()}: {_short(report['summary'])}**"]
    if use_mock:
        lines.append("**DEMO — no real Salesforce changes were made.**")
    for result in report.get("results", []):
        label = (
            "Verified"
            if result["success"] and result["verified"]
            else result.get("outcome", "failed").title()
        )
        if use_mock:
            label = "Simulated"
        elif result.get("outcome") == "already_configured":
            label = "ALREADY CONFIGURED"
        lines.append(f"**{label}** — {result['message']}")
        if result.get("error"):
            lines.append(_short(result["error"]))
            lines.append(_details("Full error", result["error"]))
        if result.get("data"):
            records = result["data"].get("records")
            if isinstance(records, dict):
                checks = records.get("checks", [])
                for check in checks:
                    if check.get("status") != "VERIFIED":
                        lines.append(
                            f"**{check.get('status')}** — {_short(check.get('task', ''))}: {_short(check.get('error', ''))}"
                        )
            lines.append(
                _details("Salesforce response", json.dumps(result["data"], indent=2, default=str))
            )
    if report.get("remaining_tasks"):
        lines.append(
            "**More work remains.** Send **Continue** to inspect again and prepare the next batch. Each write batch needs approval."
        )
        lines.append(_details("Remaining work", "\n".join(report["remaining_tasks"])))
    if report.get("prior_batches"):
        lines.append(
            _details(
                "Previous batch results",
                "\n".join(
                    f"{r.get('outcome', 'unverified').upper()} — {r.get('operation')} {r.get('target')}"
                    for r in report["prior_batches"]
                ),
            )
        )
    if report.get("usage"):
        usage = report["usage"]
        lines.append(
            f"Tokens: {usage.get('prompt_tokens', 0)} input / {usage.get('completion_tokens', 0)} output. "
            f"Estimated cost: {usage.get('estimated_cost_usd') if usage.get('estimated_cost_usd') is not None else 'unavailable — configure token rates'} USD."
        )
    return "\n\n".join(lines)


def _state_output(state, history, tid, status_override=None):
    plan = ExecutionPlan.model_validate(state["plan_dict"]) if state.get("plan_dict") else None
    status = status_override or state.get("task_dict", {}).get("status", "planning")
    pending = status == "awaiting_approval" and not state.get("report_dict")
    return (
        history,
        "",
        status.replace("_", " ").title(),
        _format_plan(
            plan,
            state.get("task_dict", {}).get("status"),
            _problem(state)
            if state.get("error")
            or state.get("task_dict", {}).get("status")
            in {"failed", "unverified", "unsupported", "needs_input"}
            else None,
        ),
        _format_results(state.get("report_dict"), state.get("use_mock", False)),
        tid,
        gr.update(interactive=pending),
        gr.update(interactive=pending),
        gr.update(value=False, visible=bool(plan and plan.requires_confirmation)),
        f"{'DEMO' if state.get('use_mock') else 'Connected'}: {state['org_info']['org_name']}"
        if state.get("org_info")
        else _sf_status(),
    )


def on_send(user_input, chat_history, previous_tid=None):
    history = list(chat_history or [])
    if not user_input.strip():
        yield _state_output({}, history, previous_tid, "No instruction provided")
        return
    # A new instruction replaces a pending plan only by explicitly cancelling it first.
    previous_questions = []
    objective, progress = None, []
    if previous_tid:
        old = task_state(previous_tid)
        if (
            old
            and not old.get("report_dict")
            and user_input.strip().lower() in {"continue", "next", "next stage", "next batch"}
        ):
            history.append(
                {
                    "role": "assistant",
                    "content": "Review and approve or cancel the current batch first.",
                }
            )
            yield _state_output(old, history, previous_tid)
            return
        previous_questions = (old.get("plan_dict") or {}).get("questions", []) if old else []
        followup = (
            user_input.strip().lower() in {"continue", "next", "next stage", "next batch"}
            or previous_questions
        )
        if old and followup:
            objective = old.get("objective") or old.get("task_dict", {}).get("user_instruction", "")
            if user_input.strip().lower() not in {"continue", "next", "next stage", "next batch"}:
                if user_input.strip() not in objective:
                    objective += "\nUser update: " + user_input.strip()
            progress = list(old.get("progress", []))
            previous_ops = (old.get("plan_dict") or {}).get("operations", [])
            for op, result in zip(previous_ops, old.get("result_dicts", [])):
                progress.append(
                    {
                        "operation": op["operation_type"],
                        "target": op["target_resource"],
                        "outcome": result.get("outcome"),
                        "error": result.get("error"),
                    }
                )
        if old and not old.get("report_dict"):
            for _ in resume_task_events(previous_tid, "cancelled"):
                pass
    # Only conversational user text is sent back to the planner, not API result records.
    context = normalize_user_history(history)
    history += [
        {"role": "user", "content": user_input},
        {"role": "assistant", "content": "Planning…"},
    ]
    state, tid = {}, None
    yield _state_output(state, history, tid, "Planning")
    try:
        for event in start_task_events(
            user_input.strip(),
            history=context,
            previous_questions=previous_questions,
            objective=objective,
            progress=progress,
        ):
            tid = event["thread_id"]
            if "state" in event:
                state = event["state"]
                reply = _chat_summary(state)
                history = history[:-1] + [{"role": "assistant", "content": reply}]
                yield _state_output(state, history, tid)
            elif "progress" in event:
                yield _state_output(
                    state,
                    history,
                    tid,
                    event["progress"]["status"] + ": " + event["progress"]["message"],
                )
    except Exception as exc:
        history = history[:-1] + [{"role": "assistant", "content": safe_error(exc)}]
        yield _state_output(state, history, tid, "Failed")


def _decision(history, tid, decision, confirmed=False):
    history = list(history or [])
    if not tid:
        yield history, "No active task", "No results yet.", gr.update(), gr.update()
        return
    yield (
        history,
        "Executing" if decision == "approved" else "Cancelling",
        "Processing…",
        gr.update(interactive=False),
        gr.update(interactive=False),
    )
    try:
        for event in resume_task_events(tid, decision, confirmed):
            if "progress" in event:
                yield (
                    history,
                    event["progress"]["status"] + ": " + event["progress"]["message"],
                    gr.update(),
                    gr.update(),
                    gr.update(),
                )
            elif "state" in event:
                state = event["state"]
                yield (
                    history,
                    state["task_dict"]["status"].replace("_", " ").title(),
                    _format_results(state.get("report_dict"), state["use_mock"]),
                    gr.update(),
                    gr.update(),
                )
        state = task_state(tid)
        history += [{"role": "assistant", "content": _chat_summary(state)}]
        yield (
            history,
            state["task_dict"]["status"].replace("_", " ").title(),
            _format_results(state.get("report_dict"), state["use_mock"]),
            gr.update(interactive=False),
            gr.update(interactive=False),
        )
    except Exception as exc:
        yield (
            history,
            "Failed: " + safe_error(exc),
            "Review the pending plan and confirmation.",
            gr.update(interactive=True),
            gr.update(interactive=True),
        )


def on_approve(chat_history, thread_id, confirmed=False):
    yield from _decision(chat_history, thread_id, "approved", confirmed)


def on_continue(chat_history, thread_id):
    if not thread_id:
        yield _state_output(
            {}, list(chat_history or []), None, "Submit your POC instructions first"
        )
        return
    yield from on_send("Continue", chat_history, thread_id)


def on_cancel(chat_history, thread_id):
    yield from _decision(chat_history, thread_id, "cancelled")


def on_clear(thread_id_state):
    if (
        thread_id_state
        and task_state(thread_id_state)
        and not task_state(thread_id_state).get("report_dict")
    ):
        for _ in resume_task_events(thread_id_state, "cancelled"):
            pass
    return (
        [],
        "",
        "Idle",
        "No plan.",
        "No results yet.",
        None,
        gr.update(interactive=False),
        gr.update(interactive=False),
        gr.update(value=False, visible=False),
    )


# Keep the existing callbacks and chat/plan/results layout; styling is local CSS.
APP_ROOT = Path(__file__).resolve().parent
UI_CSS = (APP_ROOT / "ui.css").read_text(encoding="utf-8")


def app_theme():
    return gr.themes.Soft(
        primary_hue="blue",
        secondary_hue="cyan",
        neutral_hue="slate",
        font=["Segoe UI", "Arial", "sans-serif"],
        font_mono=["Cascadia Code", "Consolas", "monospace"],
    ).set(
        body_background_fill="#f3f6fa",
        body_background_fill_dark="#0c1424",
        block_background_fill="#ffffff",
        block_background_fill_dark="#152033",
        block_border_width="1px",
        block_radius="14px",
        button_primary_background_fill="#1565d8",
        button_primary_text_color="#ffffff",
    )


def _openai_status():
    settings = get_settings()
    if settings.mock_mode:
        return "Demo mode · no API calls"
    if not settings.has_openai_credentials():
        return "Setup needed · add OPENAI_API_KEY"
    if not settings.openai_model:
        return "Setup needed · choose OPENAI_MODEL"
    return f"Configured · {settings.openai_model} (not tested)"


def on_browser(action):
    prompts = {
        "launch": "Opening visible Chromium…",
        "show": "Showing your Chromium window…",
        "connect": "Checking the manually signed-in browser session…",
        "setup": "Looking for a visible Salesforce Setup link…",
        "close": "Closing Chromium…",
    }
    yield prompts[action], gr.update()
    result = browser_action(action)
    connection = gr.update()
    if action == "connect" and result.startswith("Connected"):
        connection = result
    elif action == "close" and result.startswith("Browser closed"):
        connection = _sf_status()
    yield result, connection


def _setup_guide():
    return rf"""
### 1. Add your local credentials

Open **`{APP_ROOT / ".env"}`** in Antigravity's file explorer.
If it is missing, copy `.env.example` to `.env` in the same folder.
Fill in these values **in the file**, then save:

```dotenv
SALESFORCE_USERNAME=your-salesforce-username
SALESFORCE_PASSWORD=your-salesforce-password
SALESFORCE_SECURITY_TOKEN=your-salesforce-security-token
SALESFORCE_DOMAIN=login
OPENAI_API_KEY=your-openai-api-key
OPENAI_MODEL=your-chosen-structured-output-model
MOCK_MODE=false
HEADLESS=false
```

Use `login` for Developer Edition or `test` for a sandbox. Keep `.env.example`
as a blank template. Credentials belong only in `.env`, never in chat or source code.
The `.env` file is ignored by Git. Changes take effect after restarting the app.

### 2. Start from Antigravity

Open this project folder, then use its terminal with **PowerShell**:

```powershell
Set-Location '{APP_ROOT}'
.\start.bat
```

The launcher uses the existing Python virtual environment and opens the app in your
browser. Keep the terminal running. To stop, press **Ctrl+C**; if Windows asks to
terminate the batch job, choose **Y**. Run `start.bat` again after editing `.env`.

If an existing copy runs in the background, restart it after saving credentials:

```powershell
.\stop.bat
.\start.bat
```

The stop command only stops this project's server on port 7860. Pending plans are
cleared when the app stops.

You can also run the app directly:

```powershell
.\.venv\Scripts\python.exe app.py
```

Open **http://127.0.0.1:7860**. Opening the folder in Antigravity does not start the server.
If port 7860 is already in use, use the existing app or stop its terminal before restarting.

### 3. Connect and run your first task

Click **Check connection**, then try **List all users and their assigned profiles**.
Review the proposed parameters before approving a write. Sensitive changes require
the separate confirmation checkbox. Read-only requests run without approval.

### Browser login when needed

Expand **Salesforce browser**, click **Open manual login**, and complete login/MFA
in the visible Chromium window. Then click **Connect browser session**.
**Show browser** brings the existing tab forward without resetting your login.
API operations do not open Chromium; their progress appears in this workspace.
Browser sessions must be API-enabled; manual login cannot bypass org restrictions.

### First-time installation only

If the virtual environment or Chromium is missing, run:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```
"""


def build_ui() -> gr.Blocks:
    mode = "DEMO · SIMULATED" if get_settings().mock_mode else "LIVE API MODE"
    with gr.Blocks(title="Salesforce AI Admin Agent", elem_id="admin-shell") as demo:
        gr.HTML(f"""<header class="workspace-hero">
          <div><div class="eyebrow">YOUR LOCAL ADMIN WORKSPACE</div>
          <h1>Salesforce AI Admin Agent</h1>
          <p>Describe a task. Review the plan. Verify the change.</p></div>
          <div class="hero-meta"><span class="mode-pill">{mode}</span>
          <span class="local-note">127.0.0.1 · Private to this computer</span></div>
        </header>""")
        with gr.Row(elem_id="connection-strip"):
            sf_status = gr.Textbox(
                label="Salesforce Connection",
                value=_sf_status(),
                interactive=False,
                scale=3,
                lines=2,
            )
            gr.Textbox(
                label="OpenAI configuration",
                value=_openai_status(),
                interactive=False,
                scale=2,
                lines=2,
            )
            agent_status = gr.Textbox(
                label="Agent Status",
                value="Idle",
                interactive=False,
                scale=2,
                lines=2,
                elem_id="agent-status",
            )
        with gr.Tabs():
            with gr.Tab("Workspace", id="workspace"):
                with gr.Row(elem_id="workspace-toolbar"):
                    gr.Markdown(
                        "**Your org, under your control.** Every write waits for your approval.",
                        scale=4,
                    )
                    connection_btn = gr.Button("Check connection", scale=0, min_width=180)
                with gr.Accordion(
                    "Salesforce browser · visible Chromium",
                    open=False,
                    visible=not get_settings().mock_mode,
                    elem_id="browser-panel",
                ):
                    gr.Markdown(
                        "**1. Open browser → 2. Complete login & MFA → 3. Connect session**  \n"
                        "Chromium opens in a separate visible window. API tasks run here without opening a browser."
                    )
                    with gr.Row():
                        login_btn = gr.Button("Open manual login", variant="primary")
                        show_browser_btn = gr.Button("Show browser")
                        connect_browser_btn = gr.Button("Connect browser session")
                    with gr.Row():
                        setup_btn = gr.Button("Open observed Setup link", size="sm")
                        close_browser_btn = gr.Button("Close login browser", size="sm")
                    browser_status = gr.Textbox(
                        label="Browser activity",
                        value="No browser opened from this workspace yet.",
                        interactive=False,
                        lines=2,
                    )
                with gr.Row(equal_height=False, elem_id="work-area"):
                    with gr.Column(scale=6, min_width=340, elem_classes="workspace-card"):
                        gr.Markdown(
                            "### 01 · Describe your task\nUse plain English. Include the target object and any required values."
                        )
                        chatbot = gr.Chatbot(
                            label="Conversation",
                            height=300,
                            show_label=False,
                            buttons=["copy"],
                            layout="bubble",
                            elem_id="conversation",
                            placeholder="**What would you like to do in Salesforce?**<br>Inspect users, create objects and fields, or configure permissions.<br>Your proposed changes appear in the review panel.",
                        )
                        user_input = gr.Textbox(
                            placeholder="Create a Membership Transaction object with an Amount currency field…",
                            label="Instruction",
                            lines=3,
                            max_lines=6,
                        )
                        with gr.Row():
                            send_btn = gr.Button("Send", variant="primary", scale=3)
                            continue_btn = gr.Button("Next batch", scale=1)
                            clear_btn = gr.Button("Clear Chat", scale=1)
                        gr.Examples(
                            examples=[
                                ["List all users and their assigned profiles."],
                                ["Create a custom object called Membership Transaction."],
                                [
                                    "Create a Finance permission set with read-only access to Account."
                                ],
                            ],
                            inputs=user_input,
                            label="Try an instruction",
                            examples_per_page=3,
                        )
                    with gr.Column(
                        scale=4, min_width=320, elem_classes="workspace-card", elem_id="review-card"
                    ):
                        gr.Markdown(
                            "### 02 · Review & approve\nCheck the targets, parameters, and risk before execution."
                        )
                        plan_panel = gr.Markdown(
                            value="**No plan yet.**\n\nSend an instruction to see the proposed steps here.",
                            label="Proposed Execution Plan",
                            elem_id="plan-content",
                        )
                        sensitive_confirmation = gr.Checkbox(
                            label="I reviewed the exact sensitive changes and accept the access/login risk.",
                            value=False,
                            visible=False,
                        )
                        with gr.Row():
                            approve_btn = gr.Button(
                                "✅ Approve", variant="primary", interactive=False
                            )
                            cancel_btn = gr.Button("🚫 Cancel", variant="stop", interactive=False)
                        gr.Markdown(
                            "Approval applies only to the displayed plan. Cancel stops a pending plan before it runs.",
                            elem_classes="quiet-note",
                        )
                with gr.Column(elem_classes="workspace-card", elem_id="results-card"):
                    gr.Markdown("### 03 · Results & verification")
                    result_panel = gr.Markdown(
                        value="Your operation results and Salesforce verification will appear here.",
                        label="Task Results",
                        elem_id="result-content",
                    )
            with gr.Tab("Setup & launch", id="setup"):
                with gr.Column(elem_classes="workspace-card", elem_id="setup-guide"):
                    gr.Markdown(_setup_guide())
        gr.HTML(
            '<div class="workspace-footer">LOCAL WORKSPACE <span>Human approval · API verification · Visible browser</span></div>'
        )
        thread_id_state = gr.State(value=None)
        common = {"concurrency_id": "agent", "concurrency_limit": 1}
        send_outputs = [
            chatbot,
            user_input,
            agent_status,
            plan_panel,
            result_panel,
            thread_id_state,
            approve_btn,
            cancel_btn,
            sensitive_confirmation,
            sf_status,
        ]
        send_btn.click(on_send, [user_input, chatbot, thread_id_state], send_outputs, **common)
        user_input.submit(on_send, [user_input, chatbot, thread_id_state], send_outputs, **common)
        continue_btn.click(on_continue, [chatbot, thread_id_state], send_outputs, **common)
        approve_btn.click(
            on_approve,
            [chatbot, thread_id_state, sensitive_confirmation],
            [chatbot, agent_status, result_panel, approve_btn, cancel_btn],
            **common,
        )
        cancel_btn.click(
            on_cancel,
            [chatbot, thread_id_state],
            [chatbot, agent_status, result_panel, approve_btn, cancel_btn],
            **common,
        )
        clear_btn.click(
            on_clear,
            [thread_id_state],
            [
                chatbot,
                user_input,
                agent_status,
                plan_panel,
                result_panel,
                thread_id_state,
                approve_btn,
                cancel_btn,
                sensitive_confirmation,
            ],
            **common,
        )
        connection_btn.click(check_connection, outputs=sf_status, **common)
        for button, action in [
            (login_btn, "launch"),
            (show_browser_btn, "show"),
            (connect_browser_btn, "connect"),
            (setup_btn, "setup"),
            (close_browser_btn, "close"),
        ]:
            button.click(partial(on_browser, action), outputs=[browser_status, sf_status], **common)
    return demo.queue(default_concurrency_limit=1, max_size=20)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Start the local Salesforce admin workspace")
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--port", type=int, default=7860)
    args = parser.parse_args()
    build_ui().launch(
        server_name="127.0.0.1",
        server_port=args.port,
        show_error=False,
        share=False,
        theme=app_theme(),
        css=UI_CSS,
        footer_links=[],
        inbrowser=args.open_browser,
    )
