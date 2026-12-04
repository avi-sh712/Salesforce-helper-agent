"""
models.py — Pydantic data models shared across the application.

These models are intentionally compact so that Astra can extend them
when implementing real Salesforce operations without having to refactor
the graph, tools, or UI layers.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

# ── Enumerations ──────────────────────────────────────────────────────────────


class TaskStatus(StrEnum):
    PENDING = "pending"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    CANCELLED = "cancelled"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"
    NEEDS_INPUT = "needs_input"
    UNVERIFIED = "unverified"


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class OperationType(StrEnum):
    DELETE_OBJECT = "delete_object"
    UPDATE_NAME_FORMAT = "update_name_format"
    INSPECT_SECURITY_POC = "inspect_security_poc"
    INSPECT_USER_ACCESS = "inspect_user_access"
    UPDATE_USER_PROFILE = "update_user_profile"
    UPDATE_FIELD = "update_field"
    REMOVE_PERMISSION_ASSIGNMENT = "remove_permission_assignment"
    UPDATE_NAME_FIELD = "update_name_field"
    CLONE_PROFILE = "clone_profile"
    CONFIGURE_LOGIN_IP_RANGES = "configure_login_ip_ranges"
    CONFIGURE_PASSWORD_POLICIES = "configure_password_policies"
    CONFIGURE_SESSION_SETTINGS = "configure_session_settings"
    CREATE_OBJECT = "create_object"
    CREATE_FIELD = "create_field"
    CREATE_USER = "create_user"
    CREATE_PERMISSION_SET = "create_permission_set"
    ASSIGN_PERMISSION_SET = "assign_permission_set"
    CONFIGURE_FLS = "configure_field_level_security"
    CONFIGURE_LOGIN_HOURS = "configure_login_hours"
    LIST_OBJECTS = "list_objects"
    DESCRIBE_OBJECT = "describe_object"
    LIST_USERS = "list_users"
    LIST_PROFILES = "list_profiles"
    LIST_LICENSES = "list_licenses"
    LIST_PERMISSION_SETS = "list_permission_sets"
    INSPECT_PERMISSIONS = "inspect_permissions"
    INSPECT_SESSION_SETTINGS = "inspect_session_settings"
    CONFIGURE_OBJECT_PERMISSIONS = "configure_object_permissions"
    INSPECT_PROFILE = "inspect_profile"
    UNSUPPORTED = "unsupported"


# ── Core Models ───────────────────────────────────────────────────────────────


class AgentTask(BaseModel):
    """Represents a single user-initiated administration task."""

    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_instruction: str
    status: TaskStatus = TaskStatus.PENDING
    error_message: str | None = None


class SalesforceOperation(BaseModel):
    """A single atomic operation to be executed against Salesforce."""

    operation_type: OperationType
    target_resource: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    risk_level: RiskLevel = RiskLevel.LOW
    description: str = ""


class ExecutionPlan(BaseModel):
    """An ordered set of operations proposed for a task."""

    task_id: str
    operations: list[SalesforceOperation] = Field(default_factory=list)
    requires_approval: bool = True
    summary: str = ""
    questions: list[str] = Field(default_factory=list)
    requires_confirmation: bool = False
    usage: dict[str, Any] = Field(default_factory=dict)
    remaining_tasks: list[str] = Field(default_factory=list)


class OperationResult(BaseModel):
    """The outcome of executing one SalesforceOperation."""

    operation_type: OperationType
    success: bool
    verified: bool = False
    message: str = ""
    error: str | None = None
    is_mock: bool = True  # Always True until real integrations are live
    data: dict[str, Any] = Field(default_factory=dict)
    outcome: str = "unverified"


class TaskReport(BaseModel):
    """Final report delivered to the user after a task run."""

    task_id: str
    instruction: str
    status: TaskStatus
    results: list[OperationResult] = Field(default_factory=list)
    summary: str = ""
    is_mock: bool = True
    usage: dict[str, Any] = Field(default_factory=dict)
    remaining_tasks: list[str] = Field(default_factory=list)
    prior_batches: list[dict[str, Any]] = Field(default_factory=list)
