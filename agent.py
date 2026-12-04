"""LangGraph workflow: parse, inspect, plan, validate, approve, execute, verify, report.

MemorySaver stores JSON-compatible values only. Credentials and live adapters stay
outside graph state. All writes interrupt for approval; failures route to a report.
The deterministic legacy planner is retained exclusively for explicit demo mode.
"""

from __future__ import annotations

import re
import uuid
from threading import Lock
from typing import Literal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.config import get_stream_writer
from langgraph.constants import START
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from config import get_settings, safe_error
from models import (
    AgentTask,
    ExecutionPlan,
    OperationResult,
    OperationType,
    RiskLevel,
    SalesforceOperation,
    TaskReport,
    TaskStatus,
)
from operations import READ_OPERATIONS, validate_plan
from planner import llm_plan
from salesforce_tools import RealSalesforceAdapter, get_adapter

# ── Graph state ───────────────────────────────────────────────────────────────


class GraphState(dict):
    """
    Typed dictionary used as LangGraph state.

    ⚠️  All values must be msgpack / JSON serialisable.
    Use primitive types, Pydantic model dicts, and lists.
    Do NOT store SalesforceAdapter or any non-serialisable object.

    Keys
    ────
    task_dict       : dict  (AgentTask serialised via .model_dump(mode="json"))
    use_mock        : bool  (selects the adapter flavour)
    org_info        : dict  (from inspect_org)
    plan_dict       : dict | None  (ExecutionPlan serialised)
    approval        : str | None  ("approved" | "cancelled")
    result_dicts    : list[dict]  (OperationResult serialised)
    report_dict     : dict | None  (TaskReport serialised)
    error           : str | None
    messages        : list[str]
    """


# ── Mock planner ──────────────────────────────────────────────────────────────

_PATTERNS: list[tuple[re.Pattern[str], OperationType, RiskLevel]] = [
    (
        re.compile(r"\bcreate\b.*\bcustom\s+object\b", re.I),
        OperationType.CREATE_OBJECT,
        RiskLevel.MEDIUM,
    ),
    (
        re.compile(r"\b(create|add|insert)\b.*\bfield\b", re.I),
        OperationType.CREATE_FIELD,
        RiskLevel.LOW,
    ),
    (re.compile(r"\bcreate\b.*\buser\b", re.I), OperationType.CREATE_USER, RiskLevel.HIGH),
    (
        re.compile(r"\bcreate\b.*\bpermission\s+set\b", re.I),
        OperationType.CREATE_PERMISSION_SET,
        RiskLevel.MEDIUM,
    ),
    (
        re.compile(r"\bfield.level\s+security\b|\bfls\b", re.I),
        OperationType.CONFIGURE_FLS,
        RiskLevel.MEDIUM,
    ),
    (re.compile(r"\blogin\s+hours\b", re.I), OperationType.CONFIGURE_LOGIN_HOURS, RiskLevel.LOW),
    (
        re.compile(r"\b(list|show|get)\b.*\bobjects?\b|\bobjects?\b.*\b(list|show)\b", re.I),
        OperationType.LIST_OBJECTS,
        RiskLevel.LOW,
    ),
    (
        re.compile(r"\binspect\b.*\bprofile\b|\bprofile\b.*\binspect\b", re.I),
        OperationType.INSPECT_PROFILE,
        RiskLevel.LOW,
    ),
]


def _extract_resource_name(instruction: str) -> str:
    """Very simple heuristic: grab words after 'called' or 'named'."""
    m = re.search(r"\b(?:called|named)\s+([A-Za-z_ ]+?)(?:\.|$)", instruction, re.I)
    if m:
        return m.group(1).strip().title().replace(" ", "_")
    return "UnknownResource"


