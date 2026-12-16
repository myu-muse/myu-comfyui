#!/bin/bash
# myu-pipeline イメージのエントリポイント。
# 1) RunPod の SSH を最初に生かす（PUBLIC_KEY 環境変数があれば authorized_keys へ入れ sshd を起動）
# 2) モデル一式の内蔵コピーをバックグラウンドで開始する（v0.1.4〜裏流し。
#    ComfyUI はコピー完了を待たず、揃うまでは Volume 側から読む）
# 3) supervisord を exec で起動し、コンテナの PID 1 とする（v0.1.5〜）。
#    ComfyUI は supervisord の program として起動する
# モデル類の正本は /workspace（Network Volume マウント）側。
# extra_model_paths.yaml は「内蔵 /opt/local-models を先頭、Volume をフォールバック」。
#
# v0.1.3 との差分: v0.1.3 は localize（コピー＋検証）が終わるまで sshd も
# ComfyUI も起動しなかった（初回 probe が banner exchange でタイムアウトした
# 実績あり）。v0.1.4 では sshd → ComfyUI の順に即起動し、localize は裏で流す。
# localize の失敗（容量不足・個別ファイルの検証落ち）は ComfyUI を止めない
# （該当ファイルは Volume 読みのまま残る）。
#
# v0.1.5 との差分: v0.1.4 までは ComfyUI を exec で本体プロセスにしていたため、
# ComfyUI を止めるとコンテナごと再起動し、後から起動した常駐プログラムが
# 戻らなかった。v0.1.5 では PID 1 を supervisord にし、ComfyUI はその管理下で
# 起動する（supervisorctl restart comfyui で単独再起動が可能）。セッション
# 常駐プログラムも /run/supervisor/session.d/ に定義を置いて supervisord の
# program として登録できる（autostart=false、開始はセッション側の明示操作）。
# localize は一回限りの処理で状態もファイル（.copy_done）で持つため、
# supervisord の管理下には置かず従来通り entrypoint のバックグラウンドのまま
# とした（監督対象は長駐サービスに限る方が単純）。
set -e

# --- RunPod の SSH（v0.1.4: 最初に起動する） ---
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
#    v0.1.4 では localize_models.sh がバックグラウンドで実コピーに差し替えるため、
#    このリンクは「実コピーが揃うまでの Volume フォールバック」として働く。
if [ -d /workspace/ComfyUI/models/insightface ] && [ ! -L /opt/comfyui/models/insightface ]; then
  if [ -d /opt/comfyui/models/insightface ]; then
    rmdir /opt/comfyui/models/insightface 2>/dev/null || true
  fi
  if [ ! -e /opt/comfyui/models/insightface ]; then
    ln -s /workspace/ComfyUI/models/insightface /opt/comfyui/models/insightface
  fi
fi

# --- モデル一式の内蔵コピー（v0.1.4: バックグラウンドで裏流し） ---
# ログは [localize ...] プレフィックス＋タイムスタンプ付きで標準出力へ流れる。
# Volume が無い場合は localize_models.sh 側でスキップされる。
echo "[entrypoint] starting model localization in background (files publish one by one after hash verification)"
/opt/localize_models.sh &

# --- supervisord（v0.1.5: PID 1 として exec。ComfyUI は program として起動） ---
# 実行時ディレクトリを用意する: ソケット置き場と、セッション常駐プログラムの
# 定義置き場（起動のたびに空であることが前提。/run はコンテナ再起動で消える）。
mkdir -p /run/supervisor/session.d /var/log/supervisor
# ログは標準出力へ（Volume に書くとクォータ枯渇で生成が全件エラーになった実績があるため、
# ファイルに残す場合もコンテナ側 /tmp を使うこと。supervisord 自身のログと
# ComfyUI のログの扱いは supervisord.conf / conf.d/comfyui.conf 側の設定に従う）
exec /opt/venv/bin/supervisord -c /etc/supervisor/supervisord.conf
