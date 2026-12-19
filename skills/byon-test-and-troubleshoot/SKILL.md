---
name: byon-test-and-troubleshoot
description: Tests OSAC Fabric Manager tasks through release-matched Ansible and AAP and verifies provider state. Use to reproduce a regression, diagnose a failed job, or validate a provider release.
metadata:
  version: "0.5.1"
---

# Prove the provider behavior

Use the release-matched Fabric Manager Guide, execution environment, and
generic AAP playbook. Start from the recorded job inputs and identify the
resource API ID, expected result, and state the provider owns. Inspect the
actual play exit and final stats alongside an independent provider read.
Use the [verification checklist](references/verification.md) for standalone
job artifacts and deployed data-path tests.

For any regression, reproduce the observed failure with the recorded
input on a disposable backend. Verify the repaired behavior on the same
input, then check replay, cleanup, and the state of neighboring resources.

For a SecurityGroup replacement:

1. Establish the old policy in the backend and retain an active test
   binding. Change one rule list and explicitly clear the other where the
   workflow requires it. A missing field and an empty list can reach
   different provider code paths.
2. Pick inputs where the broken behavior is observable within provider
   limits. A test of stale rules must reach the rewrite and demonstrate
   the unwanted rule. A capacity error before the rewrite cannot prove it.
3. Run the same update with the repaired role. Compare both stored lists
   and confirm the binding and unrelated policies remain unchanged.
4. Replay the exact accepted input through the playbook. Verify state
   after replay. Separately submit an over-capacity input and confirm a
   final error with the accepted policy and binding still intact.
5. Follow OSAC's dependency order for teardown. Remove the test attachment
   before calling the group delete hook. Repeat the delete and verify that
   unrelated policies remain.

Keep disposable provider state and test IDs separate from deployment state.
For deployed failures, follow NetworkClass status, the recorded task input,
and the AAP job to distinguish dispatch, invalid results, and provider
reconciliation. Report standalone job behavior, deployed data-path checks,
and release-specific conformance as separate evidence. For a profile
without shipped tests, use the
[manual evidence checklist](references/verification.md#record-manual-evidence).
