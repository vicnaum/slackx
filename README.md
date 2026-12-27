# slackx

Slack data for AI agents: a CLI that keeps a **local, searchable copy of your Slack workspace** (channels, threads, DMs) and can **reply as you**. It uses the official Slack API through your own small internal app. Ships a Claude/Cursor/Codex skill.

A sibling of [`tgx`](https://github.com/vicnaum/telegramFetcher), [`reddx`](https://github.com/vicnaum/reddx), [`threadx`](https://github.com/vicnaum/threadx) and [`shoppr`](https://github.com/vicnaum/shoppr). One Python file, no dependencies.

## Why a local copy

Reading Slack through an MCP server or the API means one slow request per page, every time. slackx downloads each message once into SQLite with full-text search, so an agent can read or search months of history instantly and only calls Slack to fetch what's new or to post.

Slack's 2025 limit of 15 messages per request applies to commercially distributed apps outside the Marketplace. An internal app that you create for your own workspace [keeps the higher limits](https://docs.slack.dev/changelog/2025/05/29/rate-limit-changes-for-non-marketplace-apps).

## Install the CLI (global)

Python 3.10 or newer required.

```bash
uv tool install git+https://github.com/vicnaum/slackx
```

Or from a clone: `git clone https://github.com/vicnaum/slackx.git && cd slackx && uv tool install .` (`pipx install .` works too).

## Install the skill

Copy `skills/slackx/` into your agent's skills directory:

```bash
cp -r skills/slackx ~/.claude/skills/slackx   # Claude Code
cp -r skills/slackx ~/.cursor/skills/slackx   # Cursor
cp -r skills/slackx ~/.codex/skills/slackx    # Codex
```

## Connect your workspace (once)

1. Open https://api.slack.com/apps?new_app=1 and choose **Paste a manifest**.
2. Paste the contents of [`manifest.json`](manifest.json), pick your workspace, then **Create and Install** and **Allow**. Some workspaces need an admin to approve the app first.
3. On the app's **Install App** page, copy the **User OAuth Token** (`xoxp-...`).
4. Save it. It's checked with Slack and stored with owner-only permissions:

```bash
slackx auth               # paste at a hidden prompt
slackx auth --clipboard   # or take it from the clipboard (macOS)
```

> ⚠️ The token can read everything you can see in Slack, DMs included, and post as you. Treat it like a password, and check that your workspace's rules allow a personal archive. To revoke access, remove the app in Slack.

## Usage

```bash
slackx sync                                  # fetch new messages from every conversation
slackx recent --since 24h                    # everything new, all conversations
slackx read general -n 50                    # latest messages; also @person or an id
slackx read "https://example.slack.com/archives/C0123456789/p1700000000000100"   # the thread behind a link
slackx search "deploy*" -c general -a ann --since 7d
slackx send general "On it"                  # preview only
slackx send general "On it" --yes            # really sends
```

| Command | What it does |
|---|---|
| `auth` | Check and store the token. |
| `sync [channel...]` | Fetch new messages and thread replies. `--full` re-reads everything, `--days N` sets how far back edits and new replies are picked up (default 30). |
| `channels` | List conversations with message counts, last message and sync errors. |
| `read <channel\|@person\|id\|link>` | Latest messages, or one thread. `-n`, `--since`, `--thread`, `--json`. |
| `recent` | Messages from all conversations since `--since` (default `24h`). `--json`. |
| `search <query>` | [FTS5](https://www.sqlite.org/fts5.html#full_text_query_syntax) search: words, `"exact phrase"`, `a OR b`, `prefix*`. `-c`, `-a`, `--since`, `-n`, `--json`. `--remote` uses Slack's own search. |
| `send <target> <text>` | Post as you. A message link as the target replies in its thread, `-` reads the text from stdin. |
| `react <link> <emoji>` | Add an emoji reaction. |

`send` and `react` only show a preview unless you add `--yes`, so an agent can show you the exact text first.

## Limits

- It syncs when you run it, not live.
- Edits to messages older than the `--days` window, and replies on threads that were quiet for longer than that, need `sync --full`.
- Messages deleted in Slack stay in your archive.
- File names are archived, file contents are not.
- `send @person` needs a DM that already exists.

## Data

Everything lives in `~/.config/slackx/`: `token` and `slackx.db` (SQLite, unencrypted, readable only by your user). For a second workspace, set another folder with `SLACKX_HOME`.

## Development

```bash
python3 test_slackx.py   # offline, against a fake Slack
```

## License

MIT
