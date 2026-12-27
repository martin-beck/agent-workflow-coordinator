# Changelog

## 0.7.28 - 2026-12-27

- Avoid quadratic copying when projecting long SQLite event histories while
  preserving history validation and redaction behavior.

## 0.7.27 - 2026-12-23

- Support checkpoint and recovery validation of linked worktrees owned by
  independently verified product clones while retaining origin, ancestry,
  branch, registration and backlink checks.
- Bound SQLite checkpoint projections without discarding authoritative history,
  and reject migration to Git when it would lose checkpoint records.

## 0.7.26 - 2026-12-23

- Add explicitly authorized network-only execution without exposing project,
  state, source, or Git metadata; isolate and terminate detached descendants.
- Preserve optional descriptor-based credential handoff and account for network
  operations as external effects. Network destinations remain unrestricted.

## 0.7.25 - 2026-12-23

- Record concurrent unbound command completions atomically against their own
  reservations, and fence journal operations across authority migration.
- Recover an exact prepared execution fence before dispatch using owner,
  revision and execution identity, while keeping ambiguous dispatches fenced.
- Expired owner leases require the documented stricter abandonment procedure;
  mixed coordinator versions during active executions remain unsupported.

## 0.7.24 - 2026-12-22

- Project only the selected linked-worktree Git metadata for publication and
  bind the reviewed branch and commit while holding publication fences.
- Preserve execution reservations and Git fences when helper or descendant
  termination cannot be confirmed, including helper crashes and interruptions.
- Publication remains subject to trusted cooperating writers and documented
  process-isolation assumptions; ordinary shared-writable Git metadata still
  requires a private checkout or corrected permissions.

## 0.7.23 - 2026-12-22

- Repair SQLite campaign and resume-card views for large histories with verified
  bounded projections, while retaining full-authority privacy validation.
- Reject private paths in decoded nested task and session metadata, including
  Windows paths, before rendering either view.
- Oversized history with an unverifiable redacted boundary still fails closed;
  projection recovery for that case remains tracked as AR-0150.

## 0.7.22 - 2026-12-22

- Bound SQLite task projections while preserving complete authoritative task
  history, privacy checks, and explicit full-history access. Prevent lossy Git
  migration and preflight projection failures before ordinary mutations.
- Preserve command-result evidence when execution completes but projection or
  accounting fails. Recognize generated autonomy and privacy-repair events.
- Oversized history with an unverifiable redacted boundary still fails closed;
  projection recovery for that case remains tracked as AR-0150.

## 0.7.21 - 2026-12-21

- Add audited, revision-fenced correction of legacy acceptance evidence while
  preserving the prior record and rejecting unverifiable replacements.
- Support paired SQLite backups and isolated recovery with newly provisioned
  control and fencing identities. Recovery requires trusted private artifacts
  and does not replace or fence a live authority on another host.

## 0.7.20 - 2026-12-21

- Add revision-fenced dependency editing for Git and SQLite authorities, with
  graph validation and protection for started or completed dependents.

## 0.7.19 - 2026-12-21

- Recover complete stale worktree and branch bindings through an audited,
  revision-fenced transition, preserving execution and checkpoint continuity.
- Repair privacy-unsafe legacy task history through bounded, audited recovery
  while rejecting ambiguous or unsafe history changes.

## 0.7.18 - 2026-12-19

- Fix SQLite issue-series creation with a provisioned barrier by reusing the
  caller-owned lock when reading its admission snapshot, avoiding self-deadlock.
- Preserve lock-guard identity across the public launcher and packaged runtime,
  and reject conflicting coordinator module instances.

## 0.7.17 - 2026-12-18

- Fix SQLite issue-series creation and publication with a provisioned mutation
  fence by reusing the owned coordinator lock without weakening lock ordering.
- Align release and runtime versions and keep the vendored runtime below the
  coordinator state-file size limit.

## 0.7.15 - 2026-10-15

- Admit only the exact `repair-predicate-ledger` transition past stale historical
  ledger validation long enough for its strict append-only repair checks; all
  ordinary lifecycle admission remains fail-closed.

## 0.7.14 - 2026-10-15

- Preserve invalid historical predicate-ledger rows during audited correction while
  strictly validating the completed target, fresh candidate, predicate, evidence
  class, references, and digests.

- Add an audited, bounded post-acceptance predicate-ledger repair transition
  that preserves historical rows and rejects active, stale, malformed, or
  unsafe requests.

