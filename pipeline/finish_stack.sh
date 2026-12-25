#!/usr/bin/env bash
# finish_stack.sh -- canonical launcher for the resident finishing stack
# (2026-12-17). One call at session SETUP time (phase 1) starts BOTH
# halves of the finishing stack, so they idle safely until verdicts land:
#
#   Pod side   finish_server.py as a supervisord session program
#              (v0.1.5+ image: /run/supervisor/session.d/finish_server.conf
#              generated from deploy_manifest.json's supervisor_program
#              section, then supervisorctl reread/update/start).
#              Pre-v0.1.5 images can use --mode detached
#              (launch_detached.sh, the old way).
#   Local side stream_orchestrator.py under orchestrator_service.sh
#              (session-resident background process since 2026-12-22;
#              the systemd unit form was retired -- see README).
#              It watches verdicts.json, which
#              phase 1 initializes to {"done": false}; with no verdicts
#              it touches nothing.
#   Closer     close_session.py under close_executor_service.sh. It
#              blocks in the closing gate and executes the close
#              itself on the double condition (signal=all_done AND
#              finals re-verified): Terminate -> pod-list check ->
#              registry delete -> album copies -> close_report.json.
#              Phase 2's LLM role is gone; the parent only reads
#              close_report.json and reports/registers.
#
# Why this exists: rina-santa-test (2026-12-17) exposed a ~4.2 min gap
# between "QC done" and "finishing starts" because the phase-2 operator
# was only spawned after QC and its startup (plus the Pod-side server
# launch) sat on the critical path, billing the Pod the whole time.
# The panel decision (Gemini/Groq, user-approved) was (ii) start the
# residents at setup + (iii) let the file (verdicts.json) trigger the
# work. Phase 2's role shrinks to closing only (see
# TEMPLATE-phase2.md). This script is the single canonical entry point
# for that startup; do not hand-roll the sequence per session.
#
# Usage:
#   finish_stack.sh <session_dir> [start] [--mode supervisor|detached]
#   finish_stack.sh <session_dir> status
#   finish_stack.sh <session_dir> stop
#   finish_stack.sh <session_dir> render-conf   (print the .conf, no Pod)
#   finish_stack.sh <session_dir> render-timer-conf
#                               (print the Pod-side self-termination
#                               timer's .conf, no Pod; start places and
#                               starts BOTH supervisor programs in
#                               supervisor mode, 2026-12-21)
#   finish_stack.sh <session_dir> deploy        (idempotently place
#                               everything deploy_manifest.json declares:
#                               local shims + Pod-side files; see
#                               deploy_manifest.py)
#   finish_stack.sh <session_dir> verify        (finish-side preflight:
#                               every manifest item checked, exit 0 only
#                               when ALL GREEN; phase 1 must not proceed
#                               past setup on a red result)
#
# Placement (2026-12-17, stages 1+2 of the placement-omission
# countermeasures; stage 3 = image bundling landed with v0.1.6):
# WHAT must be placed is declared in deploy_manifest.json (the
# canonical manifest); deploy_manifest.py performs placement and
# verification. This script keeps its OWN list of required component
# ids (STACK_REQUIRED_IDS below) and start / deploy / verify refuse
# to run when the manifest does not cover it -- the double guard
# that surfaces a leaked or stale manifest as a hard error at setup
# time instead of a mid-session failure. Since stage 3, the stable
# components (finish_server.py, launch_detached.sh, the deploy
# tooling) are image-bundled at /opt/pipeline/ and verify-only in
# the manifest, and the supervisor conf is generated from the
# manifest's supervisor_program section (render_conf delegates to
# deploy_manifest.py).
#
# Configuration comes from <session_dir>/stream_config.json -> "pod":
#   remote_session   -> FIN_WORK_DIR   (required)
#   remote_out       -> FIN_OUT_DIR    (default <work>_out)
#   remote_final_dir -> FIN_FINAL_DIR  (default <work>_final)
#   fin_queue_dir    -> FIN_QUEUE_DIR  (default <work>/fin_queue)
#   fin_runner_set   -> FIN_RUNNER_SET (default <work>/runner_set.py)
#   fin_server_path                 (default /opt/pipeline/finish_server.py;
#                               image-bundled since v0.1.6 -- see
#                               deploy_manifest.json stage 3)
#   fin_python / venv_python        (default python3)
#   fin_supervisorctl               (default /opt/venv/bin/supervisorctl;
#                               a bare "supervisorctl" is NOT on the SSH
#                               default PATH on the Pod -- the first
#                               sae-yukimi-onsen start failed for this)
#   launch_detached_path            (default /opt/pipeline/launch_detached.sh;
#                               image-bundled since v0.1.6)
#   ssh_dest / ssh_port / ssh_identity / ssh_proxy_command
#       (same keys pod_transfer.sh reads; env POD_SSH_* wins)
#
# Overrides (tests / unusual sessions):
#   FINISH_STACK_SSH_BIN        ssh binary        (default ssh)
#   FINISH_STACK_TRANSFER       transfer tool     (default sibling
#                               pod_transfer.sh; called with
#                               POD_TRANSFER_CONFIG=<stream_config.json>)
#   FINISH_STACK_ORCHESTRATOR_SERVICE             (default sibling
#                               orchestrator_service.sh)
#   FINISH_STACK_CLOSE_SERVICE  close executor launcher (default
#                               sibling close_executor_service.sh)
#   FINISH_STACK_SSH_TIMEOUT    per-call local timeout sec (default 60)
#   FINISH_STACK_HEARTBEAT_WAIT_SEC              (default 45)
#
# Launch discipline (same as finish_server.py's): every ssh call is
# PTY-less + BatchMode and capped by a LOCAL timeout; startup is
# verified by fin_state/heartbeat.json freshness, never by waiting for
# a launching call to return.
#
# Exit codes: 0 ok / 1 runtime failure (stack not confirmed up) /
#             2 usage or config error (nothing was launched).
# The last line of stdout on start/status is a machine-readable
# FINISH_STACK_RESULT {...} JSON object.
set -u

