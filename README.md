# Open Another Agent (OAA) - MCP Bridge

> **MCP Bridge between Agent 1 (Lead / Brain) and Agent 2 (Worker / Hands)**

A Model Context Protocol (MCP) server that enables **multi-agent collaboration** by bridging a "Lead" AI agent (planning, reasoning, architecture) with a "Worker" AI agent (code execution, file manipulation, command running). The Lead delegates tasks to the Worker via MCP tool calls, creating a powerful **chain-of-reasoning** workflow.

---

## 🎯 What Problem Does This Solve?

| Scenario | Without OAA | With OAA |
|----------|-------------|----------|
| **Complex bug fix** | Single agent reads, reasons, edits, tests — often loses context | Lead analyzes & plans → Worker executes & validates |
| **Large refactoring** | Agent hits token limits, forgets earlier changes | Lead maintains high-level plan → Worker handles mechanical edits |
| **Multi-repo changes** | Hard to coordinate across codebases | Lead orchestrates → Workers execute in parallel |
| **Cost control** | Every action uses expensive LLM calls | Heuristic engine handles simple fixes locally (free) |

---

## 🏗 Architecture Overview

```
┌─────────────────────────────────────────────────────────────────────┐
│                         USER REQUEST                                 │
└─────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    AGENT 1 (LEAD / BRAIN)                           │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │  Receives instruction → Plans architecture →                │   │
│  │  Analyzes problem → Calls MCP tool `fix`/`delegate`/`ask`   │   │
│  └─────────────────────────────────────────────────────────────┘   │
│                    Supported: Gemini, Claude, OpenCode, Codex,      │
│                    Antigravity (agy), Cursor, Aider, Qwen Code, ... │
└─────────────────────────────────────────────────────────────────────┘
                                  │
                    MCP Tool Call (fix/delegate/ask/run/read_file/...)
                                  ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    MCP BRIDGE SERVER (server.py)                    │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │  • Validates paths (anti-traversal)                         │   │
│  │  • Enforces command allowlist                               │   │
│  │  • Manages task queue & persistence (.mcp-tasks/)           │   │
│  │  • Auto-spawns/stops Worker process                         │   │
│  │  • Stale task recovery & retry logic                        │   │
│  └─────────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────┘
                                  │
                    Spawns Worker Process (via AGENT2_CMD)
                                  ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    AGENT 2 (WORKER / HANDS)                         │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │  • Polls task queue (.mcp-tasks/)                           │   │
│  │  • Reads target file                                        │   │
│  │  • Applies patch (diff) or runs allowlisted command         │   │
│  │  • Validates result (tests, lint, type-check)               │   │
│  │  • Reports back: success / failure / needs-more-info        │   │
│  └─────────────────────────────────────────────────────────────┘   │
│  Supported: OpenCode, Claude CLI, Gemini CLI, Codex CLI,           │
│  Antigravity CLI, Cursor Agent, Aider, Qwen Code,                  │
│  Local Python Worker (heuristic + AI fallback)                     │
└─────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
┌─────────────────────────────────────────────────────────────────────┐
│                         RESULT BACK TO LEAD                         │
└─────────────────────────────────────────────────────────────────────┘
```

---

## 🤖 Supported Agents

### Agent 1 (Lead / Brain) — *Any MCP Client*
Any AI agent that can act as an MCP client and call tools:
- **Gemini** (Google AI) — via MCP config
- **Claude** (Anthropic) — via MCP config
- **OpenCode** — built-in MCP client support
- **Codex** (OpenAI) — via MCP config
- **Antigravity** (Google, `agy` CLI)
- **Cursor**, **Aider**, **Qwen Code**, and other MCP-compatible agents

**Role**: Receives user instructions → plans architecture → analyzes problems at a higher level → delegates technical work to Agent 2 through MCP tool calls (`fix`, `delegate`, `ask`, `run`, etc.).

