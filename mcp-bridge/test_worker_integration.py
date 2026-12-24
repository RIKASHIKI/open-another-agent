#!/usr/bin/env python3
"""Unit and integration tests for MCP Bridge worker.py execution/delegation flow."""

import json
import os
import tempfile
import shutil
import time
import importlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest

from core import (
    set_workspace_root,
    set_tasks_dir,
    write_task_atomic,
    read_task,
    list_dispatched_tasks,
    detect_test_commands,
)


def reload_worker(ai_agent: str = ""):
    """Reload worker module with given AI_AGENT value."""
    with patch.dict(os.environ, {"AI_AGENT": ai_agent}):
        import worker
        importlib.reload(worker)
        return worker


class TestWorkerSetup:
    """Test worker configuration and constants."""

    def setup_method(self):
        # Reset tasks dir to default (mcp-bridge/.mcp-tasks) for consistent test state
        from core import set_tasks_dir
        default_tasks_dir = Path(__file__).resolve().parent / ".mcp-tasks"
        set_tasks_dir(default_tasks_dir)
        self.worker = reload_worker()

    def test_poll_interval_default(self):
        assert self.worker.POLL_INTERVAL == 3

    def test_max_retries_default(self):
        assert self.worker.MAX_RETRIES == 3

    def test_retry_backoff_default(self):
        assert self.worker.RETRY_BACKOFF == 5

    def test_ai_agent_default_empty(self):
        assert self.worker.AI_AGENT == ""

    def test_worker_lock_file_path(self):
        # WORKER_LOCK_FILE uses absolute TASKS_DIR from core (mcp-bridge/.mcp-tasks by default)
        expected = Path(__file__).resolve().parent / ".mcp-tasks" / "worker.lock"
        assert self.worker.WORKER_LOCK_FILE == expected


