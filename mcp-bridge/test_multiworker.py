#!/usr/bin/env python3
"""Tests for multi-worker parallelism: atomic claiming, roles, batch dispatch, results."""

import json
import os
import shutil
import tempfile
import time
import importlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import (
    set_workspace_root,
    set_tasks_dir,
    claim_task,
    release_claim,
    clean_stale_claims,
    pid_alive,
    acquire_file_lock,
    release_file_lock,
    file_lock,
    FileLockError,
    write_task_atomic,
    read_task,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    tasks_dir = tmp_path / ".mcp-tasks"
    tasks_dir.mkdir()
    monkeypatch.chdir(tmp_path)
    set_workspace_root(tmp_path)
    set_tasks_dir(tasks_dir)
    return {"root": tmp_path, "tasks_dir": tasks_dir}


class TestAtomicClaim:
    def test_two_owners_cannot_claim_same_task(self, env):
        assert claim_task("t1", "worker-a") is True
        assert claim_task("t1", "worker-b") is False
        # Claim file still owned by worker-a
        p = env["tasks_dir"] / "t1.claim"
        data = json.loads(p.read_text())
        assert data["owner"] == "worker-a"

    def test_release_claim_only_by_owner(self, env):
        claim_task("t2", "worker-a")
        release_claim("t2", "worker-b")  # Bukan owner -> tidak dihapus
        assert (env["tasks_dir"] / "t2.claim").exists()
        release_claim("t2", "worker-a")
        assert not (env["tasks_dir"] / "t2.claim").exists()

    def test_release_claim_unowned_removes(self, env):
        claim_task("t3", "worker-a")
        release_claim("t3")
        assert not (env["tasks_dir"] / "t3.claim").exists()

    def test_reclaim_after_release(self, env):
        claim_task("t4", "worker-a")
        release_claim("t4", "worker-a")
        assert claim_task("t4", "worker-b") is True

    def test_clean_stale_claims_removes_dead_pid(self, env):
        # Buat klaim milik pid yang (pasti) mati
        p = env["tasks_dir"] / "t5.claim"
        p.write_text(json.dumps({"owner": "x", "pid": 99999999, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}))
        assert pid_alive(99999999) is False
        removed = clean_stale_claims()
        assert "t5" in removed
        assert not p.exists()

    def test_claim_own_pid_not_cleaned(self, env):
        p = env["tasks_dir"] / "t6.claim"
        p.write_text(json.dumps({"owner": "me", "pid": os.getpid(), "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}))
        removed = clean_stale_claims()
        assert "t6" not in removed


class TestFileLock:
    def test_mutual_exclusion(self, env):
        f = env["root"] / "data.txt"
        f.write_text("old")
        assert acquire_file_lock(str(f), "owner-a", timeout=0.5) is True
        # Owner lain gagal (lock masih hidup, pid sama hidup)
        assert acquire_file_lock(str(f), "owner-b", timeout=0.5) is False
        release_file_lock(str(f), "owner-a")
        assert acquire_file_lock(str(f), "owner-b", timeout=0.5) is True
        release_file_lock(str(f), "owner-b")

    def test_release_only_owner(self, env):
        f = env["root"] / "d2.txt"
        acquire_file_lock(str(f), "a", 0.5)
        release_file_lock(str(f), "b")  # Tidak boleh
        # Masih terkunci a
        assert acquire_file_lock(str(f), "b", timeout=0.5) is False
        release_file_lock(str(f), "a")
        assert acquire_file_lock(str(f), "c", timeout=0.5) is True
        release_file_lock(str(f), "c")

    def test_file_lock_contextmanager_raises_on_timeout(self, env):
        f = env["root"] / "d3.txt"
        acquire_file_lock(str(f), "a", 0.5)
        with pytest.raises(FileLockError):
            with file_lock(str(f), "b", timeout=0.5):
                pass
        release_file_lock(str(f), "a")

    def test_stale_lock_takeover(self, env):
        f = env["root"] / "d4.txt"
        p = None
        # Buat lock milik pid mati
        lock_dir = env["tasks_dir"] / ".file-locks"
        import hashlib
        key = hashlib.sha1(str(f.resolve()).encode()).hexdigest()[:16]
        p = lock_dir / f"{key}.lock"
        lock_dir.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"owner": "dead", "pid": 99999999, "epoch": time.time()}))
        assert pid_alive(99999999) is False
        assert acquire_file_lock(str(f), "new-owner", 0.5) is True
        release_file_lock(str(f), "new-owner")


class TestWorkerProcessTask:
    """Test worker.process_task (atomic claim gate) + task_matches_role, tanpa main loop."""

    @pytest.fixture
    def worker(self, env):
        import importlib
        import worker
        with patch.dict(os.environ, {"WORKER_ID": "test-w1", "WORKER_ROLE": "", "AI_AGENT": ""}):
            importlib.reload(worker)
        return worker

    def test_process_task_claims_and_completes(self, env, worker):
        task = {
            "id": "p1", "type": "fix", "error": "x", "file": "f.py",
            "context": "", "status": "dispatched", "retry_count": 0,
        }
        write_task_atomic(task)
        with patch.object(worker, "fix_task", return_value={"result": "ok", "agent2_output": "ok"}):
            assert worker.process_task(task) is True
        saved = read_task("p1")
        assert saved["status"] == "completed"
        # Klaim sudah dibersihkan
        assert not (env["tasks_dir"] / "p1.claim").exists()

    def test_process_task_loses_claim(self, env, worker):
        task = {"id": "p2", "type": "fix", "error": "x", "file": "f.py", "status": "dispatched", "retry_count": 0}
        write_task_atomic(task)
        claim_task("p2", "other-owner")
        with patch.object(worker, "fix_task") as mock_fix:
            assert worker.process_task(task) is False
        mock_fix.assert_not_called()
        release_claim("p2")

    def test_task_matches_role(self, env, worker):
        # Generic worker (no WORKER_ROLE) only accepts generic tasks (no role, no roles)
        assert worker.task_matches_role({}) is True  # generic task
        assert worker.task_matches_role({"role": "frontend"}) is False  # role-specific task
        assert worker.task_matches_role({"roles": ["frontend"]}) is False  # roles array task
        
        # Specialized worker (WORKER_ROLE=frontend)
        with patch.dict(os.environ, {"WORKER_ROLE": "frontend"}):
            importlib.reload(worker)
        assert worker.task_matches_role({"role": "frontend"}) is True  # matching role
        assert worker.task_matches_role({"roles": ["frontend"]}) is True  # matching roles array
        assert worker.task_matches_role({"roles": ["frontend", "fullstack"]}) is True  # one match in array
        assert worker.task_matches_role({"role": "backend"}) is False  # non-matching role
        assert worker.task_matches_role({"roles": ["backend"]}) is False  # non-matching roles array
        assert worker.task_matches_role({}) is False  # generic task NOT taken by specialist

    def test_max_retries_gate_before_claim(self, env, worker):
        task = {"id": "p3", "type": "fix", "error": "x", "file": "f.py", "status": "dispatched", "retry_count": 99}
        write_task_atomic(task)
        with patch.object(worker, "fix_task") as mock_fix:
            assert worker.process_task(task) is True
        mock_fix.assert_not_called()
        assert read_task("p3")["status"] == "failed"


class TestServerBatchAndResults:
    """dispatch_batch + results via handle_call_tool."""

    @pytest.fixture
    def server(self, env):
        import server
        with patch("server.ensure_worker_running", return_value={"running": True, "pid": 123, "restarted": False}):
            yield server

    def _params(self, name, arguments=None):
        p = MagicMock()
        p.name = name
        p.arguments = arguments or {}
        return p

    @pytest.mark.asyncio
    async def test_dispatch_batch_creates_all_tasks(self, env, server):
        resp = await server.handle_call_tool(
            None,
            self._params("dispatch_batch", {
                "tasks": [
                    {"error": "bug a", "file": "a.py", "role": "frontend"},
                    {"error": "bug b", "file": "b.py", "agent": "gemini", "role": "backend"},
                ],
            }),
        )
        assert resp.is_error is not True
        data = json.loads(resp.content[0].text)
        assert data["count"] == 2
        assert len(data["task_ids"]) == 2
        t1 = read_task(data["task_ids"][0])
        assert t1["role"] == "frontend"
        assert t1["status"] == "dispatched"
        t2 = read_task(data["task_ids"][1])
        assert t2["agent"] == "gemini"
        assert t2["role"] == "backend"

    @pytest.mark.asyncio
    async def test_dispatch_batch_validates_items(self, env, server):
        resp = await server.handle_call_tool(
            None,
            self._params("dispatch_batch", {"tasks": [{}]}),
        )
        # item kosong: bukan fix (tak ada error/file), bukan ask/delegate (tak ada instruction)
        assert resp.is_error is True
        resp2 = await server.handle_call_tool(
            None,
            self._params("dispatch_batch", {"tasks": [{"type": "ask"}]}),
        )
        assert resp2.is_error is True  # ask tanpa instruction

    @pytest.mark.asyncio
    async def test_results_waits_and_collects(self, env, server):
        # Dispatch 2 task, tandai salah satu langsung completed
        resp = await server.handle_call_tool(
            None,
            self._params("dispatch_batch", {
                "tasks": [
                    {"error": "e1", "file": "a.py"},
                    {"error": "e2", "file": "b.py"},
                ],
            }),
        )
        ids = json.loads(resp.content[0].text)["task_ids"]
        done_task = read_task(ids[0])
        done_task["status"] = "completed"
        done_task["result"] = "fixed!"
        write_task_atomic(done_task)

        # Patch time.sleep agar tak lama; gunakan timeout kecil + hasil sebagian selesai
        out = await server.handle_call_tool(
            None,
            self._params("results", {"ids": ids, "timeout": 0.01}),
        )
        assert out.is_error is not True
        data = json.loads(out.content[0].text)
        assert data["timed_out"] is True
        statuses = {e["id"]: e["status"] for e in data["results"]}
        assert statuses[ids[0]] == "completed"
        assert "result" in data["results"][0]

    @pytest.mark.asyncio
    async def test_results_all_done_returns_immediately(self, env, server):
        t = {"id": "rd1", "type": "fix", "error": "e", "file": "f.py", "status": "completed", "result": "done", "retry_count": 0}
        write_task_atomic(t)
        out = await server.handle_call_tool(None, self._params("results", {"ids": ["rd1"]}))
        data = json.loads(out.content[0].text)
        assert data["all_done"] is True
        assert data["timed_out"] is False
        assert data["results"][0]["result"] == "done"

    @pytest.mark.asyncio
    async def test_results_not_found_id(self, env, server):
        out = await server.handle_call_tool(None, self._params("results", {"ids": ["no-such-id"]}))
        data = json.loads(out.content[0].text)
        assert data["results"][0]["status"] == "not_found"
        assert data["all_done"] is True

    @pytest.mark.asyncio
    async def test_fix_accepts_agent_and_role(self, env, server):
        with patch("server.make_dispatch_args", return_value=[]) as _md, \
             patch("server.subprocess.Popen") as mock_popen, \
             patch("server.ensure_worker_running", return_value={"running": True}):
            resp = await server.handle_call_tool(
                None,
                self._params("fix", {
                    "error": "boom", "file": "a.py",
                    "agent": "claude", "role": "qa",
                }),
            )
        assert resp.is_error is not True
        data = json.loads(resp.content[0].text)
        task = read_task(data["id"])
        assert task["agent"] == "claude"
        assert task["role"] == "qa"
