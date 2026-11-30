"""Offline tests for course resources listing and downloading."""

from __future__ import annotations

import copy
import json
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
        "content": "Lecture 2.pdf",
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
    assert resources.safe_filename("../../etc/passwd", "rid") == "passwd"
    assert resources.safe_filename('a<b>:"c|?*.pdf', "rid") == "a_b___c___.pdf"
    assert resources.safe_filename("...", "rid") == "rid"
    assert resources.safe_filename("CON.txt", "rid") == "_CON.txt"
    assert resources.safe_filename("C:\\Users\\x\\notes.pdf", "rid") == "notes.pdf"
    long = resources.safe_filename("a" * 400 + ".pdf", "rid")
    assert long.endswith(".pdf") and len(long) <= 150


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


@respx.mock
def test_download_resources_writes_files_safely(logged_in_config, tmp_path: Path) -> None:
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_rpc(_status()))
    respx.get(COURSE_PAGE).mock(return_value=httpx.Response(200, text=_page(RAW_RESOURCES)))
    base = "https://piazza.com/class_profile/get_resource/net_cs101"
    # r_lec1 redirects to an external CDN: the session cookie must not follow it.
    respx.get(f"{base}/r_lec1").mock(
        return_value=httpx.Response(302, headers={"Location": "https://cdn.example.net/f/1"})
    )
    cdn = respx.get("https://cdn.example.net/f/1").mock(
        return_value=httpx.Response(
            200, content=b"%PDF-1", headers={"Content-Disposition": "inline; filename=\"Lecture 1.pdf\""}
        )
    )
    # Same file name as r_lec1 via RFC 2231 header: must not clobber it.
    respx.get(f"{base}/r_lec2").mock(
        return_value=httpx.Response(
            200, content=b"%PDF-2", headers={"Content-Disposition": "attachment; filename*=UTF-8''Lecture%201.pdf"}
        )
    )
    respx.get(f"{base}/r_hw1").mock(return_value=httpx.Response(200, content=b"hw"))

    out = tmp_path / "out"
    data = resources.download_resources("cs101", out)
    assert "Cookie" not in cdn.calls.last.request.headers
    assert (data["downloaded"], data["exists"], data["skipped"]) == (3, 0, 2)
    assert (out / "Lecture 1.pdf").read_bytes() == b"%PDF-1"
    assert (out / "Lecture 1 (r_lec2).pdf").read_bytes() == b"%PDF-2"
    assert (out / "passwd").read_bytes() == b"hw"  # traversal stripped
    assert sorted(p.name for p in out.iterdir()) == ["Lecture 1 (r_lec2).pdf", "Lecture 1.pdf", "passwd"]

    again = resources.download_resources("cs101", out, ids=["r_hw1"])
    assert again["results"][0]["status"] == "exists"
    (out / "passwd").write_bytes(b"old")
    resources.download_resources("cs101", out, ids=["r_hw1"], overwrite=True)
    assert (out / "passwd").read_bytes() == b"hw"

    with pytest.raises(ValueError, match="Unknown resource id"):
        resources.download_resources("cs101", out, ids=["missing"])


@respx.mock
def test_download_failure_leaves_no_partial_file(logged_in_config, tmp_path: Path) -> None:
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_rpc(_status()))
    respx.get(COURSE_PAGE).mock(return_value=httpx.Response(200, text=_page(RAW_RESOURCES)))
    respx.get("https://piazza.com/class_profile/get_resource/net_cs101/r_hw1").mock(
        return_value=httpx.Response(404)
    )
    out = tmp_path / "out"
    with pytest.raises(PiazzaError, match="HTTP 404"):
        resources.download_resources("cs101", out, ids=["r_hw1"])
    assert list(out.iterdir()) == []

    def _broken_stream(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("connection reset", request=request)

    respx.get("https://piazza.com/class_profile/get_resource/net_cs101/r_lec1").mock(side_effect=_broken_stream)
    with pytest.raises(httpx.ReadError):
        resources.download_resources("cs101", out, ids=["r_lec1"])
    assert list(out.iterdir()) == []


@respx.mock
def test_cli_resources_list_download_and_usage(logged_in_config, tmp_path: Path) -> None:
    respx.post("https://piazza.com/logic/api").mock(side_effect=_mock_rpc(_status()))
    respx.get(COURSE_PAGE).mock(return_value=httpx.Response(200, text=_page(RAW_RESOURCES)))
    respx.get("https://piazza.com/class_profile/get_resource/net_cs101/r_hw1").mock(
        return_value=httpx.Response(200, content=b"hw")
    )

    res = runner.invoke(app, ["resources", "cs101", "--json", "-s", "homework"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["count"] == 1

    res = runner.invoke(app, ["resources", "cs101", "-d", "r_hw1", "-o", str(tmp_path), "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["downloaded"] == 1

    res = runner.invoke(app, ["resources", "cs101", "-d", "all,r_hw1", "--json"])
    assert res.exit_code == 2
    res = runner.invoke(app, ["resources", "cs101", "--overwrite", "--json"])
    assert res.exit_code == 2
    res = runner.invoke(app, ["resources", "cs101", "-s", "nope", "--json"])
    assert res.exit_code == 2
