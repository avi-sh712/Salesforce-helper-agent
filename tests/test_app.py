"""
tests/test_app.py — Gradio UI construction tests.

Verifies that the Gradio interface builds without credentials or Salesforce access.
Does not start the actual server.
"""

import gradio as gr

from app import _format_messages, _format_plan, _sf_status, build_ui


class TestGradioUI:
    def test_build_ui_returns_blocks(self):
        demo = build_ui()
        assert isinstance(demo, gr.Blocks)

    def test_sf_status_no_credentials(self):
        status = _sf_status()
        assert isinstance(status, str)
        assert len(status) > 0

    def test_format_messages_empty(self):
        result = _format_messages([])
        assert result == ""

    def test_format_messages_list(self):
        result = _format_messages(["Hello", "World"])
        assert "Hello" in result
        assert "World" in result

    def test_format_plan_none(self):
        result = _format_plan(None)
        assert "No plan" in result

    def test_format_plan_with_plan(self):
        from agent import mock_plan
        from models import AgentTask

        task = AgentTask(user_instruction="Create a custom object called Test")
        plan = mock_plan(task)
        result = _format_plan(plan)
        assert isinstance(result, str)
        assert len(result) > 0

    def test_ui_builds_twice(self):
        """UI construction must be idempotent."""
        demo1 = build_ui()
        demo2 = build_ui()
        assert isinstance(demo1, gr.Blocks)
        assert isinstance(demo2, gr.Blocks)


def test_blocked_plan_never_claims_awaiting_approval():
    from app import _format_plan, _problem
    from models import ExecutionPlan, OperationType, SalesforceOperation

    plan = ExecutionPlan(
        task_id="x",
        summary="Long explanation " * 50,
        operations=[
            SalesforceOperation(
                operation_type=OperationType.UNSUPPORTED,
                target_resource="Object__c.Name",
                description="Auto Number Name field is unsupported",
            )
        ],
    )
    state = {"plan_dict": plan.model_dump(mode="json"), "error": plan.summary}
    message = _problem(state)
    assert len(message) < 200 and "Object__c.Name" in message
    rendered = _format_plan(plan, "unsupported", message)
    assert "Awaiting approval" not in rendered
    assert "<details>" in rendered