def mock_plan(task: AgentTask) -> ExecutionPlan:
    """
    Deterministic rule-based planner used in mock mode.

    Does NOT call any external API or LLM.
    Returns an ExecutionPlan with 1–3 operations.
    """
    instruction = task.user_instruction
    matched_type: OperationType = OperationType.UNSUPPORTED
    matched_risk: RiskLevel = RiskLevel.LOW

    for pattern, op_type, risk in _PATTERNS:
        if pattern.search(instruction):
            matched_type = op_type
            matched_risk = risk
            break

    resource = _extract_resource_name(instruction)

    if matched_type == OperationType.UNSUPPORTED:
        return ExecutionPlan(
            task_id=task.task_id,
            operations=[
                SalesforceOperation(
                    operation_type=OperationType.UNSUPPORTED,
                    target_resource=resource,
                    risk_level=RiskLevel.LOW,
                    description=f"Instruction not recognised: '{instruction[:80]}'",
                )
            ],
            requires_approval=False,
            summary=(
                f"Cannot process instruction — no matching operation found for: "
                f"'{instruction[:60]}'"
            ),
        )

    operations = [
        SalesforceOperation(
            operation_type=(
                OperationType.INSPECT_PROFILE
                if matched_type
                in (OperationType.CONFIGURE_FLS, OperationType.CONFIGURE_LOGIN_HOURS)
                else OperationType.LIST_OBJECTS
            ),
            target_resource=resource,
            risk_level=RiskLevel.LOW,
            description=f"Check whether '{resource}' already exists in the org.",
        ),
        SalesforceOperation(
            operation_type=matched_type,
            target_resource=resource,
            risk_level=matched_risk,
            description=f"Execute: {matched_type.value} on '{resource}'.",
        ),
        SalesforceOperation(
            operation_type=(
                OperationType.INSPECT_PROFILE
                if matched_type == OperationType.INSPECT_PROFILE
                else OperationType.LIST_OBJECTS
            ),
            target_resource=resource,
            risk_level=RiskLevel.LOW,
            description=f"Verify '{resource}' was created/updated correctly.",
        ),
    ]

    requires_approval = matched_risk in (RiskLevel.MEDIUM, RiskLevel.HIGH)
    summary = (
        f"Plan: {matched_type.value} on '{resource}' "
        f"({len(operations)} steps, risk={matched_risk.value})."
    )

    return ExecutionPlan(
        task_id=task.task_id,
        operations=operations,
        requires_approval=requires_approval,
        summary=summary,
    )


# ── Node implementations ──────────────────────────────────────────────────────


def _fail(state, error, status=TaskStatus.FAILED):
    message = safe_error(error)
    if status == TaskStatus.FAILED and message.startswith("NEEDS INPUT:"):
        status = TaskStatus.NEEDS_INPUT
    task = AgentTask.model_validate(state["task_dict"])
    task.status = status
    task.error_message = message
    return {
        **state,
        "task_dict": task.model_dump(mode="json"),
        "error": message,
        "messages": state.get("messages", []) + [f"{status.value}: {message}"],
    }


def parse_task(state):
    task = AgentTask.model_validate(state["task_dict"])
    if not task.user_instruction.strip():
        return _fail(state, "Instruction is empty.")
    if len(task.user_instruction) > get_settings().max_instruction_chars:
        return _fail(state, "Instruction exceeds MAX_INSTRUCTION_CHARS; increase it in .env.")
    task.status = TaskStatus.PLANNING
    return {
        **state,
        "task_dict": task.model_dump(mode="json"),
        "messages": ["Planning: inspecting Salesforce."],
    }


def _is_security_poc(text):
    return bool(re.search(r"\b(?:security\s+poc|club\s+poc)\b", text, re.IGNORECASE))


