"""End-to-end tests against fake `claude` and `codex` programs. No network, no quota used."""
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import quota_relay as qr  # noqa: E402

# Messages copied from real runs of both CLIs.
CLAUDE_LIMIT = "You've hit your session limit · resets 2:50am (Europe/Brussels)"
CODEX_LIMIT = ("You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
               "https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 27th, 2026 12:17 AM.")

FAKE = r'''#!%(python)s
import json, os, sys, time
from pathlib import Path
agent = Path(sys.argv[0]).name
if sys.argv[1:2] == ["app-server"]:
    meter = os.environ.get("FAKE_METER")
    if not meter: sys.exit(1)
    for line in sys.stdin:
        m = json.loads(line)
        if m.get("id") == 1: print(json.dumps({"id": 1, "result": {}}), flush=True)
        if m.get("id") == 2: print(json.dumps({"id": 2, "result": json.loads(meter)}), flush=True)
    sys.exit(0)
if sys.argv[1:2] == ["mcp"]:
    with open(Path(os.environ["FAKE_BOX"]) / (agent + ".mcp"), "a") as f: f.write(json.dumps(sys.argv[2:]) + "\n")
    sys.exit(0)
prompt = sys.stdin.read()
box = Path(os.environ["FAKE_BOX"])
with open(box / (agent + ".calls"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt, "cwd": os.getcwd(),
                        "keys": sorted(k for k in os.environ if k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"))}) + "\n")
mode = os.environ.get("FAKE_" + agent.upper(), "ok")
def say(event): print(json.dumps(event), flush=True)
def note(text):
    say({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}} if agent == "claude"
        else {"type": "item.completed", "item": {"type": "agent_message", "text": text}})
def end(text, status=None):
    if agent == "claude":
        say({"type": "result", "subtype": "success", "is_error": status is not None, "api_error_status": status, "result": text})
    elif status is None: note(text); say({"type": "turn.completed"})
    else: say({"type": "error", "message": text}); say({"type": "turn.failed", "error": {"message": text}})
limit = %(claude)r if agent == "claude" else %(codex)r
if mode == "quota": end(limit, 429); sys.exit(1)
if mode == "partial":
    Path("half.txt").write_text("half by " + agent); note("Parser done, tests are next."); end(limit, 429); sys.exit(1)
if mode == "broken": end("Not logged in", 401); sys.exit(1)
if mode == "crash": print("segfault", file=sys.stderr); sys.exit(3)
if mode == "hang": Path(box / "pid").write_text(str(os.getpid())); time.sleep(60)
if mode == "dist":
    Path("dist").mkdir(); Path("dist/app.bin").write_text("built"); Path("__pycache__").mkdir(); end("Built."); sys.exit(0)
if mode == "commits":
    import subprocess
    Path("own.txt").write_text("own")
    subprocess.run("git add -A && git -c user.name=a -c user.email=a@a commit -qm own", shell=True, check=True)
    end("Committed."); sys.exit(0)
if mode == "server":
    import subprocess
    (box / "pid").write_text(str(subprocess.Popen(["sleep", "60"]).pid)); end(limit, 429); sys.exit(1)
if mode == "blip" and not (box / "blipped").exists():
    (box / "blipped").write_text(""); end("Rate limit reached for requests. Please try again in 0.2s.", 429); sys.exit(1)
if mode == "idle": end("Nothing to change."); sys.exit(0)
if mode == "talk": end("I documented the usage limit page. You've hit your usage limit is its title."); 
else: end("Done by " + agent)
Path(agent + ".txt").write_text(agent)
'''


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Path(self.tmp.name).resolve()
        self.repo, self.bin = self.box / "app", self.box / "bin"
        self.repo.mkdir()
        self.bin.mkdir()
        for agent in ("claude", "codex"):
            self.install(agent)
        self.git("init", "-q")
        (self.repo / "readme.txt").write_text("hello")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")

    def install(self, agent):
        path = self.bin / agent
        path.write_text(FAKE % {"python": sys.executable, "claude": CLAUDE_LIMIT, "codex": CODEX_LIMIT}, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def git(self, *line):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *line], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True).stdout.strip()

    def env(self, **fakes):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FAKE_", "GIT_"))}
        env.update(PATH="%s:/usr/bin:/bin" % self.bin, FAKE_BOX=str(self.box), XDG_CACHE_HOME=str(self.box / "cache"),
                   HOME=str(self.box), PYTHONIOENCODING="utf-8", ANTHROPIC_API_KEY="k1", OPENAI_API_KEY="k2")
        env.update({"FAKE_" + k.upper(): v for k, v in fakes.items()})
        return env

    def relay(self, *line, cwd=None, extra=None, **fakes):
        done = subprocess.run([sys.executable, str(ROOT / "quota_relay.py"), *line], cwd=str(cwd or self.repo),
                              env=dict(self.env(**fakes), **(extra or {})), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        return done.returncode, done.stdout.decode("utf-8")

    def calls(self, agent):
        path = self.box / (agent + ".calls")
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def branches(self):
        return self.git("branch", "--list", "relay/*", "--format=%(refname:short)").split()


class Relaying(Case):
    def test_first_agent_finishes_alone(self):
        code, out = self.relay("Add a flag")
        self.assertEqual(code, 0, out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex"))), (1, 0))
        self.assertEqual(self.git("show", self.branches()[0] + ":claude.txt"), "claude")

    def test_codex_takes_over_from_claude(self):
        code, out = self.relay("Add a flag", claude="quota")
        self.assertEqual(code, 0, out)
        self.assertIn("OUT OF QUOTA, back 2:50am (Europe/Brussels)", out)
        self.assertIn("codex   takes over: Add a flag", out)
        self.assertEqual(self.git("show", self.branches()[0] + ":codex.txt"), "codex")

    def test_claude_takes_over_from_codex(self):
        code, out = self.relay("--first", "codex", "Add a flag", codex="quota")
        self.assertEqual(code, 0, out)
        self.assertIn("OUT OF QUOTA, back Dec 27th, 2026 12:17 AM", out)
        self.assertIn("claude  takes over", out)

    def test_unfinished_work_and_notes_are_handed_over(self):
        code, out = self.relay("Add a flag", claude="partial")
        self.assertEqual(code, 0, out)
        prompt = self.calls("codex")[0]["prompt"]
        self.assertIn("ran out of quota", prompt)
        self.assertIn("Parser done, tests are next.", prompt)
        self.assertEqual(self.calls("claude")[0]["cwd"], self.calls("codex")[0]["cwd"])
        files = self.git("ls-tree", "--name-only", self.branches()[0]).split()
        self.assertEqual(files, ["codex.txt", "half.txt", "readme.txt"])

    def test_parallel_tasks_stay_apart(self):
        code, out = self.relay("--claude", "Task A", "--codex", "Task B")
        self.assertEqual(code, 0, out)
        a, b = self.branches()
        self.assertEqual(self.git("ls-tree", "--name-only", a).split(), ["claude.txt", "readme.txt"])
        self.assertEqual(self.git("ls-tree", "--name-only", b).split(), ["codex.txt", "readme.txt"])

    def test_parallel_relay_runs_both_on_the_agent_left(self):
        code, out = self.relay("--claude", "Task A", "--codex", "Task B", codex="quota")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.calls("claude")), 2)
        self.assertEqual(len(self.branches()), 2)

    def test_both_out_of_quota(self):
        code, out = self.relay("Add a flag", claude="partial", codex="quota")
        self.assertEqual(code, 75, out)
        self.assertIn("claude is back 2:50am", out)
        self.assertIn("codex is back Dec 27th", out)
        kept = out.split("unfinished work kept in ")[1].splitlines()[0]
        self.assertTrue((Path(kept) / "half.txt").exists())

    def test_text_about_limits_is_not_a_limit(self):
        for agent in ("claude", "codex"):
            code, out = self.relay("--first", agent, "Document it", **{agent: "talk"})
            self.assertEqual(code, 0, out)
            self.assertNotIn("OUT OF QUOTA", out)

    def test_a_short_rate_limit_is_waited_out(self):
        code, out = self.relay("A", claude="blip")
        self.assertEqual(code, 0, out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex"))), (2, 0))

    def test_quota_wordings(self):
        for text in (CLAUDE_LIMIT, CODEX_LIMIT, "Claude usage limit reached.", "You've hit your weekly limit",
                     "Quota exceeded. Check your plan and billing details.",
                     "exceeded retry limit, last status: 429 Too Many Requests"):
            events = [{"type": "turn.failed", "error": {"message": text}}]
            self.assertEqual(qr.read_codex(events).state, "quota", text)

    def test_other_errors_are_not_relayed(self):
        for mode, text in (("broken", "Not logged in"), ("crash", "segfault")):
            code, out = self.relay("Add a flag", claude=mode)
            self.assertEqual(code, 1, out)
            self.assertIn(text, out)
        self.assertEqual(self.calls("codex"), [])


class Safety(Case):
    def test_checkout_is_untouched(self):
        (self.repo / "wip.txt").write_text("mine")
        head, status = self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")
        code, out = self.relay("--claude", "A", "--codex", "B")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), (head, status))
        self.assertIn("not visible to the agents", out)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_api_keys_are_withheld_unless_asked(self):
        self.relay("A")
        self.relay("A", "--keep-api-keys")
        self.assertEqual([c["keys"] for c in self.calls("claude")], [[], ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]])

    def test_permissions_are_narrow_by_default(self):
        self.relay("--claude", "secret A", "--codex", "secret B")
        claude, codex = self.calls("claude")[0]["argv"], self.calls("codex")[0]["argv"]
        self.assertNotIn("--allowedTools", claude)
        self.assertEqual(claude[claude.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(codex[codex.index("--sandbox") + 1], "workspace-write")
        self.assertFalse([x for x in claude + codex if "dangerously" in x or "secret" in x])
        self.relay("A", "--allow", "Bash(npm test:*)")
        last = self.calls("claude")[-1]["argv"]
        self.assertEqual(last[last.index("--allowedTools") + 1], "Bash(npm test:*)")

    def test_timeout_kills_the_agent_and_keeps_the_work(self):
        code, out = self.relay("A", "--timeout", "0.03", claude="hang")
        self.assertEqual(code, 1, out)
        self.assertIn("No result after", out)
        self.assert_dead()

    def test_interrupts_kill_the_agent(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            (self.box / "pid").unlink() if (self.box / "pid").exists() else None
            run = subprocess.Popen([sys.executable, str(ROOT / "quota_relay.py"), "A"], cwd=str(self.repo),
                                   env=self.env(claude="hang"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for _ in range(100):
                if (self.box / "pid").exists() and (self.box / "pid").read_text():
                    break
                time.sleep(0.1)
            run.send_signal(sig)
            out = run.communicate(timeout=30)[0].decode("utf-8")
            self.assertEqual(run.returncode, 130, out)
            self.assertIn("unfinished work kept in", out)
            self.assert_dead()

    def test_processes_left_by_an_agent_are_stopped(self):
        code, out = self.relay("A", claude="server")
        self.assertEqual(code, 0, out)
        self.assert_dead()

    def test_ignored_output_is_kept(self):
        (self.repo / ".git" / "info" / "exclude").write_text("dist/\n__pycache__/\n")
        code, out = self.relay("Build it", claude="dist")
        self.assertEqual(code, 0, out)
        kept = out.split("not in the branch: ")[1].splitlines()[0]
        self.assertEqual((Path(kept) / "dist" / "app.bin").read_text(), "built")

    def test_commits_made_by_the_agent_are_kept(self):
        code, out = self.relay("A", claude="commits")
        self.assertEqual(code, 0, out)
        self.assertIn("1 file on relay/", out)
        self.assertEqual(self.git("show", self.branches()[0] + ":own.txt"), "own")

    def test_inherited_git_dir_is_ignored(self):
        head = self.git("rev-parse", "HEAD")
        code, out = self.relay("A", extra={"GIT_DIR": str(self.repo / ".git"), "GIT_WORK_TREE": str(self.repo)})
        self.assertEqual(code, 0, out)
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), (head, ""))
        self.assertEqual(self.git("show", self.branches()[0] + ":claude.txt"), "claude")

    def test_logs_are_private(self):
        out = self.relay("A")[1]
        logs = Path(out.split("full logs: ")[1].strip())
        self.assertEqual(stat.S_IMODE(logs.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(logs.parent.stat().st_mode), 0o700)

    def assert_dead(self):
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.box / "pid").read_text()), 0)


def meter(used, back):
    return json.dumps({"ordinaryUsageAllowed": used < 100, "rateLimits": {
        "primary": {"usedPercent": used, "resetsAt": back}, "secondary": {"usedPercent": 5, "resetsAt": back + 9999}}})


class Detecting(Case):
    def refuse(self, back, stamp="2026-12-26T13:49:39.384Z", then=None):
        """The line Claude Code really writes when it refuses to go on."""
        folder = self.box / ".claude" / "projects" / "p"
        folder.mkdir(parents=True, exist_ok=True)
        lines = [{"type": "assistant", "timestamp": stamp, "isApiErrorMessage": True, "error": "rate_limit",
                  "quotaLimits": {"status": "rejected", "resetsAt": back}, "message": {"role": "assistant", "content": []}}]
        if then:
            lines.append({"type": "assistant", "timestamp": then, "message": {"role": "assistant", "content": []}})
        (folder / "s.jsonl").write_text("\n".join(map(json.dumps, lines)) + "\n")

    def test_status_reads_both(self):
        self.refuse(time.time() + 3600)
        code, out = self.relay("status", meter=meter(41, 2e9))
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"claude +out of quota, back ")
        self.assertRegex(out, r"codex +ready, 41% used")

    def test_an_old_refusal_does_not_count(self):
        self.refuse(time.time() - 60)
        self.assertRegex(self.relay("status")[1], r"claude +ready")
        self.refuse(time.time() + 3600, then="2026-12-26T14:00:00.000Z")  # it answered since: a plan upgrade, say
        self.assertRegex(self.relay("status")[1], r"claude +ready")

    def test_an_agent_known_to_be_out_is_not_started(self):
        code, out = self.relay("--first", "codex", "A", meter=meter(100, 2e9))
        self.assertEqual(code, 0, out)
        self.assertEqual((len(self.calls("codex")), len(self.calls("claude"))), (0, 1))
        self.refuse(time.time() + 3600)
        code, out = self.relay("A", meter=meter(100, 2e9))
        self.assertEqual(code, 75, out)
        self.assertEqual(len(self.calls("claude")), 1)

    def test_agents_are_found_without_a_path(self):
        spot = self.box / ".local" / "bin"
        spot.mkdir(parents=True)
        (self.bin / "claude").rename(spot / "claude")
        self.assertRegex(self.relay("status")[1], r"claude +ready")


