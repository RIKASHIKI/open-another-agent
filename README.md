# MCP Bridge: Agent 1 → Agent 2

**Jembatan (bridge) antara Agent 1 (Lead Developer / Otak) dan Agent 2 (Worker Developer / Tangan) yang berjalan sebagai proses terpisah, menggunakan Model Context Protocol (MCP).**

## 🎯 Tujuan

Saat Anda membuka satu agent (mis. Gemini, OpenCode, Claude, Codex) dan menemukan error saat build/test, Anda **tidak perlu memindahkan error secara manual** ke agent lain. Cukup gunakan satu command:

```bash
python oaa.py "perbaiki error di src/app.py"
```

Maka Agent 1 akan mendelegasikan tugas perbaikan ke Agent 2 melalui MCP server. Agent 2 akan:
1. Membaca file yang error
2. Menganalisis error (ModuleNotFoundError, SyntaxError, TypeError, dll.)
3. Menghasilkan patch/perbaikan otomatis
4. Menerapkan patch ke file
5. Menjalankan test untuk verifikasi
6. Mengembalikan hasil (diff, test output, status) ke Agent 1

---

## 🏗️ Arsitektur

```
┌─────────────────────────────────────────────────────────────────┐
│                      Agent 1 (Lead/Otak)                        │
│  - Analisis error, merancang solusi                             │
│  - Memecah tugas kompleks                                       │
│  - Memverifikasi hasil Agent 2                                  │
│  - Menggunakan: oaa.py CLI atau MCP tool `fix`                  │
└─────────────────────────┬───────────────────────────────────────┘
                          │ MCP (stdio)
                          ▼
┌─────────────────────────────────────────────────────────────────┐
│                    MCP Bridge Server                            │
│  (server.py - 9 tools: fix, run, result, status, list_agents,  │
│   read_file, edit_file, apply_patch)                            │
│  - Task queue di .mcp-tasks/ (JSON files)                      │
│  - Allowlist-protected command execution                        │
└─────────────────────────┬───────────────────────────────────────┘
                          │ File polling / MCP tools
                          ▼
┌─────────────────────────────────────────────────────────────────┐
│                      Agent 2 (Worker/Tangan)                    │
│  (worker.py - polling .mcp-tasks/)                              │
│  - Eksekusi perbaikan nyata                                     │
│  - Generate patch dari analisis error                           │
│  - Apply patch via git apply                                    │
│  - Run test/build verification                                  │
│  - Retry dengan exponential backoff                             │
└─────────────────────────────────────────────────────────────────┘
```

**Dua agent dapat berjalan sebagai proses terpisah, bahkan menggunakan model AI yang berbeda:**
- Gemini ↔ OpenCode
- Claude ↔ Codex
- OpenCode → OpenCode (same model, different context)
- Kustom: bisa pakai script wrapper sendiri via `AGENT2_CMD`

---

## 📁 Struktur Project

```
mcp-bridge/
├── oaa.py              # CLI utama: satu command buat tugas + tunggu hasil
├── oaa.bat             # Windows wrapper
├── server.py           # MCP stdio server (9 tools)
├── worker.py           # Agent 2 worker: polling tugas & eksekusi perbaikan nyata
├── requirements.txt    # dependencies (mcp)
├── mcp.config.json     # Konfigurasi MCP gabungan
├── config.opencode.json
├── config.claude.json
├── config.gemini.json
├── config.codex.json
└── README.md
```

---

## 🚀 Quick Start

### 1. Install Dependencies

```bash
cd mcp-bridge
pip install -r requirements.txt
```

### 2. Jalankan Agent 2 (Worker) di Terminal Terpisah

```bash
# Terminal 1: Worker Agent 2
python worker.py
```

Output:
```
[Worker Agent 2] Memulai polling tugas...
[Worker] Poll interval: 3s, Max retries: 3
[Worker] Tasks dir: /path/to/.mcp-tasks
[Worker] Allowed commands: cargo, cat, find, git, go, grep, head, ls, make, mocha, mvn, npm, npx, pip, pip3, pytest, python, python3, tail, vitest, yarn
[Worker] ------------------------------------------------------------
```

### 3. Gunakan Agent 1 (Lead) dari Terminal Lain

```bash
# Terminal 2: Agent 1 / User
python oaa.py "perbaiki ModuleNotFoundError: requests di src/main.py"
```

Atau dengan file dan konteks eksplisit:
```bash
python oaa.py "ModuleNotFoundError: requests" -f src/main.py -c "import requests di baris 1"
```

**Async mode (tidak tunggu):**
```bash
python oaa.py "perbaiki error" --no-wait
# Cek hasil nanti:
python oaa.py --status <task-id>
```

---

## 🔧 Konfigurasi untuk Setiap AI Agent

