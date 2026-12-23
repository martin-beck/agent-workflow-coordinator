# Extending the coordinator

## Downstream extensions

Keep these in the consuming state repository:

- task-schema constraints and additional metadata;
- project worktree/branch naming rules;
- development, verification and publication policy;
- extra read-only reports derived from task data;
- project-specific tests and CI integration.

A downstream extension must not bypass the repository-common coordinator lock, alter task files
during a read, mutate generated files directly, or monkeypatch a vendored module in production.
Prefer a separate deterministic command that consumes snapshots when the existing optional status
view is insufficient.

A project may extend only the task-spec evidence vocabulary with a tracked
`task-spec-policy.json` at the bound state root. The schema is
`schema/task-spec-policy.schema.json`. The version-1 file contains only
`schema_version` and `additional_evidence_classes`; additions are lowercase
hyphenated identifiers and cannot duplicate, remove, or reinterpret a built-in
class. The Coordinator rejects untracked, dirty, oversized, symlinked, replaced,
or malformed policy files before lifecycle effects. Environment variables,
runtime configuration, command arguments, home directories, and network input
cannot select another policy.

## Upstream extensions

### Predicate evidence ledger

Spec-bound tasks may use `handoffctl accept --predicate ID --candidate-ref PATH`
with `--candidate-digest` and the evidence artifact's `--evidence-ref` and
`--evidence-digest`.  Both references are bounded repository-relative regular
files and their SHA-256 digests are verified before the transition commits.
Every accepted predicate is bound to the current candidate.  Recording a new
candidate requires `--reopen`; existing passing predicates become `stale` and
must be accepted again for the new candidate before `release --status done`.
This proves artifact identity and binding only, never the semantic correctness
of arbitrary evidence.  `snapshot TASK` emits `NEXT_UNMET_STEP` when a
specification still has a predicate without current-candidate passing evidence.

### Assumption revalidation

`handoffctl assumption` records an opt-in, bounded history for inputs whose
freshness matters to a task. A declaration names a `base` Git HEAD, a
dependency task revision, or a regular-file `observation`, and explicitly
chooses `--material` or `--non-material`. The Coordinator compares each active
material binding before `accept` and `release --status done`. A changed binding
requires either `assumption revalidate` (which records the new binding) or
`assumption dispose --reason ...`; non-material assumptions remain visible but
never block these transitions. This is a local developer workflow control, not
an authentication, signature, or reviewer gate.

An installation may also opt into `autonomy-limits-policy.json` at the bound
state root. Its version-1 schema declares one or more bounded maxima for elapsed
time, retries, commands, local diff size, self-reported cost units, and declared
external side effects. The file is a tracked, clean, regular Git blob; a missing,
replaced, dirty, oversized, or malformed policy rejects command admission.
Limits are workflow controls, not authentication or approval controls. A breach
records a privacy-safe diagnostic hold on the current task revision. The active
owner can clear that exact hold with `autonomy-limits dispose` and a concise local
reason; no signature, account, external service, or reviewer is involved.

Change upstream when behavior affects:

- lifecycle transitions, ownership, revisions or dependencies;
- lock acquisition, timeouts or transaction rollback;
- command execution/recording and replication;
- project binding or trusted identity;
- the tracked profile schema;
- a common generated view or vendor format.

An upstream change needs unit and multiprocess fault tests, compatibility fixtures for all known
profiles, documentation, and a version bump. Update TLA+ whenever the abstract transition, lock,
binding, safety or liveness contract changes.

Storage implementations conform to the `Backend` protocol in `sqlite_storage.py`: load one
consistent task snapshot and durably append command evidence. Mutations must preserve the shared
lifecycle functions, exact-revision semantics, permanent binding and deterministic projection.
New embedded or server backends require schema migration, crash recovery, independent-process
stress tests and updated best-effort model guidance where useful; executable
downstream backend plugins are not supported.

## Compatibility rules

- Patch releases preserve CLI, record and profile schemas.
- Minor releases may add backward-compatible commands or optional profile fields.
- Major releases may intentionally migrate schemas and require a documented downstream procedure.
- Vendor sync never changes the downstream profile or binding.
- Vendor sync and upgrade never change `coordinator.backend.json` or create a SQLite database.
- A consuming repository pins one exact tag and commit; ranges and floating branches are forbidden.
- Bug-for-bug compatibility is not required for behavior documented as a defect, but the release
  notes and regression tests must name the correction.

## Adding a profile capability

