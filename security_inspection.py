"""Read-only POC inventory and Salesforce-computed access; no inferred login success."""

from simple_salesforce.format import format_soql

from config import safe_error

POC_OBJECTS = ["Account", "Contact", "Opportunity", "Membership_Transaction__c"]
POC_FIELDS = [
    "Name",
    "Member__c",
    "Transaction_Amount__c",
    "Payment_Status__c",
    "Payment_Reference__c",
    "Internal_Finance_Notes__c",
]


def select(row, keys):
    return {k: row.get(k) for k in keys}


def user_row(adapter, username):
    return adapter._one(
        format_soql(
            "SELECT Id, Username, IsActive, ProfileId, Profile.Name, Profile.UserLicenseId "
            "FROM User WHERE Username = {}",
            username,
        ),
        "user",
    )


def assignment_sources(adapter, user):
    """Report all assigned sources, including groups, without summing/misapplying muting."""
    assignments = adapter.query(
        format_soql(
            "SELECT Id, PermissionSetId, PermissionSetGroupId, IsActive, ExpirationDate "
            "FROM PermissionSetAssignment WHERE AssigneeId = {}",
            user["Id"],
        )
    )
    parents = adapter.query(
        format_soql("SELECT Id, Name FROM PermissionSet WHERE ProfileId = {}", user["ProfileId"])
    )
    ids = {r["Id"] for r in parents} | {
        r["PermissionSetId"] for r in assignments if r.get("PermissionSetId")
    }
    sources = []
    for parent in sorted(ids):
        header = adapter._one(
            format_soql(
                "SELECT Id, Name, Type, PermissionsModifyAllData, PermissionsViewAllData "
                "FROM PermissionSet WHERE Id = {}",
                parent,
            ),
            "permission source",
        )
        permissions = adapter._permissions_for_id(parent)
        sources.append(
            {
                **select(
                    header,
                    ("Id", "Name", "Type", "PermissionsModifyAllData", "PermissionsViewAllData"),
                ),
                "object_permissions": [
                    select(
                        r,
                        (
                            "SobjectType",
                            "PermissionsRead",
                            "PermissionsCreate",
                            "PermissionsEdit",
                            "PermissionsDelete",
                            "PermissionsViewAllRecords",
                            "PermissionsModifyAllRecords",
                        ),
                    )
                    for r in permissions["object_permissions"]
                    if r.get("SobjectType") in POC_OBJECTS
                ],
                "field_permissions": [
                    select(r, ("Field", "PermissionsRead", "PermissionsEdit"))
                    for r in permissions["field_permissions"]
                    if r.get("SobjectType") == "Membership_Transaction__c"
                ],
            }
        )
    groups = []
    for gid in sorted(
        {r["PermissionSetGroupId"] for r in assignments if r.get("PermissionSetGroupId")}
    ):
        group = adapter._one(
            format_soql(
                "SELECT Id, DeveloperName, Status FROM PermissionSetGroup WHERE Id = {}", gid
            ),
            "permission set group",
        )
        components = adapter.query(
            format_soql(
                "SELECT PermissionSetId FROM PermissionSetGroupComponent WHERE PermissionSetGroupId = {}",
                gid,
            )
        )
        groups.append(
            {
                **select(group, ("Id", "DeveloperName", "Status")),
                "components": [r["PermissionSetId"] for r in components],
            }
        )
    return {
        "assignments": [
            select(
                r, ("Id", "PermissionSetId", "PermissionSetGroupId", "IsActive", "ExpirationDate")
            )
            for r in assignments
        ],
        "sources": sources,
        "groups": groups,
        "scope": "Source inventory only. Group muting and session activation must not be approximated by OR-ing these grants.",
    }


