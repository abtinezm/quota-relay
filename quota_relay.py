#!/usr/bin/env python3
"""quota-relay: when Claude Code or Codex runs out of quota, the other one finishes the job.

Every task runs in its own Git worktree, on its own branch. Your checkout is never touched.
Standard library only, Python 3.9+.
"""
import argparse
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

__version__ = "0.1.0"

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
        line = ["claude", "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", "acceptEdits",
                "--disallowedTools", "Bash(git push:*)", "Bash(git commit:*)"]
        if args.allow:
            line += ["--allowedTools"] + args.allow
        return line + (["--model", args.claude_model] if args.claude_model else [])
    line = ["codex", "exec", "--json", "--sandbox", "workspace-write"]
    return line + (["--model", args.codex_model] if args.codex_model else []) + ["-"]


def child_env(keep_api_keys):
    env = dict(os.environ)
    env.pop("CLAUDECODE", None)  # lets quota-relay be started from inside Claude Code
    if not keep_api_keys:
        for name in API_VARS:
            env.pop(name, None)
    return env


def git(where, *line, check=True):
    done = subprocess.run(["git", "-C", str(where)] + list(line), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True)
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
            print(text, flush=True)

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
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        self.home = cache / "quota-relay" / ("%s-%s" % (repo.name, self.id))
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
        handoff, agent, patient = None, task.agent, True
        if agent in self.out and OTHER[agent] not in self.out:
            agent = OTHER[agent]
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
        self.base = git(self.repo, "rev-parse", "HEAD")
        for task in self.tasks:
            task.branch = "relay/%s-%d" % (self.id, task.number)
            task.path = self.home / ("task%d" % task.number)
            git(self.repo, "worktree", "add", "-q", "-b", task.branch, str(task.path), self.base)
        self.screen.line(self.screen.paint("quota-relay", "bold") + "  %d task%s, from commit %s"
                         % (len(self.tasks), "s" if len(self.tasks) > 1 else "", self.base[:7]))
        if git(self.repo, "status", "--porcelain"):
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


def parser():
    p = argparse.ArgumentParser(
        prog="quota-relay",
        description="When Claude Code or Codex runs out of quota, the other one finishes the job.",
        epilog='examples:\n  quota-relay "Fix the failing date tests"\n'
               '  quota-relay --claude "Add a --json flag" --codex "Write tests for the parser"',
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
        if not shutil.which("git"):
            raise Problem("git is not installed.")
        top = git(Path.cwd(), "rev-parse", "--show-toplevel", check=False)
        if not top or not git(top, "rev-parse", "--verify", "-q", "HEAD", check=False):
            raise Problem("run this inside a Git repository that has at least one commit.")
        if args.brief and not Path(args.brief).is_file():
            raise Problem("no such file: %s" % args.brief)
        relay = Relay(args, Path(top), tasks, screen)
        for agent in OTHER:
            if not shutil.which(agent):
                relay.out[agent] = "once it is installed"
                screen.line("note: %s is not installed, so it cannot take over" % agent)
        if len(relay.out) == 2:
            raise Problem("install Claude Code and Codex, and sign in to both.")
        for sig in SIGNALS:
            if signal.getsignal(sig) != signal.SIG_IGN:  # respect nohup
                signal.signal(sig, signal.default_int_handler)
        return relay.run()
    except (Problem, OSError) as error:
        print("quota-relay: %s" % error, file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