### Agent 2 (Worker / Hands) — *Configured via `AGENT2_CMD`*
Registered in **`mcp-bridge/agents.py`**. To add a new complex agent, add one entry to the `AGENTS` dict — both the server (dispatch) and worker (AI fallback) automatically follow.

| Agent | CLI Command | Config Value (`AGENT2_CMD`) |
|-------|-------------|----------------------------|
| **OpenCode** | `opencode run ...` | `opencode` |
| **Claude CLI** | `claude -p ...` | `claude` |
| **Gemini CLI** | `gemini -p ...` | `gemini` |
| **Codex CLI** | `codex exec ...` | `codex` |
| **Antigravity** | `agy -p ...` | `agy` |
| **Cursor Agent** | `cursor-agent -p ...` | `cursor-agent` |
| **Aider** | `aider --message ...` | `aider` |
| **Qwen Code** | `qwen -p ...` | `qwen` |
| **Local Python Worker** | `python worker.py` | `python` (or `worker`) |

> **Generic fallback**: `AGENT2_CMD` also accepts any executable. The bridge will invoke it as `<exe> run <prompt>`.

---

## ✨ Key Features

| Feature | Description |
|---------|-------------|
| **Model & Agent Agnostic** | Swap Lead/Worker independently. Use best model for each role. |
| **Auto-Spawn Worker** | Server starts background worker on first task; stops when idle. |
| **Sandbox Defense** | Strict path validation (blocks path traversal) + command allowlist (python, pytest, git, npm, pip, cargo, go, make, etc.). |
| **Token Savings** | Local heuristic engine handles common errors (syntax, imports, typos) without external LLM calls. |
| **Task Persistence** | All tasks saved to `.mcp-tasks/` (JSON) — survives restarts, auditable. |
| **Stale Recovery** | Tasks stuck `in_progress` > `STALE_TASK_TIMEOUT` (default 600s) auto-reset to `dispatched` (or `failed` after `MAX_RETRIES`). |
| **MCP App Dashboard** | Visual task/agent monitor in host UI (side panel) for MCP Apps-supporting clients. |
| **Structured Errors** | All validation errors returned with `is_error=true` for proper MCP client handling. |

---

## 🚀 Quick Start

### 1. Prerequisites
- Python 3.10+
- At least one Agent 2 CLI installed (e.g., `opencode`, `claude`, `gemini`, `codex`)

### 2. Configure MCP Client

Add to your MCP client config (e.g., `mcp.config.json`, Claude Desktop config, OpenCode config):

```json
{
  "mcpServers": {
    "open-another-agent": {
      "command": "python",
      "args": ["mcp-bridge/server.py"],
      "env": {
        "AGENT2_CMD": "opencode"
      }
    }
  }
}
```

**Environment Variables**:

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENT2_CMD` | `opencode` | Worker agent executable (see table above) |
| `AGENT2_CMDS` | `poll-mcp-tasks` | Subcommand for polling (agent-specific) |
| `STALE_TASK_TIMEOUT` | `600` | Seconds before task marked stale |
| `MAX_RETRIES` | `3` | Max retries before task fails permanently |
| `CLI_AGENT_TIMEOUT` | `120` | Timeout per CLI agent call (seconds) |
| `ALLOWED_COMMANDS` | (built-in) | Comma-separated allowlist override |
| `WORKSPACE_ROOT` | `cwd` | Root directory for path validation |

### 3. Test Manually (CLI)

```bash
# Direct bug-fix test
python mcp-bridge/oaa.py "SyntaxError: expected ':'" -f myfile.py

# Check task status
python mcp-bridge/oaa.py --status <task_id>

# List all tasks
python mcp-bridge/oaa.py --list
python mcp-bridge/oaa.py --list --status completed
```

### 4. Use from Lead Agent (MCP Tool Call)

Once configured, your Lead agent (Agent 1) can call:

```json
// Fix a bug
{ "tool": "fix", "arguments": { "error": "TypeError: cannot read property 'map' of undefined", "file": "src/utils.js" } }

