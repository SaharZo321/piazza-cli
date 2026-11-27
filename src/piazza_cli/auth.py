"""Authentication helpers for Piazza (email/password, session cookies, optional browser import)."""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from piazza_cli.client import PiazzaClient, sanitize_url
from piazza_cli.config import AuthError, DEFAULT_BASE_URL, normalize_base_url, url_origin

CSRF_TOKEN_RE = re.compile(r'CSRF_TOKEN\s*=\s*"([^"]+)"', re.I)
ERROR_MSG_RE = re.compile(r'var\s+ERROR_MSG\s*=\s*"([^"]+)"', re.I)
COOKIE_PAIR_RE = re.compile(r'([A-Za-z0-9_.-]+)=("[^"]*"|[^;\s\']+)')
_SET_COOKIE_ATTRS = frozenset({"path", "domain", "expires", "max-age", "samesite", "secure", "httponly", "priority"})
_PIAZZA_AUTH_COOKIES = frozenset({"session_id", "piazza_session"})
_TRUSTED_CREDENTIAL_ORIGINS = frozenset(
    {
        ("https", "piazza.com", 443),
        ("https", "www.piazza.com", 443),
    }
)
SUPPORTED_BROWSERS = ("auto", "chrome", "chromium", "firefox", "edge", "brave", "safari", "opera", "vivaldi")


def parse_cookie_input(raw: str) -> dict[str, str]:
    """Parse a pasted session_id value, 'session_id=...', or full Cookie header string."""
    text = (raw or "").strip()
    if not text:
        raise AuthError("Empty cookie input.")

    had_cookie_prefix = False
    if text.lower().startswith("cookie:"):
        had_cookie_prefix = True
        text = text.split(":", 1)[1].strip()

    bare_padded_token = (
        not had_cookie_prefix
        and bool(re.fullmatch(r'"?[A-Za-z0-9+/_\-.]+={1,2}"?', text))
        and not text.strip('"').lower().startswith(("session_id=", "piazza_session="))
    )

    if "=" in text and not bare_padded_token:
        cookies: dict[str, str] = {}
        for match in COOKIE_PAIR_RE.finditer(text):
            name = match.group(1).strip()
            value = match.group(2).strip().strip('"')
            if not name or not value or name.lower() in _SET_COOKIE_ATTRS:
                continue
            cookies[name] = value
        if not cookies:
            raise AuthError("Could not parse any cookie name=value pairs from input.")
        if "session_id" not in cookies:
            raise AuthError(
                "Cookie input did not contain `session_id`. "
                "Copy the `session_id` cookie from piazza.com in your browser DevTools."
            )
        return {k: v for k, v in cookies.items() if k in _PIAZZA_AUTH_COOKIES}

    stripped = text.strip('"')
    if not stripped or any(ch.isspace() for ch in stripped):
        raise AuthError("Invalid session_id value (contains whitespace).")
    return {"session_id": stripped}


