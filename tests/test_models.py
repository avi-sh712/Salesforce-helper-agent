"""
tests/test_models.py — Pydantic model validation tests.
"""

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


class TestAgentTask:
    def test_default_status_is_pending(self):
        t = AgentTask(user_instruction="Do something")
        assert t.status == TaskStatus.PENDING

    def test_task_id_auto_generated(self):
        t1 = AgentTask(user_instruction="A")
        t2 = AgentTask(user_instruction="B")
        assert t1.task_id != t2.task_id

    def test_task_id_is_string(self):
        t = AgentTask(user_instruction="X")
        assert isinstance(t.task_id, str)

    def test_error_message_optional(self):
        t = AgentTask(user_instruction="Test")
        assert t.error_message is None

    def test_status_can_be_updated(self):
        t = AgentTask(user_instruction="Test")
        t.status = TaskStatus.COMPLETED
        assert t.status == TaskStatus.COMPLETED


class TestSalesforceOperation:
    def test_defaults(self):
        op = SalesforceOperation(
            operation_type=OperationType.CREATE_OBJECT,
            target_resource="MyObject__c",
        )
        assert op.risk_level == RiskLevel.LOW
        assert op.parameters == {}

    def test_parameters_dict(self):
        op = SalesforceOperation(
            operation_type=OperationType.CREATE_FIELD,
            target_resource="Account",
            parameters={"type": "Currency", "label": "Amount"},
        )
        assert op.parameters["type"] == "Currency"


class TestExecutionPlan:
    def test_operations_default_empty(self):
        p = ExecutionPlan(task_id="123")
        assert p.operations == []

    def test_requires_approval_default_true(self):
        p = ExecutionPlan(task_id="123")
        assert p.requires_approval is True

    def test_operations_can_be_set(self):
        op = SalesforceOperation(
            operation_type=OperationType.LIST_OBJECTS,
            target_resource="ALL",
        )
        p = ExecutionPlan(task_id="123", operations=[op])
        assert len(p.operations) == 1


class TestOperationResult:
    def test_is_mock_default_true(self):
        r = OperationResult(
            operation_type=OperationType.CREATE_OBJECT,
            success=True,
        )
        assert r.is_mock is True

    def test_verified_default_false(self):
        r = OperationResult(
            operation_type=OperationType.CREATE_OBJECT,
            success=True,
        )
        assert r.verified is False

    def test_error_optional(self):
        r = OperationResult(
            operation_type=OperationType.LIST_OBJECTS,
            success=True,
        )
        assert r.error is None


class TestTaskReport:
    def test_is_mock_default_true(self):
        r = TaskReport(
            task_id="abc",
            instruction="Test",
            status=TaskStatus.COMPLETED,
        )
        assert r.is_mock is True

    def test_results_default_empty(self):
        r = TaskReport(
            task_id="abc",
            instruction="Test",
            status=TaskStatus.COMPLETED,
        )
        assert r.results == []
