"""Course resources (the class page "Resources" tab): listing and downloading files."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from piazza_cli.client import PiazzaClient, PiazzaError, sanitize_http_error
from piazza_cli.config import Config, load_config
from piazza_cli.courses import resolve_class
from piazza_cli.formatting import html_to_text

_RESOURCES_VAR_RE = re.compile(r"\bvar\s+RESOURCES\s*=\s*")
_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_WINDOWS_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"{dev}{n}" for dev in ("com", "lpt") for n in [*map(str, range(1, 10)), "\u00b9", "\u00b2", "\u00b3"]),
    }
)
_EDGE_RE = re.compile(r"^[\s.]+|[\s.]+$")
_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]")
# Bytes, not characters: most filesystems cap a name at 255 bytes; leave room for a dedup suffix.
_MAX_FILENAME_BYTES = 180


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
    try:
        parsed = urlparse(text)
        ok = parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        return ""
    return text if ok else ""


def _clean_strings(record: dict[str, Any]) -> dict[str, Any]:
    """Replace lone surrogates so JSON output can always be encoded."""
    return {
        k: v.encode("utf-8", "replace").decode("utf-8") if isinstance(v, str) else v for k, v in record.items()
    }


def resource_download_path(nid: str, resource_id: str) -> str:
    return f"/class_profile/get_resource/{quote(nid, safe='')}/{quote(resource_id, safe='')}"


def summarize_resources(
    nid: str,
    raw: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    base_url: str,
) -> list[dict[str, Any]]:
    """Normalize raw resource records, ordered by section and then by the staff's ordering."""
    sections = _sections(raw)
    section_titles = {str(s["name"]): str(s.get("title") or s["name"]) for s in sections}
    section_rank = {str(s["name"]): i for i, s in enumerate(sections)}
    order_rank: dict[str, int] = {}
    for s in sections:
        ordering = s.get("ordering")
        if isinstance(ordering, list):
            for i, rid in enumerate(ordering):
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
            url = base_url.rstrip("/") + resource_download_path(nid, rid)
            text = ""
        elif rtype == "link":
            url, text = _http_url(content), ""
        else:
            url, text = "", html_to_text(content) if isinstance(content, str) else ""
        out.append(
            _clean_strings({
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
            })
        )
    out.sort(
        key=lambda x: (
            section_rank.get(x["section"], len(section_rank)),
            order_rank.get(x["id"], 1 << 30),
            str(x["created"] or ""),
        )
    )
    return out


def _filter_section(
    resources: list[dict[str, Any]], section: str | None, configured: list[tuple[str, str]] | None = None
) -> list[dict[str, Any]]:
    """Filter by section name/title. Configured sections match even when they have no items yet."""
    if section is None:
        return resources
    needle = section.strip().lower()
    if not needle:
        raise ValueError("--section cannot be empty.")
    known = {(r["section"], r["section_title"]) for r in resources} | set(configured or [])
    exact = {name for name, title in known if needle in (name.lower(), title.lower())}
    matched = exact or {name for name, title in known if needle in name.lower() or needle in title.lower()}
    if not matched:
        titles = sorted({title for _, title in known if title})
        raise ValueError(f"No resource section matches {section!r}. Sections: {', '.join(titles) or '(none)'}.")
    return [r for r in resources if r["section"] in matched]


def _fetch_listing(
    c: PiazzaClient, ref: str, cfg: Config
) -> tuple[dict[str, Any], list[dict[str, Any]], list[tuple[str, str]]]:
    cls, raw = resolve_class(ref, client=c, cfg=cfg)
    page = c.get_page(course_page_path(raw))
    items = summarize_resources(cls["id"], raw, parse_resources_html(page), base_url=c.base_url)
    configured = [(str(s["name"]), str(s.get("title") or s["name"])) for s in _sections(raw)]
    return cls, items, configured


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
        cls, items, configured = _fetch_listing(c, ref, cfg)
        items = _filter_section(items, section, configured)
        return {"class_alias": cls["alias"], "class_id": cls["id"], "count": len(items), "resources": items}

    if client is not None:
        return _go(client)
    with PiazzaClient.from_config(cfg) as c:
        return _go(c)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    return text.encode("utf-8")[: max(0, max_bytes)].decode("utf-8", errors="ignore")


def _split_ext(name: str) -> tuple[str, str]:
    stem, dot, ext = name.rpartition(".")
    if dot and stem and 0 < len(ext) <= 10 and ext.isalnum():
        return stem, f".{ext}"
    return name, ""


