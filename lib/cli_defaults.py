"""Values the `board` command line needs to build its option list. They live here, in a module that imports nothing,
so that a simple command does not load attention, mix_showcase, watchdog or worker_launch (each pulls in more) just to read one."""

SPAWN_TOOLS = ("agy", "claude", "codex")
VALID_PRIORITIES = ("urgent", "normal", "low")
DEFAULT_SHOWCASE_SLUG = "before-after"
DEFAULT_BEN_UNANSWERED_MIN = 5.0
DEFAULT_CI_STAGE_A_BUDGET_S = 120.0
VALID_KINDS = (
    "decision",
    "audio_review",
    "mix_sentinel",
    "share_review",
    "approval",
    "question",
    "travel",
    "venture",
)
