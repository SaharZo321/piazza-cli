"""Tests for PiazzaClient, courses, feed/search/thread reading, and write payloads."""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest
import respx

from piazza_cli import courses, posts
from piazza_cli.client import PiazzaClient, PiazzaError
from piazza_cli.config import AuthError, set_alias
from tests.conftest import SAMPLE_FEED, SAMPLE_POST, SAMPLE_STATUS, SAMPLE_USERS


def _rpc_router(handler):
    def _callback(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        params = body.get("params") or {}
        return handler(method, params, request)

    return _callback


@respx.mock
def test_courses_alias_roundtrip_even_when_inactive_first_and_url_nid_bypass(logged_in_config) -> None:
    reversed_status = copy.deepcopy(SAMPLE_STATUS)
    reversed_status["networks"] = list(reversed(reversed_status["networks"]))

    def handle(method: str, params: dict[str, Any], request: httpx.Request) -> httpx.Response:
        assert request.headers.get("CSRF-Token") == "test-session-123"
        if method == "user.status":
            return httpx.Response(200, json={"result": reversed_status, "error": None})
        if method == "network.get_users":
            return httpx.Response(
                200,
                json={"result": [u for u in SAMPLE_USERS if u["id"] in params["ids"]], "error": None},
            )
        raise AssertionError(f"Unexpected method {method}")

    respx.post("https://piazza.com/logic/api").mock(side_effect=_rpc_router(handle))

    all_classes = courses.list_classes(include_inactive=True)
    by_id = {c["id"]: c for c in all_classes}
    # Active CS 101 must always get the bare alias `cs101` even when inactive comes first
    assert by_id["net_cs101"]["alias"] == "cs101"
    assert by_id["net_old"]["alias"] == "cs101-spring2025"

    # Every displayed alias round-trips to its exact own class
    for cls in all_classes:
        resolved, _ = courses.resolve_class(cls["alias"])
        assert resolved["id"] == cls["id"]

    # Exact network ID always beats a colliding saved custom alias (both bare and URL)
    set_alias("net_cs101", "net_math202")
    bare_resolved, _ = courses.resolve_class("net_cs101")
    assert bare_resolved["id"] == "net_cs101"
    url_resolved, _ = courses.resolve_class("net_cs101", exact_nid_only=True)
    assert url_resolved["id"] == "net_cs101"
    # Conflicting saved alias is excluded from displayed aliases
    displayed = courses.list_classes()
    assert all(c["alias"] != "net_cs101" for c in displayed if c["id"] == "net_math202")

    # Generated alias must never collide with another class's network ID
    collision_status = copy.deepcopy(SAMPLE_STATUS)
    collision_status["networks"].append(
        {"id": "cs101", "course_number": "OTHER 1", "name": "Other", "term": "Fall 2026", "status": "active", "folders": []}
    )
    summarized = courses.summarize_networks(collision_status, include_inactive=True)
    by_nid = {c["id"]: c for c in summarized}
    assert by_nid["net_cs101"]["alias"] != "cs101"
    for cls in summarized:
        res, _ = courses.resolve_class(cls["alias"], status=collision_status)
        assert res["id"] == cls["id"]

    info = courses.get_class_info("cs101")
    assert "Week 1: Python" in info["syllabus"]
    assert "Room 204" in info["office_hours"]
    assert info["staff"][0]["name"] == "Prof. Turing"


@respx.mock
def test_feed_filters_all_classes_tolerance_and_keep_unread(logged_in_config) -> None:
    called: list[tuple[str, dict[str, Any]]] = []
    fail_mark_unread = False

    def handle(method: str, params: dict[str, Any], _req: httpx.Request) -> httpx.Response:
        called.append((method, params))
        if method == "user.status":
            return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
        if method == "network.get_my_feed":
            return httpx.Response(200, json={"result": SAMPLE_FEED, "error": None})
        if method == "network.filter_feed":
            if params.get("nid") == "net_math202":
                return httpx.Response(200, json={"result": None, "error": "Class archived"})
            return httpx.Response(200, json={"result": {"feed": [SAMPLE_FEED["feed"][0]]}, "error": None})
        if method == "network.search":
            return httpx.Response(200, json={"result": [SAMPLE_FEED["feed"][0]], "error": None})
        if method == "content.get":
            return httpx.Response(200, json={"result": SAMPLE_POST, "error": None})
        if method == "content.mark_unread":
            if fail_mark_unread:
                return httpx.Response(200, json={"result": None, "error": "Cannot mark unread"})
            return httpx.Response(200, json={"result": "OK", "error": None})
        if method == "network.get_users":
            return httpx.Response(200, json={"result": SAMPLE_USERS, "error": None})
        raise AssertionError(f"Unexpected method {method}")

    respx.post("https://piazza.com/logic/api").mock(side_effect=_rpc_router(handle))

    # instructors filter sends instructor_posts=1
    posts.get_feed("cs101", feed_filter="instructors")
    assert any(m == "network.filter_feed" and p.get("instructor_posts") == 1 for m, p in called)

    # All-classes unread tolerates one failing class instead of aborting
    unread = posts.get_unread_or_unanswered("unread")
    assert len(unread) == 1
    assert unread[0]["class_id"] == "net_cs101"

    with pytest.raises(ValueError, match="--limit"):
        posts.get_unread_or_unanswered("unread", limit=0)

    # keep_unread restores unread state and surfaces failure if mark_unread fails
    thread = posts.get_post("https://piazza.com/class/net_cs101?cid=42", keep_unread=True)
    assert thread["kept_unread"] is True
    assert thread["student_answer"]["author"] == "Anonymous"

    fail_mark_unread = True
    thread_warn = posts.get_post("cs101/42", keep_unread=True)
    assert thread_warn["kept_unread"] is False
    assert "Cannot mark unread" in thread_warn["keep_unread_error"]


@respx.mock
def test_write_payloads_and_validations(logged_in_config) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    post_fixture = copy.deepcopy(SAMPLE_POST)
    post_fixture["status"] = "private"
    post_fixture["config"] = {"feed_groups": "instr_net_cs101,uid_me"}
    post_fixture["history"][0]["anon"] = "stud"

    def handle(method: str, params: dict[str, Any], _req: httpx.Request) -> httpx.Response:
        captured.append((method, params))
        if method == "user.status":
            return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
        if method == "content.get":
            if params.get("cid") == "41":
                note = copy.deepcopy(SAMPLE_POST)
                note["type"] = "note"
                note["nr"] = 41
                return httpx.Response(200, json={"result": note, "error": None})
            return httpx.Response(200, json={"result": post_fixture, "error": None})
        if method in ("content.create", "content.answer", "content.update", "content.delete"):
            return httpx.Response(200, json={"result": {"id": "new_id_1", "nr": 99}, "error": None})
        raise AssertionError(f"Unexpected method {method}")

    respx.post("https://piazza.com/logic/api").mock(side_effect=_rpc_router(handle))

    # Unknown folder rejected
    with pytest.raises(ValueError, match="Unknown folder"):
        posts.prepare_create_post("cs101", post_type="question", subject="Hi", body="Body", folders=["nope"])

    # Private question sets status=private and feed_groups
    prep_new = posts.prepare_create_post(
        "cs101",
        post_type="question",
        subject="Private Q",
        body="Need help",
        folders=["logistics"],
        private=True,
        anonymous="classmates",
    )
    assert prep_new["params"]["status"] == "private"
    assert prep_new["params"]["config"]["feed_groups"] == "instr_net_cs101,uid_me"
    assert prep_new["params"]["anonymous"] == "stud"
    posts.execute_create_post(prep_new)

    # Answer validations: cannot answer a note, student cannot use --instructor, cannot use --anonymous everyone
    with pytest.raises(ValueError, match="not a question"):
        posts.prepare_answer("cs101/41", body="Ans")
    with pytest.raises(ValueError, match="role is student"):
        posts.prepare_answer("cs101/42", body="Ans", instructor=True)
    with pytest.raises(ValueError, match="not supported"):
        posts.prepare_answer("cs101/42", body="Ans", anonymous="everyone")

    # Updating existing student answer uses content.answer with parent question cid & revision=history_size+1
    prep_ans = posts.prepare_answer("cs101/42", body="Updated student answer")
    assert prep_ans["rpc_method"] == "content.answer"
    assert prep_ans["params"]["cid"] == "post_42_id"
    assert prep_ans["params"]["revision"] == 2
    assert prep_ans["is_update"] is True
    posts.execute_answer(prep_ans)

    # Reject --instructor with --anonymous classmates
    with pytest.raises(ValueError, match="Instructor answers cannot be anonymous"):
        posts.prepare_answer("math202/42", body="Ans", instructor=True, anonymous="classmates")

    # Main post edit preserves status, anonymous, and safe config keys only
    post_fixture["config"]["extra_internal"] = "drop_me"
    prep_edit_main = posts.prepare_edit("cs101/42", body="Edited main body")
    assert prep_edit_main["params"]["status"] == "private"
    assert prep_edit_main["params"]["anonymous"] == "stud"
    assert prep_edit_main["params"]["config"] == {"feed_groups": "instr_net_cs101,uid_me"}
    posts.execute_edit(prep_edit_main)

    # Edit an answer item via --item routes to content.answer; followup item uses content.update
    prep_edit_ans = posts.prepare_edit("cs101/42", item_id="ans_s_1", body="Revised student answer")
    assert prep_edit_ans["rpc_method"] == "content.answer"
    assert prep_edit_ans["params"]["cid"] == "post_42_id"
    assert prep_edit_ans["params"]["revision"] == 2
    posts.execute_edit(prep_edit_ans)

    prep_edit_fu = posts.prepare_edit("cs101/42", item_id="fu_1", body="Revised followup")
    assert prep_edit_fu["rpc_method"] == "content.update"
    assert prep_edit_fu["params"] == {"cid": "fu_1", "subject": "<p>Revised followup</p>"}
    posts.execute_edit(prep_edit_fu)

    # Edit / delete --item validation rejects empty or unrelated IDs
    with pytest.raises(ValueError, match="cannot be empty"):
        posts.prepare_edit("cs101/42", item_id="   ", body="x")
    with pytest.raises(ValueError, match="not found in post"):
        posts.prepare_edit("cs101/42", item_id="OTHER_POST_ID", body="x")
    with pytest.raises(ValueError, match="cannot be empty"):
        posts.prepare_delete("cs101/42", item_id="")
    with pytest.raises(ValueError, match="not found in post"):
        posts.prepare_delete("cs101/42", item_id="OTHER_POST_ID")

    # Valid child item delete includes preview
    prep_del = posts.prepare_delete("cs101/42", item_id="fu_1")
    assert prep_del["item_type"] == "followup"
    assert "space complexity" in prep_del["item_preview"]
    posts.execute_delete(prep_del)


@respx.mock
def test_client_http_3xx_auth_5xx_fresh_nonce_and_session_rotation(logged_in_config) -> None:
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(302, headers={"Location": "https://piazza.com/class"})
    )
    with PiazzaClient({"session_id": "expired"}) as c:
        with pytest.raises(AuthError):
            c.user_status()

    respx.post("https://piazza.com/logic/api").mock(return_value=httpx.Response(500, text="Internal error"))
    with PiazzaClient({"session_id": "ok"}) as c:
        with pytest.raises(PiazzaError, match="HTTP 500"):
            c.get_post("net_cs101", 9999)

    # Fresh aid nonce per RPC + session_id rotation updates CSRF-Token cleanly without duplicate cookies
    seen_aids: list[str] = []
    seen_csrf: list[str] = []
    seen_cookie_headers: list[str] = []

    def rotate_handler(request: httpx.Request) -> httpx.Response:
        seen_aids.append(request.url.params.get("aid") or "")
        seen_csrf.append(request.headers.get("CSRF-Token") or "")
        seen_cookie_headers.append(request.headers.get("Cookie") or "")
        if len(seen_aids) == 1:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None, "aid": "echoed_aid_1"},
                headers={"Set-Cookie": "session_id=rotated_sid_2; Domain=piazza.com; Path=/"},
            )
        return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

    respx.post("https://piazza.com/logic/api").mock(side_effect=rotate_handler)
    with PiazzaClient({"session_id": "initial_sid_1"}) as c:
        c.user_status()
        c.user_status()
    assert seen_aids[0] != "echoed_aid_1"
    assert seen_aids[1] != "echoed_aid_1"
    assert seen_csrf == ["initial_sid_1", "rotated_sid_2"]
    assert seen_cookie_headers[1].count("session_id=") == 1

    # Path-scoped /class Set-Cookie must NOT wipe root-scoped session_id for /logic/api
    seen_csrf_scoped: list[str] = []
    seen_cookies_scoped: list[str] = []

    def scoped_handler(request: httpx.Request) -> httpx.Response:
        seen_csrf_scoped.append(request.headers.get("CSRF-Token") or "")
        seen_cookies_scoped.append(request.headers.get("Cookie") or "")
        if len(seen_csrf_scoped) == 1:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers={"Set-Cookie": "session_id=class_only_sid; Path=/class"},
            )
        return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

    respx.post("https://piazza.com/logic/api").mock(side_effect=scoped_handler)
    with PiazzaClient({"session_id": "root_sid"}) as c:
        c.user_status()
        c.user_status()
    assert seen_csrf_scoped == ["root_sid", "root_sid"]
    assert "session_id=root_sid" in seen_cookies_scoped[1]

    # Sibling Set-Cookie headers for session_id in the same response must NOT delete each other
    seen_after_sibling: list[str] = []

    def sibling_handler(request: httpx.Request) -> httpx.Response:
        seen_after_sibling.append(request.headers.get("Cookie") or "")
        if len(seen_after_sibling) == 1:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers=[
                    ("Set-Cookie", "session_id=NEW_SID; Domain=.piazza.com; Path=/"),
                    ("Set-Cookie", "session_id=NEW_SID; Path=/"),
                ],
            )
        return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

    respx.post("https://piazza.com/logic/api").mock(side_effect=sibling_handler)
    with PiazzaClient({"session_id": "old_sid"}) as c:
        c.user_status()
        c.user_status()
    assert "session_id=NEW_SID" in seen_after_sibling[1]
    assert "old_sid" not in seen_after_sibling[1]
    assert seen_after_sibling[1].count("session_id=") == 1

    # Set then delete at the same path in one response honors header order (deleted)
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers=[
                ("Set-Cookie", "session_id=temp_sid; Path=/"),
                ("Set-Cookie", "session_id=; Path=/; Max-Age=0"),
            ],
        )
    )
    with PiazzaClient({"session_id": "init_sid"}) as c:
        c.user_status()
        assert "session_id" not in c.cookies
        assert c._current_session_id("/logic/api") is None

    # Rotation on localhost, IPv6, IPv4-mapped IPv6, and single-label hosts sends 1 cookie on wire
    for origin in ("https://localhost", "https://[::1]:8443", "https://[::ffff:127.0.0.1]:8443", "https://piazza"):
        rot_cookies: list[str] = []

        def _rot_handler(request: httpx.Request, seen=rot_cookies) -> httpx.Response:
            seen.append(request.headers.get("Cookie") or "")
            if len(seen) == 1:
                return httpx.Response(
                    200,
                    json={"result": SAMPLE_STATUS, "error": None},
                    headers={"Set-Cookie": "session_id=origin_new; Path=/"},
                )
            return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

        respx.post(f"{origin}/logic/api").mock(side_effect=_rot_handler)
        with PiazzaClient({"session_id": "origin_old"}, base_url=origin) as c:
            c.user_status()
            c.user_status()
        assert rot_cookies[1].count("session_id=") == 1, f"{origin}: {rot_cookies[1]!r}"
        assert "session_id=origin_new" in rot_cookies[1]

        # Set then delete on the same origin clears the cookie cleanly
        respx.post(f"{origin}/logic/api").mock(
            return_value=httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers=[
                    ("Set-Cookie", "session_id=temp_v; Path=/"),
                    ("Set-Cookie", "session_id=; Path=/; Max-Age=0"),
                ],
            )
        )
        with PiazzaClient({"session_id": "origin_old"}, base_url=origin) as c:
            c.user_status()
            assert "session_id" not in c.cookies
            assert c._current_session_id("/logic/api") is None

    # Max-Age takes precedence over conflicting Expires in both directions
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=alive_ma; Path=/; Max-Age=600; Expires=Thu, 01 Jan 1970 00:00:00 GMT"},
        )
    )
    with PiazzaClient({"session_id": "init"}) as c:
        c.user_status()
        assert c.cookies.get("session_id") == "alive_ma"

    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=dead_ma; Path=/; Max-Age=0; Expires=Wed, 01 Jan 2099 00:00:00 GMT"},
        )
    )
    with PiazzaClient({"session_id": "init"}) as c:
        c.user_status()
        assert "session_id" not in c.cookies

    # Cross-command persistence preserves cookie path scope and expiry (so /logic cookie is NOT sent to /main/api)
    from piazza_cli import config as cfg_mod

    cfg_mod.save_session({"session_id": "root_persist"}, email="a@b.edu")
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=logic_only_60; Path=/logic; Max-Age=60"},
        )
    )
    with PiazzaClient.from_config() as c:
        c.user_status()

    main_cookies: list[str] = []
    logic_cookies: list[str] = []
    respx.post("https://piazza.com/main/api").mock(
        side_effect=lambda req: (
            main_cookies.append(req.headers.get("Cookie") or ""),
            httpx.Response(200, json={"result": {}, "error": None}),
        )[1]
    )
    respx.post("https://piazza.com/logic/api").mock(
        side_effect=lambda req: (
            logic_cookies.append(req.headers.get("Cookie") or ""),
            httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None}),
        )[1]
    )
    with PiazzaClient.from_config() as c2:
        c2.rpc("network.get_stats", api_type="main")
        c2.user_status()
    assert "session_id=root_persist" in main_cookies[0]
    assert "logic_only_60" not in main_cookies[0]
    assert "session_id=logic_only_60" in logic_cookies[0]

    # Expired cookie_records must NOT be resurrected from flat cookies
    expired_rec = [{"name": "session_id", "value": "old_logic", "domain": "", "path": "/logic", "expires": 1}]
    with PiazzaClient({"session_id": "old_logic"}, cookie_records=expired_rec) as c_exp:
        assert "session_id" not in c_exp.cookies
        assert c_exp._current_session_id("/main/api") is None

    # /main-only session works on /main/api even when flat cookies for /logic/api is empty
    main_only_rec = [{"name": "session_id", "value": "main_sid", "domain": "", "path": "/main", "expires": None}]
    with PiazzaClient({}, cookie_records=main_only_rec) as c_main:
        c_main.rpc("network.get_stats", api_type="main")
    assert "session_id=main_sid" in main_cookies[-1]

    # Host-only cookie stays host-only on reload (domain == "") and invalid `Path=bad path` leaves no extra record
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=clean_host; Path=bad path; Max-Age=+60"},
        )
    )
    with PiazzaClient({"session_id": "init"}) as c_bad:
        c_bad.user_status()
        recs = c_bad.export_auth_cookie_records()
        assert all(r["path"].startswith("/") for r in recs)
        logic_recs = [r for r in recs if r["path"] == "/logic"]
        assert len(logic_recs) == 1 and logic_recs[0]["domain"] == "" and logic_recs[0]["expires"] is None

    # Stored expires=0 sentinel normalizes to None so Cookie and CSRF-Token agree; negative expires is expired
    zero_exp_cookies: list[str] = []
    respx.post("https://piazza.com/logic/api").mock(
        side_effect=lambda req: (
            zero_exp_cookies.append(req.headers.get("Cookie") or ""),
            httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None}),
        )[1]
    )
    zero_rec = [{"name": "session_id", "value": "zero_sid", "domain": "", "path": "/", "expires": 0}]
    with PiazzaClient({"session_id": "zero_sid"}, cookie_records=zero_rec) as c_zero:
        c_zero.user_status()
    assert "session_id=zero_sid" in zero_exp_cookies[0]

    neg_rec = [{"name": "session_id", "value": "neg_sid", "domain": "", "path": "/", "expires": -1}]
    with PiazzaClient({"session_id": "neg_sid"}, cookie_records=neg_rec) as c_neg:
        assert "session_id" not in c_neg.cookies
        assert c_neg._current_session_id("/logic/api") is None

    # Same-path parent-domain + host-only session cookies: first Cookie pair and CSRF-Token MUST match
    pair_headers: list[tuple[str, str]] = []
    respx.post("https://www.piazza.com/logic/api").mock(
        side_effect=lambda req: (
            pair_headers.append((req.headers.get("Cookie") or "", req.headers.get("CSRF-Token") or "")),
            httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None}),
        )[1]
    )
    dual_recs = [
        {"name": "session_id", "value": "parent_sid", "domain": ".piazza.com", "path": "/", "expires": None},
        {"name": "session_id", "value": "host_sid", "domain": "", "path": "/", "expires": None},
        {"name": "session_id", "value": "evil_sid", "domain": ".evil.com", "path": "/", "expires": None},
    ]
    with PiazzaClient({}, base_url="https://www.piazza.com", cookie_records=dual_recs) as c_dual:
        c_dual.user_status()
    cookie_hdr, csrf_hdr = pair_headers[0]
    first_sid = cookie_hdr.split(";", 1)[0].strip()
    assert first_sid == f"session_id={csrf_hdr}"
    assert csrf_hdr == "host_sid"
    assert "evil_sid" not in cookie_hdr

    # Localhost/IPv6 client must reject foreign-domain cookie_records AND response Set-Cookie headers
    local_foreign_headers: list[tuple[str, str]] = []
    local_responses = [
        httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=evil_logic; Domain=.localhost.local; Path=/logic"},
        ),
        httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None}),
    ]
    respx.post("https://localhost/logic/api").mock(
        side_effect=lambda req: (
            local_foreign_headers.append((req.headers.get("Cookie") or "", req.headers.get("CSRF-Token") or "")),
            local_responses.pop(0),
        )[1]
    )
    foreign_rec = [
        {"name": "session_id", "value": "foreign_sid", "domain": ".example.test", "path": "/", "expires": None},
        {"name": "session_id", "value": "local_dot_sid", "domain": ".localhost.local", "path": "/", "expires": None},
        {"name": "session_id", "value": "local_ok", "domain": "", "path": "/", "expires": None},
    ]
    with PiazzaClient({}, base_url="https://localhost", cookie_records=foreign_rec) as c_loc:
        c_loc.user_status()
        c_loc.user_status()
        exported_vals = [r["value"] for r in c_loc.export_auth_cookie_records()]
    assert "local_ok" in local_foreign_headers[0][0]
    assert "foreign_sid" not in local_foreign_headers[0][0]
    assert "local_dot_sid" not in local_foreign_headers[0][0]
    assert local_foreign_headers[1][1] == "local_ok"
    assert "evil_logic" not in local_foreign_headers[1][0]
    assert exported_vals == ["local_ok"]

    # RPC response missing 'result' key must raise PiazzaError; explicit null result is still allowed
    respx.post("https://piazza.com/logic/api").mock(
        side_effect=[
            httpx.Response(200, json={}),
            httpx.Response(200, json={"result": None, "error": None}),
        ]
    )
    with PiazzaClient({"session_id": "sid_res"}) as c_res:
        with pytest.raises(PiazzaError, match="missing 'result'"):
            c_res.rpc("content.delete", {"cid": "cid_1", "nid": "net_cs101"})
        assert c_res.rpc("content.delete", {"cid": "cid_1", "nid": "net_cs101"}) is None

    # Cookie that expires in the jar between calls is skipped for CSRF-Token (falls back to root)
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=short_lived; Path=/logic; Max-Age=60"},
        )
    )
    with PiazzaClient({"session_id": "root_live"}) as c:
        c.user_status()
        assert c._current_session_id("/logic/api") == "short_lived"
        # Simulate time passing so /logic cookie is now expired in the jar
        for cookie in c._client.cookies.jar:
            if cookie.path == "/logic":
                cookie.expires = 1
        assert c._current_session_id("/logic/api") == "root_live"

    # More specific /logic cookie beats older root parent cookie for CSRF-Token
    csrf_logic: list[str] = []

    def logic_path_handler(request: httpx.Request) -> httpx.Response:
        csrf_logic.append(request.headers.get("CSRF-Token") or "")
        if len(csrf_logic) == 1:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers=[
                    ("Set-Cookie", "session_id=parent_root; Domain=.piazza.com; Path=/"),
                    ("Set-Cookie", "session_id=host_root; Path=/"),
                ],
            )
        if len(csrf_logic) == 2:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers={"Set-Cookie": "session_id=logic_newest; Path=/logic"},
            )
        return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

    respx.post("https://piazza.com/logic/api").mock(side_effect=logic_path_handler)
    with PiazzaClient({"session_id": "init"}) as c:
        c.user_status()
        c.user_status()
        c.user_status()
    assert csrf_logic[2] == "logic_newest"

    # RFC 6265: a cookie scoped to /logic/api/ must NOT match /logic/api
    assert PiazzaClient._cookie_path_matches("/logic/api/", "/logic/api") is False
    assert PiazzaClient._cookie_path_matches("/logic/api/", "/logic/api/sub") is True
    assert PiazzaClient._cookie_path_matches("/logic", "/logic/api") is True

    # IPv6 (including IPv4-mapped) and localhost origins must attach both Cookie and CSRF-Token headers
    for local_origin in ("https://[::1]:8443", "https://[::ffff:127.0.0.1]:8443", "https://localhost"):
        seen_local_cookie: list[str] = []
        seen_local_csrf: list[str] = []

        def local_handler(request: httpx.Request) -> httpx.Response:
            seen_local_cookie.append(request.headers.get("Cookie") or "")
            seen_local_csrf.append(request.headers.get("CSRF-Token") or "")
            return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

        respx.post(f"{local_origin}/logic/api").mock(side_effect=local_handler)
        with PiazzaClient({"session_id": "local_sid"}, base_url=local_origin) as c:
            c.user_status()
        assert "session_id=local_sid" in seen_local_cookie[0]
        assert seen_local_csrf[0] == "local_sid"

    # Server cookie expiration reconciles self.cookies and stops sending stale CSRF-Token
    csrf_after_expire: list[str] = []

    def expire_handler(request: httpx.Request) -> httpx.Response:
        csrf_after_expire.append(request.headers.get("CSRF-Token") or "")
        if len(csrf_after_expire) == 1:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers={"Set-Cookie": "session_id=; Domain=piazza.com; Path=/; Max-Age=0"},
            )
        return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

    respx.post("https://piazza.com/logic/api").mock(side_effect=expire_handler)
    with PiazzaClient({"session_id": "expiring_sid"}) as c:
        c.user_status()
        assert "session_id" not in c.cookies
        assert c._current_session_id("/logic/api") is None

    # Max-Age=0 without Path on /logic/api defaults to /logic and must NOT remove root (/) session_id
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=; Max-Age=0"},
        )
    )
    with PiazzaClient({"session_id": "root_keep_sid"}) as c:
        c.user_status()
        assert c.cookies.get("session_id") == "root_keep_sid"

    # Expiring root (/) cookie must NOT erase a live /logic cookie, and unrelated domain deletion is ignored
    step_del = {"n": 0}

    def exact_delete_handler(request: httpx.Request) -> httpx.Response:
        step_del["n"] += 1
        if step_del["n"] == 1:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers={"Set-Cookie": "session_id=logic_live; Path=/logic"},
            )
        return httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers=[
                ("Set-Cookie", "session_id=; Path=/; Max-Age=0"),
                ("Set-Cookie", "session_id=; Domain=evil.example; Path=/logic; Max-Age=0"),
            ],
        )

    respx.post("https://piazza.com/logic/api").mock(side_effect=exact_delete_handler)
    with PiazzaClient({"session_id": "root_sid"}) as c:
        c.user_status()
        c.user_status()
        assert c.cookies.get("session_id") == "logic_live"

    # Expiring root (/) AND setting /class in the same response must clear root (/) for /logic/api
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers=[
                ("Set-Cookie", "session_id=; Domain=.piazza.com; Path=/; Max-Age=0"),
                ("Set-Cookie", "session_id=class_only; Path=/class"),
            ],
        )
    )
    with PiazzaClient({"session_id": "root_sid"}) as c:
        c.user_status()
        assert "session_id" not in c.cookies
        assert c._current_session_id("/logic/api") is None

    # Past Expires date with nonempty value clears root cookie; rotating root preserves /logic cookie
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=dead; Domain=.piazza.com; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT"},
        )
    )
    with PiazzaClient({"session_id": "root_sid"}) as c:
        c.user_status()
        assert "session_id" not in c.cookies

    rot_step = {"n": 0}

    def root_rotate_keeps_logic(_req: httpx.Request) -> httpx.Response:
        rot_step["n"] += 1
        if rot_step["n"] == 1:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers={"Set-Cookie": "session_id=logic_live; Path=/logic"},
            )
        return httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=root_new; Domain=.piazza.com; Path=/"},
        )

    respx.post("https://piazza.com/logic/api").mock(side_effect=root_rotate_keeps_logic)
    with PiazzaClient({"session_id": "root_old"}) as c:
        c.user_status()
        c.user_status()
        assert c.cookies.get("session_id") == "logic_live"

    # Transient persistence failure retries on the next HTTP 200 even with no Set-Cookie
    from piazza_cli import client as client_mod, config as cfg_mod

    cfg_mod.save_session({"session_id": "disk_sid_retry"}, email="a@b.edu")
    persist_calls = {"n": 0}
    real_persist = cfg_mod.persist_rotated_cookies

    def flaky_persist(*args, **kwargs):
        persist_calls["n"] += 1
        if persist_calls["n"] == 1:
            return False
        return real_persist(*args, **kwargs)

    orig_persist = client_mod.persist_rotated_cookies
    client_mod.persist_rotated_cookies = flaky_persist
    try:
        retry_step = {"n": 0}

        def retry_handler(_req: httpx.Request) -> httpx.Response:
            retry_step["n"] += 1
            if retry_step["n"] == 1:
                return httpx.Response(
                    200,
                    json={"result": SAMPLE_STATUS, "error": None},
                    headers={"Set-Cookie": "session_id=rotated_after_retry; Domain=piazza.com; Path=/"},
                )
            return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

        respx.post("https://piazza.com/logic/api").mock(side_effect=retry_handler)
        with PiazzaClient.from_config() as c:
            c.user_status()
            assert cfg_mod.load_config().cookies["session_id"] == "disk_sid_retry"
            c.user_status()
        assert cfg_mod.load_config().cookies["session_id"] == "rotated_after_retry"
    finally:
        client_mod.persist_rotated_cookies = orig_persist

    # Non-200 (e.g. HTTP 201) must NOT persist rotated cookies to disk (via RPC or verify_cookies)
    from piazza_cli import auth as auth_mod, config as cfg_mod

    cfg_mod.save_session({"session_id": "disk_sid_200"}, email="a@b.edu")
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            201,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=should_not_save; Domain=piazza.com; Path=/"},
        )
    )
    with PiazzaClient.from_config() as c:
        c.user_status()
    assert cfg_mod.load_config().cookies["session_id"] == "disk_sid_200"
    verify_dict = {"session_id": "disk_sid_200"}
    auth_mod.verify_cookies(verify_dict)
    assert verify_dict["session_id"] == "disk_sid_200"

    # All-classes search outage must raise PiazzaError rather than silently returning []
    def outage_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "user.status":
            return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
        return httpx.Response(503, text="Service Unavailable")

    respx.post("https://piazza.com/logic/api").mock(side_effect=outage_handler)
    with pytest.raises(PiazzaError, match="HTTP 503"):
        posts.search_posts("midterm")


