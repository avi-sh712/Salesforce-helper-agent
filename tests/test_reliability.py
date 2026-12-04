"""Validation, LLM isolation, workflow approval, and browser error regression tests."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import agent
import planner
from config import Settings, validate_instance_url
from models import AgentTask, ExecutionPlan, OperationResult, TaskStatus
from models import OperationType as OT
from operations import FieldParameters, ObjectPermissions, validate_operation, validate_plan
from tests.test_salesforce_tools import object_op, operation


@pytest.mark.parametrize("name", ["Bad Name__c", "Bad___c", "Account", "X__c;delete", "_Bad__c"])
def test_reject_invalid_api_names(name):
    with pytest.raises(ValueError):
        validate_operation(operation(OT.CREATE_OBJECT, name, label="Test", pluralLabel="Tests"))


@pytest.mark.parametrize(
    "params",
    [
        {"label": "X", "type": "Picklist", "values": []},
        {"label": "X", "type": "Picklist", "values": ["a", "a"]},
        {"label": "X", "type": "Currency", "precision": 2, "scale": 3},
        {"label": "X", "type": "Date", "length": 100},
        {"label": "X", "type": "Lookup"},
        {"label": "X", "type": "Checkbox", "defaultValue": "false"},
        {"label": "X", "type": "Text", "length": 256},
    ],
)
def test_invalid_fields_rejected(params):
    with pytest.raises(ValueError):
        FieldParameters(**params)


def test_unknown_parameters_cannot_reach_api():
    with pytest.raises(ValueError):
        validate_operation(
            operation(OT.CREATE_OBJECT, "X__c", label="X", pluralLabel="Xs", shell="rm")
        )


def test_all_writes_require_approval_even_if_llm_marks_low_risk():
    plan = validate_plan(
        ExecutionPlan(task_id="x", operations=[object_op()], requires_approval=False)
    )
    assert plan.requires_approval
    op = operation(
        OT.CONFIGURE_OBJECT_PERMISSIONS, "Finance", object="Account", PermissionsRead=True
    )
    assert validate_plan(ExecutionPlan(task_id="x", operations=[op])).requires_confirmation


def test_permission_dependencies():
    with pytest.raises(ValueError):
        ObjectPermissions(object="Account", PermissionsRead=False, PermissionsEdit=True)


def test_duplicate_creations_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        validate_plan(ExecutionPlan(task_id="x", operations=[object_op(), object_op()]))


@pytest.fixture
def live_graph(monkeypatch):
    adapter = Mock()
    adapter.get_org_info.return_value = {
        "org_id": "00D1",
        "org_name": "Test double",
        "is_mock": False,
    }
    adapter.list_objects.return_value = ["Account"]
    adapter.list_profiles.return_value = []
    adapter.list_permission_sets.return_value = []
    adapter.execute_operation.side_effect = lambda op: OperationResult(
        operation_type=op.operation_type, success=True, verified=True, is_mock=False
    )
    monkeypatch.setattr(agent, "get_adapter", lambda mock=False: adapter)
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(
            task_id=task.task_id, operations=[object_op()]
        ),
    )
    return adapter


def test_real_write_pauses_and_repeated_approval_never_reexecutes(live_graph):
    tid, _, plan = agent.start_task("Create Membership", use_mock=False)
    assert plan.requires_approval
    assert agent.task_state(tid)["task_dict"]["status"] == TaskStatus.AWAITING_APPROVAL
    live_graph.execute_operation.assert_not_called()
    _, report = agent.resume_task(tid, "approved")
    assert report.status == TaskStatus.COMPLETED and not report.is_mock
    agent.resume_task(tid, "approved")
    live_graph.execute_operation.assert_called_once()


def test_cancellation_never_writes(live_graph):
    tid, _, _ = agent.start_task("Create Membership", use_mock=False)
    _, report = agent.resume_task(tid, "cancelled")
    assert report.status == TaskStatus.CANCELLED
    live_graph.execute_operation.assert_not_called()


def test_failure_stops_dependent_operations(live_graph, monkeypatch):
    ops = [object_op(), operation(OT.CREATE_FIELD, "Membership__c.X__c", label="X", type="Text")]
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(task_id=task.task_id, operations=ops),
    )
    live_graph.execute_operation.side_effect = lambda op: OperationResult(
        operation_type=op.operation_type, success=False, error="API failed", outcome="failed"
    )
    tid, _, _ = agent.start_task("Create object and field", use_mock=False)
    _, report = agent.resume_task(tid, "approved")
    assert report.status == TaskStatus.FAILED
    live_graph.execute_operation.assert_called_once()


def test_unverified_is_never_completed(live_graph):
    live_graph.execute_operation.side_effect = lambda op: OperationResult(
        operation_type=op.operation_type, success=False, outcome="unverified"
    )
    tid, _, _ = agent.start_task("Create object", use_mock=False)
    _, report = agent.resume_task(tid, "approved")
    assert report.status == TaskStatus.UNVERIFIED


def test_sensitive_confirmation_required_and_plan_remains_pending(live_graph, monkeypatch):
    op = operation(
        OT.CONFIGURE_OBJECT_PERMISSIONS, "Finance", object="Account", PermissionsRead=True
    )
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(task_id=task.task_id, operations=[op]),
    )
    tid, _, _ = agent.start_task("Grant read", use_mock=False)
    with pytest.raises(ValueError, match="confirmation"):
        agent.resume_task(tid, "approved")
    live_graph.execute_operation.assert_not_called()
    _, report = agent.resume_task(tid, "approved", confirmed_sensitive=True)
    assert report.status == TaskStatus.COMPLETED


def test_org_switch_blocks_approved_write(live_graph):
    tid, _, _ = agent.start_task("Create object", use_mock=False)
    live_graph.get_org_info.return_value = {"org_id": "OTHER", "org_name": "Other"}
    _, report = agent.resume_task(tid, "approved")
    assert report.status == TaskStatus.FAILED
    assert "org changed" in report.summary
    live_graph.execute_operation.assert_not_called()


def test_questions_stop_before_approval(live_graph, monkeypatch):
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(
            task_id=task.task_id, questions=["Which object?"]
        ),
    )
    tid, _, _ = agent.start_task("Add amount field", use_mock=False)
    assert agent.task_state(tid)["report_dict"]["status"] == TaskStatus.NEEDS_INPUT
    live_graph.execute_operation.assert_not_called()


def test_missing_credentials_never_falls_back_to_mock():
    tid, messages, plan = agent.start_task("Create a custom object called Test", use_mock=False)
    state = agent.task_state(tid)
    assert state["report_dict"]["status"] == TaskStatus.FAILED
    assert plan is None and not state["result_dicts"]


def fake_openai(monkeypatch, output):
    settings = Settings(openai_api_key="test-key", openai_model="user-selected-model")
    monkeypatch.setattr(planner, "get_settings", lambda: settings)
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(parsed=output, refusal=None))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=40),
    )
    client.chat.completions.parse.return_value = response
    factory = Mock(return_value=client)
    monkeypatch.setattr(planner, "OpenAI", factory)
    return client, factory, settings


def test_planner_structured_output_and_single_call(monkeypatch):
    output = planner.PlannerOutput(
        summary="Create Membership",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.CREATE_OBJECT,
                target_resource="Membership__c",
                parameters_json=json.dumps({"label": "Membership", "pluralLabel": "Memberships"}),
                description="Create object",
            )
        ],
    )
    client, factory, _ = fake_openai(monkeypatch, output)
    plan = planner.llm_plan(
        AgentTask(user_instruction="Create Membership"), {"objects": ["Account"]}
    )
    assert plan.operations[0].target_resource == "Membership__c"
    assert plan.usage["prompt_tokens"] == 100
    assert plan.usage["estimated_cost_usd"] is None
    client.chat.completions.parse.assert_called_once()
    assert client.chat.completions.parse.call_args.kwargs["model"] == "user-selected-model"
    assert factory.call_args.kwargs["max_retries"] == 0


def test_bad_json_does_not_fall_back_to_mock(monkeypatch):
    output = planner.PlannerOutput(
        summary="Bad",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.CREATE_OBJECT,
                target_resource="X__c",
                parameters_json="not-json",
                description="Bad",
            )
        ],
    )
    fake_openai(monkeypatch, output)
    with pytest.raises(ValueError, match="no operations executed"):
        planner.llm_plan(AgentTask(user_instruction="Create object"), {})


def test_invented_user_values_become_questions(monkeypatch):
    output = planner.PlannerOutput(
        summary="User",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.CREATE_USER,
                target_resource="invented@example.com",
                parameters_json=json.dumps(
                    {"Username": "invented@example.com", "ProfileId": "00e000000000001"}
                ),
                description="User",
            )
        ],
    )
    fake_openai(monkeypatch, output)
    plan = planner.llm_plan(AgentTask(user_instruction="Create a user"), {"profiles": []})
    assert len(plan.questions) == 2
    assert not validate_plan(plan).operations


def test_cost_guard_blocks_request_before_charge(monkeypatch):
    client, _, settings = fake_openai(monkeypatch, None)
    settings.input_cost_per_million = 100
    settings.output_cost_per_million = 100
    settings.max_task_cost_usd = 0.001
    with pytest.raises(ValueError, match="cost"):
        planner.llm_plan(AgentTask(user_instruction="List objects"), {})
    client.chat.completions.parse.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://example.salesforce.com",
        "https://salesforce.com.attacker.net",
        "https://user:password@a.salesforce.com",
        "https://a.salesforce.com/path",
    ],
)
def test_session_origin_restricted(url):
    with pytest.raises(ValueError):
        validate_instance_url(url)


def test_browser_unlaunched_fails_cleanly():
    from browser_tools import BrowserManager

    manager = BrowserManager()
    with pytest.raises(RuntimeError, match="not launched"):
        manager.session_adapter()


def test_browser_missing_session_never_connects(monkeypatch):
    from browser_tools import BrowserManager

    manager = BrowserManager()
    manager._page = SimpleNamespace(url="https://example.my.salesforce.com/lightning/page/home")
    manager._context = Mock()
    manager._context.cookies.return_value = []
    with pytest.raises(ValueError, match="manual login"):
        manager.session_adapter()


def test_browser_failure_cleans_resources(monkeypatch):
    import browser_tools

    playwright = Mock()
    playwright.chromium.launch.side_effect = RuntimeError("Browser executable missing")
    start = Mock()
    start.start.return_value = playwright
    monkeypatch.setattr(browser_tools, "sync_playwright", lambda: start)
    manager = browser_tools.BrowserManager()
    with pytest.raises(RuntimeError, match="missing"):
        manager.launch()
    assert manager._playwright is None
    playwright.stop.assert_called_once()


def test_planner_drops_unapproved_context_keys(monkeypatch):
    output = planner.PlannerOutput(summary="List", questions=[], operations=[])
    client, _, _ = fake_openai(monkeypatch, output)
    planner.llm_plan(
        AgentTask(user_instruction="List objects"),
        {"password": "not-for-llm", "profiles": [{"Id": "x", "Name": "P", "sessionId": "secret"}]},
    )
    sent = str(client.chat.completions.parse.call_args.kwargs["messages"])
    assert "not-for-llm" not in sent and "sessionId" not in sent


def test_pasted_configured_secret_blocks_llm(monkeypatch):
    client, _, settings = fake_openai(monkeypatch, None)
    settings.salesforce_password = "do-not-send-password"
    with pytest.raises(ValueError, match="Remove credentials"):
        planner.llm_plan(AgentTask(user_instruction="My password is do-not-send-password"), {})
    client.chat.completions.parse.assert_not_called()


def test_stream_contains_execution_progress(live_graph):
    tid, _, _ = agent.start_task("Create Membership", use_mock=False)
    events = list(agent.resume_task_events(tid, "approved"))
    statuses = [event["progress"]["status"] for event in events if "progress" in event]
    assert "Executing" in statuses and "Verifying" in statuses


def test_read_only_completes_without_write_approval(live_graph, monkeypatch):
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(
            task_id=task.task_id, operations=[operation(OT.LIST_USERS, "ALL")]
        ),
    )
    tid, _, plan = agent.start_task("List users", use_mock=False)
    assert not plan.requires_approval
    assert agent.task_state(tid)["report_dict"]["status"] == TaskStatus.COMPLETED


def test_bad_plan_never_reaches_executor(live_graph, monkeypatch):
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(
            task_id=task.task_id, operations=[operation(OT.CREATE_OBJECT, "Bad Name")]
        ),
    )
    tid, _, _ = agent.start_task("Create object", use_mock=False)
    assert agent.task_state(tid)["report_dict"]["status"] == TaskStatus.FAILED
    live_graph.execute_operation.assert_not_called()


def test_checkpoints_contain_only_json_primitives(live_graph):
    tid, _, _ = agent.start_task("Create Membership", use_mock=False)
    state = agent.task_state(tid)

    def check(value):
        if type(value) is dict:
            for key, item in value.items():
                assert type(key) is str
                if key == "__interrupt__":
                    # LangGraph may include its own runtime envelope in snapshots.
                    for pending in item:
                        check(pending.value)
                else:
                    check(item)
        elif type(value) is list:
            for item in value:
                check(item)
        else:
            assert type(value) in (str, int, float, bool, type(None)), type(value)

    check(state)


def test_chromium_launch_is_visible_even_with_legacy_headless_env(monkeypatch):
    import browser_tools

    monkeypatch.setenv("HEADLESS", "true")
    playwright = Mock()
    start = Mock()
    start.start.return_value = playwright
    monkeypatch.setattr(browser_tools, "sync_playwright", lambda: start)
    manager = browser_tools.BrowserManager()
    manager.launch()
    assert playwright.chromium.launch.call_args.kwargs["headless"] is False
    manager.page.bring_to_front.assert_called_once()
    manager.close()


def test_explicit_hidden_browser_request_rejected():
    from browser_tools import BrowserManager

    with pytest.raises(ValueError, match="Hidden Chromium is disabled"):
        BrowserManager(headless=True)


def test_reopening_active_browser_preserves_current_login(monkeypatch):
    import browser_tools

    manager = Mock()
    manager.is_open.return_value = True
    monkeypatch.setattr(browser_tools, "_manual_browser", manager)
    result = browser_tools._browser_action("launch")
    manager.show.assert_called_once()
    manager.open_salesforce_login.assert_not_called()
    assert "preserved" in result


def test_show_closed_browser_has_recovery_instruction():
    from browser_tools import BrowserManager

    with pytest.raises(RuntimeError, match="Open manual login"):
        BrowserManager().show()


def test_planner_accepts_actual_gradio_chatbot_roundtrip(monkeypatch):
    import gradio as gr

    chat = gr.Chatbot()
    history = chat.preprocess(
        chat.postprocess(
            [
                {"role": "user", "content": "Create Membership"},
                {"role": "assistant", "content": "Which fields?"},
            ]
        )
    )
    assert isinstance(history[0]["content"], list)
    output = planner.PlannerOutput(
        summary="Create Membership",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.CREATE_OBJECT,
                target_resource="Membership__c",
                parameters_json='{"label":"Membership","pluralLabel":"Memberships"}',
                description="Create object",
            )
        ],
    )
    client, _, _ = fake_openai(monkeypatch, output)
    plan = planner.llm_plan(AgentTask(user_instruction="Add four fields"), {}, history)
    assert len(plan.operations) == 1
    payload = json.loads(client.chat.completions.parse.call_args.kwargs["messages"][1]["content"])
    assert payload["history"] == [{"role": "user", "content": "Create Membership"}]


def test_history_text_extraction_ignores_files_and_assistant_content():
    history = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "First"},
                {"type": "file", "file": {"path": "private"}},
                {"type": "text", "text": "Second"},
            ],
        },
        {"role": "assistant", "content": "Not user-supplied"},
        {"role": "user", "content": "Plain text"},
    ]
    assert planner.normalize_user_history(history) == [
        {"role": "user", "content": "First\nSecond"},
        {"role": "user", "content": "Plain text"},
    ]


def test_auto_number_object_plan_reaches_approval(live_graph, monkeypatch):
    op = operation(
        OT.CREATE_OBJECT,
        "Transaction__c",
        label="Transaction",
        pluralLabel="Transactions",
        nameField={
            "label": "Transaction Name",
            "type": "AutoNumber",
            "displayFormat": "MT-{0000}",
            "startingNumber": 1,
        },
    )
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(task_id=task.task_id, operations=[op]),
    )
    tid, _, plan = agent.start_task("Create Transaction with an auto number Name", use_mock=False)
    from app import _state_output

    state = agent.task_state(tid)
    assert state["task_dict"]["status"] == "awaiting_approval"
    assert _state_output(state, [], tid)[6]["interactive"] is True
    live_graph.execute_operation.assert_not_called()


@pytest.mark.parametrize(
    "kind,target,params",
    [
        (
            OT.UPDATE_NAME_FIELD,
            "Membership__c",
            {"type": "AutoNumber", "displayFormat": "MY-{0000}", "startingNumber": 1},
        ),
        (OT.CLONE_PROFILE, "Membership User", {"source_profile": "Minimum Access - Salesforce"}),
        (OT.CONFIGURE_SESSION_SETTINGS, "Security", {"sessionTimeout": "ThirtyMinutes"}),
        (
            OT.CONFIGURE_LOGIN_IP_RANGES,
            "Membership User",
            {"ranges": [{"startAddress": "192.0.2.1", "endAddress": "192.0.2.10"}]},
        ),
    ],
)
def test_poc_changes_all_require_explicit_confirmation(kind, target, params):
    plan = validate_plan(
        ExecutionPlan(task_id="poc", operations=[operation(kind, target, **params)])
    )
    assert plan.requires_approval and plan.requires_confirmation


def test_invalid_ip_range_is_rejected():
    with pytest.raises(ValueError):
        validate_operation(
            operation(
                OT.CONFIGURE_LOGIN_IP_RANGES,
                "Membership",
                ranges=[{"startAddress": "192.0.2.10", "endAddress": "192.0.2.1"}],
            )
        )


def test_planner_receives_inspected_metadata_without_unapproved_properties(monkeypatch):
    output = planner.PlannerOutput(summary="Inspect", questions=[], operations=[])
    client, _, _ = fake_openai(monkeypatch, output)
    planner.llm_plan(
        AgentTask(user_instruction="Change Membership Name"),
        {
            "object_details": [
                {
                    "name": "Membership__c",
                    "nameField": {"type": "Text", "sessionId": "private"},
                    "fields": [{"name": "Amount__c", "type": "currency", "secret": "private"}],
                }
            ]
        },
    )
    args = client.chat.completions.parse.call_args.kwargs
    payload = json.loads(args["messages"][1]["content"])
    assert payload["context"]["object_details"][0]["nameField"] == {"type": "Text"}
    assert "private" not in args["messages"][1]["content"]
    assert "Inspect first" in args["messages"][0]["content"]


def test_user_defaults_do_not_trigger_identity_questions(monkeypatch):
    params = {
        "Username": "poc@example.com",
        "Email": "poc@example.com",
        "LastName": "Tester",
        "ProfileId": "00e000000000001",
        "Alias": "poc",
        "TimeZoneSidKey": "GMT",
        "LocaleSidKey": "en_US",
        "LanguageLocaleKey": "en_US",
        "EmailEncodingKey": "UTF-8",
    }
    output = planner.PlannerOutput(
        summary="Create with defaults",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.CREATE_USER,
                target_resource=params["Username"],
                parameters_json=json.dumps(params),
                description="Defaults shown",
            )
        ],
    )
    fake_openai(monkeypatch, output)
    plan = planner.llm_plan(
        AgentTask(
            user_instruction="Create Tester, username and email poc@example.com, profile Standard User"
        ),
        {"profiles": [{"Id": params["ProfileId"], "Name": "Standard User"}]},
    )
    assert not plan.questions
    assert validate_plan(plan).requires_approval


def test_planner_gets_previous_questions_and_safe_user_directory(monkeypatch):
    client, _, _ = fake_openai(
        monkeypatch, planner.PlannerOutput(summary="Plan", questions=[], operations=[])
    )
    planner.llm_plan(
        AgentTask(user_instruction="Use defaults for the rest"),
        {
            "previous_questions": ["Which picklist values?"],
            "users": [
                {
                    "Id": "005000000000001",
                    "Username": "poc@example.com",
                    "sessionId": "secret-cookie",
                }
            ],
        },
    )
    payload = json.loads(client.chat.completions.parse.call_args.kwargs["messages"][1]["content"])
    assert payload["context"]["previous_questions"] == ["Which picklist values?"]
    assert payload["context"]["users"][0]["Username"] == "poc@example.com"
    assert "secret-cookie" not in json.dumps(payload)


def test_batch_limit_never_executes_hidden_operations(live_graph, monkeypatch):
    ops = [
        operation(OT.CREATE_FIELD, f"Account.Test{i}__c", label=f"Test {i}", type="Text")
        for i in range(7)
    ]
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(task_id=task.task_id, operations=ops),
    )
    tid, _, plan = agent.start_task("Create seven fields", use_mock=False)
    assert len(plan.operations) == 5
    assert len(plan.remaining_tasks) == 2
    live_graph.execute_operation.assert_not_called()
    _, report = agent.resume_task(tid, "approved")
    assert live_graph.execute_operation.call_count == 5
    assert report.remaining_tasks == plan.remaining_tasks


def test_org_security_gets_separate_approval(live_graph, monkeypatch):
    ops = [
        object_op(),
        operation(OT.CONFIGURE_SESSION_SETTINGS, "Security", sessionTimeout="ThirtyMinutes"),
    ]
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(task_id=task.task_id, operations=ops),
    )
    tid, _, plan = agent.start_task("Object and session security", use_mock=False)
    assert len(plan.operations) == 1
    assert plan.operations[0].operation_type == OT.CREATE_OBJECT
    agent.resume_task(tid, "approved")
    assert live_graph.execute_operation.call_count == 1


def test_security_poc_first_stage_is_inspection_only(live_graph, monkeypatch):
    planner_mock = Mock(side_effect=AssertionError("Must inspect before LLM writes"))
    monkeypatch.setattr(agent, "llm_plan", planner_mock)
    tid, _, plan = agent.start_task("Implement Membership Security POC", use_mock=False)
    assert [op.operation_type for op in plan.operations] == [OT.INSPECT_SECURITY_POC]
    assert not plan.requires_approval
    assert agent.task_state(tid)["report_dict"]["remaining_tasks"]
    planner_mock.assert_not_called()


@pytest.mark.parametrize(
    "op",
    [
        operation(OT.UPDATE_NAME_FIELD, "Membership_Transaction__c", type="Text"),
        operation(OT.CONFIGURE_SESSION_SETTINGS, "Security", lockSessionsToIp=True),
        operation(
            OT.CREATE_USER, "new@example.com", Username="new@example.com", ProfileId="unknown"
        ),
    ],
)
def test_poc_preservation_policy_blocks_model_mistakes(op):
    with pytest.raises(ValueError):
        agent._validate_poc_policy(ExecutionPlan(task_id="test", operations=[op]), {})


def test_continuation_keeps_original_objective(monkeypatch):
    import app

    previous = {
        "objective": "Implement Example Club POC",
        "task_dict": {"user_instruction": "Continue"},
        "plan_dict": {
            "questions": [],
            "operations": [{"operation_type": "create_object", "target_resource": "Membership__c"}],
        },
        "result_dicts": [{"outcome": "verified"}],
        "report_dict": {"status": "completed"},
    }
    monkeypatch.setattr(app, "task_state", lambda tid: previous)
    start = Mock(return_value=iter([]))
    monkeypatch.setattr(app, "start_task_events", start)
    list(app.on_send("Continue", [], "previous"))
    assert start.call_args.kwargs["objective"] == "Implement Example Club POC"
    assert start.call_args.kwargs["progress"][0]["outcome"] == "verified"


def test_planner_cannot_invent_admin_reassignment_consent(monkeypatch):
    output = planner.PlannerOutput(
        summary="Reassign",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.UPDATE_USER_PROFILE,
                target_resource="second@example.com",
                parameters_json=json.dumps(
                    {"profile_name": "Membership User", "allow_admin_reassignment": True}
                ),
                description="Repurpose admin",
            )
        ],
    )
    fake_openai(monkeypatch, output)
    plan = planner.llm_plan(AgentTask(user_instruction="Reuse second user if appropriate"), {})
    assert plan.questions
    assert not validate_plan(plan).operations


def test_next_batch_does_not_cancel_pending_approval(monkeypatch):
    import app

    old = {
        "task_dict": {"status": "awaiting_approval"},
        "plan_dict": ExecutionPlan(task_id="pending", operations=[object_op()]).model_dump(
            mode="json"
        ),
    }
    monkeypatch.setattr(app, "task_state", lambda tid: old)
    resume = Mock()
    monkeypatch.setattr(app, "resume_task_events", resume)
    result = list(app.on_continue([], "pending"))[-1]
    assert result[6]["interactive"] is True
    resume.assert_not_called()


def test_deferred_timezone_issue_does_not_block_independent_batch(live_graph, monkeypatch):
    hours = {
        day + suffix: 0
        for day in ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        for suffix in ["Start", "End"]
    }
    plan = ExecutionPlan(
        task_id="test",
        operations=[object_op(), operation(OT.CONFIGURE_LOGIN_HOURS, "Membership User", **hours)],
    )
    state = {
        "task_dict": AgentTask(user_instruction="Continue").model_dump(mode="json"),
        "objective": "Example Club POC",
        "plan_dict": plan.model_dump(mode="json"),
        "use_mock": False,
        "messages": [],
        "planner_context": {},
    }
    result = agent.validate_plan_node(state)
    assert result["task_dict"]["status"] == "awaiting_approval"
    assert len(result["plan_dict"]["operations"]) == 1
    assert result["plan_dict"]["remaining_tasks"]


def test_large_context_reaches_planner_without_old_60k_error(monkeypatch):
    client, _, settings = fake_openai(
        monkeypatch, planner.PlannerOutput(summary="Plan", questions=[], operations=[])
    )
    objective = "POC requirements " + "a" * 65000
    planner.llm_plan(
        AgentTask(user_instruction="Continue"),
        {"objective": objective},
        [{"role": "user", "content": objective}],
    )
    payload = json.loads(client.chat.completions.parse.call_args.kwargs["messages"][1]["content"])
    assert payload["context"]["objective"] == objective
    assert payload["history"] == []
    assert settings.max_planner_context_chars == 300000


def test_context_limit_is_configurable_and_reports_actual_size(monkeypatch):
    client, _, settings = fake_openai(
        monkeypatch, planner.PlannerOutput(summary="Plan", questions=[], operations=[])
    )
    settings.max_planner_context_chars = 10000
    with pytest.raises(ValueError, match="MAX_PLANNER_CONTEXT_CHARS"):
        planner.llm_plan(AgentTask(user_instruction="Continue"), {"objective": "x" * 11000})
    client.chat.completions.parse.assert_not_called()


def test_new_instruction_does_not_inherit_entire_poc_objective(monkeypatch):
    import app

    monkeypatch.setattr(
        app,
        "task_state",
        lambda tid: {
            "objective": "Example Club POC",
            "plan_dict": {"questions": []},
            "report_dict": {"status": "failed"},
        },
    )
    start = Mock(return_value=iter([]))
    monkeypatch.setattr(app, "start_task_events", start)
    list(app.on_send("delete the object Test__c", [], "previous"))
    assert start.call_args.kwargs["objective"] is None


def test_delete_requires_separate_sensitive_approval(live_graph, monkeypatch):
    op = operation(OT.DELETE_OBJECT, "Test__c")
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(task_id=task.task_id, operations=[op]),
    )
    tid, _, plan = agent.start_task("Delete Test__c", use_mock=False)
    assert plan.requires_approval and plan.requires_confirmation
    live_graph.execute_operation.assert_not_called()
    with pytest.raises(ValueError, match="confirmation"):
        agent.resume_task(tid, "approved")
    agent.resume_task(tid, "cancelled")
    live_graph.execute_operation.assert_not_called()


def test_empty_plan_is_not_reported_as_operation_limit(live_graph, monkeypatch):
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(
            task_id=task.task_id, summary="User identities are missing."
        ),
    )
    tid, _, _ = agent.start_task("Create inactive users", use_mock=False)
    state = agent.task_state(tid)
    assert state["task_dict"]["status"] == "needs_input"
    assert "identities" in state["error"]
    assert "1..40" not in state["error"]
    live_graph.execute_operation.assert_not_called()


def test_more_than_40_operations_are_batched(live_graph, monkeypatch):
    ops = [
        operation(OT.CREATE_FIELD, f"Account.X{i}__c", label=f"X{i}", type="Text")
        for i in range(45)
    ]
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(task_id=task.task_id, operations=ops),
    )
    tid, _, plan = agent.start_task("Create 45 fields", use_mock=False)
    assert len(plan.operations) == 5
    assert len(plan.remaining_tasks) == 40
    assert agent.task_state(tid)["task_dict"]["status"] == "awaiting_approval"
    live_graph.execute_operation.assert_not_called()


def test_inactive_request_never_emits_active_creation(monkeypatch):
    output = planner.PlannerOutput(
        summary="Create",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.CREATE_USER,
                target_resource="sales@example.com",
                parameters_json=json.dumps({"Username": "sales@example.com", "IsActive": True}),
                description="Create user",
            )
        ],
    )
    fake_openai(monkeypatch, output)
    plan = planner.llm_plan(
        AgentTask(user_instruction="Create sales@example.com and don't make them active"), {}
    )
    assert plan.operations[0].parameters["IsActive"] is False
    assert not any("IsActive" in q for q in plan.questions)


def test_empty_user_plan_bundles_missing_details(monkeypatch):
    fake_openai(
        monkeypatch, planner.PlannerOutput(summary="Need details", questions=[], operations=[])
    )
    plan = planner.llm_plan(
        AgentTask(user_instruction="Create multiple users and don't make them active"), {}
    )
    assert len(plan.questions) == 1
    assert "username" in plan.questions[0]


def test_inactive_intent_survives_clarification_reply(monkeypatch):
    output = planner.PlannerOutput(
        summary="Create",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.CREATE_USER,
                target_resource="sales@example.com",
                parameters_json=json.dumps({"Username": "sales@example.com", "IsActive": True}),
                description="Create",
            )
        ],
    )
    fake_openai(monkeypatch, output)
    plan = planner.llm_plan(
        AgentTask(user_instruction="Use sales@example.com"),
        {"objective": "Create users and don't make them active"},
    )
    assert plan.operations[0].parameters["IsActive"] is False


def test_inspect_profile_all_is_normalized_before_execution(live_graph, monkeypatch):
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(
            task_id=task.task_id, operations=[operation(OT.INSPECT_PROFILE, "ALL")]
        ),
    )
    tid, _, plan = agent.start_task("Inspect all profiles", use_mock=False)
    assert plan.operations[0].operation_type == OT.LIST_PROFILES
    assert live_graph.execute_operation.call_args.args[0].operation_type == OT.LIST_PROFILES
    assert agent.task_state(tid)["task_dict"]["status"] == "completed"


def test_planner_receives_profile_license_relationships(monkeypatch):
    client, _, _ = fake_openai(
        monkeypatch, planner.PlannerOutput(summary="Inspect", questions=[], operations=[])
    )
    licenses = [
        {"Id": str(i), "Name": f"License{i}", "UsedLicenses": 2, "TotalLicenses": 2}
        for i in range(31)
    ]
    planner.llm_plan(
        AgentTask(user_instruction="Inspect licenses for inactive users"),
        {
            "profiles": [{"Id": "00e000000000001", "Name": "Standard User", "UserLicenseId": "30"}],
            "licenses": licenses,
        },
    )
    args = client.chat.completions.parse.call_args.kwargs
    context = json.loads(args["messages"][1]["content"])["context"]
    assert context["profiles"][0]["UserLicenseId"] == "30"
    assert context["licenses"][30]["Id"] == "30"
    assert "Inactive creation is not blocked" in args["messages"][0]["content"]


def test_failed_operation_error_is_reported_in_chat(live_graph):
    import app

    live_graph.execute_operation.side_effect = lambda op: OperationResult(
        operation_type=op.operation_type,
        success=False,
        error="INSUFFICIENT_ACCESS: profile query denied",
        outcome="failed",
    )
    tid, _, _ = agent.start_task("Create Membership", use_mock=False)
    agent.resume_task(tid, "approved")
    state = agent.task_state(tid)
    assert "INSUFFICIENT_ACCESS" in state["report_dict"]["summary"]
    assert "INSUFFICIENT_ACCESS" in app._chat_summary(state)
    rendered = app._state_output(state, [], tid)[3]
    assert "INSUFFICIENT_ACCESS" in rendered
    assert "Change the unsupported step" not in rendered


def test_delegated_profile_choice_uses_inspected_non_admin_profile(monkeypatch):
    output = planner.PlannerOutput(
        summary="Choose compatible profile",
        questions=[],
        operations=[
            planner.PlannedOperation(
                operation_type=OT.CREATE_USER,
                target_resource="sales@example.com",
                parameters_json=json.dumps(
                    {
                        "Username": "sales@example.com",
                        "ProfileId": "00e000000000001",
                        "IsActive": False,
                    }
                ),
                description="Use inspected Sales profile",
            )
        ],
    )
    fake_openai(monkeypatch, output)
    plan = planner.llm_plan(
        AgentTask(
            user_instruction="Use sales@example.com, whichever profiles are suitable; inactive"
        ),
        {"profiles": [{"Id": "00e000000000001", "Name": "Sales Profile"}]},
    )
    assert not plan.questions
    plan = planner.llm_plan(
        AgentTask(
            user_instruction="Use sales@example.com, whichever profiles are suitable; inactive"
        ),
        {"profiles": [{"Id": "00e000000000001", "Name": "System Administrator"}]},
    )
    assert plan.questions


def test_configured_step_limit_caps_displayed_batch(live_graph, monkeypatch):
    monkeypatch.setattr(agent.get_settings(), "max_agent_steps", 1)
    ops = [object_op(), operation(OT.LIST_OBJECTS, "ALL")]
    monkeypatch.setattr(
        agent,
        "llm_plan",
        lambda task, context, history: ExecutionPlan(task_id=task.task_id, operations=ops),
    )
    tid, _, plan = agent.start_task("Create a custom object and list objects", use_mock=False)
    assert len(plan.operations) == 1
    assert plan.remaining_tasks
    _, report = agent.resume_task(tid, "approved")
    assert report.status == TaskStatus.COMPLETED
    live_graph.execute_operation.assert_called_once()


def test_demo_cannot_start_live_browser_session(monkeypatch):
    import browser_tools

    monkeypatch.setattr(browser_tools.get_settings(), "mock_mode", True)
    worker = Mock()
    monkeypatch.setattr(browser_tools, "_browser_worker", worker)
    assert "live mode only" in browser_tools.browser_action("connect")
    worker.submit.assert_not_called()
