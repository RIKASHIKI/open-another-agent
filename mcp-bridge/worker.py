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
"""

import atexit
import json
import os
import re
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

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


def get_worker_lock_file() -> Path:
    """Get worker lock file path using current TASKS_DIR from core."""
    return Path(get_tasks_dir(), "worker.lock")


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


def call_ai_agent_for_fix(task: dict, file_content: str) -> dict | None:
    """Call external AI agent (opencode, claude, gemini, codex) to generate fix."""
    if not AI_AGENT:
        return None
    
    error = task.get("error", "")
    file_path = task.get("file", "")
    context = task.get("context", "")
    instruction = task.get("instruction", "")

    # Tugas umum: instruksi jadi inti prompt; bug-fix: error jadi inti prompt.
    core_request = instruction or error

    # Build prompt for AI agent
    prompt = f"""You are Agent 2 (Worker) in an MCP Bridge system. Complete the following task.

Task: {core_request}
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
    
    try:
        # Semua agen terdaftar di agents.py memakai pola CLI non-interaktif
        # yang sama: <exe> [flags] <prompt>. Timeout ketat per pemanggilan:
        # CLI yang hang dihentikan setelah CLI_AGENT_TIMEOUT detik.
        agent_key = AI_AGENT if AI_AGENT in AGENTS else None
        if agent_key:
            argv = AGENTS[agent_key]["call_args"](prompt)
            try:
                result = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=CLI_AGENT_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                logger.warning(f"AI agent {AI_AGENT} timed out after {CLI_AGENT_TIMEOUT}s")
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
        logger.warning(f"AI agent {AI_AGENT} failed: {e}")
    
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
                }
        # Tanpa AI: kembalikan analisis konten agar Lead tetap dapat jawaban.
        return {
            "patch": "",
            "explanation": task.get("instruction", "General task (no AI agent configured)"),
            "commands": [],
            "analysis": f"Instruction: {task.get('instruction', '')}\nFile: {file_path}\nContext: {context}\nFile content (first 2000 chars):\n{content[:2000]}",
            "confidence": 0.0,
        }

    # First, try heuristic fixes (no token cost)
    heuristic_result = _generate_heuristic_fix(task, content)
    
    # If heuristic has high confidence, use it
    if heuristic_result.get("confidence", 0) >= 0.7:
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
                "confidence": 0.9
            }
        else:
            logger.warning(f"AI agent {AI_AGENT} returned no usable fix, using heuristic fallback")
    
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
            fixes.append({
                "type": "command",
                "cmd": f"mkdir -p $(dirname {missing_file}) && touch {missing_file}",
                "explanation": f"Create missing file: {missing_file}"
            })

    # Pattern 6: PermissionError
    if "PermissionError" in error or "Permission denied" in error:
        match = re.search(r"['\"]([^'\"]+)['\"]", error)
        target = match.group(1) if match else file_path
        fixes.append({
            "type": "command",
            "cmd": f"chmod +x {target}",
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
    confidence = 0.8 if fix["type"] == "command" else 0.6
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
            rel_path = os.path.relpath(file_path)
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

        success, msg = apply_patch_safe(file_path, patch)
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
    }


def main():
    # Create lock file
    lock_file = get_worker_lock_file()
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text(str(os.getpid()))
    
    logger.info("Starting Worker Agent 2")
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

    while True:
        # Stale task recovery: task 'in_progress' yang menggantung (worker
        # mati / CLI hang) di-reset ke 'dispatched' agar antrean tidak macet.
        for st in recover_stale_tasks():
            logger.warning(
                f"Recovered stale task {st['id']} -> {st['status']} "
                f"({st.get('stale_reason', '')})"
            )

        for path in list_dispatched_tasks():
            task = load_task(path)
            task_id = task.get("id", "unknown")

            # Check retry count
            retry_count = task.get("retry_count", 0)
            if retry_count >= MAX_RETRIES:
                logger.warning(f"Task {task_id} max retries exceeded, skipping")
                task["status"] = "failed"
                task["result"] = f"Max retries ({MAX_RETRIES}) exceeded"
                write_task_atomic(task)
                continue

            # Update task status
            task["status"] = "in_progress"
            task["started_at"] = datetime.now().isoformat()
            task["retry_count"] = retry_count
            write_task_atomic(task)

            logger.info(f"Processing {task_id}: {task.get('file','')} (retry: {retry_count})")

            try:
                fix_result = fix_task(task)
                task["status"] = "completed"
                task["completed_at"] = datetime.now().isoformat()
                task.update(fix_result)
            except Exception as e:
                task["status"] = "completed"  # Mark completed even on error to avoid infinite retry
                task["completed_at"] = datetime.now().isoformat()
                error_msg = f"Gagal: {e}\n{traceback.format_exc()}"
                task["result"] = error_msg
                task["agent2_output"] = error_msg
                logger.error(f"Error processing {task_id}: {e}")

            write_task_atomic(task)
            logger.info(f"Completed {task_id} -> {task['status']}")
            logger.info("-" * 60)

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()