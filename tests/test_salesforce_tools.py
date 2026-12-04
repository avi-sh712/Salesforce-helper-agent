"""Real adapter contracts tested against deterministic, in-memory API doubles only."""

from copy import deepcopy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import simple_salesforce
from zeep import Client

from config import Settings
from models import ExecutionPlan, SalesforceOperation
from models import OperationType as OT
from operations import validate_plan
from salesforce_tools import RealSalesforceAdapter


class MetadataDouble:
    def __init__(self):
        self.records = {}
        self.creates = []
        self.updates = []
        self.persist = True
        self.failure = None

    def __call__(self, **kwargs):
        return kwargs

    def read(self, names):
        return deepcopy(self.records.get(names[0]))

    def create(self, values):
        if self.failure:
            raise RuntimeError(self.failure)
        self.creates.extend(deepcopy(values))
        if self.persist:
            for value in values:
                self.records[value["fullName"]] = deepcopy(value)

    def update(self, values):
        self.updates.extend(deepcopy(values))
        if self.persist:
            for value in values:
                self.records.setdefault(value["fullName"], {}).update(deepcopy(value))


@pytest.fixture
def adapter():
    md = SimpleNamespace(
        CustomObject=MetadataDouble(),
        CustomField=MetadataDouble(),
        Profile=MetadataDouble(),
        SessionSettings=MetadataDouble(),
        _client=SimpleNamespace(transport=SimpleNamespace()),
    )
    sf = Mock()
    sf.mdapi = md
    sf.Account.describe.return_value = {"name": "Account", "fields": [{"name": "Notes__c"}]}
    return RealSalesforceAdapter(sf=sf, settings=Settings(verification_attempts=1))


def operation(kind, target, **params):
    return SalesforceOperation(operation_type=kind, target_resource=target, parameters=params)


def object_op():
    return operation(
        OT.CREATE_OBJECT, "Membership__c", label="Membership", pluralLabel="Memberships"
    )


def test_object_create_verifies_and_duplicate_is_noop(adapter):
    first = adapter.execute_operation(object_op())
    assert first.success and first.verified and not first.is_mock
    second = adapter.execute_operation(object_op())
    assert second.data["already_exists"]
    assert len(adapter.sf.mdapi.CustomObject.creates) == 1


def test_conflicting_object_is_never_overwritten(adapter):
    adapter.sf.mdapi.CustomObject.records["Membership__c"] = {
        "fullName": "Membership__c",
        "label": "Different",
    }
    result = adapter.execute_operation(object_op())
    assert not result.success and result.is_mock
    assert "conflicting" in result.error
    assert not adapter.sf.mdapi.CustomObject.creates


def test_accepted_write_without_readback_is_unverified(adapter):
    adapter.sf.mdapi.CustomObject.persist = False
    result = adapter.execute_operation(object_op())
    assert not result.success and not result.verified and result.is_mock
    assert result.outcome == "unverified"
    assert "may have occurred" in result.error


def test_metadata_rejection_never_claims_success(adapter):
    adapter.sf.mdapi.CustomObject.failure = "INSUFFICIENT_ACCESS"
    result = adapter.execute_operation(object_op())
    assert not result.success and "INSUFFICIENT_ACCESS" in result.error


@pytest.mark.parametrize(
    "kind,params",
    [
        ("Text", {"length": 80}),
        ("Currency", {"precision": 18, "scale": 2}),
        ("Number", {"precision": 12, "scale": 0}),
        ("Date", {}),
        ("Picklist", {"values": ["Pending", "Completed", "Failed"]}),
        ("Checkbox", {"defaultValue": False}),
        (
            "Lookup",
            {
                "referenceTo": "Account",
                "relationshipName": "Members",
                "relationshipLabel": "Members",
            },
        ),
        ("LongTextArea", {"length": 32768, "visibleLines": 5}),
    ],
)
def test_all_field_types_have_verified_metadata_payload(adapter, kind, params):
    result = adapter.execute_operation(
        operation(OT.CREATE_FIELD, "Account.Test__c", label="Test", type=kind, **params)
    )
    assert result.success, result.error
    assert result.verified and not result.is_mock
    payload = adapter.sf.mdapi.CustomField.creates[0]
    # Validate against the actual bundled Metadata WSDL, without HTTP.
    client = Client(
        BytesIO((Path(simple_salesforce.__file__).parent / "metadata.wsdl").read_bytes())
    )
    value = client.get_type("ns0:CustomField")(**payload)
    assert value.type == kind
    if kind == "Picklist":
        assert [
            v["fullName"] for v in payload["valueSet"]["valueSetDefinition"]["value"]
        ] == params["values"]


