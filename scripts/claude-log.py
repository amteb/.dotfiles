#!/usr/bin/env python3
"""Log Claude Code conversations into an Obsidian vault.

Daily notes are summarised from ~/.claude/projects transcripts; weekly notes
from dailies, monthly from weeklies, quarterly from monthlies, yearly from
quarterlies. Summaries are produced by headless `claude -p`.

Day boundary: a day runs until you stop. Activity after midnight (before
06:00) continues the previous day while gaps stay under GAP hours. A day is
closed, and its daily written, once it is a past calendar date and the last
activity is at least GAP hours old. Rollups wait until every day they cover
is written. `run` is meant to be fired hourly by launchd.

Usage:
  claude-log.py daily [YYYY-MM-DD|today|yesterday]
  claude-log.py weekly|monthly|quarterly|yearly [KEY]   (default: previous period)
  claude-log.py run        catch up on everything missing (hourly, used by launchd)
  claude-log.py install    write and load the launchd agent
  claude-log.py uninstall
Options: --force (overwrite existing note), --dry-run (print digest, no LLM call)

Env: CLAUDE_LOG_VAULT, CLAUDE_LOG_MODEL (sonnet), CLAUDE_LOG_PROJECTS,
     CLAUDE_LOG_GAP_HOURS (3), CLAUDE_LOG_SPILL_UNTIL (6)
"""
import json
import os
import re
import subprocess
import sys
import fcntl
import tempfile
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path

HOME = Path.home()
PROJECTS = Path(os.environ.get("CLAUDE_LOG_PROJECTS", HOME / ".claude/projects"))
MODEL = os.environ.get("CLAUDE_LOG_MODEL", "sonnet")
STATE = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "claude-log"
WORKDIR = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "claude-log"
LABEL = "local.claude-log"
MARKER = "[claude-log]"  # lets the extractor ignore its own headless runs
DIGEST_BUDGET = 90_000
GAP = timedelta(hours=float(os.environ.get("CLAUDE_LOG_GAP_HOURS", 3)))
SPILL_UNTIL = int(os.environ.get("CLAUDE_LOG_SPILL_UNTIL", 6))
LOOKBACK_DAYS = 3  # older days: run `daily DATE` by hand

FOLDERS = {
    "daily": "Daily", "weekly": "Weekly", "monthly": "Monthly",
    "quarterly": "Quarterly", "yearly": "Yearly",
}

SYSTEM = (
    "You write terse personal engineering journal entries from the user's "
    "conversations with Claude Code. Output only markdown in English. No "
    "preamble, no compliments, no emoji, no em dashes. Be concrete: name "
    "files, commands, decisions and numbers. Never invent facts that are not "
    "in the input."
)
SECTION_SPEC = """Write exactly these sections, in order, as `##` headings:
## Bullets
Chronological or grouped-by-project bullets of what happened.
## Main arguments
The key positions, decisions and the reasoning or trade-offs behind them.
## Results
What was concretely produced or changed (files, commits, PRs, fixes). State failures and unfinished work plainly.
## Takeaways
Lessons, learned facts, open questions and next steps.
## Links
URLs, repos, PRs, docs and notable file paths mentioned, one bullet each with a few words of context. Write `None` if there are none."""


# ---------------------------------------------------------------- vault

def vault_path():
    if os.environ.get("CLAUDE_LOG_VAULT"):
        return Path(os.environ["CLAUDE_LOG_VAULT"])
    cfg = HOME / "Library/Application Support/obsidian/obsidian.json"
    vaults = list(json.loads(cfg.read_text())["vaults"].values())
    vaults.sort(key=lambda v: not v.get("open", False))
    return Path(vaults[0]["path"])


# ---------------------------------------------------------------- periods

def week_key(d):
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def month_key(d):
    return f"{d.year}-{d.month:02d}"


def quarter_key(d):
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def key_of(kind, d):
    return {"daily": d.isoformat, "weekly": lambda: week_key(d),
            "monthly": lambda: month_key(d), "quarterly": lambda: quarter_key(d),
            "yearly": lambda: str(d.year)}[kind]()