// General delegation (refactor, new file, update docs)
{ "tool": "delegate", "arguments": { "instruction": "Add JWT authentication to api/routes.py" } }

// Ask question / code review
{ "tool": "ask", "arguments": { "instruction": "Review this PR for security issues" } }

// Run allowlisted command
{ "tool": "run", "arguments": { "cmd": "pytest tests/ -x" } }
```

---

## 🛠 MCP Tools Reference

| Tool | Purpose | Parameters | Returns |
|------|---------|------------|---------|
| `fix` | Delegate bug-fix to Worker | `error: string`, `file: string` | `{ success, changes, output, task_id }` |
| `delegate` | General task (refactor, new file, docs) | `instruction: string` | `{ success, output, task_id }` |
| `ask` | Q&A / code review / analysis (non-execution) | `instruction: string` | `{ answer, task_id }` |
| `run` | Execute allowlisted shell command | `cmd: string` | `{ stdout, stderr, exit_code }` |
| `result` / `status` | Get task result / status | `id: string` | Task object |
| `worker_status` | Worker health: alive/dead, task counts, stale tasks | — | `{ alive, counts, stale }` |
| `list_tasks` | Recent tasks for monitoring | `status?: string`, `limit?: number` | Task list |
| `list_agents` | Detected AI agents on system | — | Agent list |
| `read_file` | Read file (validated) | `path: string` | File content or error |
| `edit_file` | Edit file (validated, no traversal) | `path, old_str, new_str` | Success or error |
| `apply_patch` | Apply unified diff (validated) | `path, patch` | Success or error |
| `dispatch_batch` | Dispatch banyak task sekaligus | `tasks: [...]` | `{ task_ids, count }` |
| `results` | Ambil hasil banyak task sekaligus | `ids: [...]`, `timeout?: number` | List hasil |
| `dashboard` | MCP App: Task & Agent dashboard UI | — | Dashboard HTML/JSON |
| `worker_control` | Kill/auto-stop proses bridge | `action: stop_idle \| stop_all \| status` | `{ stopped, ... }` |
| `kill_task` | Bunuh pohon proses pemilik task + tandai `killed` | `id: string` | `{ killed, pid, detail }` |

> **Error Handling**: All validation errors (empty file, path traversal, invalid patch, command not allowed) return `is_error=true` so MCP clients recognize failure immediately.

---

## ⚙️ Configuration Deep Dive

### Environment Variables (Server)

```bash
# Required
AGENT2_CMD=opencode              # Worker executable

