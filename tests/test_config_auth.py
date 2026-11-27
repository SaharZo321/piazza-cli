"""Tests for config storage, auth helpers, and formatting/target parsing."""

from __future__ import annotations

import os
import stat
import sys
import time
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from piazza_cli import auth
from piazza_cli.config import (
    AuthError,
    clear_session,
    load_config,
    normalize_base_url,
    remove_alias,
    save_session,
    set_alias,
)
from piazza_cli.formatting import (
    html_to_text,
    make_class_alias,
    parse_post_target,
    text_to_piazza_html,
)
from tests.conftest import SAMPLE_STATUS


def test_config_save_permissions_and_aliases(isolated_config: Path) -> None:
    saved = save_session(
        {"session_id": "secret-cookie"},
        email="student@example.edu",
        user_id="uid_me",
        name="Ada Student",
    )
    assert saved == isolated_config
    assert saved.exists()
    if os.name != "nt":
        mode = stat.S_IMODE(saved.stat().st_mode)
        assert mode == 0o600

    set_alias("algo", "net_cs101")
    cfg = load_config()
    assert cfg.cookies == {"session_id": "secret-cookie"}
    assert cfg.aliases == {"algo": "net_cs101"}

    clear_session()
    cfg2 = load_config()
    assert cfg2.cookies == {}
    assert cfg2.aliases == {"algo": "net_cs101"}

    remove_alias("algo")
    assert load_config().aliases == {}
    with pytest.raises(ValueError, match="does not exist"):
        remove_alias("algo")
    with pytest.raises(ValueError):
        set_alias("bad/alias", "net_cs101")


def test_env_overrides_isolate_origin_and_session(logged_in_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Different PIAZZA_BASE_URL origin must not inherit saved cookies
    monkeypatch.setenv("PIAZZA_BASE_URL", "https://staging.piazza.com")
    cfg = load_config()
    assert cfg.base_url == "https://staging.piazza.com"
    assert cfg.cookies == {}
    assert cfg.email is None

    # PIAZZA_SESSION_ID replaces disk cookies and clears stale disk identity
    monkeypatch.delenv("PIAZZA_BASE_URL")
    monkeypatch.setenv("PIAZZA_SESSION_ID", "env-sid-999")
    cfg2 = load_config()
    assert cfg2.cookies == {"session_id": "env-sid-999"}
    assert cfg2.email is None
    assert cfg2.user_id is None


def test_normalize_base_url_validation() -> None:
    assert normalize_base_url("https://piazza.com/") == "https://piazza.com"
    assert normalize_base_url("https://[::1]:8443/") == "https://[::1]:8443"
    for bad in (
        "http://piazza.com",
        "https://user:pass@piazza.com",
        "https://piazza.com/extra",
        "https://piazza.com?x=1",
        "https://piazza.com?",
        "https://piazza.com#frag",
        "https://piazza.com#",
        "https://piazza.com;param=1",
        "https://[broken",
        "https://bad host.com",
    ):
        with pytest.raises(AuthError):
            normalize_base_url(bad)


def test_corrupt_config_recovery(isolated_config: Path) -> None:
    isolated_config.parent.mkdir(parents=True, exist_ok=True)
    isolated_config.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(AuthError):
        load_config()
    # save_session and clear_session must recover cleanly instead of locking out the user
    save_session({"session_id": "fresh"}, email="a@b.edu")
    assert load_config().cookies == {"session_id": "fresh"}
    isolated_config.write_text('{"cookies": "not-a-dict"}', encoding="utf-8")
    with pytest.raises(AuthError):
        load_config()
    isolated_config.write_text('{"base_url": "https://[broken"}', encoding="utf-8")
    with pytest.raises(AuthError):
        load_config()
    isolated_config.write_bytes(b"\xff\xfeinvalid-utf8")
    with pytest.raises(AuthError):
        load_config()
    clear_session()
    assert load_config().cookies == {}


def test_parse_cookie_input_variants() -> None:
    assert auth.parse_cookie_input("abc123") == {"session_id": "abc123"}
    assert auth.parse_cookie_input("YWJjZA==") == {"session_id": "YWJjZA=="}
    assert auth.parse_cookie_input("session_id=YWJjZA==") == {"session_id": "YWJjZA=="}
    assert auth.parse_cookie_input('session_id="abc123"; Path=/; HttpOnly') == {"session_id": "abc123"}
    assert auth.parse_cookie_input("Cookie: piazza_session=foo; session_id=bar99; _ga=tracking") == {
        "piazza_session": "foo",
        "session_id": "bar99",
    }
    with pytest.raises(AuthError):
        auth.parse_cookie_input("")
    with pytest.raises(AuthError):
        auth.parse_cookie_input("session_id=")
    with pytest.raises(AuthError):
        auth.parse_cookie_input("other_cookie=123")


@respx.mock
def test_verify_cookies_rejects_empty_identity() -> None:
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(200, json={"result": {"networks": []}, "error": None})
    )
    with pytest.raises(AuthError, match="no authenticated user identity"):
        auth.verify_cookies({"session_id": "stale"})