def inspect_org(state):
    try:
        adapter = get_adapter(mock=state["use_mock"])
        info = adapter.get_org_info()
        if state["use_mock"]:
            context = {}
        else:
            # Small allowlisted catalog; no credentials or arbitrary business records.
            objects = adapter.list_objects()
            if len(objects) > 150:
                words = set(
                    re.findall(r"[a-z]{3,}", state["task_dict"]["user_instruction"].lower())
                )
                objects = [
                    name
                    for name in objects
                    if name.endswith("__c") or any(w in name.lower() for w in words)
                ][:150]
            context = {
                "objects": objects,
                "profiles": adapter.list_profiles()[:100],
                "permission_sets": [
                    {"Name": p["Name"], "Label": p["Label"]}
                    for p in adapter.list_permission_sets()
                    if not p["IsOwnedByProfile"]
                ][:100],
                "catalog_may_be_truncated": True,
            }
        if not state["use_mock"] and isinstance(adapter, RealSalesforceAdapter):
            context.update(
                adapter.planning_details(
                    state["task_dict"]["user_instruction"] + "\n" + state.get("objective", ""),
                    state.get("history"),
                )
            )
            if _is_security_poc(state.get("objective") or ""):
                from security_inspection import inspect_poc

                context["security_poc"] = inspect_poc(adapter)
        return {
            **state,
            "org_info": info,
            "planner_context": context,
            "messages": state["messages"]
            + [f"Connected: {info['org_name']} ({'DEMO' if state['use_mock'] else 'REAL'})"],
        }
    except Exception as exc:
        return _fail(state, exc)


def generate_plan(state):
    try:
        task = AgentTask.model_validate(state["task_dict"])
        if (
            not state["use_mock"]
            and not state.get("objective")
            and _is_security_poc(task.user_instruction)
        ):
            plan = ExecutionPlan(
                task_id=task.task_id,
                operations=[
                    SalesforceOperation(
                        operation_type=OperationType.INSPECT_SECURITY_POC,
                        target_resource="ALL",
                        description="Read users, licenses, profiles, field metadata, permission assignments/groups and organization security. No writes.",
                    )
                ],
                summary="Stage 1: inspect the real org. No configuration changes.",
                remaining_tasks=[
                    "Continue to prepare Stage 2 from the inspected state; stages 2–6 are pending. No writes approved yet."
                ],
            )
            return {
                **state,
                "plan_dict": plan.model_dump(mode="json"),
                "messages": state["messages"] + [plan.summary],
            }
        plan = (
            mock_plan(task)
            if state["use_mock"]
            else llm_plan(
                task,
                {
                    **state["planner_context"],
                    "previous_questions": state.get("previous_questions", []),
                    "objective": state.get("objective", ""),
                    "progress": state.get("progress", []),
                },
                state.get("history"),
            )
        )
        return {
            **state,
            "plan_dict": plan.model_dump(mode="json"),
            "messages": state["messages"] + [plan.summary],
        }
    except Exception as exc:
        return _fail(state, exc)


def validate_plan_node(state):
    try:
        plan = ExecutionPlan.model_validate(state["plan_dict"])
        if not plan.operations and not plan.questions:
            plan.requires_approval = False
            plan.requires_confirmation = False
            state = {**state, "plan_dict": plan.model_dump(mode="json")}
            return _fail(
                state,
                "No executable steps were proposed. "
                + (plan.summary or "Required details or supported actions are missing."),
                TaskStatus.NEEDS_INPUT,
            )
        if any(op.operation_type == OperationType.UNSUPPORTED for op in plan.operations):
            plan.requires_approval = False
            plan.requires_confirmation = False
            state = {**state, "plan_dict": plan.model_dump(mode="json")}
            return _fail(state, plan.summary, TaskStatus.UNSUPPORTED)
        if state["use_mock"]:
            # Preserve the deterministic legacy demo planner; it never accesses Salesforce.
            plan.requires_approval = any(
                op.operation_type not in READ_OPERATIONS for op in plan.operations
            )
        else:
            # Validate and order the proposal before taking a separately approved batch.
            # A large proposal is not itself an execution-limit violation.
            plan = validate_plan(plan, max(get_settings().max_agent_steps, len(plan.operations)))
            objective = state.get("objective") or state["task_dict"]["user_instruction"]
            # Only the displayed batch is approved. Never queue invisible writes.
            security = {
                OperationType.DELETE_OBJECT,
                OperationType.CONFIGURE_LOGIN_IP_RANGES,
                OperationType.CONFIGURE_PASSWORD_POLICIES,
                OperationType.CONFIGURE_SESSION_SETTINGS,
                OperationType.CONFIGURE_LOGIN_HOURS,
            }
            count = min(5, get_settings().max_agent_steps, len(plan.operations))
            for index, op in enumerate(plan.operations[:count]):
                if op.operation_type in security:
                    count = index if index else 1
                    break
            if len(plan.operations) > count:
                plan.remaining_tasks = [
                    f"Pending: {op.operation_type.value} {op.target_resource}"
                    for op in plan.operations[count:]
                ] + plan.remaining_tasks
                plan.operations = plan.operations[:count]
                plan = validate_plan(plan, 5)
            if not plan.questions:
                if _is_security_poc(objective):
                    _validate_poc_policy(plan, state)
                get_adapter(mock=False).preflight(plan)
        if plan.questions:
            state = {**state, "plan_dict": plan.model_dump(mode="json")}
            return _fail(
                state, "Please provide: " + " ".join(plan.questions), TaskStatus.NEEDS_INPUT
            )
        task = AgentTask.model_validate(state["task_dict"])
        task.status = (
            TaskStatus.AWAITING_APPROVAL if plan.requires_approval else TaskStatus.PLANNING
        )
        return {
            **state,
            "plan_dict": plan.model_dump(mode="json"),
            "task_dict": task.model_dump(mode="json"),
            "messages": state["messages"]
            + ["Awaiting Approval" if plan.requires_approval else "Read-only plan validated"],
        }
    except NotImplementedError as exc:
        return _fail(state, exc, TaskStatus.UNSUPPORTED)
    except Exception as exc:
        return _fail(state, exc)


