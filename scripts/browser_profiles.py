"""Browser registry shared by the supervisor and CLI."""
import json
from pathlib import Path

REGISTRY = Path.home() / "config" / "profiles.json"
DEFAULT_PORT = 9222
BROWSER_HOME = Path("/home/op")
MAIN_DIRECTORY = BROWSER_HOME / ".browser-profile"
PROFILES_DIRECTORY = BROWSER_HOME / "profiles"


def validate_user_data_dir(name, directory):
    path = Path(directory)
    resolved = path.resolve()
    if name == "main":
        allowed = path == resolved == MAIN_DIRECTORY
    else:
        allowed = PROFILES_DIRECTORY in path.parents and PROFILES_DIRECTORY in resolved.parents
    if ".." in path.parts or not allowed:
        raise ValueError(f"{name}: user_data_dir is outside its allowed location")
    return resolved


def expected_accounts(profile):
    if "expected_accounts" in profile:
        return profile["expected_accounts"]
    account = profile.get("expected_account")
    return [account] if account is not None else []


def expected_account_for(profile, service):
    return next((a for a in expected_accounts(profile) if a["service"] == service), None)


def load_browser_profiles(path=REGISTRY):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [{
            "name": "main",
            "user_data_dir": str(MAIN_DIRECTORY),
            "cdp_port": DEFAULT_PORT,
            "expected_account": None,
        }]

    if isinstance(data, dict) and data.keys() - {"profiles"}:
        raise ValueError("Unknown keys in profiles.json")
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, list) or not profiles:
        raise ValueError("profiles.json must contain a nonempty profiles list")

    names, directories, ports = set(), set(), set()
    for profile in profiles:
        if not isinstance(profile, dict):
            raise ValueError("Each browser profile must be an object")
        if profile.keys() - {"expected_accounts"} != {"name", "user_data_dir", "cdp_port", "expected_account"}:
            raise ValueError("Invalid browser profile keys (expected_account is required)")
        name = profile.get("name")
        directory = profile.get("user_data_dir")
        port = profile.get("cdp_port")
        account = profile["expected_account"]
        if not isinstance(name, str) or not name or ":" in name:
            raise ValueError("Invalid browser profile name")
        if not isinstance(directory, str) or not Path(directory).is_absolute():
            raise ValueError(f"{name}: user_data_dir must be an absolute path")
        if type(port) is not int or not 1 <= port <= 65535 or port in {5900, 5901, 9223}:
            raise ValueError(f"{name}: invalid or reserved cdp_port")
        if (name == "main") != (port == DEFAULT_PORT):
            raise ValueError("Port 9222 is reserved for main, and main must use it")
        accounts = expected_accounts(profile)
        if not isinstance(accounts, list) or any(
            not isinstance(item, dict)
            or item.keys() != {"service", "account_id"}
            or any(not isinstance(item.get(key), str) or not item[key].strip()
                   for key in ("service", "account_id"))
            for item in accounts
        ):
            raise ValueError(f"{name}: expected_account must define service and account_id")
        if len({item["service"] for item in accounts}) != len(accounts):
            raise ValueError(f"{name}: duplicate expected account service")
        if account is not None and account not in accounts:
            raise ValueError(f"{name}: expected_account must be in expected_accounts")
        resolved_dir = validate_user_data_dir(name, directory)
        if name in names or port in ports or any(
            resolved_dir.is_relative_to(other) or other.is_relative_to(resolved_dir)
            for other in directories
        ):
            raise ValueError(f"{name}: duplicate name or port, or overlapping user_data_dir")
        names.add(name)
        directories.add(resolved_dir)
        ports.add(port)
    return profiles
