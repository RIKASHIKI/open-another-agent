#!/usr/bin/env python3
"""open-another-agent MCP Server - jembatan Agent 1 (Lead) ke Agent 2 (Worker).
Agnostik terhadap model: Gemini, OpenCode, Codex, Claude, dan lainnya.

Tools:
- fix: Agent 2 perbaiki error. Kirim error, file, dan konteks singkat.
      (opsional: agent=override AI agent per task, role=spesialisasi frontend/backend/qa).
- run: Jalankan perintah build/test via shell (allowlist-protected).
- result: Ambil hasil tugas Agent 2 berdasarkan ID.
- results: Ambil hasil banyak task_id sekaligus + tunggu hingga selesai (timeout).
- status: Cek status tugas Agent 2 berdasarkan ID.
- dispatch_batch: Dispatch banyak task sekaligus secara paralel; return list task_id.
- list_agents: Scan dan daftar AI agent yang tersedia di sistem.
- read_file: Baca isi file (untuk Agent 1 inspect).
- edit_file: Edit file langsung (untuk Agent 2 apply fix).
- apply_patch: Apply unified diff patch ke file (untuk Agent 2).
- worker_control: Kill/auto-stop proses bridge (stop_idle/stop_all/status).
- kill_task: Bunuh pohon proses yang mengerjakan task tertentu + tandai 'killed'.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

from mcp.server import Server
try:
    from mcp.server import ServerRequestContext
except ImportError:
    from mcp.shared.context import RequestContext as ServerRequestContext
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

import process_registry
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
    acquire_file_lock,
    release_file_lock,
    write_task_proc,
    kill_task as core_kill_task,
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


def _pid_alive(pid: int) -> bool:
    """Cek apakah PID masih hidup (Windows & POSIX)."""
    try:
        if os.name == "nt":
            res = subprocess.run(
                ["tasklist", "/fi", f"pid eq {pid}"], capture_output=True, text=True
            )
            return str(pid) in res.stdout
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def ensure_worker_running(worker_id: str | None = None, role: str | None = None) -> dict:
    """Cek lock worker; jika prosesnya mati, spawn ulang worker.py.

    worker_id/role mengaktifkan multi-instance: lock worker-<id>.lock dengan
    env WORKER_ID/WORKER_ROLE, tanpa bentrok dengan worker.lock default.

    Returns: {"running": bool, "pid": int|None, "restarted": bool}
    """
    lock_name = f"worker-{worker_id}.lock" if worker_id else "worker.lock"
    lock_file = Path(TASKS_DIR, lock_name)
    if lock_file.exists():
        try:
            pid = int(lock_file.read_text().strip())
            if _pid_alive(pid):
                return {"running": True, "pid": pid, "restarted": False}
        except Exception:
            pass
    # Belum jalan -> spawn ulang
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        if worker_id:
            env["WORKER_ID"] = worker_id
        if role:
            env["WORKER_ROLE"] = role
        worker_script = str(Path(__file__).parent / "worker.py")
        proc = subprocess.Popen(
            [sys.executable, worker_script],
            cwd=str(Path(__file__).parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            start_new_session=True if os.name != "nt" else False,
            env=env,
        )
        # Catat ke registry reaper: worker ini bisa auto-stop saat idle dan
        # direkap bila mati (tak ada lagi proses yatim / lock zombie).
        pid = process_registry.register(proc, "worker", tag=worker_id or "default", owner="server")
        return {"running": False, "pid": pid, "restarted": True}
    except Exception as e:
        logger.warning(f"Failed to start worker: {e}")
        return {"running": False, "pid": None, "restarted": False, "error": str(e)}


def list_worker_instances() -> list[dict]:
    """Daftar instance worker aktif (worker.lock + worker-<id>.lock)."""
    out: list[dict] = []
    lock_dir = Path(TASKS_DIR)
    if not lock_dir.exists():
        return out
    for lock in sorted(lock_dir.glob("worker*.lock")):
        entry = {"lock": lock.name, "pid": None, "alive": False}
        try:
            pid = int(lock.read_text().strip())
            entry["pid"] = pid
            entry["alive"] = _pid_alive(pid)
        except Exception:
            pass
        out.append(entry)
    return out


def dispatch_task(task_type: str, arguments: dict) -> CallToolResult:
    """Buat task (fix/ask/delegate) dan spawn Agent 2 via registry.

    arguments["agent"]/["role"]/["roles"] (opsional) disetel sebagai field task sehingga
    worker memakai AI agent dan spesialisasi role tersebut.
    """
    task_id = str(uuid.uuid4())[:8]
    # Support both single role (string) and roles array
    role = arguments.get("role", "")
    roles = arguments.get("roles", [])
    if isinstance(roles, str):
        roles = [roles]
    elif not isinstance(roles, list):
        roles = []
    # Validate: only keep non-empty string elements in roles array
    roles = [r for r in roles if isinstance(r, str) and r.strip()]
    task = {
        "id": task_id,
        "type": task_type,
        "error": arguments.get("error", ""),
        "instruction": arguments.get("instruction", ""),
        "file": arguments.get("file", ""),
        "context": arguments.get("context", ""),
        "agent": arguments.get("agent", ""),
        "role": role,
        "roles": roles,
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
                role = task.get("role", "")
                roles = task.get("roles", [])
                if role:
                    core_request += f" (spesialisasi role: {role})"
                elif roles:
                    core_request += f" (spesialisasi roles: {', '.join(roles)})"
                argv = make_dispatch_args(
                    agent_cmd, task_id, core_request,
                    task["file"], task["context"], tasks_dir_str,
                )
                agent_proc = subprocess.Popen(
                    argv,
                    cwd=os.getcwd(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                    start_new_session=True if os.name != "nt" else False,
                )
                # Registry: proses CLI agent tercatat agar reaper bisa
                # membersihkan record-nya saat selesai (bukan yatim).
                agent_pid = process_registry.register(agent_proc, "agent", tag=agent_cmd, owner=task_id)
                if agent_pid:
                    # Sidecar .proc: kill_task() bisa membunuh pohon proses ini.
                    write_task_proc(task_id, agent_pid)
        except Exception as e:
            logger.warning(f"Failed to trigger Agent 2: {e}")
        # Reaper: auto-stop worker idle + rekap proses mati + prune task lama
        # (throttle internal, tak membebani tiap dispatch).
        try:
            process_registry.run_sweep()
        except Exception as e:
            logger.warning(f"Reaper sweep failed: {e}")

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
        description="Agent 2 perbaiki error. Kirim error, file, dan konteks singkat. Opsional: agent (override AI agent per task), role (spesialisasi), dan roles (array multiple roles).",
        inputSchema={
            "type": "object",
            "properties": {
                "error": {"type": "string", "description": "Pesan error lengkap"},
                "file": {"type": "string", "description": "Path file yang error"},
                "context": {"type": "string", "description": "Konteks tambahan (opsional)"},
                "agent": {"type": "string", "description": "Override AI agent untuk task ini (mis. gemini, claude, opencode, codex); kosong = pakai AI_AGENT global"},
                "role": {"type": "string", "description": "Spesialisasi role task (mis. frontend, backend, qa, tester); disertakan ke prompt AI agent"},
                "roles": {"type": "array", "items": {"type": "string"}, "description": "Multiple acceptable roles (mis. ['frontend', 'fullstack'])"},
            },
            "required": ["error", "file"],
        },
    ),
    Tool(
        name="ask",
        description="Delegasikan pertanyaan/analisis non-bug-fix ke Agent 2 (seperti review kode, penjelasan, atau saran). Opsional: role (spesialisasi) dan roles (array multiple roles).",
        inputSchema={
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Pertanyaan atau instruksi untuk Agent 2"},
                "file": {"type": "string", "description": "Path file acuan (opsional)"},
                "context": {"type": "string", "description": "Konteks tambahan (opsional)"},
                "role": {"type": "string", "description": "Spesialisasi role task (mis. frontend, backend, qa, tester); disertakan ke prompt AI agent"},
                "roles": {"type": "array", "items": {"type": "string"}, "description": "Multiple acceptable roles (mis. ['frontend', 'fullstack'])"},
            },
            "required": ["instruction"],
        },
    ),
    Tool(
        name="delegate",
        description="Delegasikan tugas umum non-bug-fix ke Agent 2 (seperti update README.md, refactoring, pembuatan file baru). Opsional: role (spesialisasi) dan roles (array multiple roles).",
        inputSchema={
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Instruksi tugas umum untuk Agent 2"},
                "file": {"type": "string", "description": "Path file target utama (opsional)"},
                "context": {"type": "string", "description": "Konteks tambahan (opsional)"},
                "role": {"type": "string", "description": "Spesialisasi role task (mis. frontend, backend, qa, tester); disertakan ke prompt AI agent"},
                "roles": {"type": "array", "items": {"type": "string"}, "description": "Multiple acceptable roles (mis. ['frontend', 'fullstack'])"},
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
        name="results",
        description="Ambil hasil banyak task_id sekaligus; tunggu hingga selesai atau timeout. Return list {id, status, result} per task.",
        inputSchema={
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}, "description": "List ID tugas"},
                "timeout": {"type": "number", "description": "Maksimal detik menunggu semua selesai (default 300)", "default": 300},
            },
            "required": ["ids"],
        },
    ),
    Tool(
        name="dispatch_batch",
        description="Dispatch banyak task sekaligus secara paralel ke multi-worker. Tiap item: {error, instruction, file, context, agent, role, roles}. Return list task_id.",
        inputSchema={
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "description": "List task untuk di-dispatch paralel",
                    "items": {
                        "type": "object",
                        "properties": {
                            "error": {"type": "string", "description": "Pesan error / inti bug-fix"},
                            "instruction": {"type": "string", "description": "Instruksi tugas (untuk type ask/delegate)"},
                            "file": {"type": "string", "description": "Path file terkait"},
                            "context": {"type": "string", "description": "Konteks tambahan (opsional)"},
                            "agent": {"type": "string", "description": "Override AI agent (opsional)"},
                            "role": {"type": "string", "description": "Spesialisasi role (frontend, backend, qa, tester, dll)"},
                            "roles": {"type": "array", "items": {"type": "string"}, "description": "Multiple acceptable roles (mis. ['frontend', 'fullstack'])"},
                        },
                        "required": [],
                    },
                },
            },
            "required": ["tasks"],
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
        name="worker_control",
        description="Kill/auto-stop proses bridge. action: 'stop_idle' = stop sekarang semua worker idle (auto-stop paksa), 'stop_all' = stop semua worker terdaftar, 'status' = daftar proses terdaftar + status reaper.",
        inputSchema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["stop_idle", "stop_all", "status"],
                    "description": "stop_idle (default): stop worker idle; stop_all: stop semua worker terdaftar; status: lihat registry & reaper",
                    "default": "status",
                },
            },
        },
    ),
    Tool(
        name="kill_task",
        description="Bunuh proses (+ SELURUH pohon anak-nya) yang sedang mengerjakan task tertentu (agent CLI / worker). Task ditandai 'killed' agar tidak di-claim ulang. Gunakan untuk menghentikan kerja Agent 2 yang macet/hang.",
        inputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "ID task yang ingin di-kill"},
            },
            "required": ["id"],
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

    if name == "results":
        ids = arguments.get("ids")
        if not isinstance(ids, list) or not ids:
            return _error("Parameter 'ids' wajib berupa list ID tugas yang tidak kosong")
        try:
            timeout = float(arguments.get("timeout", 300))
        except (TypeError, ValueError):
            return _error("Parameter 'timeout' wajib berupa angka (detik)")
        timeout = min(max(timeout, 0.0), 3600.0)
        deadline = time.monotonic() + timeout
        results: list[dict] = []
        while True:
            results = []
            for tid in ids:
                tid = str(tid)
                task = read_task(tid)
                if task is None:
                    results.append({"id": tid, "status": "not_found"})
                    continue
                entry = {"id": task.get("id", tid), "status": task.get("status")}
                if entry["status"] in ("completed", "failed"):
                    entry["result"] = task.get("result")
                    entry["agent2_output"] = task.get("agent2_output")
                    if task.get("diff"):
                        entry["diff"] = task["diff"]
                results.append(entry)
            if all(e["status"] in ("completed", "failed", "not_found") for e in results):
                return _json({"results": results, "all_done": True, "timed_out": False})
            if time.monotonic() >= deadline:
                return _json({"results": results, "all_done": False, "timed_out": True})
            await asyncio.sleep(0.5)

    if name == "dispatch_batch":
        items = arguments.get("tasks")
        if not isinstance(items, list) or not items:
            return _error("Parameter 'tasks' wajib berupa list task yang tidak kosong")
        # Satu worker default (multi-task paralel via ThreadPoolExecutor) cukup
        # memproses batch; pastikan ia jalan sebelum dispatch.
        ensure_worker_running()
        task_ids: list[str] = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                return _error(f"Item {i} pada 'tasks' wajib berupa object")
            args = {k: item.get(k, "") for k in ("error", "instruction", "file", "context", "agent", "role")}
            if "roles" in item:
                args["roles"] = item["roles"]
            task_type = item.get("type", "")
            if task_type not in ("fix", "ask", "delegate"):
                # Infer: hanya instruksi tanpa error = ask; selain itu = fix
                task_type = "ask" if args["instruction"] and not args["error"] else "fix"
            if task_type == "fix" and not args["error"] and not args["file"]:
                return _error(f"Item {i}: untuk type fix, 'error' atau 'file' wajib diisi")
            if task_type in ("ask", "delegate") and not args["instruction"]:
                return _error(f"Item {i}: untuk type {task_type}, 'instruction' wajib diisi")
            resp = dispatch_task(task_type, args)
            task_ids.append(json.loads(resp.content[0].text)["id"])
        return _json({
            "task_ids": task_ids,
            "count": len(task_ids),
            "note": "Gunakan results(ids, timeout) untuk mengambil semua hasil sekaligus.",
        })

    if name == "worker_status":
        health = ensure_worker_running()
        tasks = list_all_tasks()
        counts: dict[str, int] = {}
        stale = []
        for t in tasks:
            counts[t["status"]] = counts.get(t["status"], 0) + 1
            if t["status"] == "in_progress" and (t.get("age_seconds") or 0) > STALE_TASK_TIMEOUT:
                stale.append({"id": t["id"], "age_seconds": t["age_seconds"]})
        reaper = process_registry.run_sweep()
        if reaper.get("skipped"):
            reaper = dict(process_registry.LAST_SWEEP, skipped=True)
        return _json({
            "worker": health,
            "workers": list_worker_instances(),
            "registry": process_registry.registry_status(),
            "reaper": reaper,
            "tasks_by_status": counts,
            "total_tasks": len(tasks),
            "stale_in_progress": stale,
            "stale_timeout_seconds": STALE_TASK_TIMEOUT,
            "recent_tasks": tasks[:10],
        })

    if name == "worker_control":
        action = arguments.get("action", "status")
        if action == "stop_idle":
            stopped = process_registry.stop_idle_workers()
            return _json({
                "stopped": stopped,
                "idle_timeout_seconds": process_registry.IDLE_TIMEOUT,
                "note": "Worker idle sudah di-stop. Task baru akan auto-spawn worker lagi saat dispatch.",
            })
        if action == "stop_all":
            stopped = process_registry.stop_all_workers()
            return _json({
                "stopped": stopped,
                "note": "Semua worker terdaftar di-stop. Worker akan di-spawn ulang saat task baru di-dispatch.",
            })
        if action == "status":
            return _json({
                **process_registry.registry_status(),
                "last_sweep": process_registry.LAST_SWEEP,
            })
        return _error(f"action tidak dikenal: {action} (pakai stop_idle/stop_all/status)")

    if name == "kill_task":
        task_id = arguments.get("id", "")
        if not task_id:
            return _error("Parameter 'id' wajib diisi untuk tool kill_task")
        res = core_kill_task(task_id)
        return _json(res)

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
        # Per-file lock: jangan timpa file yang sedang diedit worker paralel.
        if not acquire_file_lock(file_path, "lead-mcp", 30.0):
            return _error(f"Konflik: '{file_path}' sedang dikunci worker lain, coba lagi nanti")
        try:
            success, msg = write_file_safe(file_path, content)
        finally:
            release_file_lock(file_path, "lead-mcp")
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
        if not acquire_file_lock(file_path, "lead-mcp", 30.0):
            return _error(f"Konflik: '{file_path}' sedang dikunci worker lain, coba lagi nanti")
        try:
            success, msg = apply_patch_safe(file_path, patch)
        finally:
            release_file_lock(file_path, "lead-mcp")
        if success:
            return _text(f"Patch applied: {file_path}")
        return _error(msg)

    if name == "dashboard":
        return CallToolResult(
            content=[TextContent(type="text", text="Dashboard rendered in UI pane")],
            _meta={"ui": {"resourceUri": "ui://bridge/dashboard.html"}},
        )

    return _error("unknown tool")


# Register handlers (MCP 2.x pattern)
server.list_tools = handle_list_tools
server.call_tool = handle_call_tool
server.list_resources = handle_list_resources
server.read_resource = handle_read_resource


async def main():
    logger.info("Starting MCP Bridge Server (open-another-agent)")
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


if __name__ == "__main__":
    asyncio.run(main())