def span(kind, key):
    """Inclusive (start, end) dates of a period key."""
    if kind == "daily":
        d = date.fromisoformat(key)
        return d, d
    if kind == "weekly":
        y, w = key.split("-W")
        start = date.fromisocalendar(int(y), int(w), 1)
        return start, start + timedelta(days=6)
    if kind == "monthly":
        y, m = map(int, key.split("-"))
        start = date(y, m, 1)
        nxt = date(y + (m == 12), m % 12 + 1, 1)
        return start, nxt - timedelta(days=1)
    if kind == "quarterly":
        y, q = key.split("-Q")
        m = (int(q) - 1) * 3 + 1
        start = date(int(y), m, 1)
        nxt = date(int(y) + (m == 10), (m + 2) % 12 + 1, 1)
        return start, nxt - timedelta(days=1)
    return date(int(key), 1, 1), date(int(key), 12, 31)


def previous_key(kind, today):
    start, _ = span(kind, key_of(kind, today))
    return key_of(kind, start - timedelta(days=1))


def parent(kind, key):
    """(kind, key) of the note that summarises this one, or None."""
    nxt = {"daily": "weekly", "weekly": "monthly", "monthly": "quarterly",
           "quarterly": "yearly"}.get(kind)
    if not nxt:
        return None
    start, end = span(kind, key)
    anchor = start + (end - start) // 2  # weeks belong to the month of their midpoint
    return nxt, key_of(nxt, anchor)


def children(kind, key):
    """(kind, key) list of the notes a period is summarised from."""
    start, end = span(kind, key)
    if kind == "weekly":
        return [("daily", (start + timedelta(days=i)).isoformat()) for i in range(7)]
    sub = {"monthly": "weekly", "quarterly": "monthly", "yearly": "quarterly"}[kind]
    out = []
    for i in range((end - start).days + 15):
        k = key_of(sub, start - timedelta(days=7) + timedelta(days=i))
        if (sub, k) not in out and parent(sub, k) == (kind, key):
            out.append((sub, k))
    return out


# ---------------------------------------------------------------- transcripts

TAG_BLOCKS = re.compile(
    r"<(system-reminder|local-command-stdout|local-command-stderr|local-command-caveat|"
    r"command-message|command-args|ide_opened_file|ide_selection)>.*?</\1>", re.S)
CMD_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
URL = re.compile(r"https?://[^\s<>)\]\"'`]+")


def clean_user(text):
    text = TAG_BLOCKS.sub("", text)
    text = CMD_NAME.sub(lambda m: m.group(1), text).strip()
    if text.startswith("This session is being continued") or MARKER in text[:40]:
        return ""
    return text


