"""Safe developer workflow helpers: open folder/file in VS Code and run a `.py` script.

Strictly typed, zero raw shell strings (``shell=False``), path-guarded via
``is_protected_path``, and timeout-bounded.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from app.desktop.app_controller import default_app_controller
from app.desktop.os_backend import is_protected_path

logger = logging.getLogger(__name__)

_MAX_OUTPUT_CHARS = 2000


def _resolve_target(raw_path: str) -> tuple[Path | None, str | None]:
    clean = str(raw_path or "").strip().strip("'\"")
    if not clean:
        return None, "Path cannot be empty."
    blocked, reason = is_protected_path(clean)
    if blocked:
        return None, reason or "Protected system path blocked."
    try:
        target = Path(clean).expanduser().resolve()
    except Exception as exc:  # noqa: BLE001
        return None, f"Invalid path: {exc}"
    blocked2, reason2 = is_protected_path(str(target))
    if blocked2:
        return None, reason2 or "Protected system path blocked."
    return target, None


def open_in_vscode(raw_path: str) -> dict[str, Any]:
    """Open a safe file or folder directly in Microsoft Visual Studio Code."""
    target, err = _resolve_target(raw_path)
    if err or target is None:
        return {
            "success": False,
            "action": "open_in_vscode",
            "error": "protected_path",
            "message": err or "Invalid path.",
        }
    if not target.exists():
        return {
            "success": False,
            "action": "open_in_vscode",
            "error": "not_found",
            "message": f"'{target}' does not exist.",
        }

    resolved = default_app_controller.app_resolver.resolve("Visual Studio Code")
    if not resolved or not resolved.executable:
        return {
            "success": False,
            "action": "open_in_vscode",
            "error": "vscode_not_found",
            "message": "Visual Studio Code executable could not be found on this system.",
        }

    try:
        import os

        env = os.environ.copy()
        # Prevent Electron-hosted parent shells from forcing Code.exe into plain Node mode.
        env.pop("ELECTRON_RUN_AS_NODE", None)
        proc = subprocess.Popen(  # noqa: S603 - resolved local executable, shell=False
            [resolved.executable, str(target)],
            env=env,
            close_fds=True,
        )
        time.sleep(0.6)
        rc = proc.poll()
        if rc is not None and rc != 0:
            return {
                "success": False,
                "action": "open_in_vscode",
                "error": "launch_failed",
                "message": f"Visual Studio Code exited immediately with code {rc}.",
            }
        return {
            "success": True,
            "action": "open_in_vscode",
            "path": str(target),
            "executable": resolved.executable,
            "message": f"Opened '{target.name}' in Visual Studio Code.",
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to open VS Code on %s: %s", target, exc)
        return {
            "success": False,
            "action": "open_in_vscode",
            "error": "launch_failed",
            "message": f"Could not open Visual Studio Code: {exc}",
        }


def run_python_script(
    raw_path: str,
    *,
    args: list[str] | None = None,
    timeout_seconds: float = 10.0,
    stdin_text: str | None = None,
) -> dict[str, Any]:
    """Execute an existing safe ``.py`` file with ``shell=False`` and bounded timeout."""
    target, err = _resolve_target(raw_path)
    if err or target is None:
        return {
            "success": False,
            "action": "run_python_script",
            "error": "protected_path",
            "message": err or "Invalid path.",
        }
    if not target.exists() or not target.is_file():
        return {
            "success": False,
            "action": "run_python_script",
            "error": "not_found",
            "message": f"Python script '{target}' does not exist.",
        }
    if target.suffix.lower() != ".py":
        return {
            "success": False,
            "action": "run_python_script",
            "error": "invalid_file_type",
            "message": "Only existing .py script files can be executed.",
        }

    safe_args = [str(a) for a in (args or [])[:12]]
    bounded_timeout = max(1.0, min(30.0, float(timeout_seconds)))
    cmd = [sys.executable, "-I", str(target), *safe_args]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(  # noqa: S603 - sys.executable + validated .py path, shell=False
            cmd,
            cwd=str(target.parent),
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=bounded_timeout,
            check=False,
        )
        duration_ms = round((time.perf_counter() - t0) * 1000)
        stdout = (proc.stdout or "")[:_MAX_OUTPUT_CHARS].strip()
        stderr = (proc.stderr or "")[:_MAX_OUTPUT_CHARS].strip()
        ok = proc.returncode == 0
        summary = (
            f"Ran '{target.name}' (exit 0, {duration_ms}ms)."
            + (f" Output: {stdout}" if stdout else "")
            if ok
            else f"'{target.name}' exited with code {proc.returncode}."
            + (f" Error: {stderr}" if stderr else "")
        )
        return {
            "success": ok,
            "action": "run_python_script",
            "script": str(target),
            "returncode": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "duration_ms": duration_ms,
            "message": summary,
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "action": "run_python_script",
            "error": "timeout",
            "script": str(target),
            "message": f"'{target.name}' timed out after {bounded_timeout:.0f}s.",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "success": False,
            "action": "run_python_script",
            "error": "execution_failed",
            "script": str(target),
            "message": f"Could not run '{target.name}': {exc}",
        }


__all__ = ["open_in_vscode", "run_python_script"]
