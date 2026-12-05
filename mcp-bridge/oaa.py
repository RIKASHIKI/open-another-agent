#!/usr/bin/env python3
"""OAA - One Command Agent Assist.
Satu command untuk membuat tugas ke Agent 2 dan menunggu hasilnya.

Contoh:
    python oaa.py "perbaiki error di src/app.py"
    python oaa.py "perbaiki error" --file src/app.py --context "import foo error"
"""

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

TASKS = Path(".mcp-tasks")
POLL_INTERVAL = 2
MAX_WAIT = 300  # detik


def _read_task(task_id: str) -> dict | None:
    p = TASKS / f"{task_id}.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return None


def create_task(error, file_path, context):
    TASKS.mkdir(exist_ok=True)
    task_id = str(uuid.uuid4())[:8]
    task = {
        "id": task_id,
        "error": error,
        "file": file_path,
        "context": context or "",
        "status": "dispatched",
        "result": None,
        "agent2_output": None,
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
            if data.get("status") == "completed":
                return data
        time.sleep(POLL_INTERVAL)
        waited += POLL_INTERVAL
    return {"error": "timeout", "id": task_id}


def main():
    parser = argparse.ArgumentParser(description="OAA - kirim tugas ke Agent 2")
    parser.add_argument("task", nargs="?", help="Deskripsi tugas / error yang ingin diperbaiki")
    parser.add_argument("--file", "-f", default="", help="Path file yang error")
    parser.add_argument("--context", "-c", default="", help="Konteks tambahan")
    parser.add_argument("--no-wait", action="store_true", help="Tidak tunggu hasil")
    parser.add_argument("--status", "-s", metavar="ID", help="Cek status tugas berdasarkan ID")
    args = parser.parse_args()

    if args.status:
        task = _read_task(args.status)
        if task:
            print(f"ID: {task['id']}")
            print(f"Status: {task['status']}")
            print(f"File: {task.get('file','')}")
            print(f"Error: {task.get('error','')[:100]}")
            if task.get('result'):
                print(f"Hasil: {task['result'][:300]}")
        else:
            print(f"Tugas {args.status} tidak ditemukan.")
        sys.exit(0)

    if not args.task:
        parser.print_help()
        sys.exit(1)

    task_id = create_task(args.task, args.file, args.context)
    print(f"[OAA] Tugas dibuat: {task_id}")
    print(f"[OAA] File: {args.file or '-'}")
    print(f"[OAA] Task: {args.task[:80]}")

    if args.no_wait:
        print("[OAA] Tugas dikirim. Gunakan 'python oaa.py --status <id>' untuk cek hasil.")
        return

    print("[OAA] Menunggu Agent 2 selesai...")
    result = wait_for_result(task_id)
    print(f"\n=== HASIL Agent 2 ({task_id}) ===")
    if result.get("error") == "timeout":
        print("Timeout: Agent 2 belum selesai.")
        print(f"Cek manual: python oaa.py --status {task_id}")
    else:
        print(result.get("result") or result.get("agent2_output") or "(kosong)")


if __name__ == "__main__":
    main()