## 0.7.11 - 2026-10-14

- Permit the legacy-key repair route to clear invalid historical key metadata
  while retaining the branch recorded by a completed task.

## 0.7.10 - 2026-10-14

- Repair legacy worktree metadata on inactive historical tasks through the
  existing exact-revision, exact-value mutation route. This unblocks state
  validation without reopening completed task history.

## 0.7.9 - 2026-10-14

- Add `handoffctl abandon-execution` for the narrow state-root recovery case where an expired,
  workerless execution fence has no matching durable result. The command requires exact
  execution identity and local evidence, preserves matching-result recovery, and records a
  bounded structured abandonment audit instead of permitting task-file edits.
- Split execution-fence lifecycle code from the `handoffctl` façade into stable,
  independently testable libraries while retaining the public CLI and helper contracts.

## 0.7.2 - 2026-10-13

- Contain change-drift and bound execution worktrees to their declared direct
  checkout, including traversal, product-alias, symlink, and replacement-race
  defenses. Bound Bubblewrap executions retain the admitted directory
  descriptor through mount setup.
- Permit structurally valid worktree metadata in projection-only state while
  rejecting empty or malformed local-root configuration.

## 0.7.1 - 2026-10-13

- Honor `TLC_RUNTIME_ROOT` as the formal verifier workspace parent when an
  explicit `TLC_WORK_ROOT` is absent. This keeps hosted verification inside its
  configured writable runtime area while preserving explicit-root precedence.

## 0.7.0 - 2026-10-13

- Add the focused-autonomy program: durable execution envelopes, change-drift
  guards, predicate evidence ledgers, assumption revalidation, compact
  drift-aware resume cards, retry circuit breaking, a read-only cross-session
  campaign projection, and local autonomy-limit escalation policies.
- Preserve task authority in the underlying lifecycle records. Campaign and
  resume views are validated projections, so they can improve long-running
  autonomous work without creating a second mutation authority.
- Keep all workflow progress locally operable: no signature, authentication,
  authorization, or external-review prerequisite is required for lifecycle
  progression or release qualification.

## 0.6.0 - 2026-10-12

- Add revision-bound, durable execution envelopes for active tasks. They carry
  immutable task/spec identity, declared command classes, bounded path scope,
  evidence, and stop conditions; bound execution uses a private Bubblewrap
  root when available and fails closed when it is not.
- Add exact `execution-start`, `execution-finish`, and `recover-execution`
  lifecycle paths. A durable execution fence is committed before a bound command
  starts, blocks conflicting lifecycle changes, retains ambiguity after a
  failed result/completion path, and requires verified recovery after expiry.
- Cover Git two-clone and SQLite multi-process execution-fence contention, hostile
  path/mount behavior, completion failures, and the corresponding bounded
  execution-fence lifecycle model.

## 0.5.2 - 2026-10-11

- Add durable, candidate-bound protected-main publication jobs to the opt-in
  fast-receipt publisher. Jobs fence duplicate candidate admission, bind an
  expected remote base, require an explicit Git push lease and an exact remote
  candidate observation before success, and preserve ambiguous outcomes for
  re-observation rather than blindly retrying.
- Add bounded publication-model guidance and focused migration, lease,
  recovery, and publisher regression coverage.

## 0.5.1 - 2026-10-11

- Make an exact, still-authorized `handoffctl bind-worktree` retry an
  idempotent no-op in both Git and SQLite backends. The retry records no new
  lifecycle mutation, projection update, or Git commit; conflicting,
  incomplete, stale, expired, or otherwise unauthorized bindings still reject.

## 0.5.0 - 2026-10-11

- Fence snapshotless expired-claim recovery to the original boot and PID
  namespace using a privacy-safe boot digest. Older two-field claim identities
  remain valid for ordinary lifecycle operations but cannot authorize
  snapshotless recovery; use a v0.5.0 vendor before writing scope-bound
  identities.
- Add the exact-revision `handoffctl bind-worktree` transition for claimed
  legacy tasks with empty branch/worktree metadata. It validates Git branch
  identity without accepting expanded shorthand, validates the bounded
  worktree key, rejects active identity conflicts, and preserves atomic Git
  and SQLite lifecycle semantics.
- Extend the lifecycle model and hostile tests for unbound, bound, stale,
  expired, conflicting, and replayed worktree-binding states.

