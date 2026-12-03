"""Worker transport with bounded input, output and wall-clock execution."""
import json
from pathlib import Path
import signal
import subprocess
import sys

from .errors import PluginExecutionError, PluginTimeoutError


def run_rule(code, message, options, state_dir, timeout, *, action="plan"):
    request = json.dumps({"code": code, "message": message, "options": options, "action": action}, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(request) > 2 * 1024 * 1024:
        raise PluginExecutionError("Rule payload exceeds 2 MiB")
    process = subprocess.Popen(
        [sys.executable, "-I", "-S", str(Path(__file__).with_name("_worker.py"))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=state_dir, env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        close_fds=True, start_new_session=True,
    )
    try:
        stdout, _stderr = process.communicate(request, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            import os
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise PluginTimeoutError("Plugin exceeded its wall-clock deadline") from None
    if len(stdout) > 2 * 1024 * 1024:
        raise PluginExecutionError("Plugin response exceeds 2 MiB")
    try:
        response = json.loads(stdout)
    except (ValueError, UnicodeError):
        raise PluginExecutionError("Plugin worker failed (resource limit or invalid response)") from None
    if not isinstance(response, dict):
        raise PluginExecutionError("Plugin response must be a JSON object")
    if process.returncode or "error" in response:
        raise PluginExecutionError("Plugin failed: " + str(response.get("error", "resource limit"))[:500])
    return response
