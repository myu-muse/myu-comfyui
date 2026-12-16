#!/bin/bash
# myu-comfyui (v0.1.3): ComfyUI の安全な再起動（イメージ常駐）。
#
# 事故防止の設計: 過去に pkill のパターンマッチが呼び出し元シェルの
# コマンドライン文字列にも当たって SSH セッションを巻き込んだため、
# 対象は「$MYU_COMFY_PY main.py --port $MYU_COMFY_PORT」という先頭一致の
# argv を持つプロセスだけに限定する。加えて自分自身と呼び出し元の
# 祖先プロセスは明示的に対象から外す。
# 起動は setsid で新しいセッションへ切り離し、API が応答するまで待つ。
#
# 環境変数で差し替え可能（検証用）:
#   MYU_COMFY_DIR   既定 /opt/comfyui
#   MYU_COMFY_PY    既定 /opt/venv/bin/python
#   MYU_COMFY_PORT  既定 8188
#   MYU_COMFY_LOG   既定 /tmp/comfyui.log
#   MYU_COMFY_START_CMD  起動コマンド全体の差し替え（検証用）
set -u
DIR=${MYU_COMFY_DIR:-/opt/comfyui}
PY=${MYU_COMFY_PY:-/opt/venv/bin/python}
PORT=${MYU_COMFY_PORT:-8188}
LOG=${MYU_COMFY_LOG:-/tmp/comfyui.log}

log() { echo "[restart-comfyui] $*"; }

# 自分と祖先プロセスの集合（対象から外す）
ancestors=" $$ "
p=$PPID
n=0
while [ "$p" -gt 1 ] && [ $n -lt 32 ]; do
  ancestors="$ancestors$p "
  p=$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' ')
  [ -n "$p" ] || break
  n=$((n + 1))
done

targets=""
for pid in $(pgrep -f "^$PY main\.py .*--port $PORT" 2>/dev/null || true); do
  case "$ancestors" in
    *" $pid "*) log "skip self/ancestor pid $pid" ;;
    *) targets="$targets $pid" ;;
  esac
done

if [ -n "${targets# }" ]; then
  log "stopping ComfyUI pids:$targets"
  # shellcheck disable=SC2086
  kill -TERM $targets 2>/dev/null || true
  for _ in $(seq 1 30); do
    alive=""
    for pid in $targets; do
      kill -0 "$pid" 2>/dev/null && alive="$alive $pid"
    done
    [ -z "$alive" ] && break
    sleep 1
  done
  for pid in $targets; do
    kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null || true
  done
else
  log "no running ComfyUI found"
fi

log "starting ComfyUI (log: $LOG)"
if [ -n "${MYU_COMFY_START_CMD:-}" ]; then
  setsid bash -c "$MYU_COMFY_START_CMD" >>"$LOG" 2>&1 </dev/null &
else
  (cd "$DIR" && setsid "$PY" main.py --listen 0.0.0.0 --port "$PORT" >>"$LOG" 2>&1 </dev/null &)
fi

for _ in $(seq 1 60); do
  if curl -fs -o /dev/null "http://127.0.0.1:$PORT/system_stats"; then
    log "ComfyUI is up on port $PORT"
    exit 0
  fi
  sleep 2
done
echo "[restart-comfyui] ERROR: ComfyUI did not respond on port $PORT within 120s (see $LOG)" >&2
exit 1
