#!/usr/bin/env python3
"""Worker Agent 2 - poll tugas dari MCP Bridge dan eksekusi perbaikan nyata.

Jalankan di sisi Agent 2 (proses terpisah):
    python worker.py

Worker akan:
1. Scan folder .mcp-tasks/ untuk tugas dengan status 'dispatched'
2. Tandai 'in_progress'
3. Jalankan perbaikan nyata: baca file, analyze error, generate patch, apply, test
4. Tandai 'completed' dengan hasil (diff, test output, status)

Mode AI Agent:
- Set AI_AGENT env var to any agent in agents.py ("opencode", "claude", "gemini",
  "codex", "antigravity", "cursor", "aider", "qwen") to use AI for fixing
- Default: heuristic fixes only (no AI)

Multi-worker paralel:
- WORKER_ID      : ID instance worker -> lock worker-<id>.lock (default: worker.lock)
- WORKER_ROLE    : spesialisasi role (frontend/backend/qa); worker hanya mengambil
                    task yang role-nya cocok (task.role atau task.roles array)
- MAX_WORKERS    : jumlah task paralel per instance (ThreadPoolExecutor, default 4)
- Per task boleh punya field "agent" (override AI_AGENT), "role" (string), 
                    dan "roles" (array multiple roles).

Role Assignment (Lead-controlled):
- Lead (Agent 1) assigns role per task via MCP tool parameters: role="backend" 
  or roles=["frontend", "fullstack"]
- Generic worker (no WORKER_ROLE): only processes generic tasks (no role, no roles)
- Specialized worker (WORKER_ROLE="X"): processes tasks with role="X" OR roles array containing "X"
- Specialized workers do NOT process generic tasks (preserves workload isolation)
- Task matching priority: task.role (string) checked first, then task.roles (array)
"""

import atexit
import json
import os
import re
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import process_registry
from agents import AGENTS
from core import (
    ALLOWED_COMMANDS,
    is_command_allowed,
    run_command_safe,
    read_file_safe,
    write_file_safe,
    apply_patch_safe,
    list_dispatched_tasks,
    load_task,
    write_task_atomic,
    setup_logging,
    detect_test_commands,
    get_git_relative_path,
    recover_stale_tasks,
    STALE_TASK_TIMEOUT,
    TASKS_DIR,
    get_tasks_dir,
    spawn_tracked,
    kill_process_tree,
    write_task_proc,
    remove_task_proc,
    claim_task,
    release_claim,
    clean_stale_claims,
    acquire_file_lock,
    release_file_lock,
)

logger = setup_logging("open-another-agent.worker")

POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "3"))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "3"))
RETRY_BACKOFF = int(os.environ.get("RETRY_BACKOFF", "5"))  # seconds
# Timeout ketat per pemanggilan CLI agent (detik). Satu task hang tidak boleh
# menahan antrean lebih lama dari ini.
CLI_AGENT_TIMEOUT = int(os.environ.get("CLI_AGENT_TIMEOUT", "120"))

# AI Agent configuration: nama agen terdaftar di agents.py (opencode, claude,
# gemini, codex, antigravity, cursor, aider, qwen). Default: heuristic only.
AI_AGENT = os.environ.get("AI_AGENT", "").lower()

# Multi-worker parallel configuration
# WORKER_ID  -> lock worker-<id>.lock (jaga instance ini terpisah dari worker.lock)
# WORKER_ROLE-> spesialisasi role; worker hanya mengambil task dengan role sama
# MAX_WORKERS-> jumlah task paralel yang diproses satu instance (ThreadPoolExecutor)
# Per task bisa override agen lewat field "agent" dan spesialisasi lewat field "role".
WORKER_ID = os.environ.get("WORKER_ID", "").strip()
WORKER_ROLE = os.environ.get("WORKER_ROLE", "").strip().lower()
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "4"))
# Owner untuk klaim/lock: identitas instance (WORKER_ID) atau PID jika kosong.
OWNER_ID = WORKER_ID or f"pid{os.getpid()}"
# Detik maksimal menunggu per-file lock sebelum task dilaporkan konflik.
FILE_LOCK_TIMEOUT = int(os.environ.get("FILE_LOCK_TIMEOUT", "60"))


def get_worker_lock_file() -> Path:
    """Lock file untuk instance worker ini.

    Dengan WORKER_ID: worker-<id>.lock (multi-instance tanpa bentrok).
    Tanpa WORKER_ID:  worker.lock (kompatibel arsitektur lama 1 Lead -> 1 Worker).
    """
    name = f"worker-{WORKER_ID}.lock" if WORKER_ID else "worker.lock"
    return Path(get_tasks_dir(), name)


# Backward compatibility: allow accessing WORKER_LOCK_FILE as module attribute
def __getattr__(name: str):
    if name == "WORKER_LOCK_FILE":
        return get_worker_lock_file()
    raise AttributeError(f"module 'worker' has no attribute '{name}'")


