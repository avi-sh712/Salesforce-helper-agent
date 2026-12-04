"""Allowlisted operation contracts. All values are validated before approval and execution."""

from __future__ import annotations

import ipaddress
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from models import ExecutionPlan, RiskLevel, SalesforceOperation
from models import OperationType as OT


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DeleteObjectParameters(Parameters):
    expected_record_count: int | None = Field(default=None, ge=0)


class NameFieldParameters(Parameters):
    label: str = Field(default="Name", min_length=1, max_length=80)
    type: Literal["Text", "AutoNumber"] = "Text"
    displayFormat: str | None = Field(default=None, max_length=30)
    startingNumber: int | None = Field(default=None, ge=0, le=999999999)

    @model_validator(mode="after")
    def validate_numbering(self):
        if self.type == "AutoNumber":
            if not self.displayFormat or self.startingNumber is None:
                raise ValueError("Auto Number Name requires displayFormat and startingNumber")
            if not re.search(r"\{0{1,10}\}", self.displayFormat):
                raise ValueError("Auto Number format needs a numeric placeholder such as {0000}")
        elif self.displayFormat is not None or self.startingNumber is not None:
            raise ValueError("Text Name fields cannot have numbering parameters")
        return self


class ObjectParameters(Parameters):
    label: str = Field(min_length=1, max_length=40)
    pluralLabel: str = Field(min_length=1, max_length=40)
    sharingModel: Literal["ReadWrite", "Read", "Private"] = "ReadWrite"
    nameField: NameFieldParameters = Field(default_factory=NameFieldParameters)


class NameFormatParameters(Parameters):
    displayFormat: str = Field(min_length=1, max_length=30, pattern=r".*\{0{1,10}\}.*")
    label: str | None = Field(default=None, min_length=1, max_length=80)


class FieldParameters(Parameters):
    label: str = Field(min_length=1, max_length=40)
    type: Literal[
        "Text", "Currency", "Number", "Date", "Picklist", "Checkbox", "Lookup", "LongTextArea"
    ]
    length: int | None = None
    precision: int | None = None
    scale: int | None = None
    values: list[str] | None = None
    defaultValue: bool | None = None
    referenceTo: str | None = None
    relationshipName: str | None = None
    relationshipLabel: str | None = None
    visibleLines: int | None = None

    @model_validator(mode="after")
    def validate_definition(self):
        allowed = {"label", "type"}
        if self.type == "Text":
            allowed |= {"length"}
            self.length = 255 if self.length is None else self.length
            if not 1 <= self.length <= 255:
                raise ValueError("Text length must be 1..255")
        elif self.type == "LongTextArea":
            allowed |= {"length", "visibleLines"}
            self.length = 32768 if self.length is None else self.length
            self.visibleLines = 3 if self.visibleLines is None else self.visibleLines
            if not 256 <= self.length <= 131072 or not 3 <= self.visibleLines <= 50:
                raise ValueError("LongTextArea length 256..131072; visibleLines 3..50")
        elif self.type in ("Currency", "Number"):
            allowed |= {"precision", "scale"}
            self.precision = 18 if self.precision is None else self.precision
            self.scale = 2 if self.scale is None else self.scale
            if not 1 <= self.precision <= 18 or not 0 <= self.scale <= self.precision:
                raise ValueError("Precision must be 1..18; scale must be 0..precision")
        elif self.type == "Picklist":
            allowed |= {"values"}
            if (
                not self.values
                or len(self.values) > 1000
                or len(set(self.values)) != len(self.values)
            ):
                raise ValueError("Provide 1..1000 unique picklist values")
            if any(not x.strip() or len(x) > 255 for x in self.values):
                raise ValueError("Picklist values must be nonempty and at most 255 characters")
        elif self.type == "Checkbox":
            allowed |= {"defaultValue"}
            if self.defaultValue is None:
                self.defaultValue = False
        elif self.type == "Lookup":
            allowed |= {"referenceTo", "relationshipName", "relationshipLabel"}
            if not all((self.referenceTo, self.relationshipName, self.relationshipLabel)):
                raise ValueError(
                    "Lookup requires referenceTo, relationshipName and relationshipLabel"
                )
            api_name(self.referenceTo)
            api_name(self.relationshipName, developer=True)
        supplied = self.model_dump(exclude_none=True)
        if set(supplied) - allowed:
            raise ValueError(
                f"Parameters not applicable to {self.type}: {sorted(set(supplied) - allowed)}"
            )
        return self


class PermissionSetParameters(Parameters):
    label: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=1000)


