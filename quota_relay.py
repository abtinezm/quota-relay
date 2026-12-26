#!/usr/bin/env python3
"""quota-relay: when Claude Code or Codex runs out of quota, the other one finishes the job.

Every task runs in its own Git worktree, on its own branch. Your checkout is never touched.
Works from a terminal, and from inside the Claude and ChatGPT desktop apps after `quota-relay install`.
Standard library only, Python 3.9+.
"""
import argparse
import glob
import hashlib
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

__version__ = "0.2.1"

OTHER = {"claude": "codex", "codex": "claude"}
# With one of these set, the CLIs can bill an API account instead of using the subscription.
API_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
            "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY")
QUOTA = re.compile(r"(usage|session|weekly|rate|opus|sonnet|5-hour)[ _]limit|hit your limit|limit reached|"
                   r"quota exceeded|out of credits|last status: 429", re.I)
RESET = re.compile(r"(?:resets(?: at)?|try again (?:at|in)) (.+?)\.?\s*$", re.I)
MOMENT = re.compile(r"^(\d+(?:\.\d+)?) ?(ms|s|secs?|seconds?)\b", re.I)
# Set by Git hooks and bare-repo setups. They would point our commits at the user's own checkout.
GIT_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX")
# Ignored by Git and cheap to rebuild. Any other ignored file an agent leaves is kept.
JUNK = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".venv", "venv", ".DS_Store"}
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP) if os.name == "posix" else ()
EXIT_FAILED, EXIT_USAGE, EXIT_NO_QUOTA = 1, 2, 75

RULES = ("Work only inside the current directory. Do not commit, push or switch branches: "
         "quota-relay commits your work when you finish. End with a short report: what changed, "
         "what you checked, what is left.")
HANDOFF = ("Another coding agent ({agent}) started this task and ran out of quota. Its unfinished "
           "work, if any, is already in this directory. Look at `git status` and `git diff` first, "
           "keep what is right and finish the task. Do not start over.")


# Desktop apps start their tools with a bare PATH, so look where the CLIs really live.
PLACES = {
    "claude": ["~/.local/bin/claude", "~/.claude/local/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude",
               "~/Library/Application Support/Claude/claude-code/*/claude.app/Contents/MacOS/claude"],
    "codex": ["~/.local/bin/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex",
              "/Applications/ChatGPT.app/Contents/Resources/codex", "/Applications/Codex.app/Contents/Resources/codex"],
}


def find(agent):
    """The path of an agent's CLI, or None."""
    found = shutil.which(agent)
    if found:
        return found
    for place in PLACES[agent]:
        hits = [h for h in glob.glob(os.path.expanduser(place)) if os.access(h, os.X_OK)]
        if hits:
            return max(hits, key=os.path.getmtime)
    return None


def cache_dir():
    path = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "quota-relay"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)  # mkdir(parents=True) would leave it readable by other accounts
    return path


class Problem(Exception):
    """Something the user has to fix. Printed without a traceback."""


class Result:
    def __init__(self, state, text="", reset="", notes=""):
        self.state = state  # done | quota | failed
        self.text = text
        self.reset = reset
        self.notes = notes


def reset_time(message):
    match = RESET.search(message.strip())
    return match.group(1) if match else ""


def blip(reset):
    """Seconds to wait when the limit lifts almost at once, else None."""
    match = MOMENT.match(reset)
    if not match:
        return None
    seconds = float(match.group(1)) / (1000 if match.group(2).lower() == "ms" else 1)
    return seconds if seconds <= 60 else None


def read_claude(events):
    """Judge a `claude --output-format stream-json` run from its events, never from its prose."""
    said, final = [], None
    for event in events:
        if event.get("type") == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    said.append(block["text"])
        elif event.get("type") == "result":
            final = event
    if final is None:
        return Result("failed", "Claude Code stopped without a result.", notes="\n".join(said[-3:]))
    text = str(final.get("result") or "")
    if not final.get("is_error"):
        return Result("done", text or (said[-1] if said else ""))
    notes = "\n".join(s for s in said if s != text).strip()[-2000:]
    if final.get("api_error_status") == 429 or QUOTA.search(text):
        return Result("quota", text, reset_time(text), notes)
    return Result("failed", text or str(final.get("subtype") or "unknown error"), notes=notes)


def read_codex(events):
    """Judge a `codex exec --json` run from its events, never from its prose."""
    said, error, state = [], "", None
    for event in events:
        kind = event.get("type")
        item = event.get("item") or {}
        if kind == "item.completed" and item.get("type") == "agent_message":
            said.append(item.get("text") or "")
        elif kind == "error":
            error = event.get("message") or error
        elif kind == "turn.failed":
            error, state = (event.get("error") or {}).get("message") or error, "failed"
        elif kind == "turn.completed":
            state = "done"
    if state == "done":
        return Result("done", said[-1] if said else "")
    notes = "\n".join(said[-3:])[-2000:]
    if QUOTA.search(error):
        return Result("quota", error, reset_time(error), notes)
    return Result("failed", error or "Codex stopped without a result.", notes=notes)


READ = {"claude": read_claude, "codex": read_codex}


