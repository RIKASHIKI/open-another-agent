#!/usr/bin/env python3
"""Unit tests for MCP Bridge core functionality."""

import json
import os
import tempfile
import shutil
from pathlib import Path

import pytest

from core import (
    ALLOWED_COMMANDS,
    is_command_allowed,
    run_command_safe,
    read_file_safe,
    write_file_safe,
    write_task_atomic,
    read_task,
    list_dispatched_tasks,
    detect_test_commands,
    set_workspace_root,
    set_tasks_dir,
)


class TestPathTraversal:
    """Test path traversal protection."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        # Re-initialize WORKSPACE_ROOT for new cwd
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_read_file_within_workspace(self):
        """Reading file within workspace should work."""
        test_file = Path("test.txt")
        test_file.write_text("hello world")
        success, content = read_file_safe("test.txt")
        assert success
        assert content == "hello world"

    def test_read_file_outside_workspace_blocked(self):
        """Reading file outside workspace should be blocked."""
        # Create a file outside workspace
        outside_dir = Path(self.original_cwd) / "outside_test"
        outside_dir.mkdir(exist_ok=True)
        outside_file = outside_dir / "secret.txt"
        outside_file.write_text("secret")

        success, content = read_file_safe(str(outside_file))
        assert not success
        assert "Path traversal blocked" in content

    def test_write_file_outside_workspace_blocked(self):
        """Writing file outside workspace should be blocked."""
        outside_dir = Path(self.original_cwd) / "outside_test"
        outside_dir.mkdir(exist_ok=True)
        outside_file = outside_dir / "evil.txt"

        success, msg = write_file_safe(str(outside_file), "malicious")
        assert not success
        assert "Path traversal blocked" in msg

    def test_relative_path_traversal_blocked(self):
        """Relative path traversal (../) should be blocked."""
        success, content = read_file_safe("../outside_test/secret.txt")
        assert not success
        assert "Path traversal blocked" in content

    def test_absolute_path_outside_blocked(self):
        """Absolute path outside workspace should be blocked."""
        outside_file = Path(self.original_cwd) / "outside_test" / "secret.txt"
        success, content = read_file_safe(str(outside_file))
        assert not success
        assert "Path traversal blocked" in content


class TestCommandAllowlist:
    """Test command allowlist and dangerous character rejection."""

    def test_allowed_commands_pass(self):
        """Allowed commands should pass."""
        for cmd in ["python -c 'print(1)'", "pip install requests", "git status", "pytest"]:
            assert is_command_allowed(cmd), f"Command should be allowed: {cmd}"

    def test_disallowed_commands_blocked(self):
        """Disallowed commands should be blocked."""
        for cmd in ["rm -rf /", "curl evil.com", "wget http://bad", "powershell -c 'dir'"]:
            assert not is_command_allowed(cmd), f"Command should be blocked: {cmd}"

    def test_dangerous_metacharacters_blocked(self):
        """Commands with dangerous shell metacharacters should be blocked."""
        dangerous_cmds = [
            "python -c 'print(1)'; rm -rf /",
            "python -c 'print(1)' && rm -rf /",
            "python -c 'print(1)' || rm -rf /",
            "python -c 'print(1)' | cat",
            "echo hello > /tmp/out",
            "cat < /etc/passwd",
            "python -c 'print(1)' &",
            "python -c 'print(1)\nrm -rf /'",
            "python -c 'print(1)\rrm -rf /'",
        ]
        for cmd in dangerous_cmds:
            assert not is_command_allowed(cmd), f"Dangerous command should be blocked: {cmd}"

    def test_run_command_safe_executes_allowed(self):
        """run_command_safe should execute allowed commands."""
        code, output = run_command_safe("python -c \"print('hello')\"")
        assert code == 0
        assert "hello" in output

    def test_run_command_safe_blocks_disallowed(self):
        """run_command_safe should block disallowed commands."""
        code, output = run_command_safe("rm -rf /")
        assert code == -1
        assert "Command not allowed" in output

    def test_run_command_safe_blocks_metacharacters(self):
        """run_command_safe should block commands with metacharacters."""
        code, output = run_command_safe("python -c 'print(1)'; ls")
        assert code == -1
        assert "Command not allowed" in output


class TestAtomicWrite:
    """Test atomic write for task files."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_tasks_dir(Path(".mcp-tasks"))
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_write_task_atomic_creates_file(self):
        """write_task_atomic should create task file."""
        task = {"id": "test123", "status": "dispatched", "error": "test"}
        write_task_atomic(task)
        
        task_file = Path(".mcp-tasks/test123.json")
        assert task_file.exists()
        
        loaded = json.loads(task_file.read_text())
        assert loaded["id"] == "test123"
        assert loaded["status"] == "dispatched"

    def test_write_task_atomic_overwrites(self):
        """write_task_atomic should overwrite existing task."""
        task1 = {"id": "test123", "status": "dispatched", "data": "v1"}
        write_task_atomic(task1)
        
        task2 = {"id": "test123", "status": "completed", "data": "v2"}
        write_task_atomic(task2)
        
        loaded = json.loads(Path(".mcp-tasks/test123.json").read_text())
        assert loaded["status"] == "completed"
        assert loaded["data"] == "v2"

    def test_read_task_returns_none_for_missing(self):
        """read_task should return None for non-existent task."""
        result = read_task("nonexistent")
        assert result is None

    def test_list_dispatched_tasks_filters_correctly(self):
        """list_dispatched_tasks should only return dispatched tasks."""
        # Create tasks with different statuses
        tasks = [
            {"id": "1", "status": "dispatched", "created_at": "2024-01-01T00:00:00"},
            {"id": "2", "status": "in_progress", "created_at": "2024-01-01T00:00:01"},
            {"id": "3", "status": "completed", "created_at": "2024-01-01T00:00:02"},
            {"id": "4", "status": "dispatched", "created_at": "2024-01-01T00:00:03"},
        ]
        for task in tasks:
            write_task_atomic(task)
        
        dispatched = list_dispatched_tasks()
        assert len(dispatched) == 2
        assert dispatched[0].name == "1.json"
        assert dispatched[1].name == "4.json"


