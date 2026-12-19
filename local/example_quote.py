"""Example quote plugin.

Responsibilities: open the quote menu, compose, then discard or verify.
Public surface: main (JSON-lines job).
Dependencies: example_post.rpc.
"""
import json
import sys
import time

from example_post import rpc


# ============================================================
# § 引用と破棄
# ============================================================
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
    if job.get("operation") != "quote":
        raise RuntimeError("This plugin only handles quote jobs")
    check_signals(job["targets"])
    rpc("click", target="composer")
    rpc("click", target="quote_menu")
    rpc("wait_for", target="body")
    rpc("fill")
    if job["media_count"]:
        rpc("attach_file")
        rpc("wait_for", target="media_ready")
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
