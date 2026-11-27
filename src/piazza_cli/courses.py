"""Course listing, friendly alias resolution, and class info helpers."""

from __future__ import annotations

from typing import Any

import httpx

from piazza_cli.client import PiazzaClient, PiazzaError
from piazza_cli.config import AuthError, Config, load_config
from piazza_cli.formatting import html_to_text, make_class_alias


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

        return {
            **cls,
            "description": html_to_text(raw.get("course_description")),
            "syllabus": html_to_text(raw.get("syllabus")),
            "office_hours": html_to_text(raw.get("office_hours")),
            "general_info": html_to_text(raw.get("general_info")),
            "start_date": raw.get("start_date"),
            "end_date": raw.get("end_date"),
            "staff": staff,
        }

    if client is not None:
        return _fetch(client)
    with PiazzaClient.from_config(cfg) as c:
        return _fetch(c)
