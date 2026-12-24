"""Tests untuk fitur kontrol & pembersihan proses (anti CPU/disk/memori penuh):

- process_registry: record, auto-stop idle, stop_all, reaping, lock zombie,
  pruning task, throttle sweep.
- core: kill_task + sidecar .proc, pid_alive dengan cache.
- server: tool worker_control (stop_idle/stop_all/status) dan kill_task.

Semua test memakai tasks dir temporer (pola Base); tak ada proses nyata.
Mock Popen di registry dibersihkan di teardown agar tak bocor antar test.
"""

import json
import os
import shutil
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import sys
sys.path.insert(0, str(Path(__file__).parent))

import core
import process_registry
from core import (
    set_workspace_root,
    set_tasks_dir,
    write_task_atomic,
    read_task,
    write_task_proc,
    remove_task_proc,
    task_proc_path,
    kill_task,
)
from server import handle_call_tool, TOOLS


class Base:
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
        # Isolasi: buang mock Popen di registry + cache pid (tak boleh bocor
        # ke test lain / proses nyata).
        process_registry._live_procs.clear()
        core._PID_ALIVE_CACHE.clear()

    def _params(self, name, arguments=None):
        p = MagicMock()
        p.name = name
        p.arguments = arguments or {}
        return p

    def _mock_proc(self, pid: int):
        """Popen mock: poll() -> None artinya masih hidup."""
        m = MagicMock()
        m.pid = pid
        m.poll.return_value = None
        return m


class TestRegistryRecords(Base):
    """Record .processes/<pid>.json: tulis, baca, busy/idle."""

    def test_register_writes_record_and_returns_pid(self):
        proc = self._mock_proc(12345)
        pid = process_registry.register(proc, "worker", tag="w1", owner="owner-a")
        assert pid == 12345
        rec = process_registry._read_record(12345)
        assert rec is not None
        assert rec["kind"] == "worker"
        assert rec["tag"] == "w1"
        assert rec["owner"] == "owner-a"
        assert rec["idle_since"] is None
        # poll() None => dianggap hidup tanpa subprocess
        assert process_registry.is_pid_alive(12345) is True

    def test_register_rejects_non_int_pid(self):
        m = MagicMock()
        m.pid = "abc"
        assert process_registry.register(m, "worker") is None

    def test_mark_idle_then_busy(self):
        process_registry._write_record(777, {"pid": 777, "kind": "worker", "idle_since": None})
        process_registry.mark_idle(777)
        first = process_registry._read_record(777)["idle_since"]
        assert first is not None
        # mark_idle ulang tak menggeser timer (hanya diisi sekali)
        process_registry.mark_idle(777)
        assert process_registry._read_record(777)["idle_since"] == first
        process_registry.mark_busy(777)
        assert process_registry._read_record(777)["idle_since"] is None

    def test_mark_unregistered_pid_is_noop(self):
        process_registry.mark_idle(99999)
        process_registry.mark_busy(99999)
        assert process_registry._read_record(99999) is None

    def test_registry_status_snapshot(self):
        process_registry._write_record(4321, {
            "pid": 4321, "kind": "worker", "tag": "w", "owner": "",
            "idle_since": None,
        })
        status = process_registry.registry_status()
        assert any(e["pid"] == 4321 for e in status["processes"])
        assert "autostop_enabled" in status
        assert status["idle_timeout_seconds"] == process_registry.IDLE_TIMEOUT


