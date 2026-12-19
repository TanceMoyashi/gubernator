"""Example Mastodon reaction plugin.

Responsibilities: request a toggle only when needed and verify the result.
Public surface: main (JSON-lines job).
Dependencies: example_post.rpc.
"""
import json
import sys

from example_post import rpc


# ============================================================
# § 状態変更と確認
# ============================================================
def main():
    job = json.loads(sys.stdin.readline())
    if job.get("operation") != "reaction":
        raise RuntimeError("This plugin only handles reaction jobs")
    if rpc("state")["state"] != job["desired"]:
        rpc("apply")
    rpc("confirm_state")


if __name__ == "__main__":
    main()
