# Operating handoffctl

## Commands

- `init`: one-time permanent state/product binding.
- `snapshot`: validate and print the complete current queue plus live observations.
- `claim`: serialize ownership of one dependency-ready open task.
- `heartbeat`: renew the current owner's lease.
- `update`: exact-revision update of an actively owned task.
- `release`: clear ownership and move to a non-active status.
- `pause`: exact-revision freeze of an owned task, lease, and bounded session snapshot.
- `promote`: exact-revision `planned -> open` after dependencies complete.
- `edit-dependencies TASK --expected-revision REV --dependency AR-NNNN --note REASON`:
  replace the dependency set of an inactive, unowned nonterminal task. Repeat
  `--dependency` for each edge or omit it to clear all edges. The transition
  rejects no-ops, invalid graphs, outstanding execution authority, and edits
  affecting active or terminal dependents, including transitive and supersession
  paths. It records the previous and new edges with the reason.
- `resume`: exact-revision `blocked -> open` by one coherent, unique `TASK@REVISION`
  paused-session reference. Duplicate, cross-task, or internally inconsistent history fails closed.
- `unblock`: exact-revision `blocked -> open` for an unowned task released on an external
  condition. It preserves `next_action` and rejects a current-revision pause snapshot.
- `recover-expired`: exact-revision recovery of an in-progress task only after its UTC lease
  deadline has passed. It requires a verified claim-time worker identity to be absent when
  no exact-current session exists, preserves the authoritative `next_action` in that case,
  restores it only from an exact-current validated snapshot, and rejects a future snapshot.
- `abandon-execution`: state-root, exact-revision retirement of one expired bound execution with
  an exact execution ID, an absent former worker, and a local evidence reference/digest. It rejects
  live reservations and reservations with an exact durable result, then records a bounded audit entry
  and atomically reopens the expired claim.
- `recover-pre-dispatch`: exact-owner, exact-revision recovery of a bound execution that is still
  durably `prepared`. It races safely with dispatch authorization, records an audit tombstone, and
  keeps the claim; legacy or dispatch-authorized reservations remain fenced. If projection export
  fails after commit, inspect authority before repeating the operation. An expired owner lease
  prevents this operation and cannot be renewed while the execution fence remains. Once the
  execution deadline has also passed, the `abandon-execution` procedure above may be used only
  with its required worker-absence and operator evidence; it reopens the task and does not prove
  that an external effect never occurred.
- `run`: execute a bounded command outside the lock, then record its classified result.
- `gate`: record a revision-bound gate event. Generic task gates use the ordered `role`, `spec`,
  and `decision` stages; legacy interaction gates remain compatible.
- `reconcile`: refresh live observations and optionally commit/fast-forward-push them.
- `render-status`: render/check the optional complete status view.
- `doctor`: validate structure; `--live` also checks Git/GitHub observations.
- `migrate --to sqlite|git`: explicitly switch authority after an equivalence-checked export/import.
- `issue-series plan --manifest FILE`: validate a bounded local issue-to-AR manifest and print a
  deterministic receipt without changing authority.
- `issue-series create --manifest FILE --expected-state-digest DIGEST`: atomically create a
  validated local series through the selected Git or SQLite authority. It creates no GitHub issue,
  comment, or closure and needs no credentials, signature, external review, or hosted CI.
- `board` and `metrics`: read-only, byte-stable JSON projections from SQLite containing role
  progress, decision backlog, gate failures, blocked tasks, and evidence coverage. They do not
  contact GitHub, include task bodies, or expose credentials, and refuse Git authority mode.

Generic stage gates are selected by using a generic stage on the first event, for example
`--stage role`; subsequent events must advance through `spec` and `decision` in order. Unknown
stages, skipped stages, duplicate stages, stale revisions, and malformed stage sequences fail
closed. The legacy `intake`, `discussion`, `formal_spec_review`, and `reconciliation` sequence is
retained for existing `oracle_gate` records and is not silently converted.

When a gate is being presented through the human TUI, open it with all four session fields:

