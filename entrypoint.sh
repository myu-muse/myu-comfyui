#!/bin/bash
# myu-pipeline イメージのエントリポイント。
# 1) モデル一式を内蔵ディスクへ寄せる（v0.1.3〜。検証に落ちたら ComfyUI を起動せず止まる）
# 2) RunPod の SSH を生かす（PUBLIC_KEY 環境変数があれば authorized_keys へ入れ sshd を起動）
# 3) ComfyUI をフォアグラウンドで起動する
# モデル類の正本は /workspace（Network Volume マウント）側。
# extra_model_paths.yaml は「内蔵 /opt/local-models を先頭、Volume をフォールバック」。
set -e

# --- モデル一式の内蔵コピー＋ハッシュ検証（v0.1.3） ---
# Volume が無い場合は localize_models.sh 側でスキップされる。
# 検証失敗時は非0終了し、set -e で entrypoint ごと止まる（ログに理由が残る）。
/opt/localize_models.sh

# --- イメージ版 Pod の不足分の自動補完（2026-12-15 rina-poses で手作業対応した2点の恒久化） ---
# 1) 仕上げ用参照画像（runner_set の SCORE_REF 一式＝pulid-ref-* と src-sae-front.png）を
#    Volume 側 ComfyUI/input から /opt/comfyui/input へ取り込む。
#    参照画像は差し替えがあり得るためイメージには同梱せず、Volume を正本として起動の
#    たびにコピーする（Public イメージに顔参照を含めない意味もある）。冪等。
if [ -d /workspace/ComfyUI/input ]; then
  mkdir -p /opt/comfyui/input
  for f in /workspace/ComfyUI/input/pulid-ref-* /workspace/ComfyUI/input/src-sae-front.png; do
    if [ -f "$f" ]; then cp -f "$f" /opt/comfyui/input/; fi
  done
fi
# 2) PuLID ノード用 InsightFace（antelopev2）の読み込み先を Volume 側へリンクする。
#    extra_model_paths.yaml の insightface 指定だけでは実読み込みが
#    /opt/comfyui/models/insightface を見に行くケースがあったための恒久策。冪等
#    （既にリンク済みなら何もしない。実ディレクトリがある場合は空の時だけ置き換える）。
#    v0.1.3 では localize_models.sh が先に実コピーを作るため、通常このブロックは
#    何もしない（実コピーが無い場合のフォールバックとして残す）。
if [ -d /workspace/ComfyUI/models/insightface ] && [ ! -L /opt/comfyui/models/insightface ]; then
  if [ -d /opt/comfyui/models/insightface ]; then
    rmdir /opt/comfyui/models/insightface 2>/dev/null || true
  fi
  if [ ! -e /opt/comfyui/models/insightface ]; then
    ln -s /workspace/ComfyUI/models/insightface /opt/comfyui/models/insightface
  fi
fi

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
