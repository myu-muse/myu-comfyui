#!/bin/bash
# myu-pipeline イメージのエントリポイント。
# 1) RunPod の SSH を生かす（PUBLIC_KEY 環境変数があれば authorized_keys へ入れ sshd を起動）
# 2) ComfyUI をフォアグラウンドで起動する
# モデル類は /workspace（Network Volume マウント）側を extra_model_paths.yaml で参照する。
set -e

if [ -n "$PUBLIC_KEY" ]; then
  # ホスト鍵を生成する（RunPod 標準イメージの開始処理を entrypoint が
  # バイパスするため、鍵が無いと sshd が起動できず SSH 不通になる。
  # 2026-12-15 初回スモークの不具合修正）
  ssh-keygen -A
  mkdir -p /root/.ssh
  grep -qxF "$PUBLIC_KEY" /root/.ssh/authorized_keys 2>/dev/null || echo "$PUBLIC_KEY" >> /root/.ssh/authorized_keys
  chmod 700 /root/.ssh
  chmod 600 /root/.ssh/authorized_keys
  # ベースイメージ同梱の sshd を起動（既に起動済みなら何もしない）
  mkdir -p /var/run/sshd
  pgrep -x sshd >/dev/null 2>&1 || /usr/sbin/sshd || true
fi

cd /opt/comfyui
# ログは標準出力へ（Volume に書くとクォータ枯渇で生成が全件エラーになった実績があるため、
# ファイルに残す場合もコンテナ側 /tmp を使うこと）
exec /opt/venv/bin/python main.py --listen 0.0.0.0 --port 8188
