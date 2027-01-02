"""The login every agent on a Linux computer starts with: the shared token, read from the credentials store."""
from __future__ import annotations

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"

# Shell that exports the token unless one is already set; never prints it, succeeds when the file is absent.
LINUX_LOGIN_SH = (
    f'if [ -z "${{{TOKEN_ENV}:-}}" ] && [ -r "$HOME/Projects/credentials/shared/claude-code-oauth-token.txt" ]; then '
    f'export {TOKEN_ENV}="$(tr -d "\\r\\n" < "$HOME/Projects/credentials/shared/claude-code-oauth-token.txt")"; fi'
)
