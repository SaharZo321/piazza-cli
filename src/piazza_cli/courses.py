"""Course listing, friendly alias resolution, and class info helpers."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from piazza_cli.client import PiazzaClient, PiazzaError
from piazza_cli.config import AuthError, Config, DEFAULT_BASE_URL, load_config, url_origin
from piazza_cli.formatting import html_to_text, make_class_alias

_CLASS_URL_RE = re.compile(r"^/class/([A-Za-z0-9_-]+)(?:/.*)?$")
_NID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_DEFAULT_PIAZZA_ORIGINS = frozenset(
    {
        ("https", "piazza.com", 443),
        ("https", "www.piazza.com", 443),
    }
)


def _network_role(network: dict[str, Any], my_uid: str | None) -> str:
    prof_hash = network.get("prof_hash")
    if my_uid and isinstance(prof_hash, dict) and my_uid in prof_hash:
        return "instructor"
    return "student"


def _assign_aliases(
    networks: list[dict[str, Any]],
    custom_aliases: dict[str, str],
) -> dict[str, str]:
    """Return mapping of nid -> primary display alias.

    Custom aliases take precedence. Active classes are processed before inactive
    classes so an active class always receives the clean bare alias (e.g. `cs101`),
    and every displayed alias is guaranteed unique and round-trips to its class.
    """
    all_nids_lower = {
        str(n["id"]).lower() for n in networks if isinstance(n, dict) and n.get("id")
    }
    nid_to_custom: dict[str, str] = {}
    valid_custom_keys: set[str] = set()
    for alias, nid in custom_aliases.items():
        alias_lower = alias.lower()
        # Never display a saved custom alias that collides with another class's Piazza network ID.
        if alias_lower in all_nids_lower and alias_lower != nid.lower():
            continue
        valid_custom_keys.add(alias_lower)
        nid_to_custom.setdefault(nid, alias_lower)

    # Reserve valid custom aliases AND all enrolled network IDs so a generated alias can never
    # collide with another class's Piazza ID (which resolve_class checks first).
    used: set[str] = valid_custom_keys | all_nids_lower
    result: dict[str, str] = {}

    # Process active networks before inactive ones regardless of Piazza's return order.
    ordered = sorted(
        (n for n in networks if isinstance(n, dict) and n.get("id")),
        key=lambda n: 0 if str(n.get("status", "active")).lower() == "active" else 1,
    )

    for net in ordered:
        nid = str(net["id"])
        if nid in nid_to_custom:
            result[nid] = nid_to_custom[nid]
            continue
        base = make_class_alias(net.get("course_number"), net.get("name"), nid)
        candidate = base
        if candidate in used:
            term = "".join(ch.lower() for ch in str(net.get("term") or "") if ch.isalnum())
            candidate = f"{base}-{term}" if term else f"{base}-{nid[:4].lower()}"
        counter = 2
        while candidate in used:
            candidate = f"{base}-{counter}"
            counter += 1
        used.add(candidate)
        result[nid] = candidate

    return result


def summarize_networks(
    status: dict[str, Any],
    *,
    custom_aliases: dict[str, str] | None = None,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    """Convert user.status networks into clean, structured class records."""
    my_uid = str(status.get("id") or "") or None
    raw_networks = status.get("networks") or []
    if not isinstance(raw_networks, list):
        return []

    alias_map = _assign_aliases(raw_networks, custom_aliases or {})
    classes: list[dict[str, Any]] = []
    for net in raw_networks:
        if not isinstance(net, dict) or not net.get("id"):
            continue
        nid = str(net["id"])
        active = str(net.get("status", "active")).lower() == "active"
        if not include_inactive and not active:
            continue
        classes.append(
            {
                "id": nid,
                "alias": alias_map.get(nid, nid),
                "course_number": (net.get("course_number") or "").strip(),
                "name": (net.get("name") or "").strip(),
                "term": (net.get("term") or "").strip(),
                "role": _network_role(net, my_uid),
                "active": active,
                "folders": list(net.get("folders") or []),
            }
        )
    return classes


def list_classes(
    *,
    include_inactive: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    cfg = cfg or load_config()
    if client is not None:
        status = client.user_status()
        return summarize_networks(status, custom_aliases=cfg.aliases, include_inactive=include_inactive)
    with PiazzaClient.from_config(cfg) as c:
        status = c.user_status()
        return summarize_networks(status, custom_aliases=cfg.aliases, include_inactive=include_inactive)


def resolve_class(
    ref: str,
    *,
    exact_nid_only: bool = False,
    allow_partial: bool = True,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
    status: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve a class reference (custom alias, displayed alias, Piazza nid, course number, or partial name).

    When `exact_nid_only=True` (e.g. from a Piazza URL), resolves strictly by exact Piazza network ID.
    Returns (class_summary, raw_network_dict).
    """
    query = (ref or "").strip()
    if not query:
        raise ValueError("Class reference cannot be empty.")

    cfg = cfg or load_config()
    if status is None:
        if client is not None:
            status = client.user_status()
        else:
            with PiazzaClient.from_config(cfg) as c:
                status = c.user_status()

    raw_networks = [n for n in (status.get("networks") or []) if isinstance(n, dict) and n.get("id")]
    raw_by_id = {str(n["id"]): n for n in raw_networks}
    all_classes = summarize_networks(status, custom_aliases=cfg.aliases, include_inactive=True)

    q_lower = query.lower()

    # Exact network ID only (for full Piazza URLs)
    if exact_nid_only:
        for cls in all_classes:
            if cls["id"] == query or cls["id"].lower() == q_lower:
                return cls, raw_by_id[cls["id"]]
        raise ValueError(f"Class ID {ref!r} not found in your enrolled Piazza classes.")

    # 1. Exact Piazza network ID always takes precedence over aliases
    for cls in all_classes:
        if cls["id"].lower() == q_lower:
            return cls, raw_by_id[cls["id"]]

    # 2. Explicit custom alias
    if q_lower in cfg.aliases:
        target_nid = cfg.aliases[q_lower]
        for cls in all_classes:
            if cls["id"] == target_nid:
                return cls, raw_by_id[target_nid]

    # 3. Exact displayed alias (guarantees every alias shown by `piazza classes --all` round-trips)
    for cls in all_classes:
        if cls["alias"].lower() == q_lower:
            return cls, raw_by_id[cls["id"]]

    # 4. Exact normalized course number
    q_alnum = "".join(ch.lower() for ch in query if ch.isalnum())
    if q_alnum:
        num_matches = [
            cls for cls in all_classes if make_class_alias(cls["course_number"], None, "") == q_alnum
        ]
        if len(num_matches) == 1:
            hit = num_matches[0]
            return hit, raw_by_id[hit["id"]]
        if len(num_matches) > 1:
            active_hits = [c for c in num_matches if c["active"]]
            if len(active_hits) == 1:
                hit = active_hits[0]
                return hit, raw_by_id[hit["id"]]
            options = ", ".join(f"{c['alias']} ({c['term'] or c['id']})" for c in num_matches)
            raise ValueError(f"Ambiguous class {ref!r}. Matches: {options}. Use the full alias or Piazza ID.")

    # 5. Partial match on course number or name
    if allow_partial:
        partial = [
            cls
            for cls in all_classes
            if q_lower in cls["name"].lower() or q_lower in cls["course_number"].lower()
        ]
        if len(partial) == 1:
            hit = partial[0]
            return hit, raw_by_id[hit["id"]]
        if len(partial) > 1:
            active_partial = [c for c in partial if c["active"]]
            if len(active_partial) == 1:
                hit = active_partial[0]
                return hit, raw_by_id[hit["id"]]
            options = ", ".join(f"{c['alias']} ({c['course_number'] or c['name']})" for c in partial)
            raise ValueError(f"Ambiguous class {ref!r}. Matches: {options}.")

    if not allow_partial:
        raise ValueError(
            f"Class {ref!r} did not match an exact alias, course number, or Piazza ID. "
            "Run `piazza classes` and pass an exact alias or Piazza ID."
        )
    raise ValueError(f"Class {ref!r} not found. Run `piazza classes` to see enrolled classes.")


