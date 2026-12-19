"""Example photo plugin. Selectors come from the site igpost settings."""
import json
import sys
import time

from example_post import rpc


def check_signals(targets):
    for reason in ("warning", "locked"):
        if reason in targets and rpc("query", target=reason)["present"]:
            rpc("signal", reason=reason)
            raise RuntimeError(f"Service reported {reason}")


def discard():
    rpc("click", target="close")
    rpc("wait_for", target="discard")
    rpc("click", target="discard")
    rpc("finish_cleanup")


def main():
    job = json.loads(sys.stdin.readline())
    if job.get("operation") != "igpost":
        raise RuntimeError("This plugin only handles igpost jobs")
    check_signals(job["targets"])
    rpc("click", target="composer")
    rpc("attach_file")
    rpc("wait_for", target="media_ready")
    for _ in range(4):
        if rpc("query", target="body")["present"]:
            break
        rpc("click", target="next")
        time.sleep(1)
    else:
        if not rpc("query", target="body")["present"]:
            raise RuntimeError("Caption field did not appear")
    rpc("fill")
    time.sleep(1)
    check_signals(job["targets"])
    if rpc("submit")["dry_run"]:
        discard()
    else:
        time.sleep(1)
        check_signals(job["targets"])
        rpc("extract_profile")


if __name__ == "__main__":
    main()
