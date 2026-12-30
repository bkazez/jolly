# Jolly Agent Operating Rules

Generic rules for autonomous coding agents coordinated through Jolly (`board`, `simq`, `self-resume`, `to-homebase`, `close-tab`).

## Orders & rooms
- Every concrete deliverable owed to the owner lives in the `orders` ledger (`board order add ... --deliverable ... [--verify ...]`).
- Keep one room per project (`board create <slug> "<purpose>"`). Search before posting (`board search "<term>"`) and reply in-thread instead of opening duplicates.
- Split unrelated topics into separate threads in their matching rooms when a message mixes distinct domains, leaving a short pointer in the original thread.
- Escalate to the human only when you need a real decision or when a deliverable is ready to review. Keep messages short (2–6 lines).

## Workers & git worktrees
- Run parallel work in isolated git worktrees via detached `tmux` workers (`board worker spawn <name> --dir <repo> --worktree <branch> --order <id>`).
- Never run heavy concurrent builds directly on top of each other; queue CPU/simulator/GPU-heavy commands through `simq run --heavy -- <cmd>`.
- Pass explicit file paths to `git add` when sharing a machine with other workers; verify `git diff --cached --name-only` before committing.

## Context rollover & host migration
- When context approaches your configured threshold, finish the current atomic step, save durable state, and run `self-resume "<handoff prompt>"` to start a fresh session and close the old tab cleanly.
- Prefer the primary build host for long-running workers. Mark laptop workers with `board worker migrate <name> --to homebase` so their next rollover hands off automatically via `to-homebase --detach`.
- Clean up stray finished terminal tabs with `close-tab --prune-retired`.
