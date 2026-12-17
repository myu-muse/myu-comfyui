#!/usr/bin/env bash
# launch_detached.sh -- start a long-lived command so that the CALLING
# channel (typically an SSH exec call through the RunPod proxy) closes
# immediately.
#
# Why this exists (2026-12-16, ayaka-duo-set incident): an SSH channel
# closes only when BOTH conditions hold:
#   (1) the session process sshd spawned has exited, AND
#   (2) every pipe FD sshd created for the channel has reached EOF,
#       i.e. no process anywhere still holds a write end.
# setsid + </dev/null >/dev/null 2>&1 alone violated (2) often enough
# to hang a launch call for ~40 min (about $0.59 of idle Pod time):
# the daemon, or the launching shell itself, kept a pipe FD alive.
# A pure `exec` into the daemon would violate (1) instead: the daemon
# becomes the session process and the caller waits for its whole
# lifetime. So this launcher does full daemonisation hygiene and then
# FORKS the target off and EXITS -- no launcher shell remains in the
# daemon's tree at all:
#
#   1. close ALL inherited FDs >= 3 (pipes, sockets, files)
#   2. stdin  <- /dev/null
#   3. stdout/stderr -> a log file (or /dev/null)
#   4. setsid <command> &  -- the target starts in a fresh session
#      with only the rewired FDs; this shell then exits at once.
#
# Usage:
#   launch_detached.sh <log-path|-> <command> [args...]
#
#   <log-path>  file that receives the command's stdout+stderr
#               ("-" or empty = /dev/null)
#
# Typical SSH launch (PTY-less, batch mode, local timeout as backstop):
#   timeout 60 ssh -T -o BatchMode=yes <pod> \
#     'FIN_WORK_DIR=... ~/pipeline-tools/launch_detached.sh \
#        /workspace/<sess>_out/finish_server.log \
#        python3 ~/pipeline-tools/finish_server.py'
#
# After launching, verify startup via the daemon's own ready signal
# (for finish_server.py: fin_state/heartbeat.json / FIN_SERVER_READY
# line in the log) -- never by waiting for the launching call -- and
# check /proc/<daemon-pid>/fd holds no pipe (see runbook checklist).
set -u

LOG="${1:-}"
if [ $# -ge 1 ]; then shift; fi
if [ $# -lt 1 ]; then
  echo "usage: launch_detached.sh <log-path|-> <command> [args...]" >&2
  exit 2
fi

# 1. Close every inherited FD >= 3. The glob is fully expanded before
#    the loop body runs, so closing FDs while iterating is safe.
if [ -d /proc/self/fd ]; then
  for fdpath in /proc/self/fd/*; do
    n="${fdpath##*/}"
    case "$n" in
      *[!0-9]*|'') continue ;;
    esac
    if [ "$n" -ge 3 ]; then
      eval "exec ${n}>&-" 2>/dev/null || true
    fi
  done
else
  # Fallback for systems without /proc: brute-force a sane range.
  for n in $(seq 3 64); do
    eval "exec ${n}>&-" 2>/dev/null || true
  done
fi

# 2+3. Rewire the standard trio BEFORE forking, so the daemon is born
#      holding only these. Create the log directory first: a missing
#      log dir made the redirect fail noisily while the daemon itself
#      had actually started, which once tricked an operator into
#      starting the finishing server twice (sakura-cosplay-set).
exec </dev/null
if [ -z "$LOG" ] || [ "$LOG" = "-" ]; then
  exec >/dev/null 2>&1
else
  mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
  exec >>"$LOG" 2>&1
fi

# 4. Fork the target into a fresh session and exit immediately. The
#    daemon is orphaned to init; the caller's session process (this
#    script) is gone, and no pipe FD survives anywhere.
setsid "$@" &
exit 0
