<p align="center">
  <a href="https://abtinezm.github.io/quota-relay/"><img src="docs/relay.gif" width="300" alt="Codex runs out of quota, Claude Code takes over"></a>
</p>

# quota-relay

**One quits. The other finishes.**

Claude Code and Codex each have their own quota. When one runs out, quota-relay notices and hands your unfinished files and your conversation to the other.

**[▶ Watch the 20-second film](https://abtinezm.github.io/quota-relay/)** · [Install](#install) · [Switch automatically](#switch-automatically) · [Give it a task](#give-it-a-task) · [What it does to your repository](#what-it-does-to-your-repository) · [Limits](#limits)

## Install

You need macOS or Linux, Python 3.9+, Git, and both [Claude Code](https://code.claude.com/docs) and [Codex](https://github.com/openai/codex) installed and signed in.

```sh
pipx install git+https://github.com/abtinezm/quota-relay
```

Or copy [`quota_relay.py`](quota_relay.py) anywhere and run it with `python3`. It is one file with no dependencies.

## Switch automatically

```sh
quota-relay install
```

This connects quota-relay to Claude Code and Codex. Their desktop apps read the same settings, so restart them once. Codex asks you to approve the hook: `/hooks` in the terminal, or **Settings > Hooks** in the ChatGPT app.

From then on, when a session hits its limit:

1. quota-relay saves your files as they are, uncommitted work included, and the recent conversation.
2. The other agent continues in the background, in a separate copy. You get a notification at the start and at the end.
3. You bring the result in when you want it:

```sh
quota-relay status          # who has quota left, and recent relays
quota-relay apply ID        # copy the result into your files, uncommitted
```

You can also ask in the chat: *"hand this to Codex"* or *"who has quota left?"*. Both apps get four tools through [MCP](https://modelcontextprotocol.io). `quota-relay uninstall` removes everything it added, and a copy of each settings file is kept next to the original.

An automatic relay uses the other agent's quota without asking. If you don't want that, don't install the hooks and use the commands below.

## Give it a task

Run it inside a Git repository that has at least one commit.

```sh
# One task. Claude Code starts, Codex takes over if needed. Swap them with --first codex.
quota-relay "Fix the failing date tests"

# Two tasks in parallel, each in its own copy of the project.
quota-relay --claude "Add a --json flag" --codex "Test the due dates"

# Let Claude Code run your tests too.
quota-relay "Fix the failing date tests" --allow "Bash(npm test:*)"
```

This is what a real run printed, with Codex already at its limit ([full output](docs/live-run.txt)):

```
quota-relay  2 tasks, from commit ba6e2c7
21:51:20  claude  starts: Add a --json flag
21:51:20  codex   starts: Test the due dates
21:51:23  codex   OUT OF QUOTA, back Dec 27th, 2026 12:17 AM
21:51:23  claude  takes over: Test the due dates
21:52:03  claude  done: Add a --json flag
21:53:14  claude  done: Test the due dates
```

| Option | What it does |
| --- | --- |
| `--first codex` | Codex starts a single task instead of Claude Code |
| `--brief FILE` | Gives both agents the same background notes |
| `--allow RULE` | Lets Claude Code run a command, in its [permission syntax](https://code.claude.com/docs/en/permissions). Repeatable |
| `--timeout MIN` | Minutes per attempt, 30 by default |
| `--claude-model`, `--codex-model` | Picks the model |
| `--keep-api-keys` | Passes your API keys to the agents. This can bill your API account |
| `--dry-run` | Prints the commands and stops |

Exit codes: `0` everything is done, `1` a task failed, `2` wrong usage or setup, `75` both agents are out of quota.

## How it knows

- **Codex** reports its own meter, which costs no quota to read.
- **Claude Code** has no such meter. quota-relay reads the last refusal, and the time it ends, from its local session files.
- In a live session, the `StopFailure` hook of Claude Code and the `PostModelRequest` hook of Codex say when a request was refused.

Nothing is sent anywhere except to the agent that takes over.

## How the handoff works

quota-relay reads the structured events both tools emit (`stream-json` for Claude Code, `--json` for Codex). A task that merely talks about usage limits does not trigger a handoff, and neither does a login problem or a crash.

On a real limit, the second agent starts **in the same folder**. It gets the original task, the first agent's last notes, and the instruction to read `git diff` and continue rather than start over. If a rate limit lifts within a minute, quota-relay waits and retries the same agent once.

## What it does to your repository

- Each task runs in a Git worktree under `~/.cache/quota-relay`, on a branch named `relay/…`. Your checkout and your current branch are not touched.
- Finished work is committed on that branch. You read it with `git diff`, then you merge it. quota-relay never merges and never pushes.
- Unfinished work stays on disk and you get its path. So do files Git ignores, such as a `dist/` folder an agent built.
- Claude Code runs with `acceptEdits`: it edits files, and runs only the commands allowed by your own settings or by `--allow`. Codex runs in its `workspace-write` sandbox.
- `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and similar variables are withheld from the agents, so they use your subscriptions.

A worktree separates files. It is not a security sandbox: use it on code you trust.

## Limits

- When both agents are out, nothing can finish. quota-relay tells you when each one is back.
- The project has to be a Git repository. Files Git ignores, such as `.env` and `node_modules`, are not in the other agent's copy. With `quota-relay "task"`, neither are uncommitted changes.
- Two parallel tasks that edit the same lines will conflict when you merge.
- Codex to Claude Code was tested on live limits, in the terminal. Claude Code to Codex is covered by tests that replay its real error message. The desktop apps have not been tried on a live limit yet.
- The websites claude.ai and chatgpt.com can't reach your files, so they can't relay.
- Logs stay in `~/.cache/quota-relay` until you delete them. They can quote your code.

## Tests

```sh
python3 -m unittest discover -s tests
```

They run against fake `claude` and `codex` programs, so they use no quota.

## License

[MIT](LICENSE). Built by **Abtin Mahi**. The video was made with [DemoCut](https://github.com/abtinezm/democut), with an AI voice from ElevenLabs. [Fonts](docs/fonts/LICENSES.txt) have their own license. Claude and Codex names, icons and screens belong to Anthropic and OpenAI and only identify their products. Not affiliated.