def command(agent, args):
    """The exact command for one agent. The prompt goes through stdin, not through argv."""
    if agent == "claude":
        line = [find("claude") or "claude", "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", "acceptEdits",
                "--disallowedTools", "Bash(git push:*)", "Bash(git commit:*)"]
        if args.allow:
            line += ["--allowedTools"] + args.allow
        return line + (["--model", args.claude_model] if args.claude_model else [])
    line = [find("codex") or "codex", "exec", "--json", "--sandbox", "workspace-write"]
    return line + (["--model", args.codex_model] if args.codex_model else []) + ["-"]


def child_env(keep_api_keys):
    env = dict(os.environ)
    env.pop("CLAUDECODE", None)  # lets quota-relay be started from inside Claude Code
    env["QUOTA_RELAY"] = "1"  # our own hooks stay quiet inside a relay: no relay of a relay
    if not keep_api_keys:
        for name in API_VARS:
            env.pop(name, None)
    return env


def git(where, *line, check=True, env=None):
    done = subprocess.run(["git", "-C", str(where)] + list(line), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True, env=env)
    if check and done.returncode:
        raise Problem("git %s: %s" % (line[0], done.stderr.strip() or done.stdout.strip()))
    return done.stdout.strip()


class Screen:
    COLORS = {"claude": "38;5;209", "codex": "38;5;79", "quota": "1;38;5;221", "dim": "2", "bold": "1"}

    def __init__(self, color):
        self.color = color
        self.lock = threading.Lock()

    def paint(self, text, name):
        return "\033[%sm%s\033[0m" % (self.COLORS[name], text) if self.color else text

    def line(self, text=""):
        with self.lock:
            try:
                print(text, flush=True)
            except BrokenPipeError:  # `quota-relay ... | head`: the work goes on, unseen
                sys.stdout = open(os.devnull, "w")

    def event(self, agent, text, style=None):
        self.line("%s  %s  %s" % (self.paint(time.strftime("%H:%M:%S"), "dim"),
                                  self.paint("%-6s" % agent, agent),
                                  self.paint(text, style) if style else text))


class Task:
    def __init__(self, number, prompt, agent):
        self.number = number
        self.prompt = prompt
        self.agent = agent
        self.title = short(prompt)
        self.handoff = None  # (agent, notes) when the task comes from a live session
        self.result = None
        self.branch = self.path = None
        self.commit = ""
        self.files = 0
        self.kept = ""  # a worktree that still holds something the branch does not


def short(text, width=46):
    line = " ".join(text.split())
    return line if len(line) <= width else line[:width - 1].rstrip() + "…"


