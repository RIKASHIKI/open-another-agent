#!/usr/bin/env python3
"""Core shared module for open-another-agent - common utilities, security, and task management."""

import json
import os
import shlex
import signal
import subprocess
import sys
import time
import hashlib
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime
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

# Config (env-overridable)
MAX_RETRIES_LIMIT = int(os.environ.get("MAX_RETRIES", "3"))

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


# --- Kill pohon proses (anti proses yatim) --------------------------------
# Akar masalah sumber daya 100%: subprocess.run(timeout=...) di Windows hanya
# membunuh anak langsung (cmd.exe), cucu-cucunya (pytest, node, CLI agent)
# menjadi yatim dan menumpuk. Helper di bawah membunuh SELURUH pohon.


def spawn_tracked(argv, **kwargs) -> subprocess.Popen:
    """Spawn proses dengan grup/session sendiri agar kill_process_tree bisa
    membunuh seluruh pohon.

    POSIX: start_new_session=True (session/grup sendiri -> killpg).
    Windows: CREATE_NEW_PROCESS_GROUP (grup sendiri; tree-kill via taskkill /T).
    Nilai eksplisit dari caller tetap diutamakan.
    """
    if kwargs.get("creationflags") is None:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    if kwargs.get("start_new_session") is None:
        kwargs["start_new_session"] = os.name != "nt"
    return subprocess.Popen(argv, **kwargs)


def kill_process_tree(proc, force: bool = False, timeout: float = 5.0) -> bool:
    """Bunuh Popen beserta SELURUH pohon anak (anti proses yatim).

    Windows: taskkill /F /T dari root (cmd.exe + cucu-cucunya). force=False
    memberi kesempatan graceful dulu (terminate root). POSIX: SIGTERM/SIGKILL
    ke process group (spawn dengan start_new_session). Return True bila
    pohon sudah mati.
    """
    pid = getattr(proc, "pid", None)
    if pid is None:
        return True
    try:
        if os.name == "nt":
            if proc.poll() is None and not force:
                # Graceful dulu: cukup root; anak biasanya ikut menutup.
                proc.terminate()
                try:
                    proc.wait(timeout=timeout)
                    return True
                except subprocess.TimeoutExpired:
                    pass
            # Paksa + seluruh pohon: taskkill /T membunuh root + keturunan.
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, text=True, timeout=20,
            )
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
            return True
        # POSIX: bunuh seluruh group
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(os.getpgid(pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            if proc.poll() is None:
                proc.kill()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        return True
    except Exception:
        return False


# Cache singkat hasil pid_alive: memanggil tasklist tiap poll per klaim
# (lihat clean_stale_claims) membuat CPU/IO sia-sia. TTL kecil aman karena
# pengecekan hidup-mati hanya untuk keputusan 'stale' yang toleran delay.
_PID_ALIVE_CACHE: dict[int, tuple[bool, float]] = {}
_PID_ALIVE_TTL = float(os.environ.get("OAA_PID_ALIVE_TTL", "2"))  # detik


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
        
        # On Windows with pytest fd capture, subprocess pipes can get invalid handle errors
        # because pytest replaces stdout/stderr with non-inheritable handles.
        # Workaround: Use temp files for output capture on Windows when under pytest.
        import tempfile
        import sys
        
        # Check if we're likely running under pytest fd capture
        # (pytest replaces sys.stdout.fileno() with a pipe that can't be duplicated)
        use_temp_files = (os.name == "nt" and 
                          hasattr(sys.stdout, 'fileno') and
                          'pytest' in sys.modules)
        
        if use_temp_files:
            # Use temp files for stdout/stderr capture with shell redirection
            # This avoids the handle inheritance issue on Windows
            import tempfile
            with tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix='.out') as stdout_f, \
                 tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix='.err') as stderr_f:
                stdout_path = stdout_f.name
                stderr_path = stderr_f.name
            
            try:
                # Use shell redirection to write output to files
                # This bypasses the handle inheritance issue
                shell_cmd = f'"{args[0]}" ' + ' '.join(f'"{arg}"' if ' ' in arg else arg for arg in args[1:])
                shell_cmd += f' > "{stdout_path}" 2> "{stderr_path}"'
                
                # Popen + timeout manual: saat timeout, SELURUH pohon
                # (cmd.exe + anak2nya) dibunuh, bukan hanya anak langsung.
                proc = spawn_tracked(shell_cmd, shell=True, cwd=cwd or os.getcwd())
                timed_out = False
                try:
                    proc.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    kill_process_tree(proc, force=True)
                if timed_out:
                    return -1, f"Timeout after {timeout}s (pohon proses dibersihkan)"
                with open(stdout_path, 'r') as f:
                    stdout = f.read()
                with open(stderr_path, 'r') as f:
                    stderr = f.read()
                return proc.returncode, stdout + stderr
            finally:
                # Clean up temp files
                try:
                    os.unlink(stdout_path)
                    os.unlink(stderr_path)
                except OSError:
                    pass
        else:
            # Normal path - use pipes
            # spawn_tracked: POSIX => session/grup baru (killpg); Windows =>
            # grup proses sendiri (taskkill /F /T) sehingga timeout tidak
            # meninggalkan anak yatim yang memakan CPU/disk.
            proc = spawn_tracked(
                args,
                capture_output=True,
                text=True,
                cwd=cwd or os.getcwd(),
                close_fds=os.name != "nt",
            )
            timed_out = False
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_process_tree(proc, force=True)
                out, err = b"", b""
            if timed_out:
                return -1, f"Timeout after {timeout}s (pohon proses dibersihkan)"
            return proc.returncode, (out or "").decode(errors="replace") + (err or "").decode(errors="replace")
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
# Use centralized TASKS_DIR from core; overridden via MCP_TASKS_DIR env var or set_tasks_dir()
_TASKS_DIR: Path | None = None


