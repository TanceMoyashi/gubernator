"""Example reply plugin (full workflow).

Mirrors example_post_full.py, but the core has already opened the target
post and verified it; confirmation runs extract_conversation instead of
extract_profile. All selectors come from the site's reply settings.
"""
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
    if job.get("operation") != "reply":
        raise RuntimeError("This plugin only handles reply jobs")
    check_signals(job["targets"])
    rpc("click", target="composer")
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
        rpc("extract_conversation")


if __name__ == "__main__":
    main()
