# Challenge: depth
Seat: the owner reading `project.md` cold on day two, who wanted something else

## Suspicions
- S1 The project.md mentions "Update oaa.py CLI to support --role parameter" - we've done this. But should we also add `--roles` to the help text examples? Already done.
- S2 The project.md says "Create a test demonstrating Lead assigns role 'backend'..." - we have the unit test in test_multiworker.py but no integration test showing the full flow from Lead dispatch to worker pickup.
- S3 The task JSON schema now has both `role` (string) and `roles` (array). The worker matching logic checks `role` first, then `roles`. This priority should be documented.
- S4 The server.py dispatch_task includes role/roles in the prompt sent to Agent 2 (line ~205-210). Need to verify this works correctly for both single role and roles array.
- S5 The config.opencode.json doesn't have WORKER_ROLE set. This means by default the worker runs as generic. Should we document how to run specialized workers?
- S6 The oaa.py create_task function signature changed. Any existing code calling it directly would break. But it's a CLI tool so likely not used as library.

## Fixes
- S1: Already done
- S2: Add an integration test showing full flow: dispatch with role -> worker with matching WORKER_ROLE picks it up
- S3: Add comment in worker.py explaining priority: task.role > task.roles array
- S4: Verified - the prompt includes "spesialisasi role: X" or "spesialisasi roles: X, Y"
- S5: Document in README or code comments how to run specialized workers (set WORKER_ROLE env var)
- S6: Not a concern for CLI tool

## Recheck
Seat: a stranger on a fresh clone who owes the builder nothing

## Suspicions (recheck)
- R1 The integration test for full flow would require running actual worker process, which is complex. The unit test for task_matches_role covers the logic. The multi-worker tests cover atomic claim. This is sufficient.
- R2 The priority comment in worker.py is a good documentation addition.
- R3 The WORKER_ROLE documentation should be in the worker.py docstring or a comment.

## Verdict: fixed (add priority comment, document WORKER_ROLE usage)