PROG="finish_stack"
TOOLS="$(cd "$(dirname "$0")" && pwd)"

# This script's OWN list of the component ids it needs placed and
# verified (the double guard; deploy_manifest.py cross-checks it
# against deploy_manifest.json on start/deploy/verify). Keep this in
# sync with reality on THIS side; a mismatch is supposed to be loud.
STACK_REQUIRED_IDS="finish_server_py launch_detached_sh supervisor_conf runner_set_py finish_server_service shim_podscp shim_podscp_get shim_podssh stream_config image_deploy_manifest image_deploy_driver image_finish_stack pod_selftimer_py supervisor_conf_timer selftimer_service ipadapter_plus_node ipadapter_plus_sdxl_model clip_vision_vith_model"

err() { echo "${PROG}: ERROR: $*" >&2; }
die2() { err "$*"; exit 2; }
die1() { err "$*"; exit 1; }

# ------------------------------------------------------------------ args
SESSION_DIR="${1:-}"
MODE_CMD="${2:-start}"
STACK_MODE="supervisor"
for a in "$@"; do
  case "$a" in
    --mode) : ;;
    --mode=*) STACK_MODE="${a#--mode=}" ;;
  esac
done
# also accept "--mode X" (two-token form)
_prev=""
for a in "$@"; do
  if [ "$_prev" = "--mode" ]; then STACK_MODE="$a"; fi
  _prev="$a"
done
case "$MODE_CMD" in
  start|status|stop|render-conf|render-timer-conf|deploy|verify) : ;;
  --mode|--mode=*) MODE_CMD="start" ;;
  *) die2 "unknown command: $MODE_CMD (expected start|status|stop|render-conf|render-timer-conf|deploy|verify)" ;;
esac
case "$STACK_MODE" in
  supervisor|detached) : ;;
  *) die2 "--mode must be supervisor or detached (got: $STACK_MODE)" ;;