def get_tasks_dir() -> Path:
    """Get the tasks directory, resolved to absolute path.

    Priority:
    1. MCP_TASKS_DIR environment variable
    2. .mcp-tasks alongside this module
    """
    global _TASKS_DIR
    if _TASKS_DIR is not None:
        return _TASKS_DIR

    env_dir = os.environ.get("MCP_TASKS_DIR")
    if env_dir:
        _TASKS_DIR = Path(env_dir)
        return _TASKS_DIR

    # Default: .mcp-tasks alongside this module
    default = Path(__file__).resolve().parent / ".mcp-tasks"
    _TASKS_DIR = default if default.exists() else Path(".mcp-tasks")
    return _TASKS_DIR


def set_tasks_dir(path: Path) -> None:
    """Set the tasks directory (for testing).  Overrides the default resolution."""
    global _TASKS_DIR, TASKS_DIR
    _TASKS_DIR = path.resolve()
    TASKS_DIR = _TASKS_DIR


# Backward compatibility - TASKS_DIR always reflects current configuration
# (set at import time or via set_tasks_dir())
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


# Task yang menggantung lebih lama dari ini dianggap stale (worker mati/hang)
STALE_TASK_TIMEOUT = int(os.environ.get("STALE_TASK_TIMEOUT", "600"))  # seconds


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def task_age_seconds(task: dict, now: datetime | None = None) -> float | None:
    """Umur task sejak started_at/created_at dalam detik (None jika tak tahu)."""
    now = now or datetime.now()
    for key in ("started_at", "created_at"):
        ts = _parse_iso(task.get(key))
        if ts:
            return (now - ts).total_seconds()
    return None


