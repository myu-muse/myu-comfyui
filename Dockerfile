# myu-pipeline: RunPod 本番 ComfyUI スタックのカスタムイメージ
#
# 方針（INVENTORY.md が正本）:
# - 土台は現行デプロイと同一の RunPod 標準 PyTorch イメージ（torch/CUDA/Python を現行と一致させる）
# - イメージに入れるのは「コードと依存」だけ: ComfyUI 本体 + カスタムノード3点 + venv 依存
# - モデル類（チェックポイント/LoRA/SeedVR2/PuLID/insightface 等）は入れない。
#   Network Volume を /workspace にマウントし、extra_model_paths.yaml で参照する
# - 依存は時代整合セットで固定（requirements-pins.txt）。最新化は禁止
#
# 値取り結果（INVENTORY.md §9、2026-12-15 rina-nude-set セッションで Volume 実物から取得済み）:
# - ノード3点の commit と依存ピンは実測値で固定済み（下記）
# - ComfyUI 本体は .git 削除済みで commit は取得不可だったため、comfyui_version.py の
#   バージョン 0.3.49 に対応するリリースタグ v0.3.49 で固定する（タグの存在は公開リリースで確認済み。
#   元の commit と完全一致するかは未検証なので、初回ビルド後のスモークで現行との差を見ること）
# - venv の torch 実バージョンは 2.4.1+cu124 で確定（ベースイメージのタグ表記は 2.4.0）

FROM runpod/pytorch:2.4.0-py3.11-cuda12.4.1-devel-ubuntu22.04

# --- 固定するリビジョン（2026-12-15 実測値） ---
ARG COMFYUI_REF=v0.3.49
ARG PULID_REF=93e0c4c226b87b23c0009d671978bad0e77289ff
ARG IMPACT_PACK_REPO=https://github.com/ltdrdata/ComfyUI-Impact-Pack
ARG IMPACT_PACK_REF=e98ec4afb0d917b2848d1454b160395e805e7522
# numz/ComfyUI-SeedVR2_VideoUpscaler: pyproject で v2.5.24 確定。タグでなく実測 HEAD で固定
ARG SEEDVR2_REF=f7362118d67db1045f4374428a0f5c814c7d0b7a

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1