def _validate_poc_policy(plan, state):
    """Non-LLM enforcement of the POC's preservation and authentication rules."""
    created = [op for op in plan.operations if op.operation_type == OperationType.CREATE_USER]
    snapshot = state.get("planner_context", {}).get("security_poc") or {}
    catalog = {p["Id"]: p for p in snapshot.get("profile_catalog", [])}
    if len(created) > 1:
        raise ValueError("POC permits at most one new Finance user; reuse existing Membership user")
    for op in plan.operations:
        if op.operation_type == OperationType.DELETE_OBJECT:
            raise ValueError(
                "The security POC prohibits deletions. Submit deletion as a separate task for explicit approval."
            )
        if op.operation_type == OperationType.UPDATE_NAME_FIELD:
            raise ValueError("POC preserves the existing Name field; report the difference instead")
        if op.operation_type == OperationType.CREATE_USER:
            if catalog.get(op.parameters["ProfileId"], {}).get("Name") != "Finance User":
                raise ValueError("POC user creation requires the inspected Finance User profile")
            if any(
                u.get("ProfileId") == op.parameters["ProfileId"] for u in snapshot.get("users", [])
            ):
                raise ValueError("A Finance user already exists; inspect and reuse it")
        if (
            op.operation_type == OperationType.CONFIGURE_SESSION_SETTINGS
            and op.parameters.get("lockSessionsToIp") is True
        ):
            raise ValueError("POC requests review only; session IP locking cannot be enabled")
        if op.operation_type == OperationType.CONFIGURE_LOGIN_HOURS:
            zone = (snapshot.get("organization") or {}).get("TimeZoneSidKey")
            if zone not in {"Asia/Kolkata", "Asia/Calcutta"}:
                raise ValueError(
                    "NEEDS INPUT: inspected org timezone differs from Asia/Kolkata or is unavailable; confirm conversion before configuring login hours"
                )


def request_approval(state):
    plan = ExecutionPlan.model_validate(state["plan_dict"])
    if not plan.requires_approval:
        return {**state, "approval": "approved"}
    decision = interrupt(
        {"plan": plan.model_dump(mode="json"), "prompt": "Review and approve the exact plan."}
    )
    if isinstance(decision, dict):
        approved = decision.get("decision") == "approved"
        confirmed = decision.get("confirmed_sensitive") is True
    else:
        approved, confirmed = decision == "approved", False
    if approved and plan.requires_confirmation and not confirmed:
        return _fail(state, "Sensitive changes require the explicit risk confirmation checkbox.")
    return {**state, "approval": "approved" if approved else "cancelled"}