@respx.mock
def test_login_with_credentials_success_and_origin_guards() -> None:
    respx.get("https://piazza.com/main/csrf_token").mock(
        return_value=httpx.Response(200, text='CSRF_TOKEN="tok_xyz";')
    )
    respx.post("https://piazza.com/class").mock(
        return_value=httpx.Response(
            200,
            text="<html>Welcome</html>",
            headers=[
                ("Set-Cookie", "session_id=live_sid_1; Path=/; HttpOnly"),
                ("Set-Cookie", "_ga=tracker; Path=/"),
            ],
        )
    )
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
    )

    cookies, status, final_origin = auth.login_with_credentials("student@example.edu", "secret-pw-999")
    assert cookies == {"session_id": "live_sid_1"}
    assert status["id"] == "uid_me"
    assert final_origin == "https://piazza.com"

    # Cross-host redirect to www.piazza.com verifies and returns the final origin
    respx.post("https://piazza.com/class").mock(
        return_value=httpx.Response(302, headers={"Location": "https://www.piazza.com/class"})
    )
    respx.get("https://www.piazza.com/class").mock(
        return_value=httpx.Response(
            200,
            text="<html>Welcome</html>",
            headers={"Set-Cookie": "session_id=www_sid_1; Path=/"},
        )
    )
    respx.post("https://www.piazza.com/logic/api").mock(
        return_value=httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
    )
    www_cookies, _, www_origin = auth.login_with_credentials("student@example.edu", "secret-pw-999")
    assert www_cookies == {"session_id": "www_sid_1"}
    assert www_origin == "https://www.piazza.com"

    # Round-trip redirect piazza.com -> www.piazza.com -> piazza.com withholds apex host-only cookie
    # from www.piazza.com but retains it on the return hop to piazza.com
    www_hop_cookies: list[str] = []
    apex_return_cookies: list[str] = []
    respx.post("https://piazza.com/class").mock(
        return_value=httpx.Response(
            302,
            headers={
                "Location": "https://www.piazza.com/hop",
                "Set-Cookie": "session_id=apex_host_only; Path=/",
            },
        )
    )
    respx.get("https://www.piazza.com/hop").mock(
        side_effect=lambda req: (
            www_hop_cookies.append(req.headers.get("Cookie") or ""),
            httpx.Response(302, headers={"Location": "https://piazza.com/done"}),
        )[1]
    )
    respx.get("https://piazza.com/done").mock(
        side_effect=lambda req: (
            apex_return_cookies.append(req.headers.get("Cookie") or ""),
            httpx.Response(200, text="<html>Done</html>"),
        )[1]
    )
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
    )
    rt_cookies, _, rt_origin = auth.login_with_credentials("student@example.edu", "secret-pw-999")
    assert "apex_host_only" not in www_hop_cookies[0]
    assert "session_id=apex_host_only" in apex_return_cookies[0]
    assert rt_cookies == {"session_id": "apex_host_only"}
    assert rt_origin == "https://piazza.com"

    # Untrusted base URL refused before any network request
    with pytest.raises(AuthError, match="only allowed for"):
        auth.login_with_credentials("student@example.edu", "secret-pw-999", base_url="https://evil.example.com")


