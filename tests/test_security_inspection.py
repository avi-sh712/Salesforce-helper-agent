"""Security inspection must not confuse administrator access with target-user access."""

from unittest.mock import Mock

import pytest

import security_inspection as inspection


def access_adapter(monkeypatch, row):
    adapter = Mock()
    monkeypatch.setattr(
        inspection,
        "user_row",
        lambda a, username: {
            "Id": "005member",
            "Username": username,
            "IsActive": True,
            "ProfileId": "00emember",
            "Profile": {"Name": "Membership User"},
        },
    )
    monkeypatch.setattr(
        inspection, "assignment_sources", lambda a, user: {"groups": [{"Status": "Updated"}]}
    )

    def query_response(action, params):
        query = params["q"]
        if "FROM EntityDefinition" in query:
            return {
                "done": True,
                "records": [
                    {"DurableId": "Account" if "Account" in query else "Membership_Transaction__c"}
                ],
            }
        if "FROM FieldDefinition" in query:
            return {"done": True, "records": [{"DurableId": "field-id"}]}
        return adapter.sf.toolingexecute.return_value

    row = dict(row)
    row["EntityDefinitionId"] = (row.pop("EntityDefinition", None) or {}).get("QualifiedApiName")
    if row.pop("FieldDefinition", None):
        row["FieldDefinitionId"] = "field-id"
    adapter.sf.toolingexecute.side_effect = query_response
    adapter.sf.toolingexecute.return_value = {"done": True, "records": [row]}
    return adapter


def test_effective_access_compares_actual_flags_to_poc_matrix(monkeypatch):
    adapter = access_adapter(
        monkeypatch,
        {
            "UserId": "005member",
            "EntityDefinition": {"QualifiedApiName": "Account"},
            "IsReadable": True,
            "IsCreatable": False,
            "IsEditable": True,
            "IsDeletable": True,
        },
    )
    result = inspection.inspect_user_access(adapter, "member@example.com", ["Account"], [])
    assert result["checks"][-1]["status"] == "FAILED"  # Unexpected Delete permission
    assert result["checks"][-1]["expected"]["IsDeletable"] is False
    assert "MANUAL VERIFICATION" in result["login_test"]
    query = adapter.sf.toolingexecute.call_args.kwargs["params"]["q"]
    assert "005member" in query and "Account" in query


@pytest.mark.parametrize(
    "row",
    [
        {
            "UserId": "005admin",
            "EntityDefinition": {"QualifiedApiName": "Account"},
            "IsReadable": True,
            "IsCreatable": True,
            "IsEditable": True,
            "IsDeletable": True,
        },
        {"UserId": "005member", "EntityDefinition": {"QualifiedApiName": "Account"}},
    ],
)
def test_wrong_user_or_incomplete_flags_never_verify(monkeypatch, row):
    adapter = access_adapter(monkeypatch, row)
    result = inspection.inspect_user_access(adapter, "member@example.com", ["Account"], [])
    assert not result["objects"]
    assert result["checks"][0]["status"] == "MANUAL VERIFICATION"


def test_no_access_row_does_not_mean_permission_denied(monkeypatch):
    adapter = access_adapter(monkeypatch, {})
    adapter.sf.toolingexecute.return_value = {"done": True, "records": []}
    result = inspection.inspect_user_access(adapter, "member@example.com", ["Account"], [])
    assert not result["objects"]
    assert result["checks"][0]["status"] == "MANUAL VERIFICATION"


def test_hidden_finance_field_compares_effective_fls(monkeypatch):
    adapter = access_adapter(
        monkeypatch,
        {
            "UserId": "005member",
            "EntityDefinition": {"QualifiedApiName": "Membership_Transaction__c"},
            "FieldDefinition": {"QualifiedApiName": "Internal_Finance_Notes__c"},
            "IsAccessible": True,
            "IsUpdatable": False,
        },
    )
    result = inspection.inspect_user_access(
        adapter, "member@example.com", [], ["Membership_Transaction__c.Internal_Finance_Notes__c"]
    )
    assert result["checks"][-1]["status"] == "FAILED"
    assert result["checks"][-1]["expected"]["IsAccessible"] is False


def test_api_rejection_is_manual_verification_not_simulated_success(monkeypatch):
    adapter = access_adapter(monkeypatch, {})
    adapter.sf.toolingexecute.side_effect = ValueError("INSUFFICIENT_ACCESS")
    result = inspection.inspect_user_access(adapter, "member@example.com", ["Account"], [])
    assert result["checks"][0]["status"] == "MANUAL VERIFICATION"
    assert "INSUFFICIENT_ACCESS" in result["checks"][0]["error"]
