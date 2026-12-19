"""Save a note draft using only the core's configured editor controls."""
import json
import sys
import time

from example_post import rpc


# ============================================================
# § 警告とロックの検出
# ============================================================
def check_signals(targets):
    for reason in ("warning", "locked"):
        if reason in targets and rpc("query", target=reason)["present"]:
            rpc("signal", reason=reason)
            raise RuntimeError(f"Service reported {reason}")


# ============================================================
# § 下書き保存または dry-run の破棄
# ============================================================
def main():
    job = json.loads(sys.stdin.readline())
    if job.get("operation") != "note":
        raise RuntimeError("This plugin only handles note jobs")
    check_signals(job["targets"])
    rpc("wait_for", target="title")
    rpc("fill_title")
    rpc("fill")
    check_signals(job["targets"])
    if rpc("submit")["dry_run"]:
        rpc("click", target="close")
        time.sleep(1)
        if rpc("query", target="discard")["present"]:
            rpc("click", target="discard")
        rpc("finish_cleanup")
    else:
        check_signals(job["targets"])
        rpc("extract_draft")


if __name__ == "__main__":
    main()