class Relay:
    def __init__(self, args, repo, tasks, screen):
        self.args, self.repo, self.tasks, self.screen = args, repo, tasks, screen
        self.id = "%s-%s" % (time.strftime("%m%d"), secrets.token_hex(3))
        self.home = cache_dir() / ("%s-%s" % (repo.name, self.id))
        self.base = None  # the commit agents start from; HEAD unless a live session is handed over
        self.brief = Path(args.brief).read_text(encoding="utf-8") if args.brief else ""
        self.out = {}  # agent -> when it comes back
        self.children = set()
        self.lock = threading.Lock()
        self.stopping = False

    # -- one agent, one attempt ------------------------------------------------------------

    def prompt(self, task, handoff):
        parts = [RULES]
        if self.brief:
            parts.append("Shared context:\n" + self.brief.strip())
        if handoff:
            agent, notes = handoff
            parts.append(HANDOFF.format(agent=agent))
            if notes:
                parts.append("Its last notes:\n" + notes)
        return "\n\n".join(parts + ["TASK: " + task.prompt])

    def attempt(self, task, agent, handoff):
        log = self.home / ("task%d-%s.jsonl" % (task.number, agent))
        with open(log, "w", encoding="utf-8") as out, \
                open(log.with_suffix(".err"), "w", encoding="utf-8") as err:
            with self.lock:
                if self.stopping:
                    return Result("failed", "Stopped.")
                child = subprocess.Popen(command(agent, self.args), cwd=str(task.path), stdin=subprocess.PIPE,
                                         stdout=out, stderr=err, env=child_env(self.args.keep_api_keys),
                                         start_new_session=True)
                self.children.add(child)
            try:
                child.communicate(self.prompt(task, handoff).encode("utf-8"), timeout=self.args.timeout * 60)
            except subprocess.TimeoutExpired:
                return Result("failed", "No result after %g minutes." % self.args.timeout)
            finally:
                stop(child)  # always: a dev server it left running must not write behind our back
                with self.lock:
                    self.children.discard(child)
        events = []
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        result = READ[agent](events)
        if result.state == "failed" and not events:
            tail = log.with_suffix(".err").read_text(encoding="utf-8", errors="replace").strip()
            result.text = tail[-400:] or "%s exited with code %s." % (agent, child.returncode)
        return result

    # -- one task, relayed if needed -------------------------------------------------------

    def run_task(self, task):
        handoff, agent, patient = task.handoff, task.agent, True
        if agent in self.out and OTHER[agent] not in self.out:
            agent = OTHER[agent]
        elif agent in self.out:
            task.result = Result("quota")  # both are known to be out: do not even try
            return
        while True:
            task.agent = agent
            verb = "takes over" if handoff else "starts"
            self.screen.event(agent, "%s: %s" % (verb, task.title), "bold" if handoff else None)
            result = task.result = self.attempt(task, agent, handoff)
            if result.state != "quota":
                break
            pause = blip(result.reset)
            if pause is not None and patient:
                patient = False
                self.screen.event(agent, "rate limited, tries again in %gs" % round(pause + 1))
                time.sleep(pause + 1)
                continue
            with self.lock:
                self.out[agent] = result.reset
                free = OTHER[agent] not in self.out
            self.screen.event(agent, "OUT OF QUOTA" + (", back %s" % result.reset if result.reset else ""), "quota")
            if not free:
                break
            handoff, agent = (agent, result.notes), OTHER[agent]
        if result.state == "done":
            self.save(task)
            self.screen.event(agent, "done: %s" % task.title)
        elif result.state == "failed":
            self.screen.event(agent, "failed: %s" % short(result.text, 120))

    def save(self, task):
        """Commit on the relay branch, then drop the worktree. The branch is what you review."""
        git(task.path, "add", "-A")
        if git(task.path, "diff", "--cached", "--name-only"):
            who = [] if git(task.path, "config", "user.email", check=False) else [
                "-c", "user.name=quota-relay", "-c", "user.email=quota-relay@localhost"]
            git(task.path, "-c", "commit.gpgsign=false", *who, "commit", "--no-verify", "-q", "-m",
                "%s\n\nDone by %s through quota-relay." % (task.title, task.agent))
        # Counted from the base commit, so work the agent committed itself is not lost.
        head = git(task.path, "rev-parse", "HEAD")
        if head != self.base:
            task.commit = head
            task.files = len(git(task.path, "diff", "--name-only", self.base, head).splitlines())
        ignored = [line[3:] for line in git(task.path, "status", "--porcelain", "--ignored").splitlines()
                   if line.startswith("!!") and not JUNK & set(line[3:].strip('"').split("/"))]
        if ignored or git(task.path, "rev-parse", "--abbrev-ref", "HEAD") != task.branch:
            task.kept = str(task.path)
            return
        try:
            git(self.repo, "worktree", "remove", "--force", str(task.path))
            if not task.commit:
                git(self.repo, "branch", "-D", task.branch)
        except Problem:
            task.kept = str(task.path)  # the work is committed: a cleanup problem is not a failure

    # -- the whole run ---------------------------------------------------------------------

    def run(self):
        self.home.mkdir(parents=True, mode=0o700)  # the logs can quote your files
        live = self.base is not None
        self.base = self.base or git(self.repo, "rev-parse", "HEAD")
        for task in self.tasks:
            task.branch = "relay/%s-%d" % (self.id, task.number)
            task.path = self.home / ("task%d" % task.number)
            git(self.repo, "worktree", "add", "-q", "-b", task.branch, str(task.path), self.base)
        self.screen.line(self.screen.paint("quota-relay", "bold") + "  %d task%s, from commit %s"
                         % (len(self.tasks), "s" if len(self.tasks) > 1 else "", self.base[:7]))
        if not live and git(self.repo, "status", "--porcelain"):
            self.screen.line("note: uncommitted changes in your checkout are not visible to the agents")
        threads = [threading.Thread(target=self.guard, args=(task,), daemon=True) for task in self.tasks]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                while thread.is_alive():
                    thread.join(0.2)
        except KeyboardInterrupt:
            for sig in SIGNALS:
                signal.signal(sig, signal.SIG_IGN)  # a second Ctrl-C must not orphan an agent
            with self.lock:
                self.stopping = True
                children = list(self.children)
            for child in children:
                stop(child)
            for thread in threads:
                thread.join(5)
            self.report()
            return 130
        return self.report()

    def guard(self, task):
        try:
            self.run_task(task)
        except Exception as error:  # one broken task must not hide the other one's result
            task.result = Result("failed", str(error))
            self.screen.event(task.agent, "failed: %s" % short(str(error), 120))

    def report(self):
        say = self.screen.line
        for task in self.tasks:
            state = task.result.state if task.result else "failed"
            say()
            say(self.screen.paint(task.title, "bold"))
            if state == "done":
                say(indent(task.result.text))
                if task.commit:
                    say("  %d file%s on %s, by %s" % (task.files, "s" if task.files > 1 else "", task.branch, task.agent))
                    say("  review: git diff HEAD...%s" % task.branch)
                    say("  keep:   git merge %s" % task.branch)
                else:
                    say("  no file changed")
                if task.kept:
                    say("  also kept, not in the branch: %s" % task.kept)
            else:
                if state == "quota":
                    say("  both agents are out of quota")
                    for agent, back in sorted(self.out.items()):
                        say("  %s is back %s" % (agent, back or "later (no time given)"))
                elif task.result:
                    say(indent(task.result.text))
                say("  unfinished work kept in %s" % task.path)
        say()
        say(self.screen.paint("full logs: %s" % self.home, "dim"))
        states = {task.result.state if task.result else "failed" for task in self.tasks}
        return EXIT_FAILED if "failed" in states else EXIT_NO_QUOTA if "quota" in states else 0


def indent(text, limit=8):
    lines = text.strip().splitlines()
    more = ["… (%d more lines in the log)" % (len(lines) - limit)] if len(lines) > limit else []
    return "\n".join("  " + line for line in lines[:limit] + more)


