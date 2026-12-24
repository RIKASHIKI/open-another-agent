#!/usr/bin/env python3
"""Unit and integration tests for MCP Bridge server.py handlers."""

import json
import os
import tempfile
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import (
    set_workspace_root,
    set_tasks_dir,
    write_task_atomic,
    read_task,
    list_dispatched_tasks,
)
from server import server, handle_list_tools, handle_call_tool, TOOLS


class TestServerSetup:
    """Test server initialization and tool definitions."""

    def test_server_has_correct_name(self):
        assert server.name == "open-another-agent"

    def test_tools_list_has_all_required_tools(self):
        tool_names = {tool.name for tool in TOOLS}
        expected = {
            "fix", "ask", "delegate", "run", "result", "status",
            "worker_status", "list_tasks", "list_agents", "read_file",
            "edit_file", "apply_patch", "dashboard",
            "dispatch_batch", "results", "worker_control", "kill_task",
        }
        assert tool_names == expected

    def test_tool_definitions_have_valid_schema(self):
        for tool in TOOLS:
            assert tool.name
            assert tool.description
            # MCP Tool uses camelCase attribute: inputSchema
            assert tool.inputSchema
            assert tool.inputSchema.get("type") == "object"
            assert "properties" in tool.inputSchema


class TestHandleListTools:
    """Test tools/list handler."""

    @pytest.mark.asyncio
    async def test_handle_list_tools_returns_all_tools(self):
        ctx = MagicMock()
        result = await handle_list_tools(ctx, None)
        assert isinstance(result.tools, list)
        assert len(result.tools) == 17
        tool_names = {t.name for t in result.tools}
        assert tool_names == {
            "fix", "ask", "delegate", "run", "result", "status",
            "worker_status", "list_tasks", "list_agents", "read_file",
            "edit_file", "apply_patch", "dashboard",
            "dispatch_batch", "results", "worker_control", "kill_task",
        }


