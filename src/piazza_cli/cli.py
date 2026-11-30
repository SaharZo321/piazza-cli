"""Typer + Rich CLI for Piazza (read and write)."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Callable, Optional

import httpx
import typer
from rich import box
from rich.console import Console
from rich.markup import escape as escape_markup
from rich.table import Table

from piazza_cli import __version__, auth, courses, posts, resources
from piazza_cli.client import PiazzaClient, PiazzaError, sanitize_http_error
from piazza_cli.config import (
    AuthError,
    DEFAULT_BASE_URL,
    clear_session,
    config_path,
    load_config,
    normalize_base_url,
    persist_rotated_cookies,
    remove_alias,
    resolve_login_base_url,
    save_session,
    set_alias,
    url_origin,
)

app = typer.Typer(
    name="piazza",
    help="Lightweight cross-platform CLI for Piazza (read and write).",
    no_args_is_help=True,
    add_completion=False,
)
auth_app = typer.Typer(help="Sign in to Piazza and manage saved session cookies.")
alias_app = typer.Typer(help="Manage custom short aliases for Piazza classes.")
app.add_typer(auth_app, name="auth")
app.add_typer(alias_app, name="alias")

console = Console()
err_console = Console(stderr=True)

_TERM_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _clean_term(value: Any) -> str:
    normalized = str(value).replace("\r\n", "\n").replace("\r", "")
    return _TERM_CONTROL_RE.sub("", normalized)


def _printable(value: Any) -> str:
    return str(value).encode("utf-8", "replace").decode("utf-8")


def _esc(value: Any) -> str:
    return escape_markup(_clean_term(value))


def _table(title: str | None = None) -> Table:
    return Table(title=_esc(title) if title is not None else None, box=box.SIMPLE_HEAD, pad_edge=False)


JsonOpt = Annotated[bool, typer.Option("--json", help="Emit JSON output.")]
PrettyOpt = Annotated[bool, typer.Option("--pretty", help="Pretty-print JSON output.")]
DryRunOpt = Annotated[bool, typer.Option("--dry-run", help="Preview the write request without sending it to Piazza.")]
YesOpt = Annotated[
    bool,
    typer.Option("--yes", "-y", help="Confirm write action without interactive prompt (required when non-interactive)."),
]


@dataclass
class GlobalState:
    as_json: bool = False
    pretty: bool = False


def _state(ctx: typer.Context, *, as_json: bool = False, pretty: bool = False) -> GlobalState:
    if ctx.obj is None:
        ctx.obj = GlobalState()
    state: GlobalState = ctx.obj
    if as_json or pretty:
        state.as_json = True
    if pretty:
        state.pretty = True
    return state


def _stdin_is_tty() -> bool:
    return bool(sys.stdin is not None and sys.stdin.isatty())


def _stdout_is_tty() -> bool:
    return bool(sys.stdout is not None and sys.stdout.isatty())


def _stdout_is_utf8() -> bool:
    enc = (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "")
    return enc in ("utf8", "utf_8")


def _wants_json(state: GlobalState, *, auto_json: bool = True) -> bool:
    return state.as_json or (auto_json and not _stdout_is_tty())


def _dump_json(data: Any, *, pretty: bool = False) -> str:
    indent = 2 if pretty else None
    # Escape non-ASCII when stdout isn't UTF-8 (e.g. Windows CP1252 pipes) to avoid UnicodeEncodeError.
    text = json.dumps(data, ensure_ascii=not _stdout_is_utf8(), indent=indent)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # Lone surrogates (e.g. non-UTF-8 local paths) are emitted as \\uXXXX escapes, which JSON parsers
        # round-trip back to the original path string.
        text = json.dumps(data, ensure_ascii=True, indent=indent)
    return text + "\n"


def _emit(
    state: GlobalState,
    data: Any,
    render_human: Callable[[Any], None],
    *,
    auto_json: bool = True,
) -> None:
    if _wants_json(state, auto_json=auto_json):
        sys.stdout.write(_dump_json(data, pretty=state.pretty))
    else:
        render_human(data)


def _fail(
    state: GlobalState,
    code: str,
    message: str,
    exit_code: int,
    *,
    auto_json: bool = True,
) -> None:
    if _wants_json(state, auto_json=auto_json):
        sys.stdout.write(
            _dump_json(
                {"ok": False, "error": {"code": code, "message": message}, "exit_code": exit_code},
                pretty=state.pretty,
            )
        )
    else:
        err_console.print(f"[red]Error:[/red] {_esc(message)}")
    raise typer.Exit(code=exit_code)


def _run(
    state: GlobalState,
    fn: Callable[[], Any],
    render_human: Callable[[Any], None],
    *,
    auto_json: bool = True,
) -> Any:
    try:
        data = fn()
    except typer.Exit:
        raise
    except AuthError as exc:
        _fail(state, "auth", str(exc), 3, auto_json=auto_json)
    except ValueError as exc:
        _fail(state, "usage", str(exc), 2, auto_json=auto_json)
    except PiazzaError as exc:
        _fail(state, "piazza", str(exc), 4, auto_json=auto_json)
    except httpx.HTTPError as exc:
        _fail(state, "network", f"Could not reach Piazza: {sanitize_http_error(exc)}", 4, auto_json=auto_json)
    except OSError as exc:
        _fail(state, "io", str(exc), 1, auto_json=auto_json)
    except (KeyboardInterrupt, typer.Abort):
        _fail(state, "interrupted", "Cancelled.", 130, auto_json=auto_json)
    except Exception as exc:
        _fail(state, "error", str(exc), 1, auto_json=auto_json)
    _emit(state, data, render_human, auto_json=auto_json)
    return data


def _run_write(
    state: GlobalState,
    *,
    dry_run: bool,
    yes: bool,
    fn: Callable[[], None],
) -> None:
    """Shared pre-flight consent gate + error handler for all write commands."""
    # Check non-interactive consent BEFORE making any network calls.
    if not dry_run and not yes and (not _stdin_is_tty() or not _stdout_is_tty()):
        _fail(
            state,
            "confirmation_required",
            "Refusing to perform a write action in non-interactive mode without --yes. "
            "Preview with --dry-run first, then rerun with --yes.",
            2,
        )
    try:
        fn()
    except typer.Exit:
        raise
    except AuthError as exc:
        _fail(state, "auth", str(exc), 3)
    except ValueError as exc:
        _fail(state, "usage", str(exc), 2)
    except PiazzaError as exc:
        _fail(state, "piazza", str(exc), 4)
    except httpx.HTTPError as exc:
        _fail(state, "network", f"Could not reach Piazza: {sanitize_http_error(exc)}", 4)
    except OSError as exc:
        _fail(state, "io", str(exc), 1)
    except (KeyboardInterrupt, typer.Abort):
        _fail(state, "interrupted", "Cancelled.", 130)
    except Exception as exc:
        _fail(state, "error", str(exc), 1)


def _read_secret(prompt_text: str, *, strip_whitespace: bool = True) -> str:
    if not _stdin_is_tty():
        if sys.stdin is None:
            raise AuthError("Standard input is unavailable.")
        raw = sys.stdin.read()
        return raw.strip() if strip_whitespace else raw.rstrip("\r\n")
    val = typer.prompt(prompt_text, hide_input=True, err=True)
    return val.strip() if strip_whitespace else val


def _read_body_text(body: str | None, body_file: Path | None) -> str:
    if body is not None and body_file is not None:
        raise ValueError("Pass either --body or --body-file, not both.")
    if body_file is not None:
        if str(body_file) == "-":
            if sys.stdin is None:
                raise ValueError("Standard input is unavailable.")
            return sys.stdin.read()
        return body_file.read_text(encoding="utf-8")
    if body is not None:
        if body == "-":
            if sys.stdin is None:
                raise ValueError("Standard input is unavailable.")
            return sys.stdin.read()
        return body
    if not _stdin_is_tty() and sys.stdin is not None:
        piped = sys.stdin.read()
        if piped.strip():
            return piped
    raise ValueError("Missing body text. Pass --body <text>, --body-file <path>, or pipe content on stdin.")


def _confirm_write(
    state: GlobalState,
    *,
    summary_lines: list[str],
    dry_run: bool,
    yes: bool,
    dry_run_payload: dict[str, Any],
) -> bool:
    """Handle --dry-run and interactive/--yes safety confirmation.

    Returns True if caller should execute the write, False if handled as dry-run.
    """
    if dry_run:
        envelope: dict[str, Any] | None = None
        if "params" in dry_run_payload:
            cls_info = dry_run_payload.get("class") or {}
            nid = cls_info.get("id")
            full_params = {"nid": nid, **dry_run_payload["params"]} if nid else dict(dry_run_payload["params"])
            envelope = {
                "method": dry_run_payload.get("rpc_method") or dry_run_payload.get("action"),
                "params": full_params,
            }

        def render_dry(_data: dict[str, Any]) -> None:
            console.print("[yellow]Dry run (write skipped; no mutation was sent to Piazza):[/yellow]")
            for line in summary_lines:
                console.print(f"  {_esc(line)}")
            if envelope is not None:
                console.print("\n[dim]RPC request payload:[/dim]")
                sys.stdout.write(_dump_json(envelope, pretty=True))

        out_payload = {"ok": True, "dry_run": True, **dry_run_payload}
        if envelope is not None:
            out_payload["request"] = envelope
        _emit(state, out_payload, render_dry)
        return False

    if yes:
        return True

    if not _stdin_is_tty() or not _stdout_is_tty():
        _fail(
            state,
            "confirmation_required",
            "Refusing to perform a write action in non-interactive mode without --yes. "
            "Preview with --dry-run first, then rerun with --yes.",
            2,
        )

    err_console.print("[bold yellow]Confirm Piazza write action:[/bold yellow]")
    for line in summary_lines:
        err_console.print(f"  {_esc(line)}")
    if not typer.confirm("Proceed?", default=False, err=True):
        _fail(state, "interrupted", "Cancelled.", 130)
    return True


def _print_post_list(items: list[dict[str, Any]], *, title: str) -> None:
    if not items:
        console.print("No posts found.")
        return
    table = _table(title)
    table.add_column("Target", style="cyan", no_wrap=True)
    table.add_column("Type", style="dim", no_wrap=True)
    table.add_column("Flags", style="yellow", no_wrap=True)
    table.add_column("Subject", style="bold")
    table.add_column("Folders", style="magenta")
    for p in items:
        flags: list[str] = []
        if p.get("is_unread"):
            flags.append("new")
        if p.get("unanswered"):
            flags.append("unans")
        target = f"{p['class_alias']}/{p['nr']}" if p.get("nr") is not None else str(p.get("id") or "-")
        table.add_row(
            _esc(target),
            _esc(p.get("type") or "-"),
            ",".join(flags) or "-",
            _esc(p.get("subject") or "(no subject)"),
            _esc(", ".join(p.get("folders") or []) or "-"),
        )
    console.print(table)


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output (automatic when piped)."),
    pretty: bool = typer.Option(False, "--pretty", help="Pretty-print JSON output."),
    version: bool = typer.Option(False, "--version", "-V", help="Show version and exit."),
) -> None:
    if version:
        console.print(f"piazza-cli {__version__}")
        raise typer.Exit()
    ctx.obj = GlobalState(as_json=as_json or pretty, pretty=pretty)


# --- auth ----------------------------------------------------------------------------------


def _do_auth_login(
    ctx: typer.Context,
    *,
    email: str | None,
    cookie: bool,
    browser: str | None,
    base_url: str | None,
    as_json: bool,
    pretty: bool,
) -> None:
    state = _state(ctx, as_json=as_json, pretty=pretty)

    modes = sum([bool(cookie), browser is not None])
    if modes > 1:
        _fail(state, "usage", "Pass at most one of --cookie or --browser.", 2)
    if email is not None and modes > 0:
        _fail(state, "usage", "--email can only be used with email/password login.", 2)

    def run_login() -> dict[str, Any]:
        effective_base = resolve_login_base_url(base_url)
        login_records: list[dict[str, Any]] = []
        if cookie:
            raw_cookie = _read_secret("Paste your Piazza session_id (or Cookie header)")
            cookies = auth.parse_cookie_input(raw_cookie)
            status = auth.verify_cookies(cookies, base_url=effective_base, cookie_records=login_records)
            method = "cookie"
        elif browser is not None:
            cookies, status = auth.import_browser_cookies(
                browser,
                base_url=effective_base,
                cookie_records=login_records,
            )
            method = f"browser:{browser}"
        else:
            if email is not None:
                user_email = email.strip()
                pw = _read_secret("Piazza password", strip_whitespace=False)
            elif _stdin_is_tty():
                user_email = typer.prompt("Piazza email", err=True).strip()
                pw = typer.prompt("Piazza password", hide_input=True, err=True)
            else:
                if sys.stdin is None:
                    raise AuthError("Standard input is unavailable. Pass --cookie or --browser.")
                lines = sys.stdin.read().splitlines()
                if len(lines) < 2:
                    raise AuthError(
                        "Expected email and password on stdin (two lines), "
                        "or pass --email, --cookie, or --browser."
                    )
                user_email, pw = lines[0].strip(), lines[1]
            cookies, status, effective_base = auth.login_with_credentials(
                user_email,
                pw,
                base_url=effective_base,
                cookie_records=login_records,
            )
            method = "credentials"

        if env_base := os.environ.get("PIAZZA_BASE_URL"):
            env_norm = normalize_base_url(env_base)
            if url_origin(effective_base) != url_origin(env_norm):
                raise AuthError(
                    f"Verified login origin ({effective_base}) differs from PIAZZA_BASE_URL ({env_norm}). "
                    f"Unset PIAZZA_BASE_URL or set it to {effective_base} and sign in again."
                )

        saved_to = save_session(
            cookies,
            email=status.get("email"),
            user_id=status.get("id"),
            name=status.get("name"),
            base_url=effective_base,
            cookie_records=login_records,
        )
        return {
            "ok": True,
            "method": method,
            "user_id": status.get("id"),
            "name": status.get("name"),
            "email": status.get("email"),
            "classes": len(status.get("networks") or []),
            "config_path": str(saved_to),
        }

    def render(res: dict[str, Any]) -> None:
        who = res.get("name") or res.get("email") or res.get("user_id") or "user"
        console.print(
            f"[green]Signed in[/green] as [bold]{_esc(who)}[/bold] "
            f"via {_esc(res['method'])} ({res['classes']} enrolled classes)."
        )
        console.print(f"[dim]Saved session cookies to {_esc(res['config_path'])}[/dim]")

    _run(state, run_login, render)


@auth_app.command("login")
def auth_login(
    ctx: typer.Context,
    email: Optional[str] = typer.Option(None, "--email", "-e", help="Piazza account email for password login."),
    cookie: bool = typer.Option(False, "--cookie", help="Sign in by pasting a browser session_id or Cookie header (works with SSO)."),
    browser: Optional[str] = typer.Option(
        None,
        "--browser",
        help="Import piazza.com cookies from a local browser (auto, chrome, firefox, edge, brave, safari).",
    ),
    base_url: Optional[str] = typer.Option(None, "--base-url", help=f"Piazza base URL (default {DEFAULT_BASE_URL})."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Sign in to Piazza via email/password, pasted cookie, or browser cookie import."""
    _do_auth_login(
        ctx,
        email=email,
        cookie=cookie,
        browser=browser,
        base_url=base_url,
        as_json=as_json,
        pretty=pretty,
    )


