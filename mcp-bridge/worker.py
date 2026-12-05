#!/usr/bin/env python3
"""Worker Agent 2 - poll tugas dari MCP Bridge dan eksekusi perbaikan nyata.

Jalankan di sisi Agent 2 (proses terpisah):
    python worker.py

Worker akan:
1. Scan folder .mcp-tasks/ untuk tugas dengan status 'dispatched'
2. Tandai 'in_progress'
3. Jalankan perbaikan nyata: baca file, analyze error, generate patch, apply, test
4. Tandai 'completed' dengan hasil (diff, test output, status)
"""

import json
import os
import re
import subprocess
import time
import traceback
from datetime import datetime
from pathlib import Path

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
)

logger = setup_logging("mcp-bridge.worker")

POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "3"))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "3"))
RETRY_BACKOFF = int(os.environ.get("RETRY_BACKOFF", "5"))  # seconds


def analyze_error_and_generate_fix(task: dict) -> dict:
    """
    Analyze error and generate fix.
    Returns: {"patch": str, "explanation": str, "commands": [str]}
    """
    error = task.get("error", "")
    file_path = task.get("file", "")
    context = task.get("context", "")

    # Read current file content
    success, content = read_file_safe(file_path)
    if not success:
        content = ""

    # Simple heuristic fixes based on error patterns
    fixes = []

    # Pattern 1: ModuleNotFoundError / ImportError
    if "ModuleNotFoundError" in error or "ImportError" in error:
        # Match both quoted and unquoted module names
        match = re.search(
            r"(?:ModuleNotFoundError|ImportError):\s*(?:No module named\s+['\"]?([^'\"]+)['\"]?|cannot import name\s+['\"]([^'\"]+)['\"]|from\s+['\"]([^'\"]+)['\"])",
            error,
        )
        if match:
            missing_module = match.group(1) or match.group(2) or match.group(3)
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

    # If no specific fix, return a generic analysis
    if not fixes:
        return {
            "patch": "",
            "explanation": f"No automatic fix pattern matched for error: {error[:200]}",
            "commands": [],
            "analysis": f"Error: {error}\nFile: {file_path}\nContext: {context}\nFile content (first 2000 chars):\n{content[:2000]}"
        }

    # Return first applicable fix
    fix = fixes[0]
    if fix["type"] == "command":
        return {
            "patch": "",
            "explanation": fix["explanation"],
            "commands": [fix["cmd"]],
            "analysis": ""
        }
    else:
        return {
            "patch": fix["patch"],
            "explanation": fix["explanation"],
            "commands": [],
            "analysis": ""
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
    logger.info("Starting Worker Agent 2")
    logger.info(f"Poll interval: {POLL_INTERVAL}s, Max retries: {MAX_RETRIES}, Retry backoff: {RETRY_BACKOFF}s")
    logger.info(f"Tasks dir: {Path('.mcp-tasks').absolute()}")
    logger.info(f"Allowed commands: {', '.join(sorted(ALLOWED_COMMANDS))}")
    logger.info("-" * 60)

    while True:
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