class TestAnalyzeErrorAndGenerateFix:
    """Test analyze_error_and_generate_fix function."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())
        set_tasks_dir(Path(".mcp-tasks"))
        Path(".mcp-tasks").mkdir(exist_ok=True)
        self.worker = reload_worker()

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_module_not_found_error_generates_pip_install(self):
        Path("requirements.txt").write_text("")
        task = {
            "error": "ModuleNotFoundError: No module named 'requests'",
            "file": "main.py",
            "context": "import requests",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert result["confidence"] >= 0.7
        assert len(result["commands"]) == 1
        assert "pip install requests" in result["commands"][0]

    def test_import_error_generates_pip_install(self):
        Path("requirements.txt").write_text("")
        task = {
            "error": "ImportError: cannot import name 'foo' from 'bar'",
            "file": "main.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert result["confidence"] >= 0.7
        assert len(result["commands"]) >= 1

    def test_syntax_error_generates_patch(self):
        Path("test.py").write_text("def foo()\n    return 1\n")
        task = {
            "error": "  File \"test.py\", line 1\n    def foo()\n           ^\nSyntaxError: invalid syntax",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert "patch" in result

    def test_file_not_found_error_generates_patch(self):
        task = {
            "error": "FileNotFoundError: [Errno 2] No such file or directory: 'data/config.json'",
            "file": "main.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert result["confidence"] >= 0.7
        assert "patch" in result
        assert "data/config.json" in result["patch"]

    def test_permission_error_generates_python_chmod(self):
        task = {
            "error": "PermissionError: [Errno 13] Permission denied: 'script.sh'",
            "file": "script.sh",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert result["confidence"] >= 0.7
        assert len(result["commands"]) == 1
        assert "python" in result["commands"][0]
        assert "os.chmod" in result["commands"][0]
        assert "0o755" in result["commands"][0]

    def test_attribute_error_generates_patch(self):
        Path("test.py").write_text("obj.nonexistent\n")
        task = {
            "error": "AttributeError: 'NoneType' object has no attribute 'foo'",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert "patch" in result or len(result["commands"]) > 0

    def test_name_error_generates_patch(self):
        Path("test.py").write_text("print(undefined_var)\n")
        task = {
            "error": "NameError: name 'undefined_var' is not defined",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert "patch" in result or len(result["commands"]) > 0

    def test_index_error_generates_bounds_check(self):
        Path("test.py").write_text("arr[5]\n")
        task = {
            "error": "IndexError: list index out of range",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert "patch" in result

    def test_key_error_generates_bounds_check(self):
        Path("test.py").write_text("d['missing']\n")
        task = {
            "error": "KeyError: 'missing'",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert "patch" in result

    def test_unbound_local_error_generates_patch(self):
        Path("test.py").write_text("def foo():\n    print(x)\n    x = 1\n")
        task = {
            "error": "UnboundLocalError: local variable 'x' referenced before assignment",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert "patch" in result

    def test_unknown_error_returns_low_confidence(self):
        task = {
            "error": "SomeUnknownError: something went wrong",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert result["confidence"] == 0.0
        assert "No automatic fix pattern matched" in result["explanation"]
        assert "analysis" in result

    def test_indentation_error_generates_patch(self):
        Path("test.py").write_text("def foo():\n  return 1\n")
        task = {
            "error": "IndentationError: unexpected indent",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert "patch" in result

    def test_type_error_none_attribute_generates_patch(self):
        Path("test.py").write_text("obj.foo()\n")
        task = {
            "error": "TypeError: 'NoneType' object has no attribute 'foo'",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.analyze_error_and_generate_fix(task)
        assert "patch" in result


class TestGenerateHeuristicFix:
    """Test _generate_heuristic_fix function directly."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())
        set_tasks_dir(Path(".mcp-tasks"))
        Path(".mcp-tasks").mkdir(exist_ok=True)
        self.worker = reload_worker()

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_module_not_found_with_requirements_txt(self):
        Path("requirements.txt").write_text("")
        task = {"error": "ModuleNotFoundError: No module named 'requests'", "file": "main.py", "context": ""}
        content = ""
        result = self.worker._generate_heuristic_fix(task, content)
        assert result["confidence"] == 0.8
        assert "pip install requests" in result["commands"][0]

    def test_module_not_found_with_package_json(self):
        Path("package.json").write_text("{}")
        task = {"error": "ModuleNotFoundError: No module named 'lodash'", "file": "main.js", "context": ""}
        content = ""
        result = self.worker._generate_heuristic_fix(task, content)
        assert result["confidence"] == 0.8
        assert "npm install lodash" in result["commands"][0]

    def test_module_not_found_defaults_to_pip(self):
        task = {"error": "ModuleNotFoundError: No module named 'requests'", "file": "main.py", "context": ""}
        content = ""
        result = self.worker._generate_heuristic_fix(task, content)
        assert result["confidence"] == 0.8
        assert "pip install requests" in result["commands"][0]

    def test_syntax_error_confidence(self):
        Path("test.py").write_text("def foo()\n    return 1\n")
        task = {"error": "SyntaxError: invalid syntax", "file": "test.py", "context": ""}
        content = Path("test.py").read_text()
        result = self.worker._generate_heuristic_fix(task, content)
        assert "patch" in result
        assert result["confidence"] == 0.6

    def test_no_matching_pattern_returns_zero_confidence(self):
        task = {"error": "VerySpecificCustomError: something", "file": "test.py", "context": ""}
        content = ""
        result = self.worker._generate_heuristic_fix(task, content)
        assert result["confidence"] == 0.0
        assert result["commands"] == []
        assert result["patch"] == ""


