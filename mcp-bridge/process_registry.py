#!/usr/bin/env python3
"""Registry proses yang di-spawn bridge OAA + reaper auto-stop + pruning task.

Menjaga pemakaian sumber daya tetap terbatas (CPU/disk/memori tak membludak):

1. **Registry**: setiap proses yang di-spawn bridge (worker.py oleh server,
   CLI Agent 2 oleh dispatch) tercatat di <tasks_dir>/.processes/<pid>.json
   bersama kind ("worker"/"agent"), tag, owner, dan idle_since.
2. **Auto-stop**: worker yang terdaftar dan menganggur lebih dari
   OAA_IDLE_TIMEOUT detik (tanpa task tertunda) di-kill otomatis oleh reaper.
   Nonaktifkan: OAA_AUTOSTOP=0.
3. **Reaping**: record proses mati dihapus; lock worker* milik pid mati
   dibersihkan (tidak ada lock zombie yang membuat server terus respawn).
4. **Task pruning**: file task .mcp-tasks/*.json yang berstatus final dan
   lebih tua dari OAA_TASK_TTL hari dihapus — antrean tidak tumbuh tak
   terbatas, sehingga scan worker/server/dashboard tidak makin berat.

Sweep dipanggil dari:
- loop utama worker (setiap iterasi, di-throttle OAA_SWEEP_INTERVAL)
- server: saat dispatch task dan tool worker_status/worker_control
- CLI: python oaa.py --clean / --stop-idle / --stop-all
"""

import json
import os
import signal
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

# --- Konfigurasi (env-overridable) -----------------------------------------
# Auto-stop worker idle: "1" aktif (default), "0" nonaktif.
AUTOSTOP_ENABLED = os.environ.get("OAA_AUTOSTOP", "1").strip() != "0"
# Detik menganggur sebelum worker auto-ter-kill (default 300 = 5 menit).
IDLE_TIMEOUT = int(os.environ.get("OAA_IDLE_TIMEOUT", "300"))
# File task final (completed/failed/dispatched) lebih tua dari ini di-prune.
TASK_TTL_DAYS = float(os.environ.get("OAA_TASK_TTL", "7"))
# Jarak minimum antar sweep penuh (throttle; default 60 detik).
SWEEP_INTERVAL = int(os.environ.get("OAA_SWEEP_INTERVAL", "60"))

# Popen yang di-spawn proses ini sendiri (untuk poll()/terminate() tanpa
# subprocess external).
_live_procs: dict[int, subprocess.Popen] = {}
_last_sweep = 0.0


def _dir() -> Path:
    """Folder record proses, mengikuti tasks dir aktif (aman untuk test)."""
    from core import get_tasks_dir
    d = Path(get_tasks_dir()) / ".processes"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _record_path(pid: int) -> Path:
    return _dir() / f"{pid}.json"


def _write_record(pid: int, rec: dict) -> None:
    try:
        _record_path(pid).write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _read_record(pid: int) -> dict | None:
    p = _record_path(pid)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _all_records() -> list[dict]:
    out: list[dict] = []
    for p in _dir().glob("*.json"):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            try:
                p.unlink()  # record korup: buang
            except Exception:
                pass
    return out


def _remove_record(pid: int) -> None:
    _live_procs.pop(pid, None)
    try:
        _record_path(pid).unlink()
    except Exception:
        pass


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


# --- Registry ----------------------------------------------------------------

def register(proc, kind: str, tag: str = "", owner: str = "") -> int | None:
    """Catat proses yang di-spawn. kind: "worker" (worker.py) atau "agent"
    (CLI Agent 2 per task). Mengembalikan pid, atau None bila tak bisa
    (mis. proc mock di test tanpa pid int)."""
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return None
    _live_procs[pid] = proc
    _write_record(pid, {
        "pid": pid,
        "kind": kind,
        "tag": tag,
        "owner": owner,
        "spawned_at": datetime.now().isoformat(),
        "idle_since": None,
    })
    return pid


