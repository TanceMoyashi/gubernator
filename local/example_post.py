"""Example plugin for a local test page with a modal composer."""
import json
import sys


def rpc(method, **params):
    print(json.dumps({"method": method, "params": params}), flush=True)
    response = json.loads(sys.stdin.readline())
    if not response["ok"]:
        raise RuntimeError(response["error"])
    return response["result"]


def main():
    job = json.loads(sys.stdin.readline())
    rpc("click", target="composer")
    rpc("fill")
    if job["media_count"]:
        rpc("attach_file")
    if rpc("submit")["dry_run"]:
        rpc("click", target="close")
        rpc("finish_cleanup")
    else:
        rpc("extract_profile")


if __name__ == "__main__":
    main()
