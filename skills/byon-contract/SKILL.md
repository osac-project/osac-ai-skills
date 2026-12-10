---
name: byon-contract
description: Maps VMaaS and standard CaaS workflows to OSAC Fabric Manager task files, readiness gates, and teardown order. Use to plan hook coverage, assign manager responsibilities, or decide whether a documented no-op applies.
metadata:
  version: "0.3.1"
---

# Identify the Fabric Manager contract

Use the target OSAC release and enabled service profiles. Read the
Fabric Manager guide from that release, especially "The task files you
write", "What OSAC guarantees", and the matching task entries under
"Task details". The guide lives at
`docs/guides/networking/customer-fabric-manager-guide.md`. Use the copy
from the target release tag. If the release is unknown, consult the
[upstream guide](https://github.com/osac-project/osac/blob/main/docs/guides/networking/customer-fabric-manager-guide.md)
and state the profile and revision you assumed.

- Map the requested workflow to the named task files in the selected
  manager role. OSAC's generic playbook selects the role and task and
  supplies one `osac_job_vars` payload. For a custom provider manager, edit
  the provider's role and leave dispatch, job templates, CR status and
  controller logic with OSAC.
- A VirtualNetwork owns the fabric routing domain. Its Subnets own
  segments. Plan dependencies from the recorded parent snapshots and
  clean up children before a parent. For VirtualNetwork, Subnet and
  SecurityGroup, Fabric create runs before Kubernetes create, with
  the reverse order for deletion. A SecurityGroup rule update reruns
  the create hook in the same order.
- A VM's NetworkAttachment is distinct from ExternalIPAttachment.
  OSAC first runs Kubernetes apply, then creates the VM and reads its
  address. In a deployment with fabric policy, bind the recorded VM
  address to its selected SecurityGroups using the NetworkAttachment
  API ID. Network readiness requires successful Fabric apply even for
  an overlay no-op. Fabric cleanup follows VM teardown and precedes hub
  attachment cleanup. Apply and cleanup publish no Fabric result.
- ExternalIPAttachment and NATGateway run only the Fabric Manager.
  `attach_external_ip` and `detach_external_ip` manage inbound
  destination NAT in the recorded `destination.routing_domain`. For a VM
  target, attach waits for an allocated ExternalIP and a running, addressed,
  network-ready VM outside deletion. `create_nat_gateway` and `delete_nat_gateway`
  manage source NAT for new connections from the entire VirtualNetwork.
  Create waits for a ready VirtualNetwork and its allocated ExternalIP.
  Both pairs omit `osac_result`. Each ExternalIP has at most one consumer.
  Clean up each consumer before `delete_external_ip` releases its address.
- A documented Fabric no-op can satisfy eligible overlay SecurityGroup
  or attachment hooks when fabric enforcement is outside the deployment's scope.
  Ship a successful task for that hook. Under `cudn_evpn`, hub
  SecurityGroup enforcement continues. VirtualNetwork, Subnet, and
  CaaS physical attachment fabric responsibilities still apply.
- For a physical CaaS worker, Fabric runs `apply_network_attachment`
  before network handoff and the attachment becomes Ready after apply.
  After the worker reports `NetworkHandoffComplete`, `query_dhcp_lease`
  records its lease separately. Fabric undoes the physical attachment
  through `delete_network_attachment` during cleanup.
- For standard CaaS with provider networking enabled, include
  `reserve_cluster_ingress_ip` and `release_cluster_ingress_ip` as required
  Fabric Manager tasks. Follow "The task files you write" and
  "CaaS ClusterOrder ingress reservation" in the target release's guide
  for the readiness and cleanup order.
- A global ExternalIPPool is administrator-managed. Fabric handles
  `create_external_ip_pool` and `delete_external_ip_pool`. OSAC orders pool
  deletion after its ExternalIP reservations have been released.

Return the hook list, owner for each action, required dependencies and
any release-dependent behavior that affects the provider implementation.