Propose the smallest deterministic setting, define its type and default, update both JSON Schema and
runtime validation, add enabled/disabled tests, document its effect, and verify it cannot weaken the
binding or concurrency contract. Avoid executable plugin paths in tracked configuration: importing
arbitrary project code into the mutation process would enlarge the trusted computing base.

# Audited predicate-ledger repair

## Legacy acceptance correction

For a completed, unowned task whose legacy passing acceptance contains the
all-zero placeholder digest, `repair-legacy-acceptance TASK --expected-revision
REV --old-acceptance-digest DIGEST --evidence-class CLASS --evidence-ref PATH
--evidence-digest DIGEST --reason REASON` replaces only that placeholder. The
old digest is SHA-256 of the UTF-8 JSON object encoded with sorted keys, compact
separators and ASCII escaping, prefixed with `sha256:`. The replacement must be
a bounded local UTF-8 regular file beneath the state repository, with no symlink in
its path and bytes matching the supplied nonzero SHA-256 digest. Its exact bytes
are retained in the authoritative task record (up to 32 KiB), so later changes
to the source path cannot change committed evidence. Evidence is subject to the
normal public-state privacy checks. Inspect the
evidence and task independently before invoking the command: matching bytes
alone do not establish that the evidence proves the task was completed.
The original acceptance and reason are retained in bounded task history; status
remains done. Predicate-ledger acceptance is not handled by this command.

## Private task history recovery

For an inactive, unowned task whose historical note violates the privacy checks,
`handoffctl inspect-private-history AR-0001` prints only the current revision and
SHA-256 digests of affected entries and character offsets of trailing candidates.
Legacy task bodies do not mark where history begins: securely inspect the task
body and independently confirm the first history entry offset; a timestamped
description is not history. Preserve any required restricted backup, then run
`handoffctl repair-private-history AR-0001 --expected-revision REVISION
--entry-sha256 DIGEST --history-start OFFSET`. The offset is measured in Unicode
characters in the task body, not the serialized front matter. The command takes the
execution fence, verifies the exact revision and target, replaces only that
entry with a digest marker, and records the correction. SQLite also redacts
matching event notes within the same transaction. Repeat for other entries.
Ambiguous continuation or nested Markdown is rejected, not silently omitted.
Run `doctor` and reconcile generated views after recovery. This is not secure
erasure: old Git commits, backups, SQLite WAL files and free pages can retain
the original data and must be handled under the project retention policy.

`repair-predicate-ledger` is a narrow recovery transition for a completed,
inactive, unowned task whose predicate evidence must be refreshed after
acceptance. It requires the exact task revision, an explicitly named predicate,
a *new* candidate and freshly matching evidence digest, and a bounded reason.
The transition appends one passing correction row and marks only the prior
matching passing row stale. Every retained historical row is copied unchanged,
including rows that are no longer locally reconstructible; the fresh candidate,
predicate, evidence class, reference, and digest are still validated strictly.
Active, owned, stale-revision, malformed-target, symlink, traversal, same-
candidate, or digest-mismatched requests fail closed. Ordinary `accept` remains
owner- and active-task-bound and does not inherit this repair exception.

Admission has one corresponding seam: while this command is mutating, the outer
mutation validator omits only the historical ledger revalidation. The repair
function immediately validates the completed, inactive, unowned target, task
specification, fresh candidate and evidence, then appends the audited correction.
No other command may use this omission, and a normal lifecycle transition still
validates the complete ledger before it can commit.

# Recovering a stale worktree binding

`handoffctl recover-worktree-binding TASK --expected-revision REV --old-branch BRANCH
--old-worktree-key KEY --note REASON` clears a complete stale binding on an open,
unowned task with no lease or outstanding execution.
Supply both `--branch` and `--worktree-key` to replace it with a registered
worktree or an independent clone of the configured product on that exact branch.
Independent clones must have the same origin host and repository as the configured
product checkout, and their current commit must descend from the durable task
checkpoint commit present in the product checkout. A linked worktree of an independent
clone must also be registered in that clone with matching Git metadata and backlinks.
Git replacement objects are
ignored during the ancestry check. Without a checkpoint, clear the binding and
use the normal claim and bind workflow. The command checks the exact old identity,
rejects active identity conflicts and live retry claims, and retains the old
and new identities and reason in the task history. If an execution envelope was
bound, recovery atomically retires it, records its reference, revisions and digest,
and blocks execution until a later owner binds a distinct successor envelope
whose permissions do not widen the retired authority. This does not
bypass execution-envelope or project binding checks. A checkpoint rollback that
would change the retired envelope task specification is rejected before the
product revert and again during the state transition.
