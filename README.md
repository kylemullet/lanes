# lanes

**Claim-gated worktree lanes and a file-based backlog for concurrent agent sessions on one repo.**
A Claude Code plugin. Apache-2.0 · [Privacy policy](https://github.com/kylemullet/lanes/blob/main/README.md#privacy) · [Changelog](CHANGELOG.md)

Several Claude Code sessions (and more than one person) can work one repository at the same
time without colliding, if three things hold: every piece of work is **claimed** before it is
started, every claim is **visible** to every other session and machine, and the rules that make
that safe are **enforced** rather than remembered. `lanes` is those three things, extracted from
a project where they ran for two months across two operators, three machines and a few hundred
closed issues.

## Status

**0.4.11 — complete, pre-release.** Configuration schema, `/lanes:init`, `/lanes:doctor`, the
two backlog scripts, the three protocol skills with their incident references, the
position-guard hook, a marketplace entry, and CI (pytest + `claude plugin validate --strict`).
Installed on two consumers — the project it was extracted from, which runs its backlog gate on
the plugin's scripts, and a solo-mode second adopter. Private until published.

## What it will be

| Layer | What | Where it lives |
| :-- | :-- | :-- |
| **Protocol** — the rule and the incident that produced it | claims as a concurrency primitive with an arbitration rule for ambiguous locks; the backlog as files in git with an integrity gate; the operator-OK gate on *landing*, never on a branch push; assert-position-before-first-edit | ships in the plugin |
| **Binding** — what the rule points at in *this* repo | the test command, the backlog directory, the main branch, who certifies, the port command, the scoped re-run after a logic conflict | `.claude/lanes/config.toml` |
| **Local fact** — true of one project only | data mirrors, bootstraps, a local server, a scheduled check | three extension-point files beside the config |

## Install

The repo is its own marketplace:

```bash
claude plugin marketplace add kylemullet/lanes
claude plugin install lanes@lanes-marketplace
```

A repo that adopts `lanes` commits `enabledPlugins` and `extraKnownMarketplaces` in its
`.claude/settings.json` so the next person opening it is prompted to install. `/lanes:init`
writes the two entries from this machine's marketplace record; by hand, `claude plugin
marketplace add … --scope project` and `claude plugin install … --scope project` write them.
**Run those from the main clone, never from a worktree** — a project-scope install records
the absolute path it was run from. If the repo ignores `.claude/` wholesale, the rule has to become
`.claude/*` with `!.claude/settings.json` and `!.claude/lanes/`. For hacking on the plugin itself, load a
checkout directly: `claude --plugin-dir /path/to/lanes`.

**Updating: every scope you installed.** Claude Code keeps one install per scope, and
`claude plugin update lanes@lanes-marketplace` updates one of them. A machine with both a user-scope
and a project-scope install needs both, then a restart:

```bash
claude plugin update lanes@lanes-marketplace --scope user
claude plugin update lanes@lanes-marketplace --scope project    # from the main clone
```

Otherwise the session can load the stale copy while the other reads current. `/lanes:doctor`'s `version`
and `marketplace` lines check every install that applies to the repo, and name the one the session runs.

## The hook

`hooks/hooks.json` wires `scripts/guard_position.py` as a `PreToolUse` hook on the four edit
tools. It refuses a write that would land in the **main clone OR on the main branch**, and allows
exactly two shapes: a lane write (neither), and the claim's shape (both, AND a `git.main_direct_paths`
path). The EITHER form matters: the incident behind the hook was a docs write made in the main
clone while another lane's branch was checked out, which an AND form passes. It judges only the
repository the session was started in; a target in another repository is allowed as foreign. It
never sees a write made through Bash, so the skill's two-command position check stays the rule.
`sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" guard_position.py --explain <path>` is the dry run.

**The commit guard** (`scripts/guard_commit.py`) closes that gap at git's own `pre-commit`. It
applies the same truth table to the staged set of every commit, so a file written through Bash, or
a commit made from a terminal, is judged when it is committed. `session-startup` runs
`guard_commit.py --install` every session. That writes a small shim into the repository's hooks
directory, which every worktree shares, so there is no per-clone setup step and a plugin update
re-points it. It never overwrites a `pre-commit` hook it did not write and writes nothing when
`core.hooksPath` moves the hooks out of the repository's own hooks directory (it asks
`git rev-parse` where git runs the hook and reads no git configuration);
`/lanes:doctor` reports both, with the line to add by hand. A shim whose
launcher path has vanished allows the commit and says so, so a stale path cannot block a
repository. `git commit --no-verify` bypasses it once; `git.commit_guard = false` turns it off.
`guard_commit.py --explain` judges the current staged set.

Every hook, command and skill runs its script through `scripts/lanes.sh`, never a bare `python3`. The
launcher takes the first of `$LANES_PYTHON`, `python3`, `python` and `py` that proves it is a real
Python 3.11+, and exits 2 when none does. That matters on Windows, where `python3` can be the Microsoft
Store alias: it exits 49, and a `PreToolUse` hook that exits anything but 2 lets the write through, so a
guard that cannot find Python would otherwise fail open. Set `LANES_PYTHON` to pin the interpreter on a
machine; it is per machine, so it is an environment variable and not a config key. The guards hold the same
line one layer down: when git itself cannot run from the hook's PATH, or fails for any reason other than
"not a git repository", the position guard answers `BLOCK` and the commit guard refuses the commit, each
naming the cause — a guard that cannot ask git never waves a write through (LANES-42).

## Commands

- **`/lanes:init [--force] [--projects CORE,INFRA,DOC]`** — sets up everything `/lanes:doctor`
  checks (LANES-52). It writes `.claude/lanes/config.toml` with every key defaulted to **solo
  mode** and the installed plugin version pinned, and the three extension-point stubs. It creates
  the backlog folder with a `README.md`, plus a `.gitignore` there for the two generated views.
  It adds lanes to `.claude/settings.json` from the marketplace this machine installed it from, and
  installs the view hooks and the commit guard. Never overwrites without `--force`, and never
  overwrites `settings.json` at all (it only adds to it); it prints the `git add` for what it wrote.
  The guard is held back while a file it wrote is uncommitted and outside `git.main_direct_paths`
  (by default `settings.json`), since it would refuse that commit, so the sequence on a fresh repo is
  `/lanes:init`, the commit it prints, `/lanes:init` again, then `/lanes:doctor`, which reads 0 warn.
- **`/lanes:doctor [--strict] [--json]`** — one line per check: config valid, this machine has an
  operator row (and, when it has none, the row to add or the one question to ask), config tracked,
  every install scope vs the expected version, stubs present, backlog integrity, every `in-progress` claim
  classified (live / setting up / reserved / **stale-claim candidate**), settings pin the plugin (committed AND
  unmodified in the working tree), this machine's registered marketplace source and installed commit
  match what the repo declares, and the pinned version's release tag is on the plugin's remote.
  Exit 1 on a failure, or on a warning with `--strict`. **It only reports.** A stale-claim
  candidate is a question for the session that owns the claim or for the operator; the doctor
  never edits an issue file, and a claim younger than the 15-minute floor is never a candidate.
  A marker's kind is read from the start of its bold span, so a paraphrase like
  `**ACTIVE LANE — readlines leg.**` classifies as written. A marker with no kind warns at any age.

- **`/lanes:new <PROJECT> "<title>" [--type=…] [--priority=…] [--assignee=…] [--epic=ID]`** — mints
  an issue the operator is raising: the next free ID, `--reported-by=me` (this machine's operator),
  then the Context written from what they said, and the Acceptance criteria rows when they said
  what done looks like, so it ends as a filled issue, not a stub. Plain
  prose works too; the command picks the project and title and says so. Session-raised issues
  keep calling `backlog_new.py` directly with `--reported-by=claude`.
- **`/lanes:claim <ID> [<ID> …]`** — claims a lane in one pushed commit (see below).
- **`/lanes:split <ID> "<child>" ["<child>" …]`** — splits an issue bigger than one landing into
  an epic and its children in one backlog-only push, then writes each child's Context from the
  parent's. An open issue becomes the epic; an epic gains children; a lane's own claimed issue
  files its remainder (under its epic, or a new epic minted over it) for the lane's commit.

All are thin: the work is in `scripts/lanes_init.py`, `scripts/lanes_doctor.py`, `scripts/backlog_new.py`, `scripts/backlog_split.py` and `scripts/lanes_claim.py`, which are
stdlib-only Python (3.11+, for `tomllib`) and run on a machine with no virtualenv.

## The three skills

| Skill | When | What it does |
| :-- | :-- | :-- |
| `session-startup` (the startup sequence) | an ask for the startup ("GA", "startup", "catch me up") or a question about what to work on ("what's in the queue", "let's do something") — never a message that names an issue and approves it (LANES-78) | pull first; identify the operator and machine from the config; run `preflight.md`; close verified issues on the certifying machine; build the exclusion set of in-flight claims; render the Brief with `lanes_brief.py` (`critical:` first, always) and end the turn on it; in the next turn ask the session mode — Critical / Deep Dive / Housekeeping / Ops, one menu for every operator — and the project, in one dialog, unless the trigger or the reply already names them (`GA housekeeping`, `GA ui`, a reply of `ops`), and offer 2–3 proposals for them; **stop** |
| `worktree-increment` | "do CORE-7", "run the lane", "go" or "record and start" on an issue the thread already named — with or without a startup before it | claim the whole lane up front (`WORKTREE PENDING` / `RESERVED`), one worktree per issue worked sequentially, rebase-then-verify against the baseline, hold for the operator with a written debrief (verdict, numbered verification steps, what is uncommitted — a message, before any harness end-of-turn box), close the doc loop, push the branch freely, land only with the OK, on the lane's own green (a rebase re-runs tests only after a hand-resolved logic conflict) |
| `session-closeout` (the shutdown sequence) | "let's wrap", "shutdown", "close out" | sweep every worktree, commit shared text, reconcile the backlog and release this session's unreached claims, run `pre-land.md`, the test gate, rebase, confirm the landing by lane |

Each `SKILL.md` is protocol only; the project-specific steps live in the repo's
`.claude/lanes/{preflight,lane-setup,pre-land}.md`, and the rules' history lives in
`skills/<name>/references/incidents.md`. `tests/test_skills.py` fails if a skill names
the project the protocol was extracted from.

## The backlog scripts

Stdlib-only, run from anywhere inside the repo (or with `--root <repo>`):

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_index.py              # (re)write the main clone's INDEX.md + index.html (keep both gitignored)
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_index.py --check      # exit 1 on any integrity problem
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_index.py --report     # aged view for this machine's operator (--who <short>|both)
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_index.py --serve      # view_mode = "serve": the HTML view on backlog.view_port, re-parsed per request
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_index.py --backfill [--dry-run] [--commit | --push]
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_new.py CORE "a title" --type=bug --reported-by=<short> [--context "<why>"] [--push | --in-lane]
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_split.py CORE-12 "a piece" "another" --reported-by=<short> [--dry-run | --push | --in-lane]
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" push_guard.py --ok-free [--push] [--add <paths> -m "<subject>"]
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" lanes_pull.py [--ff-only] [--dry-run]           # sync the main branch; reconciles a mirror-delivered tree
```

**A finding logged mid-lane is minted on the main branch, with `--push`** (LANES-63). An issue minted
in a lane worktree reaches origin only when the lane lands, and for that whole window its number is
free in every other checkout: two lanes each minted the same ID, and the loser's rebase left two files
with one number that the suite found forty minutes later. From a worktree, `backlog_new.py --push`
mints into the main clone and pushes that one file under the OK-free guard, so the ID is on origin the
moment it exists and the lane cites it; `--context` writes the Context section at mint time so the one
push carries a complete issue. A worktree mint without `--push` is refused; `--in-lane` is the
deliberate exception, and `--check` names both files of a duplicated ID. **The split has the same
shape** (LANES-76): from a lane, `backlog_split.py --push` mints the children — and the epic wrapped
over a claimed parent — into the main clone and pushes them, while the claimed parent's own `epic:`
line is written to the lane's copy and rides in the lane's resolving commit; a worktree split without
`--push` is refused, `--in-lane` excepted.

Every text file the scripts write into the target repo — a minted stub, a claim marker, the backfill
close, the views — is LF on every platform, through `lanes_config.write_lf` (LANES-45: on Windows,
`write_text` without `newline=` wrote CRLF and git warned on the close commit); `tests/test_line_endings.py`
refuses a bare text write.

`lanes_pull.py` is the pull every skill runs on the main branch (LANES-38). A directory that is both
git-tracked and mirrored by a file-sync client receives a landing's bytes before the next pull, so the
other machines see modified and untracked files identical to origin and `git pull --rebase` refuses on
them. The script compares each dirty path to `origin/<main>` by blob hash: identical ones are reconciled
without a write (the branch ref moves and only the index resets, so the mirror sees no change), a new
local file origin lacks stays untracked, and only a path that genuinely differs refuses, by name. Local
commits are rebased in a throwaway worktree first (`--ff-only` refuses them instead); `ORIG_HEAD` is set
as a pull would. Exit 0 synced or up to date · 1 refused, nothing moved.

**The view is a bookmark, not a server** (LANES-11). `index.html` always lives in the main clone and
renders the main clone's files, whichever checkout runs the script, so `file://<main clone>/<backlog.dir>/index.html`
is the one path to bookmark. Every lanes script that writes the backlog regenerates it (`backlog_new.py`,
`lanes_claim.py`, `push_guard.py --add`, the backfill, `--check`), and `view_hooks.py`, installed by
`session-startup` beside the commit guard, regenerates it after any pull, rebase or branch switch in the
main clone. The hooks chain after another tool's (git-lfs writes `post-checkout` and `post-merge`). The
page's header names the commit it was rendered from and when, and says when the clone is behind origin.
An automatic refresh writes only where both views are gitignored. `backlog.view_mode = "serve"` restores
the INFRA-43 shape and turns the hooks off.

`backlog_new.py` numbers from the local tree and every ref, after a bounded `git fetch origin`, so an issue
another machine pushed since this clone's last fetch is not handed out again (LANES-4). A failed fetch
warns and numbers from what is here; `--no-fetch` skips it.

`push_guard.py` is the one rule for a push to the main branch that needs no operator OK
(LANES-5). `--ok-free`: every path ahead of `origin/<main>` is under `git.ok_free_paths`
(default: the backlog dir alone), `--check` is green, and no commit edits a claim marker
another machine wrote. `--claim`: every path is main-direct (the claim push's rule). The
backfill close, `backlog_new.py --push`, a staleness fix, the ACTIVE flip and a released claim
(`lanes_claim.py --release`, LANES-81) all go through it; `--add` commits exactly the named paths
first. Exit 0 passed (and pushed) · 1 refused, nothing pushed · 2 passed, push failed.

One for the start of a lane, run in the main clone on the operator's directive (also
`/lanes:claim`):

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" lanes_claim.py CORE-64 UI-40 --name "Export to PDF" --files "api/x.py, tests/test_x.py"
```

A new lane needs `--name`, a few words on what it is about, which every view shows after its IDs
(LANES-80); the claiming session writes it from the directive, and a claim without one is refused.
Every ID or none: each must have a file on the main branch and be unclaimed. The first gets
`WORKTREE PENDING`, the rest `RESERVED, NOT STARTED` behind it, in one commit that is checked
and pushed (`--behind <ID>` extends a lane at its end, `--next-in <ID>` at its front as the next
to work, re-queuing the old next behind it and moving in an issue this machine claimed into a
lane of its own by mistake; `--dry-run` prints the markers). A marker names its
owner as `<Short>'s session on <machine id>@<host>`. `--resume <ID>` moves the operator's own
ACTIVE lane to a second machine: it makes the worktree from the pushed branch, re-stamps the
marker to this machine and pushes it. Another person's lane is refused (LANES-7).
`--release <ID> … [--reason "<why>"]` undoes this machine's own claim in one backlog-only push
(LANES-81): each issue goes back to the status its marker recorded as prior, loses its `lane:`
and `lane_name:` lines, and keeps one line saying why, and anything queued behind it is
re-queued. `session-closeout` releases the reservations a session never reached this way, and a
lane releases a claim that was itself the mistake (an issue too big for one landing) before
`backlog_split.py` makes it the epic. A worktree or branch the claim named is never touched.

And one for the end of a lane, run from its worktree after the operator's landing OK:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" lanes_land.py   # land, verify it landed, THEN remove the worktree + branch and close the issue
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" lanes_land.py --path <worktree>   # the same from the main clone — on Windows the only form that can finish (LANES-44)
```

It never cleans up after a landing it cannot read back from the remote: exit 1 means nothing
was pushed, removed or deleted. Once landed it runs `backlog_index.py --backfill --push --isolated`,
so the lane's `verified` issue closes on landing rather than at the next startup. `--isolated`
closes and pushes from a throwaway worktree at a freshly fetched `origin/<main>`, so another
session's unpushed claim in the shared main clone cannot block it, and the main clone itself is
never touched (`--no-close` skips the close; `--keep`, `--dry-run`, `--onto <branch>`).
A landing that moves `plugin_version` to a version whose `lanes--v<version>` tag is not on the
plugin's remote is refused, after waiting up to 90 seconds for the release CI to mint it: a
consumer CI that checks out the pinned release fails on every push until the tag exists (LANES-33).

One file per issue at `<backlog.dir>/<PROJECT>/<ID>-<slug>.md`, flat YAML frontmatter (`id`,
`project`, `type`, `status`, `priority`, `blocked_on`, `assignee`, `reported_by`, `opened`,
`closed`, `commit`, `resolution`, `links`, optional `epic`, optional `due` — the `YYYY-MM-DD` the issue
stops being movable, written by `backlog_new.py --due` or by hand — and `lane` while claimed) and four H2 sections: Context,
Acceptance criteria, Current status, Resolution. Acceptance criteria is a table, `AC | Test case
description | Owner | Test ID`: one concise test case per row, its owner, and the automated test
that proves it, blank for a manual case (LANES-60). Issues minted before 0.4.56 have three
sections; a lane that works one adds the table. `--check` is the integrity gate: duplicate or misnamed IDs,
out-of-vocabulary values, a `due:` that is not a calendar date, a decision entry that is unreadable, still open on a verified or closed issue, or deferred to an issue that does not carry it (LANES-88, below), a `status: in-progress` without its body claim marker (or the
reverse) or with one the view cannot read (LANES-37), a `commit:` hash that is not an ancestor of HEAD (the rebase signature), a `verified`
issue whose Resolution does not cite a commit subject on HEAD, a `verified` issue whose change
reached outside `docs_lane_prefixes` without a `Docs:` line, an issue missing a line `backlog.required_lines`
requires (or carrying it empty, or `none` with no reason), a `verified` issue whose Acceptance criteria
table `[backlog.acceptance_criteria]` requires is missing, still the stub, or has a row with no test case or
with neither a Test ID nor an Owner (LANES-61), a dangling `epic:` parent, an epic with `status: in-progress`, a
`resolution:` that disagrees with the status, and a lane problem: a `lane:` on an open, blocked
or paused issue (a release deletes it), a `lane_name:` with no `lane:`, a value that is not `<ID>@<YYYY-MM-DD>`, or two
ACTIVE/PENDING issues in one lane. The views and `--report` open with **Due** — every dated live or verified issue in
calendar order with its countdown (`in 15d`, `today`, `3d OVERDUE`); an overdue issue is a finding
there, never a failed check. The HTML view shows the first 5 and every overdue one, the rest behind
a "Show N more" button (LANES-56) — then **In progress**, one group per
lane, labelled by its issues and its name: '/' joins issues of one project (`LANES-20/21/9`) and ', '
separates projects, grouped in order of first appearance (`DOC-100/103, PROD-19`), and the lane's
`lane_name:` follows a dash (`DOC-100/103, PROD-19 — Pricing page`, LANES-80; a lane claimed before the
field existed shows its issues alone). The HTML view packs the
lane cards into as many columns as fit, each next card into the column that ends highest, so a short card
leaves no gap under it (LANES-79); without scripts it is the plain grid, in the same order. The worktree and branch names stay in the ⏳
marker, where the doctor reads them. Its landed issues are shown beside the live ones until the
last one lands and the lane disappears. `lanes_claim.py` writes the `lane:` and `lane_name:` fields, which stay on an
issue after it lands; a claim made before it existed is grouped from its ⏳ marker under the same key. `--report` then
ranks the projects in a **Projects** block: those with an issue opened, claimed or closed in the last three days
first, then the most open. The startup sequence offers its top three in the project question (LANES-64). `--backfill` closes verified issues by the exact
commit subject their Resolution cites, and only on a machine whose operator row certifies (solo
mode: every machine). The close is deterministic, so several certifying machines may run it at once; `--push`
fetches first, pushes a backlog-only result, and converges on a rejected push by rebasing.

**An epic is never claimed; it reads in progress.** `lanes_claim.py` refuses an epic, and `--check` fails one
marked `in-progress`. Instead, every view derives it: a live epic with a claimed child (or grandchild, through
a nested epic) shows `in-progress` with the lanes doing the work (`▶ lane LANES-1/25/31/27`) in its row and its
roll-up line. Each lane names the epics its issues sit under, and the doctor's claim line names the claim's epic.
Nothing is written to the epic's file, so the state cannot go stale when the lane lands.

## The backlog editor

The view above is read-only. `backlog_edit.py` serves the same issues as an editable table on
`http://127.0.0.1:8097/`, and `backlog_import.py` brings an existing backlog in from another
tool. Both are stdlib-only and use the plugin's own reader, numbering and `--check`, so what
they write is what `backlog_new.py` would have written.

### 1. Set up lanes and your projects

Run `/lanes:init` in the repository, then set `backlog.projects` in `.claude/lanes/config.toml`
to the ID prefixes you want (`["APP", "WEB", "OPS"]`). Every imported or edited issue belongs to
one of them. `backlog.types` and `backlog.priorities` are the other lists values are checked
against.

### 2. Import your existing backlog

Export it as CSV (Jira, Linear, GitHub Projects, Asana, Notion and spreadsheets all
can) or keep it as a Markdown checklist, and preview the import first. It previews by default
and writes nothing:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_import.py ~/Downloads/export.csv --project APP
```

The preview lists every issue it would mint, every value it had to map (`P1` -> `high`,
`Won't Fix` -> closed `wont-do`, `Task` -> `story`) and every row it cannot place. A row with an
unknown project, status, type or priority stops the whole import until you fix it in the file or
add the value to the config. When the preview looks right, mint them:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_import.py ~/Downloads/export.csv --project APP --write
```

- **CSV.** One row per issue under a header row. Columns are matched by name, case-insensitively,
  with the usual aliases: `title` (`summary`, `name`), `context` (`description`, `body`),
  `project`, `type`, `priority`, `status` (`state`), `assignee` (`owner`), `due` (`YYYY-MM-DD`)
  and `blocked_on` (`blocked by`). Only a title is required, and `--project` fills in a missing
  project.
- **Markdown.** Each top-level list item is an issue (`- [x]` imports as closed, done). Lines
  indented under it become its Context, and a heading that names a project (`## WEB`) sets the
  project for the items below it.
- **What it never imports:** `in-progress` and `verified`. In lanes those are a lane's claim and
  a landing, so an in-progress row becomes `open` and a verified one `closed`. An assignee who
  is not one of your operators gets the default assignee, and the old name goes into the
  Context.

Each issue takes the next free number in its project, past every ID git has seen. The import runs
`--check` over what it wrote and removes all of it if the check fails. It commits nothing:
review with `git status`, then commit the backlog folder.

### 3. Run the editor

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_edit.py                # http://127.0.0.1:8097/
sh "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.sh" backlog_edit.py --port 9000
```

Run it from anywhere inside the repository, or pass `--root <repo>`, and leave it running while
you use the page. Outside Claude Code, `${CLAUDE_PLUGIN_ROOT}` is not set: use the installed
plugin's folder (`~/.claude/plugins/cache/<marketplace>/lanes/<version>`), or a clone of this
repository, `python3 <clone>/scripts/backlog_edit.py --root <repo>`.

- **Edit in place.** Each cell is a dropdown or a text field: title, type, priority, status,
  resolution, assignee, due date and blocked-on (which suggests open issues as you type). The
  arrow beside an ID opens the issue's Context. A change rewrites only the lines it touches and
  runs `--check`. If the check fails, the file is put back and the page says why.
- **New issues and moves.** **+ New issue** mints with the plugin's numbering. Changing a row's
  project moves the issue: it takes the next free number there and every mention of the old ID
  in the backlog is rewritten.
- **Work done by hand.** Setting `in-progress` on a task you are doing yourself writes a
  `WORKTREE PENDING` claim marker tagged `by hand in the backlog editor`. Sessions route around
  it and never call it stale, and setting any other status removes it again.
- **What it will not do.** It does not edit a lane's `in-progress` issue (another session's
  claim) or a `verified` one, and it never sets `verified`. It commits nothing: review with
  `git diff`, then commit the backlog folder.
- **It follows other writers.** Every 2 seconds, while the tab is in front, the page picks up
  changes Claude, another session or a hand edit made, without re-sorting the rows you are
  looking at.

It always edits the main clone's backlog, even when started from a worktree, because that is
the copy backlog changes are committed from.

## Configuration

`.claude/lanes/config.toml`, **tracked in git** so every operator and machine reads the same
file. Every key is optional. The defaults are solo mode. `templates/config.toml` is the
annotated reference; the short version:

| Key | Default | Meaning |
| :-- | :-- | :-- |
| `plugin_version` | — | the version this repo expects; `/lanes:doctor` warns on drift and on a version with no release tag |
| `backlog.dir` | `docs/backlog` | one file per issue, `<PROJECT>/<ID>-<slug>.md` |
| `backlog.projects` | `["CORE","INFRA","DOC"]` | issue ID prefixes (`INFRA-12`); `[A-Z][A-Z0-9]*` |
| `backlog.types` | story, bug, spike, qa, decision, chore, epic | must include `epic` |
| `backlog.priorities` | critical, high, normal, low | |
| `backlog.docs_lane_prefixes` | = `git.main_direct_paths` | paths whose change can make a doc stale; the `Docs:`-line gate reads it |
| `backlog.claim_marker_exempt` | `[]` | issue IDs whose body legitimately quotes a claim marker |
| `backlog.resolution_required_from` | always | issues closed before this date need no `resolution:` |
| `[[backlog.required_lines]]` | none | a Resolution line the project requires (`label`, optional `projects` / `types`, required `since`): every verified issue in scope from `since` on, and every one closed `done` on or after it, carries `<label>: <value>` or `<label>: none — <reason>`; `--check` fails without it and the backfill will not close it. `Docs:` is built in and not configurable |
| `[backlog.acceptance_criteria]` | none | the LANES-60 table is enforced (LANES-61): every `verified` issue in scope (optional `projects` / `types`) opened on or after the required `since` carries a filled Acceptance criteria table — one test case per row, a Test ID on each automated row, an Owner on each manual one; `--check` fails without it and the backfill will not close it. Only `verified` is bound: a closed issue passed the gate when it landed, and an epic never passes through `verified`. `since` is read against `opened`, so set it to the first day every minted issue carried the table |
| `backlog.view_mode` | `"file"` | `"file"`: a `file://` view to bookmark, regenerated by every backlog write and every pull; `"serve"`: `--serve` re-parses per request |
| `backlog.view_port` | `8099` | the served backlog view (`view_mode = "serve"`) |
| `git.main_branch` | `main` | |
| `git.land_requires_ok` | `true` | the operator-OK gate is on landing, never on a branch push |
| `git.main_direct_paths` | `["docs/", ".claude/lanes/", "*.md"]` | may reach the main branch with no branch and no suite run; the hook's carve-out |
| `git.ok_free_paths` | `[<backlog.dir>/]` | may reach the main branch with no operator OK (`push_guard.py --ok-free`); deliberately narrower than `main_direct_paths` — `[]` makes every main-branch push wait for the OK |
| `git.permanent_branches` | `[]` | branches the Brief never reports as unlanded, as fnmatch patterns: a reference implementation, a project's own bot branches (LANES-67) |
| `tests.command` | `pytest -q` | |
| `tests.required_before_land` | `true` | |
| `tests.rebase_rerun_command` | — | prints the test args for the re-run after a rebase that needed a hand-resolved logic conflict (a clean rebase re-runs nothing); absent = full suite |
| `worktrees.port_command` | — | prints this lane's localhost port; a harness preview tool's launch file (`.claude/launch.json`) is read from the main clone and shared by every lane, so a lane edits only its own entry, pinned to this port (`worktree-increment` step 6.3, LANES-72) |
| `[[operators]]` | `[]` (solo) | one row per `(git user.name, platform)` — a machine, not a person: `id`, `short`, `certifies`, `may_edit_code`. `id` and the pair are unique; one person on two machines is two rows sharing a `short`. `retired = true` (+ optional `retired_on`) keeps a departed operator's row as history: it grants nothing, never matches a machine, is not offered by `backlog_new.py`, and is valid on closed issues only (and as `reported_by` anywhere) |
| `lanes.code`, `lanes.code_owner` | — | which paths only the owning operator edits; meaningless in solo mode |

**Not configurable, on purpose:** the status vocabulary (`in-progress`, `open`, `blocked`,
`paused`, `verified`, `closed`), the resolution vocabulary (`done`, `duplicate`, `superseded`,
`wont-do`) and the 15-minute claim-age floor. The integrity gate reads them by name; a rename
would break it silently.

### Solo mode

An empty `operators` list means *whoever is here certifies and edits everything*. Every
two-operator rule in the protocol degrades to a no-op, never an error. Fill in `[[operators]]`
only when a second person or machine works the repo; an unknown `(user.name, platform)` pair
in a multi-operator repo resolves to *no permissions*. The doctor's `machine` check says what
settles it (LANES-71): when a row already carries this git user name on another platform, the
row to correct (a guessed platform) or to add (the person's second machine), with that person's
short and permissions; otherwise the one question to ask, which operator this is, from the
active shorts, or someone new. The startup's Brief carries it as `CRITICAL`. A retired row is
never offered.

When someone leaves, mark their row `retired = true` rather than deleting it. Removing it would fail
`--check` on every closed issue that names them. A retired row grants nothing and never matches the
running machine. Its `short` stays valid on closed and verified issues and as `reported_by` (who raised
an issue doesn't change when they leave), but is not offered for new issues. A live issue still
assigned to it fails `--check`, so a departure can't leave live work assigned to someone who is gone.
The doctor's `config` line counts retired rows. With only retired rows left, the repo is in solo mode.

### Extension points

Three files beside the config, each run by one protocol skill when present:

| File | Runs in | After |
| :-- | :-- | :-- |
| `preflight.md` | the startup sequence | the pull, before the queue is read |
| `lane-setup.md` | the worktree flow | `git worktree add` returns |
| `pre-land.md` | the shutdown sequence | before the landing OK is requested |

Everything true of one project only goes there, and is deleted from the skills rather than
duplicated.

**Status lines** (LANES-66). A `preflight.md` step that reports into the Brief gives each
result as a status line:

```
<LEVEL> <name>: <detail>          LEVEL is OK, CUE or CRITICAL; the name has no colon
```

`OK` means nothing to read. `CUE` is worth a glance and is never a finding. `CRITICAL` also
goes on the `critical:` line, whatever mode the operator picks. The startup sequence passes
every status line, the protocol's own included, to `lanes_brief.py`, which folds them through
`status_lines.py`: every `OK` check becomes one count on the `Health` bullet, and a line in
another spelling is shown in full, so an unmarked check is never folded out of sight.

**Decision points** (LANES-88). A decision that is the operator's to make is an entry on the
issue that owns the question, never a new issue and never a sentence in a debrief. It lives in a
`## Decisions` section, one `### D<n> — <the question>` heading each, with a `Status:` line the
scripts read (`open`, `ruled (<operator>, <date>) — <the ruling>`, or `deferred to <ID>
(<operator>, <date>)`), a `Raised: <date>` line, and the case, options and recommendation as
prose. Deferring moves the entry: the issue it names carries its own entry with `From: <ID>
<key>`. `--check` fails an entry it cannot read, one ruled or deferred by anyone but an operator,
a deferral whose target does not carry the entry, and any entry still `open` on a verified or
closed issue. That last rule is the gate: `lanes_land.py` runs the check over the lane's tree, so
a lane does not land past an open decision, and the backfill leaves such an issue verified.
`--report` opens with a `DECISIONS` block and the Brief carries the same list at every startup.
`worktree-increment` writes the entry when the question appears, opens the hold's debrief with
the open ones posed in full, and does not stage verification until each is ruled or deferred.
An existing `## Decisions` section with `### D<n>` headings in another shape fails the check
until its entries carry a `Status:` line.

**The Brief** (LANES-67) is rendered by `lanes_brief.py`, never written by hand, as Markdown
bullets in one fixed order (LANES-73: never a code block — the chat pane wrapped one into a
wall of monospace): `Critical` (always: the `CRITICAL` lines, then the session's `--critical`
items), the `CUE` and unmarked lines, `Due this week` (overdue or within seven days),
`Decisions waiting on you` (every open decision entry, oldest first, with its age), `Lanes`
(every lane in flight), the session's `--note` lines, `Branches` (unlanded branches no claim
names, minus `git.permanent_branches`), `Landed` (issues cited since the pull), `Health` (counts
only), and the backlog stat under them. A bullet joins at most three items; past that they nest
one per line. Every ID carries its title, cut at a word boundary, and the same state prints the
same text.
Each run saves what it reported in the clone's git directory (`.git/lanes/last-brief.json`:
per machine, shared by every worktree and session, never tracked), and the next run says only
what changed (LANES-68): a `since <HH:MM>:` line with what landed, opened, closed and which
lanes started or ended, an unchanged `CUE` folded into `health:`, a check whose level moved
shown once, and `lanes:` reduced to `N in flight, unchanged`. `critical:`, `due:`, `decisions:` and the
session's notes are always in full; `--full` renders everything. Its stdout is the reply
itself (LANES-70): the `**Brief**` header line (machine, time, tip), the bullets, then
`**Sortable backlog** — <link>`, then a `**Next**` line posing the mode question in words. The
session pastes it as the last thing in its turn and asks the mode dialog in the next turn, only
when the reply has not answered (LANES-75: in the desktop app a dialog hides the text pasted
above it in the same turn, so the operator chose blind with the Brief in the reply). A tool result never
reaches the operator, and the session had been reading "ran the script" as "showed the Brief".

## Layout

```
lanes/
├── .claude-plugin/     plugin.json, marketplace.json
├── hooks/hooks.json    the position guard (PreToolUse on the edit tools)
├── commands/           init.md, doctor.md, claim.md, new.md, split.md
├── skills/             session-startup, worktree-increment, session-closeout (+ references/incidents.md)
├── scripts/            lanes_config.py (loader), lanes_init.py, lanes_doctor.py, backlog_index.py, backlog_new.py, backlog_split.py, backlog_edit.py, backlog_import.py, lanes_claim.py, lanes_land.py, lanes_pull.py, push_guard.py, guard_position.py, guard_commit.py, view_hooks.py, release_tag.py, status_lines.py, lanes_brief.py, _console.py
├── templates/          config.toml + the three extension-point stubs + backlog-README.md
├── tests/              pytest, builds throwaway repos
├── CHANGELOG.md · LICENSE · README.md
```

## Roadmap

1. ~~Backlog scripts~~ — shipped in 0.2.0.
2. ~~The three protocol skills~~ — shipped in 0.3.0.
3. ~~The position-guard hook~~ — shipped in 0.4.0.
4. ~~First consumer cut over~~ (0.4.0), then a **second adopter** on a solo-mode config. One
   consumer is a fork with extra steps.
5. ~~`marketplace.json`~~ (0.4.0); ~~`claude plugin validate --strict` in CI~~ (0.4.3).

## Development

```bash
python3 -m pytest -q tests/
claude plugin validate --strict .
claude plugin validate --strict .claude-plugin/plugin.json
claude plugin validate --strict .claude-plugin/marketplace.json
```

CI (`.github/workflows/ci.yml`) runs exactly these on every push. All three are named because which
target descends into `skills/` and `commands/` has differed between machines on the same CLI version.

The validator's strictness also differs by Claude Code version: a frontmatter the local CLI accepts
can fail on CI's newer one and, in its words, load the skill "with empty metadata" at runtime.
`tests/test_frontmatter_yaml.py` reads every skill's and command's frontmatter with a strict
flat-YAML reader of its own, so that failure is red in the local suite too (LANES-74). Quote a
`description` that carries a `: ` or a ` #`.

### Releasing

A release is a commit that bumps `version` in `.claude-plugin/plugin.json` and adds its
`CHANGELOG.md` section, pushed to `next` (or `main`). **Every release has a tag**,
`lanes--v<version>` (the name `claude plugin tag` mints), annotated with the release commit's
subject. A consumer pins a version, and its CI may check the plugin out at that tag.
`.github/workflows/release-tag.yml` mints it on every push to `main` or `next` (a version
already tagged is left alone), and a release can tag itself first:

```bash
python3 scripts/release_tag.py --ensure --push    # tag HEAD's version unless it is already tagged
python3 scripts/release_tag.py --check 0.4.32      # is that version's tag on the plugin's remote?
```

The consumer side is guarded too. `lanes_land.py` refuses to land a pin to an untagged version,
and `/lanes:doctor` warns on one. It also runs `backlog_index.py --check` over the lane's tree
before it pushes anything and refuses the landing on red (LANES-62), the same gate `push_guard.py`
and `lanes_claim.py` apply before their pushes — a consumer that took its backlog check off the
push trigger (a job billed a whole minute per push) keeps the gate at every landing. `LANES_RELEASE_REMOTE` points both lookups at another remote,
and set but empty it turns them off (offline). Releases 0.4.10 to 0.4.30 went out untagged and
turned a consumer's CI red for about 250 pushes before anyone noticed (LANES-33).

## Privacy

lanes runs on your machine, inside the repository it is installed in. It has no service, no
account and no telemetry, and it keeps nothing outside that repository. Below is everything it
reads, what it writes about you, every network call it makes, which of its pushes wait for you,
and what it installs into git.

**What it reads.** `git config user.name` and the platform, to pick your row in
`.claude/lanes/config.toml`, and the machine's hostname (its first label, from
`socket.gethostname()`), which a claim records so a session can tell your machines apart. The
edit hook reads `CLAUDE_PROJECT_DIR` to know which project it is guarding. Two commands read
Claude Code's plugin registry
(`~/.claude/plugins`, or `$CLAUDE_CONFIG_DIR/plugins`): `/lanes:doctor`, to compare the installed
version with your pin, and `/lanes:init`, to find the marketplace lanes was installed from and copy
that marketplace's source into `.claude/settings.json`. Neither sends what it reads anywhere.

**What it writes about you.** Your operator short from that config, as `assignee` and
`reported_by` in the issue files it creates, and in every claim marker your short, the machine's
`id` from the config and its hostname (`Ada's session on ada-mac@adas-laptop`). Both are backlog
files in your repository. They reach your `origin` only through the pushes listed below, the same
way as the rest of the backlog.

**Network calls.** Every one is a `git` command, run with your own git configuration and
credentials. There are two destinations:

- **Your repository's `origin`.** The scripts fetch from it: the pull (`lanes_pull.py`), issue
  numbering (`backlog_new.py`, `backlog_split.py`, and a new issue or a project move in
  `backlog_edit.py`, an import in `backlog_import.py`), the claim, the close (`backlog_index.py
  --backfill`) and the landing. They push to it: a claim or a backlog-only commit to the main
  branch (`lanes_claim.py`, `push_guard.py`), a lane's topic branch, and a landing
  (`lanes_land.py`, `<branch>:<main branch>`). After a landing it deletes the topic branch on
  `origin`, but only once that branch's tip is on the main branch.
- **The plugin's own public repository** (`repository` in `.claude-plugin/plugin.json`,
  `github.com/kylemullet/lanes`). `/lanes:doctor`, and `lanes_land.py` when a lane moves
  `plugin_version`, check with `git ls-remote` that the pinned version has a release tag there
  (the landing asks again for a short while if the tag is still being minted). That is an
  anonymous read and sends nothing about your project.
  `LANES_RELEASE_REMOTE` points it elsewhere; set but empty, it turns the lookup off.

**Which pushes wait for you.** A landing on the main branch waits for your explicit OK while
`git.land_requires_ok` is true, which is the default. The skills run the others without asking:

- **A claim**, pushed on the instruction that starts the work.
- **A topic-branch push**, which cannot move the main branch.
- **A backlog-only push.** `push_guard.py --ok-free` allows one only when every commit ahead of
  `origin` touches nothing outside `git.ok_free_paths` (default: the backlog directory), the
  backlog check passes, and no commit edits a claim another machine made.
  `git.ok_free_paths = []` sends these through the OK as well.

`scripts/release_tag.py --push` pushes a tag to the plugin's own repository. It is the
maintainer's release step, and no skill or command runs it.

**What it installs into git.** `/lanes:init` and `session-startup` write four hooks into the
repository's hooks directory (`.git/hooks`, shared by every worktree), so git runs plugin code on
commands you type outside Claude Code as well. Each hook is a short shell shim that calls
`scripts/lanes.sh` at the plugin's install path. If that path is gone (plugin updated or removed),
the shim checks nothing and never fails the git command; the commit guard prints a line saying so.
None of the four makes a network call.

- **`pre-commit`**, the commit guard (`guard_commit.py`). It refuses a commit made in the wrong
  checkout. It never overwrites a `pre-commit` hook it did not write, and it writes nothing when
  `core.hooksPath` moves the hooks elsewhere. `git.commit_guard = false` turns it off and removes the shim at the next
  install; `git commit --no-verify` skips it once.
- **`post-merge`, `post-rewrite` and `post-checkout`**, the view refresh (`view_hooks.py`). After a
  pull, rebase or branch switch it regenerates the gitignored backlog view. Its lines are appended
  after any other tool's (git-lfs writes two of these hooks) and never replace them.
  `backlog.view_mode = "serve"` turns them off and removes the blocks at the next install.

**Other effects on your disk.** `/lanes:init` adds lanes to the repository's
`.claude/settings.json`: an `extraKnownMarketplaces` entry and an `enabledPlugins` entry. Once
that file is committed, Claude Code prompts everyone who opens the repository to install lanes.
It never removes or changes another key, and it leaves the file alone when it already declares
lanes, sets lanes to `false`, or does not parse.

After a landing reads back from `origin`, `lanes_land.py` removes the lane's worktree and deletes
its local branch. The close and the pull work in temporary worktrees and directories that they
delete when they finish. `backlog_index.py --serve` serves the view on `127.0.0.1` only. It is
off by default and is used only when `backlog.view_mode = "serve"` is set.

`backlog_edit.py` runs only when you start it. It serves on `127.0.0.1` only, answers only
requests addressed to that host, and takes a write only with the token it printed into its own
page, so another website open in your browser cannot change your backlog through it. It writes
issue files in the backlog folder and regenerates the backlog view, like every script that writes
the backlog, and a hand claim it writes records the issue's assignee. `backlog_import.py` reads
the one file you name and does the same. Neither commits or pushes.

## License

Apache-2.0. Copyright 2026 Kyle Mulle.
