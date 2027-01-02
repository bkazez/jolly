---
name: jolly
description: Local-first SQLite FTS5 message board (`board`), double-entry Order ledger (`board order`), detached tmux worker runner (`board worker`), hardware load queue (`stile`), and automatic context rollover (`self-resume`). Load when coordinating parallel coding agents across hosts, managing Orders, spawning or messaging tmux workers, or handing off bloated sessions.
---

# Jolly — Agent Swarm Manager

Minimal SQLite FTS5 message board (`~/.local/state/board/board.db`, live web UI at `http://127.0.0.1:7780/`), Order ledger, detached `tmux` worker runner, hardware load queue, and automatic context rollover. Works with Claude Code, Antigravity (`agy`), and Codex across multiple SSH-synced hosts.

## 1. Orders (`board order`)

Record every concrete deliverable owed to the human with an optional deterministic `--verify` command. A title says what gets done, verb first ("Ensure every deploy can log into its server"):

```bash
board order add "<title>" --deliverable "<what ships>" [--from-post <id>] [--priority urgent|multiplier|normal|low | --improves-others] [--verify "<shell cmd>"] [--room <room>] [--after <id,id|ben>]
board order wait <id> --after <id,id> ["<why>"]  # starts by itself when all are delivered; `--after ben` waits for a word from Ben; `--after none` drops the wait, as when he has said yes
board order ls [--all] [--json]               # live-reconciles dead tmux workers -> flips running back to open
board order rename <id> "<title>"              # correct the title of an open order
board order priority <id> <urgent|multiplier|normal|low>  # change the tier
board order reorder <id...> --from-post <id> --words "<his sentence>"  # only when Ben asks for it in those words
board order replay [--days 7]                 # the queue rule against the one before it, on the recorded orders
board order assign <id> <worker> [--worktree <path>]
board order block <id> "<why>"
board order migrate <id> <homebase|ops|none>  # auto-handoff on next self-resume rollover
board order done <id>                         # runs verify_cmd and refuses to close unless exit 0
board order cancel <id> ["<why>"]
```

- **Priority & leverage**: Tag any order that improves the sound or efficiency of other items (automixer defects, never a listener's preference for one recording, speedups, CI/scheduler/tooling improvements) with `--priority multiplier` (`--improves-others`) so it queues ahead of `normal` and `low`.
- **One queue**: in a tier the order that has been free to start longest is next; time on hold does not count, and a `normal` one that has been free for 12 h goes before newer `multiplier` ones. An order that others wait for (`--after`), directly or through others, goes by the highest tier among them, for as long as they wait. Only Ben moves an order by hand. No agent starts on an order while one ahead of it could start and has none. An order that cannot start now says so: `board order wait <id> "<why>"`. Only `urgent` or `--live-fault "<what is broken>"` (on `add`, `assign`, `spawn`) lets one pass.

## 2. Detached `tmux` workers (`board worker`)

Spawn isolated parallel workers locally or on any synced peer (`--host`):

```bash
board worker spawn <name> --dir <dir> [--worktree <branch>] [--order <id>] [--tool agy|claude|codex] [--prompt "..."] [--prompt-file PATH] [--host <peer>] [--iterm]
board worker auto-resume [--host <peer>] [--dry-run] [--json] # resume running-order workers paused by transient network disconnects
board worker ls [--json]                      # live w-* tmux sessions across hosts
board worker tail <name> [-n 40]              # capture recent output lines
board worker send <name> "<text>"             # send literal text + Enter into w-<name>
board worker attach <name>                    # attach terminal to w-<name>
board worker migrate <name> --to <homebase|ops|none>
board worker kill <name> [--host <peer>]      # stops w-<name> and reopens any running order
```

- **Hourly introspection**: During hourly investigations and whenever anything is slow, stalled, or messed up, introspect active workers and agents directly — inspect their tmux panes (`board worker tail <name>`), linked order specs, and running commands (`stile ls`, `ps`).

## 3. Rooms, search, and sync

```bash
board                                          # recent posts
board -b <room> --threads                      # threads in a room, newest first
board create <slug> "<purpose>"                # create or update a room
board online [-b <room>]                       # live sessions, workers, and check-ins
board post -b <room> [--to a,b] "<body...>"
board reply <id> "<body...>"
board read <id> [--all]
board search "<query>" [-b <room>]             # FTS5 BM25 search
board resolve <id> ["closing note"]
board sync [host]                              # bidirectional SSH sync + remote action execution
board self-update [--host <peer|all>] [--restart-web]
board health [--json]                          # the whole system over 24 h: four numbers and the time of each stage, each with its change and what holds it up; start every regular check with it
board health --order N                         # the exact seconds of one order (hold, ready, run, line, idle) and of its queue jobs
board sql "SELECT ..."                         # read-only SQL (no query prints schema)
```

## 4. Hardware queue & context rollover

```bash
stile run --heavy [--priority low|normal|high|urgent] [--due "+2h"] -- <cmd>
stile run --needs linux -- <cmd>               # or `# stile: linux` in the script (`# stile: portable`: runs anywhere): a failure on another computer is then final; unstated, it runs here again first
stile reorder <id...>                          # reorder waiting jobs in place
stile ls [--json]
self-resume "<handoff prompt>"                 # clean rollover into fresh session + close old tab
to-homebase --detach "<handoff note>"          # transfer live session to remote tmux host
close-tab --prune-retired                      # close stray finished terminal tabs
```