class ObjectPermissions(Parameters):
    principal_type: Literal["PermissionSet", "Profile"] = "PermissionSet"
    object: str
    PermissionsRead: bool
    PermissionsCreate: bool = False
    PermissionsEdit: bool = False
    PermissionsDelete: bool = False
    PermissionsViewAllRecords: bool = False
    PermissionsModifyAllRecords: bool = False

    @model_validator(mode="after")
    def dependencies(self):
        if (
            any(
                (
                    self.PermissionsCreate,
                    self.PermissionsEdit,
                    self.PermissionsDelete,
                    self.PermissionsViewAllRecords,
                    self.PermissionsModifyAllRecords,
                )
            )
            and not self.PermissionsRead
        ):
            raise ValueError("Additional permissions require Read")
        if self.PermissionsDelete and not self.PermissionsEdit:
            raise ValueError("Delete requires Edit")
        if self.PermissionsModifyAllRecords and not all(
            (self.PermissionsEdit, self.PermissionsDelete, self.PermissionsViewAllRecords)
        ):
            raise ValueError("Modify All requires Edit, Delete and View All")
        api_name(self.object)
        return self


class FieldPermissions(Parameters):
    principal_type: Literal["PermissionSet", "Profile"] = "PermissionSet"
    field: str
    readable: bool
    editable: bool

    @model_validator(mode="after")
    def dependencies(self):
        field_name(self.field)
        if self.editable and not self.readable:
            raise ValueError("Editable fields must be readable")
        return self


class AssignmentParameters(Parameters):
    username: str = Field(min_length=3)


class UserProfileParameters(Parameters):
    profile_name: str = Field(min_length=1)
    allow_admin_reassignment: bool = False


class RemoveAssignmentParameters(Parameters):
    username: str = Field(min_length=3)


class AccessParameters(Parameters):
    objects: list[str] = Field(min_length=1, max_length=4)
    fields: list[str] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def names(self):
        for name in self.objects:
            api_name(name)
        for name in self.fields:
            parent, _ = field_name(name)
            if parent not in self.objects:
                raise ValueError("Field parent must be included in objects")
        return self


class UserParameters(Parameters):
    IsActive: bool = True
    Username: str
    LastName: str = Field(min_length=1, max_length=80)
    FirstName: str | None = Field(default=None, max_length=40)
    Email: str
    Alias: str = Field(min_length=1, max_length=8)
    TimeZoneSidKey: str = Field(min_length=1)
    LocaleSidKey: str = Field(min_length=1)
    EmailEncodingKey: str = Field(min_length=1)
    LanguageLocaleKey: str = Field(min_length=1)
    ProfileId: str

    @model_validator(mode="after")
    def valid_identifiers(self):
        for value in (self.Username, self.Email):
            if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
                raise ValueError(
                    "Username and Email must be email-shaped values supplied by the user"
                )
        record_id(self.ProfileId, "00e")
        return self


class LoginHours(Parameters):
    # All seven days are mandatory: minutes after midnight in the profile login-hours timezone.
    mondayStart: int = Field(ge=0, le=1440)
    mondayEnd: int = Field(ge=0, le=1440)
    tuesdayStart: int = Field(ge=0, le=1440)
    tuesdayEnd: int = Field(ge=0, le=1440)
    wednesdayStart: int = Field(ge=0, le=1440)
    wednesdayEnd: int = Field(ge=0, le=1440)
    thursdayStart: int = Field(ge=0, le=1440)
    thursdayEnd: int = Field(ge=0, le=1440)
    fridayStart: int = Field(ge=0, le=1440)
    fridayEnd: int = Field(ge=0, le=1440)
    saturdayStart: int = Field(ge=0, le=1440)
    saturdayEnd: int = Field(ge=0, le=1440)
    sundayStart: int = Field(ge=0, le=1440)
    sundayEnd: int = Field(ge=0, le=1440)

    @model_validator(mode="after")
    def order(self):
        for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"):
            if getattr(self, day + "Start") > getattr(self, day + "End"):
                raise ValueError("Login hours cannot cross midnight; specify each day's interval")
        return self


class CloneProfileParameters(Parameters):
    source_profile: str = Field(min_length=1)


class IpRange(Parameters):
    startAddress: str
    endAddress: str
    description: str = "POC office range"

    @model_validator(mode="after")
    def valid_range(self):
        start, end = ipaddress.ip_address(self.startAddress), ipaddress.ip_address(self.endAddress)
        if start.version != end.version or int(start) > int(end):
            raise ValueError("IP range must use matching address versions and start <= end")
        return self


class LoginIpParameters(Parameters):
    ranges: list[IpRange] = Field(min_length=1, max_length=20)


