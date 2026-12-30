# Budget a supplied deadline

Place `timeout` at the task level alongside `retries` and `delay`. An action
that exceeds it fails the task and enters `rescue`. Choose the timeout with
headroom over a cold probe in the intended execution environment, including
module startup and the guest API call.

For `R` retries, `D` seconds of delay, and an action timeout of `T` seconds,
allow `(R + 1) × T + R × D` seconds per probe. `R × D` covers just the sleeps.
Add the budgets for all sequential gates and reserve time for Ansible overhead,
the failure diagnostic, and required cleanup. For example, with a 60-second
budget and a measured probe latency that supports a 5-second action timeout,
three retries with a 2-second delay budget 26 seconds for the CRD. Two retries
with a 3-second delay budget 21 seconds for the Deployment. Together these
leave 13 seconds of headroom. Choose the timeouts and polling intervals for the
actual startup behavior and deadline.

With `wait: true`, the Kubernetes collection can spend one `wait_timeout`
on existence and a fresh `wait_timeout` on the condition. An API call can
extend the elapsed wait. Enforce a separate overall deadline when the vendor
needs a strict wall-clock bound.

Measure elapsed time on the ordinary clock from the specified start point
through the failure diagnostic and any cleanup counted by the deadline. Test
immediate and delayed readiness. Block each gate in turn and let preceding
gates take time to become ready. In an offline fixture, make the ambient cluster
look ready while the guest is blocked. Confirm that the first Subscription
mutation follows all required guest observations, blocked installs name the
unmet condition without exposing credentials, and a later retry converges.
