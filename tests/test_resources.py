"""Offline tests for course resources listing and downloading."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from piazza_cli import resources
from piazza_cli.cli import app
from piazza_cli.client import PiazzaError
from tests.conftest import SAMPLE_STATUS, SAMPLE_USERS

runner = CliRunner()

COURSE_PAGE = "https://piazza.com/example.edu/fall2026/cs101/resources"

RAW_RESOURCES: list[dict[str, Any]] = [
    {
        "subject": "Lecture 2.pdf",
        "id": "r_lec2",
        "config": {"resource_type": "file", "section": "lecture_notes", "date": ""},
        "created": "2026-10-02T00:00:00Z",
        "content": "Lecture 1.pdf",  # staff re-uploaded with a duplicate file name
    },
    {
        "subject": "Lecture 1.pdf",
        "id": "r_lec1",
        "config": {"resource_type": "file", "section": "lecture_notes", "date": ""},
        "created": "2026-10-01T00:00:00Z",
        "content": "Lecture 1.pdf",
    },
    {
        "subject": "Course website",
        "id": "r_link",
        "config": {"resource_type": "link", "section": "general", "date": ""},
        "content": "https://example.edu/cs101",
    },
    {
        "subject": "Bad link",
        "id": "r_js",
        "config": {"resource_type": "link", "section": "general"},
        "content": "javascript:alert(1)",
    },
    {
        "subject": "HW1",
        "id": "r_hw1",
        "config": {"resource_type": "file", "section": "homework", "date": "2026-11-01"},
        "content": "../../etc/passwd",
    },
]


def _status() -> dict[str, Any]:
    status = copy.deepcopy(SAMPLE_STATUS)
    net = status["networks"][0]
    net.update(school_ext="example.edu", term_key="fall2026", short_number="cs101")
    net["config"] = {
        "resource_sections": [
            {"name": "homework", "title": "Homework", "ordering": ["r_hw1"]},
            {"name": "lecture_notes", "title": "Lecture Notes", "ordering": ["r_lec1", "r_lec2"]},
            {"name": "general", "title": "General Resources", "ordering": []},
        ]
    }
    return status


def _page(items: list[dict[str, Any]]) -> str:
    # Embedded the same way Piazza's course page does; includes a "];" inside a string to test parsing.
    tricky = copy.deepcopy(items)
    tricky[0]["note"] = "x]; var Y = [1];"
    return f"<html><script>\n      var RESOURCES = {json.dumps(tricky)};\n      var USER_TYPE = 's';\n</script></html>"


def _mock_rpc(status: dict[str, Any]):
    def _callback(request: httpx.Request) -> httpx.Response:
        method = json.loads(request.content)["method"]
        if method == "user.status":
            return httpx.Response(200, json={"result": status, "error": None})
        if method == "network.get_users":
            return httpx.Response(200, json={"result": SAMPLE_USERS, "error": None})
        raise AssertionError(f"Unexpected RPC method {method}")

    return _callback


def test_parse_resources_html_and_errors() -> None:
    parsed = resources.parse_resources_html(_page(RAW_RESOURCES))
    assert [r["id"] for r in parsed] == [r["id"] for r in RAW_RESOURCES]
    with pytest.raises(PiazzaError):
        resources.parse_resources_html("<html>no data</html>")
    with pytest.raises(PiazzaError):
        resources.parse_resources_html("var RESOURCES = {not json")
    with pytest.raises(PiazzaError):
        resources.course_page_path({"school_ext": "x"})


def test_safe_filename() -> None:
    sf = resources.safe_filename
    assert sf("../../etc/passwd", "rid") == "passwd"
    assert sf('a<b>:"c|?*.pdf', "rid") == "a_b___c___.pdf"
    assert sf("...", "rid") == "rid"
    assert sf(". .. .", "rid") == "rid"
    assert sf("foo . . ", "rid") == "foo"
    assert sf("CON.txt", "rid") == "_CON.txt"
    assert sf("CON .txt", "rid") == "_CON.txt"
    assert sf("C:\\Users\\x\\notes.pdf", "rid") == "notes.pdf"
    for name in ("a" * 400 + ".pdf", "\u05d0" * 300 + ".pdf", "1. " + "a" * 300):
        out = sf(name, "rid")
        assert len(out.encode("utf-8")) <= 180 and not out.endswith((" ", "."))
    assert sf("a" * 400 + ".pdf", "rid").endswith(".pdf")
    assert sf("a" * 149 + " " + "b" * 40, "rid")[-1] not in " ."
    assert sf("COM\u00b9.pdf", "rid") == "_COM\u00b9.pdf"
    assert sf("CON" + " " * 173 + "x.pdf", "rid").split(".")[0].rstrip(" ").casefold() != "con"
    assert sf("bad\ud800.pdf", "rid") == "bad_.pdf"


def test_assign_filenames_is_independent_of_selection() -> None:
    items = [
        {"id": "r1", "type": "file", "filename": "notes.pdf", "title": "x"},
        {"id": "r2", "type": "file", "filename": "notes (r3).pdf", "title": "x"},
        {"id": "r3", "type": "file", "filename": "Notes.pdf", "title": "x"},
        {"id": "r4", "type": "link", "filename": "", "title": "site"},
    ]
    names = resources.assign_filenames(items)
    assert names == {"r1": "notes.pdf", "r2": "notes (r3).pdf", "r3": "Notes (r3-2).pdf"}
    # Staff reordering does not move names; the earliest-created duplicate keeps the plain name.
    assert resources.assign_filenames(list(reversed(items))) == names
    dated = [
        {"id": "new", "type": "file", "filename": "a.pdf", "title": "", "created": "2026-02-01"},
        {"id": "old", "type": "file", "filename": "a.pdf", "title": "", "created": "2026-01-01"},
    ]
    assert resources.assign_filenames(dated) == {"old": "a.pdf", "new": "a (new).pdf"}
    # Unicode-equivalent names collide on macOS, so they must get distinct names.
    nfc = [
        {"id": "p", "type": "file", "filename": "caf\u00e9.pdf", "title": ""},
        {"id": "q", "type": "file", "filename": "cafe\u0301.pdf", "title": ""},
    ]
    assert resources.assign_filenames(nfc) == {"p": "caf\u00e9.pdf", "q": "caf\u00e9 (q).pdf"}


@respx.mock
def test_list_resources_orders_by_section_and_staff_ordering(logged_in_config) -> None:
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_rpc(_status()))
    page_route = respx.get(COURSE_PAGE).mock(return_value=httpx.Response(200, text=_page(RAW_RESOURCES)))

    data = resources.list_resources("cs101")
    assert page_route.calls.last.request.headers["Cookie"] == "session_id=test-session-123"
    assert "X-Requested-With" not in page_route.calls.last.request.headers
    items = data["resources"]
    assert [r["id"] for r in items] == ["r_hw1", "r_lec1", "r_lec2", "r_link", "r_js"]
    assert items[0]["section_title"] == "Homework" and items[0]["date"] == "2026-11-01"
    assert items[1]["url"] == "https://piazza.com/class_profile/get_resource/net_cs101/r_lec1"
    assert items[3]["url"] == "https://example.edu/cs101"
    assert items[4]["url"] == ""  # non-http link dropped

    lectures = resources.list_resources("cs101", section="lecture")
    assert [r["id"] for r in lectures["resources"]] == ["r_lec1", "r_lec2"]
    with pytest.raises(ValueError, match="Sections: General Resources, Homework, Lecture Notes"):
        resources.list_resources("cs101", section="nope")


BASE = "https://piazza.com/class_profile/get_resource/net_cs101"


def _mock_listing() -> None:
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_rpc(_status()))
    respx.get(COURSE_PAGE).mock(return_value=httpx.Response(200, text=_page(RAW_RESOURCES)))


@respx.mock
def test_download_resources_writes_files_safely(logged_in_config, tmp_path: Path) -> None:
    _mock_listing()
    # r_lec1 redirects to an external CDN: the session cookie must not follow it.
    respx.get(f"{BASE}/r_lec1").mock(
        return_value=httpx.Response(302, headers={"Location": "https://cdn.example.net/f/1"})
    )
    cdn = respx.get("https://cdn.example.net/f/1").mock(
        return_value=httpx.Response(200, content=b"%PDF-1", headers={"Set-Cookie": "tracker=1; Domain=piazza.com"})
    )
    respx.get(f"{BASE}/r_lec2").mock(return_value=httpx.Response(200, content=b"%PDF-2"))
    respx.get(f"{BASE}/r_hw1").mock(return_value=httpx.Response(200, content=b"hw"))

    out = tmp_path / "out"
    data = resources.download_resources("cs101", out)
    sent = cdn.calls.last.request.headers
    assert "Cookie" not in sent and "Referer" not in sent
    assert (data["downloaded"], data["exists"], data["skipped"], data["failed"]) == (3, 0, 2, 0)
    assert (out / "Lecture 1.pdf").read_bytes() == b"%PDF-1"
    assert (out / "Lecture 1 (r_lec2).pdf").read_bytes() == b"%PDF-2"
    assert (out / "passwd").read_bytes() == b"hw"  # traversal stripped
    assert sorted(p.name for p in out.iterdir()) == ["Lecture 1 (r_lec2).pdf", "Lecture 1.pdf", "passwd"]

    # Same path when downloaded alone, and existing files are skipped without a request.
    calls_before = respx.calls.call_count
    again = resources.download_resources("cs101", out, ids=["r_lec2", "r_hw1"])
    assert [(r["status"], Path(r["path"]).name) for r in again["results"]] == [
        ("exists", "Lecture 1 (r_lec2).pdf"),
        ("exists", "passwd"),
    ]
    assert not any("get_resource" in str(c.request.url) for c in respx.calls[calls_before:])

    (out / "passwd").write_bytes(b"old")
    resources.download_resources("cs101", out, ids=["r_hw1"], overwrite=True)
    assert (out / "passwd").read_bytes() == b"hw"

    with pytest.raises(ValueError, match="Unknown resource id"):
        resources.download_resources("cs101", out, ids=["missing"])
    with pytest.raises(ValueError, match="outside section"):
        resources.download_resources("cs101", out, ids=["r_hw1"], section="lecture")
    with pytest.raises(ValueError, match="cannot be empty"):
        resources.download_resources("cs101", out, section="  ")


@pytest.mark.skipif(not hasattr(Path, "symlink_to"), reason="symlinks unsupported")
@respx.mock
def test_download_does_not_follow_symlinks(logged_in_config, tmp_path: Path) -> None:
    _mock_listing()
    respx.get(f"{BASE}/r_hw1").mock(return_value=httpx.Response(200, content=b"hw"))
    out = tmp_path / "out"
    out.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep")
    try:
        (out / "passwd").symlink_to(victim)
    except OSError:
        pytest.skip("cannot create symlinks here")
    res = resources.download_resources("cs101", out, ids=["r_hw1"])
    assert res["results"][0]["status"] == "exists"
    resources.download_resources("cs101", out, ids=["r_hw1"], overwrite=True)
    assert victim.read_bytes() == b"keep"
    assert not (out / "passwd").is_symlink() and (out / "passwd").read_bytes() == b"hw"


@respx.mock
def test_download_failures_are_per_item_and_leave_no_partial_files(logged_in_config, tmp_path: Path) -> None:
    _mock_listing()

    class _Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial"
            raise httpx.ReadError("connection reset")

    respx.get(f"{BASE}/r_hw1").mock(return_value=httpx.Response(404))
    respx.get(f"{BASE}/r_lec1").mock(return_value=httpx.Response(200, stream=_Broken()))
    # An HTML page (e.g. a sign-in or error page) must not be saved as the PDF.
    respx.get(f"{BASE}/r_lec2").mock(
        return_value=httpx.Response(200, text="<html>login</html>", headers={"Content-Type": "text/html"})
    )
    out = tmp_path / "out"
    data = resources.download_resources("cs101", out)
    status = {r["id"]: (r["status"], r.get("reason", "")) for r in data["results"]}
    assert status["r_hw1"][0] == "failed" and "404" in status["r_hw1"][1]
    assert status["r_lec1"][0] == "failed" and "Network error" in status["r_lec1"][1]
    assert status["r_lec2"][0] == "failed" and "web page" in status["r_lec2"][1]
    assert data["failed"] == 3
    assert list(out.iterdir()) == []

    # A local write error on one file is a per-file failure, not a batch abort.
    respx.get(f"{BASE}/r_hw1").mock(return_value=httpx.Response(200, content=b"hw"))
    (out / "passwd").mkdir()
    data = resources.download_resources("cs101", out, ids=["r_hw1"], overwrite=True)
    assert data["results"][0]["status"] == "failed" and "directory" in data["results"][0]["reason"]
    assert sorted(p.name for p in out.iterdir()) == ["passwd"]


@respx.mock
def test_stream_get_redirect_and_status_rules(logged_in_config) -> None:
    from piazza_cli.client import PiazzaClient
    from piazza_cli.config import AuthError

    respx.get("https://piazza.com/a").mock(
        return_value=httpx.Response(302, headers={"Location": "https://piazza.com:8443/b"})
    )
    other_port = respx.get("https://piazza.com:8443/b").mock(return_value=httpx.Response(200, content=b"x"))
    respx.get("https://piazza.com/login-redirect").mock(
        return_value=httpx.Response(302, headers={"Location": "/account/login?next=/x"})
    )
    respx.get("https://piazza.com/downgrade").mock(
        return_value=httpx.Response(302, headers={"Location": "http://cdn.example.net/x"})
    )
    respx.get("https://piazza.com/nolocation").mock(return_value=httpx.Response(302))
    respx.get("https://piazza.com/empty").mock(return_value=httpx.Response(204))
    respx.get("https://piazza.com/partial").mock(
        return_value=httpx.Response(206, content=b"abc", headers={"Content-Range": "bytes 0-2/10"})
    )
    respx.get("https://piazza.com/home").mock(return_value=httpx.Response(302, headers={"Location": "/"}))
    respx.get("https://piazza.com/unauthorized").mock(return_value=httpx.Response(401))
    # Leaves Piazza, then bounces back: cookies must stay off for the rest of the chain.
    respx.get("https://piazza.com/out").mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example.net/x"})
    )
    respx.get("https://evil.example.net/x").mock(
        return_value=httpx.Response(302, headers={"Location": "https://piazza.com/back"})
    )
    back = respx.get("https://piazza.com/back").mock(return_value=httpx.Response(200, content=b"x"))
    respx.get("https://piazza.com/forbidden").mock(return_value=httpx.Response(403))

    with PiazzaClient.from_config() as c:
        with c.stream_get("/a") as r:
            r.read()
        assert "Cookie" not in other_port.calls.last.request.headers
        with pytest.raises(AuthError), c.stream_get("/login-redirect"):
            pass
        with c.stream_get("/out") as r:
            r.read()
        assert "Cookie" not in back.calls.last.request.headers
        for path in ("/downgrade", "/nolocation", "/empty", "/partial", "/home"):
            with pytest.raises(PiazzaError), c.stream_get(path):
                pass
        with pytest.raises(AuthError), c.stream_get("/forbidden"):
            pass
        with pytest.raises(PiazzaError), c.stream_get("/forbidden", forbidden_is_auth=False):
            pass
        with pytest.raises(AuthError), c.stream_get("/unauthorized", forbidden_is_auth=False):
            pass


@respx.mock
def test_cli_resources_list_download_and_usage(logged_in_config, tmp_path: Path, monkeypatch) -> None:
    _mock_listing()
    respx.get(f"{BASE}/r_hw1").mock(return_value=httpx.Response(200, content=b"hw"))
    respx.get(f"{BASE}/r_lec1").mock(return_value=httpx.Response(500))

    res = runner.invoke(app, ["resources", "cs101", "--json", "-s", "homework"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["count"] == 1

    # Default --out is ./<alias>-resources
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["resources", "cs101", "-d", "r_hw1", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["downloaded"] == 1
    assert (tmp_path / "cs101-resources" / "passwd").read_bytes() == b"hw"

    # A per-item failure still prints the results, then exits 4.
    res = runner.invoke(app, ["resources", "cs101", "-d", "r_lec1", "--json"])
    assert res.exit_code == 4
    assert json.loads(res.output)["failed"] == 1

    for argv in (["-d", "all,r_hw1"], ["--overwrite"], ["-s", "nope"], ["-s", ""]):
        res = runner.invoke(app, ["resources", "cs101", "--json", *argv])
        assert res.exit_code == 2, argv


def test_summarize_tolerates_malformed_sections_and_links() -> None:
    raw = {"config": {"resource_sections": [{"name": "s", "title": "S", "ordering": 5}, "junk"]}}
    items = [
        {"id": "a", "subject": "A", "config": {"resource_type": "link", "section": "s"}, "content": "https://[bad"},
        {"id": "b", "subject": "B", "config": {"resource_type": "link", "section": "s"}, "content": "https://"},
    ]
    out = resources.summarize_resources("nid", raw, items, base_url="https://piazza.com")
    assert [(r["id"], r["url"], r["section_title"]) for r in out] == [("a", "", "S"), ("b", "", "S")]


@respx.mock
def test_round3_edge_cases(logged_in_config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from piazza_cli.client import PiazzaClient

    # Lone surrogate in metadata must not break JSON output.
    bad = copy.deepcopy(RAW_RESOURCES)
    bad[0]["subject"] = "bad\ud800.pdf"
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_rpc(_status()))
    respx.get(COURSE_PAGE).mock(
        return_value=httpx.Response(200, text=_page(bad))
    )
    assert "\\ud800" in _page(bad)  # JSON escape for the lone surrogate
    res = runner.invoke(app, ["resources", "cs101", "--json"])
    assert res.exit_code == 0, res.output
    json.loads(res.output)

    # A configured section with no items yet is a valid, empty filter.
    data = resources.list_resources("cs101", section="General Resources")
    assert [r["id"] for r in data["resources"]] == ["r_link", "r_js"]
    status = _status()
    status["networks"][0]["config"]["resource_sections"].append({"name": "empty", "title": "Solutions"})
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_rpc(status))
    assert resources.list_resources("cs101", section="solutions")["count"] == 0

    # A directory at the target path is a failure, not "exists".
    out = tmp_path / "out"
    (out / "passwd").mkdir(parents=True)
    got = resources.download_resources("cs101", out, ids=["r_hw1"])
    assert got["results"][0]["status"] == "failed" and got["failed"] == 1

    # Any other local write error (locked file, read-only dir, disk full) is a per-file failure.
    respx.get(f"{BASE}/r_lec1").mock(return_value=httpx.Response(200, content=b"%PDF"))

    def _locked(*_a: Any, **_k: Any) -> None:
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as mp:
        mp.setattr(resources.os, "replace", _locked)
        got = resources.download_resources("cs101", out, ids=["r_lec1"], overwrite=True)
    assert got["results"][0]["status"] == "failed" and "Could not write" in got["results"][0]["reason"]
    assert sorted(p.name for p in out.iterdir()) == ["passwd"]

    # Cookie path matching uses the percent-encoded path actually sent.
    route = respx.get("https://piazza.com/course%201/x").mock(return_value=httpx.Response(200, content=b"x"))
    with PiazzaClient.from_config() as c:
        c._set_jar_cookie("scoped", "v", None, "/course%201", None)
        with c.stream_get("/course%201/x") as r:
            r.read()
    assert "scoped=v" in route.calls.last.request.headers["Cookie"]


@respx.mock
def test_round4_edge_cases(logged_in_config, tmp_path: Path) -> None:
    from piazza_cli.config import load_config

    items = copy.deepcopy(RAW_RESOURCES)
    items.append(
        {"subject": "Syllabus", "id": "r_html", "config": {"resource_type": "file", "section": "general"},
         "content": "syllabus.html", "created": "2026-09-01T00:00:00Z"}
    )
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_rpc(_status()))
    # The course page rotates the session cookie; it must be persisted to the config file.
    respx.get(COURSE_PAGE).mock(
        return_value=httpx.Response(
            200, text=_page(items), headers={"Set-Cookie": "session_id=rotated-456; Path=/; Secure"}
        )
    )
    html_route = respx.get(f"{BASE}/r_html")
    out = tmp_path / "out"

    # An HTML error page is not trusted even for a .html file unless served as a named file.
    html_route.mock(return_value=httpx.Response(200, text="<p>denied</p>", headers={"Content-Type": "text/html"}))
    got = resources.download_resources("cs101", out, ids=["r_html"])
    assert got["results"][0]["status"] == "failed"
    assert load_config().cookies.get("session_id") == "rotated-456"

    html_route.mock(
        return_value=httpx.Response(
            200,
            text="<h1>Syllabus</h1>",
            headers={"Content-Type": "text/html", "Content-Disposition": 'inline; filename="syllabus.html"'},
        )
    )
    got = resources.download_resources("cs101", out, ids=["r_html"])
    assert got["results"][0]["status"] == "downloaded"
    assert (out / "syllabus.html").read_text() == "<h1>Syllabus</h1>"

    # An existing empty file is never replaced without --overwrite, but the result says so.
    hw = respx.get(f"{BASE}/r_hw1")
    hw.mock(return_value=httpx.Response(200, content=b"hw"))
    (out / "passwd").write_bytes(b"")
    got = resources.download_resources("cs101", out, ids=["r_hw1"])
    assert got["results"][0]["status"] == "exists" and "empty" in got["results"][0]["reason"]
    assert (out / "passwd").read_bytes() == b""

    # An empty 200 body never replaces a good file, even with --overwrite.
    (out / "passwd").write_bytes(b"good")
    hw.mock(return_value=httpx.Response(200, content=b""))
    got = resources.download_resources("cs101", out, ids=["r_hw1"], overwrite=True)
    assert got["results"][0]["status"] == "failed" and "empty" in got["results"][0]["reason"]
    assert (out / "passwd").read_bytes() == b"good"
    assert sorted(p.name for p in out.iterdir()) == ["passwd", "syllabus.html"]

    # Cookies set on a rejected redirect (to Piazza's home page) are not persisted.
    respx.get(f"{BASE}/r_lec1").mock(
        return_value=httpx.Response(302, headers={"Location": "/", "Set-Cookie": "session_id=guest; Path=/"})
    )
    got = resources.download_resources("cs101", out, ids=["r_lec1"])
    assert got["results"][0]["status"] == "failed"
    assert load_config().cookies.get("session_id") == "rotated-456"


@pytest.mark.skipif(sys.platform in ("win32", "darwin"), reason="needs a filesystem that allows non-UTF-8 names")
@respx.mock
def test_non_utf8_output_dir_still_prints_json(logged_in_config, tmp_path: Path) -> None:
    _mock_listing()
    respx.get(f"{BASE}/r_hw1").mock(return_value=httpx.Response(200, content=b"hw"))
    out = Path(os.fsdecode(os.fsencode(str(tmp_path)) + b"/bad\xff"))
    res = runner.invoke(app, ["resources", "cs101", "-d", "r_hw1", "-o", str(out), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["downloaded"] == 1
    # The reported path round-trips to the real file.
    assert os.path.exists(os.fsencode(data["results"][0]["path"]))


@respx.mock
def test_rejected_responses_never_touch_the_session(logged_in_config, tmp_path: Path) -> None:
    from piazza_cli.config import load_config

    _mock_listing()
    # A rejected redirect sets a guest cookie; later requests in the same batch must not send it.
    respx.get(f"{BASE}/r_hw1").mock(
        return_value=httpx.Response(302, headers={"Location": "/", "Set-Cookie": "session_id=guest; Path=/"})
    )
    # The next file also sets an unrelated cookie, which triggers persistence of the live jar.
    lec1 = respx.get(f"{BASE}/r_lec1").mock(
        return_value=httpx.Response(200, content=b"%PDF", headers={"Set-Cookie": "lb=1; Path=/"})
    )
    got = resources.download_resources("cs101", tmp_path / "out", ids=["r_hw1", "r_lec1"])
    assert [r["status"] for r in got["results"]] == ["failed", "downloaded"]
    assert lec1.calls.last.request.headers["Cookie"] == "session_id=test-session-123"
    assert load_config().cookies.get("session_id") == "test-session-123"

    # A sign-in page served with 200 fails to parse, and its cookie is never persisted.
    respx.get(COURSE_PAGE).mock(
        return_value=httpx.Response(200, text="<html>Sign in</html>", headers={"Set-Cookie": "session_id=guest"})
    )
    with pytest.raises(PiazzaError, match="resources list"):
        resources.list_resources("cs101")
    assert load_config().cookies.get("session_id") == "test-session-123"


@respx.mock
def test_redirect_chain_cookies_commit_only_on_success(logged_in_config) -> None:
    from piazza_cli.client import PiazzaClient
    from piazza_cli.config import AuthError, load_config

    # Hop 1 rotates the session, hop 2 lands on a sign-in page: the rotation must be rolled back.
    respx.get("https://piazza.com/f1").mock(
        return_value=httpx.Response(302, headers={"Location": "/f1b", "Set-Cookie": "session_id=guest; Path=/"})
    )
    f1b = respx.get("https://piazza.com/f1b").mock(
        return_value=httpx.Response(302, headers={"Location": "/account/login"})
    )
    after = respx.get("https://piazza.com/after").mock(return_value=httpx.Response(200, content=b"ok"))
    # A chain whose rotation is accepted is applied and persisted.
    respx.get("https://piazza.com/f2").mock(
        return_value=httpx.Response(302, headers={"Location": "/f2b", "Set-Cookie": "session_id=new-789; Path=/"})
    )
    f2b = respx.get("https://piazza.com/f2b").mock(return_value=httpx.Response(200, content=b"ok"))

    with PiazzaClient.from_config() as c:
        with pytest.raises(AuthError), c.stream_get("/f1"):
            pass
        assert f1b.calls.last.request.headers["Cookie"] == "session_id=guest"  # used within the chain
        with c.stream_get("/after") as r:
            r.read()
        assert after.calls.last.request.headers["Cookie"] == "session_id=test-session-123"
        assert load_config().cookies.get("session_id") == "test-session-123"

        with c.stream_get("/f2") as r:
            r.read()
        assert f2b.calls.last.request.headers["Cookie"] == "session_id=new-789"
    assert load_config().cookies.get("session_id") == "new-789"


def test_cli_listing_shows_link_urls(logged_in_config, monkeypatch: pytest.MonkeyPatch) -> None:
    from piazza_cli import cli

    data = {
        "class_alias": "cs101",
        "class_id": "net_cs101",
        "count": 1,
        "resources": [
            {"id": "r_link", "section_title": "General", "title": "Course website", "type": "link",
             "date": "", "url": "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit"}
        ],
    }
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: True)
    monkeypatch.setattr(resources, "list_resources", lambda *a, **k: data)
    monkeypatch.setattr(cli, "console", cli.Console(width=80, force_terminal=False))
    res = runner.invoke(app, ["resources", "cs101"])
    assert res.exit_code == 0, res.output
    assert "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit" in res.output