def test_unknown_parent_blocks_field_creation(adapter):
    adapter.sf.Account.describe.side_effect = ValueError("NOT_FOUND")
    result = adapter.execute_operation(
        operation(OT.CREATE_FIELD, "Account.X__c", label="X", type="Date")
    )
    assert not result.success
    assert not adapter.sf.mdapi.CustomField.creates


def test_read_users_includes_profiles(adapter):
    adapter.sf.query_all.return_value = {
        "records": [{"Username": "a@example.com", "Profile": {"Name": "Standard"}}]
    }
    result = adapter.execute_operation(operation(OT.LIST_USERS, "ALL"))
    assert result.success and result.data["records"][0]["Profile"]["Name"] == "Standard"
    assert "Profile.Name" in adapter.sf.query_all.call_args.args[0]


def test_permission_set_create_and_readback(adapter):
    adapter.sf.query_all.return_value = {"records": []}
    adapter.sf.PermissionSet.create.return_value = {"success": True, "id": "0PS000000000001"}
    adapter.sf.PermissionSet.get.return_value = {
        "Name": "Finance",
        "Label": "Finance",
        "Description": "Finance access",
    }
    result = adapter.execute_operation(
        operation(
            OT.CREATE_PERMISSION_SET, "Finance", label="Finance", description="Finance access"
        )
    )
    assert result.success and result.verified


def test_permission_set_creation_rejection(adapter):
    adapter.sf.query_all.return_value = {"records": []}
    adapter.sf.PermissionSet.create.return_value = {"success": False, "errors": ["failed"]}
    result = adapter.execute_operation(
        operation(OT.CREATE_PERMISSION_SET, "Finance", label="Finance")
    )
    assert not result.success
    adapter.sf.PermissionSet.get.assert_not_called()


def test_object_permission_patch_and_verify(adapter):
    ps = {"Id": "0PS000000000001"}
    desired = {
        "Id": "110000000000001",
        "SobjectType": "Account",
        "PermissionsRead": True,
        "PermissionsCreate": False,
        "PermissionsEdit": False,
        "PermissionsDelete": False,
        "PermissionsViewAllRecords": False,
        "PermissionsModifyAllRecords": False,
    }
    adapter._permission_set = Mock(return_value=ps)
    adapter.query = Mock(side_effect=[[{**desired, "PermissionsRead": False}], [desired]])
    adapter.sf.ObjectPermissions.update.return_value = 204
    result = adapter.execute_operation(
        operation(
            OT.CONFIGURE_OBJECT_PERMISSIONS, "Finance", object="Account", PermissionsRead=True
        )
    )
    assert result.success, result.error
    assert adapter.sf.ObjectPermissions.update.call_count == 1


def test_field_permissions_create_and_verify(adapter):
    adapter._permission_set = Mock(return_value={"Id": "0PS000000000001"})
    actual = {
        "SobjectType": "Account",
        "Field": "Account.Notes__c",
        "PermissionsRead": True,
        "PermissionsEdit": False,
    }
    adapter.query = Mock(side_effect=[[], [actual]])
    adapter.sf.FieldPermissions.create.return_value = {"success": True, "id": "x"}
    result = adapter.execute_operation(
        operation(
            OT.CONFIGURE_FLS, "Finance", field="Account.Notes__c", readable=True, editable=False
        )
    )
    assert result.success, result.error


def test_permission_assignment_is_verified(adapter):
    adapter._permission_set = Mock(return_value={"Id": "0PS000000000001"})
    adapter._one = Mock(return_value={"Id": "005000000000001"})
    adapter.query = Mock(return_value=[])
    adapter.sf.PermissionSetAssignment.create.return_value = {
        "success": True,
        "id": "0Pa000000000001",
    }
    adapter.sf.PermissionSetAssignment.get.return_value = {
        "AssigneeId": "005000000000001",
        "PermissionSetId": "0PS000000000001",
    }
    result = adapter.execute_operation(
        operation(OT.ASSIGN_PERMISSION_SET, "Finance", username="user@example.com")
    )
    assert result.success, result.error


def user_parameters():
    return dict(
        IsActive=True,
        Username="new@example.com",
        LastName="New",
        Email="new@example.com",
        Alias="new",
        TimeZoneSidKey="Asia/Kolkata",
        LocaleSidKey="en_US",
        EmailEncodingKey="UTF-8",
        LanguageLocaleKey="en_US",
        ProfileId="00e000000000001",
    )