def stop(child):
    """End the agent and everything it started."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            child.wait(5)
        except subprocess.TimeoutExpired:
            continue


# -- who has quota left --------------------------------------------------------------------


def clock(stamp):
    if not stamp:
        return "later (no time given)"
    there = time.localtime(stamp)
    return time.strftime("%H:%M" if there[:3] == time.localtime()[:3] else "%a %d %b %H:%M", there)


def tail(path, size=400000):
    """The JSON events at the end of a transcript, which can be very large."""
    events = []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            start = max(0, f.tell() - size)
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()[1 if start else 0:]
    except (OSError, TypeError):
        return []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def codex_quota(timeout=8):
    """Ask Codex itself. Reads the meter, uses no quota."""
    binary = find("codex")
    if not binary:
        return {"state": "missing"}
    unknown = {"state": "unknown"}
    try:
        child = subprocess.Popen([binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=child_env(False), start_new_session=True)
    except OSError:
        return unknown
    try:
        def send(message):
            child.stdin.write(json.dumps(message).encode() + b"\n")
            child.stdin.flush()
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "quota-relay", "version": __version__}}})
        until, buffer = time.time() + timeout, b""
        while time.time() < until:
            if not select.select([child.stdout], [], [], 0.2)[0]:
                continue
            chunk = os.read(child.stdout.fileno(), 65536)
            if not chunk:
                return unknown
            *lines, buffer = (buffer + chunk).split(b"\n")
            for line in lines:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("id") == 1:
                    send({"method": "initialized"})
                    send({"id": 2, "method": "account/rateLimits/read"})
                elif message.get("id") == 2:
                    return read_meter(message.get("result") or {})
    except (OSError, ValueError):
        pass
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        child.wait()
        child.stdin.close() if not child.stdin.closed else None
        child.stdout.close()
    return unknown


def read_meter(result):
    limits = result.get("rateLimits") or {}
    windows = [w for w in (limits.get("primary"), limits.get("secondary")) if w]
    if not windows:
        return {"state": "unknown"}
    full = [w for w in windows if w.get("usedPercent", 0) >= 100]
    if result.get("ordinaryUsageAllowed") is False or (full and "ordinaryUsageAllowed" not in result):
        return {"state": "out", "back": max((w.get("resetsAt") or 0) for w in full or windows)}
    return {"state": "ok", "used": max(w.get("usedPercent", 0) for w in windows)}


def claude_quota():
    """Claude Code has no meter to ask, but it writes every refusal, with its end, in its transcripts."""
    if not find("claude"):
        return {"state": "missing"}
    now, latest = time.time(), (0, None)
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    recent = []
    for path in root.glob("*/*.jsonl"):
        try:
            recent.append((path.stat().st_mtime, path))
        except OSError:
            continue
    for _, path in sorted(recent, reverse=True)[:25]:
        for event in tail(path, 120000):
            if event.get("type") != "assistant":
                continue
            limits = event.get("quotaLimits") or {}
            refused = event.get("isApiErrorMessage") and limits.get("status") == "rejected"
            if refused or not event.get("isApiErrorMessage"):
                stamp = str(event.get("timestamp") or "")
                if stamp > str(latest[0] or ""):
                    latest = (stamp, limits.get("resetsAt") if refused else None)
    if latest[1] and latest[1] > now:
        return {"state": "out", "back": latest[1]}
    return {"state": "ok"}


def quota_of(agent):
    return codex_quota() if agent == "codex" else claude_quota()


def describe(quota):
    state = quota["state"]
    if state == "out":
        return "out of quota, back %s" % clock(quota.get("back"))
    if state == "ok":
        return "ready" + (", %d%% used" % quota["used"] if "used" in quota else "")
    return {"missing": "not installed", "unknown": "installed, quota unknown"}[state]


# -- handing over a live session -----------------------------------------------------------


def snapshot(repo):
    """A commit holding the files as they are now, uncommitted work included. Touches neither index nor branch."""
    head = git(repo, "rev-parse", "HEAD")
    if not git(repo, "status", "--porcelain"):
        return head
    with tempfile.TemporaryDirectory() as box:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(box, "index"))
        for role in ("AUTHOR", "COMMITTER"):
            env["GIT_%s_NAME" % role], env["GIT_%s_EMAIL" % role] = "quota-relay", "quota-relay@localhost"
        git(repo, "read-tree", "HEAD", env=env)
        git(repo, "add", "-A", env=env)
        tree = git(repo, "write-tree", env=env)
        return git(repo, "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", head, "-m", "Work in progress, before the relay", env=env)


def conversation(agent, transcript):
    """[(who, text)] from a session file of either app. Tool calls and injected context are left out."""
    talk = []
    for event in tail(transcript, 3000000):
        if agent == "claude":
            if event.get("isMeta") or event.get("isSidechain") or event.get("isApiErrorMessage"):
                continue
            message = event.get("message") if event.get("type") in ("user", "assistant") else None
        else:
            message = event.get("payload") if event.get("type") == "response_item" else None
            if message and message.get("type") != "message":
                message = None
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
            continue
        content = message.get("content")
        blocks = [content] if isinstance(content, str) else [
            b.get("text") or "" for b in content or [] if isinstance(b, dict) and b.get("type") in ("text", "input_text", "output_text")]
        text = "\n".join(b for b in blocks if b and not re.match(r"\s*(<[a-z_-]+>|# AGENTS\.md)", b)).strip()
        if text:
            talk.append((message["role"], text))
    return talk


def brief_from(talk, room=9000):
    """The last request, and as much of the recent conversation as fits."""
    asked = next((text for who, text in reversed(talk) if who == "user"), "")
    lines = []
    for who, text in reversed(talk):
        line = "%s: %s" % ("User" if who == "user" else "Agent", text if len(text) < 2500 else text[:1200] + "\n[…]\n" + text[-1200:])
        room -= len(line)
        if room < 0:
            break
        lines.append(line)
    return asked, "\n\n".join(reversed(lines))


def jobs_dir():
    path = cache_dir() / "jobs"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def write_job(job):
    path = jobs_dir() / (job["id"] + ".json")
    fresh = path.with_suffix(".tmp%d" % os.getpid())
    fresh.write_text(json.dumps(job, indent=1), encoding="utf-8")
    os.replace(fresh, path)


def read_jobs():
    jobs = []
    for path in jobs_dir().glob("*.json"):
        try:
            jobs.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(jobs, key=lambda job: job["started"], reverse=True)


def read_job(name):
    for job in read_jobs():
        if job["id"] == name:
            return alive(job)
    raise Problem("no relay called %s. See `quota-relay status`." % name)


LONGEST = 3 * 3600  # two attempts of 30 minutes and a margin: past this, the pid is someone else's


def alive(job):
    if job["state"] == "running" and time.time() - job["started"] > LONGEST:
        job.update(state="failed", text="The relay never finished. Unfinished work, if any: %s" % job.get("path", "unknown"))
    if job["state"] == "running" and job.get("pid"):
        try:
            os.kill(job["pid"], 0)
        except ProcessLookupError:
            job["state"] = "failed"
            job["text"] = "The relay stopped before the end. Unfinished work, if any: %s" % job.get("path", "unknown")
        except PermissionError:
            pass
    return job


def start_job(folder, source, prompt, notes="", back="", key="", to=None):
    """Start a relay in the background and return at once."""
    refuse_nesting(folder)
    if sum(alive(job)["state"] == "running" for job in read_jobs()) >= MOST_AT_ONCE:
        raise Problem("%d relays are already running." % MOST_AT_ONCE)
    top = git(folder, "rev-parse", "--show-toplevel", check=False)
    if not top or not git(top, "rev-parse", "--verify", "-q", "HEAD", check=False):
        raise Problem("%s is not a Git project with at least one commit, so it cannot be relayed." % folder)
    if key:  # one relay per request, even if the hook fires several times
        try:
            os.close(os.open(str(jobs_dir() / (key + ".lock")), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            return None
    # Taken now, in the hook: a moment later the user may already be editing again.
    job = {"id": "%s-%s" % (time.strftime("%m%d"), secrets.token_hex(3)), "state": "running", "started": time.time(),
           "repo": top, "base": snapshot(top), "from": source, "to": to or OTHER[source], "prompt": prompt,
           "notes": notes, "back": back}
    write_job(job)
    log = open(jobs_dir() / (job["id"] + ".log"), "w", encoding="utf-8")
    child = subprocess.Popen([sys.executable, os.path.abspath(__file__), "job", job["id"]], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True, cwd=top)
    log.close()
    job["pid"] = child.pid
    return job


MOST_AT_ONCE = 3


def refuse_nesting(folder):
    """An agent started by a relay must never start another one: that would multiply without end.

    The variable is the quick check. The folder is the sure one, since an app may not pass variables on.
    """
    if os.environ.get("QUOTA_RELAY") or cache_dir().resolve() in [Path(folder).resolve(), *Path(folder).resolve().parents]:
        raise Problem("already inside a relay, so no other one is started.")


def notify(title, text):
    try:
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", "on run a\ndisplay notification (item 2 of a) with title (item 1 of a)\nend run",
                            title, text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


NAMES = {"claude": "Claude", "codex": "Codex"}


def cmd_job(argv):
    """Internal: the background half of start_job."""
    job = read_job(argv[0])
    job["pid"] = os.getpid()
    args = parser().parse_args(["-"])
    task = Task(1, job["prompt"], job["to"])
    task.handoff = (NAMES[job["from"]], job["notes"])
    relay = Relay(args, Path(job["repo"]), [task], Screen(False))
    relay.base = job["base"]
    if job.get("limit", True) and job["back"]:
        relay.out[job["from"]] = job["back"]
    job["path"] = str(relay.home / "task1")
    write_job(job)
    for sig in SIGNALS:
        signal.signal(sig, signal.default_int_handler)
    try:
        if not find(job["to"]):
            raise Problem("%s is not installed." % NAMES[job["to"]])
        notify("quota-relay", "%s is out of quota. %s takes over." % (NAMES[job["from"]], NAMES[job["to"]])
               if job["back"] else "%s starts: %s" % (NAMES[job["to"]], task.title))
        relay.run()
        result = task.result or Result("failed", "Stopped.")
        job.update(state=result.state, text=result.text, by=task.agent, files=task.files, commit=task.commit,
                   branch=task.branch if task.commit else "", kept=task.kept)
    except (Problem, OSError) as error:
        job.update(state="failed", text=str(error))
    if job["state"] == "quota":
        job["text"] = "Both agents are out of quota. " + ", ".join(
            "%s is back %s" % (NAMES[a], b) for a, b in sorted(relay.out.items()))
    write_job(job)
    notify("quota-relay", {"done": "%s finished. Run: quota-relay apply %s" % (NAMES[job.get("by", job["to"])], job["id"]),
                           "quota": job["text"]}.get(job["state"], "Relay failed: %s" % short(job.get("text", ""), 100)))
    return 0


def cmd_hook(argv):
    """Internal: called by Claude Code and Codex when a model request fails. Never disturbs the session."""
    try:
        agent = argv[0]
        data = json.load(sys.stdin)
        if os.environ.get("QUOTA_RELAY") or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
            return 0  # a script is driving the agent: it has its own plan
        if agent == "claude":
            text = "%s %s" % (data.get("last_assistant_message") or "", data.get("error_details") or "")
            if data.get("error") != "rate_limit" or not QUOTA.search(text):
                return 0
        else:
            text = data.get("error") or ""
            if data.get("status") != "failed" or not QUOTA.search(text):
                return 0
            meta = head_event(data.get("transcript_path"))
            if "exec" in str(meta.get("originator")) or data.get("agent_id"):
                return 0
        back = reset_time(text.strip())
        if blip(back) is not None:
            return 0
        asked, notes = brief_from(conversation(agent, data.get("transcript_path")))
        if not asked:
            return 0
        key = hashlib.sha256("\n".join([agent, str(data.get("session_id")), back, asked]).encode()).hexdigest()[:20]
        start_job(data.get("cwd") or os.getcwd(), agent, asked, notes, back or "later", key)
    except Exception as error:
        try:
            with open(jobs_dir() / "hook.log", "a", encoding="utf-8") as log:
                log.write("%s %s\n" % (time.strftime("%F %T"), error))
            if isinstance(error, Problem):
                notify("quota-relay", str(error))
        except OSError:
            pass
    return 0


def head_event(transcript):
    try:
        with open(transcript, encoding="utf-8") as f:
            return json.loads(f.readline()).get("payload") or {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def summary(job):
    head = "%s  %s to %s  %s: %s" % (job["id"], job["from"], job.get("by", job["to"]), job["state"], short(job["prompt"]))
    if job["state"] == "done" and job.get("commit"):
        head += "\n  %d file%s. Bring it in: quota-relay apply %s" % (job["files"], "s" if job["files"] > 1 else "", job["id"])
    return head


def cmd_status(argv):
    for agent in ("claude", "codex"):
        print("%-7s %s" % (agent, describe(quota_of(agent))))
    jobs = [alive(job) for job in read_jobs()[:5]]
    if jobs:
        print("\nrecent relays")
        for job in jobs:
            print(summary(job))
    return 0


def cmd_apply(argv):
    if len(argv) != 1:
        raise Problem("usage: quota-relay apply ID")
    print(apply(argv[0]))
    return 0


def apply(name):
    """Put what the relay changed into the user's files, uncommitted, on top of what is there."""
    job = read_job(name)
    if job["state"] != "done" or not job.get("commit"):
        raise Problem("relay %s has nothing to apply (%s)." % (name, job["state"]))
    made = subprocess.run(["git", "-C", job["repo"], "diff", "--binary", job["base"], job["commit"]], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if made.returncode:
        raise Problem("the result of relay %s is no longer in %s." % (name, job["repo"]))
    patch = made.stdout
    done = subprocess.run(["git", "-C", job["repo"], "apply", "-"], input=patch, stderr=subprocess.PIPE)
    if done.returncode:
        raise Problem("your files changed since the handoff, so nothing was applied. The result is on branch %s.\n%s"
                      % (job["branch"], done.stderr.decode("utf-8", "replace").strip()))
    return "%d file%s updated, not committed. Undo with your editor or Git; the result stays on %s." % (
        job["files"], "s" if job["files"] > 1 else "", job["branch"])


# -- inside the apps: an MCP server --------------------------------------------------------

GUIDE = ("Claude and Codex each have their own quota. quota_status says who has some left. hand_off gives a coding task "
         "to the other agent, in a separate copy of the project; it returns at once with an id. relay_result reads the "
         "outcome. Only hand off when the user asks for it or agrees. Never apply a result without showing it first.")
TEXT = {"type": "string"}
TOOLS = [
    {"name": "quota_status", "description": "Which of Claude Code and Codex is installed, has quota left, or when it is back. Also lists recent relays.",
     "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}},
    {"name": "hand_off", "description": "Give a coding task to Claude Code or Codex in the background. Uses that agent's quota. "
     "Uncommitted work is included. The user's files are not touched; the result lands on a Git branch.",
     "inputSchema": {"type": "object", "required": ["project", "task", "to"], "properties": {
         "project": dict(TEXT, description="Absolute path of the Git project"),
         "task": dict(TEXT, description="The full task, understandable on its own"),
         "to": dict(TEXT, enum=["claude", "codex"]),
         "notes": dict(TEXT, description="What was done, decided and left to do")}},
     "annotations": {"readOnlyHint": False, "destructiveHint": False}},
    {"name": "relay_result", "description": "State, report and diff of a relay.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": TEXT}}, "annotations": {"readOnlyHint": True}},
    {"name": "relay_apply", "description": "Copy the result of a finished relay into the user's files, uncommitted. Ask first.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": TEXT}},
     "annotations": {"readOnlyHint": False, "destructiveHint": True}},
]


