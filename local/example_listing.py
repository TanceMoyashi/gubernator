"""Example plugin for a local test page with a listing form.
ページ遷移とアカウント照合は統括側が行う。
"""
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
    for field in ("title", "description", "price"):
        rpc("fill_field", field=field)
    if job["media_count"]:
        rpc("attach_file")
    if not rpc("verify_form")["ok"]:
        raise RuntimeError("Listing form differs from the draft")
    rpc("screenshot")


if __name__ == "__main__":
    main()
