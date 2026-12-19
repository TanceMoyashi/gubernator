"""Example Bluesky reply plugin with dry-run discard."""
import json
import sys
import time

from example_post import rpc


# ============================================================
# § 投稿と破棄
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
    if job["media_count"]:
        raise RuntimeError("Media attachments are not supported for Bluesky yet")
    if job.get("operation") != "reply":
        raise RuntimeError("This plugin only handles reply jobs")
    check_signals(job["targets"])
    rpc("click", target="composer")
    rpc("wait_for", target="body")
    rpc("fill")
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