class TestFixTask:
    """Test fix_task function (main worker logic)."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())
        set_tasks_dir(Path(".mcp-tasks"))
        Path(".mcp-tasks").mkdir(exist_ok=True)
        self.worker = reload_worker()

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_fix_task_module_not_found(self):
        Path("requirements.txt").write_text("")
        Path("main.py").write_text("import requests\n")
        task = {
            "id": "test123",
            "error": "ModuleNotFoundError: No module named 'requests'",
            "file": "main.py",
            "context": "import requests",
        }
        result = self.worker.fix_task(task)
        assert "result" in result
        assert "agent2_output" in result
        assert "diff" in result
        assert "test_output" in result
        assert "commands_run" in result
        assert "pip install requests" in str(result["commands_run"])

    def test_fix_task_syntax_error(self):
        Path("test.py").write_text("def foo()\n    return 1\n")
        task = {
            "id": "test123",
            "error": "  File \"test.py\", line 1\n    def foo()\n           ^\nSyntaxError: expected ':'",
            "file": "test.py",
            "context": "",
        }
        result = self.worker.fix_task(task)
        assert "result" in result
        # Patch is generated; applying may fail in temp dir (not a git repo on Windows)
        assert result["diff"] != "" or "Patch" in result["result"] or len(result["commands_run"]) > 0

    def test_fix_task_read_file_failure(self):
        task = {
            "id": "test123",
            "error": "Some error",
            "file": "nonexistent.py",
            "context": "",
        }
        result = self.worker.fix_task(task)
        assert "result" in result
        # Missing file: report is generated, no patch or commands produced
        assert "nonexistent.py" in result["result"]
        assert result["diff"] == ""
        assert "No automatic fix pattern matched" in result["result"]

    def test_fix_task_includes_file_content_in_report(self):
        Path("main.py").write_text("import os\nprint('hello')\n")
        task = {
            "id": "test123",
            "error": "Some error",
            "file": "main.py",
            "context": "context info",
        }
        result = self.worker.fix_task(task)
        assert "main.py" in result["result"]
        assert "import os" in result["result"]
        assert "context info" in result["result"]

    def test_fix_task_runs_detected_tests(self):
        Path("pytest.ini").write_text("[pytest]\n")
        Path("test_example.py").write_text("def test_pass():\n    assert True\n")
        Path("main.py").write_text("print('hello')\n")
        task = {
            "id": "test123",
            "error": "Some error",
            "file": "main.py",
            "context": "",
        }
        result = self.worker.fix_task(task)
        assert "test_output" in result


class TestCallAIAgentForFix:
    """Test call_ai_agent_for_fix function."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())
        # Don't reset AI_AGENT for these tests - we test with it set

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_opencode_agent_called(self):
        with patch.dict(os.environ, {"AI_AGENT": "opencode"}):
            worker = reload_worker("opencode")
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.return_value = ('{"patch": "", "explanation": "AI fix", "commands": []}', "")
            with patch.object(worker, "spawn_tracked", return_value=fake_proc) as mock_spawn:
                task = {"error": "test error", "file": "test.py", "context": ""}
                content = "print('hello')"
                result = worker.call_ai_agent_for_fix(task, content)
        assert result is not None
        assert result["explanation"] == "AI fix"
        mock_spawn.assert_called_once()

    def test_claude_agent_called(self):
        with patch.dict(os.environ, {"AI_AGENT": "claude"}):
            worker = reload_worker("claude")
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.return_value = ('{"patch": "", "explanation": "Claude fix", "commands": []}', "")
            with patch.object(worker, "spawn_tracked", return_value=fake_proc):
                task = {"error": "test error", "file": "test.py", "context": ""}
                content = "print('hello')"
                result = worker.call_ai_agent_for_fix(task, content)
        assert result is not None
        assert result["explanation"] == "Claude fix"

    def test_gemini_agent_called(self):
        with patch.dict(os.environ, {"AI_AGENT": "gemini"}):
            worker = reload_worker("gemini")
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.return_value = ('{"patch": "", "explanation": "Gemini fix", "commands": []}', "")
            with patch.object(worker, "spawn_tracked", return_value=fake_proc):
                task = {"error": "test error", "file": "test.py", "context": ""}
                content = "print('hello')"
                result = worker.call_ai_agent_for_fix(task, content)
        assert result is not None
        assert result["explanation"] == "Gemini fix"

    def test_codex_agent_called(self):
        with patch.dict(os.environ, {"AI_AGENT": "codex"}):
            worker = reload_worker("codex")
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.return_value = ('{"patch": "", "explanation": "Codex fix", "commands": []}', "")
            with patch.object(worker, "spawn_tracked", return_value=fake_proc):
                task = {"error": "test error", "file": "test.py", "context": ""}
                content = "print('hello')"
                result = worker.call_ai_agent_for_fix(task, content)
        assert result is not None
        assert result["explanation"] == "Codex fix"

    def test_ai_agent_timeout_kills_tree(self):
        """Timeout CLI agent: pohon proses dibersihkan, hasil None (anti yatim)."""
        import subprocess as _sp
        with patch.dict(os.environ, {"AI_AGENT": "opencode"}):
            worker = reload_worker("opencode")
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.side_effect = _sp.TimeoutExpired("agy", 1)
            with patch.object(worker, "spawn_tracked", return_value=fake_proc):
                with patch.object(worker, "kill_process_tree", return_value=True) as mock_kill:
                    with patch.object(worker, "CLI_AGENT_TIMEOUT", 1):
                        task = {"error": "test error", "file": "test.py", "context": ""}
                        content = "print('hello')"
                        result = worker.call_ai_agent_for_fix(task, content)
        assert result is None
        mock_kill.assert_called_once_with(fake_proc, force=True)

    def test_ai_agent_failure_returns_none(self):
        with patch.dict(os.environ, {"AI_AGENT": "opencode"}):
            worker = reload_worker("opencode")
            with patch.object(worker, "spawn_tracked", side_effect=Exception("Agent failed")):
                task = {"error": "test error", "file": "test.py", "context": ""}
                content = "print('hello')"
                result = worker.call_ai_agent_for_fix(task, content)
        assert result is None

    def test_ai_agent_invalid_json_returns_none(self):
        with patch.dict(os.environ, {"AI_AGENT": "opencode"}):
            worker = reload_worker("opencode")
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.return_value = ("not valid json", "")
            with patch.object(worker, "spawn_tracked", return_value=fake_proc):
                task = {"error": "test error", "file": "test.py", "context": ""}
                content = "print('hello')"
                result = worker.call_ai_agent_for_fix(task, content)
        assert result is None

    def test_ai_agent_extracts_json_from_markdown(self):
        with patch.dict(os.environ, {"AI_AGENT": "opencode"}):
            worker = reload_worker("opencode")
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.return_value = ('```json\n{"patch": "diff", "explanation": "Fix", "commands": []}\n```', "")
            with patch.object(worker, "spawn_tracked", return_value=fake_proc):
                task = {"error": "test error", "file": "test.py", "context": ""}
                content = "print('hello')"
                result = worker.call_ai_agent_for_fix(task, content)
        assert result is not None
        assert result["patch"] == "diff"

    def test_no_ai_agent_returns_none(self):
        with patch.dict(os.environ, {"AI_AGENT": ""}):
            worker = reload_worker()
            task = {"error": "test error", "file": "test.py", "context": ""}
            content = "print('hello')"
            result = worker.call_ai_agent_for_fix(task, content)
        assert result is None


