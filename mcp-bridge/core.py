#!/usr/bin/env python3
"""Core shared module for MCP Bridge - common utilities, security, and task management."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

# Workspace root for path traversal protection
# Use a module-level variable that can be overridden for testing
_WORKSPACE_ROOT = Path.cwd().resolve()


def get_workspace_root() -> Path:
    """Get the current workspace root (allows override for testing)."""
    return _WORKSPACE_ROOT


def set_workspace_root(path: Path) -> None:
    """Set the workspace root (for testing)."""
    global _WORKSPACE_ROOT
    _WORKSPACE_ROOT = path.resolve()


# Backward compatibility
WORKSPACE_ROOT = get_workspace_root()

# Allowlist untuk command yang aman
ALLOWED_COMMANDS = {
    "python", "python3", "pip", "pip3",
    "npm", "npx", "yarn", "pnpm",
    "cargo", "go", "make", "mvn", "gradle",
    "pytest", "jest", "vitest", "mocha",
    "git", "ls", "cat", "head", "tail", "grep", "find",
}

# Dangerous shell metacharacters to reject
DANGEROUS_CHARS = {';', '&', '|', '>', '<', '$', '`', '\n', '\r'}


def is_command_allowed(cmd: str) -> bool:
    """Check if command is in allowlist and doesn't contain dangerous characters."""
    # Reject dangerous shell metacharacters
    for char in DANGEROUS_CHARS:
        if char in cmd:
            return False
    
    parts = cmd.strip().split()
    if not parts:
        return False
    base = parts[0].lower()
    base = os.path.basename(base)
    return base in ALLOWED_COMMANDS


def run_command_safe(cmd: str, timeout: int = 120, cwd: str | None = None) -> tuple[int, str]:
    """Run command safely with allowlist check, using shell=False."""
    if not is_command_allowed(cmd):
        return -1, f"Command not allowed: {cmd[:50]} (allowed: {', '.join(sorted(ALLOWED_COMMANDS))})"
    
    try:
        # Parse command arguments properly across platforms
        # On Windows, shlex.split with posix=False doesn't handle double quotes well
        # Use a custom approach: split on spaces but respect quoted strings
        args = _parse_command(cmd)
        
        res = subprocess.run(
            args,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd or os.getcwd(),
        )
        return res.returncode, (res.stdout or "") + (res.stderr or "")
    except subprocess.TimeoutExpired:
        return -1, f"Timeout after {timeout}s"
    except Exception as e:
        return -1, f"Error: {e}"


def _parse_command(cmd: str) -> list[str]:
    """Parse command string into args, respecting quoted strings (cross-platform)."""
    # Use shlex with posix=True for proper quote handling, it works on Windows too
    # The posix parameter only affects some edge cases, posix=True is generally better
    return shlex.split(cmd, posix=True)


def _validate_path(file_path: str) -> Path | None:
    """Validate path is within workspace root to prevent path traversal."""
    try:
        p = Path(file_path).resolve()
        # Check if path is within workspace root
        if not p.is_relative_to(get_workspace_root()):
            return None
        return p
    except Exception:
        return None


def read_file_safe(file_path: str, max_bytes: int = 50000) -> tuple[bool, str]:
    """Read file with size limit and path traversal protection."""
    p = _validate_path(file_path)
    if p is None:
        return False, f"[Path traversal blocked: {file_path}]"
    if not p.exists():
        return False, f"[File not found: {file_path}]"
    if not p.is_file():
        return False, f"[Not a file: {file_path}]"
    try:
        content = p.read_text(encoding="utf-8", errors="replace")
        if len(content) > max_bytes:
            return True, content[:max_bytes] + f"\n... [truncated, total {len(content)} chars]"
        return True, content
    except Exception as e:
        return False, f"[Error reading file: {e}]"


def write_file_safe(file_path: str, content: str) -> tuple[bool, str]:
    """Write file with backup and path traversal protection."""
    p = _validate_path(file_path)
    if p is None:
        return False, f"[Path traversal blocked: {file_path}]"
    try:
        if p.exists():
            backup = p.with_suffix(p.suffix + ".bak")
            backup.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return True, "OK"
    except Exception as e:
        return False, str(e)


