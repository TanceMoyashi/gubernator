"""Plugin transport: the JSON-lines RPC channel to plugin subprocesses.

Responsibilities: running one bounded plugin session (separate process,
line-size limits, overall timeout) and the URL origin helper shared by
the posting sessions.
Public surface: run_plugin, origin, SessionExpired.
Dependencies: plugin_settings (SettingsRefused), post_state
(SubmissionRefused). No browser knowledge lives here.
"""
import json
import os
import selectors
import subprocess
import sys
import time
from urllib.parse import urlsplit

from plugin_settings import SettingsRefused
from post_state import SubmissionRefused


# ============================================================
# § 例外
# ============================================================
class SessionExpired(SubmissionRefused):
    """A configured login screen was detected.

    Defined here, not in the session module, because the transport must
    recognise it (and SettingsRefused) and let it propagate instead of
    reporting it back to the plugin as an RPC error.
    """


# ============================================================
# § URL の origin
# ============================================================
def origin(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username:
        raise ValueError(f"Invalid posting URL: {url}")
    return parsed.scheme, parsed.hostname, parsed.port


# ============================================================
# § プラグイン RPC 輸送
# ============================================================
def run_plugin(path, dispatch, initial, timeout=120):
    """Run one bounded JSON-lines session. Plugin stderr is inherited."""
    deadline = time.monotonic() + timeout
    env = os.environ.copy()
    env.pop("TABCTL_PLUGIN_SETTINGS", None)
    with (subprocess.Popen([sys.executable, "-u", str(path)], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, env=env) as process,
          selectors.DefaultSelector() as reader, selectors.DefaultSelector() as writer):
        def reply(message):
            payload = memoryview(json.dumps(message).encode() + b"\n")
            while payload:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not writer.select(remaining):
                    raise RuntimeError("Plugin timed out while reading a reply")
                try:
                    written = os.write(process.stdin.fileno(), payload)
                except BlockingIOError:
                    continue
                payload = payload[written:]

        os.set_blocking(process.stdin.fileno(), False)
        writer.register(process.stdin, selectors.EVENT_WRITE)
        reader.register(process.stdout, selectors.EVENT_READ)
        pending = bytearray()
        rpc_error = None
        try:
            reply(initial)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not reader.select(remaining):
                    raise RuntimeError("Plugin timed out")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                pending.extend(chunk)
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    if len(line) > 65536:
                        raise ValueError("Plugin RPC line too long")
                    request = json.loads(line)
                    if (not isinstance(request, dict) or not isinstance(request.get("method"), str)
                            or not isinstance(request.get("params", {}), dict)):
                        raise ValueError("Invalid plugin RPC request")
                    try:
                        result = dispatch(request["method"], **request.get("params", {}))
                    except (SessionExpired, SettingsRefused):
                        raise
                    except Exception as exc:
                        rpc_error = str(exc)
                        reply({"ok": False, "error": rpc_error})
                    else:
                        reply({"ok": True, "result": result})
                if len(pending) > 65536:
                    raise ValueError("Plugin RPC line too long")
            if pending or process.wait(timeout=max(0.1, deadline - time.monotonic())):
                raise RuntimeError(rpc_error or "Plugin exited unsuccessfully")
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Plugin timed out") from exc
        finally:
            if process.poll() is None:
                process.kill()
