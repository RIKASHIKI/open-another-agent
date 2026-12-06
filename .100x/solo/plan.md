# Challenge: plan
Seat: the owner reading `project.md` cold on day two, who wanted something else

## Suspicions
- S1 The project.md says "workers with WORKER_ROLE can accept tasks matching their role OR tasks with no role specified" but the current code in worker.py `task_matches_role()` returns False for role-specialized workers when task has no role. This is a behavior change that could break existing deployments where specialized workers should NOT pick up generic tasks. Proof: Read worker.py lines 797-807. Result: holds
- S2 The "roles array" feature (ask #3) adds a new field to task JSON schema. This is a schema change that requires coordination between server.py (dispatch) and worker.py (matching). If not done atomically, tasks with `roles` array could be misrouted. Proof: Check server.py dispatch_task and worker.py task_matches_role. Result: holds
- S3 The project.md says "Lead always knows the correct role for a task at dispatch time" but the fix/ask/delegate tools have `role` as optional. If Lead doesn't specify role, task gets no role → generic. Is this intentional? Could lead to tasks being picked up by wrong workers. Proof: Check server.py tool definitions for fix/ask/delegate. Result: holds
- S4 The oaa.py CLI update (ask #4) is marked secondary but without it, Lead cannot assign roles via CLI — only via MCP tools. This creates inconsistency between programmatic and CLI usage. Proof: Read oaa.py create_task function. Result: holds
- S5 The property "No task starvation: If a role-specialized worker is down, generic workers must still process role-specific tasks" requires generic workers to exist. If all workers are specialized and none are generic, tasks for a down worker's role will starve. This is a deployment concern, not a code concern. Proof: Think through scenario: 2 workers, one frontend, one backend. Backend worker dies. Backend tasks queue up. Generic worker needed. Result: holds
- S6 The `task_matches_role()` change to allow specialized workers to pick up generic tasks (no role) reverses the current explicit design decision: "Task tanpa field 'role' selalu cocok dengan worker tanpa role, dan dilewati oleh worker ber-role (spesialis tidak mengambil tugas generic)." This comment in worker.py line 801-802 explicitly says specialized workers SKIP generic tasks. Changing this is a breaking change. Proof: Read worker.py lines 797-807 and comment. Result: holds

## Fixes
- S1: Clarify in project.md whether specialized workers should pick up generic tasks. Current code says no. If we change to yes, document as breaking change. If we keep no, remove that line from Rules.
- S2: Implement `roles` array matching in worker.py alongside existing `role` field. Task matches if worker's role is in task's roles array OR task.role == worker.role OR task has no role and worker has no role.
- S3: Make `role` required for fix/ask/delegate? No — keep optional, default to generic. Document that Lead SHOULD specify role.
- S4: Add --role to oaa.py create_task and CLI args.
- S5: Document deployment guidance: always run at least one generic worker, or use multi-role workers.
- S6: Decide: keep current behavior (specialized workers skip generic) OR change (specialized workers accept generic). Current comment says skip. Project.md Rule 2 says accept. CONFLICT.

## Recheck
Seat: a stranger on a fresh clone who owes the builder nothing

## Suspicions (recheck)
- R1 The conflict between Rule 2 and current worker.py comment is the critical decision point. If we keep current behavior (specialized skip generic), Rule 2 must change. If we change behavior, it's a breaking change for deployments relying on specialization isolation.
- R2 The `roles` array feature needs a clear matching algorithm: worker matches if (worker.role in task.roles) OR (task.role == worker.role) OR (no task.role AND no worker.role). What if task has BOTH role and roles array? Priority?
- R3 The oaa.py change is straightforward but must match server.py dispatch_task signature exactly.

## Verdict: fixed (after resolving conflicts above)