#!/usr/bin/env python3
"""Start and restart independent Chromium processes on the shared display."""
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

from browser_profiles import load_browser_profiles, validate_user_data_dir


def profile_in_use(directory):
    lock = directory / "SingletonLock"
    try:
        hostname, _, lock_pid = os.readlink(lock).rpartition("-")
    except FileNotFoundError:
        hostname, lock_pid = "", ""
    except OSError:
        if lock.is_symlink():
            raise
        hostname, lock_pid = "", ""

    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if not args[0]:
            continue  # A zombie has no command line and cannot use the profile.
        if (hostname == socket.gethostname() and proc.name == lock_pid
                and "chromium" in Path(os.fsdecode(args[0])).name):
            return True
        for index, arg in enumerate(args):
            if arg.startswith(b"--user-data-dir="):
                value = arg.split(b"=", 1)[1]
            elif arg == b"--user-data-dir" and index + 1 < len(args):
                value = args[index + 1]
            else:
                continue
            try:
                path = Path(os.fsdecode(value))
                if not path.is_absolute():
                    path = (proc / "cwd").readlink() / path
                if path.resolve() == directory:
                    return True
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
    return False


def start_browser(profile):
    directory = validate_user_data_dir(profile["name"], profile["user_data_dir"])
    directory.mkdir(parents=True, exist_ok=True)
    if profile_in_use(directory):
        raise OSError(f"Waiting for Chromium to release {directory}")
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        (directory / name).unlink(missing_ok=True)
    return subprocess.Popen([
        "chromium",
        f"--remote-debugging-port={profile['cdp_port']}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={directory}",
        "--no-first-run", "--no-default-browser-check",
        "--no-sandbox", "--disable-dev-shm-usage",
        "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-webgpu",
        "--window-size=1580,950", "about:blank",
    ], start_new_session=True)


def signal_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def default_gateway():
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        fields = line.split()
        if fields[1] == "00000000":
            packed = int(fields[2], 16).to_bytes(4, "little")
            return ".".join(str(byte) for byte in packed)
    raise OSError("No default gateway found in /proc/net/route")


def supervise(profiles):
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)

    running = {}
    infrastructure = {}
    critical = ("Xvfb", "CDP forwarder", "VNC forwarder")

    def launch(name, *args):
        infrastructure[name] = subprocess.Popen(args, start_new_session=True)

    def check_process(name):
        status = infrastructure[name].poll()
        if status is not None:
            raise OSError(f"{name} exited ({status})")

    retry_at = dict.fromkeys((profile["name"] for profile in profiles), 0)
    delays = dict.fromkeys(retry_at, 1)
    try:
        # A container restart can leave Xvfb's previous socket and lock in /tmp.
        x_socket = Path("/tmp/.X11-unix/X99")
        x_socket.unlink(missing_ok=True)
        Path("/tmp/.X99-lock").unlink(missing_ok=True)
        launch("Xvfb", "Xvfb", ":99", "-screen", "0", "1600x1000x24", "-nolisten", "tcp")
        deadline = time.monotonic() + 10
        while not stopping:
            check_process("Xvfb")
            try:
                ready = stat.S_ISSOCK(x_socket.stat().st_mode)
            except FileNotFoundError:
                ready = False
            if ready:
                break
            if time.monotonic() >= deadline:
                raise OSError(f"Xvfb did not create {x_socket}")
            time.sleep(0.1)
        if stopping:
            return

        launch("openbox", "openbox")
        launch("VNC", "X0tigervnc", "-display", ":99", "-rfbport", "5900",
               "-localhost", "-SecurityTypes", "None", "-AlwaysShared=1")
        # The forwarders are published on the host's loopback only, and
        # Docker delivers that traffic from the bridge gateway. Restrict
        # the listeners to the gateway so other containers attached to
        # the same Docker network cannot reach CDP or VNC directly.
        gateway = default_gateway()
        launch("CDP forwarder", "socat",
               f"TCP-LISTEN:9223,fork,reuseaddr,range={gateway}/32",
               "TCP:127.0.0.1:9222")
        launch("VNC forwarder", "socat",
               f"TCP-LISTEN:5901,fork,reuseaddr,range={gateway}/32",
               "TCP:127.0.0.1:5900")
        while not stopping:
            for name in critical:
                check_process(name)
            for name in ("openbox", "VNC"):
                if name in infrastructure and infrastructure[name].poll() is not None:
                    print(f"{name} exited ({infrastructure[name].returncode})",
                          file=sys.stderr, flush=True)
                    signal_group(infrastructure.pop(name), signal.SIGKILL)
            for profile in profiles:
                if stopping:
                    break
                name = profile["name"]
                now = time.monotonic()
                if name in running:
                    process, started = running[name]
                    status = process.poll()
                    if status is None:
                        continue
                    signal_group(process, signal.SIGKILL)
                    del running[name]
                    if now - started >= 30:
                        delays[name] = 1
                    reason = f"Chromium exited ({status})"
                elif now >= retry_at[name]:
                    try:
                        running[name] = (start_browser(profile), now)
                    except OSError as exc:
                        reason = str(exc)
                    else:
                        continue
                else:
                    continue
                delay = delays[name]
                print(f"{name}: {reason}; retrying in {delay}s", file=sys.stderr, flush=True)
                retry_at[name] = now + delay
                delays[name] = min(delay * 2, 30)
            time.sleep(0.25)
    finally:
        processes = [process for process, _ in running.values()]
        processes.extend(reversed(infrastructure.values()))
        for process in processes:
            signal_group(process, signal.SIGTERM)
        deadline = time.monotonic() + 5
        for process in processes:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            signal_group(process, signal.SIGKILL)
            process.wait()


if __name__ == "__main__":
    try:
        supervise(load_browser_profiles())
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
