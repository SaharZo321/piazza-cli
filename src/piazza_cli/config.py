"""Cross-platform configuration and session cookie storage (Windows, macOS, Linux).

Stores Piazza session cookies and optional class aliases in platformdirs config
storage with 0600 permissions on POSIX systems. Never prints or logs secrets.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from platformdirs import user_config_dir

APP_NAME = "piazza-cli"
DEFAULT_BASE_URL = "https://piazza.com"
_ALIAS_VALID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class AuthError(RuntimeError):
    """Raised when Piazza authentication is missing, invalid, or expired."""


def normalize_base_url(base_url: str) -> str:
    cleaned = (base_url or "").strip()
    if any(ch.isspace() for ch in cleaned) or "?" in cleaned or "#" in cleaned or ";" in cleaned:
        raise AuthError(
            "Piazza base URL must be a valid https:// origin without whitespace, path, query, fragment, or credentials."
        )
    cleaned = cleaned.rstrip("/")
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise AuthError("Piazza base URL is malformed.") from exc
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or any(ch.isspace() for ch in parsed.hostname)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise AuthError(
            "Piazza base URL must be a valid https:// origin without path, query, fragment, or embedded credentials."
        )
    host = parsed.hostname.lower()
    host_fmt = f"[{host}]" if ":" in host else host
    return f"https://{host_fmt}" if port in (None, 443) else f"https://{host_fmt}:{port}"


def url_origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    except ValueError:
        port = -1
    return scheme, host, port


@dataclass
class Config:
    base_url: str = DEFAULT_BASE_URL
    cookies: dict[str, str] = field(default_factory=dict)
    cookie_records: list[dict[str, Any]] = field(default_factory=list)
    email: str | None = None
    user_id: str | None = None
    name: str | None = None
    aliases: dict[str, str] = field(default_factory=dict)  # alias -> nid


def config_path() -> Path:
    override = os.environ.get("PIAZZA_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path(user_config_dir(APP_NAME)) / "config.json"


def _load_file_config(path: Path) -> Config:
    if not path.exists():
        return Config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuthError(f"Could not read config file {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise AuthError(f"Invalid config file format in {path}.")

    raw_cookies = raw.get("cookies")
    if raw_cookies is not None and not isinstance(raw_cookies, dict):
        raise AuthError(f"Invalid `cookies` section in config file {path}.")
    cookies: dict[str, str] = {}
    for k, v in (raw_cookies or {}).items():
        if k and v:
            cookies[str(k)] = str(v)

    raw_records = raw.get("cookie_records")
    if raw_records is not None and not isinstance(raw_records, list):
        raise AuthError(f"Invalid `cookie_records` section in config file {path}.")
    cookie_records: list[dict[str, Any]] = []
    for rec in raw_records or []:
        if isinstance(rec, dict) and rec.get("name") and rec.get("value"):
            exp = rec.get("expires")
            exp_int = int(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None
            if exp_int == 0:
                exp_int = None
            cookie_records.append(
                {
                    "name": str(rec["name"]),
                    "value": str(rec["value"]),
                    "domain": str(rec["domain"]) if rec.get("domain") else "",
                    "path": str(rec.get("path") or "/"),
                    "expires": exp_int,
                }
            )

    raw_aliases = raw.get("aliases")
    if raw_aliases is not None and not isinstance(raw_aliases, dict):
        raise AuthError(f"Invalid `aliases` section in config file {path}.")
    aliases: dict[str, str] = {}
    for k, v in (raw_aliases or {}).items():
        if k and v:
            aliases[str(k).strip().lower()] = str(v).strip()

    base_url = normalize_base_url(str(raw.get("base_url") or DEFAULT_BASE_URL))
    return Config(
        base_url=base_url,
        cookies=cookies,
        cookie_records=cookie_records,
        email=str(raw["email"]) if raw.get("email") else None,
        user_id=str(raw["user_id"]) if raw.get("user_id") else None,
        name=str(raw["name"]) if raw.get("name") else None,
        aliases=aliases,
    )


def load_config() -> Config:
    """Load config from disk, then apply environment variable overrides."""
    cfg = _load_file_config(config_path())
    file_origin = url_origin(cfg.base_url)

    if env_base := os.environ.get("PIAZZA_BASE_URL"):
        new_base = normalize_base_url(env_base)
        if url_origin(new_base) != file_origin:
            # Never send saved cookies from one origin to a different PIAZZA_BASE_URL.
            cfg.cookies.clear()
            cfg.cookie_records.clear()
            cfg.email = None
            cfg.user_id = None
            cfg.name = None
        cfg.base_url = new_base

    if env_sid := os.environ.get("PIAZZA_SESSION_ID"):
        sid = env_sid.strip()
        if sid:
            # Do not mix an env-supplied session_id with stale disk cookies or identity.
            cfg.cookies = {"session_id": sid}
            cfg.cookie_records.clear()
            cfg.email = None
            cfg.user_id = None
            cfg.name = None

    return cfg


def atomic_write_text(path: Path, text: str, *, private: bool = False) -> Path:
    """Atomically write UTF-8 text via a temporary file in the same directory."""
    existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if private and not existed and os.name != "nt":
        os.chmod(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if private and os.name != "nt":
            try:
                os.fchmod(fd, 0o600)
            except Exception:
                os.close(fd)
                raise
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def save_config(cfg: Config) -> Path:
    """Atomically save config to disk with 0600 permissions on POSIX systems."""
    cfg.base_url = normalize_base_url(cfg.base_url)
    path = config_path()
    payload: dict[str, Any] = {
        "base_url": cfg.base_url,
        "email": cfg.email,
        "user_id": cfg.user_id,
        "name": cfg.name,
        "cookies": dict(sorted(cfg.cookies.items())),
        "aliases": dict(sorted(cfg.aliases.items())),
    }
    if cfg.cookie_records:
        payload["cookie_records"] = cfg.cookie_records
    return atomic_write_text(path, json.dumps(payload, indent=2) + "\n", private=True)


def _load_file_config_or_empty(path: Path) -> Config:
    try:
        return _load_file_config(path)
    except AuthError:
        return Config()


def resolve_login_base_url(base_url: str | None = None) -> str:
    """Resolve the base URL for login without failing on a corrupt config file."""
    if base_url is not None:
        return normalize_base_url(base_url)
    if env_base := os.environ.get("PIAZZA_BASE_URL"):
        return normalize_base_url(env_base)
    return _load_file_config_or_empty(config_path()).base_url


@contextmanager
def _config_lock(path: Path) -> Iterator[None]:
    """Cross-platform advisory file lock serializing read-modify-write config updates."""
    existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not existed and os.name != "nt":
        os.chmod(path.parent, 0o700)
    lock_path = path.parent / f".{path.name}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def save_session(
    cookies: dict[str, str],
    *,
    email: str | None = None,
    user_id: str | None = None,
    name: str | None = None,
    base_url: str | None = None,
    cookie_records: list[dict[str, Any]] | None = None,
) -> Path:
    """Persist Piazza session cookies while keeping existing aliases (recovers from corrupt config)."""
    path = config_path()
    with _config_lock(path):
        cfg = _load_file_config_or_empty(path)
        if base_url:
            cfg.base_url = normalize_base_url(base_url)
        cfg.cookies = {k: v for k, v in cookies.items() if k and v}
        cfg.cookie_records = list(cookie_records) if cookie_records else []
        cfg.email = email
        cfg.user_id = user_id
        cfg.name = name
        return save_config(cfg)


def persist_rotated_cookies(
    cookies: dict[str, str],
    *,
    expected_origin: str,
    expected_previous_auth_cookies: dict[str, str] | None = None,
    expected_previous_cookie_records: list[dict[str, Any]] | None = None,
    cookie_records: list[dict[str, Any]] | None = None,
) -> bool:
    """Best-effort persistence of rotated Piazza auth cookies for a disk-backed session.

    Holds the shared config lock across read, comparison, and write so an in-flight
    command cannot overwrite a newer login or concurrent scope update, and wraps the
    entire operation in OSError handling so a confirmed RPC/write is never reported failed.
    """
    if os.environ.get("PIAZZA_SESSION_ID"):
        return True
    try:
        path = config_path()
        if not path.exists():
            return True
        with _config_lock(path):
            if not path.exists():
                return True
            try:
                cfg = _load_file_config(path)
            except AuthError as exc:
                # If reading failed due to an underlying OSError (e.g. PermissionError),
                # report False so the caller does not advance its persisted baseline.
                return not isinstance(exc.__cause__, OSError)
            if (not cfg.cookies and not cfg.cookie_records) or url_origin(cfg.base_url) != url_origin(expected_origin):
                return True
            if expected_previous_auth_cookies is not None:
                disk_auth = {k: v for k, v in cfg.cookies.items() if k in ("session_id", "piazza_session") and v}
                if disk_auth != expected_previous_auth_cookies:
                    return True
            if expected_previous_cookie_records is not None and cfg.cookie_records != expected_previous_cookie_records:
                return True

            updated = dict(cfg.cookies)
            changed = False
            changed_names: set[str] = set()
            for name in ("session_id", "piazza_session"):
                val = cookies.get(name)
                if val:
                    if updated.get(name) != val:
                        updated[name] = val
                        changed = True
                        changed_names.add(name)
                elif name in updated and name not in cookies:
                    updated.pop(name, None)
                    changed = True
                    changed_names.add(name)
            if cookie_records is not None:
                if cfg.cookie_records != cookie_records:
                    cfg.cookie_records = list(cookie_records)
                    changed = True
            elif changed_names and cfg.cookie_records:
                # Defense-in-depth: drop stale records for any cookie whose flat value changed.
                cfg.cookie_records = [r for r in cfg.cookie_records if r.get("name") not in changed_names]
            if not changed:
                return True
            cfg.cookies = updated
            save_config(cfg)
            return True
    except OSError:
        return False


def clear_session() -> Path:
    """Remove stored session cookies and user identity while keeping aliases (recovers from corrupt config)."""
    path = config_path()
    with _config_lock(path):
        cfg = _load_file_config_or_empty(path)
        cfg.cookies.clear()
        cfg.cookie_records.clear()
        cfg.email = None
        cfg.user_id = None
        cfg.name = None
        return save_config(cfg)


def set_alias(alias: str, nid: str) -> Path:
    cleaned = (alias or "").strip().lower()
    if not cleaned or not _ALIAS_VALID_RE.match(cleaned):
        raise ValueError(
            "Alias must start with a letter or digit and contain only letters, digits, '.', '_', or '-'."
        )
    path = config_path()
    with _config_lock(path):
        cfg = _load_file_config(path)
        cfg.aliases[cleaned] = nid.strip()
        return save_config(cfg)


def remove_alias(alias: str) -> Path:
    cleaned = (alias or "").strip().lower()
    path = config_path()
    with _config_lock(path):
        cfg = _load_file_config(path)
        if cleaned not in cfg.aliases:
            raise ValueError(f"Alias {alias!r} does not exist.")
        cfg.aliases.pop(cleaned)
        return save_config(cfg)