class TestStopIdleWorkers(Base):
    """Auto-stop: worker idle lebih dari IDLE_TIMEOUT tanpa antrean task."""

    def _register_idle_worker(self, pid: int, idle_seconds_ago: int):
        proc = self._mock_proc(pid)
        pid2 = process_registry.register(proc, "worker", tag="w")
        assert pid2 == pid
        process_registry.mark_idle(pid)
        # Geser idle_since ke masa lalu (simulasi worker menganggur lama)
        rec = process_registry._read_record(pid)
        rec["idle_since"] = (datetime.now() - timedelta(seconds=idle_seconds_ago)).isoformat()
        process_registry._write_record(pid, rec)

    def test_idle_over_timeout_stopped(self):
        self._register_idle_worker(12345, 1000)
        with patch.object(process_registry, "IDLE_TIMEOUT", 60):
            with patch("core.list_dispatched_tasks", return_value=[]):
                with patch.object(process_registry, "_terminate_pid", return_value=True):
                    stopped = process_registry.stop_idle_workers()
        assert [s["pid"] for s in stopped] == [12345]
        assert "idle > 60s" in stopped[0]["reason"]
        assert process_registry._read_record(12345) is None  # record dibuang

    def test_idle_under_timeout_untouched(self):
        self._register_idle_worker(12345, 10)
        with patch.object(process_registry, "IDLE_TIMEOUT", 60):
            with patch("core.list_dispatched_tasks", return_value=[]):
                with patch.object(process_registry, "_terminate_pid") as term:
                    stopped = process_registry.stop_idle_workers()
        assert stopped == []
        term.assert_not_called()

    def test_busy_worker_not_stopped(self):
        proc = self._mock_proc(22222)
        process_registry.register(proc, "worker")
        # idle_since None (busy) => tak boleh di-kill
        with patch("core.list_dispatched_tasks", return_value=[]):
            with patch.object(process_registry, "_terminate_pid") as term:
                stopped = process_registry.stop_idle_workers()
        assert stopped == []
        term.assert_not_called()

    def test_stopped_when_no_dispatched_tasks(self):
        """Ada task antrean (dispatched) => worker jangan di-kill."""
        self._register_idle_worker(12345, 1000)
        write_task_atomic({"id": "q1", "status": "dispatched",
                           "created_at": datetime.now().isoformat()})
        with patch.object(process_registry, "IDLE_TIMEOUT", 60):
            with patch("core.list_dispatched_tasks",
                       return_value=[Path(".mcp-tasks/q1.json")]):
                with patch.object(process_registry, "_terminate_pid") as term:
                    stopped = process_registry.stop_idle_workers()
        assert stopped == []
        term.assert_not_called()

    def test_autostop_disabled(self):
        self._register_idle_worker(12345, 1000)
        with patch.object(process_registry, "AUTOSTOP_ENABLED", False):
            with patch.object(process_registry, "_terminate_pid") as term:
                stopped = process_registry.stop_idle_workers()
        assert stopped == []
        term.assert_not_called()

    def test_agent_records_not_stopped_by_stop_idle(self):
        """stop_idle hanya menyentuh kind='worker', bukan agent CLI."""
        proc = self._mock_proc(33333)
        process_registry.register(proc, "agent", owner="t9")
        with patch.object(process_registry, "IDLE_TIMEOUT", 0):
            with patch("core.list_dispatched_tasks", return_value=[]):
                with patch.object(process_registry, "_terminate_pid") as term:
                    stopped = process_registry.stop_idle_workers()
        assert stopped == []
        term.assert_not_called()


class TestStopAllWorkers(Base):
    def test_stop_all_live_and_remove_record(self):
        proc = self._mock_proc(44444)
        process_registry.register(proc, "worker", tag="w")
        lock = Path(".mcp-tasks") / "worker-w.lock"
        lock.write_text("44444")
        with patch.object(process_registry, "_terminate_pid", return_value=True):
            stopped = process_registry.stop_all_workers()
        assert [s["pid"] for s in stopped] == [44444]
        assert process_registry._read_record(44444) is None
        assert not lock.exists()  # lock ikut dibersihkan

    def test_stop_all_reaps_dead_records(self):
        process_registry._write_record(55555, {"pid": 55555, "kind": "worker", "tag": "w"})
        with patch.object(process_registry, "is_pid_alive", return_value=False):
            with patch.object(process_registry, "_terminate_pid") as term:
                stopped = process_registry.stop_all_workers()
        assert stopped == []
        term.assert_not_called()
        assert process_registry._read_record(55555) is None  # reaped


class TestCleanDeadWorkerLocks(Base):
    def test_dead_pid_lock_removed_live_kept_corrupt_removed(self):
        d = Path(".mcp-tasks")
        (d / "worker.lock").write_text("11111")
        (d / "worker-live.lock").write_text("22222")
        (d / "worker-bad.lock").write_text("bukan-pid")
        with patch.object(process_registry, "is_pid_alive",
                         side_effect=lambda pid: pid == 22222):
            removed = process_registry.clean_dead_worker_locks()
        assert "worker.lock" in removed
        assert "worker-bad.lock" in removed
        assert not (d / "worker.lock").exists()
        assert not (d / "worker-bad.lock").exists()
        assert (d / "worker-live.lock").exists()


