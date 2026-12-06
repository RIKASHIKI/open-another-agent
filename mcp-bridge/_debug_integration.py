import os, sys
print("Python from:", sys.executable)
print("cwd:", os.getcwd())

# Simulate what the integration test does
temp = __import__('tempfile').mkdtemp()
os.chdir(temp)
print("After cd to temp:", os.getcwd())

# Now import core
sys.path.insert(0, r'D:\#MY FILE\TOOLS\open-another-agent\mcp-bridge')
import core
print("core.TASKS_DIR:", core.TASKS_DIR)
print("core.get_tasks_dir():", core.get_tasks_dir())
print("core.TASKS_DIR exists?:", core.TASKS_DIR.exists())

# Now set_tasks_dir
core.set_tasks_dir(temp + "/.mcp-tasks")
print("\nAfter set_tasks_dir:")
print("core.TASKS_DIR:", core.TASKS_DIR)
print("core.TASKS_DIR exists?:", core.TASKS_DIR.exists())

# Try reimport
import importlib
importlib.reload(core)
print("\nAfter reload:")
print("core.TASKS_DIR:", core.TASKS_DIR)
print("core.get_tasks_dir():", core.get_tasks_dir())
