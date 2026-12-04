# Example membership security workflow

Use this example in a Salesforce sandbox with the objects, profiles and users you intend to inspect. The staged example uses `Membership_Transaction__c` and the profile names `Membership User` and `Finance User`. These names identify the sample access model in the app.

## Start with inspection

Send this as your first instruction in live mode.

```text
Security POC. Inspect the membership example in this org. Inventory the relevant
objects, fields, profiles, licenses and permission assignments. Report what
exists, what could not be verified, and what needs a manual check.
```

The first stage runs a read-only inventory. Use **Next batch** to continue the same objective. Supply the intended access rules and the exact affected identities when requesting changes. Each displayed write batch needs its own approval.

## Try a standalone task

- **Inspect a profile.** Send `Inspect login hours and login IP ranges for the Membership User profile.` Use a profile that exists in your sandbox.
- **Create a field.** Send `On Membership_Transaction__c, propose a Text field named Demo_Reference__c labelled Demo Reference, length 80.` Review the object, field name and length before approving.
- **Verify access.** Request an access check for an existing test user and the exact objects and fields you want to inspect. The result identifies which access flags Salesforce returned and which need manual verification.

## Review the result

Open the affected record or metadata in Salesforce Setup after a change. The staged workflow preserves existing Text Name fields and Auto Number counters. Profile grants describe one permission source. Review permission sets and groups when effective access differs from the profile grant.

For login restrictions, confirm the profile timezone and the intended office egress IPs with your administrator before planning a change. Verify login behavior manually with a designated test user. Keep inventory reports, screenshots of live orgs and user identities local.
