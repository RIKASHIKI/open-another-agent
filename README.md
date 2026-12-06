# Open Another Agent (OAA) - MCP Bridge

MCP Bridge between **Agent 1 (Lead / Brain)** and **Agent 2 (Worker / Hands)**.

## Architecture (Lead & Worker)

The system divides responsibilities between **Agent 1 (Lead / Brain)** and **Agent 2 (Worker / Hands)** via MCP protocol:

### 🧠 Agent 1 (Lead / Brain) - Supported:
- **Gemini** (Google AI)
- **Claude** (Anthropic)
- **OpenCode** (Local/Cloud Lead Agent)
- **Codex** (OpenAI)
- **Antigravity** (Google, `agy` CLI)
- **Cursor, Aider, Qwen Code**, dan agen lainnya
- **Role**: Receives user instructions, plans architecture, analyzes problems at a higher level, and delegates technical work to Agent 2 through an MCP `fix` tool call.

### 🦾 Agent 2 (Worker / Hands) - Supported:
- **OpenCode** (`opencode run ...`)
- **Claude CLI** (`claude -p ...`)
- **Gemini CLI** (`gemini -p ...`)
- **Codex CLI** (`codex exec ...`)
- **Antigravity CLI** (`agy -p ...`)
- **Cursor Agent** (`cursor-agent -p ...`)
- **Aider** (`aider --message ...`)
- **Qwen Code** (`qwen -p ...`)
- **Local Python Worker** (`worker.py` with heuristic engine & AI fallback)
- **Role**: Executes tasks physically in the workspace: reads the target file, applies a code patch (diff), runs an allowlisted command (pytest, npm, git, pip), and validates the results.

Semua agen di atas terdaftar di **`mcp-bridge/agents.py`**. Untuk menambah agen
kompleks baru, cukup tambahkan satu entri di `AGENTS` di file itu — server
(dispatch Agent 2) dan worker (AI fallback) otomatis mengikutinya. `AGENT2_CMD`
juga menerima executable bebas (fallback generik: `<exe> run <prompt>`).

## Key Features

- **Model & Agent Agnostic**: Supports OpenCode, Claude, Gemini, Codex, Antigravity (`agy`), Cursor, Aider, Qwen, or a local Python worker — see `mcp-bridge/agents.py`.
- **Auto-Spawn Worker**: The server automatically starts a background worker process when a new task arrives and there isn’t one running.
- **Sandbox Defense**: Strict path validation (prevents *path traversal*) and a safe shell command allowlist (python, pytest, git, npm, pip, etc.).
- **Token Savings**: A smart local heuristic engine handles many common errors locally—without paying for an external LLM call.

## Usage

1. Configure the MCP client (for example, in `mcp.config.json` or the Claude / OpenCode configuration):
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
2. Run the manual CLI test (`oaa.py`):
   ```bash
   python mcp-bridge/oaa.py "SyntaxError: expected ':'" -f myfile.py
   ```
3. Check the result or status:
   ```bash
   python mcp-bridge/oaa.py --status <task_id>
   ```
   Or list tasks:
   ```bash
   python mcp-bridge/oaa.py --list
   python mcp-bridge/oaa.py --list --status completed
   ```

## Tools

| Tool | Fungsi |
|---|---|
| `fix(error, file)` | Delegasikan bug-fix ke Agent 2. |
| `ask(instruction)` | Tanya jawab / review kode / analisis — non-bug-fix, Agent 2 menjawab. |
| `delegate(instruction)` | Tugas umum non-bug-fix: update README, refactoring, buat file baru. |
| `run(cmd)` | Jalankan perintah (allowlist-protected). |
| `result(id)` / `status(id)` | Ambil hasil / status tugas. |
| `worker_status` | Kesehatan worker: hidup/mati (auto-restart), jumlah task per status, task stale. |
| `list_tasks` | Semua tugas terbaru untuk monitoring. |
| `list_agents` | Agen AI terdeteksi (opencode, claude, gemini, codex, antigravity, dll.). |
| `read_file` / `edit_file` / `apply_patch` | Inspeksi dan edit file (validasi ketat, error dikembalikan `is_error=true`). |
| `dashboard` | MCP App: Dashboard Task & Agent di UI pane (side panel) host yang mendukung MCP Apps. |

Semua error validasi (`read_file` file kosong/salah, `edit_file` path traversal,
`apply_patch` invalid, dll.) dikembalikan dengan `is_error=true` agar MCP client
langsung mengenali kegagalan.

## Reliabilitas Worker

- **Stale task recovery**: task `in_progress` yang menggantung lebih lama dari
  `STALE_TASK_TIMEOUT` (default 600 detik) otomatis di-reset ke `dispatched`
  (atau `failed` setelah `MAX_RETRIES`) sehingga satu task hang tidak menahan
  antrean. Worker juga menjalankan pemulihan ini tiap loop polling.
- **Timeout CLI ketat**: tiap pemanggilan CLI agent dibatasi `CLI_AGENT_TIMEOUT`
  (default 120 detik).
- **Auto-start**: server mengecek lock worker (`worker_status` juga) dan
  men-spawn ulang `worker.py` bila prosesnya mati.

## Voices & Invocation

In OpenCode mode, to delegate a task to Agent 2 as a **co-pilot** (Lead → Worker delegation), use:

```
/openaa opencode "fix the error in src/app.py"
```

- Agent 1 (e.g., Gemini / Claude) acts as the **Lead** (brain): it generates the plan and initiates the fix.
- Agent 2 (e.g., opencode, if configured) acts as the **Worker** (hands): it implements the fix in the actual codebase.

## OpenCode Self-Delegation (Lead & Worker are both opencode)

If you use **opencode as both Agent 1 and Agent 2**, the workflow becomes a self-delegation loop:

### Step 1: Configure Opencode as MCP Client (Agent 1)
Edit `/opencode` config or run `opencode` with environment variables:

```bash
export OPENCODE_AGENT2=opencode
export OPENCODE_AGENT2_CMDS=poll-mcp-tasks
```

Or in `opencode`'s server configuration (`~/.opencode/config.json`):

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

### Step 2: Invoke via `/openaa` Syntax
```bash
/openaa opencode "Fix the bug in src/app.py"
```

### What Happens:
1. **Opencode (Lead)** receives the request, reads src/app.py, and decides how to fix the bug.
2. **Opencode** calls the MCP tool `fix` with the error details and file path.
3. **MCP Server** detects `AGENT2_CMD=opencode` and spawns a new opencode process as Agent 2.
4. **Opencode (Worker)** gets the task from `.mcp-tasks/`, reads the file, edits the code (using its own reasoning), and reports back.

This enables a **chain of reasoning**: Opencode (Agent 1) designs the fix, then Opencode (Agent 2) executes it, combining the planning and execution power in a single agent.
