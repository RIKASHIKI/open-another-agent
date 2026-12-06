#!/usr/bin/env python3
"""Registry agen AI yang didukung (Agent 1 & Agent 2).

Setiap agen punya:
- exe       : nama executable CLI
- dispatch  : builder argumen untuk spawn Agent 2 non-interaktif (server.py `fix`)
- call_args : builder argumen untuk memanggil agen sebagai AI fixer (worker.py)
- extra_dirs: lokasi tambahan untuk deteksi binary di Windows

Untuk menambah agen baru (mis. antigravity, aider, cursor-agent):
tambahkan satu entri di AGENTS di bawah ini. Tidak ada perubahan lain.
"""

import os
import shutil


def _build_prompt(task_id: str, error: str, file_path: str, context: str, tasks_dir: str) -> str:
    return (
        f"Tugas MCP Bridge baru: Perbaiki error '{error}' di file '{file_path}'. "
        f"Konteks: {context}. Baca folder {tasks_dir} dan selesaikan tugas ID {task_id}"
    )


def make_dispatch_args(agent: str, task_id: str, error: str, file_path: str, context: str, tasks_dir: str) -> list[str]:
    """Bentuk argv untuk spawn agen sebagai Agent 2 (non-interaktif)."""
    prompt = _build_prompt(task_id, error, file_path, context, tasks_dir)
    a = AGENTS.get(agent)
    if a:
        return a["dispatch"](prompt)
    # Agen tak dikenal: coba pola umum <exe> run <prompt> (pola opencode/aider)
    return [agent, "run", prompt]


# --- Builders per agen (prompt non-interaktif) -------------------------------

def _opencode_args(p): return ["opencode", "run", p]
def _claude_args(p): return ["claude", "-p", p]
def _gemini_args(p): return ["gemini", "-p", p]
def _codex_args(p): return ["codex", "exec", p]
def _antigravity_args(p): return ["agy", "-p", p]
def _cursor_args(p): return ["cursor-agent", "-p", p]
def _aider_args(p): return ["aider", "--message", p]
def _qwen_args(p): return ["qwen", "-p", p]


AGENTS: dict[str, dict] = {
    "opencode": {"exe": "opencode", "dispatch": _opencode_args, "call_args": _opencode_args},
    "claude": {"exe": "claude", "dispatch": _claude_args, "call_args": _claude_args},
    "gemini": {"exe": "gemini", "dispatch": _gemini_args, "call_args": _gemini_args},
    "codex": {"exe": "codex", "dispatch": _codex_args, "call_args": _codex_args},
    "antigravity": {"exe": "agy", "dispatch": _antigravity_args, "call_args": _antigravity_args},
    "cursor": {"exe": "cursor-agent", "dispatch": _cursor_args, "call_args": _cursor_args},
    "aider": {"exe": "aider", "dispatch": _aider_args, "call_args": _aider_args},
    "qwen": {"exe": "qwen", "dispatch": _qwen_args, "call_args": _qwen_args},
}


# Windows .cmd/.ps1 shims yang perlu dicari manual
_WINDOWS_EXES = [
    "gemini.cmd", "gemini.ps1", "codex.cmd", "codex.ps1",
    "claude.cmd", "claude.ps1", "opencode.cmd", "opencode.ps1",
    "agy.cmd", "agy.ps1", "antigravity.cmd", "cursor-agent.cmd",
    "aider.cmd", "qwen.cmd",
]


def find_agent_path(agent: str) -> str | None:
    """Cari path executable agen; cek PATH lalu direktori umum Windows."""
    entry = AGENTS.get(agent)
    exe = entry["exe"] if entry else agent
    path = shutil.which(exe)
    if path:
        return path
    if os.name == "nt":
        # coba shim .cmd/.ps1 via where
        path = shutil.which(exe + ".cmd") or shutil.which(exe + ".ps1")
        if path:
            return path
        extra_dirs = [
            os.path.expandvars(r"%USERPROFILE%\nodejs_global"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs"),
            os.path.expandvars(r"%USERPROFILE%\.local\bin"),
        ]
        for d in extra_dirs:
            if not d or not os.path.isdir(d):
                continue
            for cand in (exe, exe + ".cmd", exe + ".ps1", exe + ".exe"):
                p = os.path.join(d, cand)
                if os.path.isfile(p):
                    return p
    return None


def list_available_agents() -> list[dict]:
    """Daftar semua agen yang terdeteksi di sistem."""
    found = []
    for name in AGENTS:
        path = find_agent_path(name)
        if path:
            found.append({"name": name, "path": path})
    return found