class TestPruneTasks(Base):
    def test_old_final_task_pruned(self):
        old = datetime.now() - timedelta(days=30)
        write_task_atomic({"id": "old1", "status": "completed",
                           "created_at": old.isoformat(),
                           "completed_at": old.isoformat()})
        removed = process_registry.prune_tasks(ttl_days=7)
        assert removed == 1
        assert read_task("old1") is None

    def test_recent_final_task_kept(self):
        now = datetime.now()
        write_task_atomic({"id": "new1", "status": "failed",
                           "created_at": now.isoformat(),
                           "completed_at": now.isoformat()})
        removed = process_registry.prune_tasks(ttl_days=7)
        assert removed == 0
        assert read_task("new1") is not None

    def test_in_progress_never_pruned(self):
        old = datetime.now() - timedelta(days=30)
        write_task_atomic({"id": "run1", "status": "in_progress",
                           "created_at": old.isoformat(),
                           "started_at": old.isoformat()})
        removed = process_registry.prune_tasks(ttl_days=7)
        assert removed == 0
        assert read_task("run1")["status"] == "in_progress"

    def test_killed_task_pruned_after_ttl(self):
        old = datetime.now() - timedelta(days=30)
        write_task_atomic({"id": "kd1", "status": "killed",
                           "created_at": old.isoformat(),
                           "completed_at": old.isoformat()})
        assert process_registry.prune_tasks(ttl_days=7) == 1

    def test_corrupt_json_removed(self):
        Path(".mcp-tasks/corrupt.json").write_text("{bukan json")
        assert process_registry.prune_tasks(ttl_days=7) == 1

    def test_prune_removes_claim_file_too(self):
        old = datetime.now() - timedelta(days=30)
        write_task_atomic({"id": "cl1", "status": "completed",
                           "created_at": old.isoformat(),
                           "completed_at": old.isoformat()})
        claim = Path(".mcp-tasks/cl1.claim")
        claim.write_text("{}")
        process_registry.prune_tasks(ttl_days=7)
        assert not claim.exists()


class TestRunSweep(Base):
    def test_sweep_result_fields(self):
        res = process_registry.run_sweep(force=True)
        for key in ("stopped", "reaped", "locks_removed", "pruned_tasks",
                    "autostop_enabled", "idle_timeout_seconds", "task_ttl_days"):
            assert key in res
        assert res["skipped"] is False
        # LAST_SWEEP menyimpan ringkasan sweep terakhir
        assert process_registry.LAST_SWEEP.get("skipped") is False

    def test_sweep_throttled(self):
        process_registry._last_sweep = time.monotonic()
        res = process_registry.run_sweep()
        assert res == {"skipped": True}


class TestKillTask(Base):
    """core.kill_task: bunuh pohon proses pemilik task + tandai 'killed'."""

    def test_kill_task_kills_pid_and_marks_killed(self):
        write_task_atomic({"id": "k1", "type": "fix", "status": "in_progress",
                           "created_at": datetime.now().isoformat(),
                           "started_at": datetime.now().isoformat()})
        write_task_proc("k1", 31337)
        with patch("core.pid_alive", return_value=True):
            with patch("process_registry._terminate_pid", return_value=True) as term:
                res = kill_task("k1")
        assert res["killed"] is True
        assert res["pid"] == 31337
        task = read_task("k1")
        assert task["status"] == "killed"
        assert not task_proc_path("k1").exists()
        term.assert_called_once_with(31337)

    def test_kill_task_unknown_id_no_proc(self):
        with patch("core.pid_alive", return_value=False):
            res = kill_task("ghost")
        assert res["killed"] is False

    def test_kill_task_dead_pid_still_marks_killed(self):
        write_task_atomic({"id": "k2", "status": "dispatched",
                           "created_at": datetime.now().isoformat()})
        write_task_proc("k2", 31337)
        with patch("core.pid_alive", return_value=False):
            with patch("process_registry._terminate_pid") as term:
                res = kill_task("k2")
        assert res["killed"] is False
        term.assert_not_called()
        assert read_task("k2")["status"] == "killed"
        assert not task_proc_path("k2").exists()

    def test_completed_task_not_remarked(self):
        write_task_atomic({"id": "k3", "status": "completed",
                           "created_at": datetime.now().isoformat(),
                           "completed_at": datetime.now().isoformat()})
        with patch("core.pid_alive", return_value=False):
            res = kill_task("k3")
        assert res["killed"] is False
        assert read_task("k3")["status"] == "completed"

    def test_write_remove_task_proc_owner_guard(self):
        write_task_proc("k4", 111)
        # pid tak cocok: jangan hapus (mungkin worker lain sudah ganti)
        remove_task_proc("k4", pid=222)
        assert task_proc_path("k4").exists()
        remove_task_proc("k4", pid=111)
        assert not task_proc_path("k4").exists()