def verify_cookies(
    cookies: dict[str, str],
    *,
    base_url: str = DEFAULT_BASE_URL,
    cookie_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify Piazza session cookies via user.status and require an authenticated user identity.

    Updates `cookies` (and optional `cookie_records`) in place if Piazza rotates auth cookies
    during an HTTP 200 verification.
    """
    normalized = normalize_base_url(base_url)
    with PiazzaClient(cookies, base_url=normalized, cookie_records=cookie_records) as client:
        status = client.user_status()
        rotated_cookies = dict(client.cookies)
        rotated_records = client.export_auth_cookie_records()
        status_code = client.last_status_code
    if not status.get("id") and not status.get("email"):
        raise AuthError("Piazza session cookies were not accepted (no authenticated user identity returned).")
    if status_code == 200:
        for k in _PIAZZA_AUTH_COOKIES:
            val = rotated_cookies.get(k)
            if val:
                cookies[k] = val
            else:
                cookies.pop(k, None)
        if cookie_records is not None:
            cookie_records[:] = rotated_records
    return status


def _cookie_matches_domain(
    cookie_domain: str | None,
    expected_host: str,
    *,
    domain_specified: bool = True,
) -> bool:
    if not cookie_domain:
        return True
    dom = cookie_domain.lstrip(".").lower()
    host = expected_host.lower()
    if not domain_specified:
        return host == dom
    return host == dom or host.endswith("." + dom)


def _extract_auth_cookie_records_from_jar(jar: Any, expected_host: str) -> list[dict[str, Any]]:
    """Extract non-expired Piazza auth cookie records preserving domain, path, and expiry."""
    now = time.time()
    records: list[dict[str, Any]] = []
    for cookie in jar:
        name = getattr(cookie, "name", None)
        value = getattr(cookie, "value", None)
        if not name or not value or name not in _PIAZZA_AUTH_COOKIES:
            continue
        domain = getattr(cookie, "domain", None)
        domain_specified = bool(getattr(cookie, "domain_specified", False))
        if not _cookie_matches_domain(domain, expected_host, domain_specified=domain_specified):
            continue
        expires = getattr(cookie, "expires", None)
        exp_val = int(expires) if isinstance(expires, (int, float)) and not isinstance(expires, bool) else None
        if exp_val == 0:
            exp_val = None
        if exp_val is not None and exp_val <= now:
            continue
        dom_str = str(domain) if domain_specified and domain else ""
        cpath = str(getattr(cookie, "path", None) or "/")
        records.append(
            {
                "name": str(name),
                "value": str(value),
                "domain": dom_str,
                "path": cpath if cpath.startswith("/") else "/",
                "expires": exp_val,
            }
        )
    return records


def _extract_auth_cookies_from_jar(jar: Any, expected_host: str) -> dict[str, str]:
    """Extract non-expired Piazza auth cookies from a CookieJar without CookieConflict."""
    return {rec["name"]: rec["value"] for rec in _extract_auth_cookie_records_from_jar(jar, expected_host)}


def login_with_credentials(
    email: str,
    password: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    cookie_records: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, str], dict[str, Any], str]:
    """Sign in to Piazza with email + password and return (cookies, user_status, verified_base_url).

    Credentials are used only in memory for this request and are never saved to disk.
    """
    email = (email or "").strip()
    if not email or not password:
        raise AuthError("Email and password are required.")

    normalized = normalize_base_url(base_url)
    if url_origin(normalized) not in _TRUSTED_CREDENTIAL_ORIGINS:
        raise AuthError(
            f"Password login is only allowed for {DEFAULT_BASE_URL} (got {sanitize_url(normalized)}). "
            "Use `piazza auth login --cookie` for custom URLs."
        )

    expected_host = urlparse(normalized).hostname or "piazza.com"
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; piazza-cli/0.1)",
        "Origin": normalized,
        "Referer": f"{normalized}/",
    }

    with httpx.Client(timeout=30.0, headers=headers, follow_redirects=False) as client:
        csrf_resp = client.get(f"{normalized}/main/csrf_token")
        if csrf_resp.status_code != 200:
            raise AuthError(f"Could not fetch Piazza CSRF token (HTTP {csrf_resp.status_code}).")
        csrf_match = CSRF_TOKEN_RE.search(csrf_resp.text)
        if not csrf_match:
            raise AuthError("Could not parse CSRF token from Piazza.")
        csrf_token = csrf_match.group(1)

        login_resp = client.post(
            f"{normalized}/class",
            data={
                "from": "/signup",
                "email": email,
                "password": password,
                "remember": "on",
                "csrf_token": csrf_token,
            },
        )
        # Follow only safe same-origin/trusted GET redirects (301/302/303); never resend POST credentials
        # or leak host-only cookies across host boundaries, while retaining them for a return hop.
        hops = 0
        while login_resp.status_code in (301, 302, 303) and hops < 5:
            location = (login_resp.headers.get("location") or "").strip()
            if not location:
                break
            next_url = urljoin(str(login_resp.url), location)
            if url_origin(next_url) not in _TRUSTED_CREDENTIAL_ORIGINS:
                raise AuthError(
                    f"Refusing to follow untrusted login redirect ({sanitize_url(next_url)})."
                )
            next_httpx = httpx.URL(next_url)
            next_host = (next_httpx.host or "").lower()
            next_path = next_httpx.raw_path.decode("ascii", errors="ignore").split("?", 1)[0] or "/"
            now = time.time()
            hop_matches: list[tuple[int, str]] = []
            for existing in client.cookies.jar:
                if not existing.name or not existing.value:
                    continue
                exp = getattr(existing, "expires", None)
                if exp is not None and exp != 0 and exp <= now:
                    continue
                dom_spec = bool(getattr(existing, "domain_specified", False))
                if not _cookie_matches_domain(existing.domain, next_host, domain_specified=dom_spec):
                    continue
                cpath = existing.path or "/"
                if PiazzaClient._cookie_path_matches(cpath, next_path):
                    hop_matches.append((len(cpath), f"{existing.name}={existing.value}"))
            hop_matches.sort(key=lambda item: item[0], reverse=True)
            req = client.build_request("GET", next_url)
            if hop_matches:
                req.headers["Cookie"] = "; ".join(pair for _, pair in hop_matches)
            else:
                req.headers.pop("cookie", None)
            login_resp = client.send(req)
            hops += 1

        if login_resp.status_code != 200:
            raise AuthError(f"Piazza login failed (HTTP {login_resp.status_code}).")

        if ERROR_MSG_RE.search(login_resp.text):
            raise AuthError("Piazza rejected the email or password.")

        final_parsed = urlparse(str(login_resp.url))
        final_host = (final_parsed.hostname or expected_host).lower()
        final_origin = normalize_base_url(
            f"https://{final_host}:{final_parsed.port}" if final_parsed.port else f"https://{final_host}"
        )
        extracted_records = _extract_auth_cookie_records_from_jar(client.cookies.jar, final_host)
        cookies = {rec["name"]: rec["value"] for rec in extracted_records}

    if "session_id" not in cookies:
        raise AuthError(
            "Piazza did not return a session_id cookie. "
            "If your school uses SSO, use `piazza auth login --cookie` or `--browser`."
        )

    if cookie_records is not None:
        cookie_records[:] = extracted_records
        status = verify_cookies(cookies, base_url=final_origin, cookie_records=cookie_records)
    else:
        status = verify_cookies(cookies, base_url=final_origin, cookie_records=extracted_records)
    return cookies, status, final_origin


def import_browser_cookies(
    browser: str = "auto",
    *,
    base_url: str = DEFAULT_BASE_URL,
    cookie_records: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Import piazza.com cookies from a local desktop browser using optional browser-cookie3."""
    chosen = (browser or "auto").strip().lower()
    if chosen not in SUPPORTED_BROWSERS:
        allowed = ", ".join(SUPPORTED_BROWSERS)
        raise ValueError(f"Unsupported browser {browser!r}. Choose one of: {allowed}.")

    normalized = normalize_base_url(base_url)
    expected_host = urlparse(normalized).hostname or "piazza.com"

    try:
        import browser_cookie3  # type: ignore[import-untyped]
    except ImportError as exc:
        raise AuthError(
            "Browser cookie import requires `browser-cookie3`. Install the optional extra:\n"
            '  uv tool install "piazza-cli[browser]"   (or: pip install "piazza-cli[browser]")\n'
            "Or use `piazza auth login` (email/password) or `piazza auth login --cookie` instead."
        ) from exc

    attr_name = "load" if chosen == "auto" else chosen
    loader = getattr(browser_cookie3, attr_name, None)
    if loader is None:
        raise AuthError(f"Installed browser-cookie3 does not support browser {chosen!r}.")
    try:
        jar = loader(domain_name=expected_host)
    except Exception as exc:
        raise AuthError(f"Could not read cookies from {chosen}: {exc}") from exc

    extracted_records = _extract_auth_cookie_records_from_jar(jar, expected_host)
    cookies = {rec["name"]: rec["value"] for rec in extracted_records}
    if "session_id" not in cookies:
        raise AuthError(
            f"No valid Piazza `session_id` cookie found in {chosen}. "
            "Make sure you are signed in to piazza.com in that browser, or use `--cookie`."
        )

    if cookie_records is not None:
        cookie_records[:] = extracted_records
        status = verify_cookies(cookies, base_url=normalized, cookie_records=cookie_records)
    else:
        status = verify_cookies(cookies, base_url=normalized, cookie_records=extracted_records)
    return cookies, status
