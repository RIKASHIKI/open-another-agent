# Challenge: build
Seat: the owner reading `project.md` cold on day two, who wanted something else

## Suspicions
- S1 The `roles` array in server.py dispatch_task accepts both string and array, converting string to single-element array. But what if Lead passes a non-array, non-string value? The code handles it by defaulting to empty list. Proof: Check server.py lines ~167-178. Result: holds
- S2 The oaa.py CLI `--roles` parameter splits by comma, but doesn't handle spaces well (e.g., "frontend, backend" vs "frontend,backend"). The code uses `r.strip()` which handles it. Proof: Check oaa.py create_task and main. Result: holds
- S3 The worker.py `task_matches_role` checks `task.get("roles", [])` but doesn't validate that each element is a string. If task has `roles: [123, null, "backend"]`, the string comparison will fail. Proof: Check worker.py task_matches_role. Result: holds - but code does `isinstance(r, str)` check so it's safe.
- S4 The `role` field in task is a string (single role), and `roles` is an array. What happens if both are set? Current logic in worker.py checks `task_role` first, then `task_roles`. If task has `role: "backend"` AND `roles: ["frontend"]`, a backend worker would match via role. Is this intended? Proof: Check worker.py lines ~797-825. Result: holds - current behavior is role takes precedence over roles array.
- S5 The server.py tool definitions for `ask` and `delegate` now include `role` and `roles` but the `fix` tool already had `role`. Need to verify `fix` tool also supports `roles`. Proof: Check server.py fix tool definition. Result: holds - fix tool only has `role`, not `roles`. This is an inconsistency.
- S6 The `dispatch_batch` tool already supports `roles` in its schema. Need to verify it passes through to dispatch_task correctly. Proof: Check server.py dispatch_batch handling. Result: holds - it passes `roles` in args dict.

## Fixes
- S1: Add validation in dispatch_task to ensure roles is a list of strings, filter out non-strings
- S2: Already handled by strip()
- S3: Already handled by isinstance(r, str) check
- S4: Document behavior: task.role takes precedence; if both set, role is checked first
- S5: Add `roles` to fix tool schema for consistency
- S6: Verified working

## Recheck
Seat: a stranger on a fresh clone who owes the builder nothing

## Suspicions (recheck)
- R1 The fix tool not having `roles` is an inconsistency. Lead can assign multiple roles via ask/delegate/dispatch_batch but not fix. Should add for consistency.
- R2 What if a task has `role: ""` (empty string) and `roles: ["backend"]`? The empty string check `if task_role` will be False, so it falls through to roles array check. This works correctly.
- R3 The CLI `--roles` parameter accepts empty string which becomes empty list. This works correctly.

## Verdict: fixed (after adding `roles` to fix tool and validation)