# Optional tuning
AGENT2_CMDS=poll-mcp-tasks       # Subcommand for worker polling
STALE_TASK_TIMEOUT=600           # Seconds before stale recovery
MAX_RETRIES=3                    # Max retries per task
CLI_AGENT_TIMEOUT=120            # Per-CLI-call timeout (seconds)
WORKSPACE_ROOT=/absolute/path    # Restrict file ops to this root
ALLOWED_COMMANDS=python,pytest,git,npm,pip,cargo,go,make  # Allowlist override
LOG_LEVEL=INFO                   # DEBUG, INFO, WARNING, ERROR
```

#### Process Control & Auto-Stop (`OAA_*`)

Proses yang di-spawn bridge (worker + CLI Agent 2) dicatat di
`<tasks_dir>/.processes/<pid>.json` (registry). Reaper otomatis:
worker idle > timeout dibunuh, record proses mati dihapus, lock zombie
dibersihkan, task final yang tua di-prune — semua dengan throttle.

```bash
OAA_AUTOSTOP=1          # auto-stop worker idle (1 aktif, 0 off)
OAA_IDLE_TIMEOUT=300    # detik menganggur sebelum worker di-kill
OAA_TASK_TTL=7          # hari; task final lebih tua dari ini dihapus
OAA_SWEEP_INTERVAL=60   # detik; jarak minimum antar sweep reaper
OAA_PID_ALIVE_TTL=2     # detik; cache cek-hidup PID (anti tasklist tiap poll)
```

Kill manual / darurat:

```bash
python mcp-bridge/oaa.py --stop-idle   # stop worker idle sekarang
python mcp-bridge/oaa.py --stop-all    # stop semua worker terdaftar
python mcp-bridge/oaa.py --kill <id>   # bunuh pohon proses pemilik task
python mcp-bridge/oaa.py --registry    # lihat proses bridge yang tercatat
python mcp-bridge/oaa.py --clean       # rekap: buang record mati + lock zombie + prune task
```

### `agents.py` — Extending Agent Support

```python
# mcp-bridge/agents.py
AGENTS = {
    "my-custom-agent": {
        "cmd": "my-agent",
        "args": ["run", "{prompt}"],      # {prompt} replaced with task
        "poll_args": ["poll-mcp-tasks"],  # For background worker mode
        "supports_patch": True,           # Can apply unified diffs
        "heuristic_fallback": True,       # Worker.py can mimic locally
    },
}
```

Add an entry → server dispatch & worker fallback auto-adapt.

---

## 🔄 OpenCode Self-Delegation (Lead & Worker Both OpenCode)

Run **OpenCode as both Agent 1 and Agent 2** for a self-delegation loop:

### Step 1: Configure OpenCode as MCP Client (Agent 1)

**Option A: Environment variables**
```bash
export OPENCODE_AGENT2=opencode
export OPENCODE_AGENT2_CMDS=poll-mcp-tasks
opencode
```

**Option B: `~/.opencode/config.json`**
```json
{
  "mcpServers": {
    "open-another-agent": {
      "command": "opencode",
      "env": {
        "AGENT2_CMD": "opencode"
      }
    }
  }
}
```

### Step 2: Invoke via `/openaa` Command

```bash
/openaa opencode "Fix the bug in src/app.py"
```

### What Happens Internally

1. **OpenCode (Lead)** receives request → reads `src/app.py` → plans fix
2. **OpenCode (Lead)** calls MCP tool `fix(error, file)`
3. **MCP Server** sees `AGENT2_CMD=opencode` → spawns new `opencode` process as Worker
4. **OpenCode (Worker)** polls `.mcp-tasks/` → reads file → applies fix using *its own reasoning* → reports back
5. **OpenCode (Lead)** receives result → continues conversation

> This creates a **chain of reasoning**: Lead designs → Worker executes → Lead validates → repeat.

---

## 📁 Project Structure

```
open-another-agent/
├── mcp-bridge/
│   ├── server.py          # MCP server (FastMCP) — tool definitions, validation, task queue
│   ├── worker.py          # Background worker: polls tasks, spawns Agent 2 CLI, heuristic engine
│   ├── agents.py          # Agent registry (AGENTS dict) — add new agents here
│   ├── oaa.py             # CLI test client (manual task submission/status)
│   ├── process_registry.py # Registry proses + reaper auto-stop/prune (anti resource spike)
│   ├── task_store.py      # JSON persistence (.mcp-tasks/)
│   ├── sandbox.py         # Path validation, command allowlist, safe execution
│   └── heuristic.py       # Local fix engine (syntax, imports, common patterns)
├── .mcp-tasks/            # Auto-created: task queue persistence (JSON files)
├── README.md              # This file
└── requirements.txt       # Python deps (fastmcp, pydantic, etc.)
```

---

## 🔧 Troubleshooting

| Issue | Cause | Fix |
|-------|-------|-----|
| `Worker not starting` | `AGENT2_CMD` not in PATH | Use full path or install agent CLI |
| `Path traversal blocked` | File outside `WORKSPACE_ROOT` | Set `WORKSPACE_ROOT` or use relative paths inside repo |
| `Command not allowed` | Command not in allowlist | Add to `ALLOWED_COMMANDS` or use supported commands |
| `Task stuck in_progress` | Worker crashed / timeout | Check `worker_status`; stale recovery auto-resets after 600s |
| `MCP client can't connect` | Server not running / wrong config | Verify `command`/`args` in MCP config; test with `oaa.py` |
| `Heuristic didn't fix` | Error too complex for local engine | Falls back to Agent 2 automatically (AI call) |
| `CPU/disk/memori 100%` | Proses yatim / worker menumpuk / task lama | Lihat "Resource Spikes" di bawah |

