"""
salesforce_tools.py — Salesforce adapter layer.

Two adapters are provided:

* MockSalesforceAdapter  — deterministic, credential-free, used in tests and UI.
* RealSalesforceAdapter — real REST/SOQL and Metadata API with read-back verification.

Both adapters share the SalesforceAdapter protocol / ABC so the agent graph can
swap them without changing any other module.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from functools import lru_cache
from typing import Any

from simple_salesforce.format import format_soql
from zeep.helpers import serialize_object

from config import TimeoutSession, safe_error, validate_instance_url
from models import (
    OperationResult,
    OperationType,
    SalesforceOperation,
)
from operations import api_name as validate_api_name
from operations import field_name, validate_operation

# ── Abstract base ─────────────────────────────────────────────────────────────


class SalesforceAdapter(ABC):
    """Interface that every Salesforce adapter must implement."""

    @abstractmethod
    def connect(self) -> bool:
        """Establish a connection / validate credentials. Return True on success."""

    @abstractmethod
    def get_org_info(self) -> dict[str, Any]:
        """Return high-level information about the connected org."""

    @abstractmethod
    def list_objects(self) -> list[str]:
        """Return API names of all sObjects in the org."""

    @abstractmethod
    def describe_object(self, api_name: str) -> dict[str, Any]:
        """Return metadata for a specific sObject."""

    @abstractmethod
    def list_profiles(self) -> list[str]:
        """Return names of all profiles in the org."""

    @abstractmethod
    def list_users(self) -> list[dict[str, str]]:
        """Return basic info (Id, Username, Name) for all users."""

    @abstractmethod
    def list_licenses(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    def list_permission_sets(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    def inspect_permissions(self, name: str) -> dict[str, Any]: ...

    @abstractmethod
    def inspect_profile(self, name: str) -> dict[str, Any]: ...

    @abstractmethod
    def inspect_session_settings(self) -> dict[str, Any]: ...

    @abstractmethod
    def execute_operation(self, operation: SalesforceOperation) -> OperationResult:
        """Execute a single SalesforceOperation and return its result."""


# ── Mock adapter ──────────────────────────────────────────────────────────────

_MOCK_OBJECTS = [
    "Account",
    "Contact",
    "Lead",
    "Opportunity",
    "Case",
    "Task",
    "Event",
    "User",
    "Profile",
    "PermissionSet",
]

_MOCK_PROFILES = [
    "System Administrator",
    "Standard User",
    "Read Only",
    "Minimum Access - Salesforce",
]

_MOCK_USERS = [
    {"Id": "0051A000000abc1", "Username": "admin@example.com", "Name": "Admin User"},
    {"Id": "0051A000000abc2", "Username": "user@example.com", "Name": "Standard User"},
]


class MockSalesforceAdapter(SalesforceAdapter):
    """
    Credential-free adapter for local development and testing.

    All results are labelled is_mock=True so they are never confused with
    real Salesforce data.
    """

    def connect(self) -> bool:
        return True

    def get_org_info(self) -> dict[str, Any]:
        return {
            "org_id": "00D000000000000MOCK",
            "org_name": "Mock Developer Org",
            "instance_url": "https://mock.salesforce.com",
            "is_sandbox": False,
            "is_mock": True,
        }

    def list_objects(self) -> list[str]:
        return list(_MOCK_OBJECTS)

    def describe_object(self, api_name: str) -> dict[str, Any]:
        if api_name not in _MOCK_OBJECTS:
            return {"error": f"Object '{api_name}' not found in mock org."}
        return {
            "name": api_name,
            "label": api_name,
            "fields": ["Id", "Name", "CreatedDate", "LastModifiedDate"],
            "is_mock": True,
        }

    def list_profiles(self) -> list[str]:
        return list(_MOCK_PROFILES)

    def list_users(self) -> list[dict[str, str]]:
        return [dict(u) for u in _MOCK_USERS]

    def list_licenses(self):
        return [{"Name": "Demo license", "TotalLicenses": 2, "UsedLicenses": 1, "is_mock": True}]

    def list_permission_sets(self):
        return [{"Name": "Demo", "Label": "Demo", "IsOwnedByProfile": False, "is_mock": True}]

    def inspect_permissions(self, name):
        return {"object_permissions": [], "field_permissions": [], "is_mock": True}

    def inspect_profile(self, name):
        return {"Name": name, "is_mock": True}

    def inspect_session_settings(self):
        return {"is_mock": True}

    def execute_operation(self, operation: SalesforceOperation) -> OperationResult:
        """Simulate execution without touching any real Salesforce org."""
        op = operation.operation_type

        if op == OperationType.UNSUPPORTED:
            return OperationResult(
                operation_type=op,
                success=False,
                verified=False,
                message="[MOCK] Operation type is not supported.",
                is_mock=True,
            )

        # Simulate success for all supported mock operations
        message = (
            f"[MOCK] {op.value} on '{operation.target_resource}' "
            "completed successfully (simulated — no real Salesforce change made)."
        )
        return OperationResult(
            operation_type=op,
            success=True,
            verified=True,
            message=message,
            is_mock=True,
        )


class RealSalesforceAdapter(SalesforceAdapter):
    """REST/SOQL and synchronous Metadata API, with independent read-back verification."""

    def __init__(self, sf=None, settings=None):
        from config import get_settings

        self.settings = settings or get_settings()
        self._sf = sf
        self._org = None

    def connect(self) -> bool:
        from simple_salesforce import Salesforce

        if self._sf is not None:
            return True
        self.settings.require_salesforce()
        session = TimeoutSession(self.settings.api_timeout_seconds)
        try:
            if self.settings.salesforce_session_id:
                validate_instance_url(self.settings.salesforce_instance_url)
                sf = Salesforce(
                    session_id=self.settings.salesforce_session_id,
                    instance_url=self.settings.salesforce_instance_url,
                    version=self.settings.salesforce_api_version,
                    session=session,
                )
            else:
                sf = Salesforce(
                    username=self.settings.salesforce_username,
                    password=self.settings.salesforce_password,
                    security_token=self.settings.salesforce_security_token,
                    domain=self.settings.salesforce_domain,
                    version=self.settings.salesforce_api_version,
                    session=session,
                )
            rows = sf.query("SELECT Id, Name, IsSandbox FROM Organization LIMIT 1")["records"]
            if not rows:
                raise ValueError("Organization query returned no rows")
            self._sf = sf
            self._org = rows[0]
            return True
        except Exception as exc:
            raise ConnectionError(
                "Salesforce authentication/read-only check failed. Check credentials, API access, "
                "security token and login/test domain. If password login is blocked, use manual "
                "browser login or an API-enabled OAuth session. " + safe_error(exc)
            ) from None

    @property
    def sf(self):
        self.connect()
        return self._sf

    @property
    def md(self):
        md = self.sf.mdapi
        # simple-salesforce 1.12 uses a separate Zeep transport for SOAP requests.
        md._client.transport.operation_timeout = self.settings.api_timeout_seconds
        md._client.transport.load_timeout = self.settings.api_timeout_seconds
        return md

    def query(self, query):
        return self.sf.query_all(query)["records"]

    def get_org_info(self):
        self.connect()
        row = self._org or self.query("SELECT Id, Name, IsSandbox FROM Organization LIMIT 1")[0]
        return {
            "org_id": row["Id"],
            "org_name": row["Name"],
            "is_sandbox": row.get("IsSandbox", False),
            "is_mock": False,
        }

    def list_objects(self):
        return [s["name"] for s in self.sf.describe()["sobjects"]]

    def describe_object(self, api_name):
        validate_api_name(api_name)
        return getattr(self.sf, api_name).describe()

    def list_profiles(self):
        return self.query("SELECT Id, Name, UserLicenseId FROM Profile ORDER BY Name")

    def list_users(self):
        return self.query(
            "SELECT Id, Username, Name, IsActive, ProfileId, Profile.Name FROM User ORDER BY Username"
        )

    def list_licenses(self):
        return self.query("SELECT Id, Name, TotalLicenses, UsedLicenses, Status FROM UserLicense")

    def list_permission_sets(self):
        return self.query(
            "SELECT Id, Name, Label, IsOwnedByProfile, ProfileId FROM PermissionSet ORDER BY Name"
        )

    def _one(self, query, label):
        rows = self.query(query)
        if len(rows) != 1:
            raise ValueError(
                f"Expected exactly one {label}; found {len(rows)}. Supply an exact identifier."
            )
        return rows[0]

    def _permission_set(self, name):
        return self._one(
            format_soql(
                "SELECT Id, Name, Label, IsOwnedByProfile FROM PermissionSet WHERE Name = {} AND IsOwnedByProfile = false",
                name,
            ),
            "editable permission set",
        )

    def inspect_permissions(self, name):
        ps = self._permission_set(name)
        return self._permissions_for_id(ps["Id"])

    def _permissions_for_id(self, parent_id):
        return {
            "object_permissions": self.query(
                format_soql(
                    "SELECT Id, SobjectType, PermissionsRead, PermissionsCreate, PermissionsEdit, PermissionsDelete, "
                    "PermissionsViewAllRecords, PermissionsModifyAllRecords FROM ObjectPermissions WHERE ParentId = {}",
                    parent_id,
                )
            ),
            "field_permissions": self.query(
                format_soql(
                    "SELECT Id, SobjectType, Field, PermissionsRead, PermissionsEdit FROM FieldPermissions WHERE ParentId = {}",
                    parent_id,
                )
            ),
        }

    def _metadata_read(self, kind, full_name):
        value = serialize_object(getattr(self.md, kind).read([full_name]), target_cls=dict)
        if isinstance(value, list):
            value = value[0] if len(value) == 1 else None
        return value if value and value.get("fullName") else None

    def _profile(self, name):
        profile = self._one(
            format_soql("SELECT Id, Name FROM Profile WHERE Name = {}", name), "profile"
        )
        # Metadata fullName differs from display Name for standard profiles (e.g. Admin).
        md = self.md
        rows = serialize_object(
            md.list_metadata([md.ListMetadataQuery(type="Profile")]), target_cls=dict
        )
        matched = [x for x in rows if x.get("id") == profile["Id"]]
        if len(matched) != 1:
            raise ValueError("Could not resolve profile Metadata API fullName")
        metadata = self._metadata_read("Profile", matched[0]["fullName"])
        if not metadata:
            raise ValueError("Profile metadata could not be read")
        return profile, metadata

    def inspect_profile(self, name):
        profile, metadata = self._profile(name)
        parent = self._one(
            format_soql("SELECT Id FROM PermissionSet WHERE ProfileId = {}", profile["Id"]),
            "profile permission set",
        )
        return {
            "profile": profile,
            "loginHours": metadata.get("loginHours"),
            "loginIpRanges": metadata.get("loginIpRanges"),
            **self._permissions_for_id(parent["Id"]),
        }

    def inspect_session_settings(self):
        # SessionSettings is a nested complex type, not a standalone Metadata component.
        value = self._metadata_read("SecuritySettings", "Security")
        if not value:
            raise ValueError("SecuritySettings is unavailable to this org/session")
        return {
            "sessionSettings": value.get("sessionSettings"),
            "passwordPolicies": value.get("passwordPolicies"),
            "https": "Salesforce enforces HTTPS; the old toggle is deprecated.",
        }

    def planning_details(self, instruction, history=None):
        """Bounded metadata/user directory inspection; never includes credentials."""
        import re

        from planner import normalize_user_history

        text = " ".join(
            [instruction] + [m["content"] for m in normalize_user_history(history)[-2:]]
        )
        normalized = re.sub(r"[^a-z0-9]", "", text.lower())
        details = {"object_details": [], "inspection_notes": []}
        matches = []
        for name in self.list_objects():
            stem = name[:-3] if name.endswith("__c") else name
            token = re.sub(r"[^a-z0-9]", "", stem.lower())
            if token and token in normalized:
                matches.append(name)
        for name in sorted(matches, key=len, reverse=True)[:3]:
            try:
                description = self.describe_object(name)
                fields = sorted(
                    description.get("fields", []),
                    key=lambda f: (f["name"] != "Name", not f["name"].endswith("__c")),
                )[:50]
                item = {
                    "name": name,
                    "fields": [
                        {
                            k: f[k]
                            for k in (
                                "name",
                                "label",
                                "type",
                                "length",
                                "precision",
                                "scale",
                                "referenceTo",
                                "autoNumber",
                            )
                            if k in f
                        }
                        for f in fields
                    ],
                }
                if name.endswith("__c"):
                    metadata = self._metadata_read("CustomObject", name)
                    if metadata:
                        item["nameField"] = {
                            k: v
                            for k, v in (metadata.get("nameField") or {}).items()
                            if k in {"label", "type", "displayFormat", "startingNumber"}
                            and v is not None
                        }
                details["object_details"].append(item)
            except Exception as exc:
                details["inspection_notes"].append(f"Could not inspect {name}: {safe_error(exc)}")
        if any(word in text.lower() for word in ("user", "license", "profile")):
            try:
                details["users"] = [
                    {k: r.get(k) for k in ("Id", "Username", "Name", "IsActive", "ProfileId")}
                    for r in self.list_users()[:100]
                ]
            except Exception as exc:
                details["inspection_notes"].append("User inspection failed: " + safe_error(exc))
            try:
                details["licenses"] = [
                    {k: r.get(k) for k in ("Id", "Name", "TotalLicenses", "UsedLicenses", "Status")}
                    for r in self.list_licenses()[:100]
                ]
            except Exception as exc:
                details["inspection_notes"].append("License inspection failed: " + safe_error(exc))
        if "login" in text.lower() or "profile" in text.lower():
            try:
                details["organization_timezone"] = self.query(
                    "SELECT TimeZoneSidKey FROM Organization"
                )[0]["TimeZoneSidKey"]
                details["profile_details"] = []
                for profile in self.list_profiles():
                    token = re.sub(r"[^a-z0-9]", "", profile["Name"].lower())
                    if token and token in normalized and len(details["profile_details"]) < 3:
                        inspected = self.inspect_profile(profile["Name"])
                        details["profile_details"].append(
                            {
                                "name": profile["Name"],
                                "loginHours": inspected.get("loginHours"),
                                "loginIpRanges": inspected.get("loginIpRanges"),
                            }
                        )
            except Exception as exc:
                details["inspection_notes"].append(
                    "Profile/timezone inspection failed: " + safe_error(exc)
                )
        return details

    def preflight(self, plan):
        """Read-only validation before displaying an executable plan."""
        future_objects = set()
        future_fields = set()
        future_sets = set()
        future_users = set()
        for operation in plan.operations:
            validate_operation(operation)
            self._check_references(
                operation, future_objects, future_fields, future_sets, future_users
            )
            if operation.operation_type == OperationType.CREATE_OBJECT:
                future_objects.add(operation.target_resource)
            elif operation.operation_type == OperationType.CREATE_FIELD:
                future_fields.add(operation.target_resource)
            elif operation.operation_type == OperationType.CREATE_PERMISSION_SET:
                future_sets.add(operation.target_resource)
            elif operation.operation_type == OperationType.CREATE_USER:
                future_users.add(operation.target_resource)

    def _check_references(self, operation, objects=(), fields=(), sets=(), users=()):
        op, target, p = operation.operation_type, operation.target_resource, operation.parameters
        if op == OperationType.DELETE_OBJECT:
            metadata = self._metadata_read("CustomObject", target)
            if not metadata:
                raise ValueError("Custom object not found; no deletion attempted")
            description = self.describe_object(target)
            if description.get("custom") is not True or metadata.get("customSettingsType"):
                raise ValueError("Only unmanaged custom objects can be deleted by this operation")
            count = self.sf.query(f"SELECT COUNT() FROM {target}")["totalSize"]
            if type(count) is not int or count < 0:
                raise ValueError("Could not inspect the object's record count")
            if p.get("expected_record_count") is not None and count != p["expected_record_count"]:
                raise ValueError(
                    "Object record count changed since planning; review a new deletion plan"
                )
            operation.parameters["expected_record_count"] = count
            operation.description = f"DELETE {target}: {count} records and its custom fields/configuration. Data may be permanently lost; recovery is not guaranteed. Dependencies may prevent deletion."
        elif op == OperationType.UPDATE_NAME_FORMAT:
            existing = self._metadata_read("CustomObject", target)
            if not existing or (existing.get("nameField") or {}).get("type") != "AutoNumber":
                raise ValueError(
                    "Format-only update requires an existing AutoNumber Name field; Text fields are preserved"
                )
        elif op == OperationType.UPDATE_USER_PROFILE:
            self._user_profile_change(target, p, execute=False)
        elif op == OperationType.REMOVE_PERMISSION_ASSIGNMENT:
            self._removable_assignment(target, p["username"])
        elif op == OperationType.UPDATE_FIELD:
            self._field_update_payload(target, p)
        elif op == OperationType.UPDATE_NAME_FIELD:
            if not self._metadata_read("CustomObject", target):
                raise ValueError("Object does not exist; use create_object for a new object")
        elif op == OperationType.CLONE_PROFILE:
            _, source = self._profile(p["source_profile"])
            if source.get("fullName") == "Admin" or any(
                x.get("enabled")
                and x.get("name") in {"ModifyAllData", "ViewAllData", "ManageUsers"}
                for x in source.get("userPermissions", [])
            ):
                raise ValueError("Choose a restricted source profile, not an administrator profile")
            if self.query(format_soql("SELECT Id FROM Profile WHERE Name = {}", target)):
                raise ValueError(
                    "Target profile already exists; inspect and use it instead of cloning"
                )
        elif op == OperationType.CONFIGURE_LOGIN_IP_RANGES:
            self._assert_other_profile(target)
        elif op in {
            OperationType.CONFIGURE_PASSWORD_POLICIES,
            OperationType.CONFIGURE_SESSION_SETTINGS,
        }:
            if not self._metadata_read("SecuritySettings", "Security"):
                raise ValueError("Cannot read current org security settings; no update is allowed")
        elif op == OperationType.CREATE_FIELD:
            parent, _ = field_name(target, custom=True)
            if parent not in objects:
                self.describe_object(parent)
            if p.get("referenceTo") and p["referenceTo"] not in objects:
                self.describe_object(p["referenceTo"])
        elif op in {OperationType.CONFIGURE_OBJECT_PERMISSIONS, OperationType.CONFIGURE_FLS}:
            parent = p.get("object") or p["field"].split(".")[0]
            if parent not in objects:
                desc = self.describe_object(parent)
                if op == OperationType.CONFIGURE_FLS and p["field"] not in fields:
                    if not any(f["name"] == p["field"].split(".")[1] for f in desc["fields"]):
                        raise ValueError("Field does not exist")
            elif op == OperationType.CONFIGURE_FLS and p["field"] not in fields:
                raise ValueError("Field must be created before configuring its permissions")
            if p.get("principal_type") == "Profile":
                if op == OperationType.CONFIGURE_FLS:
                    self._fls_profile(target, p)
                else:
                    self._assert_other_profile(target)
            elif target not in sets:
                self._permission_set(target)
        elif op == OperationType.CREATE_USER:
            profile = self._one(
                format_soql("SELECT Id, UserLicenseId FROM Profile WHERE Id = {}", p["ProfileId"]),
                "profile",
            )
            licenses = self._one(
                format_soql(
                    "SELECT Id, TotalLicenses, UsedLicenses FROM UserLicense WHERE Id = {}",
                    profile["UserLicenseId"],
                ),
                "license",
            )
            existing = self.query(
                format_soql("SELECT Id FROM User WHERE Username = {}", p["Username"])
            )
            if (
                p.get("IsActive", True)
                and not existing
                and licenses["UsedLicenses"] >= licenses["TotalLicenses"]
            ):
                raise ValueError("No available licenses for the selected profile")
            desc = self.describe_object("User")
            for field in desc["fields"]:
                if field["name"] in p and field.get("picklistValues"):
                    allowed = {x["value"] for x in field["picklistValues"] if x.get("active")}
                    if p[field["name"]] not in allowed:
                        raise ValueError(f"Invalid User {field['name']}")
        elif op == OperationType.ASSIGN_PERMISSION_SET:
            if target not in sets:
                self._permission_set(target)
            if p["username"] not in users:
                self._one(
                    format_soql(
                        "SELECT Id FROM User WHERE Username = {} AND IsActive = true", p["username"]
                    ),
                    "active user",
                )
        elif op == OperationType.CONFIGURE_LOGIN_HOURS:
            self._assert_other_profile(target)
            profile, _ = self._profile(target)
            # Refuse to restrict the profile of the authenticated user even with confirmation.
            identity = self.sf.restful("chatter/users/me")
            current = self._one(
                format_soql("SELECT ProfileId FROM User WHERE Id = {}", identity["id"]),
                "current user",
            )
            if current["ProfileId"] == profile["Id"]:
                raise ValueError("Refusing to restrict login hours for your own profile")

    def _verified(self, reader, expected):
        import time

        last = None
        for attempt in range(self.settings.verification_attempts):
            try:
                last = reader()
            except Exception:
                # A successful write followed by an unavailable read is unverified.
                last = None
            if contains(last, expected):
                return last
            if attempt + 1 < self.settings.verification_attempts:
                time.sleep(0.4 * (attempt + 1))
        raise VerificationError(
            "Salesforce read-back did not match the requested configuration. "
            "A change may have occurred; inspect Setup before retrying."
        )

    def _create_metadata(self, kind, target, expected):
        existing = self._metadata_read(kind, target)
        if existing:
            if not contains(existing, expected):
                raise ValueError(
                    "Resource already exists with a conflicting definition; no changes made"
                )
            return {"already_exists": True, "actual": existing}
        md_type = getattr(self.md, kind)
        md_type.create([md_type(**expected)])
        return {"actual": self._verified(lambda: self._metadata_read(kind, target), expected)}

    def _create_record(self, kind, payload, lookup):
        existing = self.query(lookup)
        if existing:
            if len(existing) != 1 or not contains(existing[0], payload):
                raise ValueError("Record already exists with conflicting values; no changes made")
            return {"already_exists": True, "actual": existing[0]}
        response = getattr(self.sf, kind).create(payload)
        if not response.get("success") or not response.get("id"):
            raise ValueError("Salesforce rejected record creation")
        actual = self._verified(lambda: getattr(self.sf, kind).get(response["id"]), payload)
        return {"actual": {key: actual.get(key) for key in ["Id", *payload]}}

    def _permission_update(self, operation):
        p, target = operation.parameters, operation.target_resource
        if (
            operation.operation_type == OperationType.CONFIGURE_FLS
            and p["principal_type"] == "Profile"
        ):
            profile_row, profile = self._fls_profile(target, p)
            desired = {"field": p["field"], "readable": p["readable"], "editable": p["editable"]}
            parent = self._one(
                format_soql("SELECT Id FROM PermissionSet WHERE ProfileId = {}", profile_row["Id"]),
                "profile permission set",
            )
            query = format_soql(
                "SELECT Field, PermissionsRead, PermissionsEdit FROM FieldPermissions "
                "WHERE ParentId = {} AND Field = {}",
                parent["Id"],
                p["field"],
            )
            expected = {
                "Field": p["field"],
                "PermissionsRead": p["readable"],
                "PermissionsEdit": p["editable"],
            }
            existing = self._permission_rows(query, expected)
            if contains(existing, [expected]):
                return {
                    "already_exists": True,
                    "actual": existing,
                    "scope": "Profile only; not effective access.",
                }
            # A partial Profile update changes only the named field permission.
            md = self.md
            md.Profile.update(
                [md.Profile(fullName=profile["fullName"], fieldPermissions=[desired])]
            )
            actual = self._verified(
                lambda: self._permission_rows(query, expected),
                [expected],
            )
            return {
                "actual": {"fieldPermissions": actual},
                "scope": "Profile only. Other permission sets can still grant access; this does not prove effective user access.",
            }
        if (
            operation.operation_type == OperationType.CONFIGURE_OBJECT_PERMISSIONS
            and p["principal_type"] == "Profile"
        ):
            profile_row, profile = self._profile(target)
            self._assert_other_profile(target)
            mapping = {
                "PermissionsRead": "allowRead",
                "PermissionsCreate": "allowCreate",
                "PermissionsEdit": "allowEdit",
                "PermissionsDelete": "allowDelete",
                "PermissionsViewAllRecords": "viewAllRecords",
                "PermissionsModifyAllRecords": "modifyAllRecords",
            }
            desired = {"object": p["object"], **{v: p[k] for k, v in mapping.items()}}
            parent = self._one(
                format_soql("SELECT Id FROM PermissionSet WHERE ProfileId = {}", profile_row["Id"]),
                "profile permission set",
            )
            expected = {"SobjectType": p["object"], **{k: p[k] for k in mapping}}
            query = format_soql(
                f"SELECT {', '.join(expected)} FROM ObjectPermissions WHERE ParentId = {{}} AND SobjectType = {{}}",
                parent["Id"],
                p["object"],
            )
            existing = self._permission_rows(query, expected)
            if contains(existing, [expected]):
                return {
                    "already_exists": True,
                    "actual": existing,
                    "scope": "Profile only; not effective access.",
                }
            md = self.md
            md.Profile.update(
                [md.Profile(fullName=profile["fullName"], objectPermissions=[desired])]
            )
            return {
                "actual": self._verified(
                    lambda: self._permission_rows(query, expected), [expected]
                ),
                "scope": "Profile grants only; permission sets can add access.",
            }
        ps = self._permission_set(target)
        if operation.operation_type == OperationType.CONFIGURE_FLS:
            kind = "FieldPermissions"
            key = "Field"
            value = p["field"]
            desired = {
                "SobjectType": value.split(".")[0],
                "Field": value,
                "PermissionsRead": p["readable"],
                "PermissionsEdit": p["editable"],
            }
        else:
            kind, key, value = "ObjectPermissions", "SobjectType", p["object"]
            desired = {
                "SobjectType": value,
                **{k: v for k, v in p.items() if k not in {"object", "principal_type"}},
            }
        query = format_soql(
            f"SELECT Id, {', '.join(desired)} FROM {kind} WHERE ParentId = {{}} AND {key} = {{}}",
            ps["Id"],
            value,
        )
        existing = self.query(query)
        if len(existing) > 1:
            raise ValueError("Ambiguous permissions records")
        if existing:
            if contains(existing[0], desired):
                return {"already_exists": True, "actual": existing[0]}
            status = getattr(self.sf, kind).update(existing[0]["Id"], desired)
            if status != 204:
                raise ValueError("Salesforce rejected permission update")
        else:
            if not any(value for key, value in desired.items() if key.startswith("Permissions")):
                return {
                    "already_exists": True,
                    "actual": [],
                    "scope": "No grants on the named permission set.",
                }
            response = getattr(self.sf, kind).create({"ParentId": ps["Id"], **desired})
            if not response.get("success"):
                raise ValueError("Salesforce rejected permission creation")
        return {
            "actual": self._verified(lambda: self._permission_rows(query, desired), [desired]),
            "scope": "Named permission set only; effective access can come from other grants.",
        }

    def _permission_rows(self, query, expected):
        rows = self.query(query)
        # Salesforce may omit permission rows when all grants are false.
        # Absence confirms no grant from this parent, not effective user access.
        if not rows and not any(v for k, v in expected.items() if k.startswith("Permissions")):
            return [dict(expected)]
        return rows

    def _assert_other_profile(self, name):
        profile, metadata = self._profile(name)
        if metadata.get("fullName") == "Admin" or name == "System Administrator":
            raise ValueError("System Administrator access is protected")
        identity = self.sf.restful("chatter/users/me")
        current = self._one(
            format_soql("SELECT ProfileId FROM User WHERE Id = {}", identity["id"]), "current user"
        )
        if current["ProfileId"] == profile["Id"]:
            raise ValueError("Refusing to restrict or replace grants on your own profile")
        return profile, metadata

    def _fls_profile(self, name, parameters):
        # Allow strictly additive administrator field grants, never revocation.
        if parameters["readable"] is True and parameters["editable"] is True:
            return self._profile(name)
        return self._assert_other_profile(name)

    def _non_admin_user(self, username, allow_admin_reassignment=False):
        from security_inspection import user_row

        user = user_row(self, username)
        if not user.get("IsActive"):
            raise ValueError("User must be active; activation is not performed")
        identity = self.sf.restful("chatter/users/me")
        if user["Id"] == identity["id"]:
            raise ValueError("Cannot change the connected administrator")
        sources = self.query(
            format_soql(
                "SELECT Id, PermissionsModifyAllData, PermissionsManageUsers FROM PermissionSet WHERE ProfileId = {}",
                user["ProfileId"],
            )
        )
        assignments = self.query(
            format_soql(
                "SELECT Id FROM PermissionSetAssignment WHERE AssigneeId = {} AND IsActive = true "
                "AND (PermissionSet.PermissionsModifyAllData = true OR PermissionSet.PermissionsManageUsers = true)",
                user["Id"],
            )
        )
        if not sources:
            raise ValueError("Cannot establish administrative grants; preserve access")
        administrative = (
            any(
                r.get("PermissionsModifyAllData") or r.get("PermissionsManageUsers")
                for r in sources
            )
            or assignments
        )
        if administrative:
            if not allow_admin_reassignment:
                raise ValueError(
                    "NEEDS INPUT: this user is an administrator. Explicitly confirm allow_admin_reassignment=true to repurpose this account; the connected administrator remains protected"
                )
            current = self._one(
                format_soql("SELECT ProfileId FROM User WHERE Id = {}", identity["id"]),
                "connected administrator",
            )
            retained = self.query(
                format_soql(
                    "SELECT PermissionsModifyAllData, PermissionsManageUsers FROM PermissionSet WHERE ProfileId = {}",
                    current["ProfileId"],
                )
            )
            if not retained or not any(
                r.get("PermissionsModifyAllData") and r.get("PermissionsManageUsers")
                for r in retained
            ):
                raise ValueError(
                    "Cannot verify retained administrator access; reassignment blocked"
                )
            if assignments:
                raise ValueError(
                    "Existing assignments grant administrator access; review them before repurposing this user"
                )
        return user

    def _user_profile_change(self, username, parameters, execute=False):
        user = self._non_admin_user(
            username, allow_admin_reassignment=parameters.get("allow_admin_reassignment", False)
        )
        profile = self._one(
            format_soql(
                "SELECT Id, Name, UserLicenseId FROM Profile WHERE Name = {}",
                parameters["profile_name"],
            ),
            "target profile",
        )
        self._assert_other_profile(profile["Name"])
        if profile["UserLicenseId"] != user["Profile"]["UserLicenseId"]:
            raise ValueError(
                "Profile license differs from the existing user's license; no license migration allowed"
            )
        if user["ProfileId"] == profile["Id"]:
            return {
                "already_exists": True,
                "actual": {"Id": user["Id"], "ProfileId": profile["Id"]},
            }
        if not execute:
            return {}
        if self.sf.User.update(user["Id"], {"ProfileId": profile["Id"]}) != 204:
            raise ValueError("Salesforce rejected profile reassignment")
        actual = self._verified(lambda: self.sf.User.get(user["Id"]), {"ProfileId": profile["Id"]})
        return {
            "actual": {"Id": user["Id"], "ProfileId": actual["ProfileId"]},
            "scope": "Profile assignment verified; permission sets may add access.",
        }

    def _removable_assignment(self, assignment_id, username):
        user = self._non_admin_user(username)
        rows = self.query(
            format_soql(
                "SELECT Id, AssigneeId, PermissionSetId, PermissionSetGroupId FROM PermissionSetAssignment WHERE Id = {}",
                assignment_id,
            )
        )
        if len(rows) > 1 or (rows and rows[0]["AssigneeId"] != user["Id"]):
            raise ValueError("Assignment does not belong to the named user")
        return rows

    def _field_update_payload(self, target, p):
        existing = self._metadata_read("CustomField", target)
        if not existing:
            raise ValueError("Field missing; create it first")
        if existing.get("type") != p["type"]:
            raise NotImplementedError(
                "Field type conversion is unsupported; existing data is preserved"
            )
        expected = self._field_payload(target, p)
        if p["type"] == "Lookup" and existing.get("referenceTo") != p["referenceTo"]:
            raise ValueError("Cannot change a lookup's related object")
        if p["type"] in {"Text", "LongTextArea"} and p["length"] < (existing.get("length") or 0):
            raise ValueError("Shrinking existing fields could truncate data; unsupported")
        if p["type"] in {"Number", "Currency"} and any(
            p[k] < (existing.get(k) or 0) for k in ("precision", "scale")
        ):
            raise ValueError("Reducing precision/scale could lose data; unsupported")
        if p["type"] == "Picklist":
            value_set = existing.get("valueSet") or {}
            if value_set.get("valueSetName"):
                raise NotImplementedError("Global value set updates are unsupported")
            values = (value_set.get("valueSetDefinition") or {}).get("value") or []
            if any(v["fullName"] not in p["values"] for v in values):
                raise ValueError("Removing existing picklist values is unsupported; preserve data")
            previous = {v["fullName"]: v for v in values}
            for value in expected["valueSet"]["valueSetDefinition"]["value"]:
                if value["fullName"] in previous:
                    value["default"] = bool(previous[value["fullName"]].get("default"))
        return existing, expected

    @staticmethod
    def _field_payload(target, p):
        expected = {"fullName": target, **p}
        if p["type"] == "Picklist":
            values = expected.pop("values")
            expected["valueSet"] = {
                "restricted": True,
                "valueSetDefinition": {
                    "sorted": False,
                    "value": [{"fullName": v, "label": v, "default": False} for v in values],
                },
            }
        if p["type"] == "Checkbox":
            expected["defaultValue"] = str(p["defaultValue"]).lower()
        if p["type"] == "Lookup":
            expected["deleteConstraint"] = "SetNull"
        return expected

    def _update_name_field(self, target, parameters):
        from copy import deepcopy

        existing = self._metadata_read("CustomObject", target)
        if not existing:
            raise ValueError("Custom object not found")
        if contains(existing.get("nameField"), parameters):
            return {"already_exists": True, "actual": existing["nameField"]}
        payload = deepcopy(existing)
        # Full CustomObject read-modify-write preserves its other configuration.
        payload["nameField"] = {**(payload.get("nameField") or {}), **parameters}
        if parameters.get("type") == "Text":
            payload["nameField"].pop("displayFormat", None)
            payload["nameField"].pop("startingNumber", None)
        md = self.md
        md.CustomObject.update([md.CustomObject(**prune_none(payload))])
        actual = self._verified(
            lambda: self._metadata_read("CustomObject", target), {"nameField": parameters}
        )
        return {
            "actual": actual["nameField"],
            "scope": "Name metadata verified. Existing record names were not renumbered by this tool.",
        }

    def _clone_profile(self, target, parameters):
        from copy import deepcopy

        _, source = self._profile(parameters["source_profile"])
        if self.query(format_soql("SELECT Id FROM Profile WHERE Name = {}", target)):
            raise ValueError("Target profile already exists; no overwrite performed")
        payload = prune_none(deepcopy(source))
        payload["fullName"] = target
        payload["custom"] = True
        md = self.md
        md.Profile.create([md.Profile(**payload)])
        actual = self._verified(lambda: self._metadata_read("Profile", target), payload)
        return {
            "actual": {"fullName": actual["fullName"], "custom": actual.get("custom")},
            "scope": "Cloned and verified metadata returned by Salesforce. Inspect the resulting profile and effective access before assigning users.",
        }

    def _update_security(self, kind, parameters):
        from copy import deepcopy

        current = self._metadata_read("SecuritySettings", "Security")
        if not current:
            raise ValueError("Could not inspect SecuritySettings")
        key = (
            "passwordPolicies"
            if kind == OperationType.CONFIGURE_PASSWORD_POLICIES
            else "sessionSettings"
        )
        changes = dict(parameters)
        if key == "passwordPolicies":
            for field in ["minimumPasswordLength", "historyRestriction"]:
                changes[field] = str(changes[field])
        if contains(current.get(key), changes):
            return {"already_exists": True, "actual": changes}
        payload = deepcopy(current)
        payload[key] = {**(current.get(key) or {}), **changes}
        md = self.md
        md.SecuritySettings.update([md.SecuritySettings(**prune_none(payload))])
        actual = self._verified(
            lambda: self._metadata_read("SecuritySettings", "Security"), {key: changes}
        )
        return {
            "actual": {k: actual[key].get(k) for k in changes},
            "scope": "Org-wide settings verified. Profile overrides and real login behavior require separate testing.",
        }

    def execute_operation(self, operation):
        kind = operation.operation_type
        try:
            validate_operation(operation)
            kind = operation.operation_type
            self._check_references(operation)
            p, target = operation.parameters, operation.target_resource
            readers = {
                OperationType.LIST_OBJECTS: self.list_objects,
                OperationType.LIST_USERS: self.list_users,
                OperationType.LIST_PROFILES: self.list_profiles,
                OperationType.LIST_LICENSES: self.list_licenses,
                OperationType.LIST_PERMISSION_SETS: self.list_permission_sets,
                OperationType.DESCRIBE_OBJECT: lambda: self.describe_object(target),
                OperationType.INSPECT_PERMISSIONS: lambda: self.inspect_permissions(target),
                OperationType.INSPECT_PROFILE: lambda: self.inspect_profile(target),
                OperationType.INSPECT_SESSION_SETTINGS: self.inspect_session_settings,
            }
            if kind == OperationType.DELETE_OBJECT:
                self.md.CustomObject.delete([target])
                actual = self._verified(
                    lambda: {
                        "absent": self._metadata_read("CustomObject", target) is None
                        and target not in self.list_objects()
                    },
                    {"absent": True},
                )
                data = {
                    "actual": actual,
                    "scope": "Object absent from active Metadata API and object catalog. No recovery or backup is promised.",
                }
            elif kind == OperationType.INSPECT_SECURITY_POC:
                from security_inspection import inspect_poc

                data = {"records": inspect_poc(self)}
            elif kind == OperationType.INSPECT_USER_ACCESS:
                from security_inspection import inspect_user_access

                data = {"records": inspect_user_access(self, target, **p)}
            elif kind == OperationType.UPDATE_USER_PROFILE:
                data = self._user_profile_change(target, p, execute=True)
            elif kind == OperationType.REMOVE_PERMISSION_ASSIGNMENT:
                existing = self._removable_assignment(target, p["username"])
                if existing and self.sf.PermissionSetAssignment.delete(target) != 204:
                    raise ValueError("Salesforce rejected removal of assignment")
                actual = self._verified(
                    lambda: self._removable_assignment(target, p["username"]), []
                )
                if actual:
                    raise VerificationError("Assignment still present after removal")
                data = {
                    "already_exists": not existing,
                    "actual": actual,
                    "scope": "Assignment removed; permission set/group preserved. Recheck effective access.",
                }
            elif kind == OperationType.UPDATE_FIELD:
                existing, expected = self._field_update_payload(target, p)
                if contains(existing, expected):
                    data = {"already_exists": True, "actual": existing}
                else:
                    payload = prune_none({**existing, **expected})
                    md = self.md
                    md.CustomField.update([md.CustomField(**payload)])
                    data = {
                        "actual": self._verified(
                            lambda: self._metadata_read("CustomField", target), expected
                        )
                    }
            elif kind in {OperationType.UPDATE_NAME_FIELD, OperationType.UPDATE_NAME_FORMAT}:
                data = self._update_name_field(target, p)
            elif kind == OperationType.CLONE_PROFILE:
                data = self._clone_profile(target, p)
            elif kind in {
                OperationType.CONFIGURE_PASSWORD_POLICIES,
                OperationType.CONFIGURE_SESSION_SETTINGS,
            }:
                data = self._update_security(kind, p)
            elif kind == OperationType.CONFIGURE_LOGIN_IP_RANGES:
                _, profile = self._assert_other_profile(target)
                md = self.md
                md.Profile.update(
                    [md.Profile(fullName=profile["fullName"], loginIpRanges=p["ranges"])]
                )
                actual = self._verified(
                    lambda: self._metadata_read("Profile", profile["fullName"]),
                    {"loginIpRanges": p["ranges"]},
                )
                if len(actual.get("loginIpRanges") or []) != len(p["ranges"]):
                    raise VerificationError(
                        "Read-back has additional IP ranges; exact restriction is unverified"
                    )
                data = {
                    "actual": actual["loginIpRanges"],
                    "scope": "Profile IP ranges replaced and verified; test actual login manually.",
                }
            elif kind in readers:
                data = {"records": readers[kind]()}
            elif kind == OperationType.CREATE_OBJECT:
                expected = {
                    "fullName": target,
                    **p,
                    "deploymentStatus": "Deployed",
                }
                data = self._create_metadata("CustomObject", target, expected)
            elif kind == OperationType.CREATE_FIELD:
                expected = {"fullName": target, **p}
                if p["type"] == "Picklist":
                    values = expected.pop("values")
                    expected["valueSet"] = {
                        "restricted": True,
                        "valueSetDefinition": {
                            "sorted": False,
                            "value": [
                                {"fullName": v, "label": v, "default": False} for v in values
                            ],
                        },
                    }
                if p["type"] == "Checkbox":
                    expected["defaultValue"] = str(p["defaultValue"]).lower()
                if p["type"] == "Lookup":
                    expected["deleteConstraint"] = "SetNull"
                data = self._create_metadata("CustomField", target, expected)
            elif kind == OperationType.CREATE_PERMISSION_SET:
                payload = {"Name": target, "Label": p["label"], "Description": p["description"]}
                if not payload["Description"]:
                    del payload["Description"]
                data = self._create_record(
                    "PermissionSet",
                    payload,
                    format_soql(
                        "SELECT Id, Name, Label, Description FROM PermissionSet WHERE Name = {} AND IsOwnedByProfile = false",
                        target,
                    ),
                )
            elif kind == OperationType.CREATE_USER:
                data = self._create_record(
                    "User",
                    p,
                    format_soql(
                        f"SELECT Id, {', '.join(p)} FROM User WHERE Username = {{}}", p["Username"]
                    ),
                )
            elif kind == OperationType.ASSIGN_PERMISSION_SET:
                ps = self._permission_set(target)
                user = self._one(
                    format_soql(
                        "SELECT Id FROM User WHERE Username = {} AND IsActive = true", p["username"]
                    ),
                    "user",
                )
                payload = {"AssigneeId": user["Id"], "PermissionSetId": ps["Id"]}
                data = self._create_record(
                    "PermissionSetAssignment",
                    payload,
                    format_soql(
                        "SELECT Id, AssigneeId, PermissionSetId FROM PermissionSetAssignment WHERE AssigneeId = {} AND PermissionSetId = {}",
                        user["Id"],
                        ps["Id"],
                    ),
                )
            elif kind in {OperationType.CONFIGURE_OBJECT_PERMISSIONS, OperationType.CONFIGURE_FLS}:
                data = self._permission_update(operation)
            elif kind == OperationType.CONFIGURE_LOGIN_HOURS:
                _, profile = self._profile(target)
                hours = {k: str(v) for k, v in p.items()}
                md = self.md
                if contains(profile.get("loginHours"), hours):
                    data = {"already_exists": True, "actual": hours}
                else:
                    md.Profile.update([md.Profile(fullName=profile["fullName"], loginHours=hours)])
                    data = {
                        "actual": self._verified(
                            lambda: self._metadata_read("Profile", profile["fullName"]),
                            {"loginHours": hours},
                        )
                    }
            else:
                raise NotImplementedError(f"Unsupported: {kind.value}")
            if kind in {OperationType.INSPECT_SECURITY_POC, OperationType.INSPECT_USER_ACCESS}:
                checks = data["records"].get("checks", [])
                failed = any(c.get("status") == "FAILED" for c in checks)
                unavailable = kind == OperationType.INSPECT_USER_ACCESS and any(
                    c.get("status") == "MANUAL VERIFICATION" for c in checks
                )
                return OperationResult(
                    operation_type=kind,
                    success=not failed and not unavailable,
                    verified=not failed and not unavailable,
                    is_mock=failed or unavailable,
                    outcome="failed" if failed else ("unverified" if unavailable else "verified"),
                    message="Inspection finished; review individual checks. No login test was performed.",
                    data=json_safe(data),
                )
            return OperationResult(
                operation_type=kind,
                success=True,
                verified=True,
                is_mock=False,
                outcome="already_configured" if data.get("already_exists") else "verified",
                message=f"{'Already configured' if data.get('already_exists') else 'Verified'} {kind.value}: {target}",
                data=json_safe(data),
            )
        except Exception as exc:
            outcome = (
                "unsupported"
                if isinstance(exc, NotImplementedError)
                else ("unverified" if isinstance(exc, VerificationError) else "failed")
            )
            return OperationResult(
                operation_type=kind,
                success=False,
                verified=False,
                is_mock=True,
                outcome=outcome,
                message=f"{outcome.title()}: {operation.target_resource}",
                error=safe_error(exc),
            )


class VerificationError(RuntimeError):
    pass


def contains(actual, expected):
    """Compare every requested property, matching metadata list entries by content."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            contains(actual.get(k), v)
            and (k != "value" or not isinstance(v, list) or len(actual[k]) == len(v))
            for k, v in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and all(
            any(contains(a, e) for a in actual) for e in expected
        )
    return actual == expected


def json_safe(value):
    import json

    return json.loads(json.dumps(value, default=str))


@lru_cache(maxsize=1)
def _real_adapter():
    return RealSalesforceAdapter()


_manual_adapter = None


def set_session_adapter(adapter):
    """Install an authenticated, memory-only browser session; never checkpoint credentials."""
    global _manual_adapter
    _manual_adapter = adapter


def get_adapter(mock: bool = False) -> SalesforceAdapter:
    if mock:
        return MockSalesforceAdapter()
    return _manual_adapter if _manual_adapter is not None else _real_adapter()


def prune_none(value):
    if isinstance(value, dict):
        return {k: prune_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [prune_none(v) for v in value]
    return value