def cleanup_lock():
    """Clean up worker lock file on exit."""
    try:
        lock_file = get_worker_lock_file()
        if lock_file.exists():
            lock_file.unlink()
    except Exception:
        pass


atexit.register(cleanup_lock)


def _effective_agent(task: dict) -> str:
    """Agen efektif untuk task: override per-task ("agent") menang atas AI_AGENT."""
    override = (task.get("agent") or "").strip().lower()
    if override:
        return override
    return AI_AGENT


def call_ai_agent_for_fix(task: dict, file_content: str) -> dict | None:
    """Call external AI agent (opencode, claude, gemini, codex) to generate fix."""
    agent_key = _effective_agent(task)
    if not agent_key:
        return None
    
    error = task.get("error", "")
    file_path = task.get("file", "")
    context = task.get("context", "")
    instruction = task.get("instruction", "")
    role = (task.get("role") or "").strip()

    # Tugas umum: instruksi jadi inti prompt; bug-fix: error jadi inti prompt.
    core_request = instruction or error

    # Build prompt for AI agent
    role_line = f"Role: {role}\n" if role else ""
    prompt = f"""You are Agent 2 (Worker) in an MCP Bridge system. Complete the following task.
{role_line}Task: {core_request}
File: {file_path}
Context: {context}

Current file content:
```
{file_content[:3000]}
```

Generate a response as a JSON with this exact format:
{{
    "patch": "unified diff patch (or empty string)",
    "explanation": "brief explanation of the fix or the answer to the task",
    "commands": ["list of shell commands to run (pip install, etc.)"]
}}

Only output the JSON, no extra text. Use allowlisted commands only: python, pip, npm, git, pytest, etc.
"""
    if role:
        prompt += f"\nScope your work to the '{role}' specialty."
    
    try:
        # Semua agen terdaftar di agents.py memakai pola CLI non-interaktif
        # yang sama: <exe> [flags] <prompt>. Timeout ketat per pemanggilan:
        # CLI yang hang dihentikan setelah CLI_AGENT_TIMEOUT detik.
        agent = agent_key if agent_key in AGENTS else None
        if agent:
            argv = AGENTS[agent]["call_args"](prompt)
            # Use shell=True on Windows to resolve .cmd/.ps1 shims properly.
            # spawn_tracked + kill_process_tree: saat timeout, SELURUH pohon
            # (cmd.exe + CLI agent + anak2nya) dibersihkan — subprocess.run
            # biasa hanya membunuh anak langsung dan meninggalkan yatim
            # (ini salah satu akar masalah CPU/disk/memori 100%).
            try:
                proc = spawn_tracked(
                    argv,
                    capture_output=True,
                    text=True,
                    shell=(os.name == "nt"),
                )
                try:
                    out, err = proc.communicate(timeout=CLI_AGENT_TIMEOUT)
                except subprocess.TimeoutExpired:
                    kill_process_tree(proc, force=True)
                    logger.warning(f"AI agent {agent} timed out after {CLI_AGENT_TIMEOUT}s (pohon dibersihkan)")
                    return None
                result = subprocess.CompletedProcess(argv, proc.returncode, out, err)
            except Exception as e:
                logger.warning(f"AI agent {agent_key} failed to spawn: {e}")
                return None
        else:
            return None

        if result.returncode == 0 and result.stdout.strip():
            # Try to parse JSON from output
            output = result.stdout.strip()
            # Extract JSON from possible markdown code blocks
            if "```json" in output:
                output = output.split("```json")[1].split("```")[0].strip()
            elif "```" in output:
                output = output.split("```")[1].split("```")[0].strip()
            
            return json.loads(output)
    except Exception as e:
        logger.warning(f"AI agent {agent_key} failed: {e}")
    
    return None


