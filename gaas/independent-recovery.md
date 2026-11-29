# Lobby: permanent deletion and independent recovery

Implementation prepared 2026-11-29. This document describes the new opt-in
protocol, not an assertion that it is deployed or accepted against live worlds.
Production ownership and secret recovery remain in the LabOps GaaS runbook.

The first staged operator image exposed an in-cluster authentication regression:
adding `--request-timeout` makes kubectl treat its configuration as overridden
and skip service-account fallback. The prior operator was restored while this
was fixed. Calls retain a subprocess deadline without that cluster override.
CI now mounts a fresh synthetic service-account tmpfs and exercises the packaged
kubectl against a local TLS API, with external networking disabled. This caught
a boundary that pure controller fixtures and Pod Ready cannot validate.

## Compatibility and activation

Keep every existing catalogue key/image descriptor immutable. Publish a new
runtime/operator pair through `gaas-build`, then introduce a new catalogue key
with `recoveryProtocol: 1`. Existing rooms default to `workloadPolicy: Retain`
and `bootstrapProtocol: 0`; neither policy is silently changed. The new policies
are immutable for a given room. `recoveryEnabled` and `deletionEnabled` are
separate operator gates and remain absent/false until acceptance. Lobby has no
storage or workload write credentials.

New rooms using bootstrap protocol 1 first require a Git authorization bound to
their actual resource UID. After initialization, a verified initial checkpoint
and a second Git marker establish the world before public startup. Both child
deliveries retain the original creation request/state. Losing Kubernetes status
or recreating a resource cannot turn an established world into `New` again.
An ambiguous Git delivery is retained for review, never blindly dispatched twice.

## Protected stop and reassembly

An offline backup embeds the complete immutable release descriptor and supported
configuration inside the encrypted world. Restic restores the exact new snapshot
and checks SQLite integrity. Only then is the versioned recovery manifest
published in the same encrypted repository and read back for comparison. Data
and catalogue snapshots receive `lobby-protected` at creation; retagging would
change their immutable IDs. The independent key archive and binary snapshot
must also be readable before releasing local data.

With an explicitly selected `Ephemeral` policy, the coordinator excludes every
writer, verifies the current stop/UID/generation and physical claim/node binding,
then removes the exact PVC with a UID precondition. It waits for PV reclamation
before declaring suspension complete. Unknown writers, an unhealthy former
node, `Retain` reclaim policy, changed intent, failed backup or missing dependency
keep the local copy. Completed release no longer depends on the old node.

Restart restores the exact selected snapshot to staging, validates the saved
profile/release, atomically publishes the world and installs the saved binaries.
A verified restore does not immediately repeat a full backup. Credentials can
be reconstructed from the separately encrypted key archive; the parent key is
never mounted into a game, purge or restore pod. A cold control-plane recovery
automatically rebinds only a confirmed suspended request. A formerly running or
ambiguous incarnation requires explicit writer exclusion and operator review.

## Permanent deletion

The owner submits a distinct irreversible delete intent bound to the current
room UID. Its retained Git tombstone prevents later reactivation or UUID reuse.
The coordinator freezes/removes owned controllers, excludes all writers and
waits until prior temporary storage leases have expired, including the actual
signed expiry plus a clock margin. This can take two hours; Lobby displays the
waiting stage instead of claiming completion.

Separate jobs receive only prefix-scoped temporary credentials and purge the
exact world and recovery-key repositories, including unfinished multipart
uploads. They neither receive the parent credential nor delete shared binaries,
buckets or gateway state. The coordinator then removes the identified local
volume, waits for reclamation and removes instance-owned dependencies. Final
proof requires both remote prefixes empty and runtime/volume/dependencies absent.
The account/command audit and Git tombstone remain. This is application/provider
deletion, not a promise of physical secure disk erasure or control over unrelated
operator archives.

## Failure handling and verification

Never clear a blocked receipt, replace a PVC, force-delete a writer, prune a
protected snapshot or reset an uncertain delivery merely to unlock the UI.
Restore connectivity/keys, inspect the exact identity and dependency first.
Failed one-shot jobs deliberately require a reviewed retry; no retry nonce or
automatic fencing is invented by this protocol. A failed creation which never
obtained a room UID currently needs operator review before discard.

Offline checks: `python3 -m unittest discover -s gaas/tests` and
`python3 -m unittest discover -s docker/tests`. The latter includes an actual
networkless Restic publish/erase-test-copy/restore roundtrip. CI repeats the
operator suite and roundtrip using the published images without external
networking. These prove contracts and executable packaging, not a live game or
storage-provider purge. Before enabling, use fresh exact-approved disposable
resources to test R2 multipart scope, real UID-precondition deletion/PV reclaim,
same-world reassembly and failure retention. Existing worlds are excluded.

Storage limits/retention pruning, partition fencing, real client acceptance and
cross-node recovery remain explicit rollout gates. Protected snapshots currently
accumulate; `backupLimitsEnforced` stays false. Do not advertise enforcement or
unrestricted tenant hosting until those separate controls are implemented.
