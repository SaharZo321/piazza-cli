# piazza-cli (`piazza`)

Lightweight, cross-platform Python CLI (Windows, macOS, Linux) for Piazza (read and write). Talks directly to Piazza's internal JSON-RPC API (`/logic/api`) using `httpx`.

## Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/) (or `pipx` / `pip`):

```bash
# Install directly from GitHub (recommended, no clone needed)
uv tool install git+https://github.com/SaharZo321/piazza-cli.git

# With optional browser cookie import support (--browser)
uv tool install "piazza-cli[browser] @ git+https://github.com/SaharZo321/piazza-cli.git"

# Or with pipx / pip
pipx install git+https://github.com/SaharZo321/piazza-cli.git

# Or clone and install locally
git clone https://github.com/SaharZo321/piazza-cli.git
cd piazza-cli
uv tool install .
```

Both `piazza-cli` and the short alias `piazza` are installed.

## Authentication

Session cookies are stored via `platformdirs` (`~/.config/piazza-cli/config.json` on Linux) with `0600` permissions on POSIX. Passwords are never stored.

```bash
# Email + password (prompts privately; works on headless Linux)
piazza auth login

# Paste session_id or Cookie header (works with school SSO)
piazza auth login --cookie

# Optional: import cookies from a local browser (requires piazza-cli[browser])
piazza auth login --browser chrome

# Verify or clear saved session
piazza auth status
piazza auth logout
```

Environment variables:
- `PIAZZA_SESSION_ID`: supply a `session_id` directly for headless scripts/CI (does not mix with disk cookies).
- `PIAZZA_CONFIG`: override the config file path.
- `PIAZZA_BASE_URL`: override the Piazza base URL (must be `https://`; clears saved cookies from a different origin).

## Class Aliases

Classes get automatic short aliases (for example `cs101`). You can also manage custom aliases:

```bash
piazza alias set algo cs101
piazza alias list
piazza alias rm algo
```

## Read Commands

```bash
piazza classes [--all]                                # list enrolled classes + aliases
piazza browse "3961" [--term "Fall 2026"] [--school ...]  # search joinable classes at your school
piazza info cs101                                     # syllabus, office hours, folders, staff
piazza folders cs101                                  # list folder/tag names
piazza resources cs101                                # course resources (lecture notes, homework files, links)
piazza resources cs101 -s "lecture notes"             # one resource section
piazza resources cs101 -d all -o ./cs101-files        # download all files (skips existing; --overwrite to replace)
piazza resources cs101 -d <id>,<id>                   # download specific resources by ID
piazza feed cs101 --limit 20 --folder hw1             # recent or filtered class feed
piazza feed cs101 --filter unread                     # filters: all, unread, unanswered, following, instructors, mine
piazza unread [cs101]                                 # unread posts (one or all classes)
piazza unanswered [cs101]                             # unanswered questions
piazza search "midterm" [--class cs101]               # search one or all active classes
piazza post cs101/42 [--keep-unread]                  # full thread view
piazza post https://piazza.com/class/<nid>/post/42    # URL targets work too (?cid=42 also supported)
```

Downloads never overwrite by default: a file whose name already exists in `--out` is reported as `exists` (its contents are not compared), so re-running only fetches new files. Resources that share a name get an ID suffix, e.g. `hw1 (<id>).pdf`. Use `--overwrite` to refresh files.

## Write Commands (Safe by Default)

Every write command supports `--dry-run` to preview the exact payload without sending a mutation. In an interactive terminal (TTY), writes prompt for confirmation; in non-interactive/agent mode, `--yes` is required (checked before any network call).

All body-taking commands accept `--body <text>`, `--body-file <path>`, or `-` / piped stdin.

```bash
piazza new cs101 -s "HW2 question" -b "Clarification on Q3?" -f hw2 --private --dry-run
piazza new cs101 -s "HW2 question" -b "Clarification on Q3?" -f hw2 --type note --anonymous classmates --yes

piazza answer cs101/42 -b "Use dynamic programming..." --yes
piazza answer cs101/42 -b "Official solution..." --instructor --yes
piazza followup cs101/42 -b "Does this also apply to part (b)?" --yes
piazza reply cs101/42 1 -b "Yes, same complexity." --yes
piazza edit cs101/42 -s "Updated title" -b "Updated body" --yes
piazza edit cs101/42 --item <followup_id> -b "Edited followup" --yes
piazza delete cs101/42 --item <followup_id> --yes

piazza enroll <class_id_or_url> [--code <access_code>] --yes   # self-enroll in a class
piazza drop cs101 --yes                                        # drop (unenroll from) a class
```

## Output & Exit Codes

- Interactive terminal: Rich tables and readable thread transcripts.
- Piped stdout (or `--json` / `--pretty`): clean JSON.
- JSON error shape: `{"ok": false, "error": {"code": "...", "message": "..."}, "exit_code": N}`.
- Exit codes:
  - `0`: success
  - `2`: usage/validation error or missing `--yes` in non-interactive mode
  - `3`: authentication error (missing/expired/invalid session)
  - `4`: Piazza API or network error
  - `130`: cancelled by user

## Disclaimer

This is an unofficial, independent project and is not affiliated with, endorsed by, or supported by Piazza Technologies, Inc. It interacts with Piazza's unofficial internal API, which may change without notice.
