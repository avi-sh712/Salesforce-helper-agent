"""Read-only CLI inventory. Never invokes the model or any Salesforce write method."""

import argparse
import json
from pathlib import Path

from config import safe_error
from salesforce_tools import get_adapter, json_safe
from security_inspection import inspect_poc, inspect_user_access


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-access",
        action="store_true",
        help="Also query access flags for existing POC candidates (read-only, including other administrators)",
    )
    parser.add_argument(
        "--access-only",
        action="store_true",
        help="Retest access using the last local inventory (same org only)",
    )
    args = parser.parse_args()
    try:
        adapter = get_adapter(mock=False)
        org = adapter.get_org_info()
        if args.access_only:
            result = json.loads(
                (
                    Path(__file__).resolve().parent / "local_reports" / "poc-inspection.json"
                ).read_text(encoding="utf-8")
            )
            if result["organization"]["Id"] != org["org_id"]:
                raise ValueError("Saved inventory belongs to a different org")
            args.check_access = True
        else:
            result = json_safe(inspect_poc(adapter))
        if args.check_access:
            profiles = {r["Id"]: r["Name"] for r in result["profile_catalog"]}
            candidates = [
                u
                for u in result["users"]
                if u.get("IsActive")
                and u["Id"] != result.get("current_user_id")
                and profiles.get(u["ProfileId"])
                in {
                    "Membership User",
                    "Finance User",
                    "Minimum Access - Salesforce",
                    "System Administrator",
                }
            ][:2]
            result["effective_access"] = []
            for user in candidates:
                objects = [name for name, value in result["objects"].items() if value.get("exists")]
                fields = [
                    "Membership_Transaction__c." + f["name"]
                    for f in result["objects"]
                    .get("Membership_Transaction__c", {})
                    .get("fields", [])
                ]
                access = inspect_user_access(adapter, user["Username"], objects, fields)
                result["effective_access"].append(access)
                print(
                    "Access checks: "
                    + ", ".join(f"{c['task']}: {c['status']}" for c in access["checks"]),
                    flush=True,
                )
        folder = Path(__file__).resolve().parent / "local_reports"
        folder.mkdir(exist_ok=True)
        target = folder / "poc-inspection.json"
        target.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"Read-only report: {target}")
        print(
            f"Inspected {len(result['users'])} users and {len(result['licenses'])} license types."
        )
        for check in result["checks"]:
            if check["status"] != "VERIFIED":
                print(f"{check['status']}: {check['task']}: {check.get('error', '')}")
        print("No OpenAI calls or Salesforce writes performed.")
        return 0
    except Exception as exc:
        print("Read-only connection/inspection failed: " + safe_error(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