esac
[ -n "$SESSION_DIR" ] || die2 "usage: finish_stack.sh <session_dir> [start|status|stop|render-conf|deploy|verify] [--mode supervisor|detached]"
[ -d "$SESSION_DIR" ] || die2 "session dir not found: $SESSION_DIR"
SESSION_DIR="$(cd "$SESSION_DIR" && pwd)"
CONFIG="$SESSION_DIR/stream_config.json"
[ -f "$CONFIG" ] || die2 "missing stream_config.json in $SESSION_DIR"

SSH_BIN="${FINISH_STACK_SSH_BIN:-ssh}"
TRANSFER="${FINISH_STACK_TRANSFER:-$TOOLS/pod_transfer.sh}"
ORCH_SERVICE="${FINISH_STACK_ORCHESTRATOR_SERVICE:-$TOOLS/orchestrator_service.sh}"
CLOSE_SERVICE="${FINISH_STACK_CLOSE_SERVICE:-$TOOLS/close_executor_service.sh}"
SSH_TIMEOUT="${FINISH_STACK_SSH_TIMEOUT:-60}"
HEARTBEAT_WAIT_SEC="${FINISH_STACK_HEARTBEAT_WAIT_SEC:-45}"

# ---------------------------------------------------------------- config
# python3 prints KEY<TAB>VALUE lines for the pod block (+ env POD_SSH_*).
cfg_lines="$(python3 - "$CONFIG" <<'PYEOF'
import json, os, sys
try:
    with open(sys.argv[1]) as f:
        cfg = json.load(f)
except Exception as e:
    sys.stderr.write("config parse failed: %s\n" % e)
    sys.exit(1)
pod = cfg.get("pod") or {}
work = pod.get("remote_session") or ""
vals = {
    "FIN_WORK_DIR": work,
    "FIN_OUT_DIR": pod.get("remote_out") or (work + "_out" if work else ""),
    "FIN_FINAL_DIR": pod.get("remote_final_dir") or (work + "_final" if work else ""),
    "FIN_QUEUE_DIR": pod.get("fin_queue_dir") or (work + "/fin_queue" if work else ""),
    "FIN_RUNNER_SET": pod.get("fin_runner_set") or (work + "/runner_set.py" if work else ""),
    "FIN_SERVER_PATH": pod.get("fin_server_path") or "/opt/pipeline/finish_server.py",
    "FIN_PYTHON": pod.get("fin_python") or pod.get("venv_python") or "python3",
    "FIN_SUPERVISORCTL": pod.get("fin_supervisorctl") or "/opt/venv/bin/supervisorctl",
    "LAUNCH_DETACHED_PATH": pod.get("launch_detached_path") or "/opt/pipeline/launch_detached.sh",
    "SSH_DEST": os.environ.get("POD_SSH_DEST") or pod.get("ssh_dest") or "",
    "SSH_PORT": os.environ.get("POD_SSH_PORT") or (str(pod.get("ssh_port")) if pod.get("ssh_port") else ""),
    "SSH_IDENTITY": os.environ.get("POD_SSH_IDENTITY") or pod.get("ssh_identity") or "",
    "SSH_PROXY_COMMAND": os.environ.get("POD_SSH_PROXY_COMMAND") or pod.get("ssh_proxy_command") or "",
}
for k, v in vals.items():
    print("%s\t%s" % (k, v if v is not None else ""))
PYEOF
)" || die2 "could not parse stream_config.json: $CONFIG"
while IFS="$(printf '\t')" read -r k v; do
  case "$k" in
    FIN_WORK_DIR|FIN_OUT_DIR|FIN_FINAL_DIR|FIN_QUEUE_DIR|FIN_RUNNER_SET|\
    FIN_SERVER_PATH|FIN_PYTHON|FIN_SUPERVISORCTL|LAUNCH_DETACHED_PATH|\
    SSH_DEST|SSH_PORT|SSH_IDENTITY|SSH_PROXY_COMMAND)
      printf -v "$k" '%s' "$v" ;;
  esac
done <<EOF
$cfg_lines
EOF