def analyze_error_and_generate_fix(task: dict) -> dict:
    """
    Analyze error and generate fix.
    Returns: {"patch": str, "explanation": str, "commands": [str], "confidence": float}
    """
    error = task.get("error", "")
    file_path = task.get("file", "")
    context = task.get("context", "")

    # Read current file content
    success, content = read_file_safe(file_path)
    if not success:
        content = ""

    # Tugas umum (ask/delegate) bukan bug-fix: langsung ke AI agent.
    if task.get("type") in ("ask", "delegate"):
        if AI_AGENT:
            ai_result = call_ai_agent_for_fix(task, content)
            if ai_result and (ai_result.get("patch") or ai_result.get("commands")):
                return {
                    "patch": ai_result.get("patch", ""),
                    "explanation": ai_result.get("explanation", "AI-generated result"),
                    "commands": ai_result.get("commands", []),
                    "analysis": f"AI agent {AI_AGENT} result",
                    "confidence": 0.9,
                    "ai_fallback": False,
                    "ai_status": "used",
                }
        # Tanpa AI: kembalikan analisis konten agar Lead tetap dapat jawaban.
        return {
            "patch": "",
            "explanation": task.get("instruction", "General task (no AI agent configured)"),
            "commands": [],
            "analysis": f"Instruction: {task.get('instruction', '')}\nFile: {file_path}\nContext: {context}\nFile content (first 2000 chars):\n{content[:2000]}",
            "confidence": 0.0,
            "ai_fallback": True,
            "ai_status": "not_configured",
        }

    # First, try heuristic fixes (no token cost)
    heuristic_result = _generate_heuristic_fix(task, content)

    # If heuristic has high confidence, use it (no AI fallback needed)
    if heuristic_result.get("confidence", 0) >= 0.7:
        heuristic_result.setdefault("ai_fallback", False)
        heuristic_result.setdefault("ai_status", "heuristic_used")
        return heuristic_result
    
    # Otherwise, try AI agent if configured (token cost)
    if AI_AGENT:
        ai_result = call_ai_agent_for_fix(task, content)
        if ai_result and (ai_result.get("patch") or ai_result.get("commands")):
            logger.info(f"Using AI agent ({AI_AGENT}) for fix (heuristic confidence: {heuristic_result.get('confidence', 0):.1f})")
            return {
                "patch": ai_result.get("patch", ""),
                "explanation": ai_result.get("explanation", "AI-generated fix"),
                "commands": ai_result.get("commands", []),
                "analysis": f"AI agent {AI_AGENT} generated fix",
                "confidence": 0.9,
                "ai_fallback": False,
                "ai_status": "used",
            }
        else:
            logger.warning(f"AI agent {AI_AGENT} returned no usable fix, using heuristic fallback")
            heuristic_result["ai_fallback"] = True
            heuristic_result["ai_status"] = "fallback"

    # Return heuristic result even with low confidence
    return heuristic_result