def _compose(stem: str, suffix: str, ext: str) -> str:
    budget = _MAX_FILENAME_BYTES - len(suffix.encode("utf-8")) - len(ext.encode("utf-8"))
    stem = _truncate_utf8(stem, budget).rstrip(" .") or "_"
    # Windows reserves device names (CON, COM1, ...) even with an extension; check the final name.
    if f"{stem}{suffix}".split(".")[0].rstrip(" ").casefold() in _WINDOWS_RESERVED:
        stem = _truncate_utf8(f"_{stem}", budget).rstrip(" .")
    return f"{stem}{suffix}{ext}"


def _key(name: str) -> str:
    """Collision key: macOS/Windows treat Unicode-equivalent and case-variant names as the same file."""
    return unicodedata.normalize("NFC", name).casefold()


def safe_filename(name: str, fallback: str) -> str:
    """Make a single, cross-platform-safe file name (no directories, no reserved names, bounded bytes)."""
    name = unicodedata.normalize("NFC", name.encode("utf-8", "replace").decode("utf-8"))
    fallback = fallback.encode("utf-8", "replace").decode("utf-8")
    base = _EDGE_RE.sub("", _UNSAFE_FILENAME_RE.sub("_", name.replace("\\", "/").rsplit("/", 1)[-1]))
    if not base:
        base = _EDGE_RE.sub("", _UNSAFE_FILENAME_RE.sub("_", fallback.replace("\\", "/").replace("/", "_")))
    if not base:
        base = "resource"
    stem, ext = _split_ext(base)
    return _compose(stem, "", ext)


def assign_filenames(resources: list[dict[str, Any]]) -> dict[str, str]:
    """Map each file resource id to a unique local file name.

    Names depend only on the full class listing (not on which resources are selected or how staff
    order them): among resources sharing a name, the earliest-created keeps the plain name and the
    rest get an ID suffix. Two resources never share a path.
    """
    files = sorted(
        (r for r in resources if r["type"] == "file"), key=lambda r: (str(r.get("created") or ""), r["id"])
    )
    bases = {r["id"]: safe_filename(r["filename"] or r["title"], r["id"]) for r in files}
    used = {_key(n) for n in bases.values()}
    names: dict[str, str] = {}
    claimed: set[str] = set()
    for r in files:
        base = bases[r["id"]]
        if _key(base) not in claimed:
            names[r["id"]] = base
            claimed.add(_key(base))
            continue
        stem, ext = _split_ext(base)
        tag = _ID_SAFE_RE.sub("_", r["id"])[:40] or "dup"
        n = 1
        candidate = _compose(stem, f" ({tag})", ext)
        while _key(candidate) in used:
            n += 1
            candidate = _compose(stem, f" ({tag}-{n})", ext)
        used.add(_key(candidate))
        claimed.add(_key(candidate))
        names[r["id"]] = candidate
    return names


def _select(resources: list[dict[str, Any]], ids: list[str] | None, all_ids: set[str], section: str | None) -> list[dict[str, Any]]:
    if ids is None:
        return resources
    by_id = {r["id"]: r for r in resources}
    missing = [i for i in ids if i not in by_id]
    if missing:
        hint = ""
        if section is not None and any(i in all_ids for i in missing):
            hint = f" (some exist but are outside section {section!r})"
        raise ValueError(
            f"Unknown resource id(s): {', '.join(missing)}{hint}. List them with `piazza resources <class>`."
        )
    seen: set[str] = set()
    return [by_id[i] for i in ids if not (i in seen or seen.add(i))]


def _current_umask() -> int:
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


def _publish(tmp_name: str, target: Path, *, overwrite: bool) -> bool:
    """Move a finished temp file into place. Without overwrite, never replace an existing entry (atomic)."""
    if overwrite:
        os.replace(tmp_name, target)
        return True
    if sys.platform == "win32":
        try:
            os.rename(tmp_name, target)  # fails if target exists
        except FileExistsError:
            return False
        return True
    try:
        os.link(tmp_name, target)  # fails if target exists, including a dangling symlink
    except FileExistsError:
        return False
    except OSError:
        # Filesystem without hard links (e.g. FAT/exFAT): reserve the name exclusively, then fill it.
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            return False
        os.close(fd)
        try:
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(target)  # never leave an empty placeholder that later reads as "exists"
            except OSError:
                pass
            raise
        return True
    os.unlink(tmp_name)
    return True