## 0.4.1 - 2026-10-09

- Add the opt-in `handoffctl fast observe --max-age-seconds N` bounded-age
  Git observation contract. It coalesces concurrent scans without claiming
  strict snapshot/doctor equivalence, protects receipt capacity, and fails
  configuration/binding/backend changes closed.
- Model bounded cache age, expiry, input change, timeout, and single-flight
  behavior in the formal observation contract.

## 0.4.0 - 2026-10-09

- Add an owner- and revision-bound `accept` command to record validated task-spec
  acceptance metadata before `release --status done`. Existing done admission remains fail closed.

## 0.3.59 - 2026-10-09

- Qualify the Git contention repair across independent workers using the real
  snapshot, doctor, claim, heartbeat, update, run, release, and reconcile CLI routes,
  with durable outcome audits and hostile recovery probes.
- Make Git `doctor --live` scan outside the authority lock and validate under a
  shared lock, preserving structural errors when a live observation is overtaken.

## 0.3.58 - 2026-10-08

- Add an exact-revision `unblock` transition for externally blocked tasks while preserving
  session-bound pause restoration and rejecting ambiguous cross-mode provenance.
- Reduce Git-backend worker stalls by observing product/GitHub state outside the authority lock,
  fencing overtaken scans, and preserving commit/push requests when scans overlap.
- Add private lock timing traces and reproducible disposable contention probes, including an
  Agent Systems Benchmark scale cross-check.

## 0.3.57 - 2026-10-07

- Align the Coordinator package and runtime metadata with the signed v0.3.57 release.
- Preserve the immutable, superseded v0.3.55 and v0.3.56 tags without vendoring them.

## 0.3.55 - 2026-10-07

- Align the Coordinator package and runtime metadata with the v0.3.55 release.

## 0.3.53

- Keep downstream-owned formal qualification artifacts out of coordinator vendor snapshots.

## 0.3.52

- Align runtime and package version metadata after the rejected v0.3.51 state-worktree tag.


## 0.3.27

- Add the independently reviewed, internally bound commit-phase dispatch seam;
  public apply, rollback, release, and Dispatch remain rejection-only.

## 0.3.26

- Recover checkpointed SQLite sidecars left by a killed writer while rejecting
  live, aliased, or identity-changing sidecars before restore.

## 0.3.25

- Include the board metrics module required by SQLite initialization and
  migration in vendored state snapshots.

## 0.3.24

- Include the complete runtime mutation dependency closure and preserve the
  canonical task-record schema path in vendored state snapshots.

## 0.3.23

- Bind runtime dispatch to the selected immutable release and retain concrete
  rollback admission evidence.
- Include the versioned runtime bootstrap dependency closure in vendor
  snapshots.

## 0.3.22

- Carry validated SSH/client capability metadata through UI request envelopes.

## 0.3.21

- Make workflow-ui the mandatory human-decision channel and require GUI-first/TUI-fallback routing.

## 0.3.20

- Make `workflow-ui` the mandatory human-decision channel with GUI-first/TUI-fallback routing.

## 0.3.19

- Generate TUI Markdown in deterministic dependency-first order and reject AR dependency cycles.

## 0.3.18

- Fail closed when important agent decisions bypass the workflow TUI.
- Classify design, impact, uncertainty, and policy signals before routing.

## v0.3.17 - 2026-09-18

- Publish the TUI event-journal reader for durable, revision-aware inspection of
  Coordinator session handoffs without enabling mutation.

## v0.3.16 - 2026-09-18

- Publish Markdown documents through the Coordinator/TUI handoff while preserving
  revision-bound sessions, explicit human-interaction triggers, and fail-closed
  response handling.

## v0.3.14 - 2026-09-18

- Expose the autonomous-before-human TUI escalation planner and preserve
  explicit, revision-bound decision batching.

## Unreleased

- Restore the shared TLC runner and its focused tests to downstream vendor snapshots without
  overwriting downstream-owned formal models, attestations, or verification entry points.
- Add an explicitly classified, exact-commit development sync path without weakening the existing
  tag-bound release sync contract.

## v0.3.13 - 2026-09-18

- Accept protected lightweight Git tags as sufficient release identity while
  retaining exact tag/source binding and optional annotated-tag verification.

## v0.3.10 - 2026-09-18