@app.command("login")
def top_login(
    ctx: typer.Context,
    email: Optional[str] = typer.Option(None, "--email", "-e", help="Piazza account email for password login."),
    cookie: bool = typer.Option(False, "--cookie", help="Sign in by pasting a browser session_id or Cookie header (works with SSO)."),
    browser: Optional[str] = typer.Option(
        None,
        "--browser",
        help="Import piazza.com cookies from a local browser (auto, chrome, firefox, edge, brave, safari).",
    ),
    base_url: Optional[str] = typer.Option(None, "--base-url", help=f"Piazza base URL (default {DEFAULT_BASE_URL})."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Shortcut for `piazza auth login`."""
    _do_auth_login(
        ctx,
        email=email,
        cookie=cookie,
        browser=browser,
        base_url=base_url,
        as_json=as_json,
        pretty=pretty,
    )


@auth_app.command("status")
def auth_status(
    ctx: typer.Context,
    check: bool = typer.Option(True, "--check/--no-check", help="Verify saved session against Piazza."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Show saved Piazza session status and optionally verify it online."""
    state = _state(ctx, as_json=as_json, pretty=pretty)
    exit_code_holder = {"code": 0}

    def do_status() -> dict[str, Any]:
        cfg = load_config()
        has_cookies = bool(cfg.cookies or cfg.cookie_records)
        result: dict[str, Any] = {
            "config_path": str(config_path()),
            "base_url": cfg.base_url,
            "signed_in": has_cookies,
            "email": cfg.email,
            "name": cfg.name,
            "user_id": cfg.user_id,
        }
        if has_cookies and check:
            original_cookies = dict(cfg.cookies)
            original_records = list(cfg.cookie_records)
            original_auth = {
                k: v for k, v in original_cookies.items() if k in ("session_id", "piazza_session") and v
            }
            try:
                status = auth.verify_cookies(
                    cfg.cookies,
                    base_url=cfg.base_url,
                    cookie_records=cfg.cookie_records,
                )
            except AuthError as exc:
                result["valid"] = False
                result["error"] = str(exc)
                exit_code_holder["code"] = 3
            except PiazzaError as exc:
                result["valid"] = False
                result["error"] = str(exc)
                exit_code_holder["code"] = 4
            except httpx.HTTPError as exc:
                result["valid"] = False
                result["error"] = sanitize_http_error(exc)
                exit_code_holder["code"] = 4
            else:
                if cfg.cookies != original_cookies or cfg.cookie_records != original_records:
                    persist_rotated_cookies(
                        cfg.cookies,
                        expected_origin=cfg.base_url,
                        expected_previous_auth_cookies=original_auth,
                        expected_previous_cookie_records=original_records,
                        cookie_records=cfg.cookie_records,
                    )
                result["valid"] = True
                result["name"] = status.get("name") or cfg.name
                result["email"] = status.get("email") or cfg.email
                result["user_id"] = status.get("id") or cfg.user_id
                result["classes"] = len(status.get("networks") or [])
        return result

    def render(res: dict[str, Any]) -> None:
        if not res["signed_in"]:
            console.print("[yellow]Not signed in.[/yellow] Run `piazza auth login`.")
            return
        who = res.get("name") or res.get("email") or res.get("user_id") or "-"
        if "valid" in res:
            badge = "[green]valid[/green]" if res["valid"] else f"[red]invalid[/red] ({_esc(res.get('error', ''))})"
        else:
            badge = "[dim]unchecked[/dim]"
        console.print(f"User: [bold]{_esc(who)}[/bold]  |  Session: {badge}")
        if res.get("classes") is not None:
            console.print(f"Enrolled classes: {res['classes']}")
        console.print(f"[dim]Config: {_esc(res['config_path'])}[/dim]")

    _run(state, do_status, render)
    if exit_code_holder["code"] != 0:
        raise typer.Exit(code=exit_code_holder["code"])


@auth_app.command("logout")
def auth_logout(
    ctx: typer.Context,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Remove saved Piazza session cookies from local config."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def do_logout() -> dict[str, Any]:
        saved = clear_session()
        return {"ok": True, "config_path": str(saved)}

    def render(res: dict[str, Any]) -> None:
        console.print(f"[green]Cleared saved Piazza session[/green] ({_esc(res['config_path'])}).")

    _run(state, do_logout, render)


# --- aliases -------------------------------------------------------------------------------


@alias_app.command("list")
def alias_list(ctx: typer.Context, as_json: JsonOpt = False, pretty: PrettyOpt = False) -> None:
    """List custom class aliases."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def render(aliases: dict[str, str]) -> None:
        if not aliases:
            console.print("No custom aliases configured. Run `piazza classes` to see auto-generated aliases.")
            return
        table = _table("Custom Class Aliases")
        table.add_column("Alias", style="cyan")
        table.add_column("Piazza ID")
        for k, v in sorted(aliases.items()):
            table.add_row(_esc(k), _esc(v))
        console.print(table)

    _run(state, lambda: load_config().aliases, render)


@alias_app.command("set")
def alias_set(
    ctx: typer.Context,
    alias: str = typer.Argument(..., help="Short alias name (e.g. algo)."),
    class_ref: str = typer.Argument(..., help="Existing alias, course number, name, or Piazza class ID."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Set a custom short alias for a Piazza class."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def do_set() -> dict[str, Any]:
        with PiazzaClient.from_config() as client:
            status = client.user_status()
            cls, _ = courses.resolve_class(class_ref, client=client, status=status)
            cleaned_alias = alias.strip().lower()
            for net in status.get("networks") or []:
                if isinstance(net, dict) and net.get("id"):
                    net_id = str(net["id"])
                    if net_id.lower() == cleaned_alias and net_id != cls["id"]:
                        raise ValueError(
                            f"Alias {alias!r} matches another enrolled class's Piazza ID ({net_id}). Choose a different alias."
                        )
        saved = set_alias(alias, cls["id"])
        return {
            "ok": True,
            "alias": cleaned_alias,
            "class_id": cls["id"],
            "course": cls["name"],
            "config_path": str(saved),
        }

    def render(res: dict[str, Any]) -> None:
        console.print(
            f"[green]Saved alias[/green] [cyan]{_esc(res['alias'])}[/cyan] -> {_esc(res['course'])} ({_esc(res['class_id'])})"
        )

    _run(state, do_set, render)


@alias_app.command("rm")
def alias_rm(
    ctx: typer.Context,
    alias: str = typer.Argument(..., help="Alias to remove."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Remove a custom class alias."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def do_rm() -> dict[str, Any]:
        saved = remove_alias(alias)
        return {"ok": True, "removed": alias.strip().lower(), "config_path": str(saved)}

    def render(res: dict[str, Any]) -> None:
        console.print(f"[green]Removed alias[/green] {_esc(res['removed'])}.")

    _run(state, do_rm, render)


# --- read commands -------------------------------------------------------------------------


def _render_classes(items: list[dict[str, Any]]) -> None:
    if not items:
        console.print("No classes found.")
        return
    table = _table("Piazza Classes")
    table.add_column("Alias", style="cyan", no_wrap=True)
    table.add_column("Course", style="bold")
    table.add_column("Term", style="dim", no_wrap=True)
    table.add_column("Role", no_wrap=True)
    table.add_column("Piazza ID", style="dim", no_wrap=True)
    for c in items:
        label = f"{c['course_number']} - {c['name']}" if c["course_number"] and c["name"] else (c["name"] or c["course_number"])
        if not c["active"]:
            label += " [inactive]"
        table.add_row(
            _esc(c["alias"]),
            _esc(label),
            _esc(c["term"] or "-"),
            _esc(c["role"]),
            _esc(c["id"]),
        )
    console.print(table)


@app.command("classes")
def cmd_classes(
    ctx: typer.Context,
    include_all: bool = typer.Option(False, "--all", "-a", help="Include inactive/past classes."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """List enrolled Piazza classes with friendly short aliases."""
    state = _state(ctx, as_json=as_json, pretty=pretty)
    _run(state, lambda: courses.list_classes(include_inactive=include_all), _render_classes)


@app.command("list")
def cmd_list(
    ctx: typer.Context,
    include_all: bool = typer.Option(False, "--all", "-a", help="Include inactive/past classes."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Alias for `piazza classes`."""
    state = _state(ctx, as_json=as_json, pretty=pretty)
    _run(state, lambda: courses.list_classes(include_inactive=include_all), _render_classes)


@app.command("info")
def cmd_info(
    ctx: typer.Context,
    class_ref: str = typer.Argument(..., help="Class alias, course number, partial name, or Piazza ID."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Show class info: description, syllabus, office hours, folders, and staff."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def render(info: dict[str, Any]) -> None:
        title = f"{info['course_number']} - {info['name']}" if info["course_number"] else info["name"]
        console.print(f"[bold cyan]{_esc(title)}[/bold cyan] [dim](alias={_esc(info['alias'])}, id={_esc(info['id'])})[/dim]")
        if info.get("term"):
            console.print(f"Term: {_esc(info['term'])}  |  Role: {_esc(info['role'])}")
        if info.get("folders"):
            console.print(f"Folders: [magenta]{_esc(', '.join(info['folders']))}[/magenta]")
        for heading, key in (
            ("Description", "description"),
            ("Office Hours", "office_hours"),
            ("Syllabus", "syllabus"),
            ("General Info", "general_info"),
        ):
            if info.get(key):
                console.print(f"\n[bold]{heading}[/bold]")
                console.print(_clean_term(info[key]), markup=False, highlight=False, emoji=False)
        if info.get("staff"):
            console.print()
            table = _table("Course Staff")
            table.add_column("Name", style="bold")
            table.add_column("Role", style="cyan")
            table.add_column("Email", style="dim")
            for s in info["staff"]:
                table.add_row(_esc(s.get("name") or "-"), _esc(s.get("role") or "-"), _esc(s.get("email") or "-"))
            console.print(table)

    _run(state, lambda: courses.get_class_info(class_ref), render)


@app.command("folders")
def cmd_folders(
    ctx: typer.Context,
    class_ref: str = typer.Argument(..., help="Class alias, course number, partial name, or Piazza ID."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """List folder/tag names for a class."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def fetch() -> dict[str, Any]:
        cls, _ = courses.resolve_class(class_ref)
        return {"class_alias": cls["alias"], "class_id": cls["id"], "folders": cls["folders"]}

    def render(data: dict[str, Any]) -> None:
        if not data["folders"]:
            console.print("No folders configured for this class.")
            return
        console.print(f"[bold cyan]{_esc(data['class_alias'])}[/bold cyan] folders:")
        for f in data["folders"]:
            console.print(f"  - {_esc(f)}")

    _run(state, fetch, render)


@app.command("resources")
def cmd_resources(
    ctx: typer.Context,
    class_ref: str = typer.Argument(..., help="Class alias, course number, partial name, or Piazza ID."),
    section: Optional[str] = typer.Option(
        None, "--section", "-s", help="Only this resource section (name or title, e.g. 'lecture notes')."
    ),
    download: Optional[list[str]] = typer.Option(
        None,
        "--download",
        "-d",
        help="Download files: 'all' (respects --section) or resource IDs (repeat or comma-separate).",
    ),
    out: Optional[Path] = typer.Option(
        None, "--out", "-o", help="Download directory (default: ./<alias>-resources).", file_okay=False
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Replace files that already exist in --out. Without it, an existing file name is reported as "
        "'exists' (contents are not compared).",
    ),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """List (or download) course resources: lecture notes, homework files, links, and more."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    if download is None:
        if out is not None or overwrite:
            _fail(state, "usage", "--out and --overwrite only apply with --download.", 2)

        def render_list(data: dict[str, Any]) -> None:
            if not data["resources"]:
                console.print("No resources found for this class.")
                return
            table = _table(f"{data['class_alias']} resources ({data['count']})")
            table.add_column("ID", style="dim", no_wrap=True)
            table.add_column("Section", style="magenta")
            table.add_column("Title", style="bold")
            table.add_column("Type", style="cyan")
            table.add_column("Date", style="dim")
            for r in data["resources"]:
                table.add_row(
                    _esc(r["id"]), _esc(r["section_title"]), _esc(r["title"]), _esc(r["type"]), _esc(r["date"] or "-")
                )
            console.print(table)
            links = [r for r in data["resources"] if r["type"] == "link" and r.get("url")]
            if links:
                console.print("[bold]Links[/bold]")
                for r in links:
                    # Full URLs below the table so narrow terminals never truncate them.
                    console.print(f"  {_esc(r['id'])}  {_esc(r['url'])}", soft_wrap=True, highlight=False)
            console.print(f"[dim]Download with: piazza resources {_esc(data['class_alias'])} --download all[/dim]")

        _run(state, lambda: resources.list_resources(class_ref, section=section), render_list)
        return

    tokens = [t.strip() for value in download for t in value.split(",") if t.strip()]
    if not tokens:
        _fail(state, "usage", "--download needs 'all' or at least one resource ID.", 2)
    if "all" in (t.lower() for t in tokens) and len(tokens) > 1:
        _fail(state, "usage", "Pass either --download all or specific resource IDs, not both.", 2)
    ids = None if tokens[0].lower() == "all" else tokens

    def fetch() -> dict[str, Any]:
        return resources.download_resources(class_ref, out, ids=ids, section=section, overwrite=overwrite)

    def render_download(data: dict[str, Any]) -> None:
        for r in data["results"]:
            if r["status"] == "downloaded":
                console.print(f"[green]downloaded[/green] {_esc(_printable(r['path']))} [dim]({r['bytes']:,} bytes)[/dim]")
            elif r["status"] == "exists":
                note = r.get("reason") or "use --overwrite"
                console.print(f"[yellow]exists[/yellow]     {_esc(_printable(r['path']))} [dim]({_esc(note)})[/dim]")
            elif r["status"] == "failed":
                console.print(f"[red]failed[/red]     {_esc(r['title'])}: {_esc(r['reason'])}")
            else:
                link = f" {_esc(r['url'])}" if r.get("url") else ""
                console.print(f"[dim]skipped[/dim]    {_esc(r['title'])}: {_esc(r['reason'])}{link}")
        console.print(
            f"\n{data['downloaded']} downloaded, {data['exists']} already present, {data['skipped']} skipped, "
            f"{data['failed']} failed -> {_esc(_printable(data['out_dir']))}"
        )

    data = _run(state, fetch, render_download)
    if data and data.get("failed"):
        raise typer.Exit(code=4)


@app.command("feed")
def cmd_feed(
    ctx: typer.Context,
    class_ref: str = typer.Argument(..., help="Class alias, course number, partial name, or Piazza ID."),
    limit: int = typer.Option(30, "--limit", "-n", help="Maximum posts to show."),
    offset: int = typer.Option(0, "--offset", help="Pagination offset."),
    folder: Optional[str] = typer.Option(None, "--folder", "-f", help="Filter by folder/tag name."),
    feed_filter: str = typer.Option(
        "all",
        "--filter",
        help="Filter: all, unread, unanswered, following, instructors, or mine.",
    ),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Show recent or filtered posts in a class feed."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def render(res: dict[str, Any]) -> None:
        title = f"Feed: {res['class']['alias']}"
        if res["filter"] != "all":
            title += f" ({res['filter']})"
        if res["folder"]:
            title += f" [{res['folder']}]"
        _print_post_list(res["posts"], title=title)

    _run(
        state,
        lambda: posts.get_feed(class_ref, limit=limit, offset=offset, folder=folder, feed_filter=feed_filter),
        render,
    )


@app.command("unread")
def cmd_unread(
    ctx: typer.Context,
    class_ref: Optional[str] = typer.Argument(None, help="Optional class alias/ID. Omit for all active classes."),
    limit: int = typer.Option(30, "--limit", "-n", help="Maximum posts to show."),
    include_all: bool = typer.Option(False, "--all", "-a", help="Include inactive classes when no class is given."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """List unread posts in one class or across all active classes."""
    state = _state(ctx, as_json=as_json, pretty=pretty)
    title = f"Unread ({class_ref})" if class_ref else "Unread Posts"
    _run(
        state,
        lambda: posts.get_unread_or_unanswered("unread", class_ref, limit=limit, include_inactive=include_all),
        lambda items: _print_post_list(items, title=title),
    )


@app.command("unanswered")
def cmd_unanswered(
    ctx: typer.Context,
    class_ref: Optional[str] = typer.Argument(None, help="Optional class alias/ID. Omit for all active classes."),
    limit: int = typer.Option(30, "--limit", "-n", help="Maximum posts to show."),
    include_all: bool = typer.Option(False, "--all", "-a", help="Include inactive classes when no class is given."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """List unanswered questions in one class or across all active classes."""
    state = _state(ctx, as_json=as_json, pretty=pretty)
    title = f"Unanswered ({class_ref})" if class_ref else "Unanswered Questions"
    _run(
        state,
        lambda: posts.get_unread_or_unanswered("unanswered", class_ref, limit=limit, include_inactive=include_all),
        lambda items: _print_post_list(items, title=title),
    )


@app.command("search")
def cmd_search(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Search keywords."),
    class_ref: Optional[str] = typer.Option(None, "--class", "-c", help="Limit search to one class."),
    limit: int = typer.Option(20, "--limit", "-n", help="Maximum results to return."),
    include_all: bool = typer.Option(False, "--all", "-a", help="Include inactive classes when searching all classes."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Search posts in one class or across all active classes."""
    state = _state(ctx, as_json=as_json, pretty=pretty)
    title = f"Search: {query}" + (f" in {class_ref}" if class_ref else "")
    _run(
        state,
        lambda: posts.search_posts(query, class_ref=class_ref, limit=limit, include_inactive=include_all),
        lambda items: _print_post_list(items, title=title),
    )


@app.command("post")
def cmd_post(
    ctx: typer.Context,
    target: str = typer.Argument(..., help="Post target: <alias>/<nr>, URL, or <nr> with --class."),
    class_ref: Optional[str] = typer.Option(None, "--class", "-c", help="Class alias/ID when passing a bare post number."),
    keep_unread: bool = typer.Option(False, "--keep-unread", help="Mark the post unread again if it was unread before reading."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Read a full Piazza thread (post, answers, followups, and replies)."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def render(thread: dict[str, Any]) -> None:
        nr = thread.get("nr")
        header = f"[{thread['class_alias']}/{nr}] {thread['subject']}" if nr is not None else thread["subject"]
        console.print(f"[bold cyan]{_esc(header)}[/bold cyan]")
        meta = [thread.get("type") or "", thread.get("status") or ""]
        if thread.get("folders"):
            meta.append(", ".join(thread["folders"]))
        if thread.get("created"):
            meta.append(thread["created"])
        console.print(f"[dim]{_esc(' | '.join(m for m in meta if m))}[/dim]")
        console.print(f"[dim]Author: {_esc(thread['author'])}  |  {_esc(thread['url'])}[/dim]\n")
        console.print(_clean_term(thread["body"]), markup=False, highlight=False, emoji=False)

        if thread.get("instructor_answer"):
            ans = thread["instructor_answer"]
            id_part = f" | id={ans['id']}" if ans.get("id") else ""
            console.print(
                f"\n[bold green]Instructor Answer[/bold green] "
                f"[dim]({_esc(ans['author'])} | {_esc(ans['created'])}{_esc(id_part)})[/dim]"
            )
            console.print(_clean_term(ans["body"]), markup=False, highlight=False, emoji=False)

        if thread.get("student_answer"):
            ans = thread["student_answer"]
            badge = " \\[endorsed]" if ans.get("endorsed") else ""
            id_part = f" | id={ans['id']}" if ans.get("id") else ""
            console.print(
                f"\n[bold blue]Student Answer{badge}[/bold blue] "
                f"[dim]({_esc(ans['author'])} | {_esc(ans['created'])}{_esc(id_part)})[/dim]"
            )
            console.print(_clean_term(ans["body"]), markup=False, highlight=False, emoji=False)

        if thread.get("followups"):
            console.print(f"\n[bold]Followup Discussions ({len(thread['followups'])})[/bold]")
            for fu in thread["followups"]:
                status_tag = "resolved" if fu["resolved"] else "unresolved"
                console.print(
                    f"\n  [cyan]#{fu['index']}[/cyan] [bold]{_esc(fu['author'])}[/bold] "
                    f"[dim]({status_tag} | {_esc(fu['created'])} | id={_esc(fu['id'])})[/dim]"
                )
                console.print(f"  {_clean_term(fu['body'])}", markup=False, highlight=False, emoji=False)
                for rep in fu["replies"]:
                    rep_id = f" | id={rep['id']}" if rep.get("id") else ""
                    console.print(
                        f"    [dim]> {_esc(rep['author'])} ({_esc(rep['created'])}{_esc(rep_id)}):[/dim]"
                    )
                    console.print(f"      {_clean_term(rep['body'])}", markup=False, highlight=False, emoji=False)

        if thread.get("keep_unread_error"):
            err_console.print(f"[yellow]Warning:[/yellow] could not restore unread state: {_esc(thread['keep_unread_error'])}")
        elif thread.get("kept_unread") is True:
            console.print("\n[dim]Restored unread state.[/dim]")

    _run(state, lambda: posts.get_post(target, class_ref=class_ref, keep_unread=keep_unread), render)


# --- write commands ------------------------------------------------------------------------


@app.command("new")
def cmd_new(
    ctx: typer.Context,
    class_ref: str = typer.Argument(..., help="Class alias, course number, partial name, or Piazza ID."),
    subject: str = typer.Option(..., "--subject", "-s", help="Post subject/title."),
    body: Optional[str] = typer.Option(None, "--body", "-b", help="Post body text (or '-' to read from stdin)."),
    body_file: Optional[Path] = typer.Option(None, "--body-file", help="Read post body from a file (or '-' for stdin)."),
    folder: list[str] = typer.Option(..., "--folder", "-f", help="Folder/tag name (repeatable)."),
    post_type: str = typer.Option("question", "--type", "-t", help="Post type: question or note."),
    private: bool = typer.Option(False, "--private", help="Make post private to instructors only."),
    anonymous: str = typer.Option("no", "--anonymous", help="Anonymity: no, classmates, or everyone."),
    raw_html: bool = typer.Option(False, "--raw-html", help="Send body as raw HTML without escaping."),
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Create a new Piazza question or note."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def _do() -> None:
        text = _read_body_text(body, body_file)
        with PiazzaClient.from_config() as client:
            prepared = posts.prepare_create_post(
                class_ref,
                post_type=post_type,
                subject=subject,
                body=text,
                folders=folder,
                private=private,
                anonymous=anonymous,
                raw_html=raw_html,
                client=client,
            )
            params = prepared["params"]
            summary = [
                f"Action: create {params['type']} in {prepared['class']['alias']} ({prepared['class']['id']})",
                f"Visibility: {prepared['visibility']}",
                f"Folders: {', '.join(params['folders'])}  |  Anonymous: {params['anonymous']}",
                f"Subject: {params['subject']}",
                f"Body preview: {text.strip()[:160]}",
            ]
            if not _confirm_write(state, summary_lines=summary, dry_run=dry_run, yes=yes, dry_run_payload=prepared):
                return
            result = posts.execute_create_post(prepared, client=client)

            def render(res: dict[str, Any]) -> None:
                console.print(f"[green]Created post[/green] @{res.get('nr')} in [cyan]{_esc(res['class_alias'])}[/cyan]")
                if res.get("url"):
                    console.print(f"[dim]{_esc(res['url'])}[/dim]")

            _emit(state, result, render)

    _run_write(state, dry_run=dry_run, yes=yes, fn=_do)


@app.command("answer")
def cmd_answer(
    ctx: typer.Context,
    target: str = typer.Argument(..., help="Post target: <alias>/<nr>, URL, or <nr> with --class."),
    body: Optional[str] = typer.Option(None, "--body", "-b", help="Answer body text (or '-' for stdin)."),
    body_file: Optional[Path] = typer.Option(None, "--body-file", help="Read answer body from a file."),
    class_ref: Optional[str] = typer.Option(None, "--class", "-c", help="Class alias/ID when passing a bare post number."),
    instructor: bool = typer.Option(False, "--instructor", help="Post as an instructor answer (requires instructor role)."),
    anonymous: str = typer.Option("no", "--anonymous", help="Anonymity: no or classmates."),
    raw_html: bool = typer.Option(False, "--raw-html", help="Send body as raw HTML."),
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Post or update a student (or instructor) answer on a question."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def _do() -> None:
        text = _read_body_text(body, body_file)
        with PiazzaClient.from_config() as client:
            prepared = posts.prepare_answer(
                target,
                body=text,
                class_ref=class_ref,
                instructor=instructor,
                anonymous=anonymous,
                raw_html=raw_html,
                client=client,
            )
            kind_label = "instructor answer" if instructor else "student answer"
            verb = "update" if prepared.get("is_update") else "post"
            summary = [
                f"Action: {verb} {kind_label} on {prepared['class']['alias']}/{prepared['nr']} ({prepared['subject']})",
                f"Anonymous: {prepared['params']['anonymous']}  |  Revision: {prepared['params']['revision']}",
                f"Body preview: {text.strip()[:160]}",
            ]
            if not _confirm_write(state, summary_lines=summary, dry_run=dry_run, yes=yes, dry_run_payload=prepared):
                return
            result = posts.execute_answer(prepared, client=client)

            def render(res: dict[str, Any]) -> None:
                console.print(f"[green]Posted {kind_label}[/green] on [cyan]{_esc(res['class_alias'])}/{res.get('nr')}[/cyan]")
                if res.get("url"):
                    console.print(f"[dim]{_esc(res['url'])}[/dim]")

            _emit(state, result, render)

    _run_write(state, dry_run=dry_run, yes=yes, fn=_do)


@app.command("followup")
def cmd_followup(
    ctx: typer.Context,
    target: str = typer.Argument(..., help="Post target: <alias>/<nr>, URL, or <nr> with --class."),
    body: Optional[str] = typer.Option(None, "--body", "-b", help="Followup text (or '-' for stdin)."),
    body_file: Optional[Path] = typer.Option(None, "--body-file", help="Read followup text from a file."),
    class_ref: Optional[str] = typer.Option(None, "--class", "-c", help="Class alias/ID when passing a bare post number."),
    anonymous: str = typer.Option("no", "--anonymous", help="Anonymity: no or classmates."),
    raw_html: bool = typer.Option(False, "--raw-html", help="Send body as raw HTML."),
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Create a followup discussion on a post."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def _do() -> None:
        text = _read_body_text(body, body_file)
        with PiazzaClient.from_config() as client:
            prepared = posts.prepare_followup(
                target,
                body=text,
                class_ref=class_ref,
                anonymous=anonymous,
                raw_html=raw_html,
                client=client,
            )
            summary = [
                f"Action: create followup on {prepared['class']['alias']}/{prepared['nr']} ({prepared['subject']})",
                f"Anonymous: {prepared['params']['anonymous']}",
                f"Body preview: {text.strip()[:160]}",
            ]
            if not _confirm_write(state, summary_lines=summary, dry_run=dry_run, yes=yes, dry_run_payload=prepared):
                return
            result = posts.execute_followup(prepared, client=client)

            def render(res: dict[str, Any]) -> None:
                console.print(f"[green]Created followup[/green] on [cyan]{_esc(res['class_alias'])}/{res.get('nr')}[/cyan]")
                if res.get("url"):
                    console.print(f"[dim]{_esc(res['url'])}[/dim]")

            _emit(state, result, render)

    _run_write(state, dry_run=dry_run, yes=yes, fn=_do)


@app.command("reply")
def cmd_reply(
    ctx: typer.Context,
    target: str = typer.Argument(..., help="Post target: <alias>/<nr>, URL, or <nr> with --class."),
    followup_ref: str = typer.Argument(..., help="Followup number (e.g. 1 or #1 from `piazza post`) or raw followup ID."),
    body: Optional[str] = typer.Option(None, "--body", "-b", help="Reply text (or '-' for stdin)."),
    body_file: Optional[Path] = typer.Option(None, "--body-file", help="Read reply text from a file."),
    class_ref: Optional[str] = typer.Option(None, "--class", "-c", help="Class alias/ID when passing a bare post number."),
    anonymous: str = typer.Option("no", "--anonymous", help="Anonymity: no or classmates."),
    raw_html: bool = typer.Option(False, "--raw-html", help="Send body as raw HTML."),
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Reply to a followup discussion on a post."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def _do() -> None:
        text = _read_body_text(body, body_file)
        with PiazzaClient.from_config() as client:
            prepared = posts.prepare_reply(
                target,
                followup_ref,
                body=text,
                class_ref=class_ref,
                anonymous=anonymous,
                raw_html=raw_html,
                client=client,
            )
            summary = [
                f"Action: reply to followup {prepared['followup_id']} on {prepared['class']['alias']}/{prepared['nr']}",
                f"Followup preview: {prepared['followup_preview']}",
                f"Anonymous: {prepared['params']['anonymous']}",
                f"Reply preview: {text.strip()[:160]}",
            ]
            if not _confirm_write(state, summary_lines=summary, dry_run=dry_run, yes=yes, dry_run_payload=prepared):
                return
            result = posts.execute_reply(prepared, client=client)

            def render(res: dict[str, Any]) -> None:
                console.print(f"[green]Posted reply[/green] on [cyan]{_esc(res['class_alias'])}/{res.get('nr')}[/cyan]")
                if res.get("url"):
                    console.print(f"[dim]{_esc(res['url'])}[/dim]")

            _emit(state, result, render)

    _run_write(state, dry_run=dry_run, yes=yes, fn=_do)


@app.command("edit")
def cmd_edit(
    ctx: typer.Context,
    target: str = typer.Argument(..., help="Post target: <alias>/<nr>, URL, or <nr> with --class."),
    body: Optional[str] = typer.Option(None, "--body", "-b", help="Updated body text (or '-' for stdin)."),
    body_file: Optional[Path] = typer.Option(None, "--body-file", help="Read updated body from a file."),
    subject: Optional[str] = typer.Option(None, "--subject", "-s", help="Updated subject (for main posts)."),
    item_id: Optional[str] = typer.Option(None, "--item", help="Specific followup/reply/answer ID in this post to edit."),
    class_ref: Optional[str] = typer.Option(None, "--class", "-c", help="Class alias/ID when passing a bare post number."),
    raw_html: bool = typer.Option(False, "--raw-html", help="Send body as raw HTML."),
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Edit a post, answer, followup, or reply."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def _do() -> None:
        text = _read_body_text(body, body_file)
        with PiazzaClient.from_config() as client:
            prepared = posts.prepare_edit(
                target,
                body=text,
                subject=subject,
                item_id=item_id,
                class_ref=class_ref,
                raw_html=raw_html,
                client=client,
            )
            summary = [
                f"Action: edit {prepared['target_kind']} ({prepared['params']['cid']}) on {prepared['class']['alias']}/{prepared['nr']}",
                f"Current preview: {prepared.get('item_preview') or ''}",
                f"New body preview: {text.strip()[:160]}",
            ]
            if not _confirm_write(state, summary_lines=summary, dry_run=dry_run, yes=yes, dry_run_payload=prepared):
                return
            result = posts.execute_edit(prepared, client=client)

            def render(res: dict[str, Any]) -> None:
                console.print(f"[green]Updated[/green] [cyan]{_esc(res['class_alias'])}/{res.get('nr')}[/cyan]")

            _emit(state, result, render)

    _run_write(state, dry_run=dry_run, yes=yes, fn=_do)


@app.command("delete")
def cmd_delete(
    ctx: typer.Context,
    target: str = typer.Argument(..., help="Post target: <alias>/<nr>, URL, or <nr> with --class."),
    item_id: Optional[str] = typer.Option(None, "--item", help="Specific followup/reply/answer ID in this post to delete."),
    class_ref: Optional[str] = typer.Option(None, "--class", "-c", help="Class alias/ID when passing a bare post number."),
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Delete a post, answer, followup, or reply."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def _do() -> None:
        with PiazzaClient.from_config() as client:
            prepared = posts.prepare_delete(target, item_id=item_id, class_ref=class_ref, client=client)
            kind = (
                f"{prepared['item_type']} {prepared['cid']} in @{prepared['nr']}"
                if prepared["is_item"]
                else f"post @{prepared['nr']} ({prepared['subject']})"
            )
            summary = [
                f"Action: DELETE {kind} in {prepared['class']['alias']} ({prepared['class']['id']})",
                f"Target preview: {prepared.get('item_preview') or ''}",
            ]
            if not _confirm_write(state, summary_lines=summary, dry_run=dry_run, yes=yes, dry_run_payload=prepared):
                return
            result = posts.execute_delete(prepared, client=client)

            def render(res: dict[str, Any]) -> None:
                console.print(f"[green]Deleted[/green] {_esc(res['cid'])} from [cyan]{_esc(res['class_alias'])}[/cyan]")

            _emit(state, result, render)

    _run_write(state, dry_run=dry_run, yes=yes, fn=_do)


@app.command("browse")
def cmd_browse(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Course number, name, or keyword to search for."),
    term: Optional[str] = typer.Option(None, "--term", "-t", help="Academic term (defaults to your current term)."),
    school: Optional[str] = typer.Option(None, "--school", "-s", help="School name or email domain (defaults to your school)."),
    include_scraped: bool = typer.Option(False, "--all", "-a", help="Include inactive/scraped catalog entries without a Piazza ID."),
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Search available Piazza classes at your school to find class IDs to enroll in."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def render(d: dict[str, Any]) -> None:
        school_name = d["school"].get("name") or d["school"].get("email") or "School"
        cls_list = d["classes"]
        if not cls_list:
            console.print(
                f"[dim]No joinable classes matching {_esc(repr(d['query']))} in {_esc(school_name)} ({_esc(d['term'])}).[/dim]"
            )
            return
        table = _table(f"Classes: {school_name} ({d['term']})")
        table.add_column("Piazza ID", style="cyan", no_wrap=True)
        table.add_column("Course")
        table.add_column("Instructor")
        table.add_column("Students", justify="right")
        table.add_column("Status")
        for c in cls_list:
            label = f"{c['course_number']} - {c['name']}" if c["course_number"] else c["name"]
            status_text = "enrolled" if c["enrolled"] else c["status"]
            table.add_row(
                _esc(c["id"] or "-"),
                _esc(label),
                _esc(c["prof"] or "-"),
                str(c["students"]),
                _esc(status_text),
            )
        console.print(table)

    _run(
        state,
        lambda: courses.browse_classes(query, term=term, school=school, include_scraped=include_scraped),
        render,
    )


def _read_access_code(code: str | None) -> str | None:
    if code is None:
        return None
    if code == "-":
        if _stdin_is_tty():
            entered = typer.prompt("Class access code", hide_input=True, err=True)
            if not entered.strip():
                raise ValueError("Access code cannot be empty.")
            return entered.strip()
        if sys.stdin is None:
            raise ValueError("Cannot read access code from stdin (no stdin stream attached).")
        entered = sys.stdin.read().strip()
        if not entered:
            raise ValueError("Access code read from stdin was empty.")
        return entered
    if not code.strip():
        raise ValueError("Access code cannot be empty or whitespace.")
    return code.strip()


@app.command("enroll")
def cmd_enroll(
    ctx: typer.Context,
    target: str = typer.Argument(..., help="Piazza class ID (from `piazza browse`) or class URL."),
    code: Optional[str] = typer.Option(
        None,
        "--code",
        help="Optional class access code if required (pass '-' to prompt hidden or read from stdin).",
    ),
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Self-enroll in a Piazza class as a student."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def _do() -> None:
        resolved_code = _read_access_code(code)
        with PiazzaClient.from_config() as client:
            prepared = courses.prepare_enroll(target, code=resolved_code, client=client)
            summary = [
                f"Action: enroll as student in class {prepared['nid']}",
                f"URL: {prepared['url']}",
                f"Account email: {prepared['email']}",
                f"Access code: {'provided' if prepared['has_access_code'] else 'none'}",
            ]
            # Redact raw access code in dry-run payload output
            dry_payload = dict(prepared)
            if prepared["has_access_code"]:
                redacted_params = dict(prepared["params"])
                redacted_params["codes"] = {prepared["nid"]: "<redacted>"}
                dry_payload["params"] = redacted_params
            if not _confirm_write(state, summary_lines=summary, dry_run=dry_run, yes=yes, dry_run_payload=dry_payload):
                return
            result = courses.execute_enroll(prepared, client=client)

            def render(res: dict[str, Any]) -> None:
                label = res.get("class_name") or res["class_id"]
                if res.get("verified"):
                    console.print(
                        f"[green]Enrolled[/green] in [cyan]{_esc(res['class_alias'])}[/cyan] ({_esc(label)})"
                    )
                else:
                    console.print(
                        f"[yellow]Enrollment request acknowledged[/yellow] for "
                        f"[cyan]{_esc(res['class_alias'])}[/cyan] ({_esc(label)}); "
                        "membership not yet verified in user.status."
                    )
                if res.get("url"):
                    console.print(f"[dim]{_esc(res['url'])}[/dim]")

            _emit(state, result, render)

    _run_write(state, dry_run=dry_run, yes=yes, fn=_do)


@app.command("drop")
def cmd_drop(
    ctx: typer.Context,
    class_ref: str = typer.Argument(..., help="Enrolled class exact alias, course number, Piazza ID, or URL."),
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Drop (unenroll from) a Piazza class."""
    state = _state(ctx, as_json=as_json, pretty=pretty)

    def _do() -> None:
        with PiazzaClient.from_config() as client:
            prepared = courses.prepare_drop(class_ref, client=client)
            cls = prepared["class"]
            name_part = cls.get("name") or cls["id"]
            course_line = f"{name_part} ({cls['term']})" if cls.get("term") else name_part
            summary = [
                f"Action: DROP (unenroll from) {cls['alias']} ({cls['id']})",
                f"Course: {course_line}",
            ]
            if not _confirm_write(state, summary_lines=summary, dry_run=dry_run, yes=yes, dry_run_payload=prepared):
                return
            result = courses.execute_drop(prepared, client=client)

            def render(res: dict[str, Any]) -> None:
                label = res.get("class_name") or res["class_id"]
                console.print(
                    f"[green]Dropped[/green] [cyan]{_esc(res['class_alias'])}[/cyan] ({_esc(label)})"
                )

            _emit(state, result, render)

    _run_write(state, dry_run=dry_run, yes=yes, fn=_do)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
