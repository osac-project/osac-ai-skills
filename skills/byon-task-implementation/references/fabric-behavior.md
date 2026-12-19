# Fabric implementation checks

Use the target release's Fabric Manager guide for the enabled profiles and
complete job inputs.

## EVPN and gateway

- Extend the VirtualNetwork IP-VRF and Subnet MAC-VRF to the hub. Import
  and export `0:<l3_vni>` and `0:<l2_vni>` respectively, regardless of
  the peering AS. Carry VXLAN on UDP 4789 with type-3 ingress replication.
- OVN-Kubernetes serves the overlay gateway. The fabric only answers ARP
  for `gateway_ipv4` if it also serves that gateway. If it does, prefer
  the same MAC (`0a:58` plus the four gateway IPv4 bytes), or document the
  dual-MAC behavior and verify it in the lab.

### Diagnose a missing parent VNI

Compare the running operator and AAP execution-environment image digests
with the target release. Check the resolved NetworkClass manager pair and
network type. Use the VirtualNetwork API ID to correlate the hub
VirtualNetwork CR, its Fabric create job's final `osac_result`,
and the stored Subnet input and actual AAP launch input, if dispatched.
Read the accepted VNI on the hub CR.

In Kubernetes-backed EVPN releases that wait for `status.l3Vni`, a
missing value can block fresh Subnet dispatch. If no job was launched,
capture the Subnet CR's Ready condition and its message. Escalate that
handoff to the administrator with the correlated evidence. Provider state cannot
populate OSAC's accepted status or satisfy a Kubernetes consumer of it.
Keep the release-specific result shape. Publish the stable integer
`l3_vni` when the contract requires it and omit it when the contract
forbids it.

## Physical worker ports and DHCP

- Repair Fabric DHCP over `ipam.physical_ipv4_cidrs` before moving the
  selected physical port to the Subnet. Keep the overlay and physical allocation paths
  isolated. Verify that fabric DHCP offers cannot leak to overlay VMs
  before sharing a segment.
- OSAC dispatches `query_dhcp_lease` after `NetworkHandoffComplete`.
  Its result records the lease separately from attachment readiness.
- Delete reverses the selected port's attachment using the original input,
  including restoration to the provisioning network where the manager
  moved it from one. Keep shared Subnet DHCP enabled. Make cleanup safe
  when replayed. Some backends detach
  additional ports during apply. Document that behavior and any operator
  restoration it requires. Document how the provider enforces policy on
  physical ports.

## Traffic and policy

- DNAT covers all ports and protocols. Preserve the routing-domain
  scope even when the same IPv4 address appears in several domains.
- Preserve the outside client's source on inbound DNAT. Traffic arriving
  from a VirtualNetwork through its NATGateway, including hairpin traffic,
  retains the NATGateway source as seen by the target. Replies follow the
  inbound translation even when the destination network has no NATGateway.
  New outbound connections use the source network's NATGateway. That SNAT
  rule allows no new inbound connections.
- Implement stateful SecurityGroup rules or ship documented no-ops for
  the SecurityGroup and VM Fabric attachment hooks. A stateless ACL
  cannot reproduce the reply semantics. Advertise `security_group_icmp`
  only when the manager supports it under the release contract, including
  its documented no-op allowance. The NetworkClass accepts ICMP only
  when every selected manager declares support. Port bounds are both
  present for TCP and UDP and absent for ICMP and `all`.