def _generate_heuristic_fix(task: dict, content: str) -> dict:
    """Generate fix using only heuristic patterns (no AI, no token cost)."""
    error = task.get("error", "")
    file_path = task.get("file", "")
    context = task.get("context", "")

    # Simple heuristic fixes based on error patterns
    fixes = []

    # Pattern 1: ModuleNotFoundError / ImportError
    if "ModuleNotFoundError" in error or "ImportError" in error:
        # Match both quoted and unquoted module names
        # Handle formats: "ModuleNotFoundError: No module named 'xxx'", "ModuleNotFoundError: xxx", "ImportError: cannot import name 'xxx'"
        match = re.search(
            r"(?:ModuleNotFoundError|ImportError):\s*(?:No module named\s+['\"]?([^'\"]+)['\"]?|cannot import name\s+['\"]([^'\"]+)['\"]|from\s+['\"]([^'\"]+)['\"]|([A-Za-z_][A-Za-z0-9_]*))",
            error,
        )
        if match:
            missing_module = match.group(1) or match.group(2) or match.group(3) or match.group(4)
            # Try to infer install command
            if "requirements.txt" in context or Path("requirements.txt").exists():
                fixes.append({
                    "type": "command",
                    "cmd": f"pip install {missing_module}",
                    "explanation": f"Install missing Python module: {missing_module}"
                })
            elif "package.json" in context or Path("package.json").exists():
                fixes.append({
                    "type": "command",
                    "cmd": f"npm install {missing_module}",
                    "explanation": f"Install missing npm package: {missing_module}"
                })
            else:
                # Default to pip for Python modules
                fixes.append({
                    "type": "command",
                    "cmd": f"pip install {missing_module}",
                    "explanation": f"Install missing Python module (default): {missing_module}"
                })

    # Pattern 2: SyntaxError / IndentationError
    if "SyntaxError" in error or "IndentationError" in error:
        fixes.append({
            "type": "patch",
            "patch": generate_syntax_fix_patch(file_path, content, error),
            "explanation": "Attempt to fix syntax/indentation error"
        })

    # Pattern 3: AttributeError / NameError (undefined variable)
    if "AttributeError" in error or "NameError" in error:
        fixes.append({
            "type": "patch",
            "patch": generate_undefined_fix_patch(file_path, content, error),
            "explanation": "Attempt to fix undefined attribute/name"
        })

    # Pattern 4: TypeError (common cases)
    if "TypeError" in error:
        fixes.append({
            "type": "patch",
            "patch": generate_type_fix_patch(file_path, content, error),
            "explanation": "Attempt to fix type error"
        })

    # Pattern 5: FileNotFoundError / FileNotExists
    if "FileNotFoundError" in error or "No such file" in error:
        match = re.search(r"['\"]([^'\"]+)['\"]", error)
        if match:
            missing_file = match.group(1)
            # Generate patch to create empty file (works cross-platform, avoids shell metacharacters)
            rel_missing = get_git_relative_path(missing_file)
            fixes.append({
                "type": "patch",
                "patch": f"--- /dev/null\n+++ b/{rel_missing}\n@@ -0,0 +1 @@\n+",
                "explanation": f"Create missing file: {missing_file}"
            })

    # Pattern 6: PermissionError
    if "PermissionError" in error or "Permission denied" in error:
        match = re.search(r"['\"]([^'\"]+)['\"]", error)
        target = match.group(1) if match else file_path
        # Use Python to set executable bit (works cross-platform, 'python' is in ALLOWED_COMMANDS)
        rel_target = get_git_relative_path(target)
        fixes.append({
            "type": "command",
            "cmd": f"python -c \"import os; os.chmod('{rel_target}', 0o755)\"",
            "explanation": f"Fix permissions for: {target}"
        })

    # Pattern 7: IndexError / KeyError - add bounds checking
    if "IndexError" in error or "KeyError" in error:
        fixes.append({
            "type": "patch",
            "patch": generate_bounds_check_patch(file_path, content, error),
            "explanation": "Add bounds/key checking to prevent IndexError/KeyError"
        })

    # Pattern 8: Circular import
    if "circular import" in error.lower() or "CircularImportError" in error:
        fixes.append({
            "type": "patch",
            "patch": generate_circular_import_fix(file_path, content),
            "explanation": "Attempt to fix circular import by moving imports inside functions"
        })

    # Pattern 9: IndentationError (specific)
    if "IndentationError" in error or "unexpected indent" in error or "unindent" in error:
        fixes.append({
            "type": "patch",
            "patch": generate_indentation_fix_patch(file_path, content, error),
            "explanation": "Fix indentation error"
        })

    # Pattern 10: UnboundLocalError / local variable referenced before assignment
    if "UnboundLocalError" in error or "referenced before assignment" in error:
        fixes.append({
            "type": "patch",
            "patch": generate_unbound_local_fix(file_path, content, error),
            "explanation": "Fix variable referenced before assignment"
        })

    # Calculate confidence for heuristic fixes
    heuristic_confidence = len(fixes) > 0

    # If no specific fix, return a generic analysis
    if not fixes:
        return {
            "patch": "",
            "explanation": f"No automatic fix pattern matched for error: {error[:200]}",
            "commands": [],
            "analysis": f"Error: {error}\nFile: {file_path}\nContext: {context}\nFile content (first 2000 chars):\n{content[:2000]}",
            "confidence": 0.0
        }

    # Return first applicable fix with confidence
    fix = fixes[0]
    # Higher confidence for well-known patterns with patch fixes
    if fix["type"] == "command":
        confidence = 0.8
    elif fix.get("patch") and ("FileNotFoundError" in error or "Permission denied" in error or "PermissionError" in error):
        confidence = 0.8  # These patterns have reliable patch fixes
    else:
        confidence = 0.6
    if fix["type"] == "command":
        return {
            "patch": "",
            "explanation": fix["explanation"],
            "commands": [fix["cmd"]],
            "analysis": "",
            "confidence": confidence
        }
    else:
        return {
            "patch": fix["patch"],
            "explanation": fix["explanation"],
            "commands": [],
            "analysis": "",
            "confidence": confidence
        }


def generate_syntax_fix_patch(file_path: str, content: str, error: str) -> str:
    """Generate a patch for common syntax errors."""
    lines = content.splitlines(keepends=True)
    patch_lines = []

    # Keywords that require a colon
    colon_keywords = ("if ", "else:", "elif ", "for ", "while ", "def ", "class ", "try:", "except", "finally:", "with ", "match ", "case ")

    # Try to find line number from error
    line_match = re.search(r"line (\d+)", error)
    line_numbers = []
    if line_match:
        line_numbers = [int(line_match.group(1)) - 1]  # 0-indexed
    else:
        # No line number - scan all lines
        line_numbers = range(len(lines))

    # Use git-relative path for patch
    rel_path = get_git_relative_path(file_path)

    # Check if file ends with newline
    file_ends_with_newline = content.endswith('\n')

    for line_no in line_numbers:
        if 0 <= line_no < len(lines):
            line = lines[line_no]
            stripped = line.strip()
            # Common fix: missing colon after keyword
            if stripped and not stripped.endswith(":") and any(stripped.startswith(kw) for kw in colon_keywords):
                fixed = line.rstrip() + ":\n"
                # Include context: 1 line before and 1 line after if available
                start = max(0, line_no - 1)
                end = min(len(lines), line_no + 2)
                old_lines = lines[start:end]
                new_lines = old_lines[:]
                new_lines[line_no - start] = fixed
                
                patch_lines.append(f"--- a/{rel_path}")
                patch_lines.append(f"+++ b/{rel_path}")
                patch_lines.append(f"@@ -{start+1},{len(old_lines)} +{start+1},{len(new_lines)} @@")
                for i, ol in enumerate(old_lines):
                    ol_stripped = ol.rstrip('\n')
                    if i == line_no - start:
                        patch_lines.append(f"-{ol_stripped}")
                        patch_lines.append(f"+{new_lines[i].rstrip('\n')}")
                    else:
                        patch_lines.append(f" {ol_stripped}")
                # Add "no newline at end of file" marker if needed
                if not file_ends_with_newline:
                    patch_lines.append("\\ No newline at end of file")
                # Ensure trailing newline for git apply
                return "\n".join(patch_lines) + "\n"

    return ""