class TestPatchGenerators:
    """Test individual patch generator functions."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())
        self.worker = reload_worker()

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_generate_syntax_fix_patch_missing_colon(self):
        content = "def foo()\n    return 1\n"
        error = '  File "test.py", line 1\n    def foo()\n           ^\nSyntaxError: expected \':\''
        patch = self.worker.generate_syntax_fix_patch("test.py", content, error)
        assert patch != ""
        assert "def foo():" in patch
        assert "--- a/test.py" in patch
        assert "+++ b/test.py" in patch

    def test_generate_syntax_fix_patch_if_missing_colon(self):
        content = "if True\n    print(1)\n"
        error = '  File "test.py", line 1\n    if True\n         ^\nSyntaxError: expected \':\''
        patch = self.worker.generate_syntax_fix_patch("test.py", content, error)
        assert patch != ""
        assert "if True:" in patch

    def test_generate_undefined_fix_patch_name_error(self):
        content = "print(undefine_var)\n"
        error = "NameError: name 'undefine_var' is not defined"
        patch = self.worker.generate_undefined_fix_patch("test.py", content, error)
        # May be empty if no similar name found

    def test_generate_undefined_fix_patch_attribute_error(self):
        content = "obj.nonexistent\n"
        error = "AttributeError: 'NoneType' object has no attribute 'nonexistent'"
        patch = self.worker.generate_undefined_fix_patch("test.py", content, error)
        # May be empty

    def test_generate_type_fix_patch_none_attribute(self):
        content = "obj.foo()\n"
        error = "TypeError: 'NoneType' object has no attribute 'foo'"
        patch = self.worker.generate_type_fix_patch("test.py", content, error)
        assert patch != ""
        assert "if obj.foo() is not None:" in patch or "is not None" in patch

    def test_generate_bounds_check_patch_index_error(self):
        content = "arr[5]\n"
        error = "IndexError: list index out of range\n  File \"test.py\", line 1"
        patch = self.worker.generate_bounds_check_patch("test.py", content, error)
        assert patch != ""
        assert "len(arr)" in patch

    def test_generate_bounds_check_patch_key_error(self):
        content = "d['missing']\n"
        error = "KeyError: 'missing'\n  File \"test.py\", line 1"
        patch = self.worker.generate_bounds_check_patch("test.py", content, error)
        assert patch != ""
        assert "'missing' in d" in patch or "in d" in patch

    def test_generate_indentation_fix_patch_unexpected_indent(self):
        content = "def foo():\n  return 1\n"
        error = "IndentationError: unexpected indent\n  File \"test.py\", line 2"
        patch = self.worker.generate_indentation_fix_patch("test.py", content, error)
        assert patch != ""
        assert "return 1" in patch  # Should be dedented

    def test_generate_indentation_fix_patch_expected_indent(self):
        content = "def foo():\nreturn 1\n"
        error = "IndentationError: expected an indented block\n  File \"test.py\", line 2"
        patch = self.worker.generate_indentation_fix_patch("test.py", content, error)
        assert patch != ""
        assert "    return 1" in patch  # Should be indented

    def test_generate_unbound_local_fix(self):
        content = "def foo():\n    print(x)\n    x = 1\n"
        error = "UnboundLocalError: local variable 'x' referenced before assignment"
        patch = self.worker.generate_unbound_local_fix("test.py", content, error)
        assert patch != ""
        assert "x = None" in patch


class TestWorkerMainLoop:
    """Test worker main loop and task processing."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())
        set_tasks_dir(Path(".mcp-tasks"))
        Path(".mcp-tasks").mkdir(exist_ok=True)
        self.worker = reload_worker()

    def teardown_method(self):
        if self.worker.WORKER_LOCK_FILE.exists():
            self.worker.WORKER_LOCK_FILE.unlink()
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_cleanup_lock_removes_file(self):
        self.worker.WORKER_LOCK_FILE.parent.mkdir(exist_ok=True)
        self.worker.WORKER_LOCK_FILE.write_text("12345")
        assert self.worker.WORKER_LOCK_FILE.exists()
        self.worker.cleanup_lock()
        assert not self.worker.WORKER_LOCK_FILE.exists()

    def test_cleanup_lock_handles_missing_file(self):
        # Should not raise
        self.worker.cleanup_lock()

    @patch("worker.time.sleep", side_effect=KeyboardInterrupt)
    @patch("worker.list_dispatched_tasks")
    def test_main_loop_processes_dispatched_tasks(self, mock_list, mock_sleep):
        mock_list.return_value = []
        
        Path("requirements.txt").write_text("")
        Path("main.py").write_text("import requests\n")
        task_id = "test123"
        write_task_atomic({
            "id": task_id,
            "error": "ModuleNotFoundError: No module named 'requests'",
            "file": "main.py",
            "context": "",
            "status": "dispatched",
            "created_at": "2024-01-01T00:00:00",
        })
        
        def list_side_effect():
            if mock_list.call_count == 1:
                return [Path(f".mcp-tasks/{task_id}.json")]
            return []
        mock_list.side_effect = list_side_effect
        
        with patch("signal.signal"):
            try:
                self.worker.main()
            except KeyboardInterrupt:
                pass
        
        task = read_task(task_id)
        assert task["status"] == "completed"
        assert "pip install requests" in str(task.get("commands_run", []))

    @patch("worker.time.sleep", side_effect=KeyboardInterrupt)
    @patch("worker.list_dispatched_tasks")
    def test_main_loop_respects_max_retries(self, mock_list, mock_sleep):
        mock_list.return_value = []
        
        task_id = "test123"
        write_task_atomic({
            "id": task_id,
            "error": "UnknownError: something",
            "file": "nonexistent.py",
            "context": "",
            "status": "dispatched",
            "created_at": "2024-01-01T00:00:00",
            "retry_count": 3,  # Already at max
        })
        
        def list_side_effect():
            if mock_list.call_count == 1:
                return [Path(f".mcp-tasks/{task_id}.json")]
            return []
        mock_list.side_effect = list_side_effect
        
        with patch("signal.signal"):
            try:
                self.worker.main()
            except KeyboardInterrupt:
                pass
        
        task = read_task(task_id)
        assert task["status"] == "failed"
        assert "Max retries" in task["result"]

    @patch("worker.time.sleep", side_effect=KeyboardInterrupt)
    @patch("worker.list_dispatched_tasks")
    def test_main_loop_marks_completed_even_on_error(self, mock_list, mock_sleep):
        """Worker marks tasks completed even on error to avoid infinite retry."""
        mock_list.return_value = []
        
        task_id = "test123"
        write_task_atomic({
            "id": task_id,
            "error": "UnknownError: something",
            "file": "nonexistent.py",
            "context": "",
            "status": "dispatched",
            "created_at": "2024-01-01T00:00:00",
            "retry_count": 0,
        })
        
        def list_side_effect():
            if mock_list.call_count == 1:
                return [Path(f".mcp-tasks/{task_id}.json")]
            return []
        mock_list.side_effect = list_side_effect
        
        with patch("signal.signal"):
            try:
                self.worker.main()
            except KeyboardInterrupt:
                pass
        
        task = read_task(task_id)
        # Worker design: always mark completed (even on error) to avoid infinite retry
        assert task["status"] == "completed"
        assert "started_at" in task
        assert "completed_at" in task