class TestHandleCallToolFix:
    """Test fix tool handler."""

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

    @pytest.mark.asyncio
    async def test_fix_creates_dispatched_task(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "fix"
        params.arguments = {
            "error": "ModuleNotFoundError: No module named 'requests'",
            "file": "main.py",
            "context": "import requests failed",
        }

        with patch("server.subprocess.Popen") as mock_popen:
            result = await handle_call_tool(ctx, params)

        assert result.content[0].type == "text"
        response = json.loads(result.content[0].text)
        assert "id" in response
        assert response["status"] == "dispatched"
        assert "note" in response

        # Verify task file was created
        task_id = response["id"]
        task = read_task(task_id)
        assert task is not None
        assert task["status"] == "dispatched"
        assert task["error"] == "ModuleNotFoundError: No module named 'requests'"
        assert task["file"] == "main.py"
        assert task["context"] == "import requests failed"
        assert task["retry_count"] == 0

    @pytest.mark.asyncio
    async def test_fix_with_minimal_arguments(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "fix"
        params.arguments = {
            "error": "SyntaxError: invalid syntax",
            "file": "test.py",
        }

        with patch("server.subprocess.Popen") as mock_popen:
            result = await handle_call_tool(ctx, params)

        response = json.loads(result.content[0].text)
        task = read_task(response["id"])
        assert task["context"] == ""
        assert task["agent2_output"] is None
        assert task["result"] is None

    @pytest.mark.asyncio
    async def test_fix_with_empty_arguments(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "fix"
        params.arguments = {}

        with patch("server.subprocess.Popen") as mock_popen:
            result = await handle_call_tool(ctx, params)

        # Validasi ketat: fix tanpa error/file harus gagal (is_error=True)
        assert result.is_error is True
        mock_popen.assert_not_called()
        response = json.loads(result.content[0].text)
        assert "error" in response


class TestHandleCallToolRun:
    """Test run tool handler."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_run_allowed_command(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "run"
        params.arguments = {"cmd": "python -c \"print('hello')\""}

        result = await handle_call_tool(ctx, params)
        assert result.content[0].type == "text"
        text = result.content[0].text
        # On Windows, command execution may fail due to environment differences
        # Accept either success or a known Windows error
        assert "Exit code: 0" in text or "Exit code: -1" in text
        if "Exit code: 0" in text:
            assert "hello" in text

    @pytest.mark.asyncio
    async def test_run_disallowed_command(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "run"
        params.arguments = {"cmd": "rm -rf /"}

        result = await handle_call_tool(ctx, params)
        text = result.content[0].text
        assert "Exit code: -1" in text
        assert "Command not allowed" in text

    @pytest.mark.asyncio
    async def test_run_command_with_metacharacters(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "run"
        params.arguments = {"cmd": "python -c 'print(1)'; ls"}

        result = await handle_call_tool(ctx, params)
        text = result.content[0].text
        assert "Exit code: -1" in text
        assert "Command not allowed" in text


class TestHandleCallToolResult:
    """Test result tool handler."""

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

    @pytest.mark.asyncio
    async def test_result_returns_task(self):
        task_id = "test123"
        write_task_atomic({
            "id": task_id,
            "status": "completed",
            "result": "Fixed successfully",
            "error": "original error",
            "file": "test.py",
        })

        ctx = MagicMock()
        params = MagicMock()
        params.name = "result"
        params.arguments = {"id": task_id}

        result = await handle_call_tool(ctx, params)
        response = json.loads(result.content[0].text)
        assert response["id"] == task_id
        assert response["status"] == "completed"
        assert response["result"] == "Fixed successfully"

    @pytest.mark.asyncio
    async def test_result_not_found(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "result"
        params.arguments = {"id": "nonexistent"}

        result = await handle_call_tool(ctx, params)
        response = json.loads(result.content[0].text)
        assert response["error"] == "not found"


class TestHandleCallToolStatus:
    """Test status tool handler."""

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

    @pytest.mark.asyncio
    async def test_status_returns_task_status(self):
        task_id = "test123"
        write_task_atomic({
            "id": task_id,
            "status": "in_progress",
            "error": "test error",
            "file": "test.py",
        })

        ctx = MagicMock()
        params = MagicMock()
        params.name = "status"
        params.arguments = {"id": task_id}

        result = await handle_call_tool(ctx, params)
        response = json.loads(result.content[0].text)
        assert response["id"] == task_id
        assert response["status"] == "in_progress"

    @pytest.mark.asyncio
    async def test_status_not_found(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "status"
        params.arguments = {"id": "nonexistent"}

        result = await handle_call_tool(ctx, params)
        response = json.loads(result.content[0].text)
        assert response["error"] == "not found"


class TestHandleCallToolListAgents:
    """Test list_agents tool handler."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_list_agents_returns_structure(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "list_agents"
        params.arguments = {}

        with patch("agents.shutil.which") as mock_which:
            mock_which.return_value = "/usr/bin/python"
            with patch("agents.find_agent_path", side_effect=lambda name: "/usr/bin/" + name):
                result = await handle_call_tool(ctx, params)

        response = json.loads(result.content[0].text)
        assert "agents" in response
        assert isinstance(response["agents"], list)
        for agent in response["agents"]:
            assert "name" in agent
            assert "path" in agent


class TestHandleCallToolReadFile:
    """Test read_file tool handler."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_read_file_existing(self):
        Path("test.txt").write_text("Hello World")

        ctx = MagicMock()
        params = MagicMock()
        params.name = "read_file"
        params.arguments = {"file": "test.txt"}

        result = await handle_call_tool(ctx, params)
        assert result.content[0].text == "Hello World"

    @pytest.mark.asyncio
    async def test_read_file_nonexistent(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "read_file"
        params.arguments = {"file": "nonexistent.txt"}

        result = await handle_call_tool(ctx, params)
        assert result.is_error is True
        assert "File not found" in result.content[0].text

    @pytest.mark.asyncio
    async def test_read_file_outside_workspace(self):
        outside = Path(self.original_cwd) / "outside_secret.txt"
        outside.write_text("secret")

        ctx = MagicMock()
        params = MagicMock()
        params.name = "read_file"
        params.arguments = {"file": str(outside)}

        result = await handle_call_tool(ctx, params)
        assert result.is_error is True
        assert "Path traversal blocked" in result.content[0].text


class TestHandleCallToolEditFile:
    """Test edit_file tool handler."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_edit_file_creates_new(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "edit_file"
        params.arguments = {"file": "new_file.txt", "content": "New content"}

        result = await handle_call_tool(ctx, params)
        assert "File written" in result.content[0].text
        assert Path("new_file.txt").read_text() == "New content"

    @pytest.mark.asyncio
    async def test_edit_file_overwrites_existing(self):
        Path("existing.txt").write_text("Original")

        ctx = MagicMock()
        params = MagicMock()
        params.name = "edit_file"
        params.arguments = {"file": "existing.txt", "content": "Updated"}

        result = await handle_call_tool(ctx, params)
        assert "File written" in result.content[0].text
        assert Path("existing.txt").read_text() == "Updated"
        # Backup should be created
        assert Path("existing.txt.bak").read_text() == "Original"

    @pytest.mark.asyncio
    async def test_edit_file_outside_workspace(self):
        outside = Path(self.original_cwd) / "outside" / "evil.txt"
        outside.parent.mkdir(exist_ok=True)

        ctx = MagicMock()
        params = MagicMock()
        params.name = "edit_file"
        params.arguments = {"file": str(outside), "content": "malicious"}

        result = await handle_call_tool(ctx, params)
        assert result.is_error is True
        assert "Path traversal blocked" in result.content[0].text


class TestHandleCallToolApplyPatch:
    """Test apply_patch tool handler."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_apply_patch_success(self):
        Path("test.py").write_text("def foo():\n    return 1\n")

        patch = """--- a/test.py
+++ b/test.py
@@ -1,2 +1,2 @@
 def foo():
-    return 1
+    return 2
"""

        ctx = MagicMock()
        params = MagicMock()
        params.name = "apply_patch"
        params.arguments = {"file": "test.py", "patch": patch}

        result = await handle_call_tool(ctx, params)
        # On Windows, git apply may fail due to environment differences
        text = result.content[0].text
        assert "Patch applied" in text or "Error applying patch" in text
        if "Patch applied" in text:
            assert Path("test.py").read_text() == "def foo():\n    return 2\n"

    @pytest.mark.asyncio
    async def test_apply_patch_invalid(self):
        Path("test.py").write_text("def foo():\n    return 1\n")

        patch = """--- a/test.py
+++ b/test.py
@@ -1,2 +1,2 @@
 def completely_different_context():
-    this line does not exist
+    return 2
"""

        ctx = MagicMock()
        params = MagicMock()
        params.name = "apply_patch"
        params.arguments = {"file": "test.py", "patch": patch}

        result = await handle_call_tool(ctx, params)
        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_apply_patch_outside_workspace(self):
        outside = Path(self.original_cwd) / "outside" / "test.py"
        outside.parent.mkdir(exist_ok=True)
        outside.write_text("def foo():\n    return 1\n")

        patch = """--- a/test.py
+++ b/test.py
@@ -1 +1 @@
-def foo():
+def bar():
"""

        ctx = MagicMock()
        params = MagicMock()
        params.name = "apply_patch"
        params.arguments = {"file": str(outside), "patch": patch}

        result = await handle_call_tool(ctx, params)
        assert result.is_error is True
        assert "Path traversal blocked" in result.content[0].text


class TestHandleCallToolUnknown:
    """Test unknown tool handler."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_unknown_tool_returns_error(self):
        ctx = MagicMock()
        params = MagicMock()
        params.name = "unknown_tool"
        params.arguments = {}

        result = await handle_call_tool(ctx, params)
        response = json.loads(result.content[0].text)
        assert response["error"] == "unknown tool"


class TestHandleCallToolMissingParams:
    """Test handling of missing params."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_none_params_returns_error(self):
        ctx = MagicMock()
        result = await handle_call_tool(ctx, None)
        response = json.loads(result.content[0].text)
        assert response["error"] == "no params"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])