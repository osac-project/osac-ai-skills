---
name: byon-reconcile-and-recover
description: Makes OSAC Fabric Manager operations converge across replays, asynchronous acceptance, concurrent jobs, and cancellation. Use to repair partial provider state or ensure cleanup survives in-flight writes.
metadata:
  version: "0.6.3"
---

# Reconcile Fabric Manager state

Read "Rules every task follows" and "Retry and job behavior" in the
target release's Fabric Manager guide
(`docs/guides/networking/customer-fabric-manager-guide.md`).
Reconcile backend state by OSAC API ID using an atomic upsert or a
read-and-repair flow. Include allocations made by a job that never
reported success.

- On create or apply, repair incomplete state and converge changes.
  An existence check alone can hide a half-configured resource or a
  changed SecurityGroup rule set. Reuse an accepted VNI or address.
- Use atomic mutations against shared pools, ACLs and translations, or
  use the backend's conflict mechanism and let OSAC retry. Scope updates
  by domain and API ID so distinct resources with the same address
  ranges cannot remove or overwrite each other's state.
- Register a global ExternalIPPool by its API ID and single CIDR without
  a tenant field. Route its CIDR into the fabric and make every eligible
  address allocatable. A confirmed inability to serve the full eligible
  range is final. A temporary provisioning error is retryable. Scope pool
  deletion to that pool. An ExternalIP
  reservation has its own ID and lifecycle. A dependency conflict
  calls for a bounded wait or retryable cleanup failure. Let the
  reservation's owner release it before retrying pool deletion.
- A provider acknowledgement can mean accepted and pending even when
  the HTTP call succeeded. Check what the provider contract says, for
  example whether HTTP 202 represents in-flight work. Handle a lost reply
  the same way when the provider may have accepted the write. Read back
  the resource by API ID with bounded polling if supported. Return its
  published result after verifying committed state. If acceptance or
  commitment is unresolved at the deadline, publish a typed retryable
  error so a fresh OSAC job can converge. On the guide's release, the AAP
  networking job limit is 60 minutes. Leave headroom for validation,
  error publication, and cleanup when budgeting provider calls and polls.
- A canceled AAP job can leave backend work in flight. Use a documented
  ordering guarantee or persistent delete marker keyed to the API ID
  so late work cannot recreate deleted state. Start cleanup from the
  stored request. The canceled worker may never receive the provider
  acknowledgement or publish a result. Treat an asynchronous delete
  acknowledgement as pending until the provider confirms absence and
  its documented guarantee prevents late completion. If you cannot
  verify both within the job budget, report a typed retryable failure.
  If the provider reports an independently managed dependency, return a
  typed retryable failure while cleanup remains blocked. Leave that
  dependency to its owner. Accepted create work can materialize in the
  meantime, so reconcile the same API ID from the stored request on a
  fresh delete.
  Admit the provider's documented pending and retired response statuses
  to the Ansible HTTP task for explicit classification. If the provider
  rejects a create, apply, attach, or reserve because its ID is retired,
  publish a final `osac_error` using the release guide's result and error
  procedure.
- For delete or release, confirm absence after pending work settles or
  the provider prevents it from recreating the resource. A documented
  terminal response can establish both. For a permitted no-op, document
  the manager that enforces policy and return ordinary success.

Verify repeated create, changed input where supported, partial state,
delayed deletion and repeat-delete with independent backend snapshots.
Test cancellation only on an isolated backend with disposable resources,
test credentials, and fresh API IDs. Interrupt the test create after provider
acceptance. Start cleanup with the original stored input and no create result,
then advance accepted backend work independently. Include a cleanup conflict followed by late
completion before the dependency clears. Check the selected resource and
same-CIDR neighbors after the scheduler runs and after the next delete.
