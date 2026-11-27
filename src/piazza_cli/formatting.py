"""Shared formatting, HTML conversion, alias generation, and target parsing helpers."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>[\s\S]*?</\1>", re.I)
PIAZZA_POST_URL_RE = re.compile(
    r"^/class/([A-Za-z0-9_-]+)(?:/post/(\d+))?/?$",
    re.I,
)
BLOCK_END_RE = re.compile(r"<br\s*/?>|</p>|</div>|</li>|</tr>|</h[1-6]>|</blockquote>|</pre>", re.I)
CODE_BLOCK_RE = re.compile(r"<pre[^>]*>([\s\S]*?)</pre>", re.I)
LINK_RE = re.compile(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>', re.I)
LIST_ITEM_RE = re.compile(r"<li[^>]*>", re.I)


def _replace_link(match: re.Match[str]) -> str:
    raw_href = match.group(1).strip()
    raw_inner = re.sub(r"<[^>]+>", "", match.group(2)).strip()
    decoded_href = html.unescape(raw_href).strip()
    if not decoded_href or decoded_href.lower().startswith("javascript:"):
        return raw_inner
    if not raw_inner or html.unescape(raw_inner).strip() == decoded_href:
        return raw_href
    return f"{raw_inner} ({raw_href})"


def html_to_text(raw: str | None) -> str:
    """Convert Piazza HTML post/comment content into clean plain text, preserving links."""
    if not raw:
        return ""
    text = SCRIPT_STYLE_RE.sub("", raw)
    text = CODE_BLOCK_RE.sub(lambda m: f"\n```\n{m.group(1).strip()}\n```\n", text)
    text = LINK_RE.sub(_replace_link, text)
    text = LIST_ITEM_RE.sub("\n- ", text)
    text = BLOCK_END_RE.sub("\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = [line.rstrip() for line in text.splitlines()]
    collapsed = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", collapsed).strip()


def text_to_piazza_html(text: str, *, raw_html: bool = False) -> str:
    """Convert plain text into Piazza-compatible HTML paragraphs unless raw_html=True."""
    if raw_html:
        return (text or "").strip()
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if not cleaned:
        return ""
    paragraphs = re.split(r"\n\s*\n", cleaned)
    parts: list[str] = []
    for para in paragraphs:
        escaped = html.escape(para).replace("\n", "<br/>")
        parts.append(f"<p>{escaped}</p>")
    return "".join(parts)


def make_class_alias(course_number: str | None, name: str | None, nid: str) -> str:
    """Build a short, readable, lowercase alias from a Piazza course number or name."""
    source = (course_number or "").strip() or (name or "").strip() or nid
    tokens = [ch.lower() for ch in source if ch.isalnum()]
    alias = "".join(tokens)
    return alias or nid.lower()


def post_url(nid: str, nr: int | str, base_url: str = "https://piazza.com") -> str:
    return f"{base_url.rstrip('/')}/class/{nid}/post/{nr}"


def _safe_url_for_error(raw: str) -> str:
    parsed = urlparse(raw)
    if parsed.scheme and parsed.hostname:
        return f"{parsed.scheme}://{parsed.hostname}{parsed.path}"
    return "<invalid URL>"


@dataclass(frozen=True)
class PostTarget:
    class_ref: str
    cid: str
    is_nid: bool = False


def parse_post_target(target: str, class_override: str | None = None) -> PostTarget:
    """Parse a post target from:
    - https://piazza.com/class/<nid>/post/<cid>
    - https://piazza.com/class/<nid>?cid=<cid>
    - <alias>/<cid> or <nid>/<cid>
    - <cid> (requires class_override)
    """
    raw = (target or "").strip()
    if not raw:
        raise ValueError("Post target cannot be empty.")

    # Full URL form
    if "://" in raw:
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("https", "http") or not parsed.hostname:
            raise ValueError(
                f"Could not parse Piazza post URL ({_safe_url_for_error(raw)}). "
                "Expected https://piazza.com/class/<nid>/post/<cid> or https://piazza.com/class/<nid>?cid=<cid>."
            )
        match = PIAZZA_POST_URL_RE.match(parsed.path)
        if not match:
            raise ValueError(
                f"Could not parse Piazza post URL ({_safe_url_for_error(raw)}). "
                "Expected https://piazza.com/class/<nid>/post/<cid> or https://piazza.com/class/<nid>?cid=<cid>."
            )
        nid = match.group(1)
        cid = match.group(2)
        if not cid:
            qs_cids = parse_qs(parsed.query).get("cid") or []
            cid = qs_cids[0].strip().lstrip("@#") if qs_cids else ""
        if not cid:
            raise ValueError(
                f"Piazza URL is missing a post number ({_safe_url_for_error(raw)}). "
                "Expected /class/<nid>/post/<cid> or /class/<nid>?cid=<cid>."
            )
        if class_override is not None:
            raise ValueError("Do not pass --class when targeting a full Piazza URL.")
        return PostTarget(class_ref=nid, cid=cid, is_nid=True)

    # Shorthand <class>/<cid>
    if "/" in raw:
        cls_part, cid_part = raw.rsplit("/", 1)
        cls_part = cls_part.strip()
        cid_part = cid_part.strip().lstrip("@#")
        if not cls_part or not cid_part:
            raise ValueError(f"Invalid post target {raw!r}. Expected <class>/<post_number>.")
        if class_override is not None:
            raise ValueError(f"Specify class either in {raw!r} or via --class, not both.")
        return PostTarget(class_ref=cls_part, cid=cid_part, is_nid=False)

    # Bare post number/id with --class
    cid_clean = raw.lstrip("@#").strip()
    if not cid_clean:
        raise ValueError(f"Invalid post number {raw!r}.")
    if not class_override or not class_override.strip():
        raise ValueError(
            f"Missing class for post {raw!r}. Pass <class>/{cid_clean}, a full Piazza URL, or --class <class>."
        )
    return PostTarget(class_ref=class_override.strip(), cid=cid_clean, is_nid=False)
