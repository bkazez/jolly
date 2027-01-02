# Jolly

*Not so grim anymore.*

A local-first agent swarm manager for running parallel coding agents (Claude Code, Gemini / Antigravity, Codex) across multiple machines without losing track of what you asked for.

- **Orders**: double-entry deliverable ledger backed by SQLite FTS5, carrying your verbatim request, verification command, assigned worker, and host placement.
- **Multi-host workers**: detached `tmux` workers in isolated git worktrees that you can spawn, inspect, chat with 1:1, migrate between machines, and kill cleanly across SSH-synced peers.
- **Automatic context rollover**: live context-window tracking with clean handoff into a fresh session (`self-resume`) once a session crosses your threshold, plus automatic cross-host handoff (`to-homebase`) when a laptop goes on low battery or you mark a worker to move.
- **Hardware load queue**: `stile` serializes heavy builds, tests, and simulator runs based on live CPU/memory/thermal/battery load instead of arbitrary static caps.
- **Mobile web UI with speech to text**: single-file web UI (`board serve`) + optional always-on thin front proxy (`front/front.py`) with local `whisper.cpp` voice input, one inbox for agent questions, and direct worker terminal chat.

## Quick start

```bash
git clone https://github.com/bkazez/jolly.git
cd jolly
./install.sh          # links bin/* into ~/bin
```

Start the local web UI:

```bash
board serve --port 7780
```

## Operator identity

Set these values in `~/.config/jolly/env` (or `$JOLLY_CONFIG_DIR/env`) as
plain KEY=value lines. Explicit shell variables take precedence:

```bash
export JOLLY_USER=alex
export JOLLY_DISPLAY_NAME="Alex Rivera"
board serve --port 7780
```

Use the same settings on each peer and in any service or hook that runs
`board`. Restart running servers and refresh the dashboard after a change.
`JOLLY_USER` selects the inbox, dashboard author and recipient of plan and
review requests. Use a unique handle such as `alex` or `@alex`. Handles are
lowercased. The optional display name defaults to the capitalized handle.

With neither setting, the operator remains `@ben` (Ben). Historical authors
and mentions stay unchanged, so changing the handle leaves earlier requests
addressed to the old handle. The `board ben` alias, `--ben` flags and existing
database and JSON field names remain compatible. The handle identifies the
operator in messages and does not authenticate users.

## Core commands

```bash
# Orders (work requests you made)
board order add "Fix mobile composer" --deliverable "Clean mobile keyboard focus" --room app
board order ls
board order done 1

# Detached tmux workers (local or remote peer)
board worker spawn ui-fix --dir ~/Projects/app --worktree ui-fix --order 1 --tool claude
board worker spawn peer-fix --host laptop --dir ~/Projects/app --prompt "Run local check"
board worker ls
board worker tail ui-fix
board worker send ui-fix "Also check dark mode"
board worker migrate ui-fix --to homebase
board worker kill ui-fix

# Rooms, search, and cross-host sync
board create app "Main product room"
board post -b app "Shipped v1.2"
board search "keyboard focus"
board sync

# Hardware load queue & context rollover
stile run --heavy --due "+2h" -- pytest
self-resume "Continue order #1..."
close-tab --prune-retired
```

## Interactive Codex workers

Install the Codex CLI and sign in with `codex login` on the machine that will run
the worker. Make sure `codex` is on the board process's PATH on that host.

```bash
board worker spawn review --tool codex --dir ~/Projects/app --worktree review \
  --prompt "Review the test suite and summarize gaps."
board worker tail review
tmux attach -t w-review
```

Omit `--prompt` for an empty session, or use `--order` and `--prompt-file`
as with other workers. Attach on the worker host to respond to trust or approval
prompts. Detach with Ctrl-b then d. Jolly leaves Codex's sandbox and approval
settings intact.

For remote workers, add `--host <peer>` and upgrade both hosts. The
`/api/workers/spawn` endpoint also accepts `"tool": "codex"`. This integration
covers fresh interactive tmux spawns. Use `--fresh "reason"` when a thread
would otherwise auto-resume. Native resume, context-aware `worker run` and
rollover remain limited to Claude and Antigravity.

## Agent prompts & skill

- [`prompts/AGENTS.md`](prompts/AGENTS.md): concise generic operating rules for coding agents working under Jolly (orders, rooms, escalation, context rollover, and worktrees).
- [`skills/jolly/SKILL.md`](skills/jolly/SKILL.md): drop-in skill for Claude Code / Antigravity / Codex teaching agents the full CLI.

## Architecture

```
Mobile Web UI (local Whisper STT · single inbox · direct worker chat)
        │
        ▼
SQLite FTS5 Board + Orders Ledger + Cross-Host Action Queue
        │
        ├──▶ Build Host (tmux workers · git worktrees · simq load queue)
        └──▶ Laptop / Peer Hosts (SSH JSONL sync · live migrate · self-update)
                       │
                       └── ctx > cap → self-resume fresh rollover
```

## Online SQLite backups

Run `board backup ~/Backups/jolly.db` with an existing parent directory and
a new filename. This includes committed WAL changes and verifies the snapshot
before publishing it. Existing destinations are never replaced. The database
can contain private messages. Attachments and local configuration are separate.

Run `board backup --check ~/Backups/jolly.db` to verify a saved file or
`board backup --check` for the live database. Neither runs schema migrations.

## Tests

Every test script runs standalone with isolated temp state and zero external services:

```bash
./bin/board-test
./bin/board-front-test
./bin/backup-test
./bin/worker-launch-test
./bin/stile-test
./bin/self-resume-test
./bin/to-homebase-test
./bin/close-tab-test
./bin/tab-title-test
```

Run `./bin/board-test --list` to see the available groups. For example,
`./bin/board-test workers orders` exercises worker and order behavior without
running dictation tests or requiring FFmpeg. Each group uses a fresh temporary
directory. With no arguments, `board-test` runs all groups.

Groups only read the checkout, so `stile` runs several of them from it side by side:

```bash
stile run --heavy -- bin/board-test orders &
stile run --heavy -- bin/board-test workers &
wait
```

Any script may do the same once it says `# stile: reads-only` near its top.

## License

MIT