def call_tool(name, given):
    if name == "quota_status":
        lines = ["%s: %s" % (NAMES[a], describe(quota_of(a))) for a in ("claude", "codex")]
        return "\n".join(lines + [summary(alive(job)) for job in read_jobs()[:5]])
    if name == "hand_off":
        to = given.get("to")
        if to not in OTHER or not str(given.get("task") or "").strip():
            raise Problem("hand_off needs a task, and to = claude or codex.")
        if not os.path.isabs(str(given.get("project") or "")):
            raise Problem("project must be an absolute path.")
        quota = quota_of(to)
        if quota["state"] in ("out", "missing"):
            raise Problem("%s is %s." % (NAMES[to], describe(quota)))
        job = start_job(given["project"], OTHER[to], given["task"], given.get("notes") or "", to=to)
        return "%s started, relay %s. It works in the background; read it later with relay_result." % (NAMES[to], job["id"])
    if name == "relay_result":
        job = read_job(str(given.get("id")))
        text = summary(job) + ("\n\n" + job["text"] if job.get("text") else "")
        if job.get("commit"):
            diff = git(job["repo"], "diff", job["base"], job["commit"])
            text += "\n\n" + (diff if len(diff) < 20000 else diff[:20000] + "\n[diff cut, see branch %s]" % job["branch"])
        return text
    if name == "relay_apply":
        return apply(str(given.get("id")))
    raise Problem("unknown tool %s" % name)