def test_user_create_checks_profile_license_and_readback(adapter):
    payload = user_parameters()
    adapter._one = Mock(
        side_effect=[
            {"Id": payload["ProfileId"], "UserLicenseId": "100000000000001"},
            {"UsedLicenses": 1, "TotalLicenses": 2},
        ]
    )
    adapter.query = Mock(return_value=[])
    adapter.sf.User.describe.return_value = {"fields": []}
    adapter.sf.User.create.return_value = {"success": True, "id": "005000000000001"}
    adapter.sf.User.get.return_value = payload
    result = adapter.execute_operation(operation(OT.CREATE_USER, payload["Username"], **payload))
    assert result.success, result.error


def test_user_license_exhaustion_blocks_write(adapter):
    payload = user_parameters()
    adapter._one = Mock(
        side_effect=[{"UserLicenseId": "100000000000001"}, {"UsedLicenses": 2, "TotalLicenses": 2}]
    )
    adapter.query = Mock(return_value=[])
    result = adapter.execute_operation(operation(OT.CREATE_USER, payload["Username"], **payload))
    assert not result.success and "licenses" in result.error
    adapter.sf.User.create.assert_not_called()


def test_invalid_user_information_never_calls_api(adapter):
    result = adapter.execute_operation(operation(OT.CREATE_USER, "invented", LastName="Test"))
    assert not result.success
    adapter.sf.User.create.assert_not_called()


def test_login_hours_refuses_own_profile(adapter):
    adapter._profile = Mock(return_value=({"Id": "00e000000000001"}, {"fullName": "Admin"}))
    adapter.sf.restful.return_value = {"id": "005000000000001"}
    adapter._one = Mock(return_value={"ProfileId": "00e000000000001"})
    hours = {
        day + suffix: 0 if suffix == "Start" else 1440
        for day in ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        for suffix in ["Start", "End"]
    }
    result = adapter.execute_operation(
        operation(OT.CONFIGURE_LOGIN_HOURS, "System Administrator", **hours)
    )
    assert not result.success and "protected" in result.error
    assert not adapter.sf.mdapi.Profile.updates


def test_login_hours_partial_update_and_readback(adapter):
    adapter._profile = Mock(return_value=({"Id": "00e000000000002"}, {"fullName": "Membership"}))
    adapter.sf.restful.return_value = {"id": "005000000000001"}
    adapter._one = Mock(return_value={"ProfileId": "00e000000000001"})
    adapter.sf.mdapi.Profile.records["Membership"] = {
        "fullName": "Membership",
        "description": "Keep me",
    }
    hours = {
        day + suffix: 0 if suffix == "Start" else 1440
        for day in ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        for suffix in ["Start", "End"]
    }
    result = adapter.execute_operation(operation(OT.CONFIGURE_LOGIN_HOURS, "Membership", **hours))
    assert result.success, result.error
    assert adapter.sf.mdapi.Profile.records["Membership"]["description"] == "Keep me"
    assert set(adapter.sf.mdapi.Profile.updates[0]) == {"fullName", "loginHours"}