def texts(content):
    if isinstance(content, str):
        return [content]
    return [b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"]


def local(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()


def load_events(first, last):
    """All main-thread user/assistant entries on local dates first..last, by time."""
    floor = datetime.combine(first, time.min).timestamp()
    events = []
    for f in PROJECTS.glob("*/*.jsonl"):
        try:
            if f.stat().st_mtime < floor:
                continue
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"timestamp"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            t = e.get("type")
            if t not in ("user", "assistant") or e.get("isSidechain") or e.get("isMeta"):
                continue
            ts = local(e["timestamp"])
            if not first <= ts.date() <= last:
                continue
            content = e.get("message", {}).get("content", "")
            ev = {"ts": ts, "sid": f.stem, "role": "user" if t == "user" else "claude",
                  "cwd": e.get("cwd", ""), "branch": e.get("gitBranch", ""),
                  "files": [], "commits": [], "body": ""}
            if t == "user":
                ev["body"] = clean_user("\n".join(texts(content)))
            else:
                ev["body"] = "\n".join(texts(content)).strip()
                for b in content if isinstance(content, list) else []:
                    if b.get("type") != "tool_use":
                        continue
                    inp = b.get("input", {})
                    if b["name"] in ("Edit", "Write", "NotebookEdit") and inp.get("file_path"):
                        ev["files"].append(inp["file_path"])
                    cmd = inp.get("command", "")
                    if b["name"] == "Bash" and re.search(r"git commit|gh pr create", cmd):
                        ev["commits"].append(cmd.splitlines()[0][:160])
            events.append(ev)
    events.sort(key=lambda e: e["ts"])
    return events


def assign_days(events):
    """Group events into logical days; early-morning activity continues the previous day."""
    days, prev, day = {}, None, None
    for e in events:
        d = e["ts"].date()
        if (prev and d == day + timedelta(days=1) and e["ts"] - prev["ts"] < GAP
                and e["ts"].hour < SPILL_UNTIL):
            d = day
        days.setdefault(d, []).append(e)
        prev, day = e, d
    return days


def day_closed(day, days, now):
    last = days[day][-1]["ts"]
    return day < now.date() and (now - last >= GAP or any(d > day for d in days))


def group_sessions(events):
    by = {}
    for e in events:
        s = by.setdefault(e["sid"], {"id": e["sid"], "msgs": [], "files": [], "commits": [],
                                     "cwds": Counter(), "branch": "", "first": e["ts"],
                                     "last": e["ts"], "urls": []})
        s["last"] = e["ts"]
        s["files"] += e["files"]
        s["commits"] += e["commits"]
        s["branch"] = e["branch"] or s["branch"]
        if e["cwd"]:
            s["cwds"][e["cwd"]] += 1
        if e["body"]:
            s["msgs"].append((e["role"], e["body"]))
            s["urls"] += URL.findall(e["body"])
    out = [s for s in by.values() if any(r == "user" for r, _ in s["msgs"])]
    return sorted(out, key=lambda s: s["first"])


def project_name(s):
    cwd = s["cwds"].most_common(1)[0][0] if s["cwds"] else ""
    p = Path(cwd)
    return "~" if p == HOME else (p.name or "unknown")


def clip(text, n):
    return text if len(text) <= n else text[: n * 2 // 3] + " [...] " + text[-n // 3:]


MAX_SESSIONS = 25


def digest(sessions):
    """Digest of the largest sessions; the rest are listed by project only."""
    size = lambda s: sum(len(b) for _, b in s["msgs"])
    keep = sorted(sorted(sessions, key=size, reverse=True)[:MAX_SESSIONS], key=lambda s: s["first"])
    rest = Counter(project_name(s) for s in sessions if s not in keep)
    cap = max(2000, DIGEST_BUDGET // max(1, len(keep)))
    parts = []
    for s in keep:
        head = (f"### Session {s['id'][:8]} | project: {project_name(s)} | "
                f"branch: {s['branch'] or '-'} | {s['first']:%H:%M}-{s['last']:%H:%M}")
        lines = [head]
        if s["files"]:
            names = sorted({Path(p).name for p in s["files"]})[:20]
            lines.append("files edited: " + ", ".join(names))
        for c in dict.fromkeys(s["commits"]):
            lines.append("command: " + c)
        per = max(300, cap // max(1, len(s["msgs"])))
        for role, body in s["msgs"]:
            lines.append(f"[{role}] {clip(body, per if role == 'claude' else per * 2)}")
        urls = list(dict.fromkeys(s["urls"]))[:15]
        if urls:
            lines.append("urls: " + " ".join(urls))
        parts.append("\n".join(lines))
    if rest:
        small = ", ".join(f"{n} in {p}" for p, n in rest.most_common())
        parts.append(f"### Other small sessions omitted from detail: {small}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- summarising

def summarise(prompt):
    WORKDIR.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        ["claude", "-p", "--no-session-persistence", "--model", MODEL, "--tools", "",
         "--setting-sources", "", "--system-prompt", SYSTEM],
        input=f"{MARKER}\n{prompt}", capture_output=True, text=True, cwd=WORKDIR, timeout=900)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(f"claude failed ({r.returncode}): {r.stderr.strip()[:300]}")
    out = r.stdout.strip()
    i = out.find("## Bullets")
    return out[i:] if i >= 0 else out


def write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".claude-log-")
    with os.fdopen(fd, "w") as fh:
        fh.write(body)
    os.replace(tmp, path)


def hand_note(vault, key):
    p = period_note(vault, "daily", key)
    return p.read_text() if p.exists() else ""


def build_daily(vault, day, events, force=False, dry=False):
    key = day.isoformat()
    if daily_done(vault, key) and not force:
        return False
    sessions = group_sessions(events)
    if not sessions:
        return False
    data = digest(sessions)
    if dry:
        print(data)
        return False
    body = summarise(f"{SECTION_SPEC}\n\nTranscript digest for {key}:\n\n{data}")

    def t(ts):
        return f"{ts:%H:%M}" if ts.date() == day else f"{ts:%a %H:%M}"
    table = ["| Session | Project | Time |", "|---|---|---|"]
    for s_ in sessions:
        table.append(f"| `{s_['id']}` | {project_name(s_)} | {t(s_['first'])}-{t(s_['last'])} |")
    projects = ", ".join(sorted({project_name(s_) for s_ in sessions}))
    high = bool(re.search(r"\A---\n(?:.*\n)*?high:\s*true\s*\n(?:.*\n)*?---", hand_note(vault, key)))
    flag = "**High night**\n\n" if high else ""
    meta = (f"Sessions: {len(sessions)} | Projects: {projects} | "
            f"{events[0]['ts']:%Y-%m-%d %H:%M} to {events[-1]['ts']:%Y-%m-%d %H:%M}")
    body = re.sub(r"^## ", "### ", body, flags=re.M)
    put_block(vault, "daily", key, f"{meta}\n\n{flag}{body}\n\n### Sessions\n"
              + "\n".join(table) + "\n\nResume with `claude --resume <session>`.", top=True)
    return True


PERIOD_DIR = {"daily": "10-journal/daily", "weekly": "10-journal/weekly", "monthly": "10-journal/monthly",
              "quarterly": "10-journal/quarterly", "yearly": "10-journal/yearly"}
BLOCK = re.compile(r"%% claude-log:start %%\n.*?%% claude-log:end %%\n?", re.S)


def period_note(vault, kind, key):
    """Antonio's own note for a period; quarterly and yearly notes have no year folder."""
    base = vault / PERIOD_DIR[kind]
    return base / key[:4] / f"{key}.md" if kind in ("daily", "weekly", "monthly") else base / f"{key}.md"


def claude_text(vault, kind, key):
    """Material a period is summarised from: the logger block in a period or daily note."""
    p = period_note(vault, kind, key)
    m = BLOCK.search(p.read_text()) if p.exists() else None
    if m:
        return m.group(0).split("\n", 1)[1].rsplit("%% claude-log:end %%", 1)[0].strip()
    return ""


def daily_done(vault, key):
    p = period_note(vault, "daily", key)
    return p.exists() and bool(BLOCK.search(p.read_text()))


def logged_days(vault):
    days = set()
    for f in (vault / "10-journal/daily").glob("????/????-??-??.md"):
        if BLOCK.search(f.read_text()):
            days.add(date.fromisoformat(f.stem))
    return days


CLAUDE_HEAD = re.compile(r"^(#{1,6})[ \t]+claude[ \t]*$", re.M | re.I)
DUET_HEAD = re.compile(r"^#{1,6}[ \t]+claude duet\b.*$", re.M | re.I)


def put_block(vault, kind, key, block, top=False):
    """Insert or replace the logger's marked block in the note of a period.

    top=True (daily notes): directly under the note's Claude heading; a new heading goes
    above any "Claude Duet" section. Otherwise: end of the '## Claude' section."""
    path = period_note(vault, kind, key)
    block = f"%% claude-log:start %%\n{block}\n%% claude-log:end %%\n"
    if not path.exists():
        up = parent(kind, key)
        made = key if kind == "daily" else date.today().isoformat()
        fm = ["---", f"type: {kind}", f"created: {made}"]
        if up:
            fm.append(f'up: "[[{up[1]}]]"')
        head = [f"# {key}", ""] if kind != "daily" else []
        write(path, "\n".join(fm + ["---"] + head + ["## Claude", "", block]))
        return
    text = path.read_text()
    if BLOCK.search(text):  # replace in place, whatever surrounds it
        text = BLOCK.sub(lambda _: block, text, count=1)
    elif top:
        heads = list(CLAUDE_HEAD.finditer(text))
        h = next((m for m in heads if m.group(1) == "##"), heads[0] if heads else None)
        if h:
            rest = text[h.end():].lstrip("\n")
            text = text[:h.end()] + "\n\n" + block + ("\n" + rest if rest.strip() else "")
        else:
            section = "## Claude\n\n" + block
            d = DUET_HEAD.search(text)
            text = (text[:d.start()] + section + "\n" + text[d.start():] if d
                    else text.rstrip("\n") + "\n\n" + section)
    elif (m := re.search(r"^## Claude[ \t]*\n", text, re.M)):
        rest = text[m.end():]
        nxt = re.search(r"^## ", rest, re.M)
        at = m.end() + (nxt.start() if nxt else len(rest))
        text = text[:at].rstrip("\n") + "\n\n" + block + ("\n" + text[at:] if nxt else "")
    else:
        text = text.rstrip("\n") + "\n\n## Claude\n\n" + block
    write(path, text)


def build_rollup(vault, kind, key, force, dry=False):
    path = period_note(vault, kind, key)
    if path.exists() and BLOCK.search(path.read_text()) and not force:
        return False
    found = []
    for ck, k in children(kind, key):
        t = claude_text(vault, ck, k)
        if t:
            found.append((ck, k, t))
    if not found:
        return False
    material = "\n\n".join(f"# {k}\n{t}" for _, k, t in found)
    if dry:
        print(material)
        return False
    start, end = span(kind, key)
    body = summarise(
        f"{SECTION_SPEC}\n\nSummarise the {kind} period {key} ({start} to {end}) from these "
        f"{found[0][0]} notes. Merge themes across notes instead of repeating them; keep "
        f"the most important links.\n\n{material}")
    body = re.sub(r"^## ", "### ", body, flags=re.M)
    sources = ", ".join(f"[[{k}]]" for ck, k, _ in found)
    put_block(vault, kind, key, f"{body}\n\nSources: {sources}")
    return True


def build_day(vault, day, force=False, dry=False):
    """Manual daily build: needs events from the neighbouring days to place spill-over."""
    evs = load_events(day - timedelta(days=1), min(day + timedelta(days=1), date.today()))
    return build_daily(vault, day, assign_days(evs).get(day, []), force, dry)


def run(vault, force=False):
    now = datetime.now().astimezone()
    today = now.date()
    failures, unfinished = 0, set()
    days = assign_days(load_events(today - timedelta(days=LOOKBACK_DAYS + 2), today))
    for day in sorted(days):
        if day < today - timedelta(days=LOOKBACK_DAYS):
            continue
        if daily_done(vault, day.isoformat()) and not force:
            continue
        if not day_closed(day, days, now):
            unfinished.add(day)
            continue
        try:
            if build_daily(vault, day, days[day], force):
                print(f"wrote daily {day}")
        except Exception as exc:  # keep going; retried on the next hourly run
            failures += 1
            unfinished.add(day)
            print(f"FAILED daily {day}: {exc}", file=sys.stderr)

    # Skip rollups reaching back before the first daily note: they would be partial forever.
    firsts = logged_days(vault)
    epoch = min(firsts, default=today)

    for kind, count in (("weekly", 8), ("monthly", 4), ("quarterly", 3), ("yearly", 2)):
        keys, k = [], previous_key(kind, today)
        for _ in range(count):
            keys.append(k)
            k = previous_key(kind, span(kind, k)[0])
        for key in reversed(keys):
            start, end = span(kind, key)
            lo, hi = start - timedelta(days=6), end + timedelta(days=6)
            if start < epoch or end >= today or any(lo <= d <= hi for d in unfinished):
                continue
            try:
                if build_rollup(vault, kind, key, force):
                    print(f"wrote {kind} {key}")
            except Exception as exc:
                failures += 1
                unfinished.update(start + timedelta(days=i) for i in range((end - start).days + 1))
                print(f"FAILED {kind} {key}: {exc}", file=sys.stderr)
    return failures


# ---------------------------------------------------------------- launchd

def plist():
    path = f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    STATE.mkdir(parents=True, exist_ok=True)
    log = STATE / "run.log"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array><string>{sys.executable}</string><string>{Path(__file__).resolve()}</string><string>run</string></array>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>{path}</string></dict>
<key>StartCalendarInterval</key><dict><key>Minute</key><integer>0</integer></dict>
<key>StandardOutPath</key><string>{log}</string>
<key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
"""


def install():
    target = HOME / f"Library/LaunchAgents/{LABEL}.plist"
    target.write_text(plist())
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(target)], check=True)
    print(f"installed {target}; log: {STATE / 'run.log'}")


def uninstall():
    target = HOME / f"Library/LaunchAgents/{LABEL}.plist"
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    target.unlink(missing_ok=True)


# ---------------------------------------------------------------- cli

def main(argv):
    flags = {a for a in argv if a.startswith("--")}
    args = [a for a in argv if not a.startswith("--")]
    if not args or args[0] not in (*FOLDERS, "run", "install", "uninstall"):
        print(__doc__)
        return 2
    cmd = args[0]
    if cmd == "install":
        return install() or 0
    if cmd == "uninstall":
        return uninstall() or 0
    vault = vault_path()
    if cmd == "run":
        STATE.mkdir(parents=True, exist_ok=True)
        lock = open(STATE / "lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # previous hourly run still summarising
        return 1 if run(vault, "--force" in flags) else 0
    today = date.today()
    arg = args[1] if len(args) > 1 else ("yesterday" if cmd == "daily" else previous_key(cmd, today))
    if cmd == "daily":
        arg = {"today": today, "yesterday": today - timedelta(days=1)}.get(arg, arg)
        arg = arg.isoformat() if isinstance(arg, date) else arg
        done = build_day(vault, date.fromisoformat(arg), "--force" in flags, "--dry-run" in flags)
    else:
        done = build_rollup(vault, cmd, arg, "--force" in flags, "--dry-run" in flags)
    print(f"{'wrote' if done else 'skipped'} {cmd} {arg}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
