"""Course resources (the class page "Resources" tab): listing and downloading files."""

from __future__ import annotations

import json
import os
import re
import tempfile
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from piazza_cli.client import PiazzaClient, PiazzaError
from piazza_cli.config import Config, load_config
from piazza_cli.courses import resolve_class
from piazza_cli.formatting import html_to_text

_RESOURCES_VAR_RE = re.compile(r"\bvar\s+RESOURCES\s*=\s*")
_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)
_MAX_FILENAME = 150


def course_page_path(raw: dict[str, Any]) -> str:
    """Build the class's public course-page path: /<school_ext>/<term_key>/<short_number>/resources."""
    parts = [raw.get("school_ext"), raw.get("term_key"), raw.get("short_number")]
    if not all(isinstance(p, str) and p.strip() for p in parts):
        raise PiazzaError("This class has no course page on Piazza, so its resources cannot be listed.")
    return "/" + "/".join(quote(p.strip(), safe="") for p in parts) + "/resources"


def parse_resources_html(page: str) -> list[dict[str, Any]]:
    """Extract the embedded `var RESOURCES = [...]` JSON array from a Piazza course page."""
    match = _RESOURCES_VAR_RE.search(page)
    if not match:
        raise PiazzaError("Could not find the resources list on the Piazza course page.")
    try:
        value, _ = json.JSONDecoder().raw_decode(page, match.end())
    except ValueError as exc:
        raise PiazzaError("Could not parse the resources list on the Piazza course page.") from exc
    if not isinstance(value, list):
        raise PiazzaError("Unexpected resources list shape on the Piazza course page.")
    return [r for r in value if isinstance(r, dict)]


def _sections(raw: dict[str, Any]) -> list[dict[str, Any]]:
    config = raw.get("config")
    sections = config.get("resource_sections") if isinstance(config, dict) else None
    if not isinstance(sections, list):
        return []
    return [s for s in sections if isinstance(s, dict) and s.get("name")]


def _http_url(value: Any) -> str:
    text = str(value or "").strip()
    return text if urlparse(text).scheme in ("http", "https") else ""


def summarize_resources(
    nid: str,
    raw: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    base_url: str,
    client: PiazzaClient | None = None,
) -> list[dict[str, Any]]:
    """Normalize raw resource records, ordered by section and then by the staff's ordering."""
    sections = _sections(raw)
    section_titles = {str(s["name"]): str(s.get("title") or s["name"]) for s in sections}
    section_rank = {str(s["name"]): i for i, s in enumerate(sections)}
    order_rank: dict[str, int] = {}
    for s in sections:
        for i, rid in enumerate(s.get("ordering") or []):
            order_rank.setdefault(str(rid), i)

    out: list[dict[str, Any]] = []
    for r in items:
        rid = str(r.get("id") or "")
        if not rid:
            continue
        cfg = r.get("config") if isinstance(r.get("config"), dict) else {}
        rtype = str(cfg.get("resource_type") or "")
        section = str(cfg.get("section") or "")
        content = r.get("content")
        if rtype == "file":
            path = (client.resource_download_path(nid, rid) if client else f"/class_profile/get_resource/{nid}/{rid}")
            url = base_url.rstrip("/") + path
            text = ""
        elif rtype == "link":
            url, text = _http_url(content), ""
        else:
            url, text = "", html_to_text(content) if isinstance(content, str) else ""
        out.append(
            {
                "id": rid,
                "title": html_to_text(r.get("subject")) if isinstance(r.get("subject"), str) else rid,
                "type": rtype or "unknown",
                "section": section,
                "section_title": section_titles.get(section, section),
                "date": str(cfg.get("date") or ""),
                "created": r.get("created"),
                "updated": r.get("updated"),
                "filename": str(content) if rtype == "file" and isinstance(content, str) else "",
                "url": url,
                "text": text,
            }
        )
    out.sort(
        key=lambda x: (
            section_rank.get(x["section"], len(section_rank)),
            order_rank.get(x["id"], 1 << 30),
            str(x["created"] or ""),
        )
    )
    return out


def _filter_section(resources: list[dict[str, Any]], section: str | None) -> list[dict[str, Any]]:
    if not section:
        return resources
    needle = section.strip().lower()
    exact = [r for r in resources if needle in (r["section"].lower(), r["section_title"].lower())]
    if exact:
        return exact
    partial = [r for r in resources if needle in r["section_title"].lower() or needle in r["section"].lower()]
    if not partial:
        names = sorted({r["section_title"] for r in resources})
        raise ValueError(f"No resource section matches {section!r}. Sections: {', '.join(names) or '(none)'}.")
    return partial


