---
name: byon-package-and-register
description: Builds, registers, and upgrades an OSAC Fabric Manager in its AAP execution environment. Use for collection installation, NetworkClass selection, runtime settings and TLS, or image rollout and rollback.
metadata:
  version: "0.5.0"
---

# Package and register the manager

For a manager shipped with OSAC, follow the in-tree `osac.templates.*`
role and installer-managed registration pattern in
`osac-installer/charts/osac/templates/networking/`.

For an external provider's own manager, read "Hand over your manager" in
the target release's Fabric Manager guide
(`docs/guides/networking/customer-fabric-manager-guide.md`). Follow the
steps below to prepare the collection, execution-environment image
definition, registration, settings inventory, and
[Manager Design](references/manager-handoff.md) for the Cloud Infrastructure Admin.

1. Build the provider's collection and install it into the
   release-matched OSAC AAP execution environment. Record the collection
   version, base digest, final image digest, and provider dependencies.
   Resolve `aap.bootstrap.image` from the chart for the target release.
   Install the collection under `/usr/share/ansible/collections` with
   `ansible-galaxy collection install --no-deps` and restore user 1000. If an offline build is needed,
   stage the archive and any dependencies in the build context first. On the
   guide's release, declare `requires_ansible: ">=2.19.0"` in `meta/runtime.yml`.
   Add only missing Python packages with the image's Ansible interpreter and
   preserve its shipped packages and collections.
   Run OSAC's generic playbook with the actual role inside the built image
   in the simulator or an approved lab.
   After push, obtain the digest from the registry or push output and
   require `sha256:` followed by exactly 64 lowercase hexadecimal digits.
   Hand over `repository@digest` and check the effective
   `aap.configAsCode.eeImage` value before rollout. Smoke-test that
   pinned image as the non-root runner with a writable `HOME`, such as
   `/tmp` when writable.
2. For a new registration, produce an immutable ConfigMap labelled
   `osac.openshift.io/network-fabric-manager: "true"`. Check `data.name`,
   the non-OSAC fully qualified `data.ansible_role`, and
   `data.network_types` for the deployment profile. EVPN is a network
   type. Include only optional capability tokens recognized by this
   release. Ship a namespace-free manifest. The administrator applies it
   once the OSAC Helm release namespace exists. Match `data.name` to
   `global.networking.fabricManager`.
3. Prefix registered manager environment variables with the uppercase
   manager name and an underscore. For isolated lab tasks, use the fixed
   names supplied by the lab. Specify setting names and how to obtain them.
   Delivery of endpoint
   and CA settings uses the `network-fulfillment-ig` ConfigMap. Tokens
   and private keys belong in its Secret, with runtime injection.
   Hand over the Secret key and its secret-store source. Keep actual
   secret values out of build arguments, image layers, handoff artifacts,
   and job logs. Use job-local private-key files with mode `0600` and remove
   them even on failure. Check CA certificates for `keyUsage: keyCertSign`
   when the runtime uses Python 3.13 or later. Verify private-CA trust in a fresh job. Exercise a bad CA
   or missing setting in isolation and confirm the failure occurs at the
   expected boundary.
4. For an image-only upgrade, record the current image digest and
   the selected registration and role. Retain the NetworkClass and
   registration. Set the replacement digest with
   `aap.configAsCode.eeImage` using the release procedure. For the
   administrator's preflight and deployment steps, see "Roll out an
   image-only change" in the Fabric Manager guide when available. Check the
   selected role and running image ID in a real AAP job. In a lab,
   replay existing stored input and verify its stable result, then check
   scoped cleanup and a fresh resource lifecycle. Record the previous
   digest and restore it with the same manager identity if the new image
   fails dispatch, trust, or compatibility checks. Repeat the smoke and
   readiness checks after restoring it. A role name or network type
   change is a separate change to the NetworkClass under the release
   procedure.

Read NetworkClass status alongside the failed job's actual launch input.
A READY NetworkClass shows the registration resolved. A preflight using
another role cannot validate EE dispatch for the selected role. Once the
correct role starts, treat its endpoint, CA, or credential failures as
runtime configuration evidence. Record which checks ran in isolation and
which still require deployed data-path or release-covered conformance checks.
