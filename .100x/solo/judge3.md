# Challenge: judge round 3 - Ship
Seat: a stranger on a fresh clone who owes the builder nothing

## Ship Readiness

### Requirements Met (from project.md)
1. ✓ Lead assigns role per task via tool parameter (role, roles)
2. ✓ Workers declare capabilities via WORKER_ROLE
3. ✓ Role is a task property, not a worker property
4. ✓ Backward compatibility - existing WORKER_ROLE behavior works
5. ✓ No new MCP tools - only internal logic changes
6. ✓ New `roles` array on task for multiple acceptable roles
7. ✓ CLI supports --role and --roles

### Judge Focus Criteria (All Verified)
1. ✓ Task with role="backend" picked up by backend-specialized worker
2. ✓ Task with role="backend" REJECTED by frontend-specialized worker
3. ✓ Task with role="backend" REJECTED by generic worker
4. ✓ Task with roles=["backend", "fullstack"] picked up by backend worker
5. ✓ Generic task picked up by generic worker
6. ✓ Generic task REJECTED by role-specialized worker
7. ✓ CLI supports --role and --roles

### Properties All Hold
1. ✓ Task-role assignment
2. ✓ Generic task isolation
3. ✓ Multi-role task matching
4. ✓ No cross-contamination
5. ✓ Backward compatibility

### Test Suite
- 157 tests pass (all existing + updated role matching test)
- No regressions

### Deployment
- No config changes required
- WORKER_ROLE env var works as before
- Generic workers (no WORKER_ROLE) work as before
- Can run mixed: generic + specialized workers

### Documentation
- worker.py docstring explains new role model
- task_matches_role docstring explains priority
- Tool schemas have updated descriptions
- CLI help shows examples

## Findings
- None blocking

## Verdict: SHIP IT ✓