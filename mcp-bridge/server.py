#!/usr/bin/env python3
"""open-another-agent MCP Server - jembatan Agent 1 (Lead) ke Agent 2 (Worker).
Agnostik terhadap model: Gemini, OpenCode, Codex, Claude, dan lainnya.
MCP 2.x API: stdio transport, add_request_handler pattern.

Tools:
- fix: Agent 2 perbaiki error. Kirim error, file, dan konteks singkat.
- run: Jalankan perintah build/test via shell (allowlist-protected).
- result: Ambil hasil tugas Agent 2 berdasarkan ID.
- status: Cek status tugas Agent 2 berdasarkan ID.
- list_agents: Scan dan daftar AI agent yang tersedia di sistem.
- read_file: Baca isi file (untuk Agent 1 inspect).
- edit_file: Edit file langsung (untuk Agent 2 apply fix).
- apply_patch: Apply unified diff patch ke file (untuk Agent 2).
"""

import asyncio
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

from mcp.server import Server, ServerRequestContext
from mcp.types import (
    Tool,
    TextContent,
    ListToolsRequest,
    ListToolsResult,
    CallToolRequest,
    CallToolResult,
    PaginatedRequestParams,
    CallToolRequestParams,
    ListResourcesResult,
    ReadResourceResult,
    ReadResourceRequestParams,
    Resource,
    TextResourceContents,
)
import mcp.server.stdio

from agents import make_dispatch_args, list_available_agents
from core import (
    ALLOWED_COMMANDS,
    is_command_allowed,
    run_command_safe,
    read_file_safe,
    write_file_safe,
    apply_patch_safe,
    read_task,
    write_task_atomic,
    setup_logging,
    list_all_tasks,
    STALE_TASK_TIMEOUT,
    TASKS_DIR,
    get_tasks_dir,
    set_tasks_dir,
)

logger = setup_logging("open-another-agent.server")

server = Server("open-another-agent")


def _text(text: str, is_error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)], is_error=is_error
    )


def _json(payload: dict, is_error: bool = False) -> CallToolResult:
    return _text(json.dumps(payload, ensure_ascii=False), is_error=is_error)


def _error(msg: str) -> CallToolResult:
    """Kegagalan validasi/eksekusi dikembalikan sebagai is_error=True agar
    client MCP langsung mengenali kegagalan."""
    return _json({"error": msg}, is_error=True)


def ensure_worker_running() -> dict:
    """Cek lock worker; jika prosesnya mati, spawn ulang worker.py.

    Returns: {"running": bool, "pid": int|None, "restarted": bool}
    """
    lock_file = Path(TASKS_DIR, "worker.lock")
    if lock_file.exists():
        try:
            pid = int(lock_file.read_text().strip())
            if os.name == "nt":
                res = subprocess.run(
                    ["tasklist", "/fi", f"pid eq {pid}"], capture_output=True, text=True
                )
                running = str(pid) in res.stdout
            else:
                os.kill(pid, 0)
                running = True
            if running:
                return {"running": True, "pid": pid, "restarted": False}
        except Exception:
            pass
    # Belum jalan -> spawn ulang
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [sys.executable, "worker.py"],
            cwd=os.getcwd(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            start_new_session=True if os.name != "nt" else False,
            env=dict(os.environ),
        )
        return {"running": False, "pid": None, "restarted": True}
    except Exception as e:
        logger.warning(f"Failed to start worker: {e}")
        return {"running": False, "pid": None, "restarted": False, "error": str(e)}


