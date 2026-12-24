#!/usr/bin/env python3
"""OAA - One Command Agent Assist.
Satu command untuk membuat tugas ke Agent 2 dan menunggu hasilnya.

Contoh:
    python oaa.py "perbaiki error di src/app.py"
    python oaa.py "perbaiki error" --file src/app.py --context "import foo di baris 1"
    python oaa.py --status abc12345
    python oaa.py --list
    python oaa.py --agents
"""

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

# Agar modul bridge (core, process_registry) ter-load apa pun cwd-nya.
sys.path.insert(0, str(Path(__file__).resolve().parent))

TASKS = Path(".mcp-tasks")
POLL_INTERVAL = 2
MAX_WAIT = 300  # detik


def _read_task(task_id: str) -> dict | None:
    p = TASKS / f"{task_id}.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return None


def _list_tasks(status_filter: str = None, limit: int = 20) -> list[dict]:
    if not TASKS.exists():
        return []
    tasks = []
    for p in TASKS.glob("*.json"):
        try:
            task = json.loads(p.read_text(encoding="utf-8"))
            if status_filter is None or task.get("status") == status_filter:
                tasks.append(task)
        except Exception:
            continue
    # Sort by created_at desc
    tasks.sort(key=lambda t: t.get("created_at", ""), reverse=True)
    return tasks[:limit]


