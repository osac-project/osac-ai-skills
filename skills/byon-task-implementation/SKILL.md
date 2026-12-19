---
name: byon-task-implementation
description: Implements a selected OSAC Fabric Manager task in Ansible using recorded job input and a documented provider API. Use to map stored Subnet inputs, physical worker ports and leases, or routing and address allocations including standard CaaS ingress VIPs, policy rules, or attachment data to provider operations.
metadata:
  version: "0.6.0"
---

# Implement provider fabric hooks

Read the relevant "Task details" and complete inputs in Appendix A of
the target release's Fabric Manager guide
(`docs/guides/networking/customer-fabric-manager-guide.md`).
Confirm the provider API's concurrency, ownership, error and allocation
semantics before writing tasks. Use OSAC's supplied input snapshots.
Keep custom manager tasks in the provider's collection. For managers
shipped with OSAC, follow the existing roles under
`osac-aap/collections/ansible_collections/osac/templates/roles/`.

- For the VMaaS hooks, key backend ownership by the immutable `osac_job_vars.resource.id`
  and record that ID. Names, CIDRs, MACs and Kubernetes UIDs can help
  identify intent in a payload. They are unsuitable ownership keys.
  The tenant label is descriptive. Shared ExternalIPPool requests
  have no `tenant`.
- Allocate VNIs atomically and retain them on replay. For EVPN and
  physical workers, use the [fabric implementation checks](references/fabric-behavior.md).
- For an EVPN Subnet, find the VirtualNetwork by the recorded API ID
  and validate the provider VRF against `virtual_network.status.l3Vni`
  before creating or repairing the segment. An unavailable or pending
  allocation can be retried. A confirmed different parent VNI is final.
  A provider guard that establishes the same precondition is also valid.
  If the accepted value is missing, use the
  [parent VNI diagnostic](references/fabric-behavior.md#diagnose-a-missing-parent-vni)
  before changing provider state.
- A segment can already have its own L2 VNI and still need repair.
  Reconcile the same API ID in the recorded routing domain and retain
  that allocation. Use every recorded `ipam.physical_ipv4_cidrs` range
  for Fabric DHCP. An empty list leaves Fabric DHCP off. Preserve the
  separation of overlay, physical, and load-balancer ranges.
- After an uncertain repair, verify the committed segment and its
  recorded settings with a provider read or a safe same-ID operation.
  Return `osac_result.network_segment` with the recorded `network_type`
  as `type` and the confirmed integer `l2_vni`. If confirmation is
  unavailable, return a typed retryable failure.
- For Subnet delete and ingress release, use the stored request. Confirm
  absence after earlier accepted work settles or a provider guarantee
  prevents that work from recreating the resource. A documented terminal
  response can establish both conditions. If either remains unresolved
  within the job budget, return a typed retryable failure. Once both hold,
  already-absent cleanup succeeds without a result.

- Branch attachment apply and delete on `network_attachment.interface.type`.
  For `physical`, use `target.host_name` plus the interface name and MAC
  from the recorded request.
- Keep `query_dhcp_lease` read-only and scoped to the recorded Subnet.
  Match the interface MAC case-insensitively against the provider leases.
  Return the input MAC verbatim and a canonical IPv4 from the recorded
  physical ranges, excluding the parent Subnet network, broadcast and
  gateway. If the Subnet or valid lease is unavailable, or the lookup is
  ambiguous, return a retryable error.

- For releases that dispatch Fabric Manager ingress hooks, key both reserve
  and release by the stored `cluster_id`. Read an existing reservation by
  that ID before choosing a new address. Enumerate every recorded
  `ipam.lb_vip_ipv4_cidrs` range and exclude the parent Subnet's network,
  broadcast and gateway addresses. The endpoints of an allocation range are
  eligible unless they match one of those parent addresses. An iterator that
  drops each range's own network and broadcast can discard usable VIPs.
- Claim ingress addresses atomically within the recorded Subnet. If another
  ClusterOrder wins the candidate, publish a retryable `osac_error` and fail
  without publishing the candidate. Publish only the committed canonical
  IPv4 address as `osac_result.cluster_ingress.address`. Release by the same
  stored Cluster API ID. Apply the cleanup checks above before returning
  success. Release emits no result and preserves other clusters even on
  overlapping Subnets.

- Resolve bindings and translations from recorded target, network and
  address snapshots. Use the requested resource identity when updating
  shared policy or translation state. An ExternalIP reservation has its
  own lifecycle separate from an attachment or NAT rule. Inbound DNAT
  uses the recorded destination address and routing domain together. Route
  `tenant_virtual_network` destinations in the recorded VirtualNetwork and
  Subnet. Route `provider_management` destinations, such as a hosted
  cluster API endpoint, in the provider management domain. Apply the
  [traffic and policy rules](references/fabric-behavior.md#traffic-and-policy).
  Outbound SNAT covers the stored VirtualNetwork CIDR and uses the saved
  ExternalIP address. OSAC supplies `nat_gateway_context` for its own
  dependency validation. The manager may ignore it and use the top-level
  `virtual_network` and `external_ip` snapshots.
- Implement inverses alongside create/apply. Free the VNI as the final successful delete step, after removing
  the corresponding routing or segment state and its extension to the hub. Keep API-ID-owned cleanup usable when
  the provider parent is missing. Release an ExternalIP only through
  its own hook after dependents are removed.

Use the provider API's documented behavior to implement the role. Record
unsupported operations and verify what the provider can observe.
