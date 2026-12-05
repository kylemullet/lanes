#!/usr/bin/env python3
"""A local, editable view of the lanes backlog.

    sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_edit.py              # http://127.0.0.1:8097/
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_edit.py --port 9000
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_edit.py --root /path/to/clone

The backlog view (`backlog_index.py`, file or `--serve`) is read-only. This serves the
same issues as a table whose cells can be edited: title, type, priority, status,
resolution, assignee, due date and blocked-on. An Updated column shows when each
issue file last changed (its newest commit, or the save time of an uncommitted
edit). The arrow beside each ID expands the row
to show and edit the issue's Context section. Each change rewrites only the lines
it touches in that one issue file, then runs the plugin's own backlog check; if the
change would make the check fail, the file is put back and the page says why.
Nothing is committed: review the change with `git diff` on the backlog folder and commit it.

The page follows changes made elsewhere (by Claude, another session, or a hand edit):
every 2 seconds, while the tab is in front, it asks whether any issue file or the
commit changed, and if so it updates the changed rows in place, without re-sorting.
It waits while you are in a cell or a save is under way, and it leaves an unsaved
Context draft alone.

The + New issue button mints an issue with the plugin's own numbering (the next
free number in the project you pick, counting every ID git has ever seen), and the
Project dropdown on a row moves the issue to another project: it takes the next free
number there, its file moves folder, and every mention of the old ID in the backlog
(links, epic, blocked-on, prose) is updated to the new one.

Setting a row to `in-progress` marks a task you are doing by hand: the editor writes the
claim marker lanes needs (a WORKTREE PENDING one tagged "by hand in the backlog editor",
so sessions route around it and never call it stale), and setting another status takes
the marker out again.

What it will not do, on purpose:
  * touch a lane's `in-progress` issue (a claim: lanes says a session never writes to
    another's claim) or a `verified` one (the landing flow closes it);
  * set `verified` (only the land script does that);

It edits the MAIN CLONE's backlog even when run from a worktree, because that is
the copy you commit backlog changes from. Minting a number fetches `origin` first, the
same as backlog_new.py; nothing else here touches the network. It listens on 127.0.0.1 only, and every
write must carry a token printed into the page, so another website cannot post to it.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# A git call that has to read files a sync client keeps only in the cloud (a cloud-synced
# folder that downloads files on demand, or a slow network drive) waits while each one
# downloads, which can take minutes. The page must never wait on that, so every git call has a timeout, and the commit history
# behind the Updated column is read once per commit in the background.
GIT_TIMEOUT = 8                           # seconds, for status / rev-parse
HISTORY_WAIT = 3                          # seconds a listing waits for a fresh history
DEFAULT_PORT = 8097                       # backlog.view_port (8099) is the plugin's --serve page
EDITABLE_STATUSES = ("open", "in-progress", "paused", "blocked", "closed")
LOCKED_STATUSES = {
    "in-progress": "claimed by a lane: edit it from that lane, or release the claim first",
    "verified": "landed and awaiting the backfill close: the landing flow closes it",
}
# A task you do by hand can be set in-progress here. Lanes reads in-progress as a claim, and
# `--check` fails a claim without its ⏳ marker, so the editor writes one. Its kind is
# WORKTREE PENDING, which every reader (doctor, startup) treats as live with no worktree or
# branch to show, so the claim is routed around and never reported as stale. The tag in the
# parentheses tells the editor which claims are its own: those stay editable, and setting
# another status takes the marker out again. A lane's claim stays locked.
HAND_TAG = "by hand in the backlog editor"
HAND_MARKER_RE = re.compile(r"^⏳ IN-PROGRESS \([^)\n]*" + re.escape(HAND_TAG) + r"[^)\n]*\).*\n?", re.M)


def lock_reason(status, text: str):
    """Why an issue is read-only here, or None. A hand claim (see HAND_TAG) is not."""
    if status == "in-progress" and HAND_MARKER_RE.search(text):
        return None
    return LOCKED_STATUSES.get(status)


def hand_marker(who: str, now: str) -> str:
    who = (who or "operator").strip()
    return (f"⏳ IN-PROGRESS ({now}, {who[:1].upper()}{who[1:]}'s session, {HAND_TAG}) — "
            "**WORKTREE PENDING.** Done by hand, not in a lane: there is no worktree or branch "
            "to wait for. Set another status in the backlog editor to release it.")


def with_hand_claim(body: str, line: str) -> str:
    """The marker at the top of Current status, the place lanes_claim.py puts it."""
    m = re.search(r"^## +Current status[ \t]*\n", body, re.M)
    if m:
        rest = body[m.end():].lstrip("\n")
        return body[:m.end()] + "\n" + line + "\n\n" + rest
    r = re.search(r"^## +Resolution[ \t]*$", body, re.M)
    section = "## Current status\n\n" + line + "\n\n"
    if r:
        return body[:r.start()] + section + body[r.start():]
    return body.rstrip("\n") + "\n\n" + section


def without_hand_claim(body: str) -> str:
    """Current status without the editor's marker and the blank line after it: the exact
    reverse of with_hand_claim."""
    m = HAND_MARKER_RE.search(body)
    if not m:
        return body
    end = m.end() + (1 if body[m.end():m.end() + 1] == "\n" else 0)
    return body[:m.start()] + body[end:]


NEW_STATUSES = ("open", "paused", "blocked")
FIELDS = ("project", "title", "type", "priority", "status", "resolution", "assignee", "due", "blocked_on", "context")
CONTEXT_HEADING = re.compile(r"^## +Context[ \t]*$", re.M)
SECTION_HEADING = re.compile(r"^## ", re.M)
TOP_HEADING = re.compile(r"^#{1,2} ", re.M)          # H1 is the title, H2 starts a new section
RESOLUTION_PLACEHOLDER = "(Fill on close: what settled it, with evidence / links.)"
RESOLUTION_TEXT = {
    "done": "Done",
    "wont-do": "Won't do",
    "duplicate": "Duplicate",
    "superseded": "Superseded",
}


# ------------------------------------------------------------------ the plugin
def load_plugin():
    """The plugin's own backlog reader and config, from this script's folder."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import backlog_index as bidx          # noqa: E402  (path set above)
    import lanes_config as lc             # noqa: E402
    return bidx, lc


def load_minter(bidx):
    """The plugin's issue minter, pointed at the backlog bidx is configured for."""
    import backlog_new as bn              # noqa: E402  (a sibling script, see load_plugin)
    bn.ROOT, bn.BACKLOG, bn.BACKLOG_REL = bidx.ROOT, bidx.BACKLOG, bidx.BACKLOG_REL
    return bn


# ------------------------------------------------------------ issue file edits
FRONT_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):")


def split_file(text: str):
    """-> (frontmatter lines, body) for an issue file, or raise ValueError."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("no frontmatter")
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return lines[1:i], "\n".join(lines[i + 1:])
    raise ValueError("frontmatter is not closed")


def join_file(front: list[str], body: str) -> str:
    return "---\n" + "\n".join(front) + "\n---\n" + body


def scalar(value) -> str:
    """A frontmatter value that the plugin's flat parser reads back unchanged."""
    if value is None:
        return "null"
    v = str(value)
    if v in ("null", "~", "") or v[0] in "[\"'" or v != v.strip():
        return json.dumps(v, ensure_ascii=False)
    return v


def set_key(front: list[str], key: str, value, after: str | None = None,
            drop_when_null: bool = False) -> list[str]:
    """Replace `key:`'s line; insert it after `after:` when absent; with
    drop_when_null, a None value removes the line (the plugin writes `due:` only
    when set)."""
    out, done = [], False
    for line in front:
        m = FRONT_KEY.match(line)
        if m and m.group(1) == key:
            done = True
            if value is None and drop_when_null:
                continue
            out.append(f"{key}: {scalar(value)}")
        else:
            out.append(line)
    if not done and not (value is None and drop_when_null):
        idx = len(out)
        if after:
            for i, line in enumerate(out):
                m = FRONT_KEY.match(line)
                if m and m.group(1) == after:
                    idx = i + 1
                    break
        out.insert(idx, f"{key}: {scalar(value)}")
    return out


def set_title(body: str, issue_id: str, title: str) -> str:
    lines = body.split("\n")
    for i, line in enumerate(lines):
        if re.match(r"^# +", line):
            lines[i] = f"# {issue_id} — {title}"
            return "\n".join(lines)
    return f"\n# {issue_id} — {title}\n" + body


def get_context(body: str) -> str:
    """The text of the `## Context` section, without its heading; "" when there is none."""
    m = CONTEXT_HEADING.search(body)
    if not m:
        return ""
    rest = body[m.end():]
    n = SECTION_HEADING.search(rest)
    return (rest[:n.start()] if n else rest).strip("\n")


def set_context(body: str, text: str) -> str:
    """Replace the `## Context` section's text, leaving every other section as it was.
    An issue with no Context section gets one right under its title."""
    block = "## Context\n\n" + (text + "\n\n" if text else "")
    m = CONTEXT_HEADING.search(body)
    if m:
        rest = body[m.end():]
        n = SECTION_HEADING.search(rest)
        tail = rest[n.start():] if n else ""
        if not tail:
            block = block.rstrip("\n") + "\n"
        return body[:m.start()] + block + tail
    h1 = re.search(r"^# +.*$", body, re.M)
    at = h1.end() if h1 else 0
    return body[:at] + "\n\n" + block + body[at:].lstrip("\n")


def clean_line(value, field: str, required: bool = False, limit: int = 200):
    if value is None or value == "":
        if required:
            raise EditError(f"the {field} cannot be empty")
        return None
    if not isinstance(value, str):
        raise EditError(f"{field} must be text")
    if "\n" in value or "\r" in value:
        raise EditError(f"{field} must be one line")
    value = value.strip()
    if required and not value:
        raise EditError(f"the {field} cannot be empty")
    if len(value) > limit:
        raise EditError(f"keep the {field} under {limit} characters")
    return value or None


