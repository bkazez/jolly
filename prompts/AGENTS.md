# Jolly Agent Operating Rules

Generic rules for autonomous coding agents coordinated through Jolly (`board`, `stile`, `self-resume`, `to-homebase`, `close-tab`).

## Orders & rooms
- Write to another agent (`board worker send <name> "..."`) or to the overlord (`board worker send overlord "..."`) whenever that helps, on any computer.
- Every concrete deliverable owed to the owner lives in the `orders` ledger (`board order add ... --deliverable ... [--priority urgent|multiplier|normal|low | --improves-others] [--verify ...]`). `urgent` needs the owner's own words ranking it (`--from-post ID --words "<that sentence>"`); otherwise leave the priority out. In its tier the order that has been free to start longest is next, so a new one waits its turn, whatever kind of work it is; one that others wait for (`--after`) goes by the highest tier among them; only those words or `--live-fault "<what is broken>"` let it start sooner.
- Tag any order that improves the sound or efficiency of other items (automixer defects, never a listener's preference for one recording, performance speedups, CI/scheduler/tooling improvements) with `--priority multiplier` (`--improves-others`) so it queues ahead of `normal` and `low`.
- Keep one room per project (`board create <slug> "<purpose>"`). Search before posting (`board search "<term>"`) and reply in-thread instead of opening duplicates.
- Split unrelated topics into separate threads in their matching rooms when a message mixes distinct domains, leaving a short pointer in the original thread.
- Escalate to the human only when you need a real decision or when a deliverable is ready to review. Keep messages short (2–6 lines).
- The title of an order, a `stile` job or a ticket says what gets done, verb first: "Ensure every deploy can log into its server", never the state or the topic.

## Workers & git worktrees
- Run parallel work in isolated git worktrees via detached `tmux` workers (`board worker spawn <name> --dir <repo> --worktree <branch> --order <id>`).
- Start every hourly check with `board health`: four numbers for the whole system and the time jobs spend on hold, waiting for a first pickup, running, in line and idle, each over 24 h with its change against the day before. No value is good enough: work on what got worse and on the stage that takes the most time, starting with the job or question named there.
- During hourly coordinator/overlord checks and whenever anything looks slow, stalled, or messed up, introspect active workers and agents directly — check their tmux panes (`board worker tail`), linked order specs, and running commands (`stile ls`, `ps`) instead of guessing from summary status lines.
- Never run heavy concurrent builds directly on top of each other; queue CPU/simulator/GPU-heavy commands through `stile run --heavy -- <cmd>`.
- Pass explicit file paths to `git add` when sharing a machine with other workers; verify `git diff --cached --name-only` before committing.

## Context rollover & host migration
- When context approaches your configured threshold, finish the current atomic step, save durable state, and run `self-resume "<handoff prompt>"` to start a fresh session and close the old tab cleanly.
- Prefer the primary build host for long-running workers. Mark laptop workers with `board worker migrate <name> --to homebase` so their next rollover hands off automatically via `to-homebase --detach`.
- Clean up stray finished terminal tabs with `close-tab --prune-retired`.