def generate_undefined_fix_patch(file_path: str, content: str, error: str) -> str:
    """Generate patch for undefined name/attribute."""
    # Extract undefined name
    name_match = re.search(r"name '(\w+)' is not defined", error)
    attr_match = re.search(r"'(\w+)' object has no attribute '(\w+)'", error)

    if name_match:
        name = name_match.group(1)
        # Try to find similar names in file
        words = set(re.findall(r"\b\w+\b", content))
        similar = [w for w in words if w.startswith(name[:3]) and w != name]
        if similar:
            replacement = similar[0]
            lines = content.splitlines(keepends=True)
            rel_path = get_git_relative_path(file_path)
            file_ends_with_newline = content.endswith('\n')
            for i, line in enumerate(lines):
                if name in line:
                    fixed = line.replace(name, replacement)
                    patch_lines = [
                        f"--- a/{rel_path}",
                        f"+++ b/{rel_path}",
                        f"@@ -{i+1},1 +{i+1},1 @@",
                        f"-{line.rstrip()}",
                        f"+{fixed.rstrip()}"
                    ]
                    if not file_ends_with_newline:
                        patch_lines.append("\\ No newline at end of file")
                    return "\n".join(patch_lines) + "\n"

    return ""


def generate_type_fix_patch(file_path: str, content: str, error: str) -> str:
    """Generate patch for common type errors."""
    # Common: NoneType has no attribute
    if "NoneType" in error and "attribute" in error:
        attr_match = re.search(r"'NoneType' object has no attribute '(\w+)'", error)
        if attr_match:
            attr = attr_match.group(1)
            lines = content.splitlines(keepends=True)
            rel_path = get_git_relative_path(file_path)
            for i, line in enumerate(lines):
                if f".{attr}" in line and "if" not in line:
                    # Add None check
                    indent = len(line) - len(line.lstrip())
                    fixed = " " * indent + f"if {line.strip()} is not None:\n" + " " * (indent + 4) + line.lstrip()
                    patch_lines = [
                        f"--- a/{rel_path}",
                        f"+++ b/{rel_path}",
                        f"@@ -{i+1},1 +{i+1},2 @@",
                        f"-{line.rstrip()}",
                        f"+{fixed.rstrip()}"
                    ]
                    return "\n".join(patch_lines) + "\n"
    return ""


def generate_bounds_check_patch(file_path: str, content: str, error: str) -> str:
    """Generate patch for IndexError/KeyError - add bounds checking."""
    lines = content.splitlines(keepends=True)
    rel_path = get_git_relative_path(file_path)
    file_ends_with_newline = content.endswith('\n')
    
    # Try to find line number from error
    line_match = re.search(r"line (\d+)", error)
    line_no = int(line_match.group(1)) - 1 if line_match else None
    
    if line_no is not None and 0 <= line_no < len(lines):
        line = lines[line_no]
        stripped = line.strip()
        
        # IndexError: list index out of range -> add len() check
        if "IndexError" in error and "[" in line and "]" in line:
            # Extract variable being indexed
            idx_match = re.search(r"(\w+)\s*\[", line)
            if idx_match:
                var = idx_match.group(1)
                indent = len(line) - len(line.lstrip())
                fixed = " " * indent + f"if len({var}) > 0:\n" + " " * (indent + 4) + line.lstrip()
                patch_lines = [
                    f"--- a/{rel_path}",
                    f"+++ b/{rel_path}",
                    f"@@ -{line_no+1},1 +{line_no+1},2 @@",
                    f"-{line.rstrip()}",
                    f"+{fixed.rstrip()}"
                ]
                if not file_ends_with_newline:
                    patch_lines.append("\\ No newline at end of file")
                return "\n".join(patch_lines) + "\n"
        
        # KeyError -> add .get() or 'in' check
        if "KeyError" in error and "[" in line and "]" in line:
            idx_match = re.search(r"(\w+)\s*\[", line)
            if idx_match:
                var = idx_match.group(1)
                # Try to extract key
                key_match = re.search(r"\[([^\]]+)\]", line)
                if key_match:
                    key = key_match.group(1)
                    indent = len(line) - len(line.lstrip())
                    fixed = " " * indent + f"if {key} in {var}:\n" + " " * (indent + 4) + line.lstrip()
                    patch_lines = [
                        f"--- a/{rel_path}",
                        f"+++ b/{rel_path}",
                        f"@@ -{line_no+1},1 +{line_no+1},2 @@",
                        f"-{line.rstrip()}",
                        f"+{fixed.rstrip()}"
                    ]
                    if not file_ends_with_newline:
                        patch_lines.append("\\ No newline at end of file")
                    return "\n".join(patch_lines) + "\n"
    return ""