```sh
tools/handoffctl gate AR-0001 --expected-revision 7 --stage decision --action open \
  --disposition unresolved --before plan/before=sha256:... --after plan/after=sha256:... \
  --public-ref oracle/session-1 --session-id AWTUI-SESSION-1 --request-ref AWG-SESSION-1 \
  --activation user-decision --tui-contract-version 1.0
```

Partial metadata, an unsupported version, a stale bound revision, or a second currently presenting
session is rejected. Resolving the gate marks the session `resolved` for an accepted disposition or
`clarification_requested` otherwise. The session stores public references and timestamps only; it
does not copy a prompt, decision payload, or private TUI state.

## Backend selection

`init` defaults to SQLite WAL. `init --backend git` selects the original Git/Markdown authority.
The tracked `coordinator.backend.json` is project-bound and must be committed with initialization.
An older project without that file is always treated as Git-backed; installing a newer handoffctl
does not create a database or change its authority. GitHub is disabled unless machine-local runtime
configuration enables observation/publication.

## Concurrency and timeouts

SQLite projects use one independent connection per process, WAL, foreign keys, a 10-second busy
timeout and `synchronous=FULL`. Writers begin with `BEGIN IMMEDIATE`; the conditional
`UPDATE ... WHERE revision=?` and transaction commit are the linearization point. Database partial
unique indexes enforce one active owner, branch and worktree. Readers do not block a WAL writer.
Known network filesystem types fail closed because WAL shared memory is a same-host local-filesystem
contract. `SQLITE_BUSY_TIMEOUT`, `SQLITE_CORRUPT`, `SQLITE_BINDING_MISMATCH` and
`SQLITE_COMMITTED_EXPORT_FAILED` are stable operator classifications.

