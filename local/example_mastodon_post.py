"""Example Mastodon post plugin.

Responsibilities: compose a post, request dry-run cleanup or verify submission.
Public surface: main (JSON-lines job).
Dependencies: example_post.rpc.
"""
import json
import sys
import time

from example_post import rpc


# ============================================================
# § 警告の確認と送信
# ============================================================
def check_signals(targets):
    for reason in ("warning", "locked"):
        if reason in targets and rpc("query", target=reason)["present"]:
            rpc("signal", reason=reason)
            raise RuntimeError(f"Service reported {reason}")


def main():
    job = json.loads(sys.stdin.readline())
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
        rpc("finish_cleanup")
    else:
        time.sleep(1)
        check_signals(job["targets"])
        rpc("extract_profile")


if __name__ == "__main__":
    main()