Salin isi `config.<agent>.json` ke konfigurasi MCP milik agent Anda.

### OpenCode
```json
{
  "mcpServers": {
    "bridge-agent2": {
      "command": "python",
      "args": ["mcp-bridge/server.py"],
      "env": {
        "AGENT2_CMD": "opencode",
        "POLL_INTERVAL": "3",
        "MAX_RETRIES": "3",
        "RETRY_BACKOFF": "5"
      }
    }
  }
}
```

### Claude Desktop / Claude Code
```json
{
  "mcpServers": {
    "bridge-agent2": {
      "command": "python",
      "args": ["mcp-bridge/server.py"],
      "env": {
        "AGENT2_CMD": "claude",
        "POLL_INTERVAL": "3"
      }
    }
  }
}
```

### Gemini CLI
```json
{
  "mcpServers": {
    "bridge-agent2": {
      "command": "python",
      "args": ["mcp-bridge/server.py"],
      "env": {
        "AGENT2_CMD": "gemini",
        "POLL_INTERVAL": "3"
      }
    }
  }
}
```

### Codex
```json
{
  "mcpServers": {
    "bridge-agent2": {
      "command": "python",
      "args": ["mcp-bridge/server.py"],
      "env": {
        "AGENT2_CMD": "codex",
        "POLL_INTERVAL": "3"
      }
    }
  }
}
```

**Catatan:** `AGENT2_CMD` opsional. Jika kosong, worker hanya polling file. Jika diisi, server akan mencoba trigger agent tersebut saat task dibuat.

---

## 🛠️ MCP Tools (9 Tools)

| Tool | Deskripsi | Parameter |
|------|-----------|-----------|
| `fix` | Delegasikan perbaikan ke Agent 2 | `error` (string), `file` (string), `context` (string, optional) |
| `run` | Jalankan command shell (allowlist) | `cmd` (string) |
| `result` | Ambil hasil lengkap task | `id` (string) |
| `status` | Cek status task | `id` (string) |
| `list_agents` | Scan AI agent terinstall | - |
| `read_file` | Baca isi file | `file` (string), `max_bytes` (int, default 50000) |
| `edit_file` | Overwrite file baru | `file` (string), `content` (string) |
| `apply_patch` | Apply unified diff patch | `file` (string), `patch` (string) |

### Contoh Penggunaan via MCP (di dalam chat agent)

```json
// Delegasikan fix
{"tool": "fix", "arguments": {"error": "ModuleNotFoundError: requests", "file": "src/main.py"}}

// Cek hasil
{"tool": "result", "arguments": {"id": "abc12345"}}

// Baca file
{"tool": "read_file", "arguments": {"file": "src/main.py"}}

// Apply patch manual
{"tool": "apply_patch", "arguments": {"file": "src/main.py", "patch": "--- a/src/main.py\n+++ b/src/main.py\n@@ -1,3 +1,4 @@\n+import requests\n import os\n import sys\n"}}
```

---

## 📋 CLI Reference: `oaa.py`

```bash
# Buat tugas & tunggu hasil
python oaa.py "deskripsi error" [-f file] [-c konteks] [--wait 300]

# Async (fire & forget)
python oaa.py "deskripsi error" --no-wait

# Cek status task
python oaa.py --status abc12345

# List tugas terbaru (default 20)
python oaa.py --list
python oaa.py --list --filter completed

# List AI agent terdeteksi
python oaa.py --agents
```

### Output Contoh

```
[OAA] Tugas dibuat: a1b2c3d4
[OAA] File: src/main.py
[OAA] Task: ModuleNotFoundError: requests
[OAA] Menunggu Agent 2 selesai (max 300s)...

=== HASIL Agent 2 (a1b2c3d4) ===
✅ Status: completed

--- Diff Applied ---
--- a/src/main.py
+++ b/src/main.py
@@ -1,3 +1,4 @@
+import requests
 import os
 import sys

--- Test Output ---
--- python -m pytest -x -v --tb=short 2>&1 | head -100 ---
Exit code: 0
============================= test session starts ==============================
collected 5 items
tests/test_main.py::test_import PASSED

--- Report ---
# Hasil Perbaikan Agent 2

## File
src/main.py

## Error
ModuleNotFoundError: requests

## Rencana Perbaikan
Install missing Python module: requests

## Commands Run
  $ pip install requests (exit: 0)

## Test Output
Test passed: 5 passed
```

---

## ⚙️ Environment Variables (Worker)

| Variable | Default | Deskripsi |
|----------|---------|-----------|
| `POLL_INTERVAL` | `3` | Interval polling detik |
| `MAX_RETRIES` | `3` | Max retry per task |
| `RETRY_BACKOFF` | `5` | Delay antar retry (detik) |

Contoh:
```bash
POLL_INTERVAL=5 MAX_RETRIES=5 python worker.py
```