def clean_context(text) -> str:
    if not isinstance(text, str):
        raise EditError("context must be text")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if len(text) > 100_000:
        raise EditError("the context is too long (over 100,000 characters)")
    bad = TOP_HEADING.search(text)
    if bad:
        line = text[bad.start():].split("\n", 1)[0]
        raise EditError(f"the context can't contain a '#' or '##' heading ({line!r}): "
                        "those mark the title and the issue's other sections. Use ### or deeper.")
    return text


def fill_resolution(body: str, resolution: str, today: str) -> str:
    """Replace the unfilled Resolution placeholder, and only that, with a line saying
    how and when the issue closed. A hand-written Resolution is left alone."""
    if RESOLUTION_PLACEHOLDER not in body:
        return body
    line = f"{RESOLUTION_TEXT.get(resolution, resolution)}: closed in the backlog editor on {today}."
    return body.replace(RESOLUTION_PLACEHOLDER, line, 1)


class EditError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def apply_changes(text: str, meta: dict, changes: dict, opts: dict, today: str) -> str:
    """The new file text for `changes` on an issue whose current frontmatter is `meta`.
    Raises EditError for a change the editor does not allow."""
    unknown = set(changes) - set(FIELDS)
    if unknown:
        raise EditError(f"these fields cannot be edited here: {', '.join(sorted(unknown))}")
    status = meta.get("status")
    if (why := lock_reason(status, text)):
        raise EditError(f"{meta['id']} is {status}: {why}", 409)

    front, body = split_file(text)
    new = dict(meta)
    new.update(changes)

    for field, allowed in (("type", opts["types"]), ("priority", opts["priorities"]),
                           ("status", EDITABLE_STATUSES), ("assignee", opts["assignees"])):
        if field in changes and changes[field] not in allowed:
            raise EditError(f"{field} must be one of {', '.join(allowed)}")
    for field in ("title", "blocked_on"):
        if field in changes and changes[field] is not None:
            v = str(changes[field])
            if "\n" in v or "\r" in v:
                raise EditError(f"{field} must be one line")
            changes[field] = new[field] = v.strip() or None
    if "title" in changes:
        if not new["title"]:
            raise EditError("the title cannot be empty")
        if len(new["title"]) > 200:
            raise EditError("keep the title under 200 characters")
    if "due" in changes:
        due = changes["due"] or None
        if due is not None and not opts["valid_date"](due):
            raise EditError("due must be a YYYY-MM-DD date")
        new["due"] = due

    # Status and resolution move together: a closed issue carries a resolution and a
    # closed date; a live one carries neither.
    if new["status"] == "closed":
        if new.get("resolution") not in opts["resolutions"]:
            raise EditError("closing needs a resolution: " + ", ".join(opts["resolutions"]))
        if status != "closed" or not meta.get("closed"):
            new["closed"] = meta.get("closed") or today
    else:
        if "resolution" in changes and changes["resolution"]:
            raise EditError("only a closed issue has a resolution; set status to closed as well")
        new["resolution"] = None
        new["closed"] = None

    if "title" in changes:
        body = set_title(body, meta["id"], new["title"])
    if "context" in changes:
        text = clean_context(changes["context"])
        if text != get_context(body):
            body = set_context(body, text)
    for key in ("type", "priority", "status", "assignee", "blocked_on", "closed", "resolution"):
        if new.get(key) != meta.get(key):
            front = set_key(front, key, new.get(key))
    if new.get("due") != meta.get("due"):
        front = set_key(front, "due", new["due"], after="opened", drop_when_null=True)
    if new["status"] == "closed" and (status != "closed" or "resolution" in changes):
        body = fill_resolution(body, new["resolution"], today)
    if new["status"] == "in-progress" and status != "in-progress":
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        body = with_hand_claim(body, hand_marker(new.get("assignee"), now))
    elif status == "in-progress" and new["status"] != "in-progress":
        body = without_hand_claim(body)
    return join_file(front, body)