class TestFileOperations:
    """Test file read/write operations."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_read_file_safe_returns_content(self):
        """read_file_safe should return file content."""
        Path("test.txt").write_text("Hello World")
        success, content = read_file_safe("test.txt")
        assert success
        assert content == "Hello World"

    def test_read_file_safe_truncates_large_file(self):
        """read_file_safe should truncate large files."""
        large_content = "x" * 100000
        Path("large.txt").write_text(large_content)
        success, content = read_file_safe("large.txt", max_bytes=1000)
        assert success
        assert len(content) <= 1000 + 100  # content + truncation message
        assert "truncated" in content

    def test_write_file_safe_creates_backup(self):
        """write_file_safe should create backup of existing file."""
        Path("test.txt").write_text("original")
        success, msg = write_file_safe("test.txt", "new content")
        assert success
        assert Path("test.txt.bak").exists()
        assert Path("test.txt.bak").read_text() == "original"
        assert Path("test.txt").read_text() == "new content"

    def test_write_file_safe_creates_parent_dirs(self):
        """write_file_safe should create parent directories."""
        success, msg = write_file_safe("subdir/nested/file.txt", "content")
        assert success
        assert Path("subdir/nested/file.txt").read_text() == "content"


class TestDetectTestCommands:
    """Test test command detection."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir)
        set_workspace_root(Path.cwd())

    def teardown_method(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_detect_pytest(self):
        """Should detect pytest when pytest.ini exists."""
        Path("pytest.ini").write_text("[pytest]\n")
        cmds = detect_test_commands()
        assert any("pytest" in cmd for cmd in cmds)

    def test_detect_pytest_via_pyproject(self):
        """Should detect pytest when pyproject.toml exists."""
        Path("pyproject.toml").write_text("[tool.pytest]\n")
        cmds = detect_test_commands()
        assert any("pytest" in cmd for cmd in cmds)

    def test_detect_pytest_via_test_files(self):
        """Should detect pytest when test_*.py files exist."""
        Path("test_example.py").write_text("def test_foo(): pass\n")
        cmds = detect_test_commands()
        assert any("pytest" in cmd for cmd in cmds)

    def test_detect_npm_test(self):
        """Should detect npm test when package.json has test script."""
        pkg = {"scripts": {"test": "jest"}}
        Path("package.json").write_text(json.dumps(pkg))
        cmds = detect_test_commands()
        assert any("npm test" in cmd for cmd in cmds)

    def test_detect_cargo_test(self):
        """Should detect cargo test when Cargo.toml exists."""
        Path("Cargo.toml").write_text("[package]\nname = \"test\"\n")
        cmds = detect_test_commands()
        assert any("cargo test" in cmd for cmd in cmds)

    def test_detect_go_test(self):
        """Should detect go test when go.mod exists."""
        Path("go.mod").write_text("module test\n")
        cmds = detect_test_commands()
        assert any("go test" in cmd for cmd in cmds)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])