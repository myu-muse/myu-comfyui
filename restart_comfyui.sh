#!/bin/bash
# myu-comfyui (v0.1.6): ComfyUI の再起動（イメージ常駐、supervisord 経由）。
#
# v0.1.3〜v0.1.4 の方式（argv パターンを絞った pkill ＋ setsid で自前起動）は
# 廃止した。理由: entrypoint が ComfyUI を exec で本体プロセスにしていたため、
# プロセスを止めるとコンテナごと再起動し、後から起動した常駐プログラムが
# 戻らなかった。v0.1.5 では PID 1 が supervisord で、ComfyUI は program
# として管理されているため、再起動は supervisorctl に任せる。
# supervisord の restart は「旧プロセスの完全終了（stopsignal→stopwaitsecs→
# 必要なら killasgroup で子プロセス群ごと SIGKILL）を確認してから新プロセスを
# 起動する」順序が保証されるので、旧プロセスが VRAM を握ったまま新プロセスが
# 上がる事故も起きない。
#
# このスクリプトの仕事は (1) supervisorctl restart comfyui の呼び出しと
# (2) API が応答するまでの確認だけ。再起動対象が止まっていた場合は
# restart が失敗することがあるため、その場合は start にフォールバックする。
#
# 環境変数で差し替え可能（検証用）:
#   MYU_SUPERVISORCTL  supervisorctl の呼び出し方（既定
#                      "/opt/venv/bin/supervisorctl" の絶対パス。
#                      v0.1.5 までは裸の "supervisorctl" で、SSH の
#                      既定 PATH に /opt/venv/bin が含まれないため
#                      SSH 越しの実行が失敗した（2026-12-17
#                      sae-yukimi-onsen で実績。イメージ内の対話
#                      シェルでは Dockerfile の ENV PATH で通って
#                      いたため、落ちるのは SSH 経由だけだった）。
#                      設定ファイルが標準探索パスに無い環境では
#                      "/opt/venv/bin/supervisorctl -c /path/supervisord.conf"
#                      の形で渡す）
#   MYU_COMFY_PORT     API の確認先ポート（既定 8188）
set -u
CTL=${MYU_SUPERVISORCTL:-/opt/venv/bin/supervisorctl}
PORT=${MYU_COMFY_PORT:-8188}

log() { echo "[restart-comfyui] $*"; }

log "restarting ComfyUI via supervisord"
# shellcheck disable=SC2086
if ! $CTL restart comfyui; then
  log "restart failed (not running?); falling back to start"
  # shellcheck disable=SC2086
  $CTL start comfyui || {
    echo "[restart-comfyui] ERROR: supervisorctl could not start comfyui" >&2
    exit 1
  }
fi

for _ in $(seq 1 60); do
  if curl -fs -o /dev/null "http://127.0.0.1:$PORT/system_stats"; then
    log "ComfyUI is up on port $PORT"
    exit 0
  fi
  sleep 2
done
echo "[restart-comfyui] ERROR: ComfyUI did not respond on port $PORT within 120s (check: /opt/venv/bin/supervisorctl status / tail comfyui)" >&2
exit 1
