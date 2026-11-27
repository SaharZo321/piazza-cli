"""Feed, search, full thread reading (with --keep-unread), and write operations."""

from __future__ import annotations

from typing import Any

import httpx

from piazza_cli.client import PiazzaClient, PiazzaError, sanitize_http_error
from piazza_cli.config import AuthError, Config, load_config
from piazza_cli.courses import resolve_class, summarize_networks
from piazza_cli.formatting import html_to_text, parse_post_target, post_url, text_to_piazza_html

VALID_FEED_FILTERS = frozenset({"all", "unread", "unanswered", "following", "instructors", "mine"})
_FEED_FILTER_API_MAP = {
    "unread": "unread",
    "unanswered": "unanswered",
    "following": "following",
    "instructors": "instructor_posts",
    "mine": "my_posts",
}
VALID_POST_TYPES = frozenset({"question", "note"})
ANONYMOUS_MAP = {
    "no": "no",
    "none": "no",
    "false": "no",
    "classmates": "stud",
    "stud": "stud",
    "students": "stud",
    "everyone": "full",
    "all": "full",
    "full": "full",
    "yes": "stud",
}


def normalize_anonymous(value: str, *, allow_full: bool = True) -> str:
    key = (value or "no").strip().lower()
    if key not in ANONYMOUS_MAP:
        choices = "no, classmates, everyone" if allow_full else "no, classmates"
        raise ValueError(f"Invalid --anonymous value {value!r}. Choose one of: {choices}.")
    mapped = ANONYMOUS_MAP[key]
    if mapped == "full" and not allow_full:
        raise ValueError(
            f"--anonymous {value!r} is not supported for this action (instructors can still see authors). "
            "Use --anonymous classmates or --anonymous no."
        )
    return mapped


def _is_anon_marker(val: Any) -> bool:
    if not val:
        return False
    return str(val).strip().lower() not in ("no", "none", "false", "0")


