---
name: byon-result-and-error-contract
description: Publishes or diagnoses final AAP job results and errors for OSAC Fabric Manager tasks. Use to validate required output types, confirm an allocation, or classify failures and produce actionable diagnostics for conflicts or exhausted pools.
metadata:
  version: "0.6.1"
---

# Return results OSAC accepts

Read "Results and errors" and Appendix B of the target release's Fabric
Manager guide (`docs/guides/networking/customer-fabric-manager-guide.md`).
In every hook that reads settings, validate required values and the format
of supplied optional values before contacting the backend. Name missing
or malformed settings in a retryable error. Omit setting values.

For an allocation incident, compare three records in order.

1. **Recorded input.** Identify the resource and its parent from their
   API IDs in `osac_job_vars`. Preserve that input for replay and cleanup.
2. **Committed provider state.** Determine which provider operation proves
   ownership of the value. A write response may be authoritative or may
   only acknowledge work. After a stale, lost, or malformed reply, use
   the provider's authoritative lookup for the same API ID. Verify the
   returned owner, parent, and value. An eligible address in the right
   CIDR can still be somebody else's reservation. Repeat a write only
   when the provider guarantees that repeating it under the same ID
   preserves the allocation.
3. **Final AAP artifact.** Check the play exit and the final stats for the
   same job. Publish global `osac_result` or `osac_error` with
   `ansible.builtin.set_stats`, `per_host: false`, and `aggregate: false`.
   Use the release's exact nesting and JSON types.

```yaml
ansible.builtin.set_stats:
  per_host: false
  aggregate: false
  data:
    osac_result:
      external_ip:
        address: "{{ verified_address }}"
```

- With an EVPN network type, a successful `create_virtual_network` publishes a JSON integer
  `l3_vni` and optional string `backend_id`. A successful EVPN
  `create_subnet` publishes exactly `network_segment: {type, l2_vni}`
  with an integer L2 VNI. Both VNIs range from 1 to 16777215. The L3 VNI
  remains in the parent. For a
  release profile with no network type, VirtualNetwork accepts only
  optional string `backend_id`, and Subnet has no segment result.
- A successful `create_external_ip` publishes the reservation's
  canonical IPv4 address. Use `external_ip_pool` for the recorded CIDR
  and apply the /31 and /32 exception to ordinary network/broadcast
  exclusion. Leave the reservation in place when confirmation stays
  unavailable within a bounded job. Emit a typed retryable failure so a
  fresh invocation can resolve it. Delete uses the original API ID even
  when no create result was accepted and finishes when release is confirmed.
- `query_dhcp_lease` returns exactly `dhcp_lease: {ip_address, mac_address}`.
  After matching the lease, echo the exact string from
  `network_attachment.interface.mac_address`. Validate the
  canonical IPv4 address against `ipam.physical_ipv4_cidrs` and reject the
  parent Subnet's network, broadcast and gateway addresses. A missing or
  ambiguous lease is retryable.
- Where the release dispatches `reserve_cluster_ingress_ip`, it returns
  exactly `cluster_ingress: {address}`. Return the canonical IPv4 address
  committed to that Cluster API ID within `ipam.lb_vip_ipv4_cidrs`, excluding
  the parent Subnet's network, broadcast and gateway addresses. Release
  emits no result.
- On a no-result hook, omit the `osac_result` artifact entirely. The
  attachment namespace result belongs to the Kubernetes manager. OSAC
  ignores a result on a failed play. A rejected create result is normally
  final. On the pinned EVPN contract, a VNI conflict retries only when
  every VirtualNetwork or Subnet that holds the VNI is being deleted. On
  NATGateway create, OSAC also rechecks the stored resource and dependency
  state before accepting success. A mismatch fails finally and the provider
  translation remains for the delete hook to remove.
- On failure publish exactly a nonempty `message` and a boolean
  `retryable` under `osac_error`. Let the `set_stats` task succeed, then
  fail in a separate `ansible.builtin.fail` task. A failed stats task can
  show the error in the console without publishing it to the final
  job artifact. Classify temporary
  transport or dependency state using the provider and OSAC contract.
  Report a final error for unsupported input, a provisioning write
  rejected because its ID is retired, or an irreconcilable allocation
  conflict. The controller retries cleanup failures even when a delete
  reports a final error.
- Build errors from known response semantics and safe request context.
  A full ExternalIPPool is final. Build the message from the recorded
  `external_ip_pool` snapshot. Include its API ID or CIDR and say it has
  no free addresses. Preserve that pool selection even if another pool
  has capacity or appears in the provider diagnostic. For an ambiguous
  provider conflict code,
  check authoritative state before classifying it. A missing or
  temporarily unreadable row can leave the request unresolved. A row
  confirmed under the same owner ID and a different immutable parent
  means the requested allocation conflicts with committed state.
  Report that conflict as final with safe context. Keep the existing
  allocation for operator reconciliation. Guard the expected parent
  atomically when mutating the reservation, or use an equivalent documented
  provider guarantee that covers the check and write. A pre-read alone
  leaves a window for another write to commit.
  Apply `no_log` to tasks carrying credentials
  or sensitive bodies. Avoid interpolating arbitrary response text into
  facts displayed in logs, stats, or failure messages.

Verify a healthy job and exact replay, a plausible reply that disagrees
with committed state, a retryable uncertainty, and a confirmed final
conflict. Observe the provider state after each job to catch unintended
changes made while handling an error.
Inspect verbose job events for sensitive fields. Verify cleanup with the
recorded input alone after a job that failed to confirm its result.
