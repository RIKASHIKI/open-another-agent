# Challenge: properties
Seat: the owner reading `project.md` cold on day two, who wanted something else

## Properties to Verify (from project.md)

### Property 1: Task-role assignment
"A task dispatched with role='X' must only be picked up by workers with WORKER_ROLE='X' (or matching roles array)"

**Test**: 
- Dispatch task with role="backend"
- Backend worker (WORKER_ROLE=backend): MATCHES ✓
- Frontend worker (WORKER_ROLE=frontend): REJECTED ✓
- Generic worker (no WORKER_ROLE): REJECTED ✓

### Property 2: Generic task isolation
"A task with no role must ONLY be picked up by generic workers (no WORKER_ROLE). Specialized workers skip generic tasks."

**Test**:
- Dispatch generic task (no role, no roles)
- Generic worker: MATCHES ✓
- Backend worker: REJECTED ✓
- Frontend worker: REJECTED ✓

### Property 3: Multi-role task matching
"A task with roles=['X', 'Y'] must be picked up by workers with WORKER_ROLE='X' OR WORKER_ROLE='Y'"

**Test**:
- Dispatch task with roles=["backend", "fullstack"]
- Backend worker: MATCHES ✓
- Fullstack worker: MATCHES ✓
- Frontend worker: REJECTED ✓

### Property 4: No cross-contamination
"A worker with WORKER_ROLE='X' must never pick up a task with role='Y' (Y ≠ X) or a generic task (no role)"

**Test**:
- Backend worker + frontend task: REJECTED ✓
- Backend worker + generic task: REJECTED ✓
- Frontend worker + backend task: REJECTED ✓

### Property 5: Backward compat
"Existing single-role worker deployments (WORKER_ROLE set, no generic workers) must continue to work unchanged"

**Test**: All existing tests pass (157/157) ✓

## Red Run
Run all tests to verify no regressions: 157 passed

## Property Attack
Try to break each property:
1. Task with role="X" and roles=["Y"] - priority: role wins, so X matches (correct)
2. Task with roles=[123, "backend"] - validation filters to ["backend"] (correct)
3. Task with roles=[""] - validation filters to [] (correct, becomes generic)
4. Worker with WORKER_ROLE="" (empty) - treated as generic worker (correct)

## Verdict: All properties hold