def generate_circular_import_fix(file_path: str, content: str) -> str:
    """Generate patch to fix circular imports by moving imports inside functions."""
    lines = content.splitlines(keepends=True)
    rel_path = get_git_relative_path(file_path)
    file_ends_with_newline = content.endswith('\n')
    
    # Find top-level imports that could be moved inside functions
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("import ") or stripped.startswith("from "):
            # Check if this import is used inside a function
            # For now, just comment it out and add inside first function
            # This is a placeholder - real fix needs more analysis
            pass
    return ""


def generate_indentation_fix_patch(file_path: str, content: str, error: str) -> str:
    """Generate patch for indentation errors."""
    lines = content.splitlines(keepends=True)
    rel_path = get_git_relative_path(file_path)
    file_ends_with_newline = content.endswith('\n')
    
    # Try to find line number from error
    line_match = re.search(r"line (\d+)", error)
    line_no = int(line_match.group(1)) - 1 if line_match else None
    
    if line_no is not None and 0 <= line_no < len(lines):
        line = lines[line_no]
        stripped = line.strip()
        
        if "unexpected indent" in error:
            # Remove extra indentation
            fixed = line.lstrip()
            if not fixed:  # Empty line
                return ""
        elif "unindent" in error or "expected an indented block" in error:
            # Add indentation (4 spaces)
            fixed = "    " + line.lstrip()
        else:
            return ""
        
        if fixed != line:
            patch_lines = [
                f"--- a/{rel_path}",
                f"+++ b/{rel_path}",
                f"@@ -{line_no+1},1 +{line_no+1},1 @@",
                f"-{line.rstrip()}",
                f"+{fixed.rstrip()}"
            ]
            if not file_ends_with_newline:
                patch_lines.append("\\ No newline at end of file")
            return "\n".join(patch_lines) + "\n"
    return ""


def generate_unbound_local_fix(file_path: str, content: str, error: str) -> str:
    """Generate patch for UnboundLocalError - initialize variable before use."""
    # Extract variable name
    match = re.search(r"local variable '(\w+)' referenced before assignment", error)
    if not match:
        return ""
    
    var_name = match.group(1)
    lines = content.splitlines(keepends=True)
    rel_path = get_git_relative_path(file_path)
    file_ends_with_newline = content.endswith('\n')
    
    # Find function definition and add initialization at start
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("def "):
            # Add initialization after function definition
            indent = len(line) - len(line.lstrip()) + 4
            fixed = " " * indent + f"{var_name} = None\n" + line
            patch_lines = [
                f"--- a/{rel_path}",
                f"+++ b/{rel_path}",
                f"@@ -{i+1},1 +{i+1},2 @@",
                f"-{line.rstrip()}",
                f"+{fixed.rstrip()}"
            ]
            if not file_ends_with_newline:
                patch_lines.append("\\ No newline at end of file")
            return "\n".join(patch_lines) + "\n"
    return ""