class TestWorkerControlTool(Base):
    """MCP tool worker_control: stop_idle / stop_all / status."""

    def test_tools_registered(self):
        names = {t.name for t in TOOLS}
        assert "worker_control" in names
        assert "kill_task" in names

    @pytest.mark.asyncio
    async def test_worker_control_status(self):
        result = await handle_call_tool(None, self._params("worker_control", {"action": "status"}))
        resp = json.loads(result.content[0].text)
        assert "processes" in resp
        assert "autostop_enabled" in resp
        assert "last_sweep" in resp

    @pytest.mark.asyncio
    async def test_worker_control_stop_idle(self):
        with patch.object(process_registry, "stop_idle_workers",
                          return_value=[{"pid": 1, "reason": "idle > 60s"}]):
            result = await handle_call_tool(None, self._params("worker_control", {"action": "stop_idle"}))
        resp = json.loads(result.content[0].text)
        assert resp["stopped"] == [{"pid": 1, "reason": "idle > 60s"}]

    @pytest.mark.asyncio
    async def test_worker_control_stop_all(self):
        with patch.object(process_registry, "stop_all_workers", return_value=[]):
            result = await handle_call_tool(None, self._params("worker_control", {"action": "stop_all"}))
        resp = json.loads(result.content[0].text)
        assert resp["stopped"] == []

    @pytest.mark.asyncio
    async def test_worker_control_unknown_action_is_error(self):
        result = await handle_call_tool(None, self._params("worker_control", {"action": "boom"}))
        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_kill_task_requires_id(self):
        result = await handle_call_tool(None, self._params("kill_task", {}))
        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_kill_task_tool(self):
        with patch("server.core_kill_task",
                   return_value={"task": "t9", "killed": True, "pid": 555}):
            result = await handle_call_tool(None, self._params("kill_task", {"id": "t9"}))
        resp = json.loads(result.content[0].text)
        assert resp["killed"] is True
        assert resp["pid"] == 555


class TestPidAliveCache(Base):
    """core.pid_alive: hasil di-cache (anti spawn tasklist tiap poll)."""

    def test_own_pid_alive(self):
        assert core.pid_alive(os.getpid()) is True

    def _fake_tasklist(self, pid: int):
        fake = MagicMock()
        fake.stdout = f"python.exe {pid} 123 MB"
        return fake

    def test_cache_hit_avoids_subprocess(self):
        fake = self._fake_tasklist(99998)
        with patch("core.subprocess.run", return_value=fake) as m:
            assert core.pid_alive(99998) is True
            assert core.pid_alive(99998) is True  # cache, bukan tasklist lagi
        assert m.call_count == 1

    def test_use_cache_false_forces_fresh_check(self):
        fake = self._fake_tasklist(99998)
        with patch("core.subprocess.run", return_value=fake):
            core.pid_alive(99998)  # isi cache
        with patch("core.subprocess.run", return_value=fake) as m:
            assert core.pid_alive(99998, use_cache=False) is True
        assert m.call_count == 1  # cek segar => subprocess dipanggil

    def test_dead_pid_cached_false(self):
        fake = MagicMock()
        fake.stdout = "INFO: No tasks running with the specified criteria."
        with patch("core.subprocess.run", return_value=fake) as m:
            assert core.pid_alive(88888) is False
            assert core.pid_alive(88888) is False
        assert m.call_count == 1

    def test_ttl_zero_disables_cache(self):
        fake = self._fake_tasklist(99998)
        with patch.object(core, "_PID_ALIVE_TTL", 0):
            with patch("core.subprocess.run", return_value=fake) as m:
                assert core.pid_alive(99998) is True
                assert core.pid_alive(99998) is True
        assert m.call_count == 2  # tanpa cache: selalu cek