@respx.mock
def test_login_with_credentials_blocks_off_origin_redirect_and_redacts_errors() -> None:
    respx.get("https://piazza.com/main/csrf_token").mock(
        return_value=httpx.Response(200, text='CSRF_TOKEN="tok_xyz";')
    )
    respx.post("https://piazza.com/class").mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example.com/steal?token=leak"})
    )
    with pytest.raises(AuthError) as exc_info:
        auth.login_with_credentials("student@example.edu", "super-secret-pw")
    assert "super-secret-pw" not in str(exc_info.value)
    assert "leak" not in str(exc_info.value)

    respx.post("https://piazza.com/class").mock(
        return_value=httpx.Response(200, text='<script>var ERROR_MSG = "Invalid email or password";</script>')
    )
    with pytest.raises(AuthError, match="rejected the email or password"):
        auth.login_with_credentials("student@example.edu", "wrong")


@respx.mock
def test_import_browser_cookies_filters_domain_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    jar = CookieJar()
    future = int(time.time()) + 3600
    past = int(time.time()) - 3600
    jar.set_cookie(Cookie(0, "session_id", "wrong_host_sid", None, False, "notpiazza.com", True, True, "/", True, True, future, False, None, None, {}))
    jar.set_cookie(Cookie(0, "session_id", "expired_sid", None, False, ".piazza.com", True, True, "/", True, True, past, False, None, None, {}))
    # expires == 0 represents a valid non-persistent session cookie in many browsers
    jar.set_cookie(Cookie(0, "session_id", "good_sid", None, False, ".piazza.com", True, True, "/", True, True, 0, False, None, None, {}))
    jar.set_cookie(Cookie(0, "_ga", "tracker", None, False, ".piazza.com", True, True, "/", True, True, future, False, None, None, {}))

    fake_mod = SimpleNamespace(chrome=lambda domain_name=None: jar)
    monkeypatch.setitem(sys.modules, "browser_cookie3", fake_mod)
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
    )

    cookies, status = auth.import_browser_cookies("chrome")
    assert cookies == {"session_id": "good_sid"}
    assert status["id"] == "uid_me"


def test_formatting_and_target_parsing() -> None:
    assert html_to_text('<p>See <a href="https://example.com/syl.pdf">Syllabus</a><br/>Line 2</p>') == (
        "See Syllabus (https://example.com/syl.pdf)\nLine 2"
    )
    # Entities inside link text (e.g. C++ generics) must not be stripped or double-unescaped
    assert html_to_text('<a href="https://cpp.ref">use &lt;vector&gt; &amp;lt; here</a>') == (
        "use <vector> &lt; here (https://cpp.ref)"
    )
    assert text_to_piazza_html("Line 1\nLine 2\n\nPara 2") == "<p>Line 1<br/>Line 2</p><p>Para 2</p>"
    # Plain text starting with <p> must be escaped unless raw_html=True
    assert text_to_piazza_html("<p>Literal tag</p>") == "<p>&lt;p&gt;Literal tag&lt;/p&gt;</p>"
    assert text_to_piazza_html("<p>Raw HTML</p>", raw_html=True) == "<p>Raw HTML</p>"
    assert make_class_alias("CS 101", "Intro", "nid1") == "cs101"

    t1 = parse_post_target("https://piazza.com/class/net_cs101/post/42")
    assert t1.class_ref == "net_cs101" and t1.cid == "42" and t1.is_nid is True

    t_classic = parse_post_target("https://piazza.com/class/net_cs101?cid=42")
    assert t_classic.class_ref == "net_cs101" and t_classic.cid == "42" and t_classic.is_nid is True

    t2 = parse_post_target("cs101/42")
    assert t2.class_ref == "cs101" and t2.cid == "42" and t2.is_nid is False

    t3 = parse_post_target("@42", class_override="cs101")
    assert t3.class_ref == "cs101" and t3.cid == "42" and t3.is_nid is False

    with pytest.raises(ValueError):
        parse_post_target("42")
    with pytest.raises(ValueError):
        parse_post_target("@", class_override="cs101")
    with pytest.raises(ValueError):
        parse_post_target("cs101/42", class_override="math202")
    with pytest.raises(ValueError) as bad_url:
        parse_post_target("https://piazza.com/class/net_cs101?session_id=secret123")
    assert "secret123" not in str(bad_url.value)