# ComfyUI の実行に必要な OS パッケージ（現行イメージで不足した分のみ。過剰に入れない）
# rsync は localize_models.sh（モデル内蔵コピー。v0.1.3 で導入、v0.1.4 で裏流し化）で使用する。
# Acquire::Retries=5 はアーカイブ側の index ダウンロード失敗対策（2026-12-17、
# v0.1.5 ビルドが apt 層で2回連続 exit 100 になったための堅牢化。パッケージ構成は不変更）。
RUN apt-get -o Acquire::Retries=5 update && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
      git curl ffmpeg libgl1 libglib2.0-0 rsync \
    && rm -rf /var/lib/apt/lists/*

# --- venv: 現行 Volume の焼き込み（bake_env.sh）と同じ作り方を /opt/venv に再現 ---
# --system-site-packages でベースイメージの torch を再利用する（torch は再インストールしない）
RUN python3 -m venv --system-site-packages /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    VIRTUAL_ENV=/opt/venv

# --- ComfyUI 本体 ---
RUN git clone https://github.com/comfyanonymous/ComfyUI /opt/comfyui \
    && git -C /opt/comfyui checkout "$COMFYUI_REF"

# --- カスタムノード3点（現役はこの3点のみ） ---
RUN git clone https://github.com/cubiq/PuLID_ComfyUI /opt/comfyui/custom_nodes/PuLID_ComfyUI \
    && git -C /opt/comfyui/custom_nodes/PuLID_ComfyUI checkout "$PULID_REF"
RUN git clone "$IMPACT_PACK_REPO" /opt/comfyui/custom_nodes/ComfyUI-Impact-Pack \
    && git -C /opt/comfyui/custom_nodes/ComfyUI-Impact-Pack checkout "$IMPACT_PACK_REF"
# Volume 上の実フォルダ名は seedvr2_videoupscaler。ノード登録名が変わらないよう実物に合わせる
RUN git clone https://github.com/numz/ComfyUI-SeedVR2_VideoUpscaler /opt/comfyui/custom_nodes/seedvr2_videoupscaler \
    && git -C /opt/comfyui/custom_nodes/seedvr2_videoupscaler checkout "$SEEDVR2_REF"

# --- 依存の投入（bake_env.sh と同じ順序） ---
RUN pip install --no-input -r /opt/comfyui/requirements.txt \
    && pip install --no-input -r /opt/comfyui/custom_nodes/PuLID_ComfyUI/requirements.txt \
    && pip install --no-input -r /opt/comfyui/custom_nodes/ComfyUI-Impact-Pack/requirements.txt \
    && pip install --no-input ultralytics
# SeedVR2 用の追加分（2026-12-15 pip freeze 実測値で固定）
RUN pip install --no-input rotary-embedding-torch==0.9.2 gguf==0.19.0 omegaconf==2.4.0
# 時代整合セットのピンを最後に当て直す（Pod での修復で実績のある順序）
COPY requirements-pins.txt /tmp/requirements-pins.txt
RUN pip install --no-input -r /tmp/requirements-pins.txt

# --- supervisord（v0.1.5: PID 1 の監督プログラム） ---
# ComfyUI を entrypoint の exec（本体プロセス）から supervisord の program に
# 移し、supervisorctl restart comfyui で単独再起動できるようにするための導入。
# supervisor 4.2.5 は起動時に pkg_resources を import するため、setuptools は
# pkg_resources が残る <81 で固定する（80.9.0）。
RUN pip install --no-input supervisor==4.2.5 setuptools==80.9.0
RUN supervisord --version

# 焼き込み時の自己検証（bake_env.sh の検証と同じ import 群 + ノード依存）
RUN python -c "import einops, insightface, facexlib, cv2, ultralytics, torch, onnxruntime; \
import transformers, diffusers, peft, accelerate, huggingface_hub, tokenizers; \
print('IMPORTS_OK torch', torch.__version__, \
      'transformers', transformers.__version__, 'diffusers', diffusers.__version__)"

# --- モデル探索パスとエントリポイント ---
# v0.1.3: extra_model_paths.yaml は「内蔵 /opt/local-models 先頭、Volume フォールバック」。
# localize_models.sh は entrypoint から呼ばれ、モデル一式の内蔵コピーと
# ハッシュ検証を行う。v0.1.4 では entrypoint が sshd → ComfyUI を即起動し、
# localize はバックグラウンドでファイル単位に検証→原子的公開する裏流し方式。
# v0.1.5: PID 1 を supervisord にし、ComfyUI は program として管理下に置く。
# restart_comfyui.sh は supervisorctl 経由の再起動ラッパー。
# セッション常駐プログラムは /run/supervisor/session.d/ へ定義を置いて登録する
# （テンプレート: /opt/supervisor/session-program-template.conf）。
# v0.1.6: restart_comfyui.sh の supervisorctl 既定を絶対パス化（SSH の既定
# PATH に /opt/venv/bin が無く裸呼びが落ちた sae-yukimi-onsen の実績への対策）。
# あわせて配置漏れ対策の第3段: 仕上げスタックの安定部品（finish_server.py、
# launch_detached.sh、配置ドライバ deploy_manifest.py＋マニフェスト、
# finish_stack.sh）を /opt/pipeline/ へ同梱する。pipeline/ 配下は
# pipeline-tools 正本のビルド時スナップショット（sha256 は BUILD_LOG に記録）。
# セッションごとに変わる設定・ペイロードは従来通りイメージ外に置く。
# 同梱物はセッション側の検証（finish_stack.sh verify）がイメージ側コピーの
# ハッシュを正本と突き合わせて担保する（ドリフトしたら検証が赤くなる）。
COPY extra_model_paths.yaml /opt/comfyui/extra_model_paths.yaml
COPY entrypoint.sh /opt/entrypoint.sh
COPY localize_models.sh /opt/localize_models.sh
COPY restart_comfyui.sh /opt/restart_comfyui.sh
COPY supervisord.conf /etc/supervisor/supervisord.conf
COPY supervisor-comfyui.conf /etc/supervisor/conf.d/comfyui.conf
COPY supervisor-session-template.conf /opt/supervisor/session-program-template.conf
COPY pipeline/finish_server.py /opt/pipeline/finish_server.py
COPY pipeline/launch_detached.sh /opt/pipeline/launch_detached.sh
COPY pipeline/deploy_manifest.json /opt/pipeline/deploy_manifest.json
COPY pipeline/deploy_manifest.py /opt/pipeline/deploy_manifest.py
COPY pipeline/finish_stack.sh /opt/pipeline/finish_stack.sh
RUN chmod +x /opt/entrypoint.sh /opt/localize_models.sh /opt/restart_comfyui.sh \
      /opt/pipeline/launch_detached.sh /opt/pipeline/finish_stack.sh

WORKDIR /opt/comfyui
EXPOSE 8188 22
ENTRYPOINT ["/opt/entrypoint.sh"]
