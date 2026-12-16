#!/bin/bash
# Volume 上のモデル一式から model_hashes.sha256 を生成する。
# Pod に SSH し、Volume が /workspace にマウントされた状態で実行すること。
# 生成先: /workspace/ComfyUI/models/model_hashes.sha256
# （このファイルが entrypoint の localize_models.sh の検証の正になる）
#
# 配置だけなら、リポジトリ同梱の model_hashes.sha256 を
# /workspace/ComfyUI/models/ へコピーしても同じ。ただし同梱版のうち
# pulid / SEEDVR2 の3件は公式 HF の LFS ハッシュ由来なので、初回は
# 本スクリプトで Volume 実物から生成し直して突き合わせること。
set -eu
MODELS=${1:-/workspace/ComfyUI/models}
cd "$MODELS"
sha256sum \
  checkpoints/cyberRealisticPonyV15.safetensors \
  loras/ayaka_pony_v1.safetensors \
  loras/myu_pony_v1.safetensors \
  loras/rina_pony_v1.safetensors \
  loras/sae_pony_v1.safetensors \
  loras/sae_pony_v2.safetensors \
  loras/sakura_pony_v1.safetensors \
  pulid/ip-adapter_pulid_sdxl_fp16.safetensors \
  SEEDVR2/seedvr2_ema_3b_fp16.safetensors \
  SEEDVR2/ema_vae_fp16.safetensors \
  > model_hashes.sha256
echo "wrote $MODELS/model_hashes.sha256"
cat model_hashes.sha256
