"""Tests untuk registry agen (agents.py).

Memastikan semua agen kompleks (opencode, claude, gemini, codex, antigravity,
cursor, aider, qwen) punya argumen dispatch (Agent 2) dan call_args (worker)
yang benar, dan server/worker memakai registry.
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent))

import agents
from agents import AGENTS, find_agent_path, list_available_agents, make_dispatch_args


EXPECTED_ARGS = {
    "opencode": ["opencode", "run"],
    "claude": ["claude", "-p"],
    "gemini": ["gemini", "-p"],
    "codex": ["codex", "exec"],
    "antigravity": ["agy", "-p"],
    "cursor": ["cursor-agent", "-p"],
    "aider": ["aider", "--message"],
    "qwen": ["qwen", "-p"],
}


def test_all_expected_agents_registered():
    for name in EXPECTED_ARGS:
        assert name in AGENTS, f"agen '{name}' tidak terdaftar"
        assert AGENTS[name]["exe"]
        assert callable(AGENTS[name]["dispatch"])
        assert callable(AGENTS[name]["call_args"])


def test_dispatch_args_per_agent():
    for name, prefix in EXPECTED_ARGS.items():
        argv = make_dispatch_args(
            name, "abc123", "SyntaxError", "src/app.py", "ctx", "/tmp/.mcp-tasks"
        )
        assert argv[: len(prefix)] == prefix, f"{name}: argv salah: {argv}"
        # Prompt harus memuat elemen tugas
        prompt = " ".join(argv[len(prefix):])
        assert "SyntaxError" in prompt
        assert "src/app.py" in prompt
        assert "abc123" in prompt
        assert "/tmp/.mcp-tasks" in prompt


def test_unknown_agent_fallback_generic():
    argv = make_dispatch_args(
        "someagent", "id1", "err", "f.py", "", "/tmp/tasks"
    )
    assert argv == ["someagent", "run", argv[2]]
    assert "id1" in argv[2]


def test_find_agent_path_returns_none_or_valid():
    path = find_agent_path("antigravity")
    assert path is None or Path(path).exists()


def test_list_available_agents_valid():
    for item in list_available_agents():
        assert item["name"] in AGENTS
        assert Path(item["path"]).exists()


def test_server_uses_registry():
    """server.py harus memanggil make_dispatch_args, bukan hardcode 'run'."""
    src = Path(__file__).parent.joinpath("server.py").read_text(encoding="utf-8")
    assert "make_dispatch_args" in src
    assert "list_available_agents" in src
    assert 'agent_cmd, "run",' not in src


def test_worker_uses_registry():
    """worker.py harus memakai AGENTS dari agents.py, bukan hardcode per-agen."""
    src = Path(__file__).parent.joinpath("worker.py").read_text(encoding="utf-8")
    assert "from agents import AGENTS" in src
    assert 'AI_AGENT == "antigravity"' not in src
    assert 'AI_AGENT == "codex"' not in src
