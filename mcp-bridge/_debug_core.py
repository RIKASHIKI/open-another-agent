import os
from pathlib import Path

# Test the proposed TASKS_DIR definition
tasks_dir = Path(os.environ.get("MCP_TASKS_DIR", Path(__file__).resolve().parent / ".mcp-tasks"))
print(f"MCP_TASKS_DIR env: {os.environ.get('MCP_TASKS_DIR', 'not set')}")
print(f"Resolved TASKS_DIR: {tasks_dir}")
print(f"Exists: {tasks_dir.exists()}")

# Simulate what happens when running from different cwd
os.chdir("D:/other/dir")
tasks_dir2 = Path(os.environ.get("MCP_TASKS_DIR", Path(__file__).resolve().parent / ".mcp-tasks"))
print(f"\nAfter cd to other dir:")
print(f"TASKS_DIR still: {tasks_dir2} (resolves from __file__ location)")
print(f"Exists: {tasks_dir2.exists()}")