def dispatch_task(task_type: str, arguments: dict) -> CallToolResult:
    """Buat task (fix/ask/delegate) dan spawn Agent 2 via registry."""
    task_id = str(uuid.uuid4())[:8]
    task = {
        "id": task_id,
        "type": task_type,
        "error": arguments.get("error", ""),
        "instruction": arguments.get("instruction", ""),
        "file": arguments.get("file", ""),
        "context": arguments.get("context", ""),
        "status": "dispatched",
        "result": None,
        "agent2_output": None,
        "created_at": datetime.now().isoformat(),
        "retry_count": 0,
    }
    write_task_atomic(task)

    agent_cmd = os.environ.get("AGENT2_CMD", "worker")
    if agent_cmd:
        try:
            if agent_cmd == "worker":
                health = ensure_worker_running()
                if health.get("error"):
                    logger.warning(f"Worker start failed: {health['error']}")
            else:
                tasks_dir_str = str(TASKS_DIR.absolute()).replace("\\", "/")
                core_request = task["instruction"] or task["error"]
                argv = make_dispatch_args(
                    agent_cmd, task_id, core_request,
                    task["file"], task["context"], tasks_dir_str,
                )
                subprocess.Popen(
                    argv,
                    cwd=os.getcwd(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                    start_new_session=True if os.name != "nt" else False,
                )
        except Exception as e:
            logger.warning(f"Failed to trigger Agent 2: {e}")

    return _json({
        "id": task_id,
        "type": task_type,
        "status": "dispatched",
        "note": "Gunakan result(id) atau status(id) untuk mengecek hasil Agent 2.",
    })


def render_dashboard_html(tasks: list[dict], agents_found: list[dict]) -> str:
    """Render HTML dashboard (MCP App) untuk dipantau di side pane."""
    import html as _html

    rows = []
    for t in tasks[:50]:
        status = _html.escape(t["status"])
        tid = _html.escape(t["id"])
        label = _html.escape(t.get("instruction") or t.get("error") or "-")
        tfile = _html.escape(t.get("file") or "-")
        rows.append(
            f"<tr><td>{tid}</td><td><span class='badge {status}'>{status}</span></td>"
            f"<td>{_html.escape(t.get('type', 'fix'))}</td><td>{tfile}</td>"
            f"<td>{label}</td><td>{_html.escape(str(t.get('created_at', '')))}</td></tr>"
        )

    agent_items = "".join(
        f"<li>{_html.escape(a['name'])} — {_html.escape(a['path'])}</li>"
        for a in agents_found
    ) or "<li>(tidak ada agen terdeteksi)</li>"

    counts: dict[str, int] = {}
    for t in tasks:
        counts[t["status"]] = counts.get(t["status"], 0) + 1

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  body {{ font-family: sans-serif; margin: 12px; color: #eee; background: #1e1e1e; }}
  h1 {{ font-size: 16px; }} h2 {{ font-size: 13px; margin-top: 18px; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 12px; }}
  th, td {{ border: 1px solid #444; padding: 4px 6px; text-align: left; }}
  th {{ background: #2a2a2a; }}
  .badge {{ padding: 1px 6px; border-radius: 8px; font-size: 11px; }}
  .badge.dispatched {{ background: #7a5; }}
  .badge.in_progress {{ background: #d90; color: #111; }}
  .badge.completed {{ background: #4a4; color: #111; }}
  .badge.failed {{ background: #d44; }}
  ul {{ font-size: 12px; padding-left: 18px; }}
  .counts span {{ margin-right: 12px; font-size: 12px; }}
</style>
</head>
<body>
<h1>Bridge Agent & Task Dashboard</h1>
<div class="counts">
  <span>dispatched: {counts.get('dispatched', 0)}</span>
  <span>in_progress: {counts.get('in_progress', 0)}</span>
  <span>completed: {counts.get('completed', 0)}</span>
  <span>failed: {counts.get('failed', 0)}</span>
</div>
<h2>Tugas Terbaru</h2>
<table>
<tr><th>ID</th><th>Status</th><th>Tipe</th><th>File</th><th>Instruksi/Error</th><th>Dibuat</th></tr>
{''.join(rows) or '<tr><td colspan=6>(belum ada tugas)</td></tr>'}
</table>
<h2>Agen Terdeteksi (Agent 1 & 2)</h2>
<ul>{agent_items}</ul>
</body>
</html>"""


# Resource MCP App: dashboard HTML (ui://) untuk side pane / sidebar host
DASHBOARD_URI = "ui://bridge/dashboard.html"


async def handle_list_resources(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListResourcesResult:
    return ListResourcesResult(
        resources=[
            Resource(
                uri=DASHBOARD_URI,
                name="Bridge Agent & Task Dashboard",
                description="Dashboard status tugas dan agen (MCP App UI).",
                mime_type="text/html",
                meta={"ui": {"visibleInFocusPanel": True}},
            )
        ]
    )


async def handle_read_resource(
    ctx: ServerRequestContext, params: ReadResourceRequestParams | None
) -> ReadResourceResult:
    uri = str(getattr(params, "uri", "") or "")
    if uri != DASHBOARD_URI:
        raise ValueError(f"Unknown resource: {uri}")
    html = render_dashboard_html(list_all_tasks(), list_available_agents())
    return ReadResourceResult(
        contents=[
            TextResourceContents(
                uri=DASHBOARD_URI,
                mime_type="text/html",
                text=html,
            )
        ]
    )


# Tool definitions
TOOLS = [
    Tool(
        name="fix",
        description="Agent 2 perbaiki error. Kirim error, file, dan konteks singkat.",
        inputSchema={
            "type": "object",
            "properties": {
                "error": {"type": "string", "description": "Pesan error lengkap"},
                "file": {"type": "string", "description": "Path file yang error"},
                "context": {"type": "string", "description": "Konteks tambahan (opsional)"},
            },
            "required": ["error", "file"],
        },
    ),
    Tool(
        name="ask",
        description="Delegasikan pertanyaan/analisis non-bug-fix ke Agent 2 (seperti review kode, penjelasan, atau saran).",
        inputSchema={
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Pertanyaan atau instruksi untuk Agent 2"},
                "file": {"type": "string", "description": "Path file acuan (opsional)"},
                "context": {"type": "string", "description": "Konteks tambahan (opsional)"},
            },
            "required": ["instruction"],
        },
    ),
    Tool(
        name="delegate",
        description="Delegasikan tugas umum non-bug-fix ke Agent 2 (seperti update README.md, refactoring, pembuatan file baru).",
        inputSchema={
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Instruksi tugas umum untuk Agent 2"},
                "file": {"type": "string", "description": "Path file target utama (opsional)"},
                "context": {"type": "string", "description": "Konteks tambahan (opsional)"},
            },
            "required": ["instruction"],
        },
    ),
    Tool(
        name="run",
        description="Jalankan perintah build/test via shell (allowlist-protected).",
        inputSchema={
            "type": "object",
            "properties": {
                "cmd": {"type": "string", "description": "Perintah shell"}
            },
            "required": ["cmd"],
        },
    ),
    Tool(
        name="result",
        description="Ambil hasil tugas Agent 2 berdasarkan ID.",
        inputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "ID tugas"}
            },
            "required": ["id"],
        },
    ),
    Tool(
        name="status",
        description="Cek status tugas Agent 2 berdasarkan ID.",
        inputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "ID tugas"}
            },
            "required": ["id"],
        },
    ),
    Tool(
        name="worker_status",
        description="Cek kesehatan worker Agent 2, daftar task per status, dan deteksi task menggantung (stale).",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
    Tool(
        name="list_tasks",
        description="Daftar seluruh tugas MCP Bridge (terbaru dulu) untuk dipantau.",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
    Tool(
        name="list_agents",
        description="Scan dan daftar AI agent yang tersedia di sistem (gemini, codex, claude, opencode, antigravity, cursor, aider, qwen).",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
    Tool(
        name="read_file",
        description="Baca isi file (untuk inspeksi).",
        inputSchema={
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Path file"},
                "max_bytes": {"type": "integer", "description": "Max bytes to read", "default": 50000},
            },
            "required": ["file"],
        },
    ),
    Tool(
        name="edit_file",
        description="Edit/overwrite file langsung (untuk Agent 2 apply fix).",
        inputSchema={
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Path file"},
                "content": {"type": "string", "description": "Konten baru file"},
            },
            "required": ["file", "content"],
        },
    ),
    Tool(
        name="apply_patch",
        description="Apply unified diff patch ke file (untuk Agent 2).",
        inputSchema={
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Path file target"},
                "patch": {"type": "string", "description": "Unified diff patch content"},
            },
            "required": ["file", "patch"],
        },
    ),
    Tool(
        name="dashboard",
        description="Buka MCP App Dashboard Task & Agent di UI pane untuk memantau status secara interaktif.",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
]


async def handle_list_tools(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListToolsResult:
    return ListToolsResult(tools=TOOLS)


async def handle_call_tool(
    ctx: ServerRequestContext, params: CallToolRequestParams | None
) -> CallToolResult:
    if not params:
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({"error": "no params"}))])

    name = params.name
    arguments = params.arguments or {}

    if name in ("fix", "ask", "delegate"):
        # Validasi ketat: fix butuh error+file; ask/delegate butuh instruction.
        if name == "fix" and not arguments.get("error"):
            return _error("Parameter 'error' wajib diisi untuk tool fix")
        if name in ("ask", "delegate") and not arguments.get("instruction"):
            return _error(f"Parameter 'instruction' wajib diisi untuk tool {name}")
        if name == "fix" and not arguments.get("file"):
            return _error("Parameter 'file' wajib diisi untuk tool fix")
        return dispatch_task(name, arguments)

    if name == "run":
        cmd = arguments.get("cmd", "")
        code, output = run_command_safe(cmd)
        result_text = f"Exit code: {code}\n\n{output[:4000]}"
        return CallToolResult(content=[TextContent(type="text", text=result_text)])

    if name == "result":
        task = read_task(arguments.get("id", ""))
        if task:
            return _json(task)
        return _error("not found")

    if name == "status":
        task = read_task(arguments.get("id", ""))
        if task:
            return _json({"id": task["id"], "status": task["status"]})
        return _error("not found")

    if name == "worker_status":
        health = ensure_worker_running()
        tasks = list_all_tasks()
        counts: dict[str, int] = {}
        stale = []
        for t in tasks:
            counts[t["status"]] = counts.get(t["status"], 0) + 1
            if t["status"] == "in_progress" and (t.get("age_seconds") or 0) > STALE_TASK_TIMEOUT:
                stale.append({"id": t["id"], "age_seconds": t["age_seconds"]})
        return _json({
            "worker": health,
            "tasks_by_status": counts,
            "total_tasks": len(tasks),
            "stale_in_progress": stale,
            "stale_timeout_seconds": STALE_TASK_TIMEOUT,
            "recent_tasks": tasks[:10],
        })

    if name == "list_tasks":
        return _json({"tasks": list_all_tasks()})

    if name == "list_agents":
        found = list_available_agents()
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({"agents": found}, ensure_ascii=False))]
        )

    if name == "read_file":
        file_path = arguments.get("file", "")
        max_bytes = arguments.get("max_bytes", 50000)
        success, content = read_file_safe(file_path, max_bytes)
        if success:
            return _text(content)
        return _error(content)

    if name == "edit_file":
        file_path = arguments.get("file", "")
        if not file_path:
            return _error("Parameter 'file' wajib diisi")
        content = arguments.get("content", "")
        success, msg = write_file_safe(file_path, content)
        if success:
            return _text(f"File written: {file_path}")
        return _error(msg)

    if name == "apply_patch":
        file_path = arguments.get("file", "")
        if not file_path:
            return _error("Parameter 'file' wajib diisi")
        patch = arguments.get("patch", "")
        if not patch:
            return _error("Parameter 'patch' wajib diisi")
        success, msg = apply_patch_safe(file_path, patch)
        if success:
            return _text(f"Patch applied: {file_path}")
        return _error(msg)

    if name == "dashboard":
        return CallToolResult(
            content=[TextContent(type="text", text="Dashboard rendered in UI pane")],
            meta={"ui": {"resourceUri": "ui://bridge/dashboard.html"}},
        )

    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps({"error": "unknown tool"}))]
    )


# Register handlers (MCP 2.x pattern)
server.add_request_handler("tools/list", PaginatedRequestParams, handle_list_tools)
server.add_request_handler("tools/call", CallToolRequestParams, handle_call_tool)
server.add_request_handler("resources/list", PaginatedRequestParams, handle_list_resources)
server.add_request_handler("resources/read", ReadResourceRequestParams, handle_read_resource)


async def main():
    logger.info("Starting MCP Bridge Server (open-another-agent)")
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


if __name__ == "__main__":
    asyncio.run(main())