def cmd_mcp(argv):
    """Model Context Protocol over stdio, one JSON message per line."""
    out = sys.stdout
    sys.stdout = sys.stderr  # nothing else may write on the protocol channel
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "id" not in message or "method" not in message:
            continue
        method, params, reply = message["method"], message.get("params") or {}, {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            reply["result"] = {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                               "serverInfo": {"name": "quota-relay", "version": __version__}, "instructions": GUIDE}
        elif method == "tools/list":
            reply["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                text, bad = call_tool(params.get("name"), params.get("arguments") or {}), False
            except Exception as error:
                text, bad = str(error), True
            reply["result"] = {"content": [{"type": "text", "text": text}], "isError": bad}
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": "unknown method"}
        out.write(json.dumps(reply) + "\n")
        out.flush()
    return 0


# -- install -------------------------------------------------------------------------------


def edit_json(path, change):
    """Change a settings file, keeping everything else in it and a copy of the original."""
    path = Path(os.path.realpath(path))  # through a dotfiles symlink, to the real file
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        data = json.loads(old) if old.strip() else {}
    except ValueError:
        raise Problem("%s is not valid JSON, so it was left alone." % path)
    before = json.dumps(data)
    change(data)
    if json.dumps(data) == before:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if old:
        path.with_name(path.name + ".before-quota-relay").write_text(old, encoding="utf-8")
    fresh = path.with_name(path.name + ".tmp%d" % os.getpid())
    fresh.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if path.exists():
        shutil.copymode(path, fresh)
    os.replace(fresh, path)


def set_hook(data, event, matcher, line):
    """Add our hook, or remove it when line is None. Other people's hooks stay as they are."""
    groups = (data.get("hooks") or {}).get(event) or []
    left = []
    for group in groups:
        others = [h for h in group.get("hooks") or [] if "quota_relay" not in str(h.get("command"))]
        if others:
            left.append(dict(group, hooks=others))
    if line:
        left.append(dict({"matcher": matcher} if matcher else {}, hooks=[{"type": "command", "command": line, "timeout": 120}]))
    if left:
        data.setdefault("hooks", {})[event] = left
    elif event in (data.get("hooks") or {}):
        del data["hooks"][event]
        if not data["hooks"]:
            del data["hooks"]


def settings():
    home = Path.home()
    return (Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "settings.json",
            Path(os.environ.get("CODEX_HOME") or home / ".codex") / "hooks.json",
            home / "Library/Application Support/Claude/claude_desktop_config.json")


def wire(on):
    me = [sys.executable, os.path.abspath(__file__)]
    claude_hooks, codex_hooks, desktop = settings()
    for agent, path, event, matcher in (("claude", claude_hooks, "StopFailure", "rate_limit"),
                                        ("codex", codex_hooks, "PostModelRequest", None)):
        binary = find(agent)
        if not binary:
            print("%-7s not found, skipped" % agent)
            continue
        scope = ["-s", "user"] if agent == "claude" else []
        subprocess.run([binary, "mcp", "remove"] + scope + ["quota-relay"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if on:
            done = subprocess.run([binary, "mcp", "add"] + scope + ["quota-relay", "--"] + me + ["mcp"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            if done.returncode:
                raise Problem("%s mcp add: %s" % (agent, done.stdout.strip()))
        if on or path.exists():
            line = " ".join(shlex.quote(part) for part in me + ["hook", agent]) if on else None
            edit_json(path, lambda data: set_hook(data, event, matcher, line))
        print("%-7s %s" % (agent, "connected" if on else "disconnected"))
    if desktop.exists():
        def change(data):
            servers = data.setdefault("mcpServers", {})
            servers.pop("quota-relay", None)
            if on:
                servers["quota-relay"] = {"command": me[0], "args": [me[1], "mcp"]}
            elif not servers:
                del data["mcpServers"]
        edit_json(desktop, change)
        print("%-7s %s" % ("Claude app", "connected" if on else "disconnected"))
    elif on:
        print("Claude app not found, its Chat tab was skipped")


def cmd_install(argv):
    if os.name != "posix":
        raise Problem("macOS and Linux only for now.")
    wire(True)
    print("\nRestart the Claude and ChatGPT apps. Codex asks you to approve the hook once: Settings > Hooks, or /hooks in the terminal.\n"
          "From then on, when one runs out of quota, the other one continues in the background.")
    return 0


def cmd_uninstall(argv):
    wire(False)
    return 0


COMMANDS = {"status": cmd_status, "install": cmd_install, "uninstall": cmd_uninstall, "apply": cmd_apply,
            "mcp": cmd_mcp, "hook": cmd_hook, "job": cmd_job}


def parser():
    p = argparse.ArgumentParser(
        prog="quota-relay",
        description="When Claude Code or Codex runs out of quota, the other one finishes the job.",
        epilog='examples:\n  quota-relay "Fix the failing date tests"\n'
               '  quota-relay --claude "Add a --json flag" --codex "Write tests for the parser"\n\n'
               'other commands:\n'
               '  quota-relay status       who has quota left, and recent relays\n'
               '  quota-relay install      switch automatically inside the Claude and ChatGPT apps\n'
               '  quota-relay uninstall    undo it\n'
               '  quota-relay apply ID     bring the result of a relay into your files',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("task", nargs="?", help="one task, relayed to the other agent if the first runs out")
    p.add_argument("--first", choices=sorted(OTHER), default="claude", help="who starts a single task (default: claude)")
    p.add_argument("--claude", metavar="TASK", help="a task for Claude Code, run in parallel with --codex")
    p.add_argument("--codex", metavar="TASK", help="a task for Codex, run in parallel with --claude")
    p.add_argument("--brief", metavar="FILE", help="shared context given to both agents")
    p.add_argument("--allow", metavar="RULE", action="append", default=[],
                   help='a command Claude Code may run, e.g. "Bash(npm test:*)" (repeatable)')
    p.add_argument("--timeout", type=float, default=30, metavar="MIN", help="minutes per attempt (default: 30)")
    p.add_argument("--claude-model", metavar="NAME")
    p.add_argument("--codex-model", metavar="NAME")
    p.add_argument("--keep-api-keys", action="store_true",
                   help="pass API keys through to the agents (this can bill your API account)")
    p.add_argument("--dry-run", action="store_true", help="print the commands and stop")
    p.add_argument("--version", action="version", version="quota-relay " + __version__)
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in COMMANDS:
        for name in GIT_VARS:
            os.environ.pop(name, None)
        try:
            return COMMANDS[argv[0]](argv[1:])
        except (Problem, OSError) as error:
            print("quota-relay: %s" % error, file=sys.stderr)
            return EXIT_USAGE
    p = parser()
    args = p.parse_args(argv)
    if bool(args.task) == bool(args.claude or args.codex):
        p.error('give one task, or --claude "..." and/or --codex "..."')
    if args.timeout <= 0:
        p.error("--timeout must be positive")
    if os.name != "posix":
        p.error("macOS and Linux only for now (on Windows, use WSL)")
    wanted = [(args.task, args.first)] if args.task else [
        (text, agent) for agent, text in (("claude", args.claude), ("codex", args.codex)) if text]
    tasks = [Task(number, text, agent) for number, (text, agent) in enumerate(wanted, 1)]
    if args.dry_run:
        for task in tasks:
            print("%s: %s" % (task.agent, task.title))
            print("  " + " ".join("'%s'" % part if re.search(r"[ ()*]", part) else part
                                  for part in command(task.agent, args)))
        return 0
    for name in GIT_VARS:
        os.environ.pop(name, None)
    screen = Screen(sys.stdout.isatty() and "NO_COLOR" not in os.environ)
    try:
        refuse_nesting(Path.cwd())
        if not shutil.which("git"):
            raise Problem("git is not installed.")
        top = git(Path.cwd(), "rev-parse", "--show-toplevel", check=False)
        if not top or not git(top, "rev-parse", "--verify", "-q", "HEAD", check=False):
            raise Problem("run this inside a Git repository that has at least one commit.")
        if args.brief and not Path(args.brief).is_file():
            raise Problem("no such file: %s" % args.brief)
        relay = Relay(args, Path(top), tasks, screen)
        for agent in OTHER:
            if not find(agent):
                relay.out[agent] = "once it is installed"
                screen.line("note: %s is not installed, so it cannot take over" % agent)
        if len(relay.out) == 2:
            raise Problem("install Claude Code and Codex, and sign in to both.")
        for agent in OTHER:
            quota = quota_of(agent) if agent not in relay.out else {}
            if quota.get("state") == "out":
                relay.out[agent] = clock(quota.get("back"))
                screen.event(agent, "OUT OF QUOTA, back %s" % relay.out[agent], "quota")
        for sig in SIGNALS:
            if signal.getsignal(sig) != signal.SIG_IGN:  # respect nohup
                signal.signal(sig, signal.default_int_handler)
        return relay.run()
    except (Problem, OSError) as error:
        print("quota-relay: %s" % error, file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