def _fs_text(path: Path) -> str:
    """Path as printable text (non-UTF-8 bytes in local paths would break JSON output)."""
    return os.fsdecode(path).encode("utf-8", "replace").decode("utf-8")


def _looks_like_html(response: httpx.Response) -> bool:
    ctype = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return ctype in ("text/html", "application/xhtml+xml")


def _download_one(c: PiazzaClient, nid: str, r: dict[str, Any], root: Path, name: str, overwrite: bool) -> dict[str, Any]:
    target = root / name  # never resolved: an existing symlink is replaced, not followed
    entry: dict[str, Any] = {"path": _fs_text(target)}
    dir_conflict = {**entry, "status": "failed", "reason": "A directory already exists at this path."}
    if os.path.isdir(target) and not os.path.islink(target):
        return dir_conflict
    # A zero-byte regular file is a leftover from an interrupted run (no resource is empty): refetch it.
    leftover = os.path.isfile(target) and not os.path.islink(target) and os.path.getsize(target) == 0
    if os.path.lexists(target) and not overwrite and not leftover:
        return {**entry, "status": "exists"}
    with c.stream_get(resource_download_path(nid, r["id"]), forbidden_is_auth=False) as response:
        # An HTML body is only trusted as the file when it is named .html AND served as a named file.
        served_as_file = "filename" in response.headers.get("content-disposition", "").lower()
        if _looks_like_html(response) and not (name.lower().endswith((".htm", ".html")) and served_as_file):
            raise PiazzaError(
                "Piazza returned a web page instead of the file (no access, or the session expired)."
            )
        fd, tmp_name = tempfile.mkstemp(prefix=".piazza-", suffix=".part", dir=root)
        size = 0
        try:
            with os.fdopen(fd, "wb") as fh:
                for chunk in response.iter_bytes():
                    fh.write(chunk)
                    size += len(chunk)
            if os.name != "nt":
                try:
                    os.chmod(tmp_name, 0o666 & ~_current_umask())
                except OSError:
                    pass  # e.g. FAT/exFAT/SMB mounts that reject chmod
            published = _publish(tmp_name, target, overwrite=overwrite or leftover)
        finally:
            if os.path.lexists(tmp_name):
                os.unlink(tmp_name)
    if not published:
        if os.path.isdir(target) and not os.path.islink(target):
            return dir_conflict
        return {**entry, "status": "exists"}
    return {**entry, "status": "downloaded", "bytes": size}


def download_resources(
    ref: str,
    out_dir: Path | None = None,
    *,
    ids: list[str] | None = None,
    section: str | None = None,
    overwrite: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Download file resources (all, or the given ids) into out_dir (default ./<alias>-resources).

    Links and text resources are reported, not fetched. A failure on one file is recorded and the rest
    continue; an auth failure stops the batch.
    """
    cfg = cfg or load_config()

    def _go(c: PiazzaClient) -> dict[str, Any]:
        cls, all_items, configured = _fetch_listing(c, ref, cfg)
        names = assign_filenames(all_items)
        chosen = _select(_filter_section(all_items, section, configured), ids, {r["id"] for r in all_items}, section)
        target_dir = out_dir if out_dir is not None else Path.cwd() / f"{safe_filename(cls['alias'], cls['id'])}-resources"
        target_dir.mkdir(parents=True, exist_ok=True)
        root = target_dir.resolve()
        results: list[dict[str, Any]] = []
        for r in chosen:
            entry: dict[str, Any] = {"id": r["id"], "title": r["title"], "type": r["type"], "section": r["section_title"]}
            if r["type"] != "file":
                entry.update(status="skipped", reason=f"{r['type']} resource (not a file)", url=r["url"])
            else:
                try:
                    entry.update(_download_one(c, cls["id"], r, root, names[r["id"]], overwrite))
                except PiazzaError as exc:
                    entry.update(status="failed", reason=str(exc))
                except httpx.HTTPError as exc:
                    entry.update(status="failed", reason=f"Network error: {sanitize_http_error(exc)}")
                except OSError as exc:
                    entry.update(status="failed", reason=f"Could not write file: {exc.strerror or exc}")
            results.append(entry)
        counts = {s: sum(1 for x in results if x["status"] == s) for s in ("downloaded", "exists", "skipped", "failed")}
        return {"class_alias": cls["alias"], "class_id": cls["id"], "out_dir": _fs_text(root), **counts, "results": results}

    if client is not None:
        return _go(client)
    with PiazzaClient.from_config(cfg) as c:
        return _go(c)