def _summarize_feed_item(
    item: dict[str, Any],
    *,
    cls: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    nr = item.get("nr")
    nid = cls["id"]
    tags = list(item.get("tags") or [])
    folders = list(item.get("folders") or [])
    item_type = str(item.get("type") or "")
    return {
        "class_alias": cls["alias"],
        "class_id": nid,
        "nr": nr,
        "id": item.get("id"),
        "type": item_type,
        "subject": html_to_text(item.get("subject")),
        "snippet": html_to_text(item.get("content_snipet") or item.get("content_snippet") or ""),
        "folders": folders,
        "tags": tags,
        "is_unread": bool(item.get("is_new") or item.get("num_new")),
        "unanswered": item_type == "question" and bool(item.get("no_answer")),
        "status": item.get("status") or "",
        "modified": item.get("modified") or item.get("log_date") or "",
        "url": post_url(nid, nr, base_url=base_url) if nr is not None else "",
    }


def get_feed(
    class_ref: str,
    *,
    limit: int = 30,
    offset: int = 0,
    folder: str | None = None,
    feed_filter: str = "all",
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Fetch recent or filtered feed items for a class."""
    flt = (feed_filter or "all").strip().lower()
    if flt not in VALID_FEED_FILTERS:
        allowed = ", ".join(sorted(VALID_FEED_FILTERS))
        raise ValueError(f"Invalid filter {feed_filter!r}. Choose one of: {allowed}.")
    if limit < 1:
        raise ValueError("--limit must be at least 1.")
    if offset < 0:
        raise ValueError("--offset cannot be negative.")

    cfg = cfg or load_config()

    def _run(c: PiazzaClient) -> dict[str, Any]:
        cls, _ = resolve_class(class_ref, client=c, cfg=cfg)
        nid = cls["id"]

        if flt == "all" and not folder:
            raw = c.get_my_feed(nid, limit=limit, offset=offset)
            items = list(raw.get("feed") or [])
        elif folder and flt == "all":
            raw = c.filter_feed(nid, kind="folder", folder=folder)
            items = list(raw.get("feed") or [])[offset : offset + limit]
        else:
            api_kind = _FEED_FILTER_API_MAP[flt]
            raw = c.filter_feed(nid, kind=api_kind)
            items = list(raw.get("feed") or [])
            if folder:
                folder_lower = folder.strip().lower()
                items = [
                    it
                    for it in items
                    if any(str(f).lower() == folder_lower for f in (it.get("folders") or []))
                ]
            items = items[offset : offset + limit]

        posts = [_summarize_feed_item(it, cls=cls, base_url=c.base_url) for it in items]
        return {
            "class": cls,
            "filter": flt,
            "folder": folder,
            "count": len(posts),
            "posts": posts,
        }

    if client is not None:
        return _run(client)
    with PiazzaClient.from_config(cfg) as c:
        return _run(c)


def get_unread_or_unanswered(
    kind: str,
    class_ref: str | None = None,
    *,
    limit: int = 30,
    include_inactive: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    """Fetch unread or unanswered posts for one class or across all active classes."""
    if kind not in {"unread", "unanswered"}:
        raise ValueError(f"Unsupported kind {kind!r}.")
    if limit < 1:
        raise ValueError("--limit must be at least 1.")
    cfg = cfg or load_config()

    def _run(c: PiazzaClient) -> list[dict[str, Any]]:
        if class_ref:
            res = get_feed(class_ref, limit=limit, feed_filter=kind, client=c, cfg=cfg)
            return res["posts"]

        status = c.user_status()
        classes = summarize_networks(status, custom_aliases=cfg.aliases, include_inactive=include_inactive)
        results: list[dict[str, Any]] = []
        succeeded = 0
        last_error: Exception | None = None
        for cls in classes:
            try:
                raw = c.filter_feed(cls["id"], kind=kind)
            except AuthError:
                raise
            except (PiazzaError, httpx.HTTPError) as exc:
                last_error = exc
                continue
            succeeded += 1
            for it in list(raw.get("feed") or [])[:limit]:
                results.append(_summarize_feed_item(it, cls=cls, base_url=c.base_url))
        if classes and succeeded == 0 and last_error is not None:
            raise last_error
        results.sort(key=lambda p: p.get("modified") or "", reverse=True)
        return results[:limit]

    if client is not None:
        return _run(client)
    with PiazzaClient.from_config(cfg) as c:
        return _run(c)


def search_posts(
    query: str,
    *,
    class_ref: str | None = None,
    limit: int = 20,
    include_inactive: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    """Search posts in one class or across all active classes."""
    q = (query or "").strip()
    if not q:
        raise ValueError("Search query cannot be empty.")
    if limit < 1:
        raise ValueError("--limit must be at least 1.")

    cfg = cfg or load_config()

    def _run(c: PiazzaClient) -> list[dict[str, Any]]:
        if class_ref:
            cls, _ = resolve_class(class_ref, client=c, cfg=cfg)
            raw_items = c.search_feed(cls["id"], q)
            return [
                _summarize_feed_item(it, cls=cls, base_url=c.base_url)
                for it in raw_items[:limit]
            ]

        status = c.user_status()
        classes = summarize_networks(status, custom_aliases=cfg.aliases, include_inactive=include_inactive)
        results: list[dict[str, Any]] = []
        succeeded = 0
        last_error: Exception | None = None
        for cls in classes:
            try:
                raw_items = c.search_feed(cls["id"], q)
            except AuthError:
                raise
            except (PiazzaError, httpx.HTTPError) as exc:
                last_error = exc
                continue
            succeeded += 1
            for it in raw_items[:limit]:
                results.append(_summarize_feed_item(it, cls=cls, base_url=c.base_url))
        if classes and succeeded == 0 and last_error is not None:
            raise last_error
        results.sort(key=lambda p: p.get("modified") or "", reverse=True)
        return results[:limit]

    if client is not None:
        return _run(client)
    with PiazzaClient.from_config(cfg) as c:
        return _run(c)


def _node_is_anonymous(node: dict[str, Any]) -> bool:
    if _is_anon_marker(node.get("anon")):
        return True
    history = node.get("history") or []
    if history and isinstance(history[0], dict) and _is_anon_marker(history[0].get("anon")):
        return True
    return False


def _collect_uids(post: dict[str, Any]) -> list[str]:
    uids: list[str] = []

    def _visit(node: dict[str, Any]) -> None:
        if not _node_is_anonymous(node):
            if node.get("uid"):
                uids.append(str(node["uid"]))
            history = node.get("history") or []
            if history and isinstance(history[0], dict) and history[0].get("uid"):
                uids.append(str(history[0]["uid"]))
        for child in node.get("children") or []:
            if isinstance(child, dict):
                _visit(child)

    _visit(post)
    return uids


def _author_label(
    uid: str | None,
    *,
    is_anonymous: bool,
    users_by_id: dict[str, dict[str, Any]],
) -> str:
    if is_anonymous:
        return "Anonymous"
    if uid and uid in users_by_id:
        u = users_by_id[uid]
        name = u.get("name") or uid
        role = u.get("role")
        return f"{name} ({role})" if role and role != "student" else name
    return uid or "Unknown"


def format_post_thread(
    raw: dict[str, Any],
    *,
    cls: dict[str, Any],
    users_by_id: dict[str, dict[str, Any]],
    base_url: str,
) -> dict[str, Any]:
    """Normalize a raw Piazza content.get response into a clean thread dictionary."""
    history = raw.get("history") or []
    latest = history[0] if history and isinstance(history[0], dict) else {}
    nid = cls["id"]
    nr = raw.get("nr")

    student_answer: dict[str, Any] | None = None
    instructor_answer: dict[str, Any] | None = None
    followups: list[dict[str, Any]] = []

    for child in raw.get("children") or []:
        if not isinstance(child, dict):
            continue
        ctype = child.get("type")
        if ctype in ("s_answer", "i_answer"):
            ch_hist = child.get("history") or []
            ch_latest = ch_hist[0] if ch_hist and isinstance(ch_hist[0], dict) else {}
            answer_obj = {
                "id": child.get("id"),
                "type": ctype,
                "author": _author_label(
                    ch_latest.get("uid") or child.get("uid"),
                    is_anonymous=_node_is_anonymous(child),
                    users_by_id=users_by_id,
                ),
                "created": child.get("created") or ch_latest.get("created") or "",
                "body": html_to_text(ch_latest.get("content") or child.get("subject")),
                "history_size": len(ch_hist),
                "endorsed": bool(child.get("tag_endorse")),
            }
            if ctype == "s_answer":
                student_answer = answer_obj
            else:
                instructor_answer = answer_obj
        elif ctype == "followup":
            replies: list[dict[str, Any]] = []
            for rep in child.get("children") or []:
                if not isinstance(rep, dict):
                    continue
                replies.append(
                    {
                        "id": rep.get("id"),
                        "author": _author_label(
                            rep.get("uid"),
                            is_anonymous=_node_is_anonymous(rep),
                            users_by_id=users_by_id,
                        ),
                        "created": rep.get("created") or "",
                        "body": html_to_text(rep.get("subject") or rep.get("content")),
                    }
                )
            followups.append(
                {
                    "index": len(followups) + 1,
                    "id": child.get("id"),
                    "author": _author_label(
                        child.get("uid"),
                        is_anonymous=_node_is_anonymous(child),
                        users_by_id=users_by_id,
                    ),
                    "created": child.get("created") or "",
                    "resolved": not bool(child.get("no_answer")),
                    "body": html_to_text(child.get("subject") or child.get("content")),
                    "replies": replies,
                }
            )

    return {
        "class_alias": cls["alias"],
        "class_id": nid,
        "id": raw.get("id"),
        "nr": nr,
        "type": raw.get("type") or "",
        "status": raw.get("status") or "",
        "subject": html_to_text(latest.get("subject") or raw.get("subject")),
        "body": html_to_text(latest.get("content") or raw.get("content")),
        "author": _author_label(
            latest.get("uid") or raw.get("uid"),
            is_anonymous=_node_is_anonymous(raw),
            users_by_id=users_by_id,
        ),
        "created": raw.get("created") or latest.get("created") or "",
        "folders": list(raw.get("folders") or []),
        "tags": list(raw.get("tags") or []),
        "views": raw.get("unique_views"),
        "history_size": len(history),
        "url": post_url(nid, nr, base_url=base_url) if nr is not None else "",
        "student_answer": student_answer,
        "instructor_answer": instructor_answer,
        "followups": followups,
    }


def get_post(
    target: str,
    *,
    class_ref: str | None = None,
    keep_unread: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Fetch and format a full Piazza thread, optionally preserving its unread state."""
    parsed = parse_post_target(target, class_override=class_ref)
    cfg = cfg or load_config()

    def _run(c: PiazzaClient) -> dict[str, Any]:
        cls, _ = resolve_class(parsed.class_ref, exact_nid_only=parsed.is_nid, client=c, cfg=cfg)
        nid = cls["id"]

        unread_keys: set[str] = set()
        if keep_unread:
            unread_feed = c.filter_feed(nid, kind="unread").get("feed") or []
            unread_keys = {str(it.get("nr")) for it in unread_feed if it.get("nr") is not None} | {
                str(it.get("id")) for it in unread_feed if it.get("id")
            }

        raw = c.get_post(nid, parsed.cid)

        was_unread = False
        if keep_unread:
            candidate_keys = {parsed.cid}
            if raw.get("nr") is not None:
                candidate_keys.add(str(raw["nr"]))
            if raw.get("id"):
                candidate_keys.add(str(raw["id"]))
            was_unread = bool(candidate_keys & unread_keys)

        restored_unread = False
        keep_unread_error: str | None = None
        if keep_unread and was_unread and raw.get("id"):
            try:
                c.mark_unread(nid, str(raw["id"]))
                restored_unread = True
            except AuthError:
                raise
            except httpx.HTTPError as exc:
                keep_unread_error = sanitize_http_error(exc)
            except PiazzaError as exc:
                keep_unread_error = str(exc)

        uids = _collect_uids(raw)
        users_by_id: dict[str, dict[str, Any]] = {}
        if uids:
            try:
                for u in c.get_users(nid, uids):
                    if isinstance(u, dict) and u.get("id"):
                        users_by_id[str(u["id"])] = u
            except AuthError:
                raise
            except (PiazzaError, httpx.HTTPError):
                pass

        formatted = format_post_thread(raw, cls=cls, users_by_id=users_by_id, base_url=c.base_url)
        if keep_unread:
            formatted["kept_unread"] = restored_unread if was_unread else None
            if keep_unread_error:
                formatted["keep_unread_error"] = keep_unread_error
        return formatted

    if client is not None:
        return _run(client)
    with PiazzaClient.from_config(cfg) as c:
        return _run(c)


# --- Helpers for finding thread children -----------------------------------------------


def _find_child_item(raw: dict[str, Any], item_id: str) -> dict[str, Any] | None:
    """Locate a followup, reply, or answer by exact ID inside a fetched post's children."""
    target_id = item_id.strip()
    for child in raw.get("children") or []:
        if not isinstance(child, dict):
            continue
        if str(child.get("id") or "") == target_id:
            return child
        for rep in child.get("children") or []:
            if isinstance(rep, dict) and str(rep.get("id") or "") == target_id:
                return rep
    return None


def _item_preview(node: dict[str, Any]) -> str:
    hist = node.get("history") or []
    latest = hist[0] if hist and isinstance(hist[0], dict) else {}
    text = html_to_text(latest.get("content") or node.get("subject") or node.get("content"))
    return text[:140]


# --- Write operations ------------------------------------------------------------------


def prepare_create_post(
    class_ref: str,
    *,
    post_type: str,
    subject: str,
    body: str,
    folders: list[str],
    private: bool = False,
    anonymous: str = "no",
    raw_html: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Validate and build the payload for creating a new Piazza post."""
    ptype = (post_type or "question").strip().lower()
    if ptype not in VALID_POST_TYPES:
        raise ValueError(f"Post type must be 'question' or 'note' (got {post_type!r}).")
    subj = (subject or "").strip()
    if not subj:
        raise ValueError("Post subject cannot be empty.")
    html_body = text_to_piazza_html(body, raw_html=raw_html)
    if not html_body:
        raise ValueError("Post body cannot be empty.")
    clean_folders = [f.strip() for f in folders if f and f.strip()]
    if not clean_folders:
        raise ValueError("At least one --folder is required (check available folders with `piazza folders <class>`).")
    anon = normalize_anonymous(anonymous, allow_full=True)

    cfg = cfg or load_config()

    def _build(c: PiazzaClient) -> dict[str, Any]:
        status = c.user_status()
        cls, _ = resolve_class(class_ref, client=c, cfg=cfg, status=status)
        nid = cls["id"]

        available_folders = cls.get("folders") or []
        if available_folders:
            allowed_map = {str(f).lower(): str(f) for f in available_folders}
            unknown = [f for f in clean_folders if f.lower() not in allowed_map]
            if unknown:
                raise ValueError(
                    f"Unknown folder(s) {', '.join(unknown)} for {cls['alias']}. "
                    f"Available folders: {', '.join(available_folders)}."
                )
            normalized_folders = [allowed_map[f.lower()] for f in clean_folders]
        else:
            normalized_folders = clean_folders

        config_obj: dict[str, Any] = {"bypass_email": 0, "is_announcement": 0}
        if private:
            uid = status.get("id")
            if not uid:
                profile = c.user_profile()
                uid = profile.get("user_id")
            if not uid:
                raise ValueError("Could not determine your Piazza user_id for a private post.")
            config_obj["feed_groups"] = f"instr_{nid},{uid}"

        params = {
            "type": ptype,
            "status": "private" if private else "active",
            "subject": subj,
            "content": html_body,
            "folders": normalized_folders,
            "anonymous": anon,
            "config": config_obj,
        }
        return {
            "action": "create_post",
            "rpc_method": "content.create",
            "class": cls,
            "visibility": "private (instructors only)" if private else "public (entire class)",
            "params": params,
        }

    if client is not None:
        return _build(client)
    with PiazzaClient.from_config(cfg) as c:
        return _build(c)


def execute_create_post(
    prepared: dict[str, Any],
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    cls = prepared["class"]
    nid = cls["id"]

    def _exec(c: PiazzaClient) -> dict[str, Any]:
        res = c.content_create(nid, prepared["params"])
        nr = res.get("nr") if isinstance(res, dict) else None
        post_id = res.get("id") if isinstance(res, dict) else None
        return {
            "ok": True,
            "action": "create_post",
            "class_alias": cls["alias"],
            "class_id": nid,
            "id": post_id,
            "nr": nr,
            "visibility": prepared["visibility"],
            "subject": prepared["params"]["subject"],
            "url": post_url(nid, nr, base_url=c.base_url) if nr is not None else "",
        }

    if client is not None:
        return _exec(client)
    with PiazzaClient.from_config(cfg) as c:
        return _exec(c)


def prepare_answer(
    target: str,
    *,
    body: str,
    class_ref: str | None = None,
    instructor: bool = False,
    anonymous: str = "no",
    raw_html: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Validate and build the payload for posting or updating a student or instructor answer."""
    parsed = parse_post_target(target, class_override=class_ref)
    html_body = text_to_piazza_html(body, raw_html=raw_html)
    if not html_body:
        raise ValueError("Answer body cannot be empty.")
    anon = normalize_anonymous(anonymous, allow_full=False)
    if instructor and anon != "no":
        raise ValueError("Instructor answers cannot be anonymous. Omit --anonymous or pass --anonymous no.")
    answer_type = "i_answer" if instructor else "s_answer"

    cfg = cfg or load_config()

    def _build(c: PiazzaClient) -> dict[str, Any]:
        cls, _ = resolve_class(parsed.class_ref, exact_nid_only=parsed.is_nid, client=c, cfg=cfg)
        if instructor and cls["role"] != "instructor":
            raise ValueError(f"Cannot post an instructor answer in {cls['alias']} (your role is {cls['role']}).")
        nid = cls["id"]
        raw = c.get_post(nid, parsed.cid)
        if str(raw.get("type") or "").lower() != "question":
            raise ValueError(f"Post @{raw.get('nr') or parsed.cid} is a {raw.get('type')!r}, not a question.")

        post_id = str(raw.get("id") or parsed.cid)
        nr = raw.get("nr")
        latest_hist = (raw.get("history") or [{}])[0]
        subject = html_to_text(latest_hist.get("subject") or raw.get("subject"))

        existing_answer: dict[str, Any] | None = None
        for child in raw.get("children") or []:
            if isinstance(child, dict) and child.get("type") == answer_type:
                existing_answer = child
                break

        # Reference Piazza contract (piazza-api & piazza-sdk): both creating and updating
        # an answer call `content.answer` with the parent question's `cid` and
        # `revision = history_size + 1` (1 for a new answer, > history_size for updates).
        history_size = len(existing_answer.get("history") or []) if existing_answer is not None else 0
        revision = history_size + 1
        params: dict[str, Any] = {
            "cid": post_id,
            "type": answer_type,
            "content": html_body,
            "revision": revision,
            "anonymous": anon,
        }

        return {
            "action": "answer",
            "rpc_method": "content.answer",
            "class": cls,
            "nr": nr,
            "subject": subject,
            "answer_type": answer_type,
            "is_update": existing_answer is not None,
            "url": post_url(nid, nr, base_url=c.base_url) if nr is not None else "",
            "params": params,
        }

    if client is not None:
        return _build(client)
    with PiazzaClient.from_config(cfg) as c:
        return _build(c)


def execute_answer(
    prepared: dict[str, Any],
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    cls = prepared["class"]

    def _exec(c: PiazzaClient) -> dict[str, Any]:
        res = c.content_answer(cls["id"], prepared["params"])
        return {
            "ok": True,
            "action": "answer",
            "class_alias": cls["alias"],
            "class_id": cls["id"],
            "nr": prepared["nr"],
            "answer_type": prepared["answer_type"],
            "id": res.get("id") if isinstance(res, dict) else prepared["params"]["cid"],
            "url": prepared["url"],
        }

    if client is not None:
        return _exec(client)
    with PiazzaClient.from_config(cfg) as c:
        return _exec(c)


def prepare_followup(
    target: str,
    *,
    body: str,
    class_ref: str | None = None,
    anonymous: str = "no",
    raw_html: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Validate and build the payload for creating a followup discussion on a post."""
    parsed = parse_post_target(target, class_override=class_ref)
    html_body = text_to_piazza_html(body, raw_html=raw_html)
    if not html_body:
        raise ValueError("Followup body cannot be empty.")
    anon = normalize_anonymous(anonymous, allow_full=False)

    cfg = cfg or load_config()

    def _build(c: PiazzaClient) -> dict[str, Any]:
        cls, _ = resolve_class(parsed.class_ref, exact_nid_only=parsed.is_nid, client=c, cfg=cfg)
        nid = cls["id"]
        raw = c.get_post(nid, parsed.cid)
        post_id = str(raw.get("id") or parsed.cid)
        nr = raw.get("nr")
        latest_hist = (raw.get("history") or [{}])[0]
        subject = html_to_text(latest_hist.get("subject") or raw.get("subject"))
        params = {
            "cid": post_id,
            "type": "followup",
            "subject": html_body,
            "content": "",
            "anonymous": anon,
            "config": {"editor": "rte"},
        }
        return {
            "action": "followup",
            "rpc_method": "content.create",
            "class": cls,
            "nr": nr,
            "subject": subject,
            "url": post_url(nid, nr, base_url=c.base_url) if nr is not None else "",
            "params": params,
        }

    if client is not None:
        return _build(client)
    with PiazzaClient.from_config(cfg) as c:
        return _build(c)


def execute_followup(
    prepared: dict[str, Any],
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    cls = prepared["class"]

    def _exec(c: PiazzaClient) -> dict[str, Any]:
        res = c.content_create(cls["id"], prepared["params"])
        return {
            "ok": True,
            "action": "followup",
            "class_alias": cls["alias"],
            "class_id": cls["id"],
            "nr": prepared["nr"],
            "id": res.get("id") if isinstance(res, dict) else None,
            "url": prepared["url"],
        }

    if client is not None:
        return _exec(client)
    with PiazzaClient.from_config(cfg) as c:
        return _exec(c)


def prepare_reply(
    target: str,
    followup_ref: str,
    *,
    body: str,
    class_ref: str | None = None,
    anonymous: str = "no",
    raw_html: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Validate and build the payload for replying to a followup (by 1-based index or raw followup ID)."""
    parsed = parse_post_target(target, class_override=class_ref)
    html_body = text_to_piazza_html(body, raw_html=raw_html)
    if not html_body:
        raise ValueError("Reply body cannot be empty.")
    anon = normalize_anonymous(anonymous, allow_full=False)

    cfg = cfg or load_config()

    def _build(c: PiazzaClient) -> dict[str, Any]:
        cls, _ = resolve_class(parsed.class_ref, exact_nid_only=parsed.is_nid, client=c, cfg=cfg)
        nid = cls["id"]
        raw = c.get_post(nid, parsed.cid)
        nr = raw.get("nr")
        latest_hist = (raw.get("history") or [{}])[0]
        subject = html_to_text(latest_hist.get("subject") or raw.get("subject"))

        followups = [ch for ch in (raw.get("children") or []) if isinstance(ch, dict) and ch.get("type") == "followup"]
        cleaned_ref = (followup_ref or "").strip().lstrip("#")
        chosen: dict[str, Any] | None = None

        if cleaned_ref.isdigit():
            idx = int(cleaned_ref)
            if 1 <= idx <= len(followups):
                chosen = followups[idx - 1]
        if chosen is None:
            for fu in followups:
                if str(fu.get("id")) == cleaned_ref:
                    chosen = fu
                    break

        if chosen is None or not chosen.get("id"):
            if not followups:
                raise ValueError(f"Post @{nr or parsed.cid} has no followups.")
            raise ValueError(
                f"Followup {followup_ref!r} not found on post @{nr or parsed.cid}. "
                f"Available followups: 1..{len(followups)}."
            )

        params = {
            "cid": str(chosen["id"]),
            "type": "feedback",
            "subject": html_body,
            "content": "",
            "anonymous": anon,
        }
        return {
            "action": "reply",
            "rpc_method": "content.create",
            "class": cls,
            "nr": nr,
            "subject": subject,
            "followup_id": str(chosen["id"]),
            "followup_preview": html_to_text(chosen.get("subject") or chosen.get("content"))[:120],
            "url": post_url(nid, nr, base_url=c.base_url) if nr is not None else "",
            "params": params,
        }

    if client is not None:
        return _build(client)
    with PiazzaClient.from_config(cfg) as c:
        return _build(c)


def execute_reply(
    prepared: dict[str, Any],
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    cls = prepared["class"]

    def _exec(c: PiazzaClient) -> dict[str, Any]:
        res = c.content_create(cls["id"], prepared["params"])
        return {
            "ok": True,
            "action": "reply",
            "class_alias": cls["alias"],
            "class_id": cls["id"],
            "nr": prepared["nr"],
            "followup_id": prepared["followup_id"],
            "id": res.get("id") if isinstance(res, dict) else None,
            "url": prepared["url"],
        }

    if client is not None:
        return _exec(client)
    with PiazzaClient.from_config(cfg) as c:
        return _exec(c)


def prepare_edit(
    target: str,
    *,
    body: str,
    subject: str | None = None,
    item_id: str | None = None,
    class_ref: str | None = None,
    raw_html: bool = False,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Build payload to edit a post, answer, followup, or reply."""
    parsed = parse_post_target(target, class_override=class_ref)
    html_body = text_to_piazza_html(body, raw_html=raw_html)
    if not html_body:
        raise ValueError("Updated body cannot be empty.")

    if item_id is not None:
        if not item_id.strip():
            raise ValueError("--item cannot be empty.")
        if subject is not None:
            raise ValueError("--subject cannot be used with --item.")
    elif subject is not None and not subject.strip():
        raise ValueError("--subject cannot be empty.")

    cfg = cfg or load_config()

    def _build(c: PiazzaClient) -> dict[str, Any]:
        cls, _ = resolve_class(parsed.class_ref, exact_nid_only=parsed.is_nid, client=c, cfg=cfg)
        nid = cls["id"]
        raw = c.get_post(nid, parsed.cid)
        nr = raw.get("nr")
        if item_id is not None:
            matched = _find_child_item(raw, item_id)
            if matched is None:
                raise ValueError(
                    f"Item {item_id!r} was not found in post @{nr or parsed.cid}. "
                    "Inspect the thread with `piazza post` to verify the item ID."
                )
            node_type = str(matched.get("type") or "item")
            if node_type in ("s_answer", "i_answer"):
                hist = matched.get("history") or []
                latest_ans = hist[0] if hist and isinstance(hist[0], dict) else {}
                rpc_method = "content.answer"
                params: dict[str, Any] = {
                    "cid": str(raw.get("id") or parsed.cid),
                    "type": node_type,
                    "content": html_body,
                    "revision": len(hist) + 1,
                    "anonymous": latest_ans.get("anon") or matched.get("anon") or "no",
                }
            else:
                rpc_method = "content.update"
                params = {"cid": str(matched["id"]), "subject": html_body}
            return {
                "action": "edit",
                "rpc_method": rpc_method,
                "target_kind": node_type,
                "item_preview": _item_preview(matched),
                "class": cls,
                "nr": nr,
                "url": post_url(nid, nr, base_url=c.base_url) if nr is not None else "",
                "params": params,
            }

        raw_history = raw.get("history") or []
        latest = raw_history[0] if raw_history and isinstance(raw_history[0], dict) else {}
        existing_anon = latest.get("anon") or raw.get("anon") or "no"
        params = {
            "cid": str(raw.get("id") or parsed.cid),
            "subject": subject.strip() if subject is not None else (latest.get("subject") or raw.get("subject") or ""),
            "content": html_body,
            "folders": list(raw.get("folders") or []),
            "type": raw.get("type") or "question",
            "status": raw.get("status") or "active",
            "anonymous": existing_anon,
            "revision": len(raw_history),
        }
        if isinstance(raw.get("config"), dict):
            safe_cfg = {
                k: raw["config"][k]
                for k in ("feed_groups", "editor", "is_announcement", "bypass_email")
                if k in raw["config"]
            }
            if safe_cfg:
                params["config"] = safe_cfg
        return {
            "action": "edit",
            "rpc_method": "content.update",
            "target_kind": "post",
            "item_preview": html_to_text(latest.get("subject") or raw.get("subject"))[:140],
            "class": cls,
            "nr": nr,
            "url": post_url(nid, nr, base_url=c.base_url) if nr is not None else "",
            "params": params,
        }

    if client is not None:
        return _build(client)
    with PiazzaClient.from_config(cfg) as c:
        return _build(c)


def execute_edit(
    prepared: dict[str, Any],
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    cls = prepared["class"]

    def _exec(c: PiazzaClient) -> dict[str, Any]:
        if prepared.get("rpc_method") == "content.answer":
            c.content_answer(cls["id"], prepared["params"])
        else:
            c.content_update(cls["id"], prepared["params"])
        return {
            "ok": True,
            "action": "edit",
            "class_alias": cls["alias"],
            "class_id": cls["id"],
            "nr": prepared["nr"],
            "cid": prepared["params"]["cid"],
            "url": prepared["url"],
        }

    if client is not None:
        return _exec(client)
    with PiazzaClient.from_config(cfg) as c:
        return _exec(c)


def prepare_delete(
    target: str,
    *,
    item_id: str | None = None,
    class_ref: str | None = None,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Build payload to delete a post, answer, followup, or reply."""
    parsed = parse_post_target(target, class_override=class_ref)
    if item_id is not None and not item_id.strip():
        raise ValueError("--item cannot be empty.")
    cfg = cfg or load_config()

    def _build(c: PiazzaClient) -> dict[str, Any]:
        cls, _ = resolve_class(parsed.class_ref, exact_nid_only=parsed.is_nid, client=c, cfg=cfg)
        nid = cls["id"]
        raw = c.get_post(nid, parsed.cid)
        nr = raw.get("nr")
        latest = (raw.get("history") or [{}])[0]
        subject = html_to_text(latest.get("subject") or raw.get("subject"))

        if item_id is not None:
            matched = _find_child_item(raw, item_id)
            if matched is None:
                raise ValueError(
                    f"Item {item_id!r} was not found in post @{nr or parsed.cid}. "
                    "Inspect the thread with `piazza post` to verify the item ID."
                )
            return {
                "action": "delete",
                "rpc_method": "content.delete",
                "class": cls,
                "nr": nr,
                "subject": subject,
                "cid": str(matched["id"]),
                "is_item": True,
                "item_type": str(matched.get("type") or "item"),
                "item_preview": _item_preview(matched),
                "url": post_url(nid, nr, base_url=c.base_url) if nr is not None else "",
                "params": {"cid": str(matched["id"])},
            }

        cid_to_delete = str(raw.get("id") or parsed.cid)
        return {
            "action": "delete",
            "rpc_method": "content.delete",
            "class": cls,
            "nr": nr,
            "subject": subject,
            "cid": cid_to_delete,
            "is_item": False,
            "item_type": str(raw.get("type") or "post"),
            "item_preview": subject[:140],
            "url": post_url(nid, nr, base_url=c.base_url) if nr is not None else "",
            "params": {"cid": cid_to_delete},
        }

    if client is not None:
        return _build(client)
    with PiazzaClient.from_config(cfg) as c:
        return _build(c)


def execute_delete(
    prepared: dict[str, Any],
    *,
    client: PiazzaClient | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    cls = prepared["class"]

    def _exec(c: PiazzaClient) -> dict[str, Any]:
        c.content_delete(cls["id"], prepared["cid"])
        return {
            "ok": True,
            "action": "delete",
            "class_alias": cls["alias"],
            "class_id": cls["id"],
            "nr": prepared["nr"],
            "cid": prepared["cid"],
        }

    if client is not None:
        return _exec(client)
    with PiazzaClient.from_config(cfg) as c:
        return _exec(c)