[ -n "$FIN_WORK_DIR" ] || die2 "stream_config.json pod.remote_session is not set (needed as FIN_WORK_DIR)"
case "$SSH_DEST" in
  *@*) : ;;
  *) die2 "ssh_dest must be user@host (got: '${SSH_DEST:-<unset>}'; the endpoint is resolved by session_launch from the Pod ID and passed as POD_SSH_DEST -- run via the launcher, or set POD_SSH_DEST/POD_SSH_PORT; stream_config's pod.ssh_dest is only a legacy fallback)" ;;
esac
case "$SSH_DEST" in
  *@*:*) die2 "ssh_dest must not contain ':' (port goes in ssh_port)" ;;
esac
for p in "$FIN_WORK_DIR" "$FIN_OUT_DIR" "$FIN_FINAL_DIR" "$FIN_QUEUE_DIR" "$FIN_RUNNER_SET" "$FIN_SERVER_PATH"; do
  case "$p" in
    /*) : ;;
    *) die2 "Pod paths must be absolute (got: '$p')" ;;
  esac
done

# ------------------------------------------------------------------- ssh
SSH_ARGS=("$SSH_BIN" -T -o BatchMode=yes -o ConnectTimeout=15)
[ -n "$SSH_PORT" ] && SSH_ARGS+=(-p "$SSH_PORT")
[ -n "$SSH_IDENTITY" ] && SSH_ARGS+=(-i "$SSH_IDENTITY")
[ -n "$SSH_PROXY_COMMAND" ] && SSH_ARGS+=(-o "ProxyCommand=$SSH_PROXY_COMMAND")
SSH_ARGS+=("$SSH_DEST")

# run_ssh <remote-command> [timeout-sec] -> stdout on stdout, rc preserved
run_ssh() {
  local cmd="$1" tmo="${2:-$SSH_TIMEOUT}"
  timeout "$tmo" "${SSH_ARGS[@]}" "$cmd"
}

# ------------------------------------------------- start timings
# Measurement only (2026-12-24): per-component seconds for the
# `start` path, reported inside FINISH_STACK_RESULT's "timings".
# stack_start used to surface only each component's end state, so
# its ~71s could not be decomposed afterwards. Timing never gates
# or reorders anything.
nowf() { date +%s.%N; }
dur_since() { awk -v a="$1" -v b="$(nowf)" 'BEGIN{printf "%.1f", b - a}'; }
TIMINGS_FRAG=""
add_timing() {  # <name> <seconds>
  [ -n "$TIMINGS_FRAG" ] && TIMINGS_FRAG="$TIMINGS_FRAG, "
  TIMINGS_FRAG="$TIMINGS_FRAG\"$1\": $2"
}

# ------------------------------------------------------- conf rendering
# Stage 3 (2026-12-17): the conf is GENERATED from deploy_manifest.json's
# supervisor_program section by deploy_manifest.py -- the manifest is the
# single source of the program definition. The former sed-over-.tmpl
# renderer here was retired so the two renderers cannot drift apart;
# deploy_manifest.py's output is what deploy places, byte for byte.
render_conf() {
  python3 "$TOOLS/deploy_manifest.py" "$SESSION_DIR" render-conf
}

# The Pod-side self-termination timer's conf, from the manifest's
# supervisor_program_timer section (2026-12-21).
render_timer_conf() {
  python3 "$TOOLS/deploy_manifest.py" "$SESSION_DIR" render-timer-conf
}

if [ "$MODE_CMD" = "render-conf" ]; then
  render_conf || die2 "render-conf failed (deploy_manifest.py)"
  exit 0
fi

if [ "$MODE_CMD" = "render-timer-conf" ]; then
  render_timer_conf || die2 "render-timer-conf failed (deploy_manifest.py)"
  exit 0
fi

# ------------------------------------------------------------- heartbeat
# heartbeat_epoch: echoes the server's heartbeat epoch, or empty.
heartbeat_epoch() {
  local out
  out="$(run_ssh "cat $FIN_WORK_DIR/fin_state/heartbeat.json" 20 2>/dev/null)" || return 1
  printf '%s' "$out" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    print(d.get("epoch") or d.get("updated_epoch") or "")
except Exception:
    pass'
}

# heartbeat_fresh: 0 if a heartbeat exists and is <=20s old.
heartbeat_fresh() {
  local ep now
  ep="$(heartbeat_epoch)" || return 1
  [ -n "$ep" ] || return 1
  now="$(date +%s)"
  python3 -c "
import sys
sys.exit(0 if 0 <= ($now - float('$ep')) <= 20 else 1)" 2>/dev/null
}

wait_heartbeat() {
  local waited=0
  while [ "$waited" -lt "$HEARTBEAT_WAIT_SEC" ]; do
    if heartbeat_fresh; then return 0; fi
    sleep 2
    waited=$((waited + 2))
  done
  return 1
}

# ------------------------------------------------------------ pod start
pod_start_supervisor() {
  local conf_local="$SESSION_DIR/work/finish_server_supervisor.conf"
  mkdir -p "$SESSION_DIR/work"
  render_conf > "$conf_local" || die1 "render-conf failed; supervisor conf not deployed"
  echo "${PROG}: deploying supervisor conf -> /run/supervisor/session.d/finish_server.conf"
  POD_TRANSFER_CONFIG="$CONFIG" "$TRANSFER" put "$conf_local" \
    /run/supervisor/session.d/finish_server.conf \
    || die1 "failed to deploy finish_server supervisor conf (pod_transfer.sh)"
  run_ssh "$FIN_SUPERVISORCTL reread; $FIN_SUPERVISORCTL update" >/dev/null 2>&1 || true
  run_ssh "$FIN_SUPERVISORCTL start finish_server" >/dev/null 2>&1 || true
}

# ------------------------------------------------- selftimer start
# The Pod-side self-termination timer (2026-12-21): the last-resort
# backstop that fires only when the whole local side is gone. It is
# a supervisor program like the finish server; its conf is rendered
# from the manifest's supervisor_program_timer section. Started
# AFTER the finish server's heartbeat is confirmed; its own state
# file (selftimer/state.json, rewritten every poll cycle) is the
# liveness proof, mirroring the finish server's heartbeat rule.
selftimer_epoch() {
  local out
  out="$(run_ssh "cat $FIN_WORK_DIR/selftimer/state.json" 20 2>/dev/null)" || return 1
  printf '%s' "$out" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    print(d.get("updated_epoch") or d.get("epoch") or "")
except Exception:
    pass'
}

selftimer_fresh() {
  local ep now
  ep="$(selftimer_epoch)" || return 1
  [ -n "$ep" ] || return 1
  now="$(date +%s)"
  python3 -c "
import sys
sys.exit(0 if 0 <= ($now - float('$ep')) <= 60 else 1)" 2>/dev/null
}

wait_selftimer() {
  local waited=0
  while [ "$waited" -lt "$HEARTBEAT_WAIT_SEC" ]; do
    if selftimer_fresh; then return 0; fi
    sleep 2
    waited=$((waited + 2))
  done
  return 1
}

pod_start_selftimer() {
  local conf_local="$SESSION_DIR/work/pod_selftimer_supervisor.conf"
  mkdir -p "$SESSION_DIR/work"
  render_timer_conf > "$conf_local" || die1 "render-timer-conf failed; selftimer conf not deployed"
  echo "${PROG}: deploying supervisor conf -> /run/supervisor/session.d/pod_selftimer.conf"
  POD_TRANSFER_CONFIG="$CONFIG" "$TRANSFER" put "$conf_local" \
    /run/supervisor/session.d/pod_selftimer.conf \
    || die1 "failed to deploy pod_selftimer supervisor conf (pod_transfer.sh)"
  run_ssh "$FIN_SUPERVISORCTL reread; $FIN_SUPERVISORCTL update" >/dev/null 2>&1 || true
  run_ssh "$FIN_SUPERVISORCTL start pod_selftimer" >/dev/null 2>&1 || true
}

pod_start_detached() {
  local envs cmd
  envs="FIN_WORK_DIR=$FIN_WORK_DIR FIN_OUT_DIR=$FIN_OUT_DIR FIN_FINAL_DIR=$FIN_FINAL_DIR FIN_QUEUE_DIR=$FIN_QUEUE_DIR FIN_RUNNER_SET=$FIN_RUNNER_SET"
  cmd="$envs $LAUNCH_DETACHED_PATH $FIN_OUT_DIR/finish_server.log $FIN_PYTHON $FIN_SERVER_PATH"
  echo "${PROG}: launching finish_server via launch_detached.sh (legacy mode)"
  run_ssh "$cmd" >/dev/null 2>&1 || true
}

pod_status() {
  # echoes: running|stopped|unknown ; freshness decided by heartbeat.
  # NOTE: supervisorctl status exits non-zero for a stopped program, so
  # judge by its output text, not the exit code.
  if [ "$STACK_MODE" = "supervisor" ]; then
    local out
    out="$(run_ssh "$FIN_SUPERVISORCTL status finish_server" 30 2>/dev/null)"
    case "$out" in
      *RUNNING*) echo running ;;
      *STOPPED*|*"Not started"*|*FATAL*) echo stopped ;;
      *) echo unknown ;;
    esac
  else
    if heartbeat_fresh; then echo running; else echo stopped; fi
  fi
}

# ------------------------------------------------------------ orch start
unit_active() {  # <service-script>
  local out
  out="$("$1" "$SESSION_DIR" --status 2>/dev/null)" || return 1
  printf '%s' "$out" | grep -q "ActiveState=active"
}

wait_unit_active() {  # <service-script>: poll up to ~10s (unit startup lag)
  local i
  for i in 1 2 3 4 5; do
    if unit_active "$1"; then return 0; fi
    sleep 2
  done
  return 1
}

orch_status_active() { unit_active "$ORCH_SERVICE"; }

# ------------------------------------------------- deploy / verify
# Placement and its verification live in deploy_manifest.py (driven by
# deploy_manifest.json); this script only delegates, passing its own
# resolved ssh/transfer tools and its required-id list (the double
# guard runs inside deploy_manifest.py before anything is touched).
if [ "$MODE_CMD" = "deploy" ] || [ "$MODE_CMD" = "verify" ]; then
  DEPLOY_MANIFEST_SSH_BIN="$SSH_BIN" \
  DEPLOY_MANIFEST_TRANSFER="$TRANSFER" \
  FINISH_STACK_REQUIRED_IDS="$STACK_REQUIRED_IDS" \
    python3 "$TOOLS/deploy_manifest.py" "$SESSION_DIR" "$MODE_CMD" \
      --mode "$STACK_MODE"
  exit $?
fi

# ---------------------------------------------------------------- modes
case "$MODE_CMD" in
  start)
    # Double guard: the manifest must cover everything this script
    # needs BEFORE anything is launched. Purely local; no Pod I/O.
    _t_seg="$(nowf)"
    if ! FINISH_STACK_REQUIRED_IDS="$STACK_REQUIRED_IDS" \
        python3 "$TOOLS/deploy_manifest.py" "$SESSION_DIR" \
          check-consistency; then
      die2 "deploy_manifest.json does not cover finish_stack's own requirements (see above); fix the manifest or STACK_REQUIRED_IDS"
    fi
    add_timing consistency "$(dur_since "$_t_seg")"
    _t_seg="$(nowf)"
    fin_state="started"
    if heartbeat_fresh; then
      fin_state="already_running"
      echo "${PROG}: finish_server heartbeat already fresh; not relaunching"
    else
      if [ "$STACK_MODE" = "supervisor" ]; then
        pod_start_supervisor
      else
        pod_start_detached
      fi
      if wait_heartbeat; then
        echo "${PROG}: finish_server is up (heartbeat confirmed)"
      else
        die1 "finish_server heartbeat not confirmed within ${HEARTBEAT_WAIT_SEC}s -- stack NOT started; diagnose at setup time, not mid-session"
      fi
    fi
    add_timing finish_server "$(dur_since "$_t_seg")"
    _t_seg="$(nowf)"
    timer_state="skipped_detached"
    if [ "$STACK_MODE" = "supervisor" ]; then
      timer_state="started"
      if selftimer_fresh; then
        timer_state="already_running"
        echo "${PROG}: pod_selftimer state already fresh; not relaunching"
      else
        pod_start_selftimer
        if wait_selftimer; then
          echo "${PROG}: pod_selftimer is up (state confirmed)"
        else
          die1 "pod_selftimer state not confirmed within ${HEARTBEAT_WAIT_SEC}s -- stack NOT started; diagnose at setup time, not mid-session"
        fi
      fi
    fi
    add_timing selftimer "$(dur_since "$_t_seg")"
    _t_seg="$(nowf)"
    orch_state="started"
    orch_out="$("$ORCH_SERVICE" "$SESSION_DIR" 2>&1)" || die1 "orchestrator_service.sh failed: $orch_out"
    printf '%s\n' "$orch_out"
    case "$orch_out" in
      *"already active"*) orch_state="already_running" ;;
    esac
    if ! wait_unit_active "$ORCH_SERVICE"; then
      die1 "orchestrator resident did not come up active"
    fi
    add_timing orchestrator "$(dur_since "$_t_seg")"
    _t_seg="$(nowf)"
    close_state="started"
    close_out="$("$CLOSE_SERVICE" "$SESSION_DIR" 2>&1)" || die1 "close_executor_service.sh failed: $close_out"
    printf '%s\n' "$close_out"
    case "$close_out" in
      *"already active"*) close_state="already_running" ;;
    esac
    if ! wait_unit_active "$CLOSE_SERVICE"; then
      die1 "close executor resident did not come up active"
    fi
    add_timing close_executor "$(dur_since "$_t_seg")"
    echo "FINISH_STACK_RESULT {\"finish_server\": \"$fin_state\", \"selftimer\": \"$timer_state\", \"orchestrator\": \"$orch_state\", \"close_executor\": \"$close_state\", \"mode\": \"$STACK_MODE\", \"timings\": {$TIMINGS_FRAG}}"
    ;;
  status)
    ps="$(pod_status)"
    hb="stale"; heartbeat_fresh && hb="fresh"
    ts="unknown"
    if [ "$STACK_MODE" = "supervisor" ]; then
      tout="$(run_ssh "$FIN_SUPERVISORCTL status pod_selftimer" 30 2>/dev/null)"
      case "$tout" in
        *RUNNING*) ts="running" ;;
        *STOPPED*|*"Not started"*|*FATAL*) ts="stopped" ;;
        *) ts="unknown" ;;
      esac
    fi
    os="inactive"; orch_status_active && os="active"
    cs="inactive"; unit_active "$CLOSE_SERVICE" && cs="active"
    echo "FINISH_STACK_RESULT {\"finish_server\": \"$ps\", \"heartbeat\": \"$hb\", \"selftimer\": \"$ts\", \"orchestrator\": \"$os\", \"close_executor\": \"$cs\", \"mode\": \"$STACK_MODE\"}"
    if [ "$ps" = "running" ] && [ "$hb" = "fresh" ] && [ "$os" = "active" ]; then
      exit 0
    fi
    exit 1
    ;;
  stop)
    if [ "$STACK_MODE" = "supervisor" ]; then
      run_ssh "$FIN_SUPERVISORCTL stop pod_selftimer" >/dev/null 2>&1 || true
      run_ssh "$FIN_SUPERVISORCTL stop finish_server" >/dev/null 2>&1 || true
      echo "${PROG}: finish_server + pod_selftimer stop requested (supervisor)"
    else
      echo "${PROG}: detached mode has no stop handle; finish_server ends with the Pod (Terminate)"
    fi
    "$CLOSE_SERVICE" "$SESSION_DIR" --stop || true
    "$ORCH_SERVICE" "$SESSION_DIR" --stop || true
    echo "FINISH_STACK_RESULT {\"stopped\": true, \"mode\": \"$STACK_MODE\"}"
    ;;
esac