def recover_stale_tasks(timeout: int | None = None, now: datetime | None = None) -> list[dict]:
    """Kembalikan task 'in_progress' yang menggantung ke 'dispatched'.

    Satu task hang (mis. CLI agent tidak pernah selesai) tidak boleh
    menahan antrean. Task dengan started_at lebih tua dari `timeout`
    di-reset ke 'dispatched' agar diambil ulang; jika retry_count sudah
    habis, task ditandai 'failed'.
    """
    timeout = timeout if timeout is not None else STALE_TASK_TIMEOUT
    tasks_dir = get_tasks_dir()
    recovered: list[dict] = []
    if not tasks_dir.exists():
        return recovered
    for p in tasks_dir.glob("*.json"):
        try:
            task = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if task.get("status") != "in_progress":
            continue
        age = task_age_seconds(task, now)
        if age is None or age < timeout:
            continue
        retry_count = int(task.get("retry_count", 0))
        if retry_count >= MAX_RETRIES_LIMIT:
            task["status"] = "failed"
            task["result"] = f"Stale task (in_progress {int(age)}s > {timeout}s) after {retry_count} retries"
        else:
            task["status"] = "dispatched"
            task["retry_count"] = retry_count + 1
            task["stale_recovered_at"] = (now or datetime.now()).isoformat()
            task["stale_reason"] = f"in_progress {int(age)}s exceeded {timeout}s timeout"
        write_task_atomic(task)
        recovered.append(task)
    return recovered


def list_all_tasks() -> list[dict]:
    """Semua task, terbaru dulu (untuk worker_status / dashboard)."""
    tasks_dir = get_tasks_dir()
    out: list[dict] = []
    if not tasks_dir.exists():
        return out
    for p in tasks_dir.glob("*.json"):
        try:
            task = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append({
            "id": task.get("id", p.stem),
            "status": task.get("status", "unknown"),
            "type": task.get("type", "fix"),
            "file": task.get("file", ""),
            "instruction": task.get("instruction", ""),
            "error": task.get("error", ""),
            "created_at": task.get("created_at", ""),
            "started_at": task.get("started_at"),
            "completed_at": task.get("completed_at"),
            "age_seconds": task_age_seconds(task),
        })
    out.sort(key=lambda t: t.get("created_at", ""), reverse=True)
    return out


# --- Atomic task claiming (multi-worker aman) ---

def _claim_path(task_id: str) -> Path:
    return get_tasks_dir() / f"{task_id}.claim"


def task_proc_path(task_id: str) -> Path:
    return get_tasks_dir() / f"{task_id}.proc"


def write_task_proc(task_id: str, pid: int) -> None:
    """Simpan PID proses yang mengerjakan task (worker/agent) ke sidecar.

    kill_task() membunuh PID ini + pohon anak-nya. Dipanggil server saat
    spawn agent CLI per task dan worker saat mengambil task."""
    try:
        p = task_proc_path(task_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(pid), encoding="utf-8")
    except Exception:
        pass


def remove_task_proc(task_id: str, pid: int | None = None) -> None:
    """Hapus sidecar .proc task (saat selesai/dibersihkan). Dengan pid:
    hanya hapus bila masih milik pid itu (anti race: worker lain sudah ganti)."""
    try:
        p = task_proc_path(task_id)
        if not p.exists():
            return
        if pid is not None and str(p.read_text().strip()) != str(pid):
            return
        p.unlink()
    except Exception:
        pass


def kill_task(task_id: str) -> dict:
    """Bunuh proses (+pohon) yang mengerjakan task_id.

    Membaca sidecar .proc yang disimpan saat task diambil/dispawn; bila ada,
    pohon proses dibersihkan (agent CLI + anak2nya) lalu task ditandai
    'killed'. Sidecar dihapus. Return status hasil."""
    import process_registry
    proc_file = task_proc_path(task_id)
    result = {"task": task_id, "killed": False, "detail": ""}
    pid: int | None = None
    if proc_file.exists():
        try:
            pid = int(proc_file.read_text().strip())
        except Exception:
            pid = None
    if pid and pid_alive(pid, use_cache=False):
        ok = process_registry._terminate_pid(pid)
        if ok:
            result["killed"] = True
            result["pid"] = pid
            result["detail"] = f"Pohon proses {pid} dibersihkan."
    # Tandai task killed bila masih berjalan (anti re-claim tak terbatas)
    task = read_task(task_id)
    if task and task.get("status") in ("dispatched", "in_progress"):
        task["status"] = "killed"
        task["completed_at"] = datetime.now().isoformat()
        task["result"] = f"Killed via kill_task (pid {pid or '?'})"
        write_task_atomic(task)
    remove_task_proc(task_id, pid)
    return result