def execute_plan(state):
    if state.get("approval") != "approved":
        return _fail(state, "Execution requires approval")
    plan = ExecutionPlan.model_validate(state["plan_dict"])
    adapter = get_adapter(mock=state["use_mock"])
    if not state["use_mock"]:
        try:
            validate_plan(plan, get_settings().max_agent_steps)
            # Org/session may have changed while approval was pending.
            if adapter.get_org_info()["org_id"] != state["org_info"]["org_id"]:
                return _fail(state, "Connected org changed after planning; create a new plan")
            adapter.preflight(plan)
        except Exception as exc:
            return _fail(state, exc)
    results = []
    messages = state["messages"][:]
    writer = get_stream_writer()
    for index, op in enumerate(plan.operations, 1):
        writer(
            {
                "status": "Executing",
                "message": f"{index}/{len(plan.operations)}: {op.operation_type.value} {op.target_resource}",
            }
        )
        try:
            result = adapter.execute_operation(op)
        except Exception as exc:
            result = OperationResult(
                operation_type=op.operation_type,
                success=False,
                message="Execution failed",
                error=safe_error(exc),
                outcome="failed",
            )
        results.append(result.model_dump(mode="json"))
        messages.append(result.message + (f": {result.error}" if result.error else ""))
        writer({"status": "Verifying", "message": messages[-1]})
        if not result.success or not result.verified:
            messages.append(
                "Stopped; remaining dependent operations were not executed. Earlier verified changes remain."
            )
            break
    task = AgentTask.model_validate(state["task_dict"])
    task.status = TaskStatus.VERIFYING
    return {
        **state,
        "task_dict": task.model_dump(mode="json"),
        "result_dicts": results,
        "messages": messages,
    }


def verify_result(state):
    if state.get("error"):
        return state
    results = state.get("result_dicts", [])
    plan = ExecutionPlan.model_validate(state["plan_dict"])
    complete = (
        bool(results)
        and len(results) == len(plan.operations)
        and all(r["success"] and r["verified"] for r in results)
    )
    task = AgentTask.model_validate(state["task_dict"])
    task.status = (
        TaskStatus.COMPLETED
        if complete
        else (
            TaskStatus.UNVERIFIED
            if any(r.get("outcome") == "unverified" for r in results)
            else TaskStatus.FAILED
        )
    )
    return {**state, "task_dict": task.model_dump(mode="json")}


def generate_report(state):
    task = AgentTask.model_validate(state["task_dict"])
    results = [OperationResult.model_validate(r) for r in state.get("result_dicts", [])]
    if state.get("approval") == "cancelled":
        task.status = TaskStatus.CANCELLED
        summary = "Cancelled. No operations executed."
    elif task.status == TaskStatus.COMPLETED:
        summary = (
            "Demo completed; no Salesforce changes."
            if state["use_mock"]
            else "Batch completed. Review individual verification results; this does not confirm the entire POC."
        )
    else:
        summary = (
            state.get("error")
            or next(
                (r.error or r.message for r in results if not r.success or not r.verified), None
            )
            or "Task did not complete. Review each result; earlier changes may remain."
        )
        if any(
            r.success and r.verified and r.operation_type not in READ_OPERATIONS for r in results
        ):
            summary += " Earlier verified changes remain."
    report = TaskReport(
        task_id=task.task_id,
        instruction=task.user_instruction,
        status=task.status,
        results=results,
        summary=summary,
        is_mock=not results or any(r.is_mock for r in results),
        usage=(state.get("plan_dict") or {}).get("usage", {}),
        remaining_tasks=(state.get("plan_dict") or {}).get("remaining_tasks", []),
        prior_batches=state.get("progress", []),
    )
    return {
        **state,
        "task_dict": task.model_dump(mode="json"),
        "report_dict": report.model_dump(mode="json"),
        "messages": state["messages"] + [summary],
    }


checkpointer = MemorySaver()


