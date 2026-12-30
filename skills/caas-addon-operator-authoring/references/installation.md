# Verify the requested add-on version

If the role returns early when any installed ClusterServiceVersion (CSV)
is healthy, remove that shortcut and delegate to the revision's
`osac.service.install_addon_operator` role. Keep the package metadata and
guest targeting intact. Read the shared installer's `tasks/main.yml` to
confirm the readiness sequence. If it moved, search for
`osac.service.install_addon_operator` in `osac-aap/`. If the name also changed,
follow a shipped add-on role into the shared implementation that creates
the Subscription and verifies the resolved target.

Follow the identity through the job:

1. The `PackageManifest` must match the requested catalog and source
   namespace. Identify the resolved channel and its `currentCSV`. This
   installer can fall back to the catalog's default channel if the
   configured channel is absent. Confirm the actual channel in the lab.
2. Match the Subscription's `status.currentCSV` to the resolved target.
   Follow its InstallPlan reference and require `Complete`. After the plan
   completes, re-read the Subscription and verify the target still matches.
3. Require that exact CSV to reach `Succeeded` and each declared Deployment
   to have `status.availableReplicas > 0`. Use the Deployment's namespace,
   defaulting to the Subscription namespace. `installedCSV` can refer to
   the old version during an upgrade. An older `Succeeded` CSV can remain
   present while the requested target fails.

If an applicable fixture or authorized test cluster is available, run the
edited role through the checkout's dispatcher. Check successful install
and replay, a failed InstallPlan, and a failed target with an older healthy
CSV still present. Confirm replay retains the same Subscription and scope.

For local static verification, check the discovery record when metadata
changed. Pass a wrapper playbook with `ansible.builtin.import_role` and
`tasks_from: install` to `ansible-playbook --syntax-check`. Keep the OSAC and
installed Kubernetes collections discoverable. If Ansible cannot resolve
a module, check the search paths first. If the collection is unavailable,
check the YAML and report the pending syntax check. If only static checks
are available, report which install and replay checks need a hosted lab.
When the task or repository requires new behavioral coverage, prefer
extending an existing suite.

Replaying the role and refreshing the catalog definition are separate
operations. This controller skips a new install job if the latest
ClusterOrder add-on job already succeeded. When inspecting a deployed job,
check that operator's status alongside the separate `AddOnOperatorsReady`
condition. Validate workload readiness separately from OLM installation.