def test_auth_failure_is_reported_without_credentials(monkeypatch):
    import config

    settings = Settings(
        salesforce_username="test",
        salesforce_password="private_password",
        salesforce_security_token="private_token",
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(
        simple_salesforce,
        "Salesforce",
        Mock(side_effect=RuntimeError("private_password private_token INVALID_LOGIN")),
    )
    with pytest.raises(ConnectionError) as error:
        RealSalesforceAdapter(settings=settings).connect()
    assert "private_password" not in str(error.value)
    assert "private_token" not in str(error.value)
    assert "INVALID_LOGIN" in str(error.value)


def test_preflight_sorts_dependencies(adapter):
    field = operation(OT.CREATE_FIELD, "Membership__c.Amount__c", label="Amount", type="Currency")
    plan = validate_plan(ExecutionPlan(task_id="test", operations=[field, object_op()]))
    adapter.preflight(plan)
    assert plan.operations[0].operation_type == OT.CREATE_OBJECT
    assert not adapter.sf.mdapi.CustomObject.creates
    assert not adapter.sf.mdapi.CustomField.creates


def test_profile_fls_is_partial_and_verified_by_query(adapter):
    adapter._profile = Mock(return_value=({"Id": "00e000000000001"}, {"fullName": "Membership"}))
    adapter._assert_other_profile = adapter._profile
    adapter._one = Mock(return_value={"Id": "0PS000000000001"})
    adapter.query = Mock(side_effect=[[{"Field": "Account.Notes__c", "PermissionsRead": True}], []])
    result = adapter.execute_operation(
        operation(
            OT.CONFIGURE_FLS,
            "Membership",
            principal_type="Profile",
            field="Account.Notes__c",
            readable=False,
            editable=False,
        )
    )
    assert result.success, result.error
    assert set(adapter.sf.mdapi.Profile.updates[0]) == {"fullName", "fieldPermissions"}
    assert "does not prove effective" in result.data["scope"]


def test_readback_exception_after_write_is_unverified(adapter):
    adapter.sf.query_all.return_value = {"records": []}
    adapter.sf.PermissionSet.create.return_value = {"success": True, "id": "0PS000000000001"}
    adapter.sf.PermissionSet.get.side_effect = TimeoutError("read timed out")
    result = adapter.execute_operation(
        operation(OT.CREATE_PERMISSION_SET, "Finance", label="Finance")
    )
    assert result.outcome == "unverified" and not result.success


def test_existing_picklist_with_extra_values_is_conflict(adapter):
    op = operation(
        OT.CREATE_FIELD, "Account.Status__c", label="Status", type="Picklist", values=["A"]
    )
    first = adapter.execute_operation(op)
    assert first.success
    adapter.sf.mdapi.CustomField.records["Account.Status__c"]["valueSet"]["valueSetDefinition"][
        "value"
    ].append({"fullName": "B", "label": "B", "default": False})
    result = adapter.execute_operation(op)
    assert not result.success and "conflicting" in result.error
    assert len(adapter.sf.mdapi.CustomField.creates) == 1


def test_no_permission_grant_is_a_verified_noop(adapter):
    adapter._permission_set = Mock(return_value={"Id": "0PS000000000001"})
    adapter.query = Mock(return_value=[])
    result = adapter.execute_operation(
        operation(
            OT.CONFIGURE_FLS, "Finance", field="Account.Notes__c", readable=False, editable=False
        )
    )
    assert result.success and result.data["already_exists"]
    adapter.sf.FieldPermissions.create.assert_not_called()


def test_authentication_reads_org_before_connection_success(monkeypatch):
    sf = Mock()
    sf.query.return_value = {"records": [{"Id": "00D1", "Name": "Org", "IsSandbox": False}]}
    factory = Mock(return_value=sf)
    monkeypatch.setattr(simple_salesforce, "Salesforce", factory)
    adapter = RealSalesforceAdapter(
        settings=Settings(
            salesforce_username="u", salesforce_password="p", salesforce_security_token="t"
        )
    )
    assert adapter.connect()
    assert adapter.get_org_info()["org_id"] == "00D1"
    sf.query.assert_called_once()
    assert factory.call_args.kwargs["session"].timeout == 30


@pytest.mark.parametrize(
    "name_field",
    [
        {"label": "Transaction Name", "type": "Text"},
        {
            "label": "Transaction Name",
            "type": "AutoNumber",
            "displayFormat": "MT-{00000}",
            "startingNumber": 1,
        },
    ],
)
def test_object_custom_name_field_creation_and_verification(adapter, name_field):
    op = operation(
        OT.CREATE_OBJECT,
        "Transaction__c",
        label="Transaction",
        pluralLabel="Transactions",
        nameField=name_field,
    )
    result = adapter.execute_operation(op)
    assert result.success, result.error
    payload = adapter.sf.mdapi.CustomObject.creates[0]
    assert payload["nameField"] == name_field
    client = Client(
        BytesIO((Path(simple_salesforce.__file__).parent / "metadata.wsdl").read_bytes())
    )
    assert client.get_type("ns0:CustomObject")(**payload).nameField.type == name_field["type"]
    assert adapter.execute_operation(op).data["already_exists"]


def test_invalid_auto_number_does_not_write(adapter):
    result = adapter.execute_operation(
        operation(
            OT.CREATE_OBJECT,
            "Transaction__c",
            label="Transaction",
            pluralLabel="Transactions",
            nameField={"type": "AutoNumber", "displayFormat": "MT-", "startingNumber": 1},
        )
    )
    assert not result.success
    assert not adapter.sf.mdapi.CustomObject.creates


def test_existing_object_name_update_preserves_other_metadata(adapter):
    before = {
        "fullName": "Membership__c",
        "label": "Membership",
        "pluralLabel": "Memberships",
        "sharingModel": "Private",
        "nameField": {"label": "Old Name", "type": "Text"},
        "fields": [{"fullName": "Notes__c", "label": "Notes", "type": "Text", "length": 80}],
    }
    adapter.sf.mdapi.CustomObject.records["Membership__c"] = deepcopy(before)
    op = operation(
        OT.UPDATE_NAME_FIELD,
        "Membership__c",
        label="Transaction Name",
        type="AutoNumber",
        displayFormat="MY-{0000}",
        startingNumber=1,
    )
    result = adapter.execute_operation(op)
    assert result.success, result.error
    payload = adapter.sf.mdapi.CustomObject.updates[0]
    assert payload["fields"] == before["fields"] and payload["sharingModel"] == "Private"
    client = Client(
        BytesIO((Path(simple_salesforce.__file__).parent / "metadata.wsdl").read_bytes())
    )
    assert client.get_type("ns0:CustomObject")(**payload).nameField.type == "AutoNumber"
    assert adapter.execute_operation(op).data["already_exists"]
    assert len(adapter.sf.mdapi.CustomObject.updates) == 1


def test_name_update_readback_mismatch_never_reports_success(adapter):
    adapter.sf.mdapi.CustomObject.records["Membership__c"] = {
        "fullName": "Membership__c",
        "nameField": {"label": "Name", "type": "Text"},
    }
    adapter.sf.mdapi.CustomObject.persist = False
    result = adapter.execute_operation(
        operation(
            OT.UPDATE_NAME_FIELD,
            "Membership__c",
            label="Transaction",
            type="AutoNumber",
            displayFormat="MY-{0000}",
            startingNumber=1,
        )
    )
    assert not result.success and result.outcome == "unverified"


def test_security_settings_preserve_unrelated_values_and_match_wsdl(adapter):
    adapter.sf.mdapi.SecuritySettings = MetadataDouble()
    adapter.sf.mdapi.SecuritySettings.records["Security"] = {
        "fullName": "Security",
        "sessionSettings": {"requireHttpOnly": True},
        "passwordPolicies": {"obscureSecretAnswer": True},
    }
    result = adapter.execute_operation(
        operation(
            OT.CONFIGURE_PASSWORD_POLICIES,
            "Security",
            minimumPasswordLength=12,
            complexity="SpecialCharacters",
            expiration="NinetyDays",
            historyRestriction=5,
            maxLoginAttempts="FiveAttempts",
            lockoutInterval="ThirtyMinutes",
        )
    )
    assert result.success, result.error
    payload = adapter.sf.mdapi.SecuritySettings.updates[0]
    assert payload["sessionSettings"] == {"requireHttpOnly": True}
    assert payload["passwordPolicies"]["obscureSecretAnswer"] is True
    client = Client(
        BytesIO((Path(simple_salesforce.__file__).parent / "metadata.wsdl").read_bytes())
    )
    client.get_type("ns0:SecuritySettings")(**payload)
    result = adapter.execute_operation(
        operation(
            OT.CONFIGURE_SESSION_SETTINGS,
            "Security",
            sessionTimeout="ThirtyMinutes",
            requireHttpOnly=True,
            lockSessionsToIp=False,
        )
    )
    assert result.success, result.error
    assert (
        adapter.sf.mdapi.SecuritySettings.records["Security"]["passwordPolicies"][
            "minimumPasswordLength"
        ]
        == "12"
    )


def test_security_read_uses_security_metadata_component(adapter):
    adapter.sf.mdapi.SecuritySettings = MetadataDouble()
    adapter.sf.mdapi.SecuritySettings.records["Security"] = {
        "fullName": "Security",
        "sessionSettings": {"requireHttpOnly": True},
    }
    assert adapter.inspect_session_settings()["sessionSettings"]["requireHttpOnly"]


def test_clone_profile_verified_and_does_not_change_source(adapter):
    source = {
        "fullName": "Minimum Access",
        "userLicense": "Salesforce",
        "custom": False,
        "userPermissions": [{"name": "ViewSetup", "enabled": False}],
    }
    adapter._profile = Mock(return_value=({"Id": "00e000000000001"}, source))
    adapter.query = Mock(return_value=[])
    result = adapter.execute_operation(
        operation(OT.CLONE_PROFILE, "Membership User", source_profile="Minimum Access - Salesforce")
    )
    assert result.success, result.error
    assert source["fullName"] == "Minimum Access" and source["custom"] is False
    payload = adapter.sf.mdapi.Profile.creates[0]
    client = Client(
        BytesIO((Path(simple_salesforce.__file__).parent / "metadata.wsdl").read_bytes())
    )
    client.get_type("ns0:Profile")(**payload)


def test_login_ip_range_verification_and_self_protection(adapter):
    adapter._profile = Mock(return_value=({"Id": "00e000000000001"}, {"fullName": "Membership"}))
    adapter.sf.restful.return_value = {"id": "005000000000001"}
    adapter._one = Mock(return_value={"ProfileId": "00e000000000001"})
    op = operation(
        OT.CONFIGURE_LOGIN_IP_RANGES,
        "Membership",
        ranges=[{"startAddress": "192.0.2.1", "endAddress": "192.0.2.10"}],
    )
    result = adapter.execute_operation(op)
    assert not result.success and "own profile" in result.error
    assert not adapter.sf.mdapi.Profile.updates
    adapter._one.return_value = {"ProfileId": "00e000000000002"}
    result = adapter.execute_operation(op)
    assert result.success, result.error


def test_profile_object_permissions_update_and_verify(adapter):
    adapter._profile = Mock(return_value=({"Id": "00e000000000001"}, {"fullName": "Membership"}))
    adapter._assert_other_profile = Mock()
    adapter._one = Mock(return_value={"Id": "0PS000000000001"})
    expected = {
        "SobjectType": "Account",
        "PermissionsRead": True,
        "PermissionsEdit": True,
        "PermissionsCreate": False,
        "PermissionsDelete": False,
        "PermissionsViewAllRecords": False,
        "PermissionsModifyAllRecords": False,
    }
    adapter.query = Mock(side_effect=[[], [expected]])
    result = adapter.execute_operation(
        operation(
            OT.CONFIGURE_OBJECT_PERMISSIONS,
            "Membership User",
            principal_type="Profile",
            object="Account",
            PermissionsRead=True,
            PermissionsEdit=True,
        )
    )
    assert result.success, result.error
    assert adapter.sf.mdapi.Profile.updates[0]["objectPermissions"][0]["allowEdit"] is True


def test_planning_inspects_existing_object_name_and_fields(adapter):
    adapter.list_objects = Mock(return_value=["Account", "Membership_Transaction__c"])
    adapter.describe_object = Mock(
        return_value={
            "fields": [
                {
                    "name": "Name",
                    "label": "Transaction Name",
                    "type": "string",
                    "autoNumber": False,
                },
                {"name": "Amount__c", "type": "currency", "precision": 18, "scale": 2},
            ]
        }
    )
    adapter.sf.mdapi.CustomObject.records["Membership_Transaction__c"] = {
        "fullName": "Membership_Transaction__c",
        "nameField": {"label": "Transaction Name", "type": "Text"},
    }
    details = adapter.planning_details("Change Membership Transaction name to auto number")
    assert details["object_details"][0]["nameField"]["type"] == "Text"
    assert details["object_details"][0]["fields"][1]["name"] == "Amount__c"
    assert not adapter.sf.mdapi.CustomObject.updates


def test_planning_reads_user_directory_without_credentials(adapter):
    adapter.list_objects = Mock(return_value=[])
    adapter.list_users = Mock(
        return_value=[{"Id": "005000000000001", "Username": "poc@example.com", "token": "secret"}]
    )
    adapter.list_licenses = Mock(return_value=[])
    details = adapter.planning_details("Assign a permission set to a user")
    assert details["users"][0]["Username"] == "poc@example.com"
    assert "token" not in details["users"][0]
    adapter.list_users.assert_called_once()


def test_field_update_preserves_other_metadata_and_verifies(adapter):
    adapter.sf.mdapi.CustomField.records["Account.Test__c"] = {
        "fullName": "Account.Test__c",
        "label": "Test",
        "type": "Text",
        "length": 50,
        "description": "Preserve this",
    }
    result = adapter.execute_operation(
        operation(OT.UPDATE_FIELD, "Account.Test__c", label="Test", type="Text", length=100)
    )
    assert result.success, result.error
    assert adapter.sf.mdapi.CustomField.updates[0]["description"] == "Preserve this"
    again = adapter.execute_operation(
        operation(OT.UPDATE_FIELD, "Account.Test__c", label="Test", type="Text", length=100)
    )
    assert again.outcome == "already_configured"
    assert len(adapter.sf.mdapi.CustomField.updates) == 1


@pytest.mark.parametrize("parameters", [{"type": "Date"}, {"type": "Text", "length": 10}])
def test_field_update_refuses_type_change_or_shrink(adapter, parameters):
    adapter.sf.mdapi.CustomField.records["Account.Test__c"] = {
        "fullName": "Account.Test__c",
        "type": "Text",
        "length": 100,
    }
    result = adapter.execute_operation(
        operation(OT.UPDATE_FIELD, "Account.Test__c", label="Test", **parameters)
    )
    assert not result.success
    assert not adapter.sf.mdapi.CustomField.updates


def test_user_profile_reassignment_checks_license_and_readback(adapter):
    adapter._non_admin_user = Mock(
        return_value={
            "Id": "005000000000002",
            "ProfileId": "00e000000000002",
            "Profile": {"UserLicenseId": "100000000000001"},
        }
    )
    adapter._one = Mock(
        return_value={
            "Id": "00e000000000003",
            "Name": "Membership User",
            "UserLicenseId": "100000000000001",
        }
    )
    adapter._assert_other_profile = Mock()
    adapter.sf.User.update.return_value = 204
    adapter.sf.User.get.return_value = {"ProfileId": "00e000000000003"}
    result = adapter.execute_operation(
        operation(OT.UPDATE_USER_PROFILE, "member@example.com", profile_name="Membership User")
    )
    assert result.success, result.error
    adapter.sf.User.update.assert_called_once_with(
        "005000000000002", {"ProfileId": "00e000000000003"}
    )
    adapter._one.return_value["UserLicenseId"] = "DIFFERENT"
    result = adapter.execute_operation(
        operation(OT.UPDATE_USER_PROFILE, "member@example.com", profile_name="Membership User")
    )
    assert not result.success and "license" in result.error
    assert adapter.sf.User.update.call_count == 1


def test_connected_admin_user_is_protected(adapter, monkeypatch):
    import security_inspection

    monkeypatch.setattr(
        security_inspection,
        "user_row",
        lambda adapter, username: {"Id": "005000000000001", "IsActive": True},
    )
    adapter.sf.restful.return_value = {"id": "005000000000001"}
    result = adapter.execute_operation(
        operation(OT.UPDATE_USER_PROFILE, "admin@example.com", profile_name="Membership User")
    )
    assert not result.success and "administrator" in result.error
    adapter.sf.User.update.assert_not_called()


def test_assignment_removal_rechecks_and_requires_absence(adapter):
    adapter._non_admin_user = Mock(return_value={"Id": "005000000000002"})
    row = {"Id": "0Pa000000000001", "AssigneeId": "005000000000002"}
    adapter.query = Mock(side_effect=[[row], [row], [row]])
    adapter.sf.PermissionSetAssignment.delete.return_value = 204
    result = adapter.execute_operation(
        operation(OT.REMOVE_PERMISSION_ASSIGNMENT, row["Id"], username="member@example.com")
    )
    assert not result.success and result.outcome == "unverified"


def test_assignment_of_different_user_is_never_removed(adapter):
    adapter._non_admin_user = Mock(return_value={"Id": "005000000000002"})
    adapter.query = Mock(return_value=[{"Id": "0Pa000000000001", "AssigneeId": "005000000000003"}])
    result = adapter.execute_operation(
        operation(OT.REMOVE_PERMISSION_ASSIGNMENT, "0Pa000000000001", username="member@example.com")
    )
    assert not result.success
    adapter.sf.PermissionSetAssignment.delete.assert_not_called()


def test_auto_number_format_update_preserves_counter_and_other_settings(adapter):
    adapter.sf.mdapi.CustomObject.records["Membership__c"] = {
        "fullName": "Membership__c",
        "label": "Membership",
        "sharingModel": "Private",
        "nameField": {
            "label": "Name",
            "type": "AutoNumber",
            "displayFormat": "MT-{0000}",
            "startingNumber": None,
        },
    }
    result = adapter.execute_operation(
        operation(OT.UPDATE_NAME_FORMAT, "Membership__c", displayFormat="MT-{00000}")
    )
    assert result.success, result.error
    written = adapter.sf.mdapi.CustomObject.updates[0]
    assert written["sharingModel"] == "Private"
    assert written["nameField"]["type"] == "AutoNumber"
    assert "startingNumber" not in written["nameField"]


def test_format_only_update_never_converts_text_name(adapter):
    adapter.sf.mdapi.CustomObject.records["Membership__c"] = {
        "fullName": "Membership__c",
        "nameField": {"type": "Text"},
    }
    result = adapter.execute_operation(
        operation(OT.UPDATE_NAME_FORMAT, "Membership__c", displayFormat="MT-{00000}")
    )
    assert not result.success
    assert not adapter.sf.mdapi.CustomObject.updates


def test_other_admin_reassignment_requires_explicit_flag_and_retained_admin(adapter, monkeypatch):
    import security_inspection

    monkeypatch.setattr(
        security_inspection,
        "user_row",
        lambda a, username: {
            "Id": "005000000000002",
            "IsActive": True,
            "ProfileId": "00e000000000002",
        },
    )
    adapter.sf.restful.return_value = {"id": "005000000000001"}
    admin = {"PermissionsModifyAllData": True, "PermissionsManageUsers": True}
    adapter.query = Mock(side_effect=[[admin], []])
    with pytest.raises(ValueError, match="allow_admin_reassignment"):
        adapter._non_admin_user("second@example.com")
    adapter.query = Mock(side_effect=[[admin], [], [admin]])
    adapter._one = Mock(return_value={"ProfileId": "00e000000000001"})
    assert adapter._non_admin_user("second@example.com", True)["Id"] == "005000000000002"
    adapter.query = Mock(side_effect=[[admin], [], []])
    with pytest.raises(ValueError, match="retained administrator"):
        adapter._non_admin_user("second@example.com", True)


def test_delete_custom_object_checks_count_and_verifies_absence(adapter):
    adapter.sf.mdapi.CustomObject.records["Test__c"] = {"fullName": "Test__c"}
    adapter.describe_object = Mock(return_value={"custom": True})
    adapter.sf.query.return_value = {"totalSize": 2}
    adapter.list_objects = Mock(return_value=[])
    adapter.sf.mdapi.CustomObject.delete = Mock(
        side_effect=lambda names: adapter.sf.mdapi.CustomObject.records.pop(names[0])
    )
    op = operation(OT.DELETE_OBJECT, "Test__c")
    adapter.preflight(ExecutionPlan(task_id="test", operations=[op]))
    assert op.parameters["expected_record_count"] == 2
    assert "permanently lost" in op.description
    result = adapter.execute_operation(op)
    assert result.success and result.verified
    adapter.sf.mdapi.CustomObject.delete.assert_called_once_with(["Test__c"])


def test_delete_rejects_changed_record_count(adapter):
    adapter.sf.mdapi.CustomObject.records["Test__c"] = {"fullName": "Test__c"}
    adapter.describe_object = Mock(return_value={"custom": True})
    adapter.sf.query.return_value = {"totalSize": 3}
    adapter.sf.mdapi.CustomObject.delete = Mock()
    result = adapter.execute_operation(
        operation(OT.DELETE_OBJECT, "Test__c", expected_record_count=2)
    )
    assert not result.success and "changed" in result.error
    adapter.sf.mdapi.CustomObject.delete.assert_not_called()


def test_accepted_delete_without_absence_is_unverified(adapter):
    adapter.sf.mdapi.CustomObject.records["Test__c"] = {"fullName": "Test__c"}
    adapter.describe_object = Mock(return_value={"custom": True})
    adapter.sf.query.return_value = {"totalSize": 0}
    adapter.sf.mdapi.CustomObject.delete = Mock()
    result = adapter.execute_operation(operation(OT.DELETE_OBJECT, "Test__c"))
    assert not result.success and result.outcome == "unverified"


@pytest.mark.parametrize("target", ["Account", "managed__Test__c"])
def test_delete_forbids_standard_and_managed_objects(adapter, target):
    adapter.sf.mdapi.CustomObject.delete = Mock()
    result = adapter.execute_operation(operation(OT.DELETE_OBJECT, target))
    assert not result.success
    adapter.sf.mdapi.CustomObject.delete.assert_not_called()


def test_inactive_creation_with_no_free_active_seats(adapter):
    payload = {**user_parameters(), "IsActive": False}
    adapter._one = Mock(
        side_effect=[{"UserLicenseId": "100000000000001"}, {"UsedLicenses": 2, "TotalLicenses": 2}]
    )
    adapter.query = Mock(return_value=[])
    adapter.sf.User.describe.return_value = {"fields": []}
    adapter.sf.User.create.return_value = {"success": True, "id": "005000000000001"}
    adapter.sf.User.get.return_value = payload
    result = adapter.execute_operation(operation(OT.CREATE_USER, payload["Username"], **payload))
    assert result.success, result.error
    assert adapter.sf.User.create.call_args.args[0]["IsActive"] is False


def test_inactive_creation_requires_inactive_readback(adapter):
    payload = {**user_parameters(), "IsActive": False}
    adapter._one = Mock(
        side_effect=[{"UserLicenseId": "100000000000001"}, {"UsedLicenses": 2, "TotalLicenses": 2}]
    )
    adapter.query = Mock(return_value=[])
    adapter.sf.User.describe.return_value = {"fields": []}
    adapter.sf.User.create.return_value = {"success": True, "id": "005000000000001"}
    adapter.sf.User.get.return_value = {**payload, "IsActive": True}
    result = adapter.execute_operation(operation(OT.CREATE_USER, payload["Username"], **payload))
    assert not result.success and result.outcome == "unverified"


def test_inspect_all_profiles_uses_catalog_not_literal_profile(adapter):
    adapter.list_profiles = Mock(
        return_value=[
            {"Id": "00e000000000001", "Name": "Standard User", "UserLicenseId": "100000000000001"}
        ]
    )
    adapter._profile = Mock(side_effect=AssertionError("ALL is not a profile name"))
    result = adapter.execute_operation(operation(OT.INSPECT_PROFILE, "ALL"))
    assert result.success, result.error
    assert result.operation_type == OT.LIST_PROFILES
    assert result.data["records"][0]["UserLicenseId"] == "100000000000001"
    adapter._profile.assert_not_called()
