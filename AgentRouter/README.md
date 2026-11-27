# Agent Router — Claude Code + Codex

A local-only dashboard and conservative task picker. Separate from the KDE widget. The widget remains unchanged.

## Run

Requires Python 3 (standard library only), plus the Claude Code and/or Codex CLIs.

    python3 app.py                    # http://127.0.0.1:8765
    python3 route_task.py 'your task' # preview choice
    python3 route_task.py 'your task' --execute # run selected CLI
    python3 -m unittest discover -s tests -v

The dashboard binds to 127.0.0.1, refreshes every 15 seconds, and shows installed CLIs, separate token totals, current activity, quota data and a task choice. It doesn't show prompt text or launch tasks. The CLI router only launches with explicit --execute, without a shell, in the current directory.

## Limit policy

Codex rollout transcripts can contain rate_limits.primary and secondary used_percent plus reset times. Only readings less than 15 minutes old in an unexpired window count. The tightest (highest used) window is compared. Claude Code transcripts do not provide remaining subscription quota; token totals must not be treated as quota percentages.

The dashboard lets you enter CLI-reported usage percent and reset time for either provider. Manual readings expire after 15 minutes or at reset; they are labeled manual and stored in ~/.config/agent-usage-router/limits.json with mode 0600. If both CLIs are installed, both must have fresh readings. The app selects the CLI with more headroom in its tightest window; ties select Claude. If only one is installed, it chooses that CLI as an availability-only choice. If readings are missing or stale for either installed CLI, there is no safe pick and the router refuses to execute.

State and snapshots live in ~/.cache/agent-usage-router/. It reads local ~/.claude/projects/**/*.jsonl and ~/.codex/sessions/**/*.jsonl. No network calls or credential access. CLI dispatch happens only when asked with --execute.

## Known gaps

This first app is not a background task scheduler or an OpenClaw router. It does not estimate a task's cost or compare model quality. Long tool calls can look waiting because transcripts are quiet. Codex rollout format may change. The dashboard is local-only; do not expose its port remotely without authentication.