def mark_busy(pid: int) -> None:
    """Proses sedang mengerjakan task: reset counter idle."""
    p = _record_path(pid)
    if not p.exists():
        return
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        rec["idle_since"] = None
        rec["last_active_at"] = datetime.now().isoformat()
        p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def mark_idle(pid: int) -> None:
    """Proses tak punya kerjaan lagi; mulai hitung idle (hanya sekali)."""
    p = _record_path(pid)
    if not p.exists():
        return
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        if not rec.get("idle_since"):
            rec["idle_since"] = datetime.now().isoformat()
        p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def is_pid_alive(pid: int, use_cache: bool = True) -> bool:
    """Hidup-mati pid: cek handle Popen lokal dulu, lintas proses via core.

    use_cache=False memaksa cek segar (untuk keputusan kill yang tak boleh
    memakai hasil cache pid_alive)."""
    proc = _live_procs.get(pid)
    if proc is not None:
        if proc.poll() is None:
            return True
        _live_procs.pop(pid, None)
        return False
    try:
        from core import pid_alive
        return pid_alive(pid, use_cache=use_cache)
    except Exception:
        return False


# --- Kill --------------------------------------------------------------------

def _terminate_pid(pid: int) -> bool:
    """Kill pid + SELURUH pohon child-nya (agent CLI anak worker ikut mati).

    1) Bila proses ini sendiri yang spawn (Popen di _live_procs):
       core.kill_process_tree (taskkill /F /T di Windows, killpg di POSIX).
    2) Lintas proses (dipanggil oaa.py / server lain): taskkill /T dulu
       (graceful, Windows) atau SIGTERM ke grup (POSIX).
    Fallback terakhir setelah 5 detik: paksa (taskkill /F /T, SIGKILL).
    """
    proc = _live_procs.get(pid)
    if proc is not None:
        try:
            import core
            core.kill_process_tree(proc, force=True)
        except Exception:
            pass
    else:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T"],
                    capture_output=True, text=True, timeout=20,
                )
            else:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    # Kasih waktu graceful; paksa bila masih hidup.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if proc is not None:
            if proc.poll() is not None:
                _live_procs.pop(pid, None)
                return True
        elif not is_pid_alive(pid, use_cache=False):
            return True
        time.sleep(0.5)
    try:
        if proc is not None and proc.poll() is None:
            proc.kill()
            _live_procs.pop(pid, None)
            return True
        if is_pid_alive(pid, use_cache=False):
            if os.name != "nt":
                os.kill(pid, signal.SIGKILL)
            else:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, text=True, timeout=15,
                )
            return True
    except Exception:
        pass
    return not is_pid_alive(pid, use_cache=False)


def _remove_worker_lock(pid: int) -> None:
    """Hapus worker*.lock milik pid (worker yang di-kill tak sempat cleanup)."""
    from core import get_tasks_dir
    d = Path(get_tasks_dir())
    for f in d.glob("worker*.lock"):
        try:
            if int(f.read_text().strip()) == pid:
                f.unlink()
        except Exception:
            pass


def stop_idle_workers() -> list[dict]:
    """Kill semua worker terdaftar yang idle > IDLE_TIMEOUT tanpa task
    tertunda (auto-stop). Hanya worker yang di-registry bridge yang kena —
    worker manual (tanpa record) tidak ikut."""
    stopped: list[dict] = []
    if not AUTOSTOP_ENABLED:
        return stopped
    from core import list_dispatched_tasks
    if len(list_dispatched_tasks()) > 0:
        return stopped  # masih ada antrean: jangan matikan worker
    for rec in _all_records():
        if rec.get("kind") != "worker":
            continue
        pid = int(rec.get("pid", 0))
        if not pid or not is_pid_alive(pid):
            continue
        idle_since = _parse_iso(rec.get("idle_since"))
        if idle_since is None:
            continue  # masih busy atau belum pernah idle
        if (datetime.now() - idle_since).total_seconds() < IDLE_TIMEOUT:
            continue
        if _terminate_pid(pid):
            _remove_record(pid)
            _remove_worker_lock(pid)
            stopped.append({"pid": pid, "tag": rec.get("tag", ""),
                           "reason": f"idle > {IDLE_TIMEOUT}s"})
    return stopped


