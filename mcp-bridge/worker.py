#!/usr/bin/env python3
"""Worker Agent 2 - poll tugas dari MCP Bridge dan eksekusi perbaikan.

Jalankan di sisi Agent 2 (proses terpisah):
    python worker.py

Worker akan:
1. Scan folder .mcp-tasks/ untuk tugas dengan status 'dispatched'
2. Tandai 'in_progress'
3. Jalankan perbaikan (default: hanya mencatat, dapat ditimpa oleh agent)
4. Tandai 'completed' dengan hasil
"""

import json
import os
import subprocess
import time
from pathlib import Path

TASKS = Path(".mcp-tasks")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "3"))


def list_dispatched():
    if not TASKS.exists():
        return []
    return [p for p in TASKS.glob("*.json") if json.loads(p.read_text(encoding="utf-8")).get("status") == "dispatched"]


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def fix_task(task):
    """Logika perbaikan default. Agent 2 dapat menimpa fungsi ini dengan logika nyata."""
    error = task.get("error", "")
    file_path = task.get("file", "")
    context = task.get("context", "")

    # Contoh: coba baca file yang error
    content = ""
    p = Path(file_path)
    if p.exists():
        content = p.read_text(encoding="utf-8", errors="replace")[:2000]

    # Buat laporan perbaikan (Agent 2 mengganti bagian ini dengan perbaikan sebenarnya)
    report = f"""# Hasil Perbaikan Agent 2

## File
{file_path}

## Error
{error}

## Konteks
{context}

## Isi file (awal)
{content}

## Tindakan
Silakan agent 2 terapkan perbaikan pada file di atas, lalu update status tugas menjadi 'completed' dan isi 'result'.
"""
    return report


def main():
    print("[Worker Agent 2] Memulai polling tugas...")
    while True:
        for path in list_dispatched():
            task = load(path)
            task["status"] = "in_progress"
            save(path, task)
            print(f"[Worker] Memproses {task['id']}: {task.get('file','')}")

            try:
                report = fix_task(task)
                task["status"] = "completed"
                task["result"] = report
                task["agent2_output"] = report
            except Exception as e:
                task["status"] = "completed"
                task["result"] = f"Gagal: {e}"
                task["agent2_output"] = f"Gagal: {e}"

            save(path, task)
            print(f"[Worker] Selesai {task['id']} -> {task['status']}")

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