def _fetch_listing(
    c: PiazzaClient, ref: str, cfg: Config, section: str | None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    cls, raw = resolve_class(ref, client=c, cfg=cfg)
    page = c.get_page(course_page_path(raw))
    items = summarize_resources(cls["id"], raw, parse_resources_html(page), base_url=c.base_url, client=c)
    return cls, _filter_section(items, section)


def list_resources(
    ref: str,
    *,
    section: str | None = None,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """List a class's course resources (files, links, and text) with download URLs."""
    cfg = cfg or load_config()

    def _go(c: PiazzaClient) -> dict[str, Any]:
        cls, items = _fetch_listing(c, ref, cfg, section)
        return {"class_alias": cls["alias"], "class_id": cls["id"], "count": len(items), "resources": items}

    if client is not None:
        return _go(client)
    with PiazzaClient.from_config(cfg) as c:
        return _go(c)


def _current_umask() -> int:
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


def safe_filename(name: str, fallback: str) -> str:
    """Make a single, cross-platform-safe file name (no directories, no reserved names)."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = _UNSAFE_FILENAME_RE.sub("_", base).strip().strip(".").strip()
    if not base:
        base = _UNSAFE_FILENAME_RE.sub("_", fallback).strip(". ") or "resource"
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    if stem.split(".")[0].lower() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    if len(stem) + len(ext) + 1 > _MAX_FILENAME:
        stem = stem[: max(1, _MAX_FILENAME - len(ext) - 1)]
    return f"{stem}.{ext}" if ext else stem


def _disposition_filename(header: str | None) -> str:
    if not header:
        return ""
    msg = Message()
    msg["content-disposition"] = header
    try:
        return msg.get_filename() or ""
    except (ValueError, TypeError, LookupError):
        return ""


def _select(resources: list[dict[str, Any]], ids: list[str] | None) -> list[dict[str, Any]]:
    if ids is None:
        return resources
    by_id = {r["id"]: r for r in resources}
    missing = [i for i in ids if i not in by_id]
    if missing:
        raise ValueError(f"Unknown resource id(s): {', '.join(missing)}. List them with `piazza resources <class>`.")
    seen: set[str] = set()
    return [by_id[i] for i in ids if not (i in seen or seen.add(i))]


def download_resources(
    ref: str,
    out_dir: Path,
    *,
    ids: list[str] | None = None,
    section: str | None = None,
    overwrite: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Download file resources (all, or the given ids) into out_dir. Links and text are reported, not fetched."""
    cfg = cfg or load_config()

    def _go(c: PiazzaClient) -> dict[str, Any]:
        cls, items = _fetch_listing(c, ref, cfg, section)
        chosen = _select(items, ids)
        out_dir.mkdir(parents=True, exist_ok=True)
        root = out_dir.resolve()
        used: set[str] = set()
        results: list[dict[str, Any]] = []
        for r in chosen:
            entry: dict[str, Any] = {"id": r["id"], "title": r["title"], "type": r["type"], "section": r["section_title"]}
            if r["type"] != "file":
                entry.update(status="skipped", reason=f"{r['type']} resource (not a file)", url=r["url"])
                results.append(entry)
                continue
            with c.stream_get(c.resource_download_path(cls["id"], r["id"])) as response:
                name = safe_filename(
                    _disposition_filename(response.headers.get("content-disposition")) or r["filename"] or r["title"],
                    r["id"],
                )
                if name.lower() in used:
                    stem, dot, ext = name.rpartition(".")
                    name = f"{stem} ({r['id']}).{ext}" if dot else f"{name} ({r['id']})"
                used.add(name.lower())
                target = (root / name).resolve()
                if target.parent != root:
                    raise PiazzaError(f"Refusing to write outside the output directory for resource {r['id']}.")
                entry["path"] = str(target)
                if target.exists() and not overwrite:
                    entry.update(status="exists", bytes=target.stat().st_size)
                    results.append(entry)
                    continue
                fd, tmp_name = tempfile.mkstemp(prefix=".piazza-", suffix=".part", dir=root)
                size = 0
                try:
                    with os.fdopen(fd, "wb") as fh:
                        for chunk in response.iter_bytes():
                            fh.write(chunk)
                            size += len(chunk)
                    os.chmod(tmp_name, 0o666 & ~_current_umask())
                    os.replace(tmp_name, target)
                except BaseException:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
            entry.update(status="downloaded", bytes=size)
            results.append(entry)
        counts = {s: sum(1 for x in results if x["status"] == s) for s in ("downloaded", "exists", "skipped")}
        return {"class_alias": cls["alias"], "class_id": cls["id"], "out_dir": str(root), **counts, "results": results}

    if client is not None:
        return _go(client)
    with PiazzaClient.from_config(cfg) as c:
        return _go(c)
