# Verify the Fabric Manager

## Standalone Ansible

Run the release-matched generic playbook with the selected role and the
recorded job input. Set `ANSIBLE_SHOW_CUSTOM_STATS=true`. For scripted
checks, also set `ANSIBLE_STDOUT_CALLBACK=ansible.posix.json` and read
`global_custom_stats` with the play's exit status. Compare with an
independent read of the provider state.

For delete and detach fixtures, reuse the stored create or attach payload
and change only the task. Verify an identical replay and a repeated delete.
When testing a new create after teardown, generate fresh API IDs as
lowercase UUIDs and replace every reference in the related fixtures.
A tombstone can deliberately prevent reuse of a retired ID.

## Deployed lab

For each enabled profile with shipped conformance tests, check the
individual results even when the summary says `conformant`. Attach
the report to the Manager Design with the provider collection version
and provider EE image digest. For an uncovered profile, report lab
readiness separately. Verify the data path for the enabled profiles:

- Verify same-Subnet reachability and gateway traffic and correct EVPN
  route targets. Verify a second Subnet becomes READY with its L2 VNI
  routed in the parent IP-VRF. On `cudn_evpn`, VM attachments belong on
  the Subnet that owns the hub network for that VirtualNetwork.
- Verify VM egress through NATGateway, inbound ExternalIP DNAT, and a
  hairpin connection. Check source addresses, return traffic and separation
  of new outbound connections from inbound DNAT.
- For physical workers, verify port placement, DHCP handoff and lease
  isolation. Delete one worker and confirm a peer can still renew. For
  standard CaaS check API and `*.apps` reachability and verify pod egress
  uses the NATGateway's source address. Exercise ingress reserve/release when the release uses Fabric
  Manager hooks for that lifecycle.
- If the fabric enforces SecurityGroups, verify allow, deny and rule
  replacement across the physical path. With documented no-ops, verify the
  actual enforcement boundary.
- Verify teardown leaves no live provider objects for the API IDs. Observe
  a create stay PENDING while the backend is unreachable and become READY
  after recovery.

Record observed results independently for standalone hooks, release
conformance and live forwarding.