### Resource Spikes (CPU / Disk / Memori Penuh)

Penyebab lama + perbaikannya (semua sudah ditangani otomatis, ada kontrol manual):

| Gejala | Penyebab | Perbaikan |
|--------|----------|-----------|
| `cmd.exe`/agent CLI yatim menumpuk | `subprocess.run(timeout=...)` di Windows hanya membunuh anak langsung | Semua spawn kini via `spawn_tracked` + timeout = tree-kill (`taskkill /F /T` di Windows, `killpg` di POSIX) |
| Worker tak pernah mati | Loop `while True` tanpa exit | Reaper auto-stop worker idle > `OAA_IDLE_TIMEOUT` (default 5 menit, tanpa antrean task) |
| `tasklist` dipanggil tiap poll | Cek-hidup PID per iterasi polling | `pid_alive` kini di-cache `OAA_PID_ALIVE_TTL` (default 2 detik) |
| `.mcp-tasks/` tumbuh tanpa batas | File task tak pernah dibersihkan | Prune otomatis: task final > `OAA_TASK_TTL` (default 7 hari) dihapus tiap sweep |
| `worker*.lock` zombie | Worker mati tak sempat bersihkan lock | `clean_dead_worker_locks` tiap sweep membuang lock milik PID mati |
| Proses agent per task tak terkendali | Popen dispatch tak tercatat | Setiap spawn worker/agent didaftarkan di registry (`.processes/`); record mati di-reap |

Manual: `python mcp-bridge/oaa.py --clean` (rekap + bersihkan), `--stop-all`
(berhenti darurat), `--kill <id>` (bunuh pohon proses satu task), `--registry`
(lihat apa saja yang masih tercatat).

---

## 📖 Advanced Usage

### Running Multiple Workers
```bash
# Terminal 1: Server
python mcp-bridge/server.py

# Terminal 2: Worker A (opencode)
AGENT2_CMD=opencode python mcp-bridge/worker.py

# Terminal 3: Worker B (claude)
AGENT2_CMD=claude python mcp-bridge/worker.py
```

### Custom Heuristic Rules
Edit `mcp-bridge/heuristic.py` — add pattern → fix mappings for your codebase.

### Monitoring Dashboard
Open the MCP App dashboard in your client (side panel) → see live task queue, agent status, stale tasks.

---

## 🤝 Contributing

1. Fork & clone
2. Add agent to `agents.py` → test with `oaa.py`
3. Ensure sandbox tests pass (`pytest mcp-bridge/`)
4. PR with description of agent & use case

---

## 📄 License

MIT — free for personal & commercial use.

---

## 🙋 FAQ

**Q: Can I use different models for Lead vs Worker?**
A: Yes. Lead = any MCP client (Gemini, Claude, OpenCode...). Worker = any CLI agent (configured via `AGENT2_CMD`). They're independent.

**Q: Does the Worker need internet?**
A: Only if the Agent 2 CLI requires it (e.g., `claude -p` calls Anthropic API). The local Python Worker (`heuristic.py`) works fully offline.

**Q: How does this differ from just using one agent?**
A: Separation of concerns. Lead maintains *context & strategy* (expensive model). Worker does *mechanical execution* (can be cheaper/faster model). Heuristic engine saves tokens on trivial fixes.

**Q: Can I run this in CI/CD?**
A: Yes. Configure `AGENT2_CMD` to your CI agent, run server as background service, submit tasks via `oaa.py` or MCP client.

**Q: Is there a UI?**
A: The `dashboard` MCP tool provides a dashboard in MCP Apps-supporting hosts (side panel). No standalone web UI yet.

---

*Built for developers who want **specialized AI roles** instead of one monolithic agent.*