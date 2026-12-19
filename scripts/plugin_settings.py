"""Read optional profile settings in the core, before starting a plugin."""
import hashlib
import json
import math
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from browser_profiles import expected_account_for


class SettingsRefused(ValueError):
    """Settings cannot safely be used."""


_ALLOWED = {"account_id", "login_method", "credential_ref", "session", "flow"}
_FORBIDDEN = set("""
    password passwd pwd token access_token refresh_token api_key apikey secret
    client_secret cookie cookies totp seed backup_code backup_codes authorization private_key
""".split())


def settings_root():
    root = os.environ.get("TABCTL_PLUGIN_SETTINGS", "")
    return Path(root) if root.strip() else Path.home() / "local" / "plugin_settings"


def _component(value):
    if not isinstance(value, str) or value in ("", ".", "..") or any(c in value for c in "/\\\0"):
        raise SettingsRefused("Invalid service or profile name")
    return value


@contextmanager
def _checked(path, parent=None, *, directory=False):
    # Anchor each lookup to the checked directory, and read from the checked fd.
    mode = "0700" if directory else "0600"
    required = stat.S_ISDIR if directory else stat.S_ISREG
    message = f"{path}: expected current user ownership and {mode}"
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    if directory:
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(path if parent is None else path.name, flags, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError:
        raise SettingsRefused(message) from None
    try:
        info = os.fstat(fd)
        if not required(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise SettingsRefused(message)
        yield fd
    finally:
        os.close(fd)


def _object(pairs):
    # json calls this for every object, including objects inside arrays.
    result = {}
    for key, value in pairs:
        normalized = key.strip().casefold().replace("-", "_")
        if (key in result or normalized in _FORBIDDEN
                or not _FORBIDDEN.isdisjoint(normalized.split("_"))):
            raise SettingsRefused("Forbidden or duplicate settings key")
        result[key] = value
    return result


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _validate(data, expected):
    if not isinstance(data, dict) or data.keys() - _ALLOWED:
        raise SettingsRefused("Invalid settings object")
    if not _nonempty(data.get("account_id")) or data["account_id"] != expected.get("account_id"):
        raise SettingsRefused("Settings account does not match registered account")
    method = data.get("login_method", "")
    if not isinstance(method, str):
        if (not isinstance(method, dict) or method.keys() - {"type", "provider"}
                or not _nonempty(method.get("type")) or not isinstance(method.get("provider", ""), str)):
            raise SettingsRefused("Invalid login_method")
    if "credential_ref" in data and not _nonempty(data["credential_ref"]):
        raise SettingsRefused("Invalid credential_ref")
    session = data.get("session", {})
    if (not isinstance(session, dict) or session.keys() - {"expired_check"}
            or ("expired_check" in session and not _nonempty(session["expired_check"]))):
        raise SettingsRefused("Invalid session settings")
    flow = data.get("flow", {})
    if not isinstance(flow, dict) or any(
        isinstance(v, (dict, list)) or (isinstance(v, float) and not math.isfinite(v))
        for v in flow.values()
    ):
        raise SettingsRefused("Invalid flow settings")


def load_plugin_settings(profile, root=None, service=None):
    expected = (profile.get("expected_account") if service is None
                else expected_account_for(profile, service))
    if expected is None:
        return None
    service = _component(expected.get("service"))
    name = _component(profile.get("name"))
    root = settings_root() if root is None else Path(root)
    folder = root / service
    path = folder / f"{name}.json"
    try:
        with (_checked(root, directory=True) as base,
              _checked(folder, base, directory=True) as parent,
              _checked(path, parent) as fd,
              os.fdopen(fd, "rb", closefd=False) as stream):
            raw = stream.read()
    except FileNotFoundError:
        return None
    except OSError:
        raise SettingsRefused(f"Cannot read {path} (requires 0600)") from None
    try:
        data = json.loads(raw, object_pairs_hook=_object)
    except SettingsRefused:
        raise
    except (ValueError, RecursionError):
        raise SettingsRefused("Invalid settings JSON") from None
    _validate(data, expected)
    return {**data, "service": service, "profile": name, "sha256": hashlib.sha256(raw).hexdigest()}


def plugin_subset(settings):
    """Account matching and session checks belong to the core. Keep account_id,
    session, the audit digest and any filesystem paths out of the plugin input.
    """
    return {k: settings[k] for k in ("login_method", "credential_ref", "flow") if settings and k in settings}