def stop_worker_instance(worker_id: str | None = None) -> dict:
    """Stop instance worker (baca worker*.lock) + bersih dari registry."""
    import process_registry
    lock = Path(get_tasks_dir()) / (f"worker-{worker_id}.lock" if worker_id else "worker.lock")
    result = {"worker": worker_id or "default", "stopped": False, "detail": ""}
    if lock.exists():
        try:
            pid = int(lock.read_text().strip())
        except Exception:
            pid = None
        if pid and pid_alive(pid, use_cache=False):
            if process_registry._terminate_pid(pid):
                result["stopped"] = True
                result["detail"] = f"Worker pid {pid} dihentikan."
        lock.unlink(missing_ok=True)
        # Registry: buang record + lock-nya (bukan zombie)
        process_registry._remove_record(pid or 0)
    # Registry: pastikan lock worker lain tak tertinggal
    process_registry.clean_dead_worker_locks()
    return result


def stop_all_bridge_processes() -> dict:
    """Stop SEMUA proses bridge terdaftar (worker + agent) sekarang.
    Untuk shutdown darurat / anti CPU-memori penuh."""
    import process_registry
    stopped_workers = process_registry.stop_all_workers()
    stopped_agents: list[dict] = []
    for rec in process_registry._all_records():
        if rec.get("kind") == "agent":
            pid = int(rec.get("pid", 0))
            if pid and pid_alive(pid, use_cache=False):
                if process_registry._terminate_pid(pid):
                    process_registry._remove_record(pid)
                    stopped_agents.append({"pid": pid, "tag": rec.get("tag", ""), "owner": rec.get("owner", "")})
    return {
        "stopped_workers": stopped_workers,
        "stopped_agents": stopped_agents,
        "total": len(stopped_workers) + len(stopped_agents),
    }


def claim_task(task_id: str, owner: str) -> bool:
    """Klaim task secara atomik (O_CREAT|O_EXCL) agar tidak 2 worker sama task.

    Return True jika klaim diambil, False jika worker lain sudah memegang.
    """
    p = _claim_path(task_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"owner": owner, "pid": os.getpid(), "ts": datetime.now().isoformat()}, f)
    return True


def release_claim(task_id: str, owner: str | None = None) -> None:
    """Bersihkan klaim task. Tanpa owner: hapus apa adanya; dengan owner: hanya pemilik."""
    p = _claim_path(task_id)
    try:
        if not p.exists():
            return
        if owner is None:
            p.unlink()
            return
        data = json.loads(p.read_text(encoding="utf-8"))
        if str(data.get("owner")) == str(owner):
            p.unlink()
    except Exception:
        pass