def stop_all_workers() -> list[dict]:
    """Kill semua worker terdaftar sekarang (paksa, abaikan idle)."""
    stopped: list[dict] = []
    for rec in _all_records():
        if rec.get("kind") != "worker":
            continue
        pid = int(rec.get("pid", 0))
        if not pid:
            continue
        if not is_pid_alive(pid):
            _remove_record(pid)
            _remove_worker_lock(pid)
            continue
        if _terminate_pid(pid):
            _remove_record(pid)
            _remove_worker_lock(pid)
            stopped.append({"pid": pid, "tag": rec.get("tag", ""), "reason": "manual stop"})
    return stopped


# --- Sweep / reaping ---------------------------------------------------------

def _reap_dead_records() -> list[int]:
    """Hapus record proses yang sudah mati (memori & file registry tak menumpuk)."""
    reaped: list[int] = []
    for rec in _all_records():
        pid = int(rec.get("pid", 0))
        if pid and not is_pid_alive(pid):
            _remove_record(pid)
            reaped.append(pid)
    return reaped


def clean_dead_worker_locks() -> list[str]:
    """Hapus worker*.lock yang pid-nya sudah mati (lock zombie)."""
    from core import get_tasks_dir
    d = Path(get_tasks_dir())
    removed: list[str] = []
    if not d.exists():
        return removed
    for f in d.glob("worker*.lock"):
        try:
            pid = int(f.read_text().strip())
        except Exception:
            f.unlink(missing_ok=True)
            removed.append(f.name)
            continue
        if pid and not is_pid_alive(pid):
            f.unlink(missing_ok=True)
            removed.append(f.name)
    return removed


def prune_tasks(ttl_days: float | None = None) -> int:
    """Hapus file task final lebih tua dari TTL. Task in_progress tak
    disentuh (keberatan recovery stale di core.py). Return jumlah dihapus."""
    from core import get_tasks_dir
    ttl = timedelta(days=ttl_days if ttl_days is not None else TASK_TTL_DAYS)
    now = datetime.now()
    d = Path(get_tasks_dir())
    if not d.exists():
        return 0
    removed = 0
    for p in sorted(d.glob("*.json")):
        try:
            task = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            p.unlink(missing_ok=True)
            removed += 1
            continue
        if task.get("status") == "in_progress":
            continue
        ref = task.get("completed_at") or task.get("started_at") or task.get("created_at")
        ts = _parse_iso(ref)
        if ts is None:
            continue
        if now - ts > ttl:
            p.unlink(missing_ok=True)
            (d / f"{p.stem}.claim").unlink(missing_ok=True)
            removed += 1
    return removed


def run_sweep(force: bool = False) -> dict:
    """Satu sweep reaper: auto-stop idle + reaping mati + bersihkan lock +
    prune task. Di-throttle OAA_SWEEP_INTERVAL kecuali force=True."""
    global _last_sweep
    now_ts = time.monotonic()
    if not force and now_ts - _last_sweep < SWEEP_INTERVAL:
        return {"skipped": True}
    _last_sweep = now_ts
    stopped = stop_idle_workers() if AUTOSTOP_ENABLED else []
    result = {
        "skipped": False,
        "stopped": stopped,
        "reaped": _reap_dead_records(),
        "locks_removed": clean_dead_worker_locks(),
        "pruned_tasks": prune_tasks(),
        "autostop_enabled": AUTOSTOP_ENABLED,
        "idle_timeout_seconds": IDLE_TIMEOUT,
        "task_ttl_days": TASK_TTL_DAYS,
    }
    LAST_SWEEP.update(result)
    return result


def registry_status() -> dict:
    """Snapshot registry untuk worker_status / worker_control / dashboard."""
    entries = []
    for rec in _all_records():
        pid = int(rec.get("pid", 0))
        entries.append({
            **rec,
            "alive": is_pid_alive(pid),
            "idle_seconds": (
                (datetime.now() - _parse_iso(rec.get("idle_since"))).total_seconds()
                if rec.get("idle_since") else None
            ),
        })
    return {
        "processes": entries,
        "autostop_enabled": AUTOSTOP_ENABLED,
        "idle_timeout_seconds": IDLE_TIMEOUT,
        "task_ttl_days": TASK_TTL_DAYS,
    }


# Summary sweep terakhir (untuk worker_status saat sweep di-skip karena throttle).
LAST_SWEEP: dict = {}
