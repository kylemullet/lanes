#!/usr/bin/env python3
"""Import an existing backlog into lanes issues: a CSV export or a Markdown checklist.

    sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_import.py backlog.csv --project CORE           # preview
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_import.py backlog.csv --project CORE --write   # mint them
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_import.py TODO.md --project CORE --write

It previews by default: each issue it would mint, with every value it had to map. `--write`
mints them with the plugin's own numbering (backlog_new.py) into the main clone's backlog,
then runs the backlog check over them; if the check fails, every file it wrote is removed
again, so nothing is left half-imported. Nothing is committed or pushed: review with
`git status` and commit the backlog folder yourself.

CSV: one row per issue under a header row. Column names are matched case-insensitively,
and the usual names from other trackers are understood:

    title        title, summary, name, subject, issue, task
    context      context, description, body, details, notes
    project      project, key, prefix              (one of backlog.projects)
    type         type, issue type, kind, category
    priority     priority, severity
    status       status, state
    assignee     assignee, owner, assigned to      (an operator short, else kept as a note)
    due          due, due date, deadline           (YYYY-MM-DD)
    blocked_on   blocked on, blocked by, blocker

Markdown: each top-level list item is one issue, titled by the item's text. A checked box
(`- [x]`) imports as closed (done). Lines indented under an item, nested items included,
become its Context. A heading that names a configured project (`## CORE`) sets the project
for the items under it; any other heading is noted in the Context of the items under it.

Values are mapped onto the lanes vocabulary: done / resolved / fixed -> closed (done);
won't fix / cancelled -> closed (wont-do); duplicate -> closed (duplicate); on hold /
someday / icebox -> paused; in progress -> open (in-progress is the claim a lane makes,
not a status to import); p0 / urgent / highest -> critical; p1 -> high; medium / p2 ->
normal; p3 / lowest -> low; defect -> bug; task / feature -> story. A row with a value it
cannot map is listed and nothing is minted until it is fixed.
"""
from __future__ import annotations

import argparse
import csv
import datetime
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import backlog_index as bidx              # noqa: E402  (a sibling script, path set above)
import backlog_new as bn                  # noqa: E402

COLUMNS = {
    "title": ("title", "summary", "name", "subject", "issue", "task"),
    "context": ("context", "description", "body", "details", "notes"),
    "project": ("project", "key", "prefix"),
    "type": ("type", "issue type", "kind", "category"),
    "priority": ("priority", "severity"),
    "status": ("status", "state"),
    "assignee": ("assignee", "owner", "assigned to"),
    "due": ("due", "due date", "deadline"),
    "blocked_on": ("blocked on", "blocked by", "blocker"),
}

OPEN, BLOCKED, PAUSED = ("open", None), ("blocked", None), ("paused", None)
DONE, WONT = ("closed", "done"), ("closed", "wont-do")
STATUS_WORDS = {                          # -> (status, resolution)
    **dict.fromkeys(("open", "todo", "to do", "new", "backlog", "ready", "planned", "in progress",
                     "in-progress", "doing", "started", "active", "in review"), OPEN),
    **dict.fromkeys(("blocked", "waiting"), BLOCKED),
    **dict.fromkeys(("paused", "on hold", "someday", "icebox", "later", "deferred"), PAUSED),
    **dict.fromkeys(("closed", "done", "complete", "completed", "resolved", "fixed", "shipped",
                     "verified"), DONE),
    **dict.fromkeys(("wont-do", "won't do", "wont do", "won't fix", "wontfix", "cancelled",
                     "canceled", "rejected", "obsolete"), WONT),
    "duplicate": ("closed", "duplicate"),
    "superseded": ("closed", "superseded"),
}
PRIORITY_WORDS = {
    **dict.fromkeys(("critical", "blocker", "urgent", "highest", "p0"), "critical"),
    **dict.fromkeys(("high", "major", "p1"), "high"),
    **dict.fromkeys(("normal", "medium", "med", "moderate", "p2"), "normal"),
    **dict.fromkeys(("low", "minor", "lowest", "trivial", "p3", "p4"), "low"),
}
TYPE_WORDS = {
    **dict.fromkeys(("bug", "defect"), "bug"),
    **dict.fromkeys(("story", "task", "feature", "enhancement", "improvement"), "story"),
    **dict.fromkeys(("spike", "research", "investigation"), "spike"),
    **dict.fromkeys(("chore", "maintenance"), "chore"),
    "epic": "epic", "decision": "decision", "qa": "qa",
}
RESOLUTION_PLACEHOLDER = "(Fill on close: what settled it, with evidence / links.)"
IMPORTED_CLOSED = "Imported as closed from the previous tracker."


class ImportProblem(ValueError):
    pass