def fix_task(task: dict) -> dict:
    """
    Logika perbaikan nyata.
    Returns: {"result": str, "agent2_output": str, "diff": str, "test_output": str}
    """
    error = task.get("error", "")
    file_path = task.get("file", "")
    context = task.get("context", "")

    success, content = read_file_safe(file_path)
    if not success:
        content = ""

    # Analyze and generate fix
    fix_result = analyze_error_and_generate_fix(task)

    report_parts = [
        "# Hasil Perbaikan Agent 2",
        "",
        f"## File",
        f"{file_path}",
        "",
        f"## Error",
        f"{error}",
        "",
        f"## Konteks",
        f"{context}",
        "",
        f"## Isi file (awal)",
        f"```",
        f"{content[:3000]}",
        f"```",
        "",
        f"## Analisis",
        f"{fix_result.get('analysis', 'Tidak ada analisis spesifik')}",
        "",
        f"## Rencana Perbaikan",
        f"{fix_result['explanation']}",
        "",
    ]

    diff_applied = ""
    test_output = ""
    commands_run = []

    # Apply patch if provided
    if fix_result.get("patch"):
        patch = fix_result["patch"]
        report_parts.append("## Patch Dihasilkan")
        report_parts.append("```diff")
        report_parts.append(patch)
        report_parts.append("```")
        report_parts.append("")

        # Per-file lock: cegah 2 worker menimpa edit file yang sama secara paralel.
        # Lock diblokir hingga FILE_LOCK_TIMEOUT, bila tak kebagian task dilaporkan konflik.
        if file_path and not acquire_file_lock(file_path, OWNER_ID, FILE_LOCK_TIMEOUT):
            success, msg = False, (
                f"⚠️ Konflik paralel: '{file_path}' sedang dikunci worker lain "
                f"(per-file lock tak kebagian dalam {FILE_LOCK_TIMEOUT}s). "
                "Patch tidak diterapkan; jalankan ulang task nanti."
            )
        else:
            try:
                success, msg = apply_patch_safe(file_path, patch)
            finally:
                if file_path:
                    release_file_lock(file_path, OWNER_ID)
        if success:
            diff_applied = patch
            report_parts.append("✅ **Patch berhasil diterapkan**")
            # Read new content
            success, new_content = read_file_safe(file_path)
            if not success:
                new_content = ""
            report_parts.append("## Isi file (setelah patch)")
            report_parts.append("```")
            report_parts.append(new_content[:3000])
            report_parts.append("```")
        else:
            report_parts.append(f"❌ **Patch gagal**: {msg}")
        report_parts.append("")

    # Run commands if provided
    for cmd in fix_result.get("commands", []):
        report_parts.append(f"## Menjalankan: `{cmd}`")
        code, out = run_command_safe(cmd)
        commands_run.append({"cmd": cmd, "code": code, "output": out[:2000]})
        if code == 0:
            report_parts.append("✅ **Berhasil**")
        else:
            report_parts.append(f"❌ **Gagal (exit code {code})**")
        report_parts.append("```")
        report_parts.append(out[:2000])
        report_parts.append("```")
        report_parts.append("")

    # Run tests if any test command detected
    test_cmds = detect_test_commands()
    for test_cmd in test_cmds:
        report_parts.append(f"## Menjalankan test: `{test_cmd}`")
        code, out = run_command_safe(test_cmd, timeout=180)
        test_output += f"\n--- {test_cmd} ---\n{out}"
        if code == 0:
            report_parts.append("✅ **Test passed**")
        else:
            report_parts.append(f"❌ **Test failed (exit code {code})**")
        report_parts.append("```")
        report_parts.append(out[:3000])
        report_parts.append("```")
        report_parts.append("")

    report = "\n".join(report_parts)

    return {
        "result": report,
        "agent2_output": report,
        "diff": diff_applied,
        "test_output": test_output,
        "commands_run": commands_run,
        "ai_fallback": fix_result.get("ai_fallback", False),
        "ai_status": fix_result.get("ai_status", "unknown"),
    }


def task_matches_role(task: dict) -> bool:
    """Worker ber-role hanya mengambil task yang role-nya cocok.

    Worker tanpa WORKER_ROLE hanya mengambil task generic (tanpa role/roles).
    Worker dengan WORKER_ROLE mengambil task yang:
      - memiliki role yang sama (task.role == WORKER_ROLE), ATAU
      - memiliki roles array yang mengandung WORKER_ROLE
    Task generic (tanpa role dan tanpa roles) HANYA cocok dengan worker tanpa WORKER_ROLE.
    Spesialis tidak mengambil tugas generic.

    Priority: task.role (string) is checked FIRST, then task.roles (array).
    If both are set and task.role matches, task.roles is not evaluated.
    """
    # Generic worker (no WORKER_ROLE) only handles generic tasks (no role, no roles)
    if not WORKER_ROLE:
        task_role = (task.get("role") or "").strip().lower()
        task_roles = task.get("roles", [])
        if not isinstance(task_roles, list):
            task_roles = []
        return not task_role and not task_roles

    # Specialized worker: match task.role OR task.roles array
    # Priority: task.role checked first, then task.roles array
    task_role = (task.get("role") or "").strip().lower()
    if task_role and task_role == WORKER_ROLE:
        return True

    task_roles = task.get("roles", [])
    if isinstance(task_roles, list):
        for r in task_roles:
            if isinstance(r, str) and r.strip().lower() == WORKER_ROLE:
                return True

    return False


