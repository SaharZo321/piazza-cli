"""Direct httpx client for Piazza's internal JSON-RPC API (/logic/api)."""

from __future__ import annotations

import os
import random
import re
import string
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.cookiejar import Cookie
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar
from urllib.parse import urljoin, urlparse

import httpx

from piazza_cli.config import (
    AuthError,
    Config,
    DEFAULT_BASE_URL,
    load_config,
    persist_rotated_cookies,
    url_origin,
)

_BASE36_DIGITS = string.digits + string.ascii_lowercase
_SENSITIVE_PARAM_RE = re.compile(
    r"([?&](?:session_id|csrf_token|password|token|auth|cookie|secret|key)=)[^&\s'\"]+",
    re.I,
)
_USERINFO_RE = re.compile(r"(https?://)[^/\s@]+@", re.I)


_T = TypeVar("_T")


class PiazzaError(RuntimeError):
    """Raised when Piazza's API returns an error or unexpected payload."""


def generate_nonce() -> str:
    """Generate a Piazza-style base36 nonce (timestamp_ms + random suffix)."""

    def _to_base36(value: int) -> str:
        if value <= 0:
            return "0"
        digits: list[str] = []
        while value:
            value, rem = divmod(value, 36)
            digits.append(_BASE36_DIGITS[rem])
        digits.reverse()
        return "".join(digits)

    part1 = _to_base36(int(time.time() * 1000))
    part2 = _to_base36(random.randint(0, 1_679_615))
    return f"{part1}{part2}"


def sanitize_url(url: str | httpx.URL) -> str:
    """Strip userinfo, query parameters, and fragments from URLs before showing in errors."""
    text = _USERINFO_RE.sub(r"\1", str(url))
    parsed = urlparse(text)
    if parsed.scheme and parsed.hostname:
        return f"{parsed.scheme}://{parsed.hostname}{parsed.path}"
    return _SENSITIVE_PARAM_RE.sub(r"\1<redacted>", text)


def sanitize_http_error(exc: httpx.HTTPError) -> str:
    """Produce a safe, secret-free error string from an httpx exception."""
    msg = _USERINFO_RE.sub(r"\1", str(exc))
    return _SENSITIVE_PARAM_RE.sub(r"\1<redacted>", msg)


def _looks_like_auth_error(error_value: Any) -> bool:
    text = str(error_value or "").lower()
    auth_markers = (
        "not logged in",
        "must be logged in",
        "please log in",
        "invalid session",
        "session expired",
        "authentication",
        "not authenticated",
        "login required",
    )
    return any(marker in text for marker in auth_markers)