class PasswordPolicyParameters(Parameters):
    minimumPasswordLength: int = Field(ge=5, le=50)
    complexity: Literal[
        "AlphaNumeric",
        "SpecialCharacters",
        "UpperLowerCaseNumeric",
        "UpperLowerCaseNumericSpecialCharacters",
        "Any3UpperLowerCaseNumericSpecialCharacters",
    ]
    expiration: Literal["ThirtyDays", "SixtyDays", "NinetyDays", "SixMonths", "OneYear", "Never"]
    historyRestriction: int = Field(ge=0, le=24)
    maxLoginAttempts: Literal["ThreeAttempts", "FiveAttempts", "TenAttempts", "NoLimit"]
    lockoutInterval: Literal["FifteenMinutes", "ThirtyMinutes", "SixtyMinutes", "Forever"]


class SessionParameters(Parameters):
    sessionTimeout: (
        Literal[
            "FifteenMinutes",
            "ThirtyMinutes",
            "SixtyMinutes",
            "NinetyMinutes",
            "TwoHours",
            "FourHours",
            "EightHours",
            "TwelveHours",
            "TwentyFourHours",
        ]
        | None
    ) = None
    lockSessionsToIp: bool | None = None
    requireHttpOnly: bool | None = None
    forceLogoutOnSessionTimeout: bool | None = None

    @model_validator(mode="after")
    def nonempty(self):
        if not self.model_dump(exclude_none=True):
            raise ValueError("Specify at least one session setting")
        return self


READ_OPERATIONS = {
    OT.INSPECT_SECURITY_POC,
    OT.INSPECT_USER_ACCESS,
    OT.LIST_OBJECTS,
    OT.DESCRIBE_OBJECT,
    OT.LIST_USERS,
    OT.LIST_PROFILES,
    OT.LIST_LICENSES,
    OT.LIST_PERMISSION_SETS,
    OT.INSPECT_PERMISSIONS,
    OT.INSPECT_PROFILE,
    OT.INSPECT_SESSION_SETTINGS,
}
CONTRACTS = {
    OT.DELETE_OBJECT: DeleteObjectParameters,
    OT.UPDATE_NAME_FORMAT: NameFormatParameters,
    OT.UPDATE_NAME_FIELD: NameFieldParameters,
    OT.CLONE_PROFILE: CloneProfileParameters,
    OT.CONFIGURE_LOGIN_IP_RANGES: LoginIpParameters,
    OT.CONFIGURE_PASSWORD_POLICIES: PasswordPolicyParameters,
    OT.CONFIGURE_SESSION_SETTINGS: SessionParameters,
    **dict.fromkeys(READ_OPERATIONS, Parameters),
    OT.INSPECT_USER_ACCESS: AccessParameters,
    OT.UPDATE_USER_PROFILE: UserProfileParameters,
    OT.UPDATE_FIELD: FieldParameters,
    OT.REMOVE_PERMISSION_ASSIGNMENT: RemoveAssignmentParameters,
    OT.CREATE_OBJECT: ObjectParameters,
    OT.CREATE_FIELD: FieldParameters,
    OT.CREATE_PERMISSION_SET: PermissionSetParameters,
    OT.CREATE_USER: UserParameters,
    OT.ASSIGN_PERMISSION_SET: AssignmentParameters,
    OT.CONFIGURE_OBJECT_PERMISSIONS: ObjectPermissions,
    OT.CONFIGURE_FLS: FieldPermissions,
    OT.CONFIGURE_LOGIN_HOURS: LoginHours,
}
SENSITIVE = {
    OT.DELETE_OBJECT,
    OT.UPDATE_NAME_FORMAT,
    OT.UPDATE_USER_PROFILE,
    OT.UPDATE_FIELD,
    OT.REMOVE_PERMISSION_ASSIGNMENT,
    OT.UPDATE_NAME_FIELD,
    OT.CLONE_PROFILE,
    OT.CONFIGURE_LOGIN_IP_RANGES,
    OT.CONFIGURE_PASSWORD_POLICIES,
    OT.CONFIGURE_SESSION_SETTINGS,
    OT.CREATE_USER,
    OT.ASSIGN_PERMISSION_SET,
    OT.CONFIGURE_OBJECT_PERMISSIONS,
    OT.CONFIGURE_FLS,
    OT.CONFIGURE_LOGIN_HOURS,
}


def api_name(value: str, *, custom=False, developer=False) -> str:
    pattern = r"[A-Za-z][A-Za-z0-9_]*"
    if not isinstance(value, str) or not re.fullmatch(pattern, value) or len(value) > 80:
        raise ValueError(f"Invalid API name: {value!r}")
    stem = value[:-3] if custom else value
    if custom and (not value.endswith("__c") or len(stem) > 40):
        raise ValueError("Custom API name must end in __c and have a stem of at most 40 characters")
    if (custom or developer) and ("__" in stem or stem.endswith("_")):
        raise ValueError("API name cannot contain consecutive underscores or end in an underscore")
    return value


