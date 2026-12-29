# Prepare an add-on for the CaaS catalog

For a metadata-only change, edit the role’s `meta/osac.yaml` and preserve
its `tasks/install.yaml`. In `osac.templates`, the role directory supplies
the qualified ID. Keep the existing directory and catalog name on repair.
Use `nvidia_gpu/meta/osac.yaml` and its `tasks/install.yaml` in the same
collection as a namespaced example. If that role moved, look for a shipped
`addon_operator` template with `operator_group_target_namespaces`.

- Set `template_type: addon_operator`, `name`, `title`, and `description`.
  Quote the OpenShift bounds in `min_ocp_version` and `max_ocp_version`.
  Use an empty string for an unbounded limit and canonical catalog names
  in `dependencies` and `exclusions`.
- Check the vendor’s release details against the role-local `package_name`,
  `channel`, `catalog_source`, `catalog_source_namespace`,
  `subscription_namespace`, `operator_group_name`, and, for a targeted
  install, `operator_group_target_namespaces`. The discovery record omits
  these runtime settings.

From `osac-aap`, use the checkout’s documented local discovery command
if supplied. Otherwise, use the filter below. If it moved, search `osac-aap/`
for `find_template_roles`. If it was replaced, follow the current catalog
publisher to its discovery implementation and check its invocation.
Set `ROLE` to the target role directory name. The example uses `jq` to select
the record. If `jq` is unavailable, run the filter on its own and confirm the
JSON output includes exactly one record for the role.

```bash
set -o pipefail
filter=collections/ansible_collections/osac/service/plugins/filter/find_template_roles.py
ANSIBLE_COLLECTIONS_PATH="$PWD/collections" ANSIBLE_COLLECTIONS_SCAN_SYS_PATH=False \
  python3 "$filter" --type addon_operator osac.templates |
  jq -e --arg id "osac.templates.${ROLE:?set ROLE to the target directory name}" \
    '[.[] | select(.id == $id)] | if length == 1 then .[0] else error("expected exactly one catalog record") end'
```

In the checkout’s uv development environment, use
`uv run --group development python` in place of `python3`. Verify the
selected record’s metadata name, shared tenant, title, version bounds,
and normalized dependency and exclusion names. Discovery can warn and
skip invalid metadata while exiting successfully.

Find the catalog refresh under `publish-templates` in AAP config-as-code.
If the job was renamed, follow its publisher from the checkout's catalog docs. That job
creates definitions according to Fulfillment's default publication policy
and refreshes existing definitions while preserving their publication state.
Fulfillment revalidates published dependencies on refresh. Confirm newly
required dependencies are published and eligible before refreshing an
already-published operator or publishing a new one.