def get_class_info(
    ref: str,
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Return class info: description, syllabus, office hours, general info, folders, and staff."""
    cfg = cfg or load_config()

    def _fetch(c: PiazzaClient) -> dict[str, Any]:
        cls, raw = resolve_class(ref, client=c, cfg=cfg)
        nid = cls["id"]

        prof_hash = raw.get("prof_hash") or {}
        staff_ids = list(prof_hash.keys()) if isinstance(prof_hash, dict) else []
        staff: list[dict[str, Any]] = []
        if staff_ids:
            try:
                users = c.get_users(nid, staff_ids)
            except AuthError:
                raise
            except (PiazzaError, httpx.HTTPError):
                users = []
            for u in users:
                if not isinstance(u, dict):
                    continue
                staff.append(
                    {
                        "id": u.get("id"),
                        "name": u.get("name") or "",
                        "role": u.get("role") or "instructor",
                        "email": u.get("email") or "",
                    }
                )

        names = _staff_names(raw, staff)
        office_hours = _office_hours_entries(raw.get("office_hours"), names)
        general_raw = raw.get("general_information")
        if general_raw in (None, "", [], {}):
            general_raw = raw.get("general_info")
        return {
            **cls,
            "description": _rich_text(raw.get("course_description")),
            "syllabus": _rich_text(raw.get("syllabus")),
            "office_hours": _office_hours_text(raw.get("office_hours"), office_hours),
            "office_hours_entries": office_hours,
            "general_info": _rich_text(general_raw),
            "start_date": raw.get("start_date"),
            "end_date": raw.get("end_date"),
            "staff": staff,
        }

    if client is not None:
        return _fetch(client)
    with PiazzaClient.from_config(cfg) as c:
        return _fetch(c)


def _rich_text(value: Any) -> str:
    """Convert a Piazza rich-text field to plain text.

    Most fields are HTML strings, but some classes return lists of sections
    (e.g. ``general_information``) or dicts. Never crash on an unexpected shape.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return html_to_text(value)
    if isinstance(value, list):
        parts = [_rich_text(item) for item in value]
        return "\n\n".join(p for p in parts if p)
    if isinstance(value, dict):
        title = value.get("title") or value.get("name") or value.get("subject")
        body = value.get("content") or value.get("text") or value.get("body") or value.get("value")
        if title is not None or body is not None:
            title_text = _rich_text(title)
            body_text = _rich_text(body)
            return "\n".join(p for p in (title_text, body_text) if p)
        parts = [_rich_text(v) for v in value.values()]
        return "\n\n".join(p for p in parts if p)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _staff_names(raw: dict[str, Any], staff: list[dict[str, Any]]) -> dict[str, str]:
    names: dict[str, str] = {}
    profs = raw.get("profs")
    if isinstance(profs, list):
        for p in profs:
            if isinstance(p, dict) and p.get("id") and p.get("name"):
                names[str(p["id"])] = str(p["name"])
    for s in staff:
        if s.get("id") and s.get("name"):
            names[str(s["id"])] = str(s["name"])
    return names


def _office_hours_entries(value: Any, names: dict[str, str]) -> list[dict[str, str]]:
    """Parse Piazza's structured office hours (``{user_id: {"time", "location"}}``)."""
    if not isinstance(value, dict):
        return []
    entries: list[dict[str, str]] = []
    for uid, slot in value.items():
        if isinstance(slot, dict):
            time = _rich_text(slot.get("time"))
            location = _rich_text(slot.get("location"))
        else:
            time, location = _rich_text(slot), ""
        if not time and not location:
            continue
        entries.append({"id": str(uid), "name": names.get(str(uid), ""), "time": time, "location": location})
    return entries


def _office_hours_text(value: Any, entries: list[dict[str, str]]) -> str:
    if not isinstance(value, dict):
        return _rich_text(value)
    lines: list[str] = []
    for e in entries:
        who = e["name"] or e["id"]
        detail = " | ".join(p for p in (e["time"], e["location"]) if p)
        lines.append(f"- {who}: {detail}")
    return "\n".join(lines)


def _safe_int(value: Any, default: int, *, field: str) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise PiazzaError(f"Unexpected non-integer `{field}` in Piazza response.")
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise PiazzaError(f"Unexpected non-integer `{field}` in Piazza response.") from exc


def extract_class_nid(target: str, *, base_url: str = DEFAULT_BASE_URL) -> tuple[str, bool]:
    """Extract a Piazza class network ID from a permitted Piazza class URL or bare ID.

    Returns (nid, is_url). Raises ValueError on empty, off-origin, or malformed input.
    """
    if target is None or not target:
        raise ValueError("Class ID or URL cannot be empty.")
    if any(ch.isspace() for ch in target):
        raise ValueError("Class ID or URL cannot contain whitespace.")
    raw = target

    if "://" in raw:
        parsed = urlparse(raw)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ValueError("Invalid Piazza class URL (expected https://piazza.com/class/<nid>).")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Piazza class URL must not contain embedded credentials.")
        try:
            origin = url_origin(raw)
        except ValueError as exc:
            raise ValueError("Invalid Piazza class URL.") from exc
        allowed_origins = {url_origin(base_url)}
        if url_origin(base_url) in _DEFAULT_PIAZZA_ORIGINS:
            allowed_origins |= _DEFAULT_PIAZZA_ORIGINS
        if origin not in allowed_origins:
            raise ValueError(
                f"Class URL host {parsed.hostname!r} does not match the configured Piazza origin ({base_url})."
            )
        m = _CLASS_URL_RE.match(parsed.path or "")
        if not m:
            raise ValueError("Could not extract class ID from URL (expected /class/<nid>).")
        return m.group(1), True

    if "/" in raw:
        raise ValueError(
            "Invalid class target. Pass a bare Piazza class ID (from `piazza browse`) "
            "or a full https://piazza.com/class/<nid> URL."
        )
    if not _NID_RE.fullmatch(raw):
        raise ValueError(
            f"Invalid Piazza class ID {raw!r}. Pass a class ID (from `piazza browse`) or a Piazza class URL."
        )
    return raw, False


def _default_term_from_status(status: dict[str, Any]) -> str:
    networks = [n for n in (status.get("networks") or []) if isinstance(n, dict)]
    active_terms = [
        str(n.get("term") or "").strip()
        for n in networks
        if str(n.get("status") or "").lower() == "active" and str(n.get("term") or "").strip()
    ]
    if active_terms:
        return Counter(active_terms).most_common(1)[0][0]
    now = datetime.now(timezone.utc)
    if now.month <= 5:
        season = "Spring"
    elif now.month <= 7:
        season = "Summer"
    else:
        season = "Fall"
    return f"{season} {now.year}"


def _school_record_from_item(item: dict[str, Any], fallback_name: str) -> dict[str, str]:
    raw_emails = item.get("emails")
    emails = (
        [str(e).strip() for e in raw_emails if e is not None and str(e).strip()]
        if isinstance(raw_emails, list)
        else []
    )
    email_pat = str(item.get("email") or "").strip() or (emails[0] if emails else "")
    if not email_pat:
        raise PiazzaError("Selected Piazza school has no email domain pattern.")
    return {
        "id": str(item.get("id") or "").strip(),
        "name": str(item.get("raw_name") or item.get("name") or fallback_name).strip(),
        "email": email_pat,
    }


def _lookup_school_by_query(
    client: PiazzaClient,
    query: str,
    *,
    allow_ambiguous_first: bool = False,
) -> dict[str, str]:
    q = query.strip()
    q_lower = q.lower()
    res = client.filter_schools(q)
    items = [x for x in (res.get("list") or []) if isinstance(x, dict)]
    if not items:
        raise ValueError(f"No Piazza school found matching {q!r}.")

    exact_matches: list[dict[str, Any]] = []
    for item in items:
        raw_name = str(item.get("raw_name") or "").strip().lower()
        disp_name = str(item.get("name") or "").strip().lower()
        email_pat = str(item.get("email") or "").strip().lower()
        sid = str(item.get("id") or "").strip().lower()
        raw_emails = item.get("emails")
        emails = (
            [str(e).strip().lower() for e in raw_emails if e is not None and str(e).strip()]
            if isinstance(raw_emails, list)
            else []
        )
        if q_lower in (raw_name, disp_name, email_pat, sid) or q_lower in emails:
            exact_matches.append(item)

    if len(exact_matches) == 1:
        return _school_record_from_item(exact_matches[0], q)
    if len(exact_matches) > 1:
        if allow_ambiguous_first:
            return _school_record_from_item(exact_matches[0], q)
        opts = ", ".join(
            str(x.get("raw_name") or x.get("name") or x.get("email") or "").strip() for x in exact_matches[:5]
        )
        raise ValueError(f"Ambiguous school {q!r}. Matches: {opts}. Pass the exact school name or email domain.")

    if len(items) == 1 or allow_ambiguous_first:
        return _school_record_from_item(items[0], q)

    opts = ", ".join(str(x.get("raw_name") or x.get("name") or x.get("email") or "").strip() for x in items[:5])
    raise ValueError(f"Ambiguous school {q!r}. Matches: {opts}. Pass a more specific school name or email domain.")


def _resolve_school(
    client: PiazzaClient,
    status: dict[str, Any],
    school: str | None = None,
) -> dict[str, str]:
    if school is not None:
        if not school.strip():
            raise ValueError("`--school` cannot be empty.")
        return _lookup_school_by_query(client, school, allow_ambiguous_first=False)

    user_email = str(status.get("email") or "").strip()
    if user_email:
        try:
            found = client.find_school(user_email)
        except AuthError:
            raise
        except (PiazzaError, httpx.HTTPError):
            found = {}
        school_pat = str(found.get("school") or "").strip()
        if school_pat:
            return {
                "id": str(found.get("school_id") or "").strip(),
                "name": str(found.get("name") or school_pat).strip(),
                "email": school_pat,
            }

    seen_schools: set[str] = set()
    for net in status.get("networks") or []:
        if not isinstance(net, dict):
            continue
        net_school = str(net.get("school") or "").strip()
        if not net_school or net_school.lower() in seen_schools:
            continue
        seen_schools.add(net_school.lower())
        try:
            return _lookup_school_by_query(client, net_school, allow_ambiguous_first=True)
        except AuthError:
            raise
        except (ValueError, PiazzaError, httpx.HTTPError):
            continue

    raise ValueError("Could not determine your school automatically. Pass `--school <name-or-domain>`.")


def browse_classes(
    query: str,
    *,
    term: str | None = None,
    school: str | None = None,
    include_scraped: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Search available Piazza classes at your school (or another school)."""
    q = (query or "").strip()
    if not q:
        raise ValueError("Search query cannot be empty (pass a course number, keyword, or name).")

    cfg = cfg or load_config()

    def _fetch(c: PiazzaClient) -> dict[str, Any]:
        status = c.user_status()
        enrolled_ids = {
            str(n.get("id")).strip()
            for n in (status.get("networks") or [])
            if isinstance(n, dict) and str(n.get("id") or "").strip()
        }
        school_info = _resolve_school(c, status, school=school)
        resolved_term = (term or "").strip() or _default_term_from_status(status)
        raw = c.filter_classes(school_info["email"], resolved_term, q)
        items: list[dict[str, Any]] = []
        for entry in raw.get("list") or []:
            if not isinstance(entry, dict):
                continue
            entry_status = str(entry.get("status") or "").strip().lower()
            cid = str(entry.get("id") or "").strip()
            if not include_scraped and (entry_status == "scraped" or not cid):
                continue
            auto_join = str(entry.get("auto_join") or "").strip().lower()
            items.append(
                {
                    "id": cid,
                    "course_number": str(entry.get("course_number") or "").strip(),
                    "name": str(entry.get("course_name") or entry.get("name") or "").strip(),
                    "prof": str(entry.get("prof") or "").strip(),
                    "students": _safe_int(entry.get("cnt"), 0, field="cnt"),
                    "status": entry_status or "unknown",
                    "auto_join": auto_join,
                    "enrolled": bool(cid and cid in enrolled_ids),
                    "url": f"{c.base_url}/class/{cid}" if cid else None,
                }
            )
        return {
            "school": school_info,
            "term": resolved_term,
            "query": q,
            "total": _safe_int(raw.get("total"), len(items), field="total"),
            "count": len(items),
            "classes": items,
        }

    if client is not None:
        return _fetch(client)
    with PiazzaClient.from_config(cfg) as c:
        return _fetch(c)


def _scrub_secret(text: str, secret: str | None) -> str:
    if not secret:
        return text
    return text.replace(secret, "<redacted>")


def _scrub_value(value: Any, secret: str | None) -> Any:
    if not secret:
        return value
    if isinstance(value, str):
        return _scrub_secret(value, secret)
    if isinstance(value, list):
        return [_scrub_value(item, secret) for item in value]
    if isinstance(value, dict):
        return {
            (_scrub_secret(k, secret) if isinstance(k, str) else k): _scrub_value(v, secret)
            for k, v in value.items()
        }
    return value


def prepare_enroll(
    target: str,
    *,
    code: str | None = None,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Validate and build a network.join payload for student self-enrollment."""
    cfg = cfg or load_config()
    base_url = client.base_url if client is not None else cfg.base_url
    nid, _ = extract_class_nid(target, base_url=base_url)
    if code is not None and not code.strip():
        raise ValueError("Access code cannot be empty or whitespace.")
    access_code = code.strip() if code is not None else None

    def _build(c: PiazzaClient) -> dict[str, Any]:
        status = c.user_status()
        email = str(status.get("email") or "").strip()
        uid = str(status.get("id") or "").strip()
        if not email:
            raise PiazzaError("Could not determine your Piazza account email from user.status.")
        for net in status.get("networks") or []:
            if isinstance(net, dict) and str(net.get("id") or "") == nid:
                cname = net.get("name") or nid
                raise ValueError(f"Already enrolled in {cname} ({nid}).")
        params: dict[str, Any] = {
            "email": email,
            "nids": [nid],
            "nids_ta": [],
            "nids_prof": [],
            "codes": {nid: access_code} if access_code else {},
        }
        if uid:
            params["uid"] = uid
        return {
            "action": "enroll",
            "rpc_method": "network.join",
            "nid": nid,
            "email": email,
            "has_access_code": bool(access_code),
            "url": f"{c.base_url}/class/{nid}",
            "params": params,
        }

    if client is not None:
        return _build(client)
    with PiazzaClient.from_config(cfg) as c:
        return _build(c)


def execute_enroll(
    prepared: dict[str, Any],
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    nid = prepared["nid"]
    raw_codes = (prepared.get("params") or {}).get("codes") or {}
    access_code = str(raw_codes.get(nid) or "") if isinstance(raw_codes, dict) else ""

    def _send(c: PiazzaClient) -> dict[str, Any]:
        try:
            res = c.join_network(prepared["params"])
        except PiazzaError as exc:
            if access_code and access_code in str(exc):
                raise PiazzaError(_scrub_secret(str(exc), access_code)) from exc
            raise
        enrolled_cls: dict[str, Any] | None = None
        try:
            classes = list_classes(include_inactive=True, client=c, cfg=cfg)
            for item in classes:
                if item["id"] == nid:
                    enrolled_cls = item
                    break
        except (PiazzaError, AuthError, httpx.HTTPError):
            enrolled_cls = None
        safe_result = _scrub_value(res, access_code)
        return {
            "ok": True,
            "action": "enroll",
            "class_id": nid,
            "class_alias": enrolled_cls["alias"] if enrolled_cls else nid,
            "class_name": enrolled_cls["name"] if enrolled_cls else "",
            "term": enrolled_cls["term"] if enrolled_cls else "",
            "verified": enrolled_cls is not None,
            "url": prepared.get("url") or f"{c.base_url}/class/{nid}",
            "result": safe_result,
        }

    if client is not None:
        return _send(client)
    with PiazzaClient.from_config(cfg) as c:
        return _send(c)


def prepare_drop(
    class_ref: str,
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Resolve an enrolled class (exact ID, alias, course number, or URL) and build a network.drop payload."""
    cfg = cfg or load_config()
    base_url = client.base_url if client is not None else cfg.base_url
    if "://" in (class_ref or ""):
        nid, _ = extract_class_nid(class_ref, base_url=base_url)
        lookup_ref = nid
        exact_nid_only = True
    else:
        raw = (class_ref or "").strip()
        if not raw:
            raise ValueError("Class alias, ID, or URL is required.")
        lookup_ref = raw
        exact_nid_only = False

    def _build(c: PiazzaClient) -> dict[str, Any]:
        cls, _ = resolve_class(
            lookup_ref,
            client=c,
            cfg=cfg,
            exact_nid_only=exact_nid_only,
            allow_partial=False,
        )
        return {
            "action": "drop",
            "rpc_method": "network.drop",
            "nid": cls["id"],
            "class": cls,
            "params": {"nid": cls["id"]},
        }

    if client is not None:
        return _build(client)
    with PiazzaClient.from_config(cfg) as c:
        return _build(c)


def execute_drop(
    prepared: dict[str, Any],
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()

    def _send(c: PiazzaClient) -> dict[str, Any]:
        res = c.drop_network(prepared["nid"])
        cls = prepared["class"]
        return {
            "ok": True,
            "action": "drop",
            "class_id": cls["id"],
            "class_alias": cls["alias"],
            "class_name": cls["name"],
            "result": res,
        }

    if client is not None:
        return _send(client)
    with PiazzaClient.from_config(cfg) as c:
        return _send(c)