def field_name(value: str, *, custom=False):
    if value.count(".") != 1:
        raise ValueError("Field target must be ObjectApiName.FieldApiName")
    obj, field = value.split(".")
    api_name(obj)
    api_name(field, custom=custom)
    return obj, field


def record_id(value: str, prefix: str):
    if not re.fullmatch(prefix + r"[A-Za-z0-9]{12}(?:[A-Za-z0-9]{3})?", value):
        raise ValueError(f"Expected a Salesforce {prefix} record ID")
    return value


def validate_operation(op: SalesforceOperation) -> SalesforceOperation:
    # A plural catalog request is not a profile whose literal name is ALL.
    if op.operation_type == OT.INSPECT_PROFILE and op.target_resource.strip().upper() in {
        "ALL",
        "*",
    }:
        op.operation_type = OT.LIST_PROFILES
        op.target_resource = "ALL"
        op.description = "List existing profiles and their license IDs; inspect a named profile only if more detail is needed."
    kind = op.operation_type
    if kind not in CONTRACTS:
        raise NotImplementedError(f"Unsupported operation: {kind.value}")
    p = CONTRACTS[kind].model_validate(op.parameters)
    if kind in {OT.CREATE_OBJECT, OT.UPDATE_NAME_FIELD, OT.UPDATE_NAME_FORMAT, OT.DELETE_OBJECT}:
        api_name(op.target_resource, custom=True)
    elif kind in {OT.CREATE_FIELD, OT.UPDATE_FIELD}:
        field_name(op.target_resource, custom=True)
    elif kind == OT.REMOVE_PERMISSION_ASSIGNMENT:
        record_id(op.target_resource, "0Pa")
    elif kind in {
        OT.CREATE_PERMISSION_SET,
        OT.ASSIGN_PERMISSION_SET,
        OT.INSPECT_PERMISSIONS,
    }:
        api_name(op.target_resource, developer=True)
    elif kind in {OT.CONFIGURE_PASSWORD_POLICIES, OT.CONFIGURE_SESSION_SETTINGS}:
        if op.target_resource != "Security":
            raise ValueError("Organization security settings target must be Security")
    elif kind == OT.CONFIGURE_OBJECT_PERMISSIONS and p.principal_type == "PermissionSet":
        api_name(op.target_resource, developer=True)
    elif kind == OT.DESCRIBE_OBJECT:
        api_name(op.target_resource)
    elif not op.target_resource.strip():
        raise ValueError("Target is required")
    if kind == OT.CREATE_USER and op.target_resource != p.Username:
        raise ValueError("User target must equal Username")
    op.parameters = p.model_dump(exclude_none=True)
    op.risk_level = (
        RiskLevel.HIGH
        if kind in SENSITIVE
        else (RiskLevel.LOW if kind in READ_OPERATIONS else RiskLevel.MEDIUM)
    )
    return op


def validate_plan(plan: ExecutionPlan, max_steps: int = 15) -> ExecutionPlan:
    if plan.questions:
        plan.operations = []
        plan.requires_approval = False
        return plan
    if not plan.operations:
        raise ValueError("Planner returned no executable operations; no changes were made")
    if len(plan.operations) > max_steps:
        raise ValueError(
            f"Plan has {len(plan.operations)} operations; this execution batch permits {max_steps}"
        )
    for op in plan.operations:
        validate_operation(op)
    # Stable dependency ordering; reject duplicate creates rather than guessing.
    creates = [
        (op.operation_type, op.target_resource)
        for op in plan.operations
        if op.operation_type
        in {OT.CREATE_OBJECT, OT.CREATE_FIELD, OT.CREATE_PERMISSION_SET, OT.CREATE_USER}
    ]
    if len(creates) != len(set(creates)):
        raise ValueError("Plan contains duplicate resource creation")
    rank = {
        OT.CREATE_OBJECT: 0,
        OT.CREATE_FIELD: 1,
        OT.CREATE_PERMISSION_SET: 2,
        OT.CREATE_USER: 3,
        OT.CONFIGURE_OBJECT_PERMISSIONS: 4,
        OT.CONFIGURE_FLS: 5,
        OT.ASSIGN_PERMISSION_SET: 6,
    }
    plan.operations.sort(key=lambda op: rank.get(op.operation_type, 7))
    plan.requires_approval = any(op.operation_type not in READ_OPERATIONS for op in plan.operations)
    plan.requires_confirmation = any(op.operation_type in SENSITIVE for op in plan.operations)
    return plan
