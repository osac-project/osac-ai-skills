# Gate installation on guest readiness

Start at the role inclusion's `apply.environment` in
`osac-aap/playbook_osac_install_addon_operator.yml`. If the entry point moved,
search `osac-aap/` for `addon_operator_role_name`. If the symbol also changed,
follow the checkout's add-on operator docs to the current install entry point.
Confirm how the selected role receives its guest connection.

A catalog dependency identifies an OSAC-managed operator. The dispatcher can
install selected roles independently. When a vendor requires a dependency to
be ready, gate the call to `osac.service.install_addon_operator` on the exact
guest objects and conditions. Leave those objects with their owner.

Use a named `kubernetes.core.k8s_info` task for each probe. In the current dispatcher, `apply.environment` sets
`KUBECONFIG` and `K8S_AUTH_KUBECONFIG` for role task actions, including Kubernetes
modules and commands such as `kubectl`. Jinja `lookup` and `query` execute on
the Ansible controller and can see its ambient kubeconfig. Keep Kubernetes I/O
in tasks and use Jinja to evaluate their registered results.

Use one registered result per probe, test the exact condition type and status,
and stop before the installer if any condition cannot be verified. An unrelated
condition can be `True` while the required condition is `False`. If a probe
task uses both `loop` and `until`, `until` sees the registered result for the
current item. The aggregate `registered.results` becomes available after the
loop completes.

Define the target variables and bounded retries in the role. Repeat the pattern with a
separate result for any additional object. For a cluster-scoped CRD, omit
`namespace`, set `api_version` to `apiextensions.k8s.io/v1` and `kind` to
`CustomResourceDefinition`, and check the vendor condition, such as `Established`.

```yaml
- name: Gate installation on the prerequisite Deployment
  block:
    - name: Probe the exact Deployment on the guest
      kubernetes.core.k8s_info:
        api_version: apps/v1
        kind: Deployment
        namespace: "{{ prerequisite_namespace }}"
        name: "{{ prerequisite_deployment }}"
        wait: false
      register: prerequisite_deployment_probe
      until: >-
        (prerequisite_deployment_probe.resources | default([]) | first | default({}))
        .get('status', {}).get('conditions', [])
        | selectattr('type', 'equalto', 'Available')
        | selectattr('status', 'equalto', 'True') | list | length > 0
      retries: "{{ prerequisite_probe_retries }}"
      delay: "{{ prerequisite_probe_delay }}"
      timeout: "{{ prerequisite_action_timeout }}"
      no_log: true
  rescue:
    - name: Report an unmet Deployment prerequisite
      ansible.builtin.fail:
        msg: >-
          Could not verify Available=True on Deployment
          {{ prerequisite_namespace }}/{{ prerequisite_deployment }}.
```

### Verify a role-local readiness change

Check that metadata stays identical when publication is unchanged. Pass a
wrapper playbook with `ansible.builtin.import_role` and `tasks_from: install`
to `ansible-playbook --syntax-check` so Ansible loads the edited tasks. Keep
the checkout's OSAC collections and installed `kubernetes.core` discoverable.
If Ansible cannot resolve a module, check its collection search paths first.
If the required collection is unavailable, check the YAML and report the
pending syntax and runtime checks.

If an applicable fixture or authorized test cluster is available, simulate
a ready management cluster and a blocked guest. Check that the failure
names the unmet condition, the Subscription stays unchanged until all guest
checks pass, and retry and replay converge.

If only static checks are available, report which runtime checks remain.
When the task or repository requires a regression test or reproducer,
prefer extending an existing suite.