@respx.mock
def test_class_info_handles_structured_office_hours_and_general_information(logged_in_config) -> None:
    """Regression: Piazza returns office_hours as {uid: {time, location}} for some classes,
    and general info under `general_information` as a list. `piazza info` used to crash with
    "expected string or bytes-like object, got 'dict'"."""
    status = copy.deepcopy(SAMPLE_STATUS)
    net = status["networks"][0]
    net["office_hours"] = {
        "uid_prof": {"time": "Sun 10:00-11:00", "location": "<b>Room 7</b>"},
        "uid_ta": {"time": "Mon 12:00", "location": ""},
        "uid_empty": {"time": "", "location": ""},
    }
    net["profs"] = [{"id": "uid_ta", "name": "Grace TA", "role": "ta"}]
    net.pop("general_info", None)
    net["general_information"] = [{"title": "Grading", "content": "<p>HW 20%, exam 80%</p>"}]
    net["syllabus"] = ["<p>Week 1</p>", {"unexpected": 1}, None]

    def handle(method: str, params: dict[str, Any], request: httpx.Request) -> httpx.Response:
        if method == "user.status":
            return httpx.Response(200, json={"result": status, "error": None})
        if method == "network.get_users":
            return httpx.Response(
                200,
                json={"result": [u for u in SAMPLE_USERS if u["id"] in params["ids"]], "error": None},
            )
        raise AssertionError(f"Unexpected method {method}")

    respx.post("https://piazza.com/logic/api").mock(side_effect=_rpc_router(handle))

    info = courses.get_class_info("cs101")
    assert info["office_hours_entries"] == [
        {"id": "uid_prof", "name": "Prof. Turing", "time": "Sun 10:00-11:00", "location": "Room 7"},
        {"id": "uid_ta", "name": "Grace TA", "time": "Mon 12:00", "location": ""},
    ]
    assert info["office_hours"] == "- Prof. Turing: Sun 10:00-11:00 | Room 7\n- Grace TA: Mon 12:00"
    assert info["general_info"] == "Grading\nHW 20%, exam 80%"
    assert info["syllabus"] == "Week 1\n\n1"