def _norm(word) -> str:
    return re.sub(r"\s+", " ", str(word or "").strip().lower().replace("_", " "))


# ------------------------------------------------------------------- reading
def read_csv(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise ImportProblem(f"{path.name}: no header row")
        names = {}
        for col in reader.fieldnames:
            for field, aliases in COLUMNS.items():
                if _norm(col) in aliases and field not in names.values():
                    names[col] = field
                    break
        if "title" not in names.values():
            raise ImportProblem(f"{path.name}: no title column (one of: {', '.join(COLUMNS['title'])})")
        rows = []
        for n, raw in enumerate(reader, start=2):
            row = {names[c]: (v or "").strip() for c, v in raw.items() if c in names}
            if row.get("title"):
                row["_where"] = f"line {n}"
                rows.append(row)
        return rows


ITEM = re.compile(r"^[-*+]\s+(?:\[( |x|X)\]\s+)?(.*\S)\s*$")
HEADING = re.compile(r"^#{1,6}\s+(.*\S)\s*$")


def read_markdown(path: Path, projects) -> list[dict]:
    rows, cur, project, section = [], None, None, None
    for n, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        h, m = HEADING.match(line), ITEM.match(line)
        if h:
            cur, text = None, h.group(1).strip()
            if text.upper() in projects:
                project, section = text.upper(), None
            else:
                section = text
        elif m:
            cur = {"title": m.group(2).strip(), "_where": f"line {n}", "_lines": [],
                   "_notes": [f"Imported from the section “{section}”."] if section else []}
            if m.group(1) in ("x", "X"):
                cur["status"] = "done"
            if project:
                cur["project"] = project
            rows.append(cur)
        elif cur is not None and (not line.strip() or line[:1].isspace()):
            cur["_lines"].append(line)            # indented under the item: its Context
        else:
            cur = None                            # a paragraph outside the list ends the item
    for r in rows:
        lines = r.pop("_lines")
        indent = min((len(x) - len(x.lstrip()) for x in lines if x.strip()), default=0)
        r["context"] = "\n".join(x[indent:].rstrip() for x in lines).strip()
        r["context"] = "\n\n".join(t for t in [r["context"], *r.pop("_notes")] if t)
    return rows


# ------------------------------------------------------------------- mapping
def _map(value, allowed, words):
    v = _norm(value)
    got = v if v in allowed else words.get(v)
    return got if got in allowed else None


def plan(rows: list[dict], default_project: str | None, today: str) -> tuple[list[dict], list[str]]:
    """-> (issues to mint, problems). Each issue is create_issue's keyword arguments, plus
    `_where` and `_notes`: the source line and every value that was mapped."""
    out, problems = [], []
    for row in rows:
        where, notes, extra = row["_where"], [], []
        project = (row.get("project") or default_project or "").strip().upper()
        if not project:
            problems.append(f"{where}: no project (pass --project, or add a project column)")
            continue
        if project not in bidx.PROJECTS:
            problems.append(f"{where}: project {project!r} is not in backlog.projects {list(bidx.PROJECTS)}")
            continue

        status, resolution = OPEN
        if row.get("status"):
            got = STATUS_WORDS.get(_norm(row["status"]))
            if got is None:
                problems.append(f"{where}: status {row['status']!r} has no lanes meaning")
                continue
            status, resolution = got
            if _norm(row["status"]) not in (status, resolution):
                notes.append(f"status {row['status']!r} -> {status}" + (f" ({resolution})" if resolution else ""))

        priority = "normal" if "normal" in bidx.PRIORITIES else bidx.PRIORITIES[len(bidx.PRIORITIES) // 2]
        if row.get("priority"):
            priority = _map(row["priority"], bidx.PRIORITIES, PRIORITY_WORDS)
            if priority is None:
                problems.append(f"{where}: priority {row['priority']!r} is not one of {list(bidx.PRIORITIES)}")
                continue
            if _norm(row["priority"]) != priority:
                notes.append(f"priority {row['priority']!r} -> {priority}")

        type_ = "story" if "story" in bidx.TYPES else bidx.TYPES[0]
        if row.get("type"):
            type_ = _map(row["type"], bidx.TYPES, TYPE_WORDS)
            if type_ is None:
                problems.append(f"{where}: type {row['type']!r} is not one of {list(bidx.TYPES)}")
                continue
            if _norm(row["type"]) != type_:
                notes.append(f"type {row['type']!r} -> {type_}")

        assignee = None
        if row.get("assignee"):
            who = row["assignee"].strip()
            if who in bidx.ASSIGNEES:
                assignee = who
            else:
                extra.append(f"Assigned to {who} in the previous tracker.")
                notes.append(f"assignee {who!r} is not an operator -> {bidx.DEFAULT_ASSIGNEE}")

        due = row.get("due") or None
        if due and not bidx.valid_date(due):
            problems.append(f"{where}: due {due!r} is not a YYYY-MM-DD date")
            continue

        blocked_on = row.get("blocked_on") or None
        if status == "blocked" and not blocked_on:
            blocked_on = "(see Context)"
        elif status != "blocked" and blocked_on:
            extra.append(f"Blocked on, in the previous tracker: {blocked_on}")
            blocked_on = None

        context = "\n\n".join(t for t in [row.get("context", "").strip(), "\n".join(extra)] if t)
        out.append({
            "project": project, "title": row["title"], "type_": type_, "priority": priority,
            "status": status, "resolution": resolution, "assignee": assignee, "due": due,
            "blocked_on": blocked_on, "context": context or None, "opened": today,
            "closed": today if status == "closed" else None,
            "_where": where, "_notes": notes,
        })
    return out, problems


# ------------------------------------------------------------------- writing
def mint(issues: list[dict], reported_by: str | None = None) -> list[Path]:
    """Write every issue, then run the backlog check; on a problem in any new file, remove
    them all and raise ImportProblem. -> the paths written."""
    written: list[Path] = []
    fetched = set()
    try:
        for it in issues:
            kw = {k: v for k, v in it.items() if not k.startswith("_")}
            body = bn.BODY_STUB
            if kw["status"] == "closed":
                body = body.replace(RESOLUTION_PLACEHOLDER, IMPORTED_CLOSED, 1)
            path = bn.create_issue(**kw, body=body, reported_by=reported_by, regen_index=False,
                                   backlog=bidx.BACKLOG, fetch=kw["project"] not in fetched)
            fetched.add(kw["project"])            # one fetch per project numbers them all
            written.append(path)
        issues_now, problems = bidx.load_issues()
        mine = [str(p.relative_to(bidx.ROOT)) for p in written]
        bad = [p for p in bidx.check_problems(issues_now, problems) if any(m in p for m in mine)]
        if bad:
            raise ImportProblem("the backlog check failed on the imported issues:\n  " + "\n  ".join(bad))
    except BaseException:
        for p in written:
            p.unlink(missing_ok=True)
        raise
    return written


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", help="a .csv file, or a .md checklist")
    ap.add_argument("--project", help="the project for rows that name none")
    ap.add_argument("--reported-by", help="who raised them: an operator short or `claude` (default: none)")
    ap.add_argument("--root", help="the repository to import into (default: the one you run it in)")
    ap.add_argument("--write", action="store_true", help="mint the issues (default: preview only)")
    args = ap.parse_args(argv)

    bidx.configure(Path(args.root).resolve() if args.root else None)
    root = bidx.main_clone()                      # the copy backlog changes are committed from
    if root != bidx.ROOT:
        bidx.configure(root)
    bn.ROOT, bn.BACKLOG, bn.BACKLOG_REL = bidx.ROOT, bidx.BACKLOG, bidx.BACKLOG_REL

    src = Path(args.source)
    try:
        if not src.is_file():
            raise ImportProblem(f"{src} is not a file")
        if src.suffix.lower() == ".csv":
            rows = read_csv(src)
        elif src.suffix.lower() in (".md", ".markdown", ".txt"):
            rows = read_markdown(src, bidx.PROJECTS)
        else:
            raise ImportProblem(f"{src.name}: expected a .csv or a .md file")
    except ImportProblem as e:
        print(f"backlog_import: {e}", file=sys.stderr)
        return 2

    issues, problems = plan(rows, args.project, datetime.date.today().isoformat())
    for it in issues:
        tags = f"{it['type_']}, {it['priority']}, {it['status']}" + (f" ({it['resolution']})" if it["resolution"] else "")
        print(f"  {it['project']:<8} {it['title'][:70]}  [{tags}]")
        for note in it["_notes"]:
            print(f"           · {note}")
    for p in problems:
        print(f"  SKIP {p}")
    print(f"{len(issues)} to import, {len(problems)} with problems, into {bidx.BACKLOG_REL}/")
    if problems:
        print("Nothing minted: fix those rows (or add the value to the config's backlog lists) and run it again.")
        return 1
    if not issues:
        print("Nothing to import.")
        return 0
    if not args.write:
        print("Preview only: run it again with --write to mint them.")
        return 0
    try:
        written = mint(issues, args.reported_by)
    except (ImportProblem, ValueError) as e:
        print(f"backlog_import: nothing imported. {e}", file=sys.stderr)
        return 1
    print(f"Minted {len(written)} issues. Nothing is committed: review with `git status`, "
          f"then commit {bidx.BACKLOG_REL}/.")
    try:
        bidx.refresh_main_view()
    except Exception:                             # the view is a convenience; the issues are written
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
