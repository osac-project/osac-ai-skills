# Manager Design handoff

Publish a short design with generic prerequisites alongside the role. Share
deployment-specific network ranges, permission details, and secret-store
locators through an access-controlled handoff to the Cloud Infrastructure
Admin. Cover the following in the appropriate document:

- Network types, supported profiles, documented no-ops and implementation
  limits.
- Environment variable names, secret classification and their delivery
  source. Give the administrator the secret-store references.
- Hub permissions the role needs and the release-matched execution
  environment and registration.
- Provider installation prerequisites. Agree on BGP/EVPN peering, the
  gateway MAC choice and an underlay and hub NIC MTU of at least 1550 bytes
  when using the guide's EVPN profile. Supply the VTEP, leaf loopback,
  uplink and other infrastructure CIDRs for
  `global.networking.excludedIpv4Cidrs`. Record the agreed VNI range and
  headroom if the provider does not allocate VNIs itself. Agree on
  ExternalIPPool CIDRs and arrange their upstream routes to the fabric
  edge during installation. The pool hook routes each CIDR into the fabric.
- The applicable release conformance report and separately recorded lab
  data-path evidence. State which enabled profiles were actually exercised.