def build_graph():
    builder = StateGraph(dict)
    nodes = {
        "parse_task": parse_task,
        "inspect_org": inspect_org,
        "generate_plan": generate_plan,
        "validate_plan": validate_plan_node,
        "request_approval": request_approval,
        "execute_plan": execute_plan,
        "verify_result": verify_result,
        "generate_report": generate_report,
    }
    for name, function in nodes.items():
        builder.add_node(name, function)
    builder.add_edge(START, "parse_task")
    for current, next_node in [
        ("parse_task", "inspect_org"),
        ("inspect_org", "generate_plan"),
        ("generate_plan", "validate_plan"),
        ("validate_plan", "request_approval"),
    ]:
        builder.add_conditional_edges(
            current, lambda s, nxt=next_node: "generate_report" if s.get("error") else nxt
        )
    builder.add_conditional_edges(
        "request_approval",
        lambda s: (
            "execute_plan"
            if s.get("approval") == "approved" and not s.get("error")
            else "generate_report"
        ),
    )
    builder.add_edge("execute_plan", "verify_result")
    builder.add_edge("verify_result", "generate_report")
    builder.add_edge("generate_report", END)
    return builder.compile(checkpointer=checkpointer)


graph = build_graph()
_run_lock = Lock()


def task_state(thread_id):
    return graph.get_state({"configurable": {"thread_id": thread_id}}).values or {}


def _events(value, tid):
    config = {"configurable": {"thread_id": tid}, "recursion_limit": 30}
    for mode, data in graph.stream(value, config=config, stream_mode=["values", "custom"]):
        if mode == "values":
            yield {"thread_id": tid, "state": data}
        else:
            yield {"thread_id": tid, "progress": data}


def start_task_events(
    instruction,
    thread_id=None,
    use_mock=None,
    history=None,
    previous_questions=None,
    objective=None,
    progress=None,
):
    tid = thread_id or str(uuid.uuid4())
    with _run_lock:
        if task_state(tid):
            raise ValueError("Task ID already exists; start a new task")
        task = AgentTask(task_id=tid, user_instruction=instruction)
        yield from _events(
            {
                "task_dict": task.model_dump(mode="json"),
                "use_mock": get_settings().mock_mode if use_mock is None else use_mock,
                "history": history or [],
                "previous_questions": previous_questions or [],
                "objective": objective or "",
                "progress": progress or [],
                "messages": [],
                "result_dicts": [],
                "report_dict": None,
                "plan_dict": None,
                "approval": None,
                "error": None,
                "org_info": {},
            },
            tid,
        )


def resume_task_events(thread_id, decision, confirmed_sensitive=False):
    if decision not in ("approved", "cancelled"):
        raise ValueError("Decision must be approved or cancelled")
    with _run_lock:
        snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
        if not snapshot.values:
            raise ValueError("Task not found. App restart clears pending plans; submit it again.")
        if not snapshot.next:
            yield {"thread_id": thread_id, "state": snapshot.values}
            return
        plan = ExecutionPlan.model_validate(snapshot.values["plan_dict"])
        if decision == "approved" and plan.requires_confirmation and not confirmed_sensitive:
            raise ValueError("Check the sensitive-change confirmation before approving this plan")
        yield from _events(
            Command(resume={"decision": decision, "confirmed_sensitive": confirmed_sensitive}),
            thread_id,
        )


def start_task(instruction: str, thread_id=None, use_mock=None):
    last = None
    for event in start_task_events(instruction, thread_id, use_mock):
        if "state" in event:
            last = event
    state = last["state"]
    plan = ExecutionPlan.model_validate(state["plan_dict"]) if state.get("plan_dict") else None
    return last["thread_id"], state["messages"], plan


def resume_task(
    thread_id: str, decision: Literal["approved", "cancelled"], confirmed_sensitive=False
):
    for _ in resume_task_events(thread_id, decision, confirmed_sensitive):
        pass
    state = task_state(thread_id)
    report = TaskReport.model_validate(state["report_dict"]) if state.get("report_dict") else None
    return state["messages"], report