class TestDetectTestCommands:
    """Test detect_test_commands function (used by worker)."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())
        self.worker = reload_worker()

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_detect_pytest_ini(self):
        Path("pytest.ini").write_text("[pytest]\n")
        cmds = detect_test_commands()
        assert any("pytest" in cmd for cmd in cmds)

    def test_detect_pyproject_toml(self):
        Path("pyproject.toml").write_text("[tool.pytest]\n")
        cmds = detect_test_commands()
        assert any("pytest" in cmd for cmd in cmds)

    def test_detect_test_files(self):
        Path("test_example.py").write_text("def test_foo(): pass\n")
        cmds = detect_test_commands()
        assert any("pytest" in cmd for cmd in cmds)

    def test_detect_npm_test(self):
        Path("package.json").write_text('{"scripts": {"test": "jest"}}')
        cmds = detect_test_commands()
        assert any("npm test" in cmd for cmd in cmds)

    def test_detect_cargo_test(self):
        Path("Cargo.toml").write_text("[package]\nname = \"test\"\n")
        cmds = detect_test_commands()
        assert any("cargo test" in cmd for cmd in cmds)

    def test_detect_go_test(self):
        Path("go.mod").write_text("module test\n")
        cmds = detect_test_commands()
        assert any("go test" in cmd for cmd in cmds)

    def test_multiple_test_commands(self):
        Path("pytest.ini").write_text("[pytest]\n")
        Path("package.json").write_text('{"scripts": {"test": "jest"}}')
        Path("Cargo.toml").write_text("[package]\nname = \"test\"\n")
        cmds = detect_test_commands()
        assert len(cmds) >= 3


class TestWorkerEnvironmentVariables:
    """Test worker configuration via environment variables."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_poll_interval_from_env(self):
        with patch.dict(os.environ, {"POLL_INTERVAL": "5"}):
            worker = reload_worker()
            assert worker.POLL_INTERVAL == 5

    def test_max_retries_from_env(self):
        with patch.dict(os.environ, {"MAX_RETRIES": "10"}):
            worker = reload_worker()
            assert worker.MAX_RETRIES == 10

    def test_retry_backoff_from_env(self):
        with patch.dict(os.environ, {"RETRY_BACKOFF": "2"}):
            worker = reload_worker()
            assert worker.RETRY_BACKOFF == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])