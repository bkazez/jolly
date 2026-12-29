# Bundled scheduler integrations

Jolly enables both providers by default. Select a subset in the existing
`~/.config/jolly/env` (or `$JOLLY_CONFIG_DIR/env`):

```sh
JOLLY_PLUGINS=project-focus
```

Set `JOLLY_PLUGINS=` to disable both. Explicit environment variables win.
Restart running processes after editing the file. Temporary BOARD_DB and
SIMQ_DIR runs skip the local file unless JOLLY_CONFIG_DIR is set explicitly.
JOLLY_NO_CONFIG=1 skips the file too.

* **project-focus** supplies the board load notice and the scheduler's focus
  tie-break. It runs the existing local manager with `--of CWD`. BOARD_MANAGE
  and SIMQ_MANAGE override the manager path for each caller.
* **session-profile** supplies historical wait and run estimates and records
  completions. SIMQ_SESSION_PROFILE may point to a trusted local Python
  profiler. Leave it unset to use the existing installation path.

These integrations are advisory. Failed lookups warn on stderr and leave
the scheduler's ordinary limits and priorities in place. The scheduler
retains ownership of admission and offloading.

Only bundled names in lib/jolly_plugins.py can register callbacks. To add
a provider, add plugins/NAME/plugin.py with a register(registry) function
and extend the allowlist. Project directories and synced data cannot supply
plugin paths. Run ./bin/plugin-test to verify configuration and fallback.
