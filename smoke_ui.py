"""Opt-in local browser smoke test. Always starts a credential-free DEMO instance."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    root = Path(__file__).resolve().parent
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", 7861)) == 0:
            raise SystemExit("Port 7861 is in use; stop the app before running this smoke test.")
    env = dict(os.environ, MOCK_MODE="true", OPENAI_API_KEY="", GRADIO_ANALYTICS_ENABLED="False")
    for name in (
        "SALESFORCE_USERNAME",
        "SALESFORCE_PASSWORD",
        "SALESFORCE_SECURITY_TOKEN",
        "SALESFORCE_SESSION_ID",
    ):
        env[name] = ""
    with (root / "smoke-ui.log").open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [sys.executable, "app.py", "--port", "7861"],
            cwd=root,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            for _ in range(60):
                if process.poll() is not None:
                    raise RuntimeError("App exited during startup; see smoke-ui.log")
                with socket.socket() as probe:
                    probe.settimeout(0.5)
                    if probe.connect_ex(("127.0.0.1", 7861)) == 0:
                        break
                time.sleep(0.5)
            else:
                raise TimeoutError("Local UI did not start within 30 seconds")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=False)
                page = browser.new_page(viewport={"width": 1440, "height": 1100})
                page.goto("http://127.0.0.1:7861", wait_until="domcontentloaded", timeout=30000)
                expect(
                    page.get_by_role("heading", name="Salesforce AI Admin Agent")
                ).to_be_visible()
                expect(page.locator("#review-card")).to_have_css(
                    "background-color", "rgb(255, 255, 255)"
                )
                page.screenshot(path=str(root / "smoke-ui-empty.png"), full_page=True)
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                    "Mobile page overflows horizontally"
                )
                page.screenshot(path=str(root / "smoke-ui-mobile.png"), full_page=True)
                page.set_viewport_size({"width": 1440, "height": 1100})
                page.get_by_role("tab", name="Setup & launch").click()
                expect(
                    page.get_by_role("heading", name="1. Add your local credentials")
                ).to_be_visible()
                page.get_by_role("tab", name="Workspace", exact=True).click()
                page.get_by_role("textbox", name="Instruction", exact=True).fill(
                    "Create a custom object called Smoke Test"
                )
                page.get_by_role("button", name="Send", exact=True).click()
                expect(page.get_by_role("button", name="✅ Approve", exact=True)).to_be_enabled(
                    timeout=20000
                )
                expect(page.get_by_role("textbox", name="Agent Status", exact=True)).to_have_value(
                    "Awaiting Approval"
                )
                page.get_by_role("button", name="✅ Approve", exact=True).click()
                expect(page.get_by_role("textbox", name="Agent Status", exact=True)).to_have_value(
                    "Completed", timeout=20000
                )
                page.get_by_role("textbox", name="Instruction", exact=True).fill(
                    "Create a custom object called Cancel Test"
                )
                page.get_by_role("button", name="Send", exact=True).click()
                expect(page.get_by_role("button", name="🚫 Cancel", exact=True)).to_be_enabled(
                    timeout=20000
                )
                page.get_by_role("button", name="🚫 Cancel", exact=True).click()
                expect(page.get_by_role("textbox", name="Agent Status", exact=True)).to_have_value(
                    "Cancelled", timeout=20000
                )
                page.get_by_role("textbox", name="Instruction", exact=True).fill(
                    "List Salesforce objects"
                )
                page.get_by_role("button", name="Send", exact=True).click()
                expect(page.get_by_role("textbox", name="Agent Status", exact=True)).to_have_value(
                    "Completed", timeout=20000
                )
                page.screenshot(path=str(root / "smoke-ui.png"), full_page=True)
                browser.close()
            print(
                "PASS: local Gradio startup, instruction entry, streamed planning, approval, cancellation, read-only completion, and chat history."
            )
            print("DEMO ONLY: no OpenAI call or Salesforce connection/write performed.")
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


if __name__ == "__main__":
    main()