# ------------------------------------------------------------------- the server
class Backlog:
    def __init__(self, bidx, lc, root: Path):
        self.bidx, self.lc, self.root = bidx, lc, root
        bidx.configure(root)
        self.bn = load_minter(bidx)
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()      # one write at a time: two mints must not share a number
        self._hist = {"head": None, "times": {}}   # commit times of every issue file, per HEAD
        self._hist_job = None             # the HEAD a background read is working on
        self._hist_version = 0            # bumped when a read finishes: part of the stamp
        self._hist_lock = threading.Lock()

    def _git(self, *args, timeout=GIT_TIMEOUT):
        """git in the repo, or None when it took longer than `timeout` (see GIT_TIMEOUT)."""
        try:
            return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True,
                                  text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def head(self) -> str:
        r = self._git("rev-parse", "-q", "HEAD", timeout=3)
        return r.stdout.strip() if r and r.returncode == 0 else ""

    def _read_history(self, head: str) -> None:
        """Background: the newest commit touching each issue file, for `head`."""
        rel = str(self.bidx.BACKLOG_REL).strip("/") + "/"
        r = self._git("log", "--no-renames", "--name-only", "--format=%x00%ct %h %s", head, "--", rel,
                      timeout=1800)
        out, when = {}, None
        if r and r.returncode == 0:
            for line in r.stdout.split("\n"):
                if line.startswith("\0"):
                    ts, _, rest = line[1:].partition(" ")
                    when = (int(ts), "commit " + rest)
                elif line.strip() and when:
                    out.setdefault(line.strip(), when)   # newest first: the first hit wins
        with self._hist_lock:
            if r is not None and r.returncode == 0:
                self._hist = {"head": head, "times": out}
                self._hist_version += 1
            if self._hist_job == head:
                self._hist_job = None

    def commit_times(self, wait: float = HISTORY_WAIT):
        """({path: (epoch, "commit <hash> <subject>")}, ready). Read once per HEAD, in the
        background; this waits up to `wait` seconds for it, then answers with the last
        HEAD's times (right for every file the new commits did not touch) and ready=False.
        The finished read changes the stamp, so the page picks the fresh times up itself."""
        head = self.head()
        deadline = None
        while True:
            with self._hist_lock:
                if head and self._hist["head"] == head:
                    return self._hist["times"], True
                if head and self._hist_job != head:
                    self._hist_job = head
                    threading.Thread(target=self._read_history, args=(head,), daemon=True).start()
                    deadline = time.monotonic() + wait   # only the call that starts a read waits
                stale = self._hist["times"]
            if deadline is None or time.monotonic() >= deadline or not head:
                return stale, False
            time.sleep(0.05)

    def options(self) -> dict:
        b = self.bidx
        return {
            "projects": list(b.PROJECTS), "types": list(b.TYPES), "priorities": list(b.PRIORITIES),
            "statuses": list(EDITABLE_STATUSES),
            # the filter offers every status, the locked ones too: you can look at in-progress
            # and verified issues even though a row cannot be set to them here
            "filter_statuses": list(self.lc.STATUSES), "new_statuses": list(NEW_STATUSES), "resolutions": list(self.lc.RESOLUTIONS),
            "assignees": list(b.ASSIGNEES), "valid_date": b.valid_date,
        }

    def _path(self, issue) -> Path:
        return self.root / issue["_path"]

    def update_times(self, paths=None, wait: float = HISTORY_WAIT):
        """({repo-relative path: (epoch seconds, where it comes from)}, history ready).

        A file with uncommitted changes (or not yet in git) was last changed when it
        was saved, so its modification time counts. Otherwise it is the date of the
        newest commit that touched the file -- never the modification time, which a
        checkout or clone resets. `paths` limits the status scan (default: every issue)."""
        rel = str(self.bidx.BACKLOG_REL).strip("/") + "/"
        scope = [str(x) for x in paths] if paths else [rel]
        times, ready = self.commit_times(wait)
        out = dict(times)
        st = self._git("status", "--porcelain", "-z", "--untracked-files=all", "--", *scope)
        if st is not None and st.returncode == 0:
            entries = st.stdout.split("\0")
            i = 0
            while i < len(entries):
                e = entries[i]
                if len(e) > 3:
                    f = self.root / e[3:]
                    if f.is_file():
                        out[e[3:]] = (int(f.stat().st_mtime), "uncommitted")
                    if "R" in e[:2] or "C" in e[:2]:
                        i += 1                    # -z puts a rename's old path next; skip it
                i += 1
        return out, ready

    def row(self, issue, times=None) -> dict:
        text = self._path(issue).read_text(encoding="utf-8")
        locked = lock_reason(issue.get("status"), text)
        rel = str(issue["_path"])
        if times is None:
            times, _ = self.update_times([rel], wait=0)
        # no git answer for it (git too slow, or history still loading): the file's own time
        updated_at, updated_src = times.get(rel) or (int(self._path(issue).stat().st_mtime), "file")
        return {
            "id": issue["id"], "project": issue.get("project") or issue["id"].split("-")[0],
            "title": issue["_title"], "type": issue.get("type"), "priority": issue.get("priority"),
            "status": issue.get("status"), "resolution": issue.get("resolution"),
            "assignee": issue.get("assignee"), "due": issue.get("due"),
            "blocked_on": issue.get("blocked_on"), "opened": issue.get("opened"),
            "closed": issue.get("closed"), "epic": issue.get("epic"),
            "path": str(issue["_path"]), "sha": sha(text), "locked": locked,
            "updated_at": updated_at, "updated_src": updated_src,
        }

    def issues(self):
        issues, problems = self.bidx.load_issues()
        return issues, problems

    def uncommitted(self) -> int:
        rel = str(self.bidx.BACKLOG_REL).strip("/") + "/"
        r = self._git("status", "--porcelain", "--", rel)
        if r is None or r.returncode != 0:
            return None                           # unknown: the page says so
        return len([l for l in r.stdout.splitlines() if l.strip()])

    def stamp(self) -> str:
        """A cheap fingerprint of everything the listing shows: every issue file (path,
        size, modification time; the same */*.md the plugin reads) plus the commit. Any
        edit, new file, delete, move or commit changes it, so the page re-reads only then."""
        h = hashlib.sha256()
        base = Path(self.bidx.BACKLOG)
        for f in sorted(base.glob("*/*.md")):
            try:
                st = f.stat()
            except OSError:
                continue                          # deleted between the listing and the stat
            h.update(f"{f.relative_to(base)}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
        h.update(self.head().encode())
        h.update(f"history {self._hist_version}".encode())   # the Updated times finished loading
        return h.hexdigest()[:16]

    def listing(self) -> dict:
        stamp = self.stamp()                      # before reading: a change mid-read shows up next poll
        issues, problems = self.issues()
        opts = {k: v for k, v in self.options().items() if k != "valid_date"}
        times, ready = self.update_times()
        return {"issues": [self.row(i, times) for i in issues], "options": opts,
                "problems": problems, "uncommitted": self.uncommitted(), "history_ready": ready,
                "root": str(self.root), "repo": self.root.name, "stamp": stamp}

    def detail(self, issue_id: str) -> dict:
        """One issue's row plus its Context text, read fresh from the file."""
        issues, _ = self.issues()
        issue = next((i for i in issues if i.get("id") == issue_id), None)
        if issue is None:
            raise EditError(f"no issue {issue_id}", 404)
        _, body = split_file(self._path(issue).read_text(encoding="utf-8"))
        return {"row": self.row(issue), "context": get_context(body)}

    def problems_for(self, issues, rel: str) -> list[str]:
        everything = self.bidx.check_problems(issues, self.bidx.load_issues()[1])
        return [p for p in everything if rel in p]

    def edit(self, issue_id: str, expected_sha: str, changes: dict) -> dict:
        with self.lock:
            if "project" in changes:
                if set(changes) != {"project"}:
                    raise EditError("change the project on its own, then the other fields")
                return self._move(issue_id, expected_sha, changes["project"])
            return self._edit(issue_id, expected_sha, changes)

    def create(self, fields: dict) -> dict:
        with self.lock:
            return self._create(fields)

    def _edit(self, issue_id: str, expected_sha: str, changes: dict) -> dict:
        issues, _ = self.issues()
        issue = next((i for i in issues if i.get("id") == issue_id), None)
        if issue is None:
            raise EditError(f"no issue {issue_id}", 404)
        path, rel = self._path(issue), str(issue["_path"])
        old = path.read_text(encoding="utf-8")
        if sha(old) != expected_sha:
            raise EditError(f"{issue_id} changed on disk since the page loaded it; "
                            "the row has been reloaded, so make the change again", 409)
        before = set(self.problems_for(issues, rel))
        meta = dict(issue, title=issue["_title"])
        today = datetime.date.today().isoformat()
        new_text = apply_changes(old, meta, dict(changes), self.options(), today)
        if new_text == old:
            return {"row": self.row(issue), "context": get_context(split_file(old)[1]),
                    "uncommitted": self.uncommitted()}
        self.lc.write_lf(path, new_text)
        issues, _ = self.issues()
        after = set(self.problems_for(issues, rel))
        added = sorted(after - before)
        if added:
            self.lc.write_lf(path, old)
            raise EditError("the backlog check would fail, so nothing was saved:\n" + "\n".join(added), 422)
        self.bidx.refresh_main_view()
        issue = next(i for i in issues if i.get("id") == issue_id)
        return {"row": self.row(issue), "context": get_context(split_file(new_text)[1]),
                "uncommitted": self.uncommitted()}


    # ---- create and move: several files at once, all or nothing
    def _all_problems(self):
        issues, problems = self.issues()
        return issues, set(self.bidx.check_problems(issues, problems))

    def _commit_files(self, writes: dict, before: set, renamed: dict) -> None:
        """Write `writes` ({Path: text, or None to delete}) in order, then run the backlog
        check; if it reports anything new, put every file back and raise. `renamed`
        maps new path/ID strings to old ones so a moved issue's existing problems are
        not counted as new."""
        saved = {p: (p.read_text(encoding="utf-8") if p.exists() else None) for p in writes}

        def rollback():
            for p, text in saved.items():
                if text is None:
                    p.unlink(missing_ok=True)
                else:
                    self.lc.write_lf(p, text)

        try:
            for p, text in writes.items():
                if text is None:
                    p.unlink()
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    self.lc.write_lf(p, text)
            _, after = self._all_problems()
        except Exception:
            rollback()
            raise

        def as_before(s: str) -> str:
            for new, old in renamed.items():
                s = s.replace(new, old)
            return s

        added = sorted({as_before(x) for x in after} - before)
        if added:
            rollback()
            raise EditError("the backlog check would fail, so nothing was saved:\n" + "\n".join(added), 422)

    def _move(self, issue_id: str, expected_sha: str, project) -> dict:
        """Give an issue a new ID in another project: the next free number there."""
        b = self.bidx
        issues, before = self._all_problems()
        issue = next((i for i in issues if i.get("id") == issue_id), None)
        if issue is None:
            raise EditError(f"no issue {issue_id}", 404)
        if (why := lock_reason(issue.get("status"), self._path(issue).read_text(encoding="utf-8"))):
            raise EditError(f"{issue_id} is {issue['status']}: {why}", 409)
        if project not in b.PROJECTS:
            raise EditError("project must be one of " + ", ".join(b.PROJECTS))
        old_path = self._path(issue)
        old_text = old_path.read_text(encoding="utf-8")
        if sha(old_text) != expected_sha:
            raise EditError(f"{issue_id} changed on disk since the page loaded it; "
                            "the row has been reloaded, so make the change again", 409)
        if project == issue_id.rsplit("-", 1)[0]:
            return {"row": self.row(issue), "uncommitted": self.uncommitted()}

        new_id = f"{project}-{self.bn.next_number(project, b.BACKLOG, fetch=True)}"
        slug = old_path.stem[len(issue_id) + 1:] or self.bn.slugify(issue["_title"])
        new_path = b.BACKLOG / project / f"{new_id}-{slug}.md"
        if new_path.exists():
            raise EditError(f"{new_path.name} already exists; reload and try again", 409)
        mention = re.compile(rf"(?<![A-Za-z0-9-]){re.escape(issue_id)}(?![0-9A-Za-z])")

        front, body = split_file(old_text)
        front = set_key(set_key(front, "id", new_id), "project", project)
        writes = {new_path: join_file(front, mention.sub(new_id, body))}
        updated = []
        for other in issues:
            if other is issue:
                continue
            p = self._path(other)
            text = p.read_text(encoding="utf-8")
            if mention.search(text):
                writes[p] = mention.sub(new_id, text)
                updated.append(other["id"])
        writes[old_path] = None
        new_rel = str(new_path.relative_to(self.root))
        self._commit_files(writes, before, {new_rel: str(issue["_path"]), new_id: issue_id})
        b.refresh_main_view()
        issues, _ = self.issues()
        moved = next(i for i in issues if i.get("id") == new_id)
        return {"row": self.row(moved), "old_id": issue_id, "updated": updated,
                "context": get_context(split_file(writes[new_path])[1]),
                "uncommitted": self.uncommitted()}

    def _create(self, fields: dict) -> dict:
        b = self.bidx
        unknown = set(fields) - {"project", "title", "type", "priority", "status", "assignee",
                                 "due", "blocked_on", "context"}
        if unknown:
            raise EditError("unknown fields: " + ", ".join(sorted(unknown)))
        project = fields.get("project")
        if project not in b.PROJECTS:
            raise EditError("pick a project: " + ", ".join(b.PROJECTS))
        title = clean_line(fields.get("title"), "title", required=True)
        choices = {"type": (b.TYPES, "story"), "priority": (b.PRIORITIES, "normal"),
                   "status": (NEW_STATUSES, "open"), "assignee": (b.ASSIGNEES, b.DEFAULT_ASSIGNEE)}
        picked = {}
        for field, (allowed, default) in choices.items():
            picked[field] = fields.get(field) or default
            if picked[field] not in allowed:
                raise EditError(f"{field} must be one of {', '.join(allowed)}")
        due = fields.get("due") or None
        if due is not None and not b.valid_date(due):
            raise EditError("due must be a YYYY-MM-DD date")
        blocked_on = clean_line(fields.get("blocked_on"), "blocked on")
        context = clean_context(fields.get("context") or "")

        issues, before = self._all_problems()
        path = self.bn.create_issue(
            project, title, type_=picked["type"], priority=picked["priority"],
            assignee=picked["assignee"], status=picked["status"],
            opened=datetime.date.today().isoformat(), reported_by=b.MACHINE["short"],
            due=due, context=context or None, regen_index=False, backlog=b.BACKLOG, fetch=True)
        text = path.read_text(encoding="utf-8")
        if blocked_on:                    # written through set_key so it is quoted when it must be
            front, body = split_file(text)
            text = join_file(set_key(front, "blocked_on", blocked_on), body)
        try:
            path.unlink()                 # re-written below, under the same all-or-nothing check
            self._commit_files({path: text}, before, {})
        except Exception:
            path.unlink(missing_ok=True)
            raise
        b.refresh_main_view()
        issues, _ = self.issues()
        issue = next(i for i in issues if self._path(i) == path)
        return {"row": self.row(issue), "context": get_context(split_file(text)[1]),
                "uncommitted": self.uncommitted()}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def make_handler(backlog: Backlog, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str):
            try:
                self._send1(status, body, ctype)
            except (BrokenPipeError, ConnectionResetError):
                pass                              # the page went away mid-answer (a reload): nothing to do

        def _send1(self, status: int, body: bytes, ctype: str):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj):
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            # Refuse a page reached by any other host name (DNS rebinding).
            if self.headers.get("Host") not in allowed_hosts:
                self._send(403, b"forbidden host", "text/plain")
                return False
            return True

        def do_GET(self):
            if not self._host_ok():
                return
            route = self.path.split("?")[0]
            if route in ("/", "/index.html"):
                page = PAGE.replace("__TOKEN__", backlog.token)
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif route == "/api/issues":
                self._json(200, backlog.listing())
            elif route == "/api/stamp":
                self._json(200, {"stamp": backlog.stamp()})
            elif (m := re.fullmatch(r"/api/issues/([A-Z][A-Z0-9]*-\d+)", route)):
                try:
                    self._json(200, backlog.detail(m.group(1)))
                except EditError as e:
                    self._json(e.status, {"error": str(e)})
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            if not self._host_ok():
                return
            if self.headers.get("X-Backlog-Token") != backlog.token:
                self._json(403, {"error": "missing or wrong token: reload the page"})
                return
            m = re.fullmatch(r"/api/issues(?:/([A-Z][A-Z0-9]*-\d+))?", self.path)
            if not m:
                self._json(404, {"error": "not found"})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(min(n, 200_000)) or b"{}")
                if m.group(1) is None:
                    if not isinstance(req.get("issue"), dict):
                        raise EditError("the request needs an `issue` object")
                    self._json(200, backlog.create(req["issue"]))
                    return
                if not isinstance(req.get("changes"), dict):
                    raise EditError("the request needs a `changes` object")
                self._json(200, backlog.edit(m.group(1), str(req.get("sha") or ""), req["changes"]))
            except EditError as e:
                self._json(e.status, {"error": str(e)})
            except (ValueError, json.JSONDecodeError) as e:
                self._json(400, {"error": f"bad request: {e}"})

        def log_message(self, fmt, *args):     # quiet: the page polls /api/stamp every 2 s
            if self.command == "POST":
                sys.stderr.write(f"{self.command} {self.path} -> {args[1] if len(args) > 1 else ''}\n")

    return Handler


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return                                # a reload abandoned the request: not an error
        super().handle_error(request, client_address)


