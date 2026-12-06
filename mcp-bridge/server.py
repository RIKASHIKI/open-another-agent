#!/usr/bin/env python3
"""MCP Bridge Server - jembatan Agent 1 (Lead) ke Agent 2 (Worker).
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
import shutil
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
)
import mcp.server.stdio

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
    TASKS_DIR,
    get_tasks_dir,
    set_tasks_dir,
)

logger = setup_logging("mcp-bridge.server")

server = Server("open-another-agent")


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
        name="list_agents",
        description="Scan dan daftar AI agent yang tersedia di sistem (gemini, codex, claude, opencode).",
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

    if name == "fix":
        task_id = str(uuid.uuid4())[:8]
        task = {
            "id": task_id,
            "error": arguments.get("error", ""),
            "file": arguments.get("file", ""),
            "context": arguments.get("context", ""),
            "status": "dispatched",
            "result": None,
            "agent2_output": None,
            "created_at": datetime.now().isoformat(),
            "retry_count": 0,
        }
        write_task_atomic(task)

        # AGENT2_CMD or AI_AGENT to spawn Agent 2 worker / external AI agent
        agent_cmd = os.environ.get("AGENT2_CMD", "worker")
        if agent_cmd:
            try:
                if agent_cmd == "worker":
                    lock_file = Path(TASKS_DIR, "worker.lock")
                    # Check if worker lock exists and process is actually running
                    running = False
                    if lock_file.exists():
                        try:
                            pid = int(lock_file.read_text().strip())
                            # Check if pid is alive on Windows/Unix
                            if os.name == "nt":
                                res = subprocess.run(["tasklist", "/fi", f"pid eq {pid}"], capture_output=True, text=True)
                                if str(pid) in res.stdout:
                                    running = True
                            else:
                                os.kill(pid, 0)
                                running = True
                        except Exception:
                            running = False

                    if not running:
                        lock_file.parent.mkdir(parents=True, exist_ok=True)
                        # Spawn worker.py in detached background process
                        env = dict(os.environ)
                        subprocess.Popen(
                            [sys.executable, "worker.py"],
                            cwd=os.getcwd(),
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                            start_new_session=True if os.name != "nt" else False,
                            env=env
                        )
                else:
                    # External Agent (opencode, claude, gemini, etc.)
                    tasks_dir_str = str(TASKS_DIR.absolute()).replace("\\", "/")
                    subprocess.Popen(
                        [agent_cmd, "run", f"Tugas MCP Bridge baru: Perbaiki error '{task['error']}' di file '{task['file']}'. Konteks: {task['context']}. Baca folder {tasks_dir_str} dan selesaikan tugas ID {task_id}"],
                        cwd=os.getcwd(),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                        start_new_session=True if os.name != "nt" else False,
                    )
            except Exception as e:
                logger.warning(f"Failed to trigger Agent 2: {e}")

        return CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "id": task_id,
                            "status": "dispatched",
                            "note": "Gunakan result(id) atau status(id) untuk mengecek hasil Agent 2.",
                        },
                        ensure_ascii=False,
                    ),
                )
            ]
        )

    if name == "run":
        cmd = arguments.get("cmd", "")
        code, output = run_command_safe(cmd)
        result_text = f"Exit code: {code}\n\n{output[:4000]}"
        return CallToolResult(content=[TextContent(type="text", text=result_text)])

    if name == "result":
        task = read_task(arguments.get("id", ""))
        if task:
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(task, ensure_ascii=False))]
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({"error": "not found"}))]
        )

    if name == "status":
        task = read_task(arguments.get("id", ""))
        if task:
            return CallToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=json.dumps(
                            {"id": task["id"], "status": task["status"]}, ensure_ascii=False
                        ),
                    )
                ]
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({"error": "not found"}))]
        )

    if name == "list_agents":
        candidates = [
            ("gemini", "gemini"),
            ("codex", "codex"),
            ("claude", "claude"),
            ("opencode", "opencode"),
        ]
        found = []
        for name_cmd, exe in candidates:
            path = shutil.which(exe)
            if path:
                found.append({"name": name_cmd, "path": path})
        # Scan juga di direktori umum Node global Windows
        extra_dirs = [
            os.path.expandvars(r"%USERPROFILE%\nodejs_global"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs"),
        ]
        for d in extra_dirs:
            if not d or not os.path.isdir(d):
                continue
            for exe in ["gemini.cmd", "gemini.ps1", "codex.cmd", "claude.cmd", "opencode.cmd", "opencode.ps1"]:
                p = os.path.join(d, exe)
                if os.path.isfile(p) and not any(f["name"] == exe.split(".")[0] for f in found):
                    found.append({"name": exe.split(".")[0], "path": p})
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({"agents": found}, ensure_ascii=False))]
        )

    if name == "read_file":
        file_path = arguments.get("file", "")
        max_bytes = arguments.get("max_bytes", 50000)
        success, content = read_file_safe(file_path, max_bytes)
        if success:
            return CallToolResult(content=[TextContent(type="text", text=content)])
        return CallToolResult(content=[TextContent(type="text", text=f"Error: {content}")])

    if name == "edit_file":
        file_path = arguments.get("file", "")
        content = arguments.get("content", "")
        success, msg = write_file_safe(file_path, content)
        if success:
            return CallToolResult(content=[TextContent(type="text", text=f"File written: {file_path}")])
        return CallToolResult(content=[TextContent(type="text", text=f"Error: {msg}")])

    if name == "apply_patch":
        file_path = arguments.get("file", "")
        patch = arguments.get("patch", "")
        success, msg = apply_patch_safe(file_path, patch)
        if success:
            return CallToolResult(content=[TextContent(type="text", text=f"Patch applied: {file_path}")])
        return CallToolResult(content=[TextContent(type="text", text=f"Error applying patch: {msg}")])

    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps({"error": "unknown tool"}))]
    )


# Register handlers (MCP 2.x pattern)
server.add_request_handler("tools/list", PaginatedRequestParams, handle_list_tools)
server.add_request_handler("tools/call", CallToolRequestParams, handle_call_tool)


async def main():
    logger.info("Starting MCP Bridge Server (open-another-agent)")
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


if __name__ == "__main__":
    asyncio.run(main())