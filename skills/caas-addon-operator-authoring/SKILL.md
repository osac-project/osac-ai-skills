---
name: caas-addon-operator-authoring
description: Author or repair OSAC hosted CaaS OLM roles. Use for catalog refresh, wrong-cluster prerequisites, or stale CSV readiness.
metadata:
  version: "0.10.0"
---

# CaaS add-on operators

Start with the target role's `meta/osac.yaml` and `tasks/install.yaml` under
`osac-aap/collections/ansible_collections/osac/templates/roles/`.
Keep the role identity stable and edits role-local.

- **Wrong readiness target.** Use [prerequisites](references/prerequisites.md) to find the guest connection, gate the installer, and verify recovery.
- **Catalog change.** Update release fields in role metadata. Read [publication](references/publication.md) for the discovery command and refresh checks.
- **Stale CSV or early success.** Delegate to `osac.service.install_addon_operator` with role metadata. Check the resolved target through the Subscription, InstallPlan, CSV and Deployments. See [installation](references/installation.md) for the readiness and replay checks.

Open only the referenced workflow needed for the requested change.
Use [deadline budgeting](references/deadlines.md) when the task supplies a
wall-clock limit.