def inspect_user_access(adapter, username, objects, fields):
    """Read Salesforce-computed flags for the explicit user, never admin describe flags."""
    user = user_row(adapter, username)
    result = {
        "user": select(user, ("Id", "Username", "IsActive", "ProfileId")),
        "objects": {},
        "fields": {},
        "checks": [],
        "login_test": "MANUAL VERIFICATION — requires an authorized user session; no login test performed.",
    }
    try:
        result["permission_sources"] = assignment_sources(adapter, user)
    except Exception as exc:
        result["checks"].append(
            {
                "status": "MANUAL VERIFICATION",
                "task": "Permission sources",
                "error": safe_error(exc),
            }
        )
    for name in objects:
        _access_query(
            adapter,
            result,
            "objects",
            name,
            user["Id"],
            ("IsReadable", "IsCreatable", "IsEditable", "IsDeletable"),
        )
    for name in fields:
        _access_query(adapter, result, "fields", name, user["Id"], ("IsAccessible", "IsUpdatable"))
    # The POC matrix is deterministic; returned flags alone are not a passing test.
    role = (user.get("Profile") or {}).get("Name")
    if role in {"Membership User", "Finance User"}:
        finance = role == "Finance User"
        matrix = {
            "Account": (True, False, not finance, False),
            "Contact": (True, False, not finance, False),
            "Opportunity": (True, False, finance, False),
            "Membership_Transaction__c": (True, finance, finance, finance),
        }
        for obj, actual in result["objects"].items():
            if obj in matrix:
                expected = dict(
                    zip(("IsReadable", "IsCreatable", "IsEditable", "IsDeletable"), matrix[obj])
                )
                result["checks"].append(
                    {
                        "task": obj + " POC CRUD",
                        "status": "VERIFIED" if actual == expected else "FAILED",
                        "expected": expected,
                        "actual": actual,
                    }
                )
        for name, actual in result["fields"].items():
            if name.startswith("Membership_Transaction__c."):
                field = name.split(".")[1]
                if field in POC_FIELDS:
                    expected = {
                        "IsAccessible": finance
                        or field not in {"Payment_Reference__c", "Internal_Finance_Notes__c"},
                        "IsUpdatable": finance and field not in {"Name", "Member__c"},
                    }
                    result["checks"].append(
                        {
                            "task": name + " POC FLS",
                            "status": "VERIFIED" if actual == expected else "FAILED",
                            "expected": expected,
                            "actual": actual,
                        }
                    )
    return result


def _definition_id(adapter, query):
    response = adapter.sf.toolingexecute("query", params={"q": query})
    rows = response.get("records", [])
    if (
        len(rows) != 1
        or response.get("done") is not True
        or not isinstance(rows[0].get("DurableId"), str)
    ):
        raise ValueError("Could not uniquely resolve Salesforce metadata identity")
    return rows[0]["DurableId"]


def _access_query(adapter, result, section, name, user_id, flags):
    try:
        obj = name.split(".")[0]
        entity_id = _definition_id(
            adapter,
            format_soql("SELECT DurableId FROM EntityDefinition WHERE QualifiedApiName = {}", obj),
        )
        identifiers = {"EntityDefinitionId": entity_id}
        if section == "fields":
            field_id = _definition_id(
                adapter,
                format_soql(
                    "SELECT DurableId FROM FieldDefinition WHERE EntityDefinitionId = {} AND QualifiedApiName = {}",
                    entity_id,
                    name.split(".")[1],
                ),
            )
            identifiers["FieldDefinitionId"] = field_id
            kind, filter_key, filter_value = "UserFieldAccess", "FieldDefinitionId", field_id
        else:
            kind, filter_key, filter_value = "UserEntityAccess", "EntityDefinitionId", entity_id
        query = format_soql(
            f"SELECT UserId, {', '.join(identifiers)}, {', '.join(flags)} FROM {kind} WHERE UserId = {{}} AND {filter_key} = {{}}",
            user_id,
            filter_value,
        )
        response = adapter.sf.toolingexecute("query", params={"q": query})
        rows = response.get("records", [])
        if len(rows) != 1 or response.get("done") is not True:
            raise ValueError("No unique complete effective-access result returned")
        row = rows[0]
        if row.get("UserId") != user_id or any(type(row.get(f)) is not bool for f in flags):
            raise ValueError("Effective-access response has wrong user or incomplete flags")
        if any(row.get(key) != value for key, value in identifiers.items()):
            raise ValueError("Effective-access response has wrong object/field identity")
        result[section][name] = {f: row[f] for f in flags}
        result["checks"].append(
            {
                "status": "VERIFIED",
                "task": name,
                "scope": "Salesforce returned access flags, not a UI/API login test.",
            }
        )
    except Exception as exc:
        result["checks"].append(
            {"status": "MANUAL VERIFICATION", "task": name, "error": safe_error(exc)}
        )