- Add the Coordinator TUI bridge adapter with typed, fail-closed response handling.
- Add unsigned release-candidate identity validation and portable signing-command guidance.

## v0.3.8 - 2026-09-15

- Publish the complete formal-runtime vendor closure under a new immutable release tag because
  the existing v0.3.7 tag targets an earlier coordinator commit.

- Shard oversized generated `STATUS.md` views into deterministic linked pages while keeping the
  complete graph, dependency index and AR inventory discoverable and every file below 200 KiB.
- Keep Git-backed lifecycle transitions available when unrelated claims are expired or unrelated
  tracked files already have privacy or size findings, while retaining strict target, graph,
  generated-view, and active owner/branch/worktree validation.
- Reject and roll back privacy or size findings newly introduced in mutation-owned files.
- Prove two-actor simultaneous-expiry recovery admission in a focused TLC model.
- Fence wrapped commands started from a product checkout to the active task's declared worktree
  and branch.

## v0.3.7 - 2026-09-14

- Include the TLC runner and upgrade-runtime tests in vendor snapshots so downstream formal and
  coverage gates execute the complete shipped coordinator runtime.

## v0.3.6 - 2026-09-14

- Allow a `superseded` dependency to satisfy readiness only through an explicit,
  validated `superseded_by` chain ending in a completed task, with Git and SQLite parity.

## v0.3.5 - 2026-09-09

- Keep the non-CLI SQLite storage module non-executable and remove its misleading shebang.
- Verify clean vendor snapshots preserve valid shebang and executable-mode combinations.

## v0.3.4 - 2026-09-08

- Refactor Git and SQLite reconciliation below the downstream CCN 14 compatibility ceiling.
- Enforce the pinned Lizard complexity gate in local development and CI.

## v0.3.3 - 2026-09-08

- Allow the exact vendored SQLite coordinator test fixture to contain its required UUID.
- Exercise full initialized-state validation after vendor synchronization.

## v0.3.2 - 2026-09-08

- Keep the vendored runtime version consistent with project release metadata.
- Add a regression that prevents release metadata and runtime version drift.

## v0.3.1 - 2026-09-08

- Enforce the exact Huawei 2026 copyright and SPDX MIT pair on every tracked first-party source.
- Preserve executable shebangs and TLA+ MODULE prologues while checking headers locally and in CI.

## v0.3.0 - 2026-09-08

- Make embedded SQLite 3 WAL with `synchronous=FULL` the default authority for new projects.
- Retain the Git/Markdown backend as explicit opt-in and preserve legacy projects without migration.
- Add project-bound backend selection, strict relational constraints, exact-revision transactions,
  append-only events and durable command results.
- Add explicit, equivalence-checked Git-to-SQLite migration and SQLite-to-Git rollback export.
- Keep GitHub observation and publication optional and downstream of committed local authority.
- Add independent-process races, fault/negative tests and a storage/migration TLA+ refinement.

## v0.2.0 - 2026-09-08

- Share one repository-common lock across every local state worktree.
- Fast-forward clean behind replicas before writes and classify true divergence.
- Retry bounded read-only GitHub observations and classify exhausted failures.
- Preflight wrapped commands, fsync privacy-safe command outcomes before follow-up,
  and distinguish recorded-command reconciliation failures.
- Add the exact-revision `recover-expired` transition with a checked UTC deadline.
- Stage complete vendor snapshots before transactional rename installation.
- Extend TLC coverage to worktree lock identity, expired recovery, and durable
  post-command evidence.


## v0.1.4 - 2026-09-08

- Restrict coordinator commits to their explicit owned paths and preserve unrelated staged work.

## v0.1.3 - 2026-09-08

- Refactor generated-view and privacy helpers to satisfy stricter downstream complexity gates.
- Wrap the formal proof documentation for downstream Markdown policies.

## v0.1.2 - 2026-09-08

- Keep UUID privacy checks active except in required identity and contract files.
- Continue scanning project identity files for credentials, paths, addresses, and private keys.
## v0.1.1 - 2026-09-08

- Include the canonical contract test and tracked profile/binding schemas in every vendor pin.

## v0.1.0 - 2026-09-08

- Extract the shared coordinator runtime, deterministic status renderer and formal models.
- Add permanent project binding checked before normal command execution.
- Add pinned, checksummed, offline-capable vendoring and verification.
- Document integration, extension, agent operation, recovery and proof boundaries.