def _get_git_root() -> Path:
    """Find the git repository root."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(get_workspace_root()),
        )
        if res.returncode == 0 and res.stdout.strip():
            return Path(res.stdout.strip()).resolve()
    except Exception:
        pass
    return get_workspace_root()


def get_git_relative_path(file_path: str) -> str:
    """Get file path relative to git root for use in patches."""
    p = Path(file_path).resolve()
    git_root = _get_git_root()
    try:
        return str(p.relative_to(git_root)).replace("\\", "/")
    except ValueError:
        # If not under git root, use path relative to workspace root
        workspace = get_workspace_root()
        return str(p.relative_to(workspace)).replace("\\", "/")


def apply_patch_safe(file_path: str, patch: str) -> tuple[bool, str]:
    """Apply unified diff patch to file using git apply."""
    p = _validate_path(file_path)
    if p is None:
        return False, f"[Path traversal blocked: {file_path}]"
    try:
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", suffix=".patch", delete=False, newline="\n") as f:
            f.write(patch)
            patch_file = f.name
        # Use forward slashes for git apply on Windows
        patch_file_posix = patch_file.replace("\\", "/")
        # Run git apply from the git root to handle paths correctly
        git_root = _get_git_root()
        code, out = run_command_safe(f"git apply --whitespace=nowarn {patch_file_posix}", cwd=str(git_root))
        os.unlink(patch_file)
        if code == 0:
            return True, "Patch applied successfully"
        return False, out
    except Exception as e:
        return False, str(e)


# Task management
_TASKS_DIR = Path(".mcp-tasks")


def get_tasks_dir() -> Path:
    """Get the current tasks directory (allows override for testing)."""
    return _TASKS_DIR


def set_tasks_dir(path: Path) -> None:
    """Set the tasks directory (for testing)."""
    global _TASKS_DIR
    _TASKS_DIR = path


# Backward compatibility
TASKS_DIR = get_tasks_dir()


def _task_path(task_id: str) -> Path:
    return get_tasks_dir() / f"{task_id}.json"


def read_task(task_id: str) -> dict | None:
    """Read task JSON file."""
    p = _task_path(task_id)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def write_task_atomic(task: dict) -> None:
    """Write task JSON atomically using temp file + os.replace."""
    p = _task_path(task["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = p.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, p)


def list_dispatched_tasks() -> list[Path]:
    """List all dispatched task file paths, sorted by created_at (FIFO)."""
    tasks_dir = get_tasks_dir()
    if not tasks_dir.exists():
        return []
    tasks = []
    for p in tasks_dir.glob("*.json"):
        try:
            task = json.loads(p.read_text(encoding="utf-8"))
            if task.get("status") == "dispatched":
                tasks.append((p, task))
        except Exception:
            continue
    tasks.sort(key=lambda x: x[1].get("created_at", ""))
    return [p for p, _ in tasks]


def load_task(path: Path) -> dict:
    """Load task from file path."""
    return json.loads(path.read_text(encoding="utf-8"))


def detect_test_commands() -> list[str]:
    """Detect available test commands based on project files."""
    cmds = []
    # Windows doesn't have 'head', use PowerShell Select-Object or just limit output in Python
    if Path("pytest.ini").exists() or Path("pyproject.toml").exists() or list(Path(".").glob("test_*.py")):
        cmds.append("python -m pytest -x -v --tb=short")
    if Path("package.json").exists():
        # Check for test script
        try:
            pkg = json.loads(Path("package.json").read_text())
            if "scripts" in pkg and "test" in pkg["scripts"]:
                cmds.append("npm test")
        except Exception:
            pass
    if Path("Cargo.toml").exists():
        cmds.append("cargo test")
    if Path("go.mod").exists():
        cmds.append("go test ./...")
    return cmds


# Logging setup
import logging

def setup_logging(name: str, level: int = logging.INFO) -> logging.Logger:
    """Setup logger that outputs to stderr (not stdout, to avoid MCP stdio interference)."""
    logger = logging.getLogger(name)
    logger.setLevel(level)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%H:%M:%S"
        ))
        logger.addHandler(handler)
    return logging.getLogger(name)