def process_task(task: dict) -> bool:
    """Proses satu task dengan klaim atomik; return True bila worker ini yang mengerjakan.

    Klaim mencegah 2 worker mengambil task yang sama. Klaim dibersihkan
    saat selesai/gagal (finally) agar tak menjadi stale.
    """
    task_id = task.get("id", "unknown")

    # Cek retry sebelum klaim: tak ada gunanya merebut task yang tak boleh dijalankan.
    retry_count = task.get("retry_count", 0)
    if retry_count >= MAX_RETRIES:
        logger.warning(f"Task {task_id} max retries exceeded, skipping")
        task["status"] = "failed"
        task["result"] = f"Max retries ({MAX_RETRIES}) exceeded"
        task["completed_at"] = datetime.now().isoformat()
        write_task_atomic(task)
        return True

    if not claim_task(task_id, OWNER_ID):
        logger.info(f"Task {task_id} sudah diklaim worker lain, lewati")
        return False

    try:
        task["status"] = "in_progress"
        task["started_at"] = datetime.now().isoformat()
        task["retry_count"] = retry_count
        task["worker"] = OWNER_ID
        write_task_atomic(task)
        # Catat PID worker di sidecar .proc agar kill_task() bisa menemukan
        # + membunuh pohon proses yang sedang mengerjakan task ini.
        write_task_proc(task_id, os.getpid())

        logger.info(f"Processing {task_id}: {task.get('file','')} "
                    f"(role={WORKER_ROLE or 'generic'}, retry: {retry_count})")

        try:
            fix_result = fix_task(task)
            task["status"] = "completed"
            task["completed_at"] = datetime.now().isoformat()
            task.update(fix_result)
        except Exception as e:
            task["status"] = "completed"  # Selesai meski error, hindari retry tak berujung
            task["completed_at"] = datetime.now().isoformat()
            error_msg = f"Gagal: {e}\n{traceback.format_exc()}"
            task["result"] = error_msg
            task["agent2_output"] = error_msg
            logger.error(f"Error processing {task_id}: {e}")

        write_task_atomic(task)
        logger.info(f"Completed {task_id} -> {task['status']}")
        logger.info("-" * 60)
        return True
    finally:
        release_claim(task_id, OWNER_ID)
        remove_task_proc(task_id)


def main():
    # Create lock file
    lock_file = get_worker_lock_file()
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text(str(os.getpid()))
    
    logger.info("Starting Worker Agent 2")
    logger.info(f"Instance: {OWNER_ID}, role: {WORKER_ROLE or '(generic)'}, "
                f"parallel tasks: {MAX_WORKERS}")
    logger.info(f"Poll interval: {POLL_INTERVAL}s, Max retries: {MAX_RETRIES}, Retry backoff: {RETRY_BACKOFF}s")
    logger.info(f"Tasks dir: {TASKS_DIR.absolute()}")
    logger.info(f"Allowed commands: {', '.join(sorted(ALLOWED_COMMANDS))}")
    if AI_AGENT:
        logger.info(f"AI Agent: {AI_AGENT}")
    logger.info("-" * 60)

    # Handle graceful shutdown
    import signal
    def signal_handler(signum, frame):
        logger.info("Shutting down worker...")
        cleanup_lock()
        sys.exit(0)
    
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="oaatask")
    my_pid = os.getpid()
    try:
        while True:
            # Bersihkan klaim stale: klaim milik worker mati (killed) dihapus
            # agar task tak terkunci selamanya dan bisa diambil ulang.
            for stale in clean_stale_claims():
                logger.warning(f"Removed stale claim for task {stale}")

            # Stale task recovery: task 'in_progress' yang menggantung (worker
            # mati / CLI hang) di-reset ke 'dispatched' agar antrean tidak macet.
            for st in recover_stale_tasks():
                logger.warning(
                    f"Recovered stale task {st['id']} -> {st['status']} "
                    f"({st.get('stale_reason', '')})"
                )

            # Filter role: worker ber-role hanya mengambil task yang cocok.
            tasks = [load_task(p) for p in list_dispatched_tasks()]
            tasks = [t for t in tasks if task_matches_role(t)]

            # Registry reaper: laporkan busy/idle agar worker idle bisa
            # auto-ter-kill (anti CPU/memori membludak). Worker manual tanpa
            # record tak terpengaruh — mark_* no-op.
            if tasks:
                process_registry.mark_busy(my_pid)
            else:
                process_registry.mark_idle(my_pid)

            # Eksekusi paralel: semua task cocok diklaim & dikerjakan pool
            # (Makima MAX_WORKERS task sekaligus per iterasi polling).
            futures = [pool.submit(process_task, t) for t in tasks]
            for fut in futures:
                try:
                    fut.result()
                except Exception as e:
                    logger.error(f"Task worker thread failed: {e}")

            # Reaper: auto-stop idle, rekap proses mati, bersihkan lock,
            # prune task lama (throttle internal OAA_SWEEP_INTERVAL).
            try:
                sweep = process_registry.run_sweep()
                if not sweep.get("skipped"):
                    for note in (
                        [f"auto-stopped idle worker pid {s['pid']} ({s.get('tag')})" for s in sweep.get("stopped", [])]
                        + [f"reaped dead pid {p}" for p in sweep.get("reaped", [])]
                        + [f"removed dead lock {n}" for n in sweep.get("locks_removed", [])]
                    ):
                        logger.info(f"Reaper: {note}")
                    if sweep.get("pruned_tasks"):
                        logger.info(f"Reaper: pruned {sweep['pruned_tasks']} task file lama")
            except Exception as e:
                logger.warning(f"Reaper sweep failed: {e}")

            time.sleep(POLL_INTERVAL)
    finally:
        pool.shutdown(wait=False)


if __name__ == "__main__":
    main()