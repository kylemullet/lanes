"""backlog_import.py: an existing backlog (CSV or a Markdown checklist) into lanes issues.

Each test builds a throwaway repository with a lanes config and imports into it; nothing
leaves the machine (no origin, so the numbering fetch has nothing to reach).
"""
import pytest

import backlog_import as bimp
import backlog_index as bidx
import backlog_new as bn
import lanes_config as lc


@pytest.fixture
def lanes_repo(repo, monkeypatch):
    """`repo` with two projects configured, and the module globals restored afterwards:
    configure() writes them, and other test files read them."""
    monkeypatch.setattr(lc, "git_user_name", lambda cwd=None: "Tester")
    cfg = repo / ".claude" / "lanes" / "config.toml"
    cfg.parent.mkdir(parents=True)
    lc.write_lf(cfg, '[backlog]\nprojects = ["CORE", "INFRA"]\n')
    for k, v in bidx.settings(repo).items():
        monkeypatch.setattr(bidx, k, v)
    for k in ("ROOT", "BACKLOG", "BACKLOG_REL"):
        monkeypatch.setattr(bn, k, getattr(bidx, k))
    return repo


def _csv(tmp_path, text):
    p = tmp_path / "old.csv"
    p.write_text(text, encoding="utf-8", newline="")
    return p


def test_csv_columns_and_values_map_onto_the_lanes_vocabulary(lanes_repo, tmp_path):
    rows = bimp.read_csv(_csv(tmp_path,
        "Summary,Description,Issue Type,Priority,State,Owner,Due Date,Project\n"
        "Button wraps,On small screens.,Defect,P1,To Do,Someone Else,2026-12-20,core\n"
        "Backup job,,Task,Medium,In Progress,,,INFRA\n"
        "Old idea,,Feature,Lowest,Won't Fix,,,\n"
        "Vendor,,Task,Urgent,Blocked,,,\n"))
    issues, problems = bimp.plan(rows, "CORE", "2026-12-01")
    assert problems == []
    a, b, c, d = issues
    assert (a["project"], a["type_"], a["priority"], a["status"], a["due"]) == ("CORE", "bug", "high", "open", "2026-12-20")
    assert a["assignee"] is None and "Assigned to Someone Else" in a["context"]
    assert a["context"].startswith("On small screens.")
    assert (b["project"], b["status"]) == ("INFRA", "open")           # in-progress is a lane's claim
    assert (c["status"], c["resolution"], c["closed"]) == ("closed", "wont-do", "2026-12-01")
    assert (d["status"], d["priority"], d["blocked_on"]) == ("blocked", "critical", "(see Context)")


def test_a_value_it_cannot_map_is_a_problem_not_a_guess(lanes_repo, tmp_path):
    rows = bimp.read_csv(_csv(tmp_path, "title,status,project\nA,Limbo,CORE\nB,open,NOPE\nC,open,\n"))
    issues, problems = bimp.plan(rows, None, "2026-12-01")
    assert issues == []
    assert [p.split(":")[0] for p in problems] == ["line 2", "line 3", "line 4"]
    assert "Limbo" in problems[0] and "NOPE" in problems[1] and "--project" in problems[2]


def test_a_csv_without_a_title_column_is_refused(lanes_repo, tmp_path):
    with pytest.raises(bimp.ImportProblem, match="no title column"):
        bimp.read_csv(_csv(tmp_path, "foo,bar\n1,2\n"))


def test_markdown_items_headings_and_indented_context(lanes_repo, tmp_path):
    md = tmp_path / "TODO.md"
    md.write_text(
        "# My list\n\n## INFRA\n- [ ] Rotate logs\n  Disk fills up.\n  - keep 7 days\n- [x] Fix cron\n\n"
        "## Ideas\n* Try a new flow\n\nA paragraph that is not an issue.\n", encoding="utf-8")
    rows = bimp.read_markdown(md, bidx.PROJECTS)
    assert [r["title"] for r in rows] == ["Rotate logs", "Fix cron", "Try a new flow"]
    assert rows[0]["project"] == "INFRA" and rows[0]["context"] == "Disk fills up.\n- keep 7 days"
    assert rows[1]["status"] == "done"
    assert rows[2]["project"] == "INFRA" and "Ideas" in rows[2]["context"]
    assert "paragraph" not in rows[2]["context"]


def test_write_mints_numbered_issues_that_pass_the_check(lanes_repo, tmp_path, capsys):
    src = _csv(tmp_path, "title,status,project\nFirst,open,CORE\nSecond,done,CORE\nThird,someday,INFRA\n")
    assert bimp.main([str(src), "--root", str(lanes_repo)]) == 0
    assert not (lanes_repo / "docs" / "backlog" / "CORE").exists()             # a preview writes nothing
    assert "Preview only" in capsys.readouterr().out

    assert bimp.main([str(src), "--root", str(lanes_repo), "--write"]) == 0
    names = sorted(p.name for p in (lanes_repo / "docs" / "backlog").glob("*/*.md"))
    assert names == ["CORE-1-first.md", "CORE-2-second.md", "INFRA-1-third.md"]
    closed = (lanes_repo / "docs" / "backlog" / "CORE" / "CORE-2-second.md").read_text(encoding="utf-8")
    assert "status: closed" in closed and "resolution: done" in closed and bimp.IMPORTED_CLOSED in closed
    issues, problems = bidx.load_issues()
    assert bidx.check_problems(issues, problems) == []


def test_a_row_with_a_problem_mints_nothing(lanes_repo, tmp_path):
    src = _csv(tmp_path, "title,priority,project\nGood,high,CORE\nBad,whenever,CORE\n")
    assert bimp.main([str(src), "--root", str(lanes_repo), "--write"]) == 1
    assert list((lanes_repo / "docs" / "backlog").glob("*/*.md")) == []


def test_a_failed_check_removes_every_file_it_wrote(lanes_repo, tmp_path, monkeypatch):
    issues, _ = bimp.plan([{"title": "One", "_where": "line 2"}, {"title": "Two", "_where": "line 3"}],
                          "CORE", "2026-12-01")
    monkeypatch.setattr(bidx, "check_problems",
                        lambda issues, problems: [f"{i['_path']}: invented problem" for i in issues])
    with pytest.raises(bimp.ImportProblem, match="invented problem"):
        bimp.mint(issues)
    assert list((lanes_repo / "docs" / "backlog").glob("*/*.md")) == []