def main_clone_of(path: Path) -> Path:
    r = subprocess.run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"backlog_edit: {path} is not in a git repository")
    return Path(r.stdout.strip()).parent


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="the repository whose backlog to edit (default: the main clone "
                                   "of the repository you run it in)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args(argv)
    root = main_clone_of(Path(args.root).resolve() if args.root else Path.cwd())
    bidx, lc = load_plugin()
    backlog = Backlog(bidx, lc, root)
    httpd = QuietServer(("127.0.0.1", args.port), make_handler(backlog, args.port))
    print(f"backlog editor for {root} -> http://127.0.0.1:{args.port}/  (Ctrl-C to stop)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbacklog editor stopped")
    finally:
        httpd.server_close()
    return 0


# ---------------------------------------------------------------------- the page
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Backlog editor</title>
<style>
:root{--bg:#f7f7f5;--surface:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e3e2dd;--accent:#2f5bd3;
  --ok:#1f7a46;--bad:#b3261e;--hover:#f1f0ec;--sel:#eaf0ff;color-scheme:light}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--surface:#1f1f1d;--ink:#ecebe6;--muted:#9c9b95;
  --line:#34332f;--accent:#8aa8ff;--ok:#6fcf97;--bad:#ff8a80;--hover:#262624;--sel:#22283a;color-scheme:dark}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
header{position:sticky;top:0;z-index:3;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 20px}
h1{font-size:17px;margin:0 0 8px;font-weight:600}
h1 small{font-weight:400;color:var(--muted);margin-left:8px;font-size:13px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:flex-end}
.bar input[type=search]{width:260px}
/* each filter carries its name above it, so a set filter still says what it filters */
.fld{display:flex;flex-direction:column;gap:3px}
.fld>span{font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.03em;padding-left:2px}
.bar .pill{padding:7px 0}            /* bottom-aligned like the controls, text centred on them */
/* a filter narrowed from its default shows it */
.fld select.set,.fld input.set{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}
input,select,button{font:inherit;color:inherit;background:var(--surface);border:1px solid var(--line);
  border-radius:6px;padding:4px 7px}
button{cursor:pointer}button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.pill{color:var(--muted);font-size:13px}
.pill b{color:var(--ink)}
#bulk{display:none;gap:8px;align-items:center;margin-top:8px;padding:6px 10px;border-radius:8px;
  background:var(--sel)}
#bulk.on{display:flex}
main{padding:0 20px 40px}
/* separate borders and no overflow:hidden: either one stops the sticky header row from pinning */
table{border-collapse:separate;border-spacing:0;width:100%;margin-top:10px;background:var(--surface);
  border:1px solid var(--line);border-radius:8px}
th,td{border-bottom:1px solid var(--line);padding:3px 6px;text-align:left;vertical-align:middle}
th{font-weight:600;font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.03em;
  cursor:pointer;user-select:none;white-space:nowrap;position:sticky;top:var(--hh,96px);background:var(--surface);z-index:2;
  border-bottom:0;box-shadow:inset 0 -1px 0 var(--line)}
th:first-child{border-top-left-radius:8px}th:last-child{border-top-right-radius:8px}
tbody tr:last-child td{border-bottom:0}
th.nosort{cursor:default}
th .arrow{opacity:.6}
tr:hover td{background:var(--hover)}
tr.selected td{background:var(--sel)}
td.id{white-space:nowrap;font-variant-numeric:tabular-nums;font-weight:600}
td select,td input{border-color:transparent;background:transparent;width:100%;padding:3px 4px}
td select:hover,td input:hover,td select:focus,td input:focus{border-color:var(--line);background:var(--surface)}
td.title input{min-width:320px}
td.c-due input{width:140px}
td.c-blocked_on input{min-width:120px}
/* Blocked on suggestions: not-closed issues matching what you type */
.ac{position:fixed;z-index:20;background:var(--surface);border:1px solid var(--line);border-radius:8px;
  box-shadow:0 8px 28px rgba(0,0,0,.3);padding:4px;max-width:92vw}
.ac[hidden]{display:none}
.ac-opt{display:flex;gap:10px;align-items:center;padding:6px 8px;border-radius:6px;cursor:pointer;white-space:nowrap}
.ac-opt b{font-variant-numeric:tabular-nums;min-width:74px}
.ac-t{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis}
.ac-opt:hover,.ac-opt.on{background:var(--sel)}
.ac-opt.on{box-shadow:inset 2px 0 0 var(--accent)}
.ac-opt mark{background:color-mix(in srgb,var(--accent) 30%,transparent);color:inherit;border-radius:2px;padding:0 1px}
.ac .chip.ac-s{font-size:11px;padding:1px 7px;border-radius:5px;color:var(--muted)}
.ac-hint{font-size:11px;color:var(--muted);padding:5px 8px 2px;border-top:1px solid var(--line);margin-top:4px}
tr.locked td{color:var(--muted)}
.saving{outline:2px solid var(--accent);outline-offset:-2px}
.saved{animation:flash 1.2s}
tr.changed td{animation:flash 2.4s}
@keyframes flash{from{background:color-mix(in srgb,var(--ok) 25%,transparent)}to{background:transparent}}
.failed{outline:2px solid var(--bad);outline-offset:-2px}
.st-closed select{color:var(--muted)}
/* Status and priority chips: muted tints laid over the cell, the text mixed toward the ink
   so it stays readable in both themes. Low priority and the other statuses stay plain. */
:root{--c-open:#5e9c74;--c-paused:#b39a52;--c-blocked:#b55a51;--c-pri:#b55a51;--c-prog:#6683bd}
.s-in-progress{--c:var(--c-prog);--a:24%}
.s-open{--c:var(--c-open);--a:22%}.s-paused{--c:var(--c-paused);--a:22%}.s-blocked{--c:var(--c-blocked);--a:22%}
.p-normal{--c:var(--c-pri);--a:8%}.p-high{--c:var(--c-pri);--a:20%}.p-critical{--c:var(--c-pri);--a:36%}
/* wide enough for the longest value, so a chip never cuts its word off */
td.c-priority select{min-width:86px}td.c-status select{min-width:116px}td.c-status{white-space:nowrap}
:is(td,.ac) .chip:is(.s-in-progress,.s-open,.s-paused,.s-blocked,.p-normal,.p-high,.p-critical){
  background:color-mix(in srgb,var(--c) var(--a),transparent);color:color-mix(in srgb,var(--c) 62%,var(--ink))}
td select.chip:is(.s-in-progress,.s-open,.s-paused,.s-blocked,.p-normal,.p-high,.p-critical):is(:hover,:focus){
  border-color:color-mix(in srgb,var(--c) 45%,var(--line))}
td span.chip{display:inline-block;border-radius:6px;padding:3px 4px}
td select.chip option{background:var(--surface);color:var(--ink)}
/* a closed issue's priority no longer needs attention */
tr.st-closed td select.chip:is(.p-normal,.p-high,.p-critical){background:transparent;color:var(--muted)}
.lock{font-size:12px;color:var(--muted)}
td.c-updated_at,td.c-opened{white-space:nowrap;font-variant-numeric:tabular-nums;color:var(--muted)}
.upd.unc{color:var(--accent)}
#toast{position:fixed;right:20px;bottom:20px;max-width:520px;white-space:pre-wrap;padding:10px 14px;
  border-radius:8px;background:var(--surface);border:1px solid var(--bad);color:var(--ink);
  box-shadow:0 6px 24px rgba(0,0,0,.18);display:none;z-index:5}
#toast.on{display:block}
#toast.info{border-color:var(--accent)}
#newDlg{width:min(640px,92vw)}
#newDlg h2{font-size:16px;margin:0 0 12px}
#newDlg .grid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px 12px}
#newDlg label{display:flex;flex-direction:column;gap:3px;font-size:12px;color:var(--muted)}
#newDlg label.wide{grid-column:1/-1}
#newDlg label.half{grid-column:span 2}
#newDlg input,#newDlg select,#newDlg textarea{font-size:14px;color:var(--ink)}
#newDlg textarea{min-height:110px;resize:vertical;font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;
  background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:6px 8px}
#newDlg .hint{font-size:12px;color:var(--muted);margin:10px 0 0}
#newDlg .err{font-size:13px;color:var(--bad);white-space:pre-wrap;margin:10px 0 0}
#newDlg .req{color:var(--bad)}
dialog{border:1px solid var(--line);border-radius:10px;background:var(--surface);color:var(--ink);padding:18px}
dialog::backdrop{background:rgba(0,0,0,.3)}
dialog p{margin:0 0 12px}
dialog menu{display:flex;gap:8px;justify-content:flex-end;padding:0;margin:14px 0 0}
.empty{padding:30px;text-align:center;color:var(--muted)}
/* the context toggle: a real button, with a chevron that turns down when the row is open */
button.exp{display:inline-flex;align-items:center;justify-content:center;width:26px;height:26px;padding:0;
  margin-right:8px;vertical-align:middle;border:1px solid var(--line);border-radius:6px;
  background:var(--surface);color:var(--muted);transition:background .12s,border-color .12s,color .12s}
