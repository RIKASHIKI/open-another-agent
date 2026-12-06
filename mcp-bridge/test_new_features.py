"""Tests untuk fitur baru: ask/delegate, worker_status, stale recovery,
is_error, dan MCP App dashboard.
"""

import json
import tempfile
import shutil
import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import sys
sys.path.insert(0, str(Path(__file__).parent))

from core import (
    set_workspace_root,
    set_tasks_dir,
    read_task,
    write_task_atomic,
    recover_stale_tasks,
    list_all_tasks,
)
from server import handle_call_tool, handle_list_resources, handle_read_resource, TOOLS


class Base:
    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())
        set_tasks_dir(Path(".mcp-tasks"))
        Path(".mcp-tasks").mkdir(exist_ok=True)

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _params(self, name, arguments=None):
        p = MagicMock()
        p.name = name
        p.arguments = arguments or {}
        return p


class TestAskDelegate(Base):
    @pytest.mark.asyncio
    async def test_delegate_creates_task_with_instruction(self):
        with patch("server.subprocess.Popen") as mock_popen:
            result = await handle_call_tool(None, self._params("delegate", {
                "instruction": "Update README.md dengan contoh penggunaan",
                "file": "README.md",
            }))
        assert result.is_error is not True
        resp = json.loads(result.content[0].text)
        task = read_task(resp["id"])
        assert task["type"] == "delegate"
        assert task["instruction"] == "Update README.md dengan contoh penggunaan"
        assert task["status"] == "dispatched"

    @pytest.mark.asyncio
    async def test_ask_requires_instruction(self):
        result = await handle_call_tool(None, self._params("ask", {}))
        assert result.is_error is True
        assert "instruction" in result.content[0].text

    @pytest.mark.asyncio
    async def test_delegate_spawns_registered_agent(self):
        with patch("server.subprocess.Popen") as mock_popen:
            with patch.dict(os.environ, {"AGENT2_CMD": "antigravity"}):
                await handle_call_tool(None, self._params("delegate", {
                    "instruction": "Review kode worker.py",
                }))
        argv = mock_popen.call_args[0][0]
        assert argv[0] == "agy"
        assert argv[1] == "-p"
        assert "Review kode worker.py" in argv[2]


class TestIsError(Base):
    @pytest.mark.asyncio
    async def test_read_file_nonexistent_is_error(self):
        result = await handle_call_tool(None, self._params("read_file", {"file": "nope.txt"}))
        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_result_unknown_id_is_error(self):
        result = await handle_call_tool(None, self._params("result", {"id": "zzz"}))
        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_edit_file_empty_file_is_error(self):
        result = await handle_call_tool(None, self._params("edit_file", {"content": "x"}))
        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_success_is_not_error(self):
        Path("ok.txt").write_text("hi")
        result = await handle_call_tool(None, self._params("read_file", {"file": "ok.txt"}))
        assert result.is_error is not True


class TestWorkerStatus(Base):
    @pytest.mark.asyncio
    async def test_worker_status_reports_tasks(self):
        write_task_atomic({
            "id": "t1", "type": "fix", "error": "e", "file": "f.py",
            "status": "completed", "created_at": datetime.now().isoformat(),
        })
        result = await handle_call_tool(None, self._params("worker_status"))
        resp = json.loads(result.content[0].text)
        assert "worker" in resp
        assert resp["tasks_by_status"].get("completed") == 1
        assert resp["total_tasks"] == 1
        assert "stale_timeout_seconds" in resp

    @pytest.mark.asyncio
    async def test_list_tasks_tool(self):
        write_task_atomic({
            "id": "t2", "type": "ask", "instruction": "apa ini?",
            "status": "dispatched", "created_at": datetime.now().isoformat(),
        })
        result = await handle_call_tool(None, self._params("list_tasks"))
        resp = json.loads(result.content[0].text)
        assert any(t["id"] == "t2" and t["type"] == "ask" for t in resp["tasks"])