SQLite retains complete task bodies in the authority. Generated task Markdown is bounded: only
an exact, verified suffix of generated history can be omitted, and the projection marks omissions.
Use `handoffctl task-history TASK` to inspect the full task after privacy validation. If the task
description or metadata cannot fit, projection-dependent mutations fail before commit; a separate
unprojectable task can therefore temporarily block them (tracked in issue #1353). SQLite-to-Git
migration refuses a lossy export. Repair or redact the authority, not the generated Markdown.

Git-backend mutations and SQLite projection writes take an exclusive lock stored below Git's common
directory, so all worktrees of one local clone serialize through the same file. Git snapshots and
status checks take a shared lock. The default lock deadline is 10 seconds, the internal Git/GitHub
deadline is 30 seconds, and the wrapped command deadline is 1800 seconds. On timeout, inspect the
holder, process, commit and ref before retrying.

Git-backed lifecycle commands do not use the strict whole-repository `doctor` result as their
transaction predicate. They continue to reject an invalid resulting target, dependency graph,
generated view, active owner/branch/worktree collision, or a privacy/size finding introduced in a
file that the mutation writes. An unrelated expired claim or pre-existing privacy/size finding does
not block `recover-expired`, `claim`, `heartbeat`, `release`, `promote`, `resume`, or `unblock`.
Run `doctor` separately to see and remediate every outstanding repository finding; successful
transition admission does not declare the whole repository healthy.

Commands run outside the coordinator lock so long work cannot block heartbeats. The live claim is
checked before execution; when invoked from the configured product checkout, the current Git
worktree and branch must also match the task's declared `worktree_key` and `branch`. Invocations
from the bound state repository remain valid for coordinator/state commands. Git-backed commands
additionally require runtime configuration. The privacy-safe task/owner/argv-digest/exit record is committed to SQLite or fsynced to the Git
backend's `.runtime/command-results.jsonl` immediately after execution and before any fallible task,
Git, GitHub or reconciliation work. The task update is committed before live reconciliation. The
recorded digest covers argv, not output or environment. An unbound run then atomically resolves its
exact live retry slot and records a bounded completion receipt and autonomy accounting.
Unbound command-result records include the slot ID; in SQLite it is stored in
`command_result_reservations` joined to `command_results` by result sequence. This distinguishes
simultaneous executions with identical argv. The journal and task receipt are separate durable
transactions; after interruption, a journal entry without a receipt needs operator reconciliation,
not repetition of the external command. Other task revisions do not invalidate that receipt;
an expired owner claim or slot does. The
receipt history retains the most recent 64 completions, so idempotent retry is bounded to that
history. If a completion or later projection fails, inspect the journal and task receipt before any
recovery; never rerun the external command just to retry its bookkeeping.

## Durable failure semantics

For SQLite, a committed transaction is never rolled back because projection, Git, GitHub or network
publication failed. If `SQLITE_COMMITTED_EXPORT_FAILED` is reported, inspect the database/task
revision and run `reconcile`; do not repeat an external command. Command results are committed in a
separate transaction before task mutation and optional reconciliation.

Before a write, a configured main replica fetches `origin/main`. A clean behind checkout is
fast-forwarded; a dirty behind checkout or true divergence fails with a classified error. After a
successful command, inspect its journal and task record first; retry only reconciliation or
replication. Never blindly repeat an external command after an interrupted `run`.

A persistent dirty-behind or divergent result writes `.runtime/replica-blocked.json`.
A periodic service should include a matching systemd condition so it stops retrying until an
operator has inspected and manually reconciled the refs:

```ini
ConditionPathExists=!/absolute/state-checkout/.runtime/replica-blocked.json
```

A successful manual `reconcile --commit --push` clears the marker. `doctor` reports it as an error.

### Autonomous-progress policy

`LOCK_TIMEOUT` is a transient coordinator-contention condition, never a task
blocker. `handoffctl` reports it as `RETRYABLE:` and exits with status 75; a
worker must retain its task claim, apply bounded backoff, and retry the same
exact-revision operation.

`REPLICA_BEHIND`, `REPLICA_BEHIND_DIRTY`, and `REPLICA_DIVERGED` are likewise
never task blockers, but they are not blind-retry conditions. `handoffctl`
reports them as `REPAIR_REQUIRED:` and exits with status 76. The worker must
preserve the claim and any local commit, reconcile from the exact local and
remote heads (or use a fresh replica after preserving the local receipt), then
resume the operation. It must not use `release --status blocked` for either
outcome.

Only a stable, task-specific external dependency may move a task to `blocked`:
the worker must first retry transient coordinator failures, record the exact
dependency and observation, and preserve a concrete next action. A moving
`main` ref is an optimistic-concurrency signal, not such a dependency. The
exact remote-head check remains mandatory when publishing a protected ref or
release; it does not authorize pausing unrelated development work.

### Retry circuit breaker

`handoffctl run` records a privacy-safe normalized identity for each non-zero
wrapped-command outcome. The identity contains hashes and declared command class/scope only;
it does not retain argv, output, paths, or credentials. Three unchanged failures are permitted
by default (`--retry-window` may select a bounded value from 3 through 16). At the threshold,
the same identity and unchanged durable-progress fingerprint are held before the command starts.

Inspect the durable state with `handoffctl retry-circuit status TASK`. A held command is reopened
only by one owner- and revision-fenced action: `retry-circuit checkpoint` after a recorded task
checkpoint, `retry-circuit changed-approach` with a concise reason, or `retry-circuit
retry-exception` with a concise reason. These are local operational records, not review,
authentication, signature, or external-service gates. A checkpoint/change-drift/acceptance update
also changes the progress fingerprint and permits a fresh bounded attempt series without erasing
the prior hold.

### Autonomy limits

Projects can commit `autonomy-limits-policy.json` to opt into elapsed-time, retry,
command, diff-size, cost, or declared external-side-effect budgets. `handoffctl run`
records only bounded counters and a policy digest. When a budget is reached or
overrun it creates a diagnostic hold; no further wrapped command starts until the
active owner records `handoffctl autonomy-limits dispose TASK --owner ...
--expected-revision ... --reason ...`. This is a revision-fenced local disposition,
not an authentication, signature, account, or reviewer workflow.

Only unbound runs use retry launch slots. A slot is revision-fenced, carries a bounded expiry
derived from the command timeout, and is resolved after the child exits. If a child is interrupted
or result recording fails, a later unbound launch retires only elapsed slots and retains a concise
`abandoned` expiry record before admitting a replacement. This avoids permanent capacity loss
without clearing a live slot or changing bound execution-envelope fence/result/finish ordering.
Release, pause, and expired-claim recovery refuse to change ownership while any unbound slot is
live. A launch rechecks the owner lease when its slot is committed, not only during preflight.

## Binding failures

- Profile mismatch: profile and binding UUIDs differ.
- State mismatch: tool location, Git root or origin is not the initialized state repository.
- Product mismatch: runtime product identity or checkout origin differs from the binding.
- Caller mismatch: current directory is outside the bound state/product checkout.

Do not edit identifiers to silence these failures. Return to the correct checkout. A legitimately
different repository must receive a fresh vendor snapshot and one-time initialization.

## Backup and recovery

For SQLite projects, the authority and rollback control databases are both required. From the bound
state root, use `tools/handoffctl backup-sqlite /private/new-backup` to capture a paired online
backup under the coordinator locks. The destination must not exist. Preserve it as trusted, private
data: checksums detect accidental corruption, not malicious replacement. The backup is admitted only
while the control session is released and no barrier or intent is unresolved.

For offline recovery, stop all users of the source authority. Prepare a separate state checkout with
the same bound origin, project profile, project binding and SQLite backend selector; its `.runtime`
must not exist. With no other coordinator instance operating that project, run
`tools/handoffctl restore-sqlite /private/new-backup` from the new state root, followed by
`tools/handoffctl doctor` and `tools/handoffctl reconcile` to regenerate projections. Recreate any
private runtime configuration for the isolated host; it is deliberately not copied from the old
runtime. Revalidate claims and worktree bindings before enabling workers. Never run the original and
recovered authorities concurrently: local filesystem locks cannot fence another host or copy.

Restore requires a Linux filesystem supporting atomic no-replacement directory rename. It will not
replace an existing runtime. The completed staging directory is synchronized before publication;
a failure may leave a private `.recovery-*` staging directory. A directory synchronization failure
after publication makes the publication outcome ambiguous: preserve both the checkout and backup,
stop all users, and inspect the runtime before any activation. Never remove an incomplete marker to
force activation. Database and manifest digests do not authenticate backup provenance. The state
checkout, backup and their parent directories must be private to trusted operators and must not be
renamed or modified concurrently during recovery; protection against hostile same-user pathname
replacement is not provided.

Keep the project binding and backend selector with backups. Do not copy only the main database file
while writers are active. Doctor includes SQLite integrity checks after restoration.
For Git projects, Git history remains durable authority and is backed up normally.

To migrate a valid existing Git project, commit or preserve its current state and run:

```sh
tools/handoffctl migrate --to sqlite
tools/handoffctl doctor
```

The complete database is installed before the backend selector changes. An interruption before the
selector switch leaves Git authoritative. Task IDs, revisions, dependency edges, claims, evidence
bodies, privacy-safe command results and source commit checkpoint are imported and checked. Until
migration is accepted, original
files remain usable; `migrate --to git` explicitly exports current SQLite state and switches
authority back. The equivalence check includes task metadata, hierarchy edges, session snapshots,
and checkpoints. SQLite-to-Git migration refuses to proceed when SQLite contains identity-bound
command-result records because their export is not yet implemented; retain the SQLite authority.
Command result journaling shares the authority migration lock, so a command finishing during a
migration records its result in the selected backend before recording its completion receipt. If
journaling fails after execution, `COMMAND_RESULT_UNKNOWN` retains its retry slot: inspect
the command side effects and existing journal before any retry; the result may already be durable.
Directives remain in their tracked Git journal and are validated by `doctor`;
their command path remains Git-authority-only until a separately reviewed SQLite directive backend
exists. Never edit the selector to perform migration.

After process or host failure:

1. inspect active processes and lock holders;
2. inspect task revision/lease, working tree, index and signed commits;
3. fetch without forcing and compare local/remote ancestry;
4. verify the vendor manifest and binding;
5. reconcile without commit, review, then commit/push only the missing state;
6. run static and live doctors.