button.exp svg{width:14px;height:14px;transition:transform .15s}
button.exp:hover{border-color:var(--accent);color:var(--accent);background:color-mix(in srgb,var(--accent) 12%,var(--surface))}
button.exp:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
button.exp[aria-expanded="true"]{border-color:var(--accent);color:var(--accent);background:color-mix(in srgb,var(--accent) 18%,var(--surface))}
button.exp[aria-expanded="true"] svg{transform:rotate(90deg)}
.idtxt{cursor:pointer;vertical-align:middle}
.idtxt:hover{color:var(--accent);text-decoration:underline;text-underline-offset:2px}
tr.open td{background:var(--sel)}
tr.detail td{background:var(--bg);padding:10px 12px 12px 34px;border-bottom:1px solid var(--line)}
tr.detail:hover td{background:var(--bg)}
.ctx textarea{display:block;width:100%;min-height:150px;resize:vertical;font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;
  background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:8px 10px;color:var(--ink)}
.ctx textarea:focus{outline:2px solid var(--accent);outline-offset:-1px}
.ctx-bar{display:flex;gap:8px;align-items:center;margin-top:6px;font-size:12px;color:var(--muted)}
.ctx-bar .grow{flex:1}
.ctx-bar .unsaved{color:var(--accent);font-weight:600}
</style></head>
<body>
<header id="hdr">
  <h1>Backlog editor <small id="where"></small></h1>
  <div class="bar">
    <label class="fld"><span>Search</span><input type="search" id="q" placeholder="ID or title  ( / )"></label>
    <label class="fld"><span>Project</span><select id="f-project"><option value="">All projects</option></select></label>
    <label class="fld"><span>Status</span><select id="f-status"><option value="live">Not closed</option><option value="">All statuses</option></select></label>
    <label class="fld"><span>Priority</span><select id="f-priority"><option value="">All priorities</option></select></label>
    <label class="fld"><span>Type</span><select id="f-type"><option value="">All types</option></select></label>
    <span class="pill" id="count"></span>
    <span class="pill" id="dirty"></span>
    <span class="pill" id="histNote" hidden title="git is slow to answer (for example while a cloud-synced folder downloads files); the times fill in by themselves">Updated times loading…</span>
    <button id="reload" title="Re-read every issue file">Reload</button>
    <button class="primary" id="new" title="Create an issue (N)">+ New issue</button>
  </div>
  <div id="bulk">
    <span><b id="nsel">0</b> selected: set</span>
    <select id="b-field"><option value="status">status</option><option value="priority">priority</option>
      <option value="type">type</option><option value="assignee">assignee</option>
      <option value="project">project</option></select>
    <span>to</span><select id="b-value"></select>
    <button class="primary" id="b-apply">Apply</button>
    <button id="b-clear">Clear selection</button>
  </div>
</header>
<main>
  <table><thead><tr id="heads"></tr></thead><tbody id="rows"></tbody></table>
  <div class="empty" id="empty">Loading issues…</div>
</main>
<div id="toast"></div>
<dialog id="newDlg"><form id="newForm" novalidate>
  <h2>New issue</h2>
  <div class="grid">
    <label class="half">Project <span class="req">(sets the ID)</span><select name="project" id="newProject"></select></label>
    <label>Type<select name="type"></select></label>
    <label>Priority<select name="priority"></select></label>
    <label class="wide">Title<input name="title" id="newTitle" maxlength="200" autocomplete="off"></label>
    <label>Status<select name="status"></select></label>
    <label>Assignee<select name="assignee"></select></label>
    <label class="half">Due<input type="date" name="due"></label>
    <label class="wide">Blocked on<input name="blocked_on" autocomplete="off" placeholder="optional"></label>
    <label class="wide">Context<textarea name="context" placeholder="What this is and why it exists (optional). Use ### for headings."></textarea></label>
  </div>
  <p class="hint" id="newHint"></p>
  <p class="err" id="newErr" hidden></p>
  <menu><button type="button" id="newCancel">Cancel</button><button class="primary" type="submit" id="newSubmit">Create issue</button></menu>
</form></dialog>
<dialog id="closeDlg"><form method="dialog">
  <p>Close <b id="closeId"></b> as</p>
  <select id="closeRes"></select>
  <menu><button value="cancel">Cancel</button><button class="primary" value="ok">Close it</button></menu>
</form></dialog>
<script>
const TOKEN = "__TOKEN__";
const COLS = [
  {k:"sel", label:"", nosort:true},
  {k:"id", label:"ID"}, {k:"project", label:"Project"}, {k:"title", label:"Title"}, {k:"type", label:"Type"},
  {k:"priority", label:"Priority"}, {k:"status", label:"Status"}, {k:"resolution", label:"Resolution"},
  {k:"assignee", label:"Assignee"}, {k:"due", label:"Due"}, {k:"blocked_on", label:"Blocked on"},
  {k:"opened", label:"Opened"}, {k:"updated_at", label:"Updated"},
];
let DATA = {issues:[], options:{}}, byId = new Map(), sortKey = "id", sortDir = 1;
// The IDs shown, in the order shown. Edits never re-sort or re-filter it, so a row stays
// where it is after a save; only a sort click, a filter change or Reload rebuilds it.
let order = null;
let DATA_LOADED = false;   // set once the filters have been filled the first time
const selected = new Set();
const moves = [];   // messages for the moves since the last report
const expanded = new Map();   // id -> {context, draft} or {loading:true}
const $ = s => document.querySelector(s);
const store = {get:k=>{try{return localStorage.getItem(k)}catch(e){return null}},
               set:(k,v)=>{try{localStorage.setItem(k,v)}catch(e){}}};

function toast(msg,kind){const t=$("#toast");t.textContent=msg;t.classList.toggle("info",kind==="info");t.classList.add("on");
  clearTimeout(toast.t);toast.t=setTimeout(()=>t.classList.remove("on"),9000);}
toast.hide=()=>$("#toast").classList.remove("on");
$("#toast").onclick=toast.hide;

function idNum(id){const [p,n]=id.split("-");return [p,+n];}
function rank(list,v){const i=(list||[]).indexOf(v);return i<0?99:i;}
function cmp(a,b){
  const o=DATA.options;
  if(sortKey==="id"){const [pa,na]=idNum(a.id),[pb,nb]=idNum(b.id);
    return (rank(o.projects,pa)-rank(o.projects,pb))||(na-nb);}
  if(sortKey==="project") return (rank(o.projects,a.project)-rank(o.projects,b.project))||(idNum(a.id)[1]-idNum(b.id)[1]);
  if(sortKey==="updated_at") return (a.updated_at||0)-(b.updated_at||0);
  if(sortKey==="priority") return rank(o.priorities,a.priority)-rank(o.priorities,b.priority);
  const x=(a[sortKey]??"").toString().toLowerCase(), y=(b[sortKey]??"").toString().toLowerCase();
  if(!x&&y) return 1; if(x&&!y) return -1;
  return x<y?-1:x>y?1:0;
}

// The order the dropdowns list values in (filters, rows, bulk bar, New issue). Projects
// and types run A-Z; statuses run from most in need of you to done; priorities keep
// their config order. Sorting the table itself still follows the config order.
const STATUS_ORDER=["blocked","paused","open","in-progress","verified","closed"];
function listed(kind,list){
  list=[...(list||[])];
  if(kind==="project"||kind==="type") return list.sort((a,b)=>a.localeCompare(b));
  if(kind==="status") return [...STATUS_ORDER.filter(x=>list.includes(x)),...list.filter(x=>!STATUS_ORDER.includes(x))];
  return list;
}
function opt(list,v,blank){
  let h=blank!==undefined?`<option value="">${blank}</option>`:"";
  for(const x of list) h+=`<option${x===v?" selected":""}>${esc(x)}</option>`;
  if(v&&!list.includes(v)) h+=`<option selected disabled>${esc(v)}</option>`;
  return h;
}
function esc(s){return String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}

