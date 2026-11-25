# `.env` writes through the Bash tool bypassed the hook (2026-11)

**Status:** Fixed (2026-11-25). `.claude/hooks/block_env_bash_write.sh` is a new `PreToolUse` hook
on `Bash`.

## What was wrong
`.claude/hooks/block_env_write.sh` (`PreToolUse` on `Edit|Write`) denies writes to a file whose
basename is exactly `.env` (`.env.example`, `foo.env` are allowed). It never sees the Bash tool, so
`echo X >> .env`, `tee .env`, `sed -i ... .env`, `cp foo .env`, `mv x .env`, `printf > ./.env` and
`cat > .env <<EOF` all went through.

## Fix
`block_env_bash_write.sh` runs next to `git_bash_guard.sh` on the `Bash` matcher (timeout 10). It
uses the same path policy and the same deny output. It denies:

- output redirections to `.env`: `>`, `>>`, `>|`, `&>`, `>&`, `N>`, with or without spaces;
- `tee .env`;
- `sed -i` / `--in-place` and `perl -i` with a `.env` argument;
- `cp`/`install`/`ln`/`rsync`/`scp`/`ditto`/`mv` with `.env` as the destination, or with a `.env`
  source copied into a directory-looking destination (`.`, `..`, `x/`, `~`) or `-t DIR`;
- `mv`/`rm`/`unlink`/`truncate`/`shred` with any `.env` argument;
- `dd of=.env`.

It looks through `sudo`, `env`, `xargs`, `command`, `exec`, `nohup`, `time`, `nice`, `{` and `!`, and
checks every line and every `;`/`&&`/`|`/subshell segment. Reads stay allowed: `cat .env`,
`grep X .env`, `source .env`, `sed -n 1p .env`, `cp .env /tmp/x`, `diff .env .env.example`,
`wc -l < .env`.

## Limits (it is a heuristic, not a shell parser)
- Quotes are dropped before matching, so a quoted literal such as `echo ">.env"` is denied too.
  That error is on the safe side.
- A write from inside an interpreter (`python -c "open('.env','w')"`, a here-doc fed to `python -`)
  or through `$VAR` indirection is not caught.
- It is bash 3.2 compatible (no arrays, globbing off), and
  `tests/test_claude_hook_guards.py::test_hook_scripts_parse_and_avoid_bash4_constructs` lints it.

## Tests
`tests/test_claude_hook_guards.py::ENV_BASH_CASES` holds 61 commands (38 denied, 23 allowed). Each is
run against the real hook with and without a trailing newline on the JSON.
`test_block_env_bash_write_is_wired_on_bash` checks the wiring.
