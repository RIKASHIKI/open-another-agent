# Project: Lead-Determined Role Assignment for MCP Bridge

## Brief
saat ini role ditentukan sistem mcp, saya ingin role ditentukan oleh lead atau agent 1

Currently roles are determined by the MCP system via the `WORKER_ROLE` environment variable on the worker side. Workers statically filter tasks based on this role. The user wants the Lead (Agent 1) to dynamically determine/assign roles per task, not have workers pre-configured with fixed roles via environment variables.

## Goal
Redesign the role assignment system so that the Lead (Agent 1) dynamically assigns roles to tasks, and workers can take on any role dynamically rather than being statically assigned a single role via `WORKER_ROLE` environment variable. The Lead should have full control over role assignment per task.

## Read first
- mcp-bridge/server.py — Current task dispatch with optional `role` parameter in fix/ask/delegate tools
- mcp-bridge/worker.py — Current worker role filtering via `WORKER_ROLE` env var and `task_matches_role()`
- mcp-bridge/agents.py — Agent registry, no role logic
- mcp-bridge/core.py — Core utilities, task management
- mcp-bridge/oaa.py — CLI task creation, no role support
- mcp-bridge/config.opencode.json — MCP server config with AGENT2_CMD

## Rules
1. Lead assigns role per task via tool parameter, not worker env var — the `role` field in task payload is the source of truth
2. Workers declare capabilities via `WORKER_ROLE` (single) or new `WORKER_ROLES` (array, future) — a worker with `WORKER_ROLE="X"` handles tasks with `role="X"`; a worker without `WORKER_ROLE` handles generic tasks (no role). Specialized workers do NOT handle generic tasks (preserves current isolation behavior).
3. Role is a task property, not a worker property — tasks carry their required role, workers declare which roles they can handle
4. Backward compatibility — existing `WORKER_ROLE` behavior must still work for single-role workers; generic workers (no WORKER_ROLE) continue to handle generic tasks only
5. No new MCP tools — changes only to task dispatch, worker filtering, and internal logic
6. New `roles` array on task (optional) allows multiple acceptable roles — worker matches if its role is in task.roles array

## Riskiest unknown
Can we add `roles` array matching and `WORKER_ROLES` (future) without breaking existing `WORKER_ROLE` single-role deployments? The current `task_matches_role()` logic explicitly isolates specialized workers from generic tasks — changing this is a breaking change. We preserve current isolation: specialized workers only get matching-role tasks, generic workers only get generic tasks.

## Asks
1. **Primary**: Verify Lead can assign role via `fix`, `ask`, `delegate`, `dispatch_batch` tools — already supported in server.py, verify end-to-end.
2. **Primary**: Add `roles` field (array) to task payload in server.py dispatch_task so a task can specify multiple acceptable roles (e.g., `["frontend", "fullstack"]`), and workers with any matching role can pick it up.
3. **Primary**: Update `task_matches_role()` in worker.py to support `roles` array matching: worker matches if (task.role == worker.role) OR (worker.role in task.roles array). Preserve current isolation: specialized workers (with WORKER_ROLE) do NOT match generic tasks (no role).
4. **Secondary**: Update oaa.py CLI to support `--role` parameter for task creation (single role) and `--roles` for multiple roles.
5. **Proof**: Create a test demonstrating: Lead assigns role "backend" → backend-specialized worker picks it up; Lead assigns roles ["backend", "fullstack"] → backend or fullstack worker picks it up; generic task (no role) → only generic worker picks it up; frontend-specialized worker skips backend task.

## Scope
In: mcp-bridge/server.py (dispatch_task, tool definitions for roles array), mcp-bridge/worker.py (task_matches_role for roles array matching), mcp-bridge/oaa.py (CLI args --role, --roles)
Out: MCP protocol changes, new tools, agent registry changes, dashboard UI changes, WORKER_ROLES env var (future)
Platforms: Windows, Linux, macOS (Python 3.10+)
File formats: JSON task files (additive: optional `roles` array), unified diff patches
Runtime: Python stdlib + mcp package
Size caps: Task payload < 10KB, patch < 50KB
Time caps: CLI agent timeout 120s, poll interval 3s

## Test material
- Existing test files in mcp-bridge/test_*.py (test_agents.py, test_worker.py, test_multiworker.py)
- Can create temporary .mcp-tasks directories for isolation
- Mock AI agents not needed — test role filtering logic directly
- New test cases needed: test_task_matches_role with roles array, test_task_matches_role isolation

## Do not
- Do not modify agents.py (agent registry unchanged)
- Do not add new MCP tools or resources
- Do not change task JSON schema beyond adding optional `roles` array (additive only)
- Do not break existing WORKER_ROLE single-role worker deployments (isolation behavior preserved)
- Do not write outside mcp-bridge/ folder
- Do not change generic task behavior — specialized workers must continue to skip generic tasks

## Assumptions
1. Lead always knows the correct role(s) for a task at dispatch time
2. Workers can be started with or without WORKER_ROLE
3. A task with no role field is "generic" and ONLY generic workers (no WORKER_ROLE) can handle it
4. Multi-role tasks (new `roles` array) are an enhancement, not required for MVP
5. Specialized workers exist to isolate workloads — they should not process generic tasks

## Properties
1. **Task-role assignment**: A task dispatched with role="X" must only be picked up by workers with WORKER_ROLE="X" (or matching roles array)
2. **Generic task isolation**: A task with no role must ONLY be picked up by generic workers (no WORKER_ROLE). Specialized workers skip generic tasks.
3. **Multi-role task matching**: A task with roles=["X", "Y"] must be picked up by workers with WORKER_ROLE="X" OR WORKER_ROLE="Y"
4. **No cross-contamination**: A worker with WORKER_ROLE="X" must never pick up a task with role="Y" (Y ≠ X) or a generic task (no role)
5. **Backward compat**: Existing single-role worker deployments (WORKER_ROLE set, no generic workers) must continue to work unchanged

## Must not break
- Existing MCP tool calls from Lead (fix, ask, delegate, dispatch_batch)
- Existing worker.py processes with WORKER_ROLE set
- Task JSON format (additive only)
- Multi-worker parallel processing with ThreadPoolExecutor

## Moment
The moment that proves this works: Lead calls `fix` with `role: "backend"`, a backend-specialized worker (WORKER_ROLE=backend) is running — it picks up the task. A generic worker (no WORKER_ROLE) and a frontend-specialized worker (WORKER_ROLE=frontend) are also running — both skip the task. The backend worker claims it via atomic claim and processes it.

## Judge focus
- Does a task with role="backend" get picked up by a backend-specialized worker (WORKER_ROLE=backend)?
- Does a task with role="backend" get REJECTED by a frontend-specialized worker (WORKER_ROLE=frontend)?
- Does a task with role="backend" get REJECTED by a generic worker (no WORKER_ROLE)?
- Does a task with roles=["backend", "fullstack"] get picked up by a backend-specialized worker?
- Does a generic task (no role) get picked up by a generic worker (no WORKER_ROLE)?
- Does a generic task (no role) get REJECTED by a role-specialized worker?
- Does the CLI (oaa.py) support --role and --roles parameters?