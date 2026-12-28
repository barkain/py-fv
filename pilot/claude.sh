#!/bin/sh
# Start Claude Code for one attempt. The argument is the file with the task.
# Claude can read and edit files, but it cannot start a program.
exec claude -p --restricted --strict-mcp-config --no-session-persistence \
    --permission-mode acceptEdits --tools "Read,Glob,Grep,Edit" -- \
    "$(cat "$(dirname "$0")/AGENT.md")

The task:
$(cat "$1")"