class TestStaleRecovery(Base):
    def test_stale_in_progress_reset_to_dispatched(self):
        old = (datetime.now() - timedelta(seconds=1200)).isoformat()
        write_task_atomic({
            "id": "stale1", "type": "fix", "error": "e", "file": "f.py",
            "status": "in_progress", "started_at": old,
            "created_at": old, "retry_count": 0,
        })
        recovered = recover_stale_tasks(timeout=600)
        assert any(t["id"] == "stale1" for t in recovered)
        task = read_task("stale1")
        assert task["status"] == "dispatched"
        assert task["retry_count"] == 1
        assert "stale_reason" in task

    def test_fresh_in_progress_untouched(self):
        write_task_atomic({
            "id": "fresh", "type": "fix", "error": "e", "file": "f.py",
            "status": "in_progress", "started_at": datetime.now().isoformat(),
            "created_at": datetime.now().isoformat(), "retry_count": 0,
        })
        recovered = recover_stale_tasks(timeout=600)
        assert recovered == []
        assert read_task("fresh")["status"] == "in_progress"

    def test_stale_after_max_retries_fails(self):
        old = (datetime.now() - timedelta(seconds=1200)).isoformat()
        write_task_atomic({
            "id": "dead", "type": "fix", "error": "e", "file": "f.py",
            "status": "in_progress", "started_at": old,
            "created_at": old, "retry_count": 99,
        })
        recover_stale_tasks(timeout=600)
        assert read_task("dead")["status"] == "failed"

    def test_list_all_tasks_sorted(self):
        now = datetime.now()
        write_task_atomic({"id": "a", "status": "completed", "type": "fix",
                           "created_at": (now - timedelta(hours=1)).isoformat()})
        write_task_atomic({"id": "b", "status": "dispatched", "type": "ask",
                           "created_at": now.isoformat()})
        tasks = list_all_tasks()
        assert [t["id"] for t in tasks] == ["b", "a"]


class TestDashboardApp(Base):
    @pytest.mark.asyncio
    async def test_dashboard_tool_has_ui_meta(self):
        result = await handle_call_tool(None, self._params("dashboard"))
        assert result.meta is not None
        assert result.meta["ui"]["resourceUri"] == "ui://bridge/dashboard.html"

    @pytest.mark.asyncio
    async def test_resources_list_contains_dashboard(self):
        result = await handle_list_resources(None, None)
        assert any(str(r.uri) == "ui://bridge/dashboard.html" for r in result.resources)

    @pytest.mark.asyncio
    async def test_resources_read_returns_html(self):
        write_task_atomic({
            "id": "d1", "type": "fix", "error": "boom", "file": "x.py",
            "status": "dispatched", "created_at": datetime.now().isoformat(),
        })
        params = MagicMock()
        params.uri = "ui://bridge/dashboard.html"
        result = await handle_read_resource(None, params)
        html = result.contents[0].text
        assert "<html" in html
        assert "d1" in html
        assert "dispatched" in html
        assert result.contents[0].mime_type == "text/html"

    def test_dashboard_tool_registered(self):
        assert any(t.name == "dashboard" for t in TOOLS)


class TestWorkerInstructionTasks:
    """Worker harus menangani tugas ask/delegate tanpa heuristik bug-fix."""

    def test_analyze_general_task_returns_instruction(self):
        from worker import analyze_error_and_generate_fix
        with patch("worker.AI_AGENT", ""):
            with patch("worker.read_file_safe", return_value=(True, "print('x')")):
                fix = analyze_error_and_generate_fix({
                    "type": "ask",
                    "instruction": "Jelaskan isi file ini",
                    "file": "app.py",
                    "context": "",
                })
        assert fix["patch"] == ""
        assert "Jelaskan isi file ini" in fix["explanation"] or "Jelaskan isi file ini" in fix["analysis"]