class AppCase(Case):

    def session(self, agent, asked="Add a --json flag"):
        path = self.box / (agent + "-session.jsonl")
        if agent == "claude":
            lines = [{"type": "user", "message": {"role": "user", "content": asked}},
                     {"type": "user", "isMeta": True, "message": {"role": "user", "content": "INJECTED"}},
                     {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Parser done."}]}}]
        else:
            def say(role, kind, text):
                return {"type": "response_item", "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}}
            lines = [{"type": "session_meta", "payload": {"originator": "Codex Desktop"}},
                     say("user", "input_text", "<environment_context>INJECTED</environment_context>"),
                     say("user", "input_text", asked), say("assistant", "output_text", "Parser done.")]
        path.write_text("\n".join(map(json.dumps, lines)) + "\n")
        return path

    def fire(self, agent, extra=None, fakes=None, **change):
        data = {"session_id": "s1", "transcript_path": str(self.session(agent)), "cwd": str(self.repo)}
        data.update({"error": "rate_limit", "last_assistant_message": CLAUDE_LIMIT} if agent == "claude"
                    else {"status": "failed", "error": CODEX_LIMIT})
        data.update(change)
        env = dict(self.env(**(fakes or {})), **(extra or {}))
        env["PATH"] = "%s:%s" % (self.quiet(), env["PATH"])
        if "CLAUDE_CODE_ENTRYPOINT" not in (extra or {}):
            env.pop("CLAUDE_CODE_ENTRYPOINT", None)
        done = subprocess.run([sys.executable, str(ROOT / "quota_relay.py"), "hook", agent], input=json.dumps(data).encode(),
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, cwd=str(self.box))
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))

    def quiet(self):
        """No real desktop notification during the tests."""
        folder = self.box / "quiet"
        folder.mkdir(exist_ok=True)
        for name in ("osascript", "notify-send"):
            (folder / name).write_text("#!/bin/sh\nexit 0\n")
            (folder / name).chmod(0o755)
        return folder

    def jobs(self, wait=True):
        folder = self.box / "cache" / "quota-relay" / "jobs"
        for _ in range(150):
            jobs = [json.loads(p.read_text()) for p in folder.glob("*.json")]
            if not wait or (jobs and all(j["state"] != "running" for j in jobs)):
                return jobs
            time.sleep(0.1)
        self.fail("still running: %s" % jobs)


class LiveSession(AppCase):
    """What the hooks do when a session inside one of the apps hits its limit."""

    def test_switches_both_ways_with_work_and_conversation(self):
        for agent, other in (("claude", "codex"), ("codex", "claude")):
            (self.repo / "half.txt").write_text("half")
            (self.repo / "readme.txt").write_text("edited")
            before = self.git("status", "--porcelain")
            self.fire(agent)
            job = [j for j in self.jobs() if j["from"] == agent][0]
            self.assertEqual((job["state"], job["by"]), ("done", other), job)
            prompt = self.calls(other)[-1]["prompt"]
            self.assertIn("TASK: Add a --json flag", prompt)
            self.assertIn("Agent: Parser done.", prompt)
            self.assertNotIn("INJECTED", prompt)
            self.assertEqual(self.git("show", job["branch"] + ":half.txt"), "half")
            self.assertEqual(self.git("show", job["branch"] + ":readme.txt"), "edited")
            self.assertEqual(self.git("status", "--porcelain"), before)
            code, out = self.relay("apply", job["id"])
            self.assertEqual(code, 0, out)
            self.assertEqual((self.repo / (other + ".txt")).read_text(), other)
            self.assertEqual((self.repo / "readme.txt").read_text(), "edited")

    def test_apply_refuses_when_files_moved_on(self):
        self.fire("claude")
        (self.repo / "codex.txt").write_text("mine")
        job = self.jobs()[0]
        code, out = self.relay("apply", job["id"])
        self.assertEqual(code, 2, out)
        self.assertEqual((self.repo / "codex.txt").read_text(), "mine")

    def test_one_relay_per_request(self):
        for _ in range(3):
            self.fire("codex")
        self.assertEqual(len(self.jobs()), 1)
        self.fire("codex", error=CODEX_LIMIT.replace("27th", "28th"))  # same words, next limit
        self.assertEqual(len(self.jobs()), 2)

    def test_a_dead_relay_is_not_running_forever(self):
        self.fire("claude")
        job = self.jobs()[0]
        path = self.box / "cache" / "quota-relay" / "jobs" / (job["id"] + ".json")
        path.write_text(json.dumps(dict(job, state="running", pid=os.getpid(), started=time.time() - 4 * 3600)))
        self.assertIn("claude to codex  failed", self.relay("status")[1])

    def test_a_lost_result_is_explained(self):
        self.fire("claude")
        job = self.jobs()[0]
        path = self.box / "cache" / "quota-relay" / "jobs" / (job["id"] + ".json")
        path.write_text(json.dumps(dict(job, commit="0" * 40)))
        code, out = self.relay("apply", job["id"])
        self.assertEqual(code, 2, out)
        self.assertIn("no longer in", out)

    def test_works_from_a_folder_inside_the_project(self):
        (self.repo / "src dir").mkdir()
        (self.repo / "src dir" / "a.txt").write_text("a")
        self.fire("claude", cwd=str(self.repo / "src dir"))
        job = self.jobs()[0]
        self.assertEqual(self.git("show", job["branch"] + ":src dir/a.txt"), "a")

    def test_what_must_not_start_a_relay(self):
        self.fire("claude", error="server_error")
        self.fire("claude", last_assistant_message="API Error: Overloaded")
        self.fire("codex", status="completed", error=None)
        self.fire("codex", error="stream disconnected")
        self.fire("codex", error="Rate limit reached. Please try again in 2s.")
        self.fire("claude", extra={"QUOTA_RELAY": "1"})
        self.fire("claude", extra={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
        self.fire("claude", cwd=str(self.box))
        time.sleep(0.5)
        self.assertEqual(self.jobs(wait=False), [])

    def test_both_out(self):
        self.fire("claude", fakes={"codex": "quota"})
        job = self.jobs()[0]
        self.assertEqual(job["state"], "quota")
        self.assertIn("Codex is back Dec 27th", job["text"])


class Connecting(AppCase):
    def talk(self, *messages, **fakes):
        env = self.env(**fakes)
        env["PATH"] = "%s:%s" % (self.quiet(), env["PATH"])
        done = subprocess.run([sys.executable, str(ROOT / "quota_relay.py"), "mcp"], env=env, cwd=str(self.box), timeout=60,
                              input="".join(json.dumps(dict(m, jsonrpc="2.0")) + "\n" for m in messages).encode(), stdout=subprocess.PIPE)
        return [json.loads(x) for x in done.stdout.splitlines()]

    def tool(self, name, _fakes=None, **given):
        return self.talk({"id": 1, "method": "tools/call", "params": {"name": name, "arguments": given}}, **(_fakes or {}))[0]["result"]

    def test_protocol(self):
        first, tools, bad = self.talk({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                                      {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"}, {"id": 3, "method": "nope"})
        self.assertEqual(first["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual([t["name"] for t in tools["result"]["tools"]], ["quota_status", "hand_off", "relay_result", "relay_apply"])
        self.assertIn("error", bad)

    def test_hand_off_from_a_chat(self):
        self.assertIn("Codex: ready, 12% used", self.tool("quota_status", {"meter": meter(12, 2e9)})["content"][0]["text"])
        said = self.tool("hand_off", project=str(self.repo), task="Add a flag", to="codex")
        self.assertFalse(said["isError"], said)
        job = self.jobs()[0]
        text = self.tool("relay_result", id=job["id"])["content"][0]["text"]
        self.assertIn("Done by codex", text)
        self.assertIn("+codex", text)
        self.assertFalse((self.repo / "codex.txt").exists())
        self.assertFalse(self.tool("relay_apply", id=job["id"])["isError"])
        self.assertTrue((self.repo / "codex.txt").exists())

    def test_hand_off_refusals(self):
        out = self.tool("hand_off", {"meter": meter(100, 2e9)}, project=str(self.repo), task="A", to="codex")
        self.assertTrue(out["isError"])
        self.assertIn("out of quota", out["content"][0]["text"])
        for given in ({"project": "app", "task": "A", "to": "codex"}, {"project": str(self.box), "task": "A", "to": "codex"},
                      {"project": str(self.repo), "task": " ", "to": "codex"}, {"project": str(self.repo), "task": "A", "to": "me"}):
            self.assertTrue(self.tool("hand_off", **given)["isError"], given)

    def test_a_relay_never_starts_another(self):
        inside = self.box / "cache" / "quota-relay" / "app-1" / "task1"
        inside.parent.mkdir(parents=True)
        self.git("worktree", "add", "-q", str(inside))
        for where, extra in ((inside, None), (self.repo, {"QUOTA_RELAY": "1"})):  # each check works alone
            code, out = self.relay("mcp please", cwd=where, extra=extra)
            self.assertEqual(code, 2, out)
            self.assertIn("already inside a relay", out)
        self.assertTrue(self.tool("hand_off", project=str(inside), task="A", to="codex")["isError"])
        self.fire("claude", cwd=str(inside))
        time.sleep(0.5)
        self.assertEqual((self.calls("claude"), self.calls("codex"), self.jobs(wait=False)), ([], [], []))

    def test_only_a_few_relays_at_once(self):
        folder = self.box / "cache" / "quota-relay" / "jobs"
        folder.mkdir(parents=True)
        for n in range(3):
            (folder / ("%d.json" % n)).write_text(json.dumps({"id": str(n), "state": "running", "started": time.time(), "pid": os.getpid(),
                                                              "from": "claude", "to": "codex", "prompt": "A"}))
        out = self.tool("hand_off", project=str(self.repo), task="A", to="codex")
        self.assertIn("already running", out["content"][0]["text"])
        self.assertEqual(self.calls("codex"), [])

    def test_install_and_uninstall_leave_the_rest_alone(self):
        mine = {"type": "command", "command": "say hi"}
        start = {"model": "opus", "hooks": {"StopFailure": [{"hooks": [mine]}], "Stop": [{"hooks": [mine]}]}}
        settings, hooks = self.box / ".claude" / "settings.json", self.box / ".codex" / "hooks.json"
        settings.parent.mkdir(exist_ok=True)
        settings.write_text(json.dumps(start))
        for _ in range(2):  # twice: installing again must not add a second hook
            code, out = self.relay("install")
            self.assertEqual(code, 0, out)
        data = json.loads(settings.read_text())
        self.assertEqual(len(data["hooks"]["StopFailure"]), 2)
        self.assertEqual(data["hooks"]["StopFailure"][1]["matcher"], "rate_limit")
        self.assertIn("hook codex", hooks.read_text())
        self.assertIn('"add"', (self.box / "codex.mcp").read_text())
        self.assertEqual(self.relay("uninstall")[0], 0)
        self.assertEqual(json.loads(settings.read_text()), start)
        self.assertEqual(json.loads(hooks.read_text()), {})

    def test_settings_behind_a_symlink(self):
        real = self.box / "dotfiles.json"
        real.write_text('{"model": "opus"}')
        (self.box / ".claude").mkdir()
        (self.box / ".claude" / "settings.json").symlink_to(real)
        self.assertEqual(self.relay("install")[0], 0)
        self.assertTrue((self.box / ".claude" / "settings.json").is_symlink())
        self.assertIn("StopFailure", real.read_text())

    def test_broken_settings_are_not_overwritten(self):
        settings = self.box / ".claude" / "settings.json"
        settings.parent.mkdir(exist_ok=True)
        settings.write_text("{ nope")
        self.assertEqual(self.relay("install")[0], 2)
        self.assertEqual(settings.read_text(), "{ nope")


class Edges(Case):
    def test_no_change_leaves_no_branch(self):
        code, out = self.relay("Look around", claude="idle")
        self.assertEqual(code, 0, out)
        self.assertIn("no file changed", out)
        self.assertEqual(self.branches(), [])

    def test_missing_agent(self):
        (self.bin / "claude").unlink()
        code, out = self.relay("A")
        self.assertEqual(code, 0, out)
        self.assertIn("claude is not installed", out)
        (self.bin / "codex").unlink()
        self.assertEqual(self.relay("A")[0], 2)

    def test_outside_a_repository(self):
        code, out = self.relay("A", cwd=self.box)
        self.assertEqual(code, 2)
        self.assertIn("inside a Git repository", out)

    def test_brief_reaches_both(self):
        (self.box / "brief.md").write_text("Use tabs.")
        self.relay("--claude", "A", "--codex", "B", "--brief", str(self.box / "brief.md"))
        for agent in ("claude", "codex"):
            self.assertIn("Use tabs.", self.calls(agent)[0]["prompt"])

    def test_a_closed_pipe_does_not_stop_the_work(self):
        line = "%s %s A | head -1" % (sys.executable, ROOT / "quota_relay.py")
        done = subprocess.run(line, shell=True, cwd=str(self.repo), env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertNotIn(b"Traceback", done.stderr)
        self.assertEqual(self.git("show", self.branches()[0] + ":claude.txt"), "claude")

    def test_bad_usage(self):
        self.assertEqual(self.relay()[0], 2)
        self.assertEqual(self.relay("A", "--claude", "B")[0], 2)

    def test_dry_run_starts_nothing(self):
        code, out = self.relay("A", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("claude -p", out)
        self.assertEqual((self.calls("claude"), self.branches()), ([], []))


if __name__ == "__main__":
    unittest.main()
