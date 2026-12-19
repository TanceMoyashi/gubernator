"""Identify Chromium windows by their browser process."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


# § X11 and procfs ------------------------------------------------------------
def xdotool(*args):
    result = subprocess.run(["xdotool", *args], capture_output=True, timeout=5,
                            encoding="utf-8", errors="replace")
    if result.returncode and not (args[0] == "search" and result.returncode == 1
                                  and not result.stderr):
        raise RuntimeError(result.stderr.strip() or f"xdotool {args[0]} failed")
    return result.stdout.rstrip("\n")


def parse_directory(cmdline):
    args = cmdline.decode(errors="surrogateescape").split("\0")
    for i, arg in enumerate(args):
        if arg.startswith("--user-data-dir="):
            return arg.split("=", 1)[1]
        if arg == "--user-data-dir" and i + 1 < len(args):
            return args[i + 1]
    return None


def parse_geometry(output):
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    return int(values.get("WIDTH", "")), int(values.get("HEIGHT", ""))


def identity(window):
    pid = int(xdotool("getwindowpid", window))
    return pid, parse_directory(Path(f"/proc/{pid}/cmdline").read_bytes())


# § Window selection ----------------------------------------------------------
def list_windows():
    windows = []
    for window in xdotool("search", "--class", "chromium").splitlines():
        try:
            window = str(int(window))
            pid, directory = identity(window)
            width, height = parse_geometry(xdotool("getwindowgeometry", "--shell", window))
            title = xdotool("getwindowname", window)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            continue  # A window may disappear during enumeration.
        windows.append(dict(window=window, pid=pid, user_data_dir=directory,
                            width=width, height=height, title=title))
    return windows


def activate(directory):
    target = os.path.normpath(directory) if directory else None

    def matches(path):
        return bool(path) and os.path.normpath(path) == target

    candidates = [w for w in list_windows() if w["width"] >= 400 and w["height"] >= 400
                  and matches(w["user_data_dir"])]
    if not candidates:
        raise RuntimeError("対象の窓がありません")
    selected = max(candidates, key=lambda w: w["width"] * w["height"])
    xdotool("windowactivate", selected["window"])
    for _ in range(10):
        try:
            if matches(identity(xdotool("getactivewindow"))[1]):
                return selected
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.1)
    raise RuntimeError("前面の窓が対象プロファイルと一致しません")


# § Maximize ------------------------------------------------------------------
def screen_size():
    width, height = xdotool("getdisplaygeometry").split()
    return int(width), int(height)


def main_windows():
    """Largest window (>=400x400) per user-data-dir, keyed by normalized directory."""
    best = {}
    for window in list_windows():
        directory = window["user_data_dir"]
        if not directory or window["width"] < 400 or window["height"] < 400:
            continue
        key = os.path.normpath(directory)
        current = best.get(key)
        if current is None or window["width"] * window["height"] > current["width"] * current["height"]:
            best[key] = window
    return best


def geometry(window):
    values = dict(line.split("=", 1) for line in
                  xdotool("getwindowgeometry", "--shell", window).splitlines() if "=" in line)
    return int(values["X"]), int(values["Y"]), int(values["WIDTH"]), int(values["HEIGHT"])


def maximize(directory=None):
    """Resize main windows to the full display at the origin, without activating.

    xdotool 3.20160805 has no windowstate command, so Openbox maximization is
    reproduced with an explicit resize to the display geometry.  Every target
    is attempted, and any window whose geometry does not reach the requested
    size is reported as an error once the rest have been processed.
    """
    width, height = screen_size()
    targets = main_windows()
    if directory is not None:
        target = os.path.normpath(directory)
        targets = {d: w for d, w in targets.items() if d == target}
        if not targets:
            raise RuntimeError("対象の窓がありません")
    failed = []
    for key, window in targets.items():
        try:
            xdotool("windowsize", window["window"], str(width), str(height))
            xdotool("windowmove", window["window"], "0", "0")
            for _ in range(10):
                if geometry(window["window"]) == (0, 0, width, height):
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("ジオメトリが反映されませんでした")
        except (KeyError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            failed.append(key)
    after = main_windows()
    missing = [d for d, w in targets.items()
               if d not in after or after[d]["window"] != w["window"]]
    if failed or missing:
        raise RuntimeError("最大化できなかった窓があります: "
                           + ", ".join(sorted(set(failed) | set(missing))))
    return [after[d] for d in targets]


# § CLI -----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("activate").add_argument("--user-data-dir", required=True)
    maximize_parser = commands.add_parser("maximize")
    group = maximize_parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--user-data-dir")
    group.add_argument("--all", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "list":
            result = list_windows()
        elif args.command == "activate":
            result = activate(args.user_data_dir)
        else:
            result = maximize(None if args.all else args.user_data_dir)
        print(json.dumps(result))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
