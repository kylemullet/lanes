"""backlog_edit.py: the editable backlog page's writes, tested on its Backlog class.

No server is started here: the page reads live in a file of their own if they are ever
tested (see test_backlog_serve.py for why page reads and git calls stay apart).
"""
import re

import pytest

import backlog_edit as bedit
import backlog_index as bidx
import backlog_new as bn
import lanes_config as lc
from conftest import git


@pytest.fixture
def backlog(repo, monkeypatch):
    """A Backlog over `repo` with two projects and three issues, committed. Backlog() calls
    configure(), so every global it writes is restored afterwards."""
    monkeypatch.setattr(lc, "git_user_name", lambda cwd=None: "Tester")
    cfg = repo / ".claude" / "lanes" / "config.toml"
    cfg.parent.mkdir(parents=True)
    lc.write_lf(cfg, '[backlog]\nprojects = ["CORE", "INFRA"]\n')
    for k, v in bidx.settings(repo).items():
        monkeypatch.setattr(bidx, k, v)
    for k in ("ROOT", "BACKLOG", "BACKLOG_REL"):
        monkeypatch.setattr(bn, k, getattr(bidx, k))
    for title in ("Add dark mode", "Fix the login crash"):
        bn.create_issue("CORE", title, regen_index=False, backlog=bidx.BACKLOG, fetch=False)
    bn.create_issue("INFRA", "Rotate logs", regen_index=False, backlog=bidx.BACKLOG, fetch=False,
                    context="Follows CORE-2.")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "issues", cwd=repo)
    return bedit.Backlog(bidx, lc, repo)


def _file(b, issue_id):
    return next(b.root.glob(f"docs/backlog/*/{issue_id}-*.md"))


def _edit(b, issue_id, **changes):
    return b.edit(issue_id, b.detail(issue_id)["row"]["sha"], changes)["row"]


def test_a_field_edit_rewrites_only_its_line(backlog):
    before = _file(backlog, "CORE-1").read_text(encoding="utf-8")
    row = _edit(backlog, "CORE-1", priority="high")
    after = _file(backlog, "CORE-1").read_text(encoding="utf-8")
    assert row["priority"] == "high"
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b]
    assert changed == [("priority: normal", "priority: high")]


def test_a_stale_sha_is_refused(backlog):
    sha = backlog.detail("CORE-1")["row"]["sha"]
    _edit(backlog, "CORE-1", title="Add a dark mode")
    with pytest.raises(bedit.EditError) as e:
        backlog.edit("CORE-1", sha, {"priority": "low"})
    assert e.value.status == 409


def test_in_progress_by_hand_writes_a_claim_marker_and_another_status_removes_it(backlog):
    original = _file(backlog, "CORE-1").read_text(encoding="utf-8")
    _edit(backlog, "CORE-1", status="in-progress")
    text = _file(backlog, "CORE-1").read_text(encoding="utf-8")
    assert re.search(r"^⏳ IN-PROGRESS \(.*" + re.escape(bedit.HAND_TAG) + r".*\*\*WORKTREE PENDING\.\*\*", text, re.M)
    issues, problems = bidx.load_issues()
    assert bidx.check_problems(issues, problems) == []
    assert backlog.detail("CORE-1")["row"]["locked"] is None           # still the operator's to edit
    _edit(backlog, "CORE-1", status="open")
    assert _file(backlog, "CORE-1").read_text(encoding="utf-8") == original


def test_a_lanes_claim_is_read_only(backlog):
    path = _file(backlog, "CORE-1")
    text = path.read_text(encoding="utf-8").replace("status: open", "status: in-progress")
    text = text.replace("## Current status\n\n", "## Current status\n\n⏳ IN-PROGRESS (2026-12-01, "
                        "Tester's session on box) — **ACTIVE LANE.** in a worktree\n\n", 1)
    lc.write_lf(path, text)
    assert backlog.detail("CORE-1")["row"]["locked"]
    with pytest.raises(bedit.EditError):
        _edit(backlog, "CORE-1", priority="low")


def test_moving_an_issue_takes_the_next_number_and_rewrites_mentions(backlog):
    row = _edit(backlog, "CORE-2", project="INFRA")
    assert row["id"] == "INFRA-2"
    assert not list(backlog.root.glob("docs/backlog/CORE/CORE-2-*.md"))
    assert "Follows INFRA-2." in _file(backlog, "INFRA-1").read_text(encoding="utf-8")


def test_new_issue_uses_the_plugin_numbering(backlog):
    row = backlog.create({"project": "CORE", "title": "Export to PDF", "type": "bug", "priority": "high"})["row"]
    assert (row["id"], row["type"], row["priority"], row["status"]) == ("CORE-3", "bug", "high", "open")


def test_verified_cannot_be_set_here(backlog):
    with pytest.raises(bedit.EditError):
        _edit(backlog, "CORE-1", status="verified")


def test_the_page_loads_nothing_from_another_host():
    """The page is served from 127.0.0.1 and works offline: no script, style or font from
    anywhere else."""
    assert not re.search(r"""(src|href)=["']?(https?:)?//""", bedit.PAGE)
    assert not re.search(r"""@import|url\(\s*["']?(https?:)?//""", bedit.PAGE)
    assert "__TOKEN__" in bedit.PAGE