def inspect_poc(adapter):
    """All values are selected explicitly; never include raw session or authentication data."""
    from time import monotonic

    deadline = monotonic() + 90
    result = {"checks": [], "objects": {}, "profiles": {}, "users": [], "licenses": []}

    def read(label, fn):
        try:
            if monotonic() > deadline:
                raise TimeoutError(
                    "Inspection time budget reached; retry this stage before dependent writes"
                )
            value = fn()
            result["checks"].append(
                {"status": "VERIFIED", "task": label, "scope": "Inspection only"}
            )
            return value
        except Exception as exc:
            result["checks"].append({"status": "FAILED", "task": label, "error": safe_error(exc)})
            return None

    result["organization"] = read(
        "Organization and timezone",
        lambda: select(
            adapter.query("SELECT Id, Name, TimeZoneSidKey FROM Organization")[0],
            ("Id", "Name", "TimeZoneSidKey"),
        ),
    )
    result["current_user_id"] = read(
        "Connected administrator identity", lambda: adapter.sf.restful("chatter/users/me")["id"]
    )
    result["licenses"] = (
        read(
            "Licenses",
            lambda: [
                select(r, ("Id", "Name", "TotalLicenses", "UsedLicenses", "Status"))
                for r in adapter.list_licenses()
            ],
        )
        or []
    )
    users = read("Users", adapter.list_users)
    if users is not None:
        result["users"] = [
            select(r, ("Id", "Username", "Name", "IsActive", "ProfileId")) for r in users[:100]
        ]
        result["users_truncated"] = len(users) > 100
    profiles = read("Profile license catalog", adapter.list_profiles) or []
    result["profile_catalog"] = [select(r, ("Id", "Name", "UserLicenseId")) for r in profiles[:100]]
    relevant_ids = {u["ProfileId"] for u in result["users"] if u.get("IsActive")}
    names = {
        p["Name"]
        for p in profiles
        if p["Id"] in relevant_ids
        or p["Name"]
        in {
            "Membership User",
            "Finance User",
            "Minimum Access - Salesforce",
            "System Administrator",
        }
    }
    for name in sorted(names)[:10]:
        value = read("Profile " + name, lambda name=name: adapter.inspect_profile(name))
        if value:
            result["profiles"][name] = {
                "loginHours": value["loginHours"],
                "loginIpRanges": value["loginIpRanges"],
                "object_permissions": [
                    select(
                        r,
                        (
                            "SobjectType",
                            "PermissionsRead",
                            "PermissionsCreate",
                            "PermissionsEdit",
                            "PermissionsDelete",
                            "PermissionsViewAllRecords",
                            "PermissionsModifyAllRecords",
                        ),
                    )
                    for r in value["object_permissions"]
                    if r.get("SobjectType") in POC_OBJECTS
                ],
                "field_permissions": [
                    select(r, ("Field", "PermissionsRead", "PermissionsEdit"))
                    for r in value["field_permissions"]
                    if r.get("SobjectType") == "Membership_Transaction__c"
                ],
            }
    catalog = read("Object catalog", adapter.list_objects)
    if catalog is not None:
        for name in POC_OBJECTS:
            if name not in catalog:
                result["objects"][name] = {"exists": False}
                continue
            description = read(name + " fields", lambda name=name: adapter.describe_object(name))
            if description:
                result["objects"][name] = {
                    "exists": True,
                    "fields": [
                        select(
                            f,
                            (
                                "name",
                                "label",
                                "type",
                                "length",
                                "precision",
                                "scale",
                                "referenceTo",
                                "autoNumber",
                            ),
                        )
                        for f in description.get("fields", [])
                        if f["name"] in POC_FIELDS
                    ],
                }
            if name == "Membership_Transaction__c":
                metadata = read(
                    name + " metadata", lambda: adapter._metadata_read("CustomObject", name)
                )
                if metadata:
                    result["objects"].setdefault(name, {"exists": True})["nameField"] = select(
                        metadata.get("nameField") or {},
                        ("label", "type", "displayFormat", "startingNumber"),
                    )
                result["field_metadata"] = {}
                for field in POC_FIELDS[1:]:
                    value = read(
                        field + " metadata",
                        lambda field=field: adapter._metadata_read(
                            "CustomField", name + "." + field
                        ),
                    )
                    result["field_metadata"][field] = (
                        select(
                            value,
                            (
                                "fullName",
                                "label",
                                "type",
                                "length",
                                "precision",
                                "scale",
                                "referenceTo",
                                "relationshipName",
                                "relationshipLabel",
                                "visibleLines",
                                "valueSet",
                            ),
                        )
                        if value
                        else None
                    )
    security = read("Organization security", adapter.inspect_session_settings)
    if security:
        result["security"] = {
            "passwordPolicies": select(
                security.get("passwordPolicies") or {},
                (
                    "minimumPasswordLength",
                    "complexity",
                    "expiration",
                    "historyRestriction",
                    "maxLoginAttempts",
                    "lockoutInterval",
                ),
            ),
            "sessionSettings": select(
                security.get("sessionSettings") or {},
                (
                    "sessionTimeout",
                    "requireHttpOnly",
                    "lockSessionsToIp",
                    "forceLogoutOnSessionTimeout",
                ),
            ),
        }
    result["user_sources"] = {}
    for user in result["users"]:
        if (
            user.get("IsActive")
            and user["Id"] != result.get("current_user_id")
            and len(result["user_sources"]) < 5
        ):
            result["user_sources"][user["Username"]] = read(
                "Permission assignments " + user["Username"],
                lambda user=user: assignment_sources(adapter, user),
            )
    result["checks"].append(
        {
            "status": "MANUAL VERIFICATION",
            "task": "MFA enforcement, authorized login tests and UI/API access tests",
        }
    )
    return result
