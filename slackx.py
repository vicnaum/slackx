#!/usr/bin/env python3
"""slackx: a Slack workspace in a local SQLite archive, plus reply. Stdlib only."""
import argparse, datetime as dt, getpass, json, os, re, sqlite3, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

HOME = Path(os.environ.get("SLACKX_HOME", Path.home() / ".config/slackx"))
API = "https://slack.com/api/"
DAY = 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, name TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS channels(id TEXT PRIMARY KEY, name TEXT, type TEXT, is_member INT,
  is_archived INT, raw TEXT, synced_ts REAL, error TEXT);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, channel TEXT, ts TEXT, t REAL, user TEXT,
  author TEXT, body TEXT, thread_ts TEXT, reply_count INT, latest_reply TEXT, raw TEXT,
  UNIQUE(channel, ts));
CREATE INDEX IF NOT EXISTS m_time ON messages(channel, t);
CREATE INDEX IF NOT EXISTS m_thread ON messages(channel, thread_ts);
CREATE TABLE IF NOT EXISTS threads(channel TEXT, ts TEXT, latest_reply TEXT, PRIMARY KEY(channel, ts));
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(body, content='messages', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS m_ai AFTER INSERT ON messages BEGIN
  INSERT INTO fts(rowid, body) VALUES (new.id, new.body); END;
CREATE TRIGGER IF NOT EXISTS m_ad AFTER DELETE ON messages BEGIN
  INSERT INTO fts(fts, rowid, body) VALUES ('delete', old.id, old.body); END;
CREATE TRIGGER IF NOT EXISTS m_au AFTER UPDATE OF body ON messages BEGIN
  INSERT INTO fts(fts, rowid, body) VALUES ('delete', old.id, old.body);
  INSERT INTO fts(rowid, body) VALUES (new.id, new.body); END;
"""


class SlackError(Exception):
    pass


def die(msg):
    sys.exit(f"slackx: {msg}")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def db():
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    con = sqlite3.connect(HOME / "slackx.db")
    os.chmod(HOME / "slackx.db", 0o600)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def token():
    try:
        return (HOME / "token").read_text().strip()
    except FileNotFoundError:
        die("no token yet, run: slackx auth")


def call(method, tok=None, **params):
    """One Web API call. Waits on 429. Network errors are retried for reads only (no double posts)."""
    write = method.startswith(("chat.", "reactions."))
    data = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}).encode()
    req = urllib.request.Request(API + method, data=data,
                                 headers={"Authorization": "Bearer " + (tok or token())})
    failures = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = int(e.headers.get("Retry-After", "30")) + 1
                log(f"  rate limited on {method}, waiting {wait}s")
                time.sleep(wait)
                continue
            if write or e.code < 500 or failures >= 4:
                raise SlackError(f"{method}: HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            if write:
                raise SlackError(f"{method}: {e}. It may or may not have gone through, check Slack")
            if failures >= 4:
                raise SlackError(f"{method}: {e}")
        else:
            if out.get("ok"):
                return out
            need = f" (needs scope {out['needed']})" if out.get("needed") else ""
            raise SlackError(f"{method}: {out.get('error')}{need}")
        failures += 1
        time.sleep(2 ** failures)


def pages(method, key, **params):
    cursor = None
    while True:
        out = call(method, cursor=cursor, **params)
        yield out.get(key, [])
        cursor = (out.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return


# ---------- text ----------

def unslack(text, users, channels):
    def sub(m):
        ref, _, label = m.group(1).partition("|")
        if ref.startswith("@"):
            return "@" + users.get(ref[1:], label or ref[1:])
        if ref.startswith("#"):
            return "#" + (label or channels.get(ref[1:], ref[1:]))
        if ref.startswith("!"):
            return label or "@" + ref[1:].split("^")[0]
        return f"{label} ({ref})" if label and label not in ref else ref
    text = re.sub(r"<([^<>\n]+)>", sub, text or "")
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def body_of(m, users, channels):
    parts = [m.get("text") or ""]
    for a in m.get("attachments") or []:
        bits = [a.get(k) for k in ("pretext", "title", "text") if a.get(k)]
        parts += bits or [a.get("fallback") or ""]
    out = [unslack(p, users, channels) for p in parts if p]
    out += [f"[file: {f.get('title') or f.get('name') or f.get('id')}]" for f in m.get("files") or []]
    if m.get("subtype") == "huddle_thread":
        out.append("[huddle]")
    return "\n".join(dict.fromkeys(out))


# ---------- sync ----------

def names(con):
    return (dict(con.execute("SELECT id, name FROM users").fetchall()),
            dict(con.execute("SELECT id, name FROM channels").fetchall()))


def save(con, channel, msgs, users, channels):
    new = 0
    for m in msgs:
        new += not con.execute("SELECT 1 FROM messages WHERE channel=? AND ts=?", (channel, m["ts"])).fetchone()
        author = (users.get(m.get("user")) or m.get("username")
                  or (m.get("bot_profile") or {}).get("name") or m.get("user") or m.get("bot_id") or "?")
        con.execute(
            """INSERT INTO messages(channel,ts,t,user,author,body,thread_ts,reply_count,latest_reply,raw)
               VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(channel,ts) DO UPDATE SET author=excluded.author,
               body=excluded.body, thread_ts=excluded.thread_ts, reply_count=excluded.reply_count,
               latest_reply=excluded.latest_reply, raw=excluded.raw""",
            (channel, m["ts"], float(m["ts"]), m.get("user"), author, body_of(m, users, channels),
             m.get("thread_ts"), m.get("reply_count") or 0, m.get("latest_reply"),
             json.dumps(m, ensure_ascii=False)))
    return new


def sync_directory(con):
    for page in pages("users.list", "members", limit=200):
        for u in page:
            p = u.get("profile") or {}
            name = p.get("display_name") or p.get("real_name") or u.get("name") or u["id"]
            con.execute("INSERT OR REPLACE INTO users VALUES(?,?,?)", (u["id"], name, json.dumps(u, ensure_ascii=False)))
    users, _ = names(con)
    for page in pages("conversations.list", "channels", limit=200,
                      types="public_channel,private_channel,mpim,im"):
        for c in page:
            kind = ("im" if c.get("is_im") else "mpim" if c.get("is_mpim")
                    else "private" if c.get("is_private") else "public")
            name = "@" + users.get(c.get("user"), c.get("user") or "?") if kind == "im" else c.get("name") or c["id"]
            con.execute(
                """INSERT INTO channels(id,name,type,is_member,is_archived,raw) VALUES(?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name, type=excluded.type,
                   is_member=excluded.is_member, is_archived=excluded.is_archived, raw=excluded.raw""",
                (c["id"], name, kind, int(kind in ("im", "mpim") or bool(c.get("is_member"))),
                 int(bool(c.get("is_archived"))), json.dumps(c, ensure_ascii=False)))
    con.commit()


def sync_channel(con, ch, full, days):
    users, channels = names(con)
    cid, started, new = ch["id"], time.time(), 0
    oldest = 0 if full or not ch["synced_ts"] else ch["synced_ts"] - days * DAY
    parents = {}
    for page in pages("conversations.history", "messages", channel=cid, limit=500,
                      oldest=f"{oldest:.6f}" if oldest else None):
        new += save(con, cid, page, users, channels)
        con.commit()
        parents.update({m["ts"]: m.get("latest_reply") for m in page if m.get("reply_count")})
    # Threads older than the window that were recently active may have new replies too.
    for r in con.execute("SELECT ts FROM threads WHERE channel=? AND CAST(latest_reply AS REAL)>?", (cid, oldest)):
        parents.setdefault(r["ts"], None)
    done = dict(con.execute("SELECT ts, latest_reply FROM threads WHERE channel=?", (cid,)).fetchall())
    for ts, latest in parents.items():
        if latest and done.get(ts) == latest and not full:
            continue
        replies = [m for page in pages("conversations.replies", "messages", channel=cid, ts=ts, limit=500) for m in page]
        new += save(con, cid, replies, users, channels)
        last = latest or max((m["ts"] for m in replies), key=float, default=ts)
        con.execute("INSERT OR REPLACE INTO threads VALUES(?,?,?)", (cid, ts, last))
        con.commit()
    # Only now is the channel complete; an interrupted first sync starts over.
    con.execute("UPDATE channels SET synced_ts=?, error=NULL WHERE id=?", (started, cid))
    con.commit()
    return new


def cmd_sync(con, a):
    sync_directory(con)
    rows = [resolve(con, c) for c in a.channel] if a.channel else con.execute(
        "SELECT * FROM channels ORDER BY is_member DESC, type, name").fetchall()
    total, failed, skipped = 0, [], []
    for ch in rows:
        try:
            n = sync_channel(con, ch, a.full, a.days)
        except SlackError as e:
            con.execute("UPDATE channels SET error=? WHERE id=?", (str(e), ch["id"]))
            con.commit()
            if ch["type"] == "im" and "channel_not_found" in str(e):  # listed by Slack, but not readable
                skipped.append(ch["name"])
            else:
                failed.append(f"{ch['name']}: {e}")
            continue
        total += n
        if n:
            log(f"  {ch['name']}: +{n}")
    print(f"{total} new messages, {len(rows) - len(failed) - len(skipped)} of {len(rows)} conversations synced"
          + (f" (Slack does not open: {', '.join(skipped)})" if skipped else ""))
    if failed:
        print("FAILED:\n  " + "\n  ".join(failed))
        sys.exit(1)


# ---------- lookup ----------

def parse_link(s):
    """Slack permalink -> (channel, ts, thread_ts)"""
    m = re.search(r"/archives/([A-Z0-9]+)(?:/p(\d+)(\d{6}))?", s)
    if not m:
        return None
    q = urllib.parse.parse_qs(urllib.parse.urlparse(s).query)
    return m[1], f"{m[2]}.{m[3]}" if m[2] else None, q.get("thread_ts", [None])[0]


def resolve(con, s):
    link = parse_link(s)
    key = link[0] if link else s
    rows = con.execute("SELECT * FROM channels WHERE id=?", (key,)).fetchall() or con.execute(
        "SELECT * FROM channels WHERE lower(name)=lower(?)", (key.lstrip("#"),)).fetchall()
    if not rows:
        die(f"no conversation called {s!r}, see: slackx channels")
    if len(rows) > 1:
        die(f"{s!r} is ambiguous, use an id: " + ", ".join(r["id"] for r in rows))
    return rows[0]


def since(s):
    m = re.fullmatch(r"(\d+)([hdw])", s)
    if m:
        return time.time() - int(m[1]) * {"h": 3600, "d": DAY, "w": 7 * DAY}[m[2]]
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except ValueError:
        die(f"bad date {s!r}, use 2026-12-01 or 24h / 7d / 2w")


def show(rows, as_json, with_channel=False):
    if as_json:
        print(json.dumps([{k: r[k] for k in r.keys() if k != "raw"} for r in rows], ensure_ascii=False, indent=1))
        return
    for r in rows:
        when = dt.datetime.fromtimestamp(r["t"]).strftime("%Y-%m-%d %H:%M")
        where = f"{r['channel_name']} " if with_channel else ""
        reply = "  > " if r["thread_ts"] and r["thread_ts"] != r["ts"] else ""
        thread = f" [{r['reply_count']} replies]" if r["reply_count"] else ""
        print(f"{reply}{when} {where}{r['author']} ({r['ts']}){thread}: " + r["body"].replace("\n", "\n    "))


SELECT = "SELECT m.*, c.name AS channel_name FROM messages m JOIN channels c ON c.id=m.channel"


def cmd_read(con, a):
    ch = resolve(con, a.channel)
    link = parse_link(a.channel)
    thread = a.thread or (link and (link[2] or link[1]))
    if thread:
        rows = con.execute(SELECT + " WHERE m.channel=? AND (m.ts=? OR m.thread_ts=?) ORDER BY m.t",
                           (ch["id"], thread, thread)).fetchall()
    else:
        rows = con.execute(SELECT + " WHERE m.channel=? AND m.t>=? ORDER BY m.t DESC LIMIT ?",
                           (ch["id"], since(a.since) if a.since else 0, a.limit)).fetchall()[::-1]
    show(rows, a.json)


def cmd_recent(con, a):
    rows = con.execute(SELECT + " WHERE m.t>=? ORDER BY c.name, m.t", (since(a.since),)).fetchall()
    show(rows, a.json, True)


def cmd_search(con, a):
    if a.remote:
        out = call("search.messages", query=a.query, count=min(a.limit, 100), sort="timestamp")["messages"]
        for m in out["matches"]:
            print(f"{(m.get('channel') or {}).get('name')} {m.get('username')} ({m['ts']}): {m.get('text')}\n    {m.get('permalink')}")
        log(f"{len(out['matches'])} of {out['total']} matches on Slack")
        return
    where, args = "", []
    if a.channel:
        where, args = where + " AND m.channel=?", args + [resolve(con, a.channel)["id"]]
    if a.author:
        where, args = where + " AND m.author LIKE ?", args + [f"%{a.author}%"]
    if a.since:
        where, args = where + " AND m.t>=?", args + [since(a.since)]
    sql = SELECT + f" JOIN fts ON fts.rowid=m.id WHERE fts MATCH ?{where} ORDER BY m.t DESC LIMIT ?"
    try:
        rows = con.execute(sql, [a.query, *args, a.limit]).fetchall()
    except sqlite3.OperationalError:  # not valid FTS syntax (URLs, dashes): search the words literally
        words = " ".join('"' + w.replace('"', '""') + '"' for w in a.query.split())
        rows = con.execute(sql, [words, *args, a.limit]).fetchall()
    show(rows, a.json, True)


def cmd_channels(con, a):
    for r in con.execute("""SELECT c.*, count(m.id) n, max(m.t) last FROM channels c
                            LEFT JOIN messages m ON m.channel=c.id GROUP BY c.id ORDER BY last DESC"""):
        last = dt.datetime.fromtimestamp(r["last"]).strftime("%Y-%m-%d %H:%M") if r["last"] else "-"
        state = r["error"] or ("" if r["synced_ts"] else "never synced")
        print(f"{r['id']}  {r['type']:<8}{r['n']:>7}  {last:<17} {r['name']} {state}")


# ---------- write ----------

def cmd_send(con, a):
    ch, link = resolve(con, a.channel), parse_link(a.channel)
    thread = a.thread or (link and (link[2] or link[1]))
    text = sys.stdin.read().strip() if a.text == "-" else a.text
    if not text:
        die("empty message")
    print(f"To: {ch['name']} ({ch['type']}, {ch['id']})" + (f", in thread {thread}" if thread else "") + f"\n---\n{text}\n---")
    if not a.yes:
        print("PREVIEW ONLY, nothing sent. Add --yes to send.")
        return
    out = call("chat.postMessage", channel=ch["id"], text=text, thread_ts=thread)
    save(con, ch["id"], [out["message"] | {"ts": out["ts"]}], *names(con))
    con.commit()
    print("sent, ts " + out["ts"])


def cmd_react(con, a):
    link = parse_link(a.link)
    if not link or not link[1]:
        die("react needs a message link")
    if not a.yes:
        print(f"PREVIEW ONLY: would add :{a.emoji}: to {link[0]} {link[1]}. Add --yes.")
        return
    call("reactions.add", channel=link[0], timestamp=link[1], name=a.emoji.strip(":"))
    print("reacted")


def cmd_auth(con, a):
    tok = (subprocess.run(["pbpaste"], capture_output=True, text=True).stdout if a.clipboard
           else getpass.getpass("User OAuth Token (xoxp-...): ")).strip()
    if not tok.startswith("xoxp-"):
        die("that is not a User OAuth Token (it starts with xoxp-)")
    who = call("auth.test", tok=tok)
    path = HOME / "token"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    os.chmod(path, 0o600)
    print(f"connected to {who['team']} as {who['user']}")


def main():
    p = argparse.ArgumentParser(prog="slackx", description=__doc__)
    s = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help):
        q = s.add_parser(name, help=help)
        q.set_defaults(fn=fn)
        return q
    q = add("auth", cmd_auth, "store the token")
    q.add_argument("--clipboard", action="store_true", help="take the token from the clipboard")
    q = add("sync", cmd_sync, "fetch new messages")
    q.add_argument("channel", nargs="*")
    q.add_argument("--full", action="store_true", help="re-read everything (edits and replies on old threads)")
    q.add_argument("--days", type=float, default=30, help="re-read this many days before the last sync (30)")
    add("channels", cmd_channels, "list conversations with counts")
    q = add("read", cmd_read, "latest messages of a channel, DM, thread or link")
    q.add_argument("channel")
    q.add_argument("--thread")
    q.add_argument("--since")
    q.add_argument("-n", "--limit", type=int, default=50)
    q.add_argument("--json", action="store_true")
    q = add("recent", cmd_recent, "everything new across all conversations")
    q.add_argument("--since", default="24h")
    q.add_argument("--json", action="store_true")
    q = add("search", cmd_search, "full-text search")
    q.add_argument("query")
    q.add_argument("-c", "--channel")
    q.add_argument("-a", "--author")
    q.add_argument("--since")
    q.add_argument("-n", "--limit", type=int, default=30)
    q.add_argument("--json", action="store_true")
    q.add_argument("--remote", action="store_true", help="use Slack's own search")
    q = add("send", cmd_send, "send as you (preview unless --yes)")
    q.add_argument("channel", help="name, @person, id or message link (replies in its thread)")
    q.add_argument("text", help="message, or - for stdin")
    q.add_argument("--thread")
    q.add_argument("--yes", action="store_true")
    q = add("react", cmd_react, "add an emoji (preview unless --yes)")
    q.add_argument("link")
    q.add_argument("emoji")
    q.add_argument("--yes", action="store_true")
    a = p.parse_args()
    try:
        a.fn(db(), a)
    except SlackError as e:
        die(e)


if __name__ == "__main__":
    main()