def pid_alive(pid: int, use_cache: bool = True) -> bool:
    """Cek apakah process masih hidup (Windows & POSIX).

    Hasil di-cache OAA_PID_ALIVE_TTL detik (default 2) karena pengecekan
    ini dipanggil tiap poll per klaim/lock: tanpa cache tiap 3 detik bridge
    spawn 'tasklist' baru — CPU/IO sia-sia. use_cache=False memaksa cek
    segar (untuk kill yang butuh kepastian).
    """
    pid = int(pid)
    if use_cache and _PID_ALIVE_TTL > 0:
        hit = _PID_ALIVE_CACHE.get(pid)
        if hit and (time.monotonic() - hit[1]) < _PID_ALIVE_TTL:
            return hit[0]
    alive: bool
    try:
        if pid == os.getpid():
            alive = True
        elif os.name == "nt":
            res = subprocess.run(
                ["tasklist", "/fi", f"pid eq {pid}"],
                capture_output=True, text=True, timeout=10,
            )
            alive = str(pid) in res.stdout
        else:
            os.kill(pid, 0)
            alive = True
    except ProcessLookupError:
        alive = False
    except Exception:
        alive = False
    if _PID_ALIVE_TTL > 0:
        _PID_ALIVE_CACHE[pid] = (alive, time.monotonic())
        if len(_PID_ALIVE_CACHE) > 512:
            _PID_ALIVE_CACHE.clear()
    return alive


CLAIM_STALE_TIMEOUT = int(os.environ.get("CLAIM_STALE_TIMEOUT", str(STALE_TASK_TIMEOUT)))


def clean_stale_claims(now: datetime | None = None) -> list[str]:
    """Hapus file klaim stale (pemilik mati atau terlalu lama) agar task tak terkunci selamanya."""
    removed: list[str] = []
    tasks_dir = get_tasks_dir()
    if not tasks_dir.exists():
        return removed
    now = now or datetime.now()
    for p in tasks_dir.glob("*.claim"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        ts = _parse_iso(data.get("ts"))
        stale_age = ts is not None and (now - ts).total_seconds() > CLAIM_STALE_TIMEOUT
        stale_pid = False
        pid = data.get("pid")
        if pid and int(pid) != os.getpid():
            stale_pid = not pid_alive(int(pid))
        if stale_age or stale_pid:
            try:
                p.unlink()
                removed.append(p.stem)
            except Exception:
                pass
    return removed


# --- Per-file lock (anti konflik edit paralel) ---

class FileLockError(Exception):
    """Gagal mengambil per-file lock dalam batas timeout."""


FILE_LOCK_STALE_TIMEOUT = int(os.environ.get("FILE_LOCK_STALE_TIMEOUT", "300"))


def _file_lock_path(file_path: str) -> Path:
    key = hashlib.sha1(str(Path(file_path).resolve()).encode("utf-8")).hexdigest()[:16]
    return get_tasks_dir() / ".file-locks" / f"{key}.lock"


def acquire_file_lock(file_path: str, owner: str, timeout: float = 60.0) -> bool:
    """Ambil lock eksklusif per file; blocking hingga `timeout` detik.

    Lock milik pid mati diambil alih (stale takeover). Return False bila tak kebagian.
    """
    p = _file_lock_path(file_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(float(timeout), 0.1)
    while True:
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"owner": owner, "pid": os.getpid(), "epoch": time.time()}, f)
            return True
        except FileExistsError:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                takeover = (
                    not pid_alive(int(data.get("pid", -1)))
                    or time.time() - float(data.get("epoch", 0)) > FILE_LOCK_STALE_TIMEOUT
                )
            except Exception:
                takeover = True
            if takeover:
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                continue
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)
        except Exception:
            return False


def release_file_lock(file_path: str, owner: str | None = None) -> None:
    """Lepaskan per-file lock (hanya oleh pemilik bila owner diberikan)."""
    p = _file_lock_path(file_path)
    try:
        if not p.exists():
            return
        if owner is None:
            p.unlink()
            return
        data = json.loads(p.read_text(encoding="utf-8"))
        if str(data.get("owner")) == str(owner):
            p.unlink()
    except Exception:
        pass


@contextmanager
def file_lock(file_path: str, owner: str, timeout: float = 60.0):
    """Context manager per-file lock; raise FileLockError bila tak kebagian."""
    if not acquire_file_lock(file_path, owner, timeout):
        raise FileLockError(f"File terkunci oleh worker lain: {file_path}")
    try:
        yield
    finally:
        release_file_lock(file_path, owner)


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