function cell(r,k){
  const o=DATA.options, dis=r.locked?" disabled":"";
  switch(k){
    case "sel": return `<input type="checkbox" class="pick"${selected.has(r.id)?" checked":""}${dis} aria-label="Select ${r.id}">`;
    case "id": return `<button class="exp" aria-expanded="${expanded.has(r.id)}" aria-label="${expanded.has(r.id)?"Hide":"Show"} the context of ${esc(r.id)}" title="${expanded.has(r.id)?"Hide":"Show"} the context (or click the ID)">`
      + `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3.5 10.5 8 6 12.5"/></svg></button>`
      + `<span class="idtxt">${esc(r.id)}</span>`+(r.locked?` <span class="lock" title="${esc(r.locked)}">🔒</span>`:"");
    case "project":
      return r.locked?esc(r.project):`<select data-f="project" title="Moving it gives it a new ID">${opt(listed("project",o.projects),r.project)}</select>`;
    case "title": return `<input data-f="title" value="${esc(r.title)}" title="${esc(r.path)}"${dis}>`;
    case "type": case "priority": case "assignee": {
      const chip=k==="priority"?` class="chip p-${esc(r.priority)}"`:"";
      return `<select data-f="${k}"${chip}${dis}>${opt(listed(k,{type:o.types,priority:o.priorities,assignee:o.assignees}[k]),r[k])}</select>`;
    }
    case "status":
      return r.locked?`<span class="chip s-${esc(r.status)}">${esc(r.status)}</span>`
        :`<select data-f="status" class="chip s-${esc(r.status)}">${opt(listed("status",o.statuses),r.status)}</select>`;
    case "resolution":
      return r.status==="closed"&&!r.locked
        ?`<select data-f="resolution">${opt(o.resolutions,r.resolution)}</select>`:esc(r.resolution||"");
    case "due": return `<input type="date" data-f="due" value="${esc(r.due||"")}"${dis}>`;
    case "blocked_on": {
      const tip=blockTip(r.blocked_on);
      return `<input data-f="blocked_on" value="${esc(r.blocked_on||"")}" placeholder="—" autocomplete="off"${tip?` title="${esc(tip)}"`:""}${dis}>`;
    }
    case "opened": return esc(r.opened||"");
    case "updated_at": {
      if(!r.updated_at) return "";
      const d=new Date(r.updated_at*1000), p=n=>String(n).padStart(2,"0");
      const txt=`${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
      const unc=r.updated_src==="uncommitted";
      const tip=unc?"Saved, not committed yet":r.updated_src==="file"?"The file's own time: git has not answered yet"
        :"Last changed in "+r.updated_src;
      return `<span class="upd${unc?" unc":""}" title="${esc(tip)}">${txt}${unc?" •":""}</span>`;
    }
  }
}
function rowHTML(r){
  return `<tr data-id="${esc(r.id)}" class="${r.locked?"locked ":""}st-${esc(r.status)}${selected.has(r.id)?" selected":""}${expanded.has(r.id)?" open":""}">`
    + COLS.map(c=>`<td class="c-${c.k}${c.k==="id"?" id":""}${c.k==="title"?" title":""}">${cell(r,c.k)}</td>`).join("")+"</tr>"
    + (expanded.has(r.id)?detailHTML(r):"");
}
function detailHTML(r){
  const d=expanded.get(r.id);
  if(d.loading) return `<tr class="detail" data-for="${esc(r.id)}"><td colspan="${COLS.length}">Loading…</td></tr>`;
  const changed=d.draft!==d.context, ro=r.locked?" readonly":"";
  return `<tr class="detail" data-for="${esc(r.id)}"><td colspan="${COLS.length}"><div class="ctx">
    <textarea class="ctx-text" spellcheck="true" aria-label="Context of ${esc(r.id)}"${ro}>${esc(d.draft)}</textarea>
    <div class="ctx-bar"><span class="grow">Context section of <code>${esc(r.path)}</code>${r.locked?" (read-only: "+esc(r.locked)+")":" · ⌘↩ saves"}</span>
      <span class="unsaved"${changed?"":" hidden"}>Unsaved</span>
      ${r.locked?"":`<button class="ctx-revert"${changed?"":" disabled"}>Revert</button><button class="primary ctx-save"${changed?"":" disabled"}>Save context</button>`}
    </div></div></td></tr>`;
}
function replaceRow(id){
  const r=byId.get(id), tr=document.querySelector(`tr[data-id="${id}"]`);
  if(!r||!tr) return null;
  const old=document.querySelector(`tr.detail[data-for="${id}"]`); old&&old.remove();
  tr.insertAdjacentHTML("afterend",rowHTML(r)); tr.remove();
  return document.querySelector(`tr[data-id="${id}"]`);
}
async function toggle(id){
  if(expanded.has(id)){
    const d=expanded.get(id);
    if(d.draft!==d.context&&!confirm(`Discard the unsaved context of ${id}?`)) return;
    expanded.delete(id); replaceRow(id); return;
  }
  expanded.set(id,{loading:true}); replaceRow(id);
  try{
    const res=await fetch("/api/issues/"+id,{cache:"no-store"}); const out=await res.json();
    if(!res.ok) throw new Error(out.error);
    Object.assign(byId.get(id),out.row);
    expanded.set(id,{context:out.context,draft:out.context,sha:out.row.sha});
  }catch(e){expanded.delete(id);toast(id+": could not read the context ("+e.message+")");}
  replaceRow(id);
  const ta=document.querySelector(`tr.detail[data-for="${id}"] textarea`); ta&&ta.focus();
}
function ctxState(id){
  const d=expanded.get(id), box=document.querySelector(`tr.detail[data-for="${id}"]`); if(!d||!box) return;
  const changed=d.draft!==d.context;
  box.querySelector(".unsaved").hidden=!changed;
  for(const b of box.querySelectorAll(".ctx-save,.ctx-revert")) b.disabled=!changed;
}
async function saveContext(id){
  const d=expanded.get(id); if(!d||d.draft===d.context) return;
  const st=await save(id,{context:d.draft},null,d.sha);
  if(st===true){toast.hide();return;}
  if(st===409){
    // The file changed on disk since this box loaded it: take the newer text as the
    // base, keep the draft, and let a second save be a deliberate overwrite.
    try{
      const res=await fetch("/api/issues/"+id,{cache:"no-store"}); const out=await res.json();
      if(res.ok){Object.assign(byId.get(id),out.row); d.context=out.context; d.sha=out.row.sha;
        replaceRow(id); ctxState(id);
        toast(id+": the issue file changed on disk after you opened it. Your draft is kept; Save again to replace the newer context, or Revert to see it.");}
    }catch(e){}
  }
}
async function refreshDetail(id){
  try{
    const res=await fetch("/api/issues/"+id,{cache:"no-store"}); const out=await res.json();
    const d=expanded.get(id); if(!res.ok||!d||d.draft!==d.context) return;
    Object.assign(byId.get(id),out.row); expanded.set(id,{context:out.context,draft:out.context,sha:out.row.sha}); replaceRow(id);
  }catch(e){}
}

// put a row that is new to the page where the current sort puts it, moving no other row
function slot(r){
  if(!order||!matches(r)||order.includes(r.id)) return;
  const at=order.findIndex(id=>{const x=byId.get(id); return x&&cmp(r,x)*sortDir<0;});
  order.splice(at<0?order.length:at,0,r.id);
}
function matches(r){
  const q=$("#q").value.trim().toLowerCase(), fp=$("#f-project").value, fs=$("#f-status").value,
        fr=$("#f-priority").value, ft=$("#f-type").value;
  return (!q||r.id.toLowerCase().includes(q)||r.title.toLowerCase().includes(q)||(r.blocked_on||"").toLowerCase().includes(q))
    &&(!fp||r.project===fp)&&(fs==="live"?r.status!=="closed":!fs||r.status===fs)
    &&(!fr||r.priority===fr)&&(!ft||r.type===ft);
}
function visible(){ return DATA.issues.filter(matches).sort((a,b)=>cmp(a,b)*sortDir); }
// resort: rebuild the order from the filters and the sort. Without it the rows keep their
// places, edited rows included, even when an edit means a row no longer matches the filters.
function render(resort){
  if(resort||!order) order=visible().map(r=>r.id);
  const rows=order.map(id=>byId.get(id)).filter(Boolean);
  $("#rows").innerHTML=rows.map(rowHTML).join("");
  $("#empty").hidden=rows.length>0; $("#empty").textContent="No issues match.";
  $("#histNote").hidden=DATA.history_ready!==false;
  $("#count").innerHTML=`<b>${rows.length}</b> of ${DATA.issues.length} issues`;
  $("#heads").innerHTML=COLS.map(c=>c.k==="sel"
    ?`<th class="nosort"><input type="checkbox" id="pickAll" aria-label="Select all shown"></th>`
    :`<th data-k="${c.k}"${c.nosort?' class="nosort"':""}>${c.label}${sortKey===c.k?` <span class="arrow">${sortDir>0?"▲":"▼"}</span>`:""}</th>`).join("");
  const all=$("#pickAll"); const pickable=rows.filter(r=>!r.locked);
  all.checked=pickable.length>0&&pickable.every(r=>selected.has(r.id));
  all.onchange=()=>{for(const r of pickable){all.checked?selected.add(r.id):selected.delete(r.id);}render();};
  bulkBar();
  for(const k of ["q","f-project","f-status","f-priority","f-type"]){
    const el=$("#"+k); store.set("be."+k,el.value);
    el.classList.toggle("set",el.value!==(k==="f-status"?"live":""));   // narrowed from its default
  }
  store.set("be.sort",sortKey+":"+sortDir);
}
function dirty(n){if(n===null||n===undefined){$("#dirty").textContent="uncommitted: git is slow, unknown for now";return;}
  $("#dirty").innerHTML=n?`<b>${n}</b> uncommitted backlog file${n===1?"":"s"}`:"all changes committed";}

async function load(resort){
  let next;
  try{
    const res=await fetch("/api/issues",{cache:"no-store"});
    next=await res.json();
    if(!res.ok||!Array.isArray(next.issues)) throw new Error(next.error||("HTTP "+res.status));
  }catch(e){
    if(!DATA.issues.length){const em=$("#empty"); em.hidden=false;
      em.textContent="Could not load the issues ("+e.message+"). Is the editor still running? Reload the page to try again.";}
    else toast("Could not reload the issues ("+e.message+").");
    return;
  }
  DATA=next; byId=new Map(DATA.issues.map(r=>[r.id,r]));
  $("#where").textContent=DATA.root;
  const o=DATA.options;
  // first load: the saved choice (the status box starts on "Not closed", which must not
  // win over it); later loads: what is selected now
  const fill=(id,list,first)=>{const el=$(id),keep=DATA_LOADED?el.value:(store.get("be."+id.substring(1))??el.value);
    el.innerHTML=first+list.map(x=>`<option>${esc(x)}</option>`).join("");
    if(keep!==null&&[...el.options].some(op=>op.value===keep)) el.value=keep;};
  fill("#f-project",listed("project",o.projects),`<option value="">All projects</option>`);
  fill("#f-status",listed("status",o.filter_statuses||o.statuses),`<option value="live">Not closed</option><option value="">All statuses</option>`);
  fill("#f-priority",o.priorities,`<option value="">All priorities</option>`);
  fill("#f-type",listed("type",o.types),`<option value="">All types</option>`);
  DATA_LOADED=true;
  for(const id of [...selected]) if(!byId.has(id)||byId.get(id).locked) selected.delete(id);
  for(const id of [...expanded.keys()]) if(!byId.has(id)) expanded.delete(id);
  dirty(DATA.uncommitted);
  lastProblems=(DATA.problems||[]).join("\n");
  if(lastProblems) toast("The backlog has problems:\n"+lastProblems);
  render(resort);
  for(const [id,d] of expanded) if(!d.loading&&d.draft===d.context) refreshDetail(id);
}

// true on success, else the HTTP status (0 when the editor could not be reached)
async function save(id,changes,el,sha){
  saving++;
  try{ return await save1(id,changes,el,sha); } finally { saving--; }
}
async function save1(id,changes,el,sha){
  const r=byId.get(id);
  el&&el.classList.add("saving");
  try{
    const res=await fetch("/api/issues/"+id,{method:"POST",
      headers:{"Content-Type":"application/json","X-Backlog-Token":TOKEN},
      body:JSON.stringify({sha:sha||r.sha,changes})});
    const out=await res.json();
    if(!res.ok){
      toast(id+": "+out.error);
      if(res.status===409&&!("context" in changes)) await load(); else if(res.status!==409) render();
      return res.status;
    }
    if(out.old_id){
      // Moved to another project: new ID, new file, and other issues' mentions rewritten.
      const nid=out.row.id;
      if(selected.delete(id)) selected.add(nid);
      if(expanded.has(id)){const d=expanded.get(id); d.sha=out.row.sha; expanded.set(nid,d); expanded.delete(id);}
      if(order) order=order.map(x=>x===id?nid:x);   // the moved row keeps its place
      moves.push(`${id} → ${nid}`+(out.updated.length?` (mentions updated in ${out.updated.join(", ")})`:""));
      await load();
      return true;
    }
    Object.assign(r,out.row); dirty(out.uncommitted);
    const d=expanded.get(id);
    if(d&&!d.loading&&out.context!==undefined){
      // a context save adopts the saved text; any other save keeps an unsaved draft
      if("context" in changes||d.draft===d.context) d.draft=out.context;
      d.context=out.context; d.sha=out.row.sha;
    }
    const tr=replaceRow(id);
    if(tr){
      const f=Object.keys(changes)[0];
      const n=f==="context"?document.querySelector(`tr.detail[data-for="${id}"] td`)
        :(tr.querySelector(`[data-f="${f}"]`)||tr.querySelector("td.id"));
      n&&(n.closest("td")||n).classList.add("saved");}
    return true;
  }catch(e){toast(id+": could not reach the editor ("+e.message+"). Is it still running?");render();return 0;}
}

function askResolution(id,current){
  return new Promise(resolve=>{
    const d=$("#closeDlg"); $("#closeId").textContent=id;
    $("#closeRes").innerHTML=opt(DATA.options.resolutions,current||"done");
    d.onclose=()=>resolve(d.returnValue==="ok"?$("#closeRes").value:null);
    d.returnValue=""; d.showModal();
  });
}

async function change(id,field,value,el){
  const r=byId.get(id);
  if(field==="due"||field==="blocked_on"||field==="title") value=value||null;
  if((r[field]??null)===(value??null)) return;
  const changes={[field]:value};
  if(field==="project"){
    if(!confirm(`Move ${id} to ${value}?\n\nIt gets a new ID (the next free ${value} number), its file moves to the ${value} folder, and mentions of ${id} in other issues are updated.`)){render();return;}
    if(await save(id,changes,el)===true) reportMoves();
    return;
  }
  if(field==="status"&&value==="closed"){
    const res=await askResolution(id,r.resolution);
    if(!res){render();return;}
    changes.resolution=res;
  }
  await save(id,changes,el);
}

$("#rows").addEventListener("change",e=>{
  if(e.target.dataset) delete e.target.dataset.picked;   // see acPick
  const tr=e.target.closest("tr"); if(!tr) return; const id=tr.dataset.id;
  if(e.target.classList.contains("pick")){e.target.checked?selected.add(id):selected.delete(id);
    tr.classList.toggle("selected",e.target.checked);bulkBar();return;}
  const f=e.target.dataset.f; if(f) change(id,f,e.target.value,e.target.closest("td"));
});
$("#rows").addEventListener("click",e=>{
  if(e.target.closest("button.exp")||e.target.closest(".idtxt")){toggle(e.target.closest("tr").dataset.id);return;}
  const det=e.target.closest("tr.detail"); if(!det) return; const id=det.dataset.for;
  if(e.target.closest(".ctx-save")) saveContext(id);
  if(e.target.closest(".ctx-revert")){const d=expanded.get(id); d.draft=d.context;
    det.querySelector("textarea").value=d.context; ctxState(id);}
});
$("#rows").addEventListener("input",e=>{
  if(!e.target.matches("textarea.ctx-text")) return;
  const id=e.target.closest("tr.detail").dataset.for; expanded.get(id).draft=e.target.value; ctxState(id);
});
$("#rows").addEventListener("keydown",e=>{
  if(e.target.matches("textarea.ctx-text")&&e.key==="Enter"&&(e.metaKey||e.ctrlKey)){
    e.preventDefault(); saveContext(e.target.closest("tr.detail").dataset.for); return;}
  if(e.key==="Enter"&&e.target.matches("input[data-f]")) e.target.blur();
  if(e.key==="Escape"&&e.target.matches("input[data-f]")){const r=byId.get(e.target.closest("tr").dataset.id);
    e.target.value=r[e.target.dataset.f]||"";e.target.blur();}
});
$("#heads").addEventListener("click",e=>{const th=e.target.closest("th[data-k]"); if(!th) return;
  const k=th.dataset.k; sortDir=sortKey===k?-sortDir:(k==="updated_at"?-1:1); sortKey=k; render(true);});
for(const id of ["#q","#f-project","#f-status","#f-priority","#f-type"])
  $(id).addEventListener(id==="#q"?"input":"change",()=>render(true));
$("#reload").onclick=()=>load(true);
document.addEventListener("keydown",e=>{
  if(e.target.matches("input,select,textarea")||document.querySelector("dialog[open]")) return;
  if(e.key==="/"){e.preventDefault();$("#q").focus();}
  if((e.key==="n"||e.key==="N")&&!e.metaKey&&!e.ctrlKey&&!e.altKey){e.preventDefault();openNew();}
});

function bulkBar(){
  $("#bulk").classList.toggle("on",selected.size>0); $("#nsel").textContent=selected.size;
  const f=$("#b-field").value, o=DATA.options;
  const list=listed(f,{status:o.statuses,priority:o.priorities,type:o.types,assignee:o.assignees,project:o.projects}[f]);
  const keep=$("#b-value").value;
  $("#b-value").innerHTML=list.map(x=>`<option>${esc(x)}</option>`).join("");
  if(list.includes(keep)) $("#b-value").value=keep;
}
$("#b-field").onchange=bulkBar;
function reportMoves(){ if(moves.length) toast("Moved "+moves.splice(0).join("\n"),"info"); }

// ---- new issue
function openNew(){
  const o=DATA.options, f=$("#newForm");
  const fill=(name,list,v)=>{f.elements[name].innerHTML=list.map(x=>`<option${x===v?" selected":""}>${esc(x)}</option>`).join("");};
  f.elements.project.innerHTML=`<option value="">Choose a project…</option>`+listed("project",o.projects).map(x=>`<option>${esc(x)}</option>`).join("");
  f.elements.project.value=$("#f-project").value||"";
  fill("type",listed("type",o.types),"story"); fill("priority",o.priorities,"normal");
  fill("status",listed("status",o.new_statuses),"open"); fill("assignee",o.assignees,o.assignees[0]);
  for(const n of ["title","due","blocked_on","context"]) f.elements[n].value="";
  $("#newErr").hidden=true; newHint(); $("#newSubmit").disabled=false; $("#newSubmit").textContent="Create issue";
  $("#newDlg").showModal(); (f.elements.project.value?$("#newTitle"):f.elements.project).focus();
}
function newHint(){
  const p=$("#newProject").value;
  $("#newHint").textContent=p?`It will be ${p}-<the next free ${p} number>, counting every ${p} ID git has seen.`
    :"Pick a project first: it is the ID's prefix (CORE-12, INFRA-7…).";
}
$("#newProject").onchange=newHint;
$("#new").onclick=openNew;
$("#newCancel").onclick=()=>$("#newDlg").close();
$("#newForm").addEventListener("keydown",e=>{
  if(e.key==="Enter"&&(e.metaKey||e.ctrlKey)){e.preventDefault();$("#newForm").requestSubmit();}});
$("#newForm").addEventListener("submit",async e=>{
  e.preventDefault();
  const f=e.target, issue={};
  for(const n of ["project","title","type","priority","status","assignee","due","blocked_on","context"]) issue[n]=f.elements[n].value;
  const err=m=>{$("#newErr").textContent=m;$("#newErr").hidden=false;};
  if(!issue.project){err("Pick a project: it sets the ID prefix.");f.elements.project.focus();return;}
  if(!issue.title.trim()){err("Give it a title.");$("#newTitle").focus();return;}
  const btn=$("#newSubmit"); btn.disabled=true; btn.textContent="Creating…";
  try{
    const res=await fetch("/api/issues",{method:"POST",
      headers:{"Content-Type":"application/json","X-Backlog-Token":TOKEN},body:JSON.stringify({issue})});
    const out=await res.json();
    if(!res.ok){err(out.error);btn.disabled=false;btn.textContent="Create issue";return;}
    $("#newDlg").close();
    DATA.issues.push(out.row); byId.set(out.row.id,out.row); dirty(out.uncommitted);
    slot(out.row);
    render();
    const tr=document.querySelector(`tr[data-id="${out.row.id}"]`);
    if(tr){tr.scrollIntoView({block:"center"}); tr.querySelector("td.id").classList.add("saved");
      toast(`Created ${out.row.id}.`,"info");}
    else toast(`Created ${out.row.id}. Your filters hide it; clear them to see it.`,"info");
  }catch(ex){err("Could not reach the editor ("+ex.message+"). Is it still running?");btn.disabled=false;btn.textContent="Create issue";}
});
$("#b-clear").onclick=()=>{selected.clear();render();};
$("#b-apply").onclick=async()=>{
  const f=$("#b-field").value, v=$("#b-value").value, ids=[...selected];
  const extra={};
  if(f==="status"&&v==="closed"){const res=await askResolution(ids.length+" issues","done"); if(!res) return; extra.resolution=res;}
  const what=f==="project"?`Move ${ids.length} issue${ids.length===1?"":"s"} to ${v}? Each gets a new ${v} ID, and mentions of the old IDs are updated.`
    :`Set ${f} to "${v}" on ${ids.length} issue${ids.length===1?"":"s"}?`;
  if(!confirm(what)) return;
  let ok=0, failed=[];
  for(const id of ids){const r=byId.get(id); if(!r||r.locked) continue;
    if(r[f]===v&&!extra.resolution){ok++;continue;}
    if(f==="project"&&r.project===v){ok++;continue;}
    (await save(id,{[f]:v,...extra},null))===true?ok++:failed.push(id);}
  selected.clear(); render();
  if(failed.length) toast(`Updated ${ok}; failed: ${failed.join(", ")} (see the messages above)`+(moves.length?"\n\nMoved: "+moves.splice(0).join("\n"):""));
  else reportMoves();
};

// ---- live updates: follow edits made outside this page (Claude, another session, by hand)
let saving=0, syncing=false, lastProblems="", misses=0;
// Updating now would get in the way: you are in a cell, a dialog is open or a save is running.
function userBusy(){
  if(saving||document.querySelector("dialog[open]")) return true;
  const a=document.activeElement;
  return !!(a&&a.matches&&a.matches("input,select,textarea")&&a.closest("#rows"));
}
async function poll(){
  if(document.hidden||syncing||userBusy()||!DATA.stamp) return;
  try{
    const res=await fetch("/api/stamp",{cache:"no-store"}); if(!res.ok) throw new Error(res.status);
    const {stamp}=await res.json();
    if(misses>=3) toast("Reconnected to the editor.","info");
    misses=0;
    if(stamp!==DATA.stamp) await sync();
  }catch(e){ if(++misses===3) toast("Lost touch with the editor: is it still running? The page will catch up when it is back."); }
}
async function sync(){
  syncing=true;
  try{
    const res=await fetch("/api/issues",{cache:"no-store"}); if(!res.ok) return;
    const next=await res.json();
    if(userBusy()) return;                 // you started editing meanwhile: the next poll tries again
    const fresh=new Map(next.issues.map(r=>[r.id,r]));
    for(const [id,r] of byId){             // gone from disk (deleted, or moved by someone else)
      if(fresh.has(id)) continue;
      const d=expanded.get(id);
      if(d&&!d.loading&&d.draft!==d.context){next.issues.push(r);fresh.set(id,r);continue;}  // keep an unsaved draft
      expanded.delete(id); selected.delete(id);
    }
    const changed=[], added=[];
    // the history finishing fills in every Updated time at once: not a change worth a flash
    const histLoaded=DATA.history_ready===false&&next.history_ready;
    const key=r=>JSON.stringify(histLoaded?{...r,updated_at:0,updated_src:""}:r);
    for(const r of next.issues){
      const old=byId.get(r.id);
      if(!old) added.push(r);
      else if(key(old)!==key(r)) changed.push(r.id);
    }
    DATA.issues=next.issues; DATA.options=next.options; DATA.uncommitted=next.uncommitted;
    DATA.problems=next.problems; DATA.stamp=next.stamp; DATA.history_ready=next.history_ready; byId=fresh;
    for(const r of added) slot(r);
    for(const id of [...selected]) if(!byId.has(id)||byId.get(id).locked) selected.delete(id);
    dirty(next.uncommitted);
    const p=(next.problems||[]).join("\n");
    if(p&&p!==lastProblems) toast("The backlog has problems:\n"+p);
    lastProblems=p;
    render();                              // no re-sort: rows keep their places
    for(const id of [...changed,...added.map(r=>r.id)]){
      const tr=document.querySelector(`tr[data-id="${id}"]`); tr&&tr.classList.add("changed");}
    for(const id of changed){const d=expanded.get(id); if(d&&!d.loading&&d.draft===d.context) refreshDetail(id);}
  }catch(e){}
  finally{ syncing=false; }
}
setInterval(poll,2000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden) poll();});

// ---- Blocked on: suggest not-closed issues as you type. Picking one puts its ID in the
// field (after any earlier, comma-separated entries); Enter with nothing picked keeps
// your own text, as before.
const AC_SEL='td.c-blocked_on input[data-f="blocked_on"], #newForm input[name="blocked_on"]';
const ac={el:null,box:null,items:[],at:-1};
function blockTip(v){
  const ids=String(v||"").match(/\b[A-Z][A-Z0-9]*-\d+\b/g)||[];
  return ids.filter(id=>byId.has(id)).map(id=>`${id}: ${byId.get(id).title} (${byId.get(id).status})`).join("\n");
}
function acSegment(v){const i=v.lastIndexOf(","); return {head:i<0?"":v.substring(0,i+1).trimEnd()+" ", q:v.substring(i+1).trim()};}
function acMatches(q,self){
  q=q.toLowerCase(); if(!q) return [];
  const words=q.split(/\s+/).filter(Boolean), out=[];
  for(const r of DATA.issues){
    if(r.status==="closed"||r.id===self) continue;
    const id=r.id.toLowerCase(), t=(r.title||"").toLowerCase();
    const s=id.startsWith(q)?0:id.includes(q)?1:t.startsWith(q)?2:(" "+t).includes(" "+q)?3:t.includes(q)?4
      :words.length>1&&words.every(w=>t.includes(w)||id.includes(w))?5:-1;
    if(s>=0) out.push([s,r]);
  }
  const o=DATA.options;
  out.sort((a,b)=>a[0]-b[0]||(rank(o.projects,a[1].project)-rank(o.projects,b[1].project))||(idNum(a[1].id)[1]-idNum(b[1].id)[1]));
  return out.splice(0,6).map(x=>x[1]);
}
function acMark(text,q){
  const i=q?String(text).toLowerCase().indexOf(q.toLowerCase()):-1;
  return i<0?esc(text):esc(text.substring(0,i))+"<mark>"+esc(text.substring(i,i+q.length))+"</mark>"+esc(text.substring(i+q.length));
}
function acShow(el){
  const tr=el.closest("tr"), {q}=acSegment(el.value);
  ac.el=el; ac.items=acMatches(q,tr&&tr.dataset.id); ac.at=-1;
  if(!ac.items.length){acHide();return;}
  if(!ac.box){
    ac.box=document.createElement("div"); ac.box.className="ac"; ac.box.setAttribute("role","listbox");
    // mousedown, not click: picking must not take the focus off the field first
    ac.box.addEventListener("mousedown",e=>{e.preventDefault();const o=e.target.closest(".ac-opt"); if(o) acPick(+o.dataset.i);});
  }
  const host=el.closest("dialog")||document.body;     // a modal dialog sits above the page
  if(ac.box.parentNode!==host) host.appendChild(ac.box);
  ac.box.innerHTML=ac.items.map((r,i)=>`<div class="ac-opt" role="option" data-i="${i}">`
    +`<b>${acMark(r.id,q)}</b><span class="ac-t">${acMark(r.title,q)}</span><span class="chip ac-s s-${esc(r.status)}">${esc(r.status)}</span></div>`).join("")
    +`<div class="ac-hint">↑↓ choose · ↩ or click picks · ↩ with none chosen keeps your text</div>`;
  ac.box.hidden=false; acPlace();
}
function acPlace(){
  if(!ac.box||ac.box.hidden||!ac.el) return;
  const b=ac.el.getBoundingClientRect(), w=Math.min(Math.max(540,b.width),innerWidth-16);
  ac.box.style.width=w+"px"; ac.box.style.left=Math.max(8,Math.min(b.left,innerWidth-w-8))+"px";
  const h=ac.box.offsetHeight, below=b.bottom+2+h<=innerHeight-4;
  ac.box.style.top=(below||b.top-h-2<0?b.bottom+2:b.top-h-2)+"px";
}
function acHide(){ if(ac.box) ac.box.hidden=true; ac.items=[]; ac.at=-1; }
function acHighlight(){ if(ac.box) ac.box.querySelectorAll(".ac-opt").forEach((o,i)=>o.classList.toggle("on",i===ac.at)); }
function acPick(i){
  const r=ac.items[i], el=ac.el; if(!r||!el) return;
  el.value=acSegment(el.value).head+r.id; acHide();
  if(!el.closest("#rows")) return;
  // The row saves on its change event. Blur fires one if the browser counts this as an
  // edit; if it did not, send it ourselves -- exactly one save either way.
  el.dataset.picked="1"; el.blur();
  if(el.dataset.picked){ delete el.dataset.picked; el.dispatchEvent(new Event("change",{bubbles:true})); }
}
document.addEventListener("input",e=>{ if(e.target.matches&&e.target.matches(AC_SEL)) acShow(e.target); });
document.addEventListener("focusout",e=>{ if(e.target===ac.el) acHide(); });
// capture phase: runs before the row's own Enter (save) and Escape (revert) handling
document.addEventListener("keydown",e=>{
  if(!ac.box||ac.box.hidden||e.target!==ac.el||!ac.items.length) return;
  const n=ac.items.length;
  if(e.key==="ArrowDown"){e.preventDefault();ac.at=Math.min(n-1,ac.at+1);acHighlight();}
  else if(e.key==="ArrowUp"){e.preventDefault();ac.at=Math.max(-1,ac.at-1);acHighlight();}
  else if(e.key==="Enter"&&!e.metaKey&&!e.ctrlKey){
    if(ac.at>=0){e.preventDefault();e.stopPropagation();acPick(ac.at);} else acHide();}
  else if(e.key==="Escape"){e.preventDefault();e.stopPropagation();acHide();}
},true);
window.addEventListener("scroll",acPlace,true);
window.addEventListener("resize",acPlace);

window.addEventListener("beforeunload",e=>{for(const d of expanded.values()) if(!d.loading&&d.draft!==d.context){e.preventDefault();e.returnValue="";return;}});
const s=store.get("be.sort"); if(s){const [k,d]=s.split(":"); sortKey=k; sortDir=+d||1;}
$("#q").value=store.get("be.q")||"";
// Pin the column titles right under the sticky header, whatever height it wraps to.
const pinHeads=()=>document.documentElement.style.setProperty("--hh",Math.floor($("#hdr").getBoundingClientRect().height)+"px");
new ResizeObserver(pinHeads).observe($("#hdr")); pinHeads();
load();
</script>
</body></html>
"""


if __name__ == "__main__":
    sys.exit(main())