def create_task(error, file_path, context, role="", roles=None):
    TASKS.mkdir(exist_ok=True)
    task_id = str(uuid.uuid4())[:8]
    if roles is None:
        roles = []
    elif isinstance(roles, str):
        roles = [roles]
    elif not isinstance(roles, list):
        roles = []
    task = {
        "id": task_id,
        "error": error,
        "file": file_path,
        "context": context or "",
        "role": role or "",
        "roles": roles,
        "status": "dispatched",
        "result": None,
        "agent2_output": None,
        "created_at": datetime.now().isoformat(),
        "retry_count": 0,
    }
    (TASKS / f"{task_id}.json").write_text(
        json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return task_id


def wait_for_result(task_id, max_wait=MAX_WAIT):
    p = TASKS / f"{task_id}.json"
    waited = 0
    while waited < max_wait:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("status") in ("completed", "failed"):
                return data
        time.sleep(POLL_INTERVAL)
        waited += POLL_INTERVAL
    return {"error": "timeout", "id": task_id}


def print_task_summary(task: dict):
    """Print a compact task summary."""
    task_id = task.get("id", "?")
    status = task.get("status", "?")
    file_path = task.get("file", "-")
    error = task.get("error", "")[:80]
    created = task.get("created_at", "")[:19].replace("T", " ")
    retry = task.get("retry_count", 0)
    status_icon = {
        "dispatched": "📤",
        "in_progress": "⚙️",
        "completed": "✅",
        "failed": "❌",
    }.get(status, "❓")
    print(f"  {status_icon} {task_id} | {status:12} | {created} | retry:{retry} | {file_path}")
    if error:
        print(f"      {error}")


def main():
    parser = argparse.ArgumentParser(
        description="OAA - Kirim tugas ke Agent 2 (MCP Bridge)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Contoh penggunaan:
  python oaa.py "perbaiki error di src/app.py"
  python oaa.py "ModuleNotFoundError: foo" -f src/app.py -c "import foo di baris 1"
  python oaa.py "perbaiki error" --role backend
  python oaa.py "perbaiki error" --roles frontend,backend,fullstack
  python oaa.py --status abc12345
  python oaa.py --list
  python oaa.py --list --status completed
  python oaa.py --agents
  python oaa.py "perbaiki error" --no-wait
  python oaa.py --stop-idle       # stop worker idle sekarang
  python oaa.py --stop-all        # stop semua worker terdaftar
  python oaa.py --kill abc12345   # bunuh pohon proses yang mengerjakan task
  python oaa.py --registry        # lihat proses bridge yang tercatat
  python oaa.py --clean           # rekap + bersihkan lock + prune task lama
        """,
    )
    parser.add_argument("task", nargs="?", help="Deskripsi tugas / error yang ingin diperbaiki")
    parser.add_argument("--file", "-f", default="", help="Path file yang error")
    parser.add_argument("--context", "-c", default="", help="Konteks tambahan")
    parser.add_argument("--role", default="", help="Spesialisasi role (mis. frontend, backend, qa)")
    parser.add_argument("--roles", default="", help="Multiple roles comma-separated (mis. frontend,backend,fullstack)")
    parser.add_argument("--no-wait", action="store_true", help="Tidak tunggu hasil (async)")
    parser.add_argument("--status", "-s", metavar="ID", help="Cek status tugas berdasarkan ID")
    parser.add_argument("--list", "-l", action="store_true", help="List tugas terbaru")
    parser.add_argument("--filter", choices=["dispatched", "in_progress", "completed", "failed"], help="Filter status untuk --list")
    parser.add_argument("--agents", action="store_true", help="List AI agent yang terdeteksi di sistem")
    parser.add_argument("--wait", type=int, default=MAX_WAIT, help=f"Max wait seconds (default: {MAX_WAIT})")
    # Control & cleanup proses (anti CPU/disk/memori membludak)
    parser.add_argument("--stop-idle", action="store_true",
                        help="Stop sekarang semua worker idle (auto-stop paksa)")
    parser.add_argument("--stop-all", action="store_true",
                        help="Stop semua worker terdaftar di registry")
    parser.add_argument("--kill", metavar="ID",
                        help="Bunuh pohon proses yang mengerjakan task ID (agent CLI/worker), task ditandai 'killed'")
    parser.add_argument("--registry", action="store_true",
                        help="Tampilkan registry proses bridge + status reaper")
    parser.add_argument("--clean", action="store_true",
                        help="Rekap proses mati, bersihkan lock zombie, prune task lama")

    args = parser.parse_args()

    # --agents: list detected AI agents
    if args.agents:
        import shutil
        candidates = [
            ("gemini", "gemini"),
            ("codex", "codex"),
            ("claude", "claude"),
            ("opencode", "opencode"),
        ]
        print("AI Agent terdeteksi:")
        for name_cmd, exe in candidates:
            path = shutil.which(exe)
            status = "✅" if path else "❌"
            print(f"  {status} {name_cmd}: {path or 'tidak ditemukan'}")
        # Extra dirs
        extra_dirs = [
            os.path.expandvars(r"%USERPROFILE%\nodejs_global"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs"),
        ]
        for d in extra_dirs:
            if d and os.path.isdir(d):
                for exe in ["gemini.cmd", "gemini.ps1", "codex.cmd", "claude.cmd", "opencode.cmd", "opencode.ps1"]:
                    p = os.path.join(d, exe)
                    if os.path.isfile(p):
                        print(f"  ✅ {exe.split('.')[0]}: {p}")
        sys.exit(0)

    # --list: list tasks
    if args.list:
        tasks = _list_tasks(args.filter)
        if not tasks:
            print("Tidak ada tugas.")
            sys.exit(0)
        print(f"{'ID':<10} {'Status':<12} {'Created':<19} {'Retry':<5} File")
        print("-" * 80)
        for task in tasks:
            print_task_summary(task)
        sys.exit(0)

    # --status: check specific task
    if args.status:
        task = _read_task(args.status)
        if task:
            print(f"ID: {task['id']}")
            print(f"Status: {task['status']}")
            print(f"File: {task.get('file','')}")
            print(f"Error: {task.get('error','')[:200]}")
            print(f"Created: {task.get('created_at','')}")
            print(f"Started: {task.get('started_at','')}")
            print(f"Completed: {task.get('completed_at','')}")
            print(f"Retry: {task.get('retry_count', 0)}")
            if task.get('diff'):
                print(f"\nDiff Applied:\n{task['diff'][:500]}")
            if task.get('test_output'):
                print(f"\nTest Output:\n{task['test_output'][:500]}")
            if task.get('commands_run'):
                print(f"\nCommands Run:")
                for c in task['commands_run']:
                    print(f"  $ {c['cmd']} (exit: {c['code']})")
            if task.get('result'):
                print(f"\nHasil:\n{task['result'][:1000]}")
        else:
            print(f"Tugas {args.status} tidak ditemukan.")
        sys.exit(0)

    # Control & cleanup proses (registry + reaper)
    if args.stop_idle or args.stop_all or args.kill or args.clean or args.registry:
        import process_registry
        if args.clean:
            sweep = process_registry.run_sweep(force=True)
            print(f"[OAA] Reaper: stopped={sweep.get('stopped')} reaped={sweep.get('reaped')} "
                  f"locks_removed={sweep.get('locks_removed')} "
                  f"pruned_tasks={sweep.get('pruned_tasks')}")
            print(f"[OAA] Autostop: {'aktif' if sweep.get('autostop_enabled') else 'nonaktif'} "
                  f"(idle timeout {sweep.get('idle_timeout_seconds')}s, "
                  f"TTL task {sweep.get('task_ttl_days')} hari)")
        if args.stop_idle:
            stopped = process_registry.stop_idle_workers()
            if stopped:
                for s in stopped:
                    print(f"[OAA] Stop worker idle: pid {s['pid']} ({s.get('tag') or 'default'}) — {s['reason']}")
            else:
                print("[OAA] Tidak ada worker idle yang perlu di-stop.")
        if args.stop_all:
            stopped = process_registry.stop_all_workers()
            if stopped:
                for s in stopped:
                    print(f"[OAA] Stop worker: pid {s['pid']} ({s.get('tag') or 'default'})")
            else:
                print("[OAA] Tidak ada worker terdaftar untuk di-stop.")
        if args.kill:
            import core
            res = core.kill_task(args.kill)
            if res.get("killed"):
                print(f"[OAA] Pohon proses pid {res.get('pid')} task {args.kill} di-kill. "
                      f"Task ditandai 'killed' (tak di-ambil ulang).")
            else:
                print(f"[OAA] Task {args.kill} tak punya proses hidup untuk di-kill "
                      f"(sudah selesai atau belum tercatat).")
        if args.registry:
            st = process_registry.registry_status()
            print(f"[OAA] Registry proses ({len(st['processes'])} tercatat):")
            for p in st["processes"]:
                mark = "✅ hidup" if p["alive"] else "❌ mati"
                idle = f", idle {int(p['idle_seconds'])}s" if p.get("idle_seconds") is not None else ""
                print(f"  {mark} pid {p['pid']} | {p.get('kind')} | tag={p.get('tag') or '-'} | "
                      f"owner={p.get('owner') or '-'} | spawn={str(p.get('spawned_at'))[:19]}{idle}")
            print(f"[OAA] Autostop: {'aktif' if st['autostop_enabled'] else 'nonaktif'} "
                  f"(idle timeout {st['idle_timeout_seconds']}s, TTL task {st['task_ttl_days']} hari)")
        sys.exit(0)

    # Create new task
    if not args.task:
        parser.print_help()
        sys.exit(1)

    roles_list = [r.strip() for r in args.roles.split(",") if r.strip()] if args.roles else []
    task_id = create_task(args.task, args.file, args.context, args.role, roles_list)
    print(f"[OAA] Tugas dibuat: {task_id}")
    print(f"[OAA] File: {args.file or '-'}")
    print(f"[OAA] Task: {args.task[:100]}")
    if args.role:
        print(f"[OAA] Role: {args.role}")
    if roles_list:
        print(f"[OAA] Roles: {', '.join(roles_list)}")

    if args.no_wait:
        print("[OAA] Tugas dikirim (async). Gunakan 'python oaa.py --status <id>' untuk cek hasil.")
        return

    print(f"[OAA] Menunggu Agent 2 selesai (max {args.wait}s)...")
    result = wait_for_result(task_id, max_wait=args.wait)
    print(f"\n=== HASIL Agent 2 ({task_id}) ===")
    if result.get("error") == "timeout":
        print("Timeout: Agent 2 belum selesai.")
        print(f"Cek manual: python oaa.py --status {task_id}")
    else:
        status = result.get("status", "?")
        icon = "✅" if status == "completed" else "❌"
        print(f"{icon} Status: {status}")
        if result.get("diff"):
            print(f"\n--- Diff Applied ---\n{result['diff'][:800]}")
        if result.get("test_output"):
            print(f"\n--- Test Output ---\n{result['test_output'][:800]}")
        if result.get("commands_run"):
            print(f"\n--- Commands Run ---")
            for c in result['commands_run']:
                print(f"  $ {c['cmd']} (exit: {c['code']})")
        print(f"\n--- Report ---\n{result.get('result') or result.get('agent2_output') or '(kosong)'}")


if __name__ == "__main__":
    main()