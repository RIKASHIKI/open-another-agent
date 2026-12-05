# Open Another Agent (OAA) - MCP Bridge

MCP Bridge between **Agent 1 (Lead / Brain)** and **Agent 2 (Worker / Hands)**.

## Architecture (Lead & Worker)

The system divides responsibilities between **Agent 1 (Lead / Brain)** and **Agent 2 (Worker / Hands)** via MCP protocol:

### 🧠 Agent 1 (Lead / Brain) - Supported:
- **Gemini** (Google AI)
- **Claude** (Anthropic)
- **OpenCode** (Local/Cloud Lead Agent)
- **Codex / Other LLM**
- **Role**: Receives user instructions, plans architecture, analyzes problems at a higher level, and delegates technical work to Agent 2 through an MCP `fix` tool call.

### 🦾 Agent 2 (Worker / Hands) - Supported:
- **OpenCode** (`opencode`)
- **Claude CLI** (`claude`)
- **Gemini CLI** (`gemini`)
- **Codex CLI** (`codex`)
- **Local Python Worker** (`worker.py` with heuristic engine & AI fallback)
- **Role**: Executes tasks physically in the workspace: reads the target file, applies a code patch (diff), runs an allowlisted command (pytest, npm, git, pip), and validates the results.

## Key Features

- **Model & Agent Agnostic**: Supports OpenCode, Claude, Gemini, Codex, or a local Python worker.
- **Auto-Spawn Worker**: The server automatically starts a background worker process when a new task arrives and there isn’t one running.
- **Sandbox Defense**: Strict path validation (prevents *path traversal*) and a safe shell command allowlist (python, pytest, git, npm, pip, etc.).
- **Token Savings**: A smart local heuristic engine handles many common errors locally—without paying for an external LLM call.

## Usage

1. Configure the MCP client (for example, in `mcp.config.json` or the Claude / OpenCode configuration):
   ```json
   {
     "mcpServers": {
       "bridge-agent2": {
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

## Voices & Invocation

In OpenCode mode, to delegate a task to Agent 2 as a **co-pilot** (Lead → Worker delegation), use:

```
/openaa opencode "fix the error in src/app.py"
```

- Agent 1 (e.g., Gemini / Claude) acts as the **Lead** (brain): it generates the plan and initiates the fix.
- Agent 2 (e.g., opencode, if configured) acts as the **Worker** (hands): it implements the fix in the actual codebase.
