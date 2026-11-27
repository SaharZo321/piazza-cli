"""End-to-end CLI tests (JSON output, TTY rendering, exit codes, auth, and write safety gates)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from piazza_cli import cli
from piazza_cli.cli import app
from tests.conftest import SAMPLE_FEED, SAMPLE_POST, SAMPLE_STATUS, SAMPLE_USERS

runner = CliRunner()


def _mock_piazza(
    writes: list[tuple[str, dict[str, Any]]] | None = None,
    calls: list[str] | None = None,
):
    def _callback(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        params = body.get("params") or {}
        if calls is not None:
            calls.append(method)
        if method in ("content.create", "content.answer", "content.update", "content.delete"):
            if writes is not None:
                writes.append((method, params))
            return httpx.Response(200, json={"result": {"id": "created_1", "nr": 100}, "error": None})
        if method == "user.status":
            return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
        if method == "network.get_my_feed":
            return httpx.Response(200, json={"result": SAMPLE_FEED, "error": None})
        if method == "network.filter_feed":
            return httpx.Response(200, json={"result": {"feed": [SAMPLE_FEED["feed"][0]]}, "error": None})
        if method == "network.search":
            return httpx.Response(200, json={"result": [SAMPLE_FEED["feed"][0]], "error": None})
        if method == "content.get":
            return httpx.Response(200, json={"result": SAMPLE_POST, "error": None})
        if method == "content.mark_unread":
            return httpx.Response(200, json={"result": "OK", "error": None})
        if method == "network.get_users":
            return httpx.Response(200, json={"result": SAMPLE_USERS, "error": None})
        raise AssertionError(f"Unexpected RPC method {method}")

    return _callback


@respx.mock
def test_auth_login_cookie_status_logout_and_invalid_exit_code(isolated_config) -> None:
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_piazza())

    res = runner.invoke(app, ["auth", "login", "--cookie", "--json"], input="session_id=abc_live_secret\n")
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["method"] == "cookie"
    assert "abc_live_secret" not in res.output

    st = runner.invoke(app, ["auth", "status", "--json"])
    assert st.exit_code == 0
    assert json.loads(st.output)["valid"] is True

    # Expired session on auth status --check must exit 3; HTTP 500 must exit 4
    respx.post("https://piazza.com/logic/api").mock(return_value=httpx.Response(401, text="Unauthorized"))
    st_bad = runner.invoke(app, ["auth", "status", "--json"])
    assert st_bad.exit_code == 3
    assert json.loads(st_bad.output)["valid"] is False

    respx.post("https://piazza.com/logic/api").mock(return_value=httpx.Response(500, text="Server Error"))
    st_500 = runner.invoke(app, ["auth", "status", "--json"])
    assert st_500.exit_code == 4
    assert json.loads(st_500.output)["valid"] is False

    lo = runner.invoke(app, ["auth", "logout", "--json"])
    assert lo.exit_code == 0
    st2 = runner.invoke(app, ["auth", "status", "--no-check", "--json"])
    assert st2.exit_code == 0
    assert json.loads(st2.output)["signed_in"] is False

    # CLI auth login & logout must recover cleanly from corrupt JSON, malformed URL, and invalid UTF-8
    respx.post("https://piazza.com/logic/api").mock(
        return_value=httpx.Response(
            200,
            json={"result": SAMPLE_STATUS, "error": None},
            headers={"Set-Cookie": "session_id=rotated_on_verify; Domain=piazza.com; Path=/"},
        )
    )
    isolated_config.write_text('{"base_url": "https://[broken"}', encoding="utf-8")
    r_recover_login = runner.invoke(app, ["auth", "login", "--cookie", "--json"], input="session_id=initial_sid\n")
    assert r_recover_login.exit_code == 0, r_recover_login.output
    assert json.loads(r_recover_login.output)["ok"] is True
    # Rotated session_id during verify_cookies must be persisted to config.json
    assert json.loads(isolated_config.read_text(encoding="utf-8"))["cookies"]["session_id"] == "rotated_on_verify"

    isolated_config.write_bytes(b"\xff\xfe\x00bad")
    r_recover_logout = runner.invoke(app, ["auth", "logout", "--json"])
    assert r_recover_logout.exit_code == 0, r_recover_logout.output

    # alias set rejects colliding with another enrolled class's Piazza ID
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_piazza())
    r_login_again = runner.invoke(app, ["auth", "login", "--cookie", "--json"], input="session_id=ok_sid\n")
    assert r_login_again.exit_code == 0
    r_bad_alias = runner.invoke(app, ["alias", "set", "net_cs101", "math202", "--json"])
    assert r_bad_alias.exit_code == 2
    assert json.loads(r_bad_alias.output)["error"]["code"] == "usage"


@respx.mock
def test_session_rotation_persists_across_cli_commands_and_env_origin_guard(
    logged_in_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. auth status rotates cookie -> persisted to disk -> next `classes` command sends new cookie
    seen_cookies: list[str] = []

    def rotate_once(request: httpx.Request) -> httpx.Response:
        seen_cookies.append(request.headers.get("Cookie") or "")
        if len(seen_cookies) == 1:
            return httpx.Response(
                200,
                json={"result": SAMPLE_STATUS, "error": None},
                headers={"Set-Cookie": "session_id=rotated_sid_next; Domain=piazza.com; Path=/"},
            )
        if "session_id=rotated_sid_next" not in (request.headers.get("Cookie") or ""):
            return httpx.Response(401, text="Old cookie rejected")
        return httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})

    respx.post("https://piazza.com/logic/api").mock(side_effect=rotate_once)
    r_status = runner.invoke(app, ["auth", "status", "--json"])
    assert r_status.exit_code == 0, r_status.output
    r_classes = runner.invoke(app, ["classes", "--json"])
    assert r_classes.exit_code == 0, r_classes.output
    assert "session_id=rotated_sid_next" in seen_cookies[1]

    # 2. Explicit PIAZZA_BASE_URL conflict during login fails with exit 3 instead of saving unusable session
    monkeypatch.setenv("PIAZZA_BASE_URL", "https://piazza.com")
    respx.post("https://www.piazza.com/logic/api").mock(
        return_value=httpx.Response(200, json={"result": SAMPLE_STATUS, "error": None})
    )
    r_conflict = runner.invoke(
        app,
        ["auth", "login", "--cookie", "--base-url", "https://www.piazza.com", "--json"],
        input="session_id=www_sid\n",
    )
    assert r_conflict.exit_code == 3
    assert "PIAZZA_BASE_URL" in json.loads(r_conflict.output)["error"]["message"]
    monkeypatch.delenv("PIAZZA_BASE_URL")

    # 3. In-flight rotation must NOT overwrite a newer login on disk (including piazza_session changes),
    #    and disk OSError (read or write) must return False without failing a confirmed write.
    from piazza_cli import config as cfg_mod

    cfg_mod.save_session({"session_id": "newer_login_sid", "piazza_session": "ps_new"}, email="new@example.edu")
    cfg_mod.persist_rotated_cookies(
        {"session_id": "newer_login_sid", "piazza_session": "ps_stale"},
        expected_origin="https://piazza.com",
        expected_previous_auth_cookies={"session_id": "newer_login_sid", "piazza_session": "ps_old"},
    )
    assert cfg_mod.load_config().cookies["piazza_session"] == "ps_new"

    monkeypatch.setattr(cfg_mod, "save_config", lambda _c: (_ for _ in ()).throw(PermissionError("read-only")))
    assert (
        cfg_mod.persist_rotated_cookies(
            {"session_id": "rotated_but_ro"},
            expected_origin="https://piazza.com",
            expected_previous_auth_cookies={"session_id": "newer_login_sid", "piazza_session": "ps_new"},
        )
        is False
    )


@respx.mock
def test_exit_codes_auth_and_network(isolated_config, monkeypatch: pytest.MonkeyPatch) -> None:
    res = runner.invoke(app, ["classes", "--json"])
    assert res.exit_code == 3
    assert json.loads(res.output)["error"]["code"] == "auth"

    monkeypatch.setenv("PIAZZA_SESSION_ID", "env-sid")
    respx.post("https://piazza.com/logic/api").mock(side_effect=httpx.ConnectError("DNS failed"))
    r_net = runner.invoke(app, ["classes", "--json"])
    assert r_net.exit_code == 4
    assert json.loads(r_net.output)["error"]["code"] == "network"


@respx.mock
def test_all_six_writes_preflight_block_and_dry_run_send_zero_mutations(logged_in_config) -> None:
    writes: list[tuple[str, dict[str, Any]]] = []
    calls: list[str] = []
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_piazza(writes=writes, calls=calls))

    write_commands = [
        ["new", "cs101", "-s", "Test", "-b", "Body", "-f", "hw1"],
        ["answer", "cs101/42", "-b", "My answer"],
        ["followup", "cs101/42", "-b", "My followup"],
        ["reply", "cs101/42", "1", "-b", "My reply"],
        ["edit", "cs101/42", "-b", "Updated"],
        ["delete", "cs101/42", "--item", "fu_1"],
    ]

    # 1. Non-interactive without --yes -> exit 2 AND ZERO network calls of any kind!
    for cmd in write_commands:
        r = runner.invoke(app, [*cmd, "--json"])
        assert r.exit_code == 2, f"{cmd} -> {r.output}"
        assert json.loads(r.output)["error"]["code"] == "confirmation_required"
    assert calls == []
    assert writes == []

    # 2. --dry-run -> exit 0 AND ZERO mutations!
    for cmd in write_commands:
        r = runner.invoke(app, [*cmd, "--dry-run", "--json"])
        assert r.exit_code == 0, f"{cmd} -> {r.output}"
        assert json.loads(r.output)["dry_run"] is True
    assert writes == []

    # 3. --yes -> executes each mutation
    for cmd in write_commands:
        r = runner.invoke(app, [*cmd, "--yes", "--json"])
        assert r.exit_code == 0, f"{cmd} -> {r.output}"
        assert json.loads(r.output)["ok"] is True
    assert len(writes) == 6


@respx.mock
def test_tty_markup_escaping_and_interactive_confirmation(
    logged_in_config,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    writes: list[tuple[str, dict[str, Any]]] = []
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_piazza(writes=writes))
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: True)

    # Rich-breaking brackets in subject/body must NOT crash dry-run in TTY
    r_dry = runner.invoke(
        app,
        ["new", "cs101", "-s", "Array a[/b] index", "-b", "[red]hello[/red]", "-f", "hw1", "--dry-run"],
    )
    assert r_dry.exit_code == 0, r_dry.output
    assert "Dry run" in r_dry.output
    assert "Array a[/b] index" in r_dry.output
    assert writes == []

    # Declining interactive confirmation exits 130 with zero writes
    body_file = tmp_path / "body.txt"
    body_file.write_text("From file", encoding="utf-8")
    r_no = runner.invoke(
        app,
        ["new", "cs101", "-s", "Title", "--body-file", str(body_file), "-f", "hw1"],
        input="n\n",
    )
    assert r_no.exit_code == 130
    assert writes == []

    # Accepting interactive confirmation executes write
    r_yes = runner.invoke(
        app,
        ["new", "cs101", "-s", "Title", "--body-file", str(body_file), "-f", "hw1"],
        input="y\n",
    )
    assert r_yes.exit_code == 0, r_yes.output
    assert len(writes) == 1

    # Human thread view renders cleanly with endorsed badge and item IDs for answers/followups/replies
    r_post = runner.invoke(app, ["post", "cs101/42"])
    assert r_post.exit_code == 0, r_post.output
    assert "Clarification on HW2 Q3" in r_post.output
    assert "[endorsed]" in r_post.output
    for expected_id in ("id=ans_i_1", "id=ans_s_1", "id=fu_1", "id=rep_1"):
        assert expected_id in r_post.output


def test_dump_json_escapes_unicode_on_non_utf8_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_stdout_is_utf8", lambda: False)
    out = cli._dump_json({"subject": "שלום עולם café"})
    # Must be pure ASCII so CP1252 pipes on Windows never raise UnicodeEncodeError
    out.encode("cp1252")
    assert json.loads(out)["subject"] == "שלום עולם café"