---

## 🔒 Keamanan: Command Allowlist

Tool `run` hanya mengizinkan command yang aman (allowlist):

```
python, python3, pip, pip3
npm, npx, yarn, pnpm
cargo, go, make, mvn, gradle
pytest, jest, vitest, mocha
git, ls, cat, head, tail, grep, find
```

Command di luar allowlist akan ditolak. Untuk menambah, edit `ALLOWED_COMMANDS` di `server.py` dan `worker.py`.

---

## 🔁 Retry & Recovery Logic

- Task gagal → `retry_count` bertambah
- Worker menunggu `RETRY_BACKOFF` detik sebelum retry
- Max `MAX_RETRIES` kali, lalu task di-mark `failed`
- Task `completed` (sukses/gagal) tidak di-retry otomatis
- Backup file otomatis (`*.bak`) sebelum edit

---

## 📂 Format Task File (`.mcp-tasks/<id>.json`)

```json
{
  "id": "a1b2c3d4",
  "error": "ModuleNotFoundError: requests",
  "file": "src/main.py",
  "context": "import requests di baris 1",
  "status": "completed",
  "result": "# Hasil Perbaikan Agent 2\n...",
  "agent2_output": "# Hasil Perbaikan Agent 2\n...",
  "diff": "--- a/src/main.py\n+++ b/src/main.py\n...",
  "test_output": "Exit code: 0\n...",
  "commands_run": [{"cmd": "pip install requests", "code": 0, "output": "..."}],
  "created_at": "2026-12-05T10:30:00.123456",
  "started_at": "2026-12-05T10:30:01.123456",
  "completed_at": "2026-12-05T10:30:05.123456",
  "retry_count": 0
}
```

Status: `dispatched` → `in_progress` → `completed` / `failed`

---

## 🧪 Testing the Bridge

### Test 1: Basic Flow
```bash
# Terminal 1
python worker.py

# Terminal 2
python oaa.py "test error" -f test.py
```

### Test 2: ModuleNotFoundError Auto-fix
```bash
# Buat file dengan import yang salah
echo "import nonexistent_module" > test_error.py

# Terminal 1: worker running
# Terminal 2:
python oaa.py "ModuleNotFoundError: nonexistent_module" -f test_error.py
```

### Test 3: SyntaxError Fix
```bash
echo "if True\n  print('hello')" > syntax_error.py  # missing colon
python oaa.py "SyntaxError: expected ':'" -f syntax_error.py
```

---

## 🐛 Troubleshooting

| Masalah | Solusi |
|---------|--------|
| Worker tidak polling | Pastikan `.mcp-tasks/` exists, cek `POLL_INTERVAL` |
| `Command not allowed` | Tambah command ke `ALLOWED_COMMANDS` di server.py & worker.py |
| Patch gagal | Cek format unified diff, pastikan file target exists |
| Agent 2 tidak jalan | Cek `AGENT2_CMD` di config, pastikan command ada di PATH |
| Timeout waiting | Naikkan `--wait` atau cek `python oaa.py --status <id>` |

---

## 📝 Contoh Use Cases

### 1. Fix Dependency Error
```bash
python oaa.py "ModuleNotFoundError: pandas" -f data/process.py
# Agent 2: pip install pandas → apply import → test
```

### 2. Fix Syntax Error
```bash
python oaa.py "SyntaxError: unterminated string literal" -f app.py -c "line 42"
# Agent 2: detect missing quote → patch → verify syntax
```

### 3. Refactor via Lead Agent
```bash
# Agent 1 (di chat): "Refactor class User di models/user.py jadi dataclass"
# → gunakan tool fix dengan error="Refactor to dataclass", file="models/user.py"
# → Agent 2 generate patch, apply, run test
```

### 4. CI/CD Integration
```yaml
# .github/workflows/fix.yml
- name: Auto-fix on test failure
  run: |
    python oaa.py "${{ failure_message }}" -f "${{ failed_file }}" --no-wait
    # Worker picks up, fixes, commits back
```

---

## 🤝 Kontribusi

1. Fork & clone
2. Buat branch: `git checkout -b feature/nama-fitur`
3. Commit: `git commit -m "feat: deskripsi"`
4. Push & PR

Area yang butuh bantuan:
- Lebih banyak pattern error detection di `worker.py`
- Support untuk lebih banyak test framework
- Better LLM-based fix generation (integrasi dengan API)
- Web UI untuk monitoring task queue

---

## 📄 License

MIT License - bebas digunakan, dimodifikasi, didistribusikan.

---

## 🙏 Acknowledgments

- [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) - standar komunikasi agent
- [mcp Python SDK](https://github.com/modelcontextprotocol/python-sdk) - implementasi server/client
- Inspirasi dari pola *Lead/Worker* di tim engineering modern