def _redact_secrets(value: Any, secrets: tuple[str, ...]) -> Any:
    if not secrets:
        return value
    if isinstance(value, str):
        out = value
        for secret in secrets:
            if secret:
                out = out.replace(secret, "<redacted>")
        return out
    if isinstance(value, list):
        return [_redact_secrets(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            (_redact_secrets(k, secrets) if isinstance(k, str) else k): _redact_secrets(v, secrets)
            for k, v in value.items()
        }
    return value


def _safe_error_text(error_value: Any, *, max_len: int = 240) -> str:
    text = " ".join(str(error_value or "").split())
    text = _SENSITIVE_PARAM_RE.sub(r"\1<redacted>", text)
    if len(text) > max_len:
        return text[:max_len] + "..."
    return text


class PiazzaClient:
    """Synchronous Piazza RPC client backed by httpx."""

    def __init__(
        self,
        cookies: dict[str, str],
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        persist_cookies: bool = False,
        cookie_records: list[dict[str, Any]] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cookies = {k: v for k, v in cookies.items() if k and v}
        self._timeout = timeout
        self._persist_cookies = persist_cookies
        self._persisted_auth_cookies = {
            k: v for k, v in self.cookies.items() if k in ("session_id", "piazza_session") and v
        }
        self._persisted_cookie_records = list(cookie_records or [])
        self.last_status_code: int | None = None
        self._host = (urlparse(self.base_url).hostname or "piazza.com").lower()
        self._cookie_seq: dict[tuple[str | None, str | None, str], int] = {}
        self._seq_counter = 0
        self._external_client: httpx.Client | None = None
        jar = httpx.Cookies()
        self._client = httpx.Client(
            timeout=timeout,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Content-Type": "application/json; charset=UTF-8",
                "Origin": self.base_url,
                "Referer": f"{self.base_url}/",
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": "Mozilla/5.0 (compatible; piazza-cli/0.1)",
            },
            cookies=jar,
            follow_redirects=False,
        )
        now = time.time()
        recorded_names: set[str] = set()
        for rec in cookie_records or []:
            name = rec.get("name")
            value = rec.get("value")
            if not name:
                continue
            name_str = str(name)
            recorded_names.add(name_str)
            if not value:
                continue
            exp = rec.get("expires")
            if exp == 0:
                exp = None
            if exp is not None and exp <= now:
                continue
            dom_raw = str(rec.get("domain") or "")
            dom_attr = dom_raw if dom_raw else None
            if dom_attr is not None:
                norm_dom = self._norm_cookie_domain(dom_attr, strip_local=False)
                if not (self._host == norm_dom or self._host.endswith("." + norm_dom)):
                    continue
            cpath = str(rec.get("path") or "/")
            stored_dom, stored_path = self._set_jar_cookie(name_str, str(value), dom_attr, cpath, exp)
            self._seq_counter += 1
            self._cookie_seq[(stored_dom, stored_path, name_str)] = self._seq_counter
        for k, v in self.cookies.items():
            if k in recorded_names:
                continue
            stored_dom, stored_path = self._set_jar_cookie(k, v, None, "/", None)
            self._seq_counter += 1
            self._cookie_seq[(stored_dom, stored_path, k)] = self._seq_counter
        # Reconcile flat self.cookies against live jar entries for recorded names so expired records aren't revived.
        for name_str in recorded_names:
            live_val = self._best_cookie_value(name_str, "/logic/api")
            if live_val is not None:
                self.cookies[name_str] = live_val
            else:
                self.cookies.pop(name_str, None)

    @classmethod
    def from_config(cls, cfg: Config | None = None) -> PiazzaClient:
        cfg = cfg or load_config()
        if not cfg.cookies and not cfg.cookie_records:
            raise AuthError("Not signed in to Piazza. Run `piazza auth login` to sign in.")
        return cls(
            cfg.cookies,
            base_url=cfg.base_url,
            persist_cookies=not bool(os.environ.get("PIAZZA_SESSION_ID")),
            cookie_records=cfg.cookie_records,
        )

    def close(self) -> None:
        self._client.close()
        if self._external_client is not None:
            self._external_client.close()

    def __enter__(self) -> PiazzaClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @staticmethod
    def _cookie_path_matches(cookie_path: str | None, request_path: str) -> bool:
        """RFC 6265 section 5.1.4 path-match rule."""
        path = cookie_path or "/"
        if request_path == path:
            return True
        if request_path.startswith(path):
            return path.endswith("/") or request_path[len(path)] == "/"
        return False

    def _norm_cookie_domain(self, domain: str | None, *, strip_local: bool = True) -> str:
        dom = (domain or self._host).lstrip(".").lower()
        if strip_local and dom.endswith(".local"):
            stripped = dom.removesuffix(".local")
            if stripped == self._host or stripped == f"[{self._host}]":
                dom = stripped
        if dom.startswith("[") and dom.endswith("]"):
            dom = dom[1:-1]
        return dom

    @staticmethod
    def _cookie_is_expired(cookie: Any, now: float) -> bool:
        exp = getattr(cookie, "expires", None)
        return exp is not None and exp != 0 and exp <= now

    def _cookie_domain_matches(self, cookie: Any) -> bool:
        raw_dom = getattr(cookie, "domain", None)
        if not raw_dom:
            return True
        domain_specified = bool(getattr(cookie, "domain_specified", False))
        dom = self._norm_cookie_domain(raw_dom, strip_local=not domain_specified)
        if not domain_specified:
            return self._host == dom
        return self._host == dom or self._host.endswith("." + dom)

    def _matching_cookies_for(self, request_path: str = "/logic/api") -> list[Any]:
        """Return live non-expired cookies applicable to (self._host, request_path) in priority order."""
        now = time.time()
        matches = [
            cookie
            for cookie in self._client.cookies.jar
            if cookie.name
            and cookie.value
            and not self._cookie_is_expired(cookie, now)
            and self._cookie_domain_matches(cookie)
            and self._cookie_path_matches(cookie.path, request_path)
        ]
        # RFC 6265 orders more specific paths first; break ties by most recently updated slot.
        matches.sort(
            key=lambda c: (len(c.path or "/"), self._cookie_seq.get((c.domain, c.path, c.name), 0)),
            reverse=True,
        )
        return matches

    def _best_cookie_value(self, name: str, request_path: str = "/logic/api") -> str | None:
        """Select the best-matching non-expired cookie in the live jar using RFC 6265 specificity."""
        for cookie in self._matching_cookies_for(request_path):
            if cookie.name == name:
                return str(cookie.value)
        return None

    @staticmethod
    def _default_cookie_path(request_path: str) -> str:
        """RFC 6265 section 5.1.4 default-path calculation."""
        if not request_path or not request_path.startswith("/") or request_path.count("/") <= 1:
            return "/"
        return request_path.rsplit("/", 1)[0] or "/"

    @staticmethod
    def _parse_cookie_expiry(cval: str, attrs: dict[str, str], now: float) -> tuple[bool, int | None]:
        """Return (is_expired, expires_timestamp) with RFC 6265 Max-Age precedence over Expires."""
        if not cval.strip():
            return True, 0
        if "max-age" in attrs:
            raw_ma = attrs["max-age"].strip()
            if re.fullmatch(r"-?[0-9]+", raw_ma):
                delta = int(raw_ma)
                if delta <= 0:
                    return True, 0
                return False, int(now + delta)
        if "expires" in attrs and attrs["expires"]:
            try:
                dt = parsedate_to_datetime(attrs["expires"])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts = int(dt.timestamp())
                return (True, 0) if ts <= now else (False, ts)
            except (TypeError, ValueError, OverflowError):
                pass
        return False, None

    def _clear_jar_identity(self, name: str, norm_dom: str, exact_path: str) -> None:
        jar = self._client.cookies.jar
        for existing in list(jar):
            if existing.name != name:
                continue
            if self._norm_cookie_domain(existing.domain) == norm_dom and (existing.path or "/") == exact_path:
                try:
                    jar.clear(existing.domain, existing.path, existing.name)
                except KeyError:
                    pass

    def _set_jar_cookie(self, name: str, value: str, domain_attr: str | None, path: str, expires: int | None) -> tuple[str, str]:
        jar = self._client.cookies.jar
        if "." in self._host and ":" not in self._host:
            if domain_attr:
                dom = "." + domain_attr.lstrip(".").lower()
                domain_specified = True
                domain_initial_dot = True
            else:
                dom = self._host
                domain_specified = False
                domain_initial_dot = False
        else:
            dom = ""
            domain_specified = False
            domain_initial_dot = False
        cookie = Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=dom,
            domain_specified=domain_specified,
            domain_initial_dot=domain_initial_dot,
            path=path,
            path_specified=True,
            secure=True,
            expires=expires,
            discard=expires is None,
            comment=None,
            comment_url=None,
            rest={},
        )
        jar.set_cookie(cookie)
        return dom, path

    def _sync_rotated_cookies(self, response: httpx.Response, request_path: str = "/logic/api") -> None:
        """Apply response Set-Cookie headers strictly in header order by normalized identity."""
        set_cookie_headers = response.headers.get_list("set-cookie")
        if not set_cookie_headers:
            return

        now = time.time()
        default_path = self._default_cookie_path(request_path)
        touched_names: set[str] = set()

        for raw_hdr in set_cookie_headers:
            parts = [p.strip() for p in raw_hdr.split(";") if p.strip()]
            if not parts or "=" not in parts[0]:
                continue
            cname, cval = parts[0].split("=", 1)
            cname = cname.strip()
            cval = cval.strip()
            if not cname:
                continue
            attrs = {
                p.split("=", 1)[0].strip().lower(): (p.split("=", 1)[1].strip() if "=" in p else "")
                for p in parts[1:]
            }
            domain_attr = attrs.get("domain") or None
            norm_dom = self._norm_cookie_domain(domain_attr, strip_local=False)
            if not (self._host == norm_dom or self._host.endswith("." + norm_dom)):
                # Purge any foreign-domain cookie httpx's auto-extractor may have stored (e.g. .localhost.local).
                jar = self._client.cookies.jar
                for existing in list(jar):
                    if (
                        existing.name == cname
                        and getattr(existing, "domain_specified", False)
                        and self._norm_cookie_domain(existing.domain, strip_local=False) == norm_dom
                    ):
                        try:
                            jar.clear(existing.domain, existing.path, existing.name)
                        except KeyError:
                            pass
                continue
            raw_path = attrs.get("path") or ""
            cpath = raw_path if raw_path.startswith("/") else default_path
            if raw_path and not raw_path.startswith("/"):
                # Clear any invalid-path cookie httpx's auto-extractor may have inserted (e.g. `bad%20path`).
                jar = self._client.cookies.jar
                for existing in list(jar):
                    if (
                        existing.name == cname
                        and self._norm_cookie_domain(existing.domain) == norm_dom
                        and existing.path
                        and not existing.path.startswith("/")
                    ):
                        try:
                            jar.clear(existing.domain, existing.path, existing.name)
                        except KeyError:
                            pass
            touched_names.add(cname)

            is_expired, exp_ts = self._parse_cookie_expiry(cval, attrs, now)
            self._clear_jar_identity(cname, norm_dom, cpath)
            if not is_expired:
                stored_dom, stored_path = self._set_jar_cookie(cname, cval, domain_attr, cpath, exp_ts)
                self._seq_counter += 1
                self._cookie_seq[(stored_dom, stored_path, cname)] = self._seq_counter

        for name in touched_names:
            selected = self._best_cookie_value(name, "/logic/api")
            if selected is None:
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = selected

    def export_auth_cookie_records(self) -> list[dict[str, Any]]:
        """Export live non-expired Piazza auth cookies with exact domain, path, expiry, and recency order."""
        now = time.time()
        items: list[tuple[int, dict[str, Any]]] = []
        for cookie in self._client.cookies.jar:
            if cookie.name not in ("session_id", "piazza_session") or not cookie.value:
                continue
            if self._cookie_is_expired(cookie, now):
                continue
            if not self._cookie_domain_matches(cookie):
                continue
            # Export "" for host-only cookies so reload preserves host-only vs explicit domain scope.
            dom = str(cookie.domain) if getattr(cookie, "domain_specified", False) and cookie.domain else ""
            seq = self._cookie_seq.get((cookie.domain, cookie.path, cookie.name), 0)
            items.append(
                (
                    seq,
                    {
                        "name": str(cookie.name),
                        "value": str(cookie.value),
                        "domain": dom,
                        "path": str(cookie.path or "/"),
                        "expires": int(cookie.expires) if cookie.expires is not None else None,
                    },
                )
            )
        items.sort(key=lambda pair: (pair[0], pair[1]["name"], pair[1]["domain"], pair[1]["path"]))
        return [rec for _, rec in items]

    def _current_session_id(self, request_path: str = "/logic/api") -> str | None:
        """Read the best-matching newest session_id for request_path without triggering CookieConflict."""
        return self._best_cookie_value("session_id", request_path)

    def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        nid: str | None = None,
        nid_key: str = "nid",
        api_type: str = "logic",
        redact: tuple[str, ...] = (),
    ) -> Any:
        """Call a Piazza RPC method on /logic/api or /main/api."""
        if not self.cookies and not any(self._client.cookies.jar):
            raise AuthError("Not signed in to Piazza. Run `piazza auth login` to sign in.")

        payload_params: dict[str, Any] = dict(params or {})
        if nid is not None:
            payload_params[nid_key] = nid

        if api_type == "logic":
            request_path = "/logic/api"
            aid = generate_nonce()
            url = f"{self.base_url}{request_path}?method={method}&aid={aid}"
        elif api_type == "main":
            request_path = "/main/api"
            url = f"{self.base_url}{request_path}"
        else:
            raise ValueError(f"Unsupported Piazza api_type: {api_type!r}")

        headers: dict[str, str] = {}
        ordered_cookies = self._matching_cookies_for(request_path)
        if ordered_cookies:
            headers["Cookie"] = "; ".join(f"{c.name}={c.value}" for c in ordered_cookies)
            for c in ordered_cookies:
                if c.name == "session_id":
                    headers["CSRF-Token"] = str(c.value)
                    break

        response = self._client.post(
            url,
            json={"method": method, "params": payload_params},
            headers=headers,
        )
        self.last_status_code = response.status_code
        self._sync_rotated_cookies(response, request_path)
        if response.status_code in (301, 302, 303, 307, 308):
            raise AuthError(
                f"Piazza redirected {method} (HTTP {response.status_code}); your session may have expired. "
                "Run `piazza auth login` to sign in again."
            )
        if response.status_code in (401, 403):
            raise AuthError(
                f"Piazza rejected the session (HTTP {response.status_code}). "
                "Run `piazza auth login` to sign in again."
            )
        if response.status_code >= 400:
            raise PiazzaError(f"Piazza API returned HTTP {response.status_code} for {method}.")

        try:
            body = response.json()
        except ValueError as exc:
            raise PiazzaError(f"Piazza returned non-JSON response for {method}.") from exc

        if not isinstance(body, dict):
            raise PiazzaError(f"Unexpected Piazza response shape for {method}.")

        error = body.get("error")
        if error:
            if _looks_like_auth_error(error):
                raise AuthError("Piazza session is not authenticated or has expired. Run `piazza auth login`.")
            raw_error: Any = _redact_secrets(error, redact) if redact else error
            if redact and not isinstance(raw_error, (str, list, dict)):
                raw_error = _redact_secrets(str(raw_error), redact)
            raise PiazzaError(f"Piazza API error for {method}: {_safe_error_text(raw_error)}")

        if "result" not in body:
            raise PiazzaError(f"Unexpected Piazza response shape for {method} (missing 'result').")

        if response.status_code == 200:
            self._persist_live_auth_cookies()

        return body.get("result")

    def _persist_live_auth_cookies(self) -> None:
        """Refresh live auth cookies from the jar and persist them if Piazza rotated them."""
        current_auth: dict[str, str] = {}
        for name in ("session_id", "piazza_session"):
            live_val = self._best_cookie_value(name, "/logic/api")
            if live_val is not None:
                self.cookies[name] = live_val
                current_auth[name] = live_val
            else:
                self.cookies.pop(name, None)

        current_records = self.export_auth_cookie_records()
        if self._persist_cookies and (
            current_auth != self._persisted_auth_cookies or current_records != self._persisted_cookie_records
        ):
            if persist_rotated_cookies(
                self.cookies,
                expected_origin=self.base_url,
                expected_previous_auth_cookies=self._persisted_auth_cookies,
                expected_previous_cookie_records=self._persisted_cookie_records,
                cookie_records=current_records,
            ):
                self._persisted_auth_cookies = current_auth
                self._persisted_cookie_records = current_records

    # --- High-level RPC wrappers -------------------------------------------------------

    def user_status(self) -> dict[str, Any]:
        result = self.rpc("user.status")
        if not isinstance(result, dict):
            raise PiazzaError("Unexpected user.status response from Piazza.")
        return result

    def user_profile(self) -> dict[str, Any]:
        result = self.rpc("user_profile.get_profile")
        if not isinstance(result, dict):
            raise PiazzaError("Unexpected user_profile.get_profile response from Piazza.")
        return result

    def get_my_feed(
        self,
        nid: str,
        *,
        limit: int = 50,
        offset: int = 0,
        sort: str = "updated",
    ) -> dict[str, Any]:
        result = self.rpc(
            "network.get_my_feed",
            {"limit": limit, "offset": offset, "sort": sort},
            nid=nid,
        )
        if not isinstance(result, dict) or not isinstance(result.get("feed"), list):
            raise PiazzaError("Unexpected feed response from Piazza.")
        return result

    def filter_feed(
        self,
        nid: str,
        *,
        kind: str,
        folder: str | None = None,
        sort: str = "updated",
    ) -> dict[str, Any]:
        if kind == "folder":
            if not folder:
                raise ValueError("Folder name is required when filtering by folder.")
            params: dict[str, Any] = {"sort": sort, "folder": 1, "filter_folder": folder}
        else:
            params = {"sort": sort, kind: 1}
        result = self.rpc("network.filter_feed", params, nid=nid)
        if not isinstance(result, dict) or not isinstance(result.get("feed"), list):
            raise PiazzaError("Unexpected filtered feed response from Piazza.")
        return result

    def search_feed(self, nid: str, query: str) -> list[dict[str, Any]]:
        result = self.rpc("network.search", {"query": query}, nid=nid)
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and isinstance(result.get("feed"), list):
            return list(result["feed"])
        raise PiazzaError("Unexpected search response from Piazza.")

    def get_post(self, nid: str, cid: str | int) -> dict[str, Any]:
        result = self.rpc("content.get", {"cid": str(cid), "student_view": None}, nid=nid)
        if not isinstance(result, dict):
            raise PiazzaError(f"Post {cid} was not found or returned an unexpected payload.")
        return result

    # --- Plain HTTP (non-RPC) pages and files ------------------------------------------

    _MAX_REDIRECTS = 5
    _LOGIN_PATH_RE = re.compile(r"(?:login|signup|sign_in|sign_up)", re.I)

    def _is_piazza_origin(self, url: str) -> bool:
        try:
            return url_origin(url) == url_origin(self.base_url)
        except ValueError:
            return False

    def _plain_http(self) -> httpx.Client:
        """Transport for page/file GETs. It never shares the session jar: httpx would otherwise store
        Set-Cookie from responses we later reject. Session cookies are attached explicitly, and rotated
        cookies are applied to the session jar only after a response is validated."""
        if self._external_client is None:
            self._external_client = httpx.Client(timeout=self._timeout, follow_redirects=False)
        return self._external_client

    @contextmanager
    def stream_get(
        self,
        path_or_url: str,
        *,
        accept: str = "*/*",
        forbidden_is_auth: bool = True,
    ) -> Iterator[httpx.Response]:
        """Stream a GET, following redirects manually.

        Session cookies are only ever sent to (and accepted from) the exact Piazza origin; other hops
        go through a separate cookie-less client. Only a complete 200 response is yielded.
        """
        url = urljoin(self.base_url + "/", path_or_url)
        # Cookies rotated by intermediate redirect hops are applied to the jar so later hops send them,
        # but committed (persisted) only when the caller accepts the final response; otherwise rolled back.
        snapshot: tuple[list[Any], dict[Any, int], int, dict[str, str]] | None = None
        try:
            with self._stream_get_chain(url, accept, forbidden_is_auth) as (response, staged):
                snapshot = staged
                yield response
        except BaseException:
            if snapshot is not None:
                self._restore_cookie_state(snapshot)
            raise
        if snapshot is not None:
            self._persist_live_auth_cookies()

    def _snapshot_cookie_state(self) -> tuple[list[Any], dict[Any, int], int, dict[str, str]]:
        return list(self._client.cookies.jar), dict(self._cookie_seq), self._seq_counter, dict(self.cookies)

    def _restore_cookie_state(self, snap: tuple[list[Any], dict[Any, int], int, dict[str, str]]) -> None:
        jar = self._client.cookies.jar
        jar.clear()
        for cookie in snap[0]:
            jar.set_cookie(cookie)
        self._cookie_seq, self._seq_counter, self.cookies = dict(snap[1]), snap[2], dict(snap[3])

    @contextmanager
    def _stream_get_chain(
        self, url: str, accept: str, forbidden_is_auth: bool
    ) -> Iterator[tuple[httpx.Response, tuple[list[Any], dict[Any, int], int, dict[str, str]] | None]]:
        """Follow the redirect chain. Yields (final response, cookie snapshot taken before the first
        rotation, or None if nothing rotated). On any failure the jar is restored before raising."""
        snapshot: tuple[list[Any], dict[Any, int], int, dict[str, str]] | None = None
        # Once a redirect chain leaves the Piazza origin, never attach session cookies again.
        same_origin = True
        for _ in range(self._MAX_REDIRECTS + 1):
            same_origin = same_origin and self._is_piazza_origin(url)
            headers = {"Accept": accept, "User-Agent": "Mozilla/5.0 (compatible; piazza-cli)"}
            try:
                request = httpx.Request("GET", url, headers=headers)
            except (ValueError, httpx.InvalidURL) as exc:
                raise PiazzaError("Piazza returned an invalid download URL.") from exc
            # Match cookies against the normalized path httpx will actually send.
            request_path = request.url.raw_path.decode("ascii").split("?", 1)[0] or "/"
            if same_origin:
                ordered = self._matching_cookies_for(request_path)
                if ordered:
                    request.headers["Cookie"] = "; ".join(f"{c.name}={c.value}" for c in ordered)
            plain = self._plain_http()
            try:
                response = plain.send(request, stream=True)
            except BaseException:
                if snapshot is not None:
                    self._restore_cookie_state(snapshot)
                raise
            plain.cookies.clear()  # never used for sending; keep it empty
            try:
                self.last_status_code = response.status_code
                rotates = same_origin and bool(response.headers.get_list("set-cookie"))
                if 300 <= response.status_code < 400:
                    location = response.headers.get("location")
                    if not location:
                        raise PiazzaError(f"Piazza returned HTTP {response.status_code} without a redirect target.")
                    try:
                        next_url = urljoin(url, location)
                        next_parsed = urlparse(next_url)
                    except ValueError as exc:
                        raise PiazzaError("Piazza redirected to an invalid URL.") from exc
                    if next_parsed.scheme not in ("http", "https"):
                        raise PiazzaError("Piazza redirected to an unsupported URL scheme.")
                    if urlparse(url).scheme == "https" and next_parsed.scheme != "https":
                        raise PiazzaError("Refusing to follow a redirect from HTTPS to plain HTTP.")
                    if (
                        same_origin
                        and self._is_piazza_origin(next_url)
                        and self._LOGIN_PATH_RE.search(next_parsed.path or "")
                    ):
                        raise AuthError(
                            "Piazza redirected to its sign-in page; your session may have expired. "
                            "Run `piazza auth login` to sign in again."
                        )
                    if same_origin and self._is_piazza_origin(next_url) and (next_parsed.path or "/") == "/":
                        raise PiazzaError("Piazza redirected to its home page (no access to this page or file).")
                    if rotates:  # only after the hop passed every check; committed at the end
                        if snapshot is None:
                            snapshot = self._snapshot_cookie_state()
                        self._sync_rotated_cookies(response, request_path)
                    url = next_url
                    continue
                if same_origin and (
                    response.status_code == 401 or (response.status_code == 403 and forbidden_is_auth)
                ):
                    raise AuthError(
                        f"Piazza rejected the session (HTTP {response.status_code}). "
                        "Run `piazza auth login` to sign in again."
                    )
                if response.status_code != 200:
                    where = "Piazza" if same_origin else "The download host"
                    raise PiazzaError(f"{where} returned HTTP {response.status_code}.")
                if rotates:
                    if snapshot is None:
                        snapshot = self._snapshot_cookie_state()
                    self._sync_rotated_cookies(response, request_path)
                yield response, snapshot
                return
            except BaseException:
                if snapshot is not None:
                    self._restore_cookie_state(snapshot)
                raise
            finally:
                response.close()
        if snapshot is not None:
            self._restore_cookie_state(snapshot)
        raise PiazzaError("Too many redirects from Piazza.")

    def get_page(self, path: str, parse: Callable[[str], _T]) -> _T:
        """Fetch an HTML page from Piazza and return parse(text).

        Parsing happens inside the request context, so cookies set by a page that fails to parse
        (e.g. a sign-in page served with HTTP 200) are never applied or persisted.
        """
        with self.stream_get(path, accept="text/html,application/xhtml+xml") as response:
            response.read()
            return parse(response.text)

    def mark_unread(self, nid: str, post_id: str) -> Any:
        return self.rpc("content.mark_unread", {"cid": post_id}, nid=nid)

    def get_users(self, nid: str, user_ids: list[str]) -> list[dict[str, Any]]:
        unique_ids = sorted({uid for uid in user_ids if uid})
        if not unique_ids:
            return []
        result = self.rpc("network.get_users", {"ids": unique_ids}, nid=nid)
        if not isinstance(result, list):
            raise PiazzaError("Unexpected network.get_users response from Piazza.")
        return result

    def content_create(self, nid: str, params: dict[str, Any]) -> Any:
        result = self.rpc("content.create", params, nid=nid)
        if result is None:
            raise PiazzaError("Piazza content.create returned an empty result.")
        return result

    def content_answer(self, nid: str, params: dict[str, Any]) -> Any:
        result = self.rpc("content.answer", params, nid=nid)
        if result is None:
            raise PiazzaError("Piazza content.answer returned an empty result.")
        return result

    def content_update(self, nid: str, params: dict[str, Any]) -> Any:
        return self.rpc("content.update", params, nid=nid)

    def content_delete(self, nid: str, post_id: str) -> Any:
        return self.rpc("content.delete", {"cid": post_id}, nid=nid)

    def find_school(self, email: str) -> dict[str, Any]:
        result = self.rpc("network.find_school", {"email": email})
        if isinstance(result, dict):
            return result
        return {}

    def filter_schools(self, name: str) -> dict[str, Any]:
        result = self.rpc("network.filter_schools", {"name": name})
        if not isinstance(result, dict) or not isinstance(result.get("list"), list):
            raise PiazzaError("Unexpected network.filter_schools response from Piazza.")
        return result

    def filter_classes(self, school_email: str, term: str, query: str) -> dict[str, Any]:
        result = self.rpc("network.filter_classes", {"email": school_email, "term": term, "str": query})
        if not isinstance(result, dict) or not isinstance(result.get("list"), list):
            raise PiazzaError("Unexpected network.filter_classes response from Piazza.")
        return result

    def join_network(self, params: dict[str, Any]) -> Any:
        raw_codes = params.get("codes") if isinstance(params, dict) else None
        redact = (
            tuple(str(v) for v in raw_codes.values() if isinstance(v, str) and v)
            if isinstance(raw_codes, dict)
            else ()
        )
        result = self.rpc("network.join", params, redact=redact)
        if result in (None, False, "") or (isinstance(result, (dict, list)) and not result):
            raise PiazzaError("Piazza network.join did not acknowledge enrollment.")
        return result

    def drop_network(self, nid: str) -> Any:
        result = self.rpc("network.drop", {"nid": nid})
        if result in (None, False, "") or (isinstance(result, (dict, list)) and not result):
            raise PiazzaError("Piazza network.drop did not acknowledge class removal.")
        return result
