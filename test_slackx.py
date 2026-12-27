"""Offline tests with a fake Slack. Run: python3 test_slackx.py"""
import contextlib, io, os, sys, tempfile, unittest
from pathlib import Path
os.environ["SLACKX_HOME"] = tempfile.mkdtemp()
import slackx

T = 1_790_000_000
def ts(n): return f"{T + n}.000100"

class Fake:
    def __init__(self):
        self.sent = []
        self.history = [{"ts": ts(i), "user": "U1", "text": f"msg {i}"} for i in range(5)]
        self.history[0] |= {"text": "hello <@U2> see <https://a.b/c|docs> &amp; go", "thread_ts": ts(0), "reply_count": 1, "latest_reply": ts(10)}
        self.replies = [self.history[0], {"ts": ts(10), "user": "U2", "text": "first reply", "thread_ts": ts(0)}]
    def __call__(self, method, tok=None, **p):
        if method == "users.list": return {"members": [{"id": "U1", "name": "ann"}, {"id": "U2", "name": "bob"}]}
        if method == "conversations.list": return {"channels": [{"id": "C1", "name": "general", "is_member": True}, {"id": "D1", "is_im": True, "user": "U2"}]}
        if method == "conversations.history":
            if p["channel"] != "C1": return {"messages": []}
            ms = [m for m in reversed(self.history) if float(m["ts"]) > float(p["oldest"] or 0)]
            i = int(p.get("cursor") or 0)
            return {"messages": ms[i:i+2], "response_metadata": {"next_cursor": str(i+2) if i+2 < len(ms) else ""}}
        if method == "conversations.replies": return {"messages": self.replies}
        if method == "chat.postMessage":
            self.sent.append(p); return {"ts": ts(99), "message": {"user": "U1", "text": p["text"], "thread_ts": p.get("thread_ts")}}
        raise AssertionError(method)

def run(*args):
    out = io.StringIO()
    sys.argv = ["slackx", *args]
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()): slackx.main()
    return out.getvalue()

class Test(unittest.TestCase):
    def test_flow(self):
        f = slackx.call = Fake()
        self.assertIn("6 new messages", run("sync"))
        self.assertIn("0 new messages", run("sync"))
        self.assertIn("hello @bob see docs (https://a.b/c) & go", run("read", "#general"))
        self.assertIn("first reply", run("search", "reply"))
        run("search", "a.b/c-d")  # invalid FTS syntax must not crash
        # new reply on a thread whose parent is outside the window
        f.replies.append({"ts": ts(20), "user": "U1", "text": "late answer", "thread_ts": ts(0)})
        con = slackx.db(); con.execute("UPDATE channels SET synced_ts=?", (T + 5 + 0.5 * 86400,)); con.commit()
        self.assertIn("1 new messages", run("sync", "--days", "0.5"))
        # edit is picked up by text and search
        f.history[4]["text"] = "edited zebra"
        run("sync", "--full")
        self.assertIn("zebra", run("search", "zebra"))
        self.assertEqual("", run("search", '"msg 4"'))
        # send previews by default, replies in the linked thread
        link = f"https://x.slack.com/archives/C1/p{ts(10).replace('.', '')}?thread_ts={ts(0)}&cid=C1"
        self.assertIn("PREVIEW ONLY", run("send", link, "hi")); self.assertEqual([], f.sent)
        run("send", link, "hi", "--yes")
        self.assertEqual(ts(0), f.sent[0]["thread_ts"])
        run("send", "@bob", "yo", "--yes"); self.assertEqual("D1", f.sent[1]["channel"])

unittest.main()
