#!/usr/bin/env python3
"""MCP Bridge Server - jembatan Agent 1 (Lead) ke Agent 2 (Worker).
Agnostik terhadap model: Gemini, OpenCode, Codex, Claude, dan lainnya.
MCP 2.x API: stdio transport, add_request_handler pattern.
"""

import asyncio
import glob
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

from mcp.server import Server
from mcp.types import (
    Tool,
    TextContent,
    ListToolsRequest,
    ListToolsResult,
    CallToolRequest,
    CallToolResult,
)
import mcp.server.stdio

server = Server("mcp-bridge")
TASKS = Path(".mcp-tasks")
TASKS.mkdir(exist_ok=True)


def _task_path(task_id: str) -> Path:
    return TASKS / f"{task_id}.json"


def _read_task(task_id: str) -> dict | None:
    p = _task_path(task_id)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return None


def _write_task(task: dict) -> None:
    _task_path(task["id"]).write_text(
        json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8"
    )


async def handle_list_tools(request: ListToolsRequest) -> ListToolsResult:
    return ListToolsResult(
        tools=[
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
                description="Jalankan perintah build/test via shell.",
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
        ]
    )


async def handle_call_tool(request: CallToolRequest) -> CallToolResult:
    name = request.params.name
    arguments = request.params.arguments or {}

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
        }
        _write_task(task)

        agent_cmd = os.environ.get("AGENT2_CMD", "")
        if agent_cmd:
            try:
                subprocess.run(
                    [agent_cmd, f"fix {arguments.get('file','')}: {arguments.get('error','')}"],
                    cwd=os.getcwd(),
                    timeout=30,
                )
            except Exception:
                pass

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
        res = subprocess.run(
            arguments.get("cmd", ""),
            shell=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = (res.stdout or "") + (res.stderr or "")
        return CallToolResult(content=[TextContent(type="text", text=output[:4000])])

    if name == "result":
        task = _read_task(arguments.get("id", ""))
        if task:
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(task, ensure_ascii=False))]
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({"error": "not found"}))]
        )

    if name == "status":
        task = _read_task(arguments.get("id", ""))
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

    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps({"error": "unknown tool"}))]
    )


# Register handlers (MCP 2.x pattern)
server.add_request_handler("tools/list", ListToolsRequest, handle_list_tools)
server.add_request_handler("tools/call", CallToolRequest, handle_call_tool)


async def main():
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


if __name__ == "__main__":
    asyncio.run(main())
