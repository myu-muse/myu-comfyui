#!/bin/bash
# myu-comfyui (v0.1.3): Volume 上のモデル一式を Pod 内蔵ディスクへ寄せる。
# entrypoint から ComfyUI 起動前に呼ばれる。検証に落ちたら非0で終了し、
# entrypoint（set -e）ごと止まる = 不正なモデルでは ComfyUI を起動しない。
#
# 手順: 容量チェック → rsync（--partial --inplace で再開可能）→
#       ハッシュ検証 → 完了フラグ /opt/local-models/.copy_done。
# 検証は Volume 側の model_hashes.sha256 に対する `sha256sum -c` が正。
# ハッシュ表が無い場合は、内蔵コピーと Volume 実物を直接比較する
# （この場合も不一致では止まる。恒久運用ではハッシュ表を置くこと）。
# insightface は /opt/comfyui/models/insightface へ実コピーする
# （v0.1.2 のリンク自動作成＋セッション中の実コピー化、の恒久形）。
#
# パス等は環境変数で差し替え可能（サンドボックス検証用）:
#   MYU_VOLUME_MODELS  コピー元 (既定 /workspace/ComfyUI/models)
#   MYU_LOCAL_MODELS   コピー先 (既定 /opt/local-models)
#   MYU_COMFYUI_MODELS ComfyUI 本体の models (既定 /opt/comfyui/models)
#   MYU_MANIFEST       ハッシュ表 (既定 $MYU_VOLUME_MODELS/model_hashes.sha256)
#   MYU_MARGIN_BYTES   容量チェックの余裕分 (既定 1073741824 = 1GiB)
set -u

SRC=${MYU_VOLUME_MODELS:-/workspace/ComfyUI/models}
DST=${MYU_LOCAL_MODELS:-/opt/local-models}
COMFY_MODELS=${MYU_COMFYUI_MODELS:-/opt/comfyui/models}
MANIFEST=${MYU_MANIFEST:-$SRC/model_hashes.sha256}
MARGIN=${MYU_MARGIN_BYTES:-1073741824}
FLAG=$DST/.copy_done

log() { echo "[localize] $*"; }
die() { echo "[localize] ERROR: $*" >&2; exit 1; }

# 対象ファイル（ハッシュ表が無い場合の既定リスト。配置は元・先で共通）
DEFAULT_FILES="
checkpoints/cyberRealisticPonyV15.safetensors
loras/ayaka_pony_v1.safetensors
loras/myu_pony_v1.safetensors
loras/rina_pony_v1.safetensors
loras/sae_pony_v1.safetensors
loras/sae_pony_v2.safetensors
loras/sakura_pony_v1.safetensors
pulid/ip-adapter_pulid_sdxl_fp16.safetensors
SEEDVR2/seedvr2_ema_3b_fp16.safetensors
SEEDVR2/ema_vae_fp16.safetensors
"

if [ ! -d "$SRC" ]; then
  log "volume models not found at $SRC; skipping localization"
  exit 0
fi

# 対象リストの決定（ハッシュ表があれば、そのパス列を対象とする）
if [ -f "$MANIFEST" ]; then
  FILES=$(awk '{print $2}' "$MANIFEST" | sed 's/^\*//' | grep -v '^$')
  log "manifest: $MANIFEST ($(echo "$FILES" | grep -c .) files)"
else
  FILES=$DEFAULT_FILES
  log "WARNING: manifest $MANIFEST not found; using built-in file list + direct source comparison"
fi

verify() {
  if [ -f "$MANIFEST" ]; then
    (cd "$DST" && sha256sum -c "$MANIFEST")
  else
    local rel a b
    for rel in $FILES; do
      [ -f "$DST/$rel" ] || { echo "MISSING $rel"; return 1; }
      a=$(sha256sum "$DST/$rel" | awk '{print $1}')
      b=$(sha256sum "$SRC/$rel" | awk '{print $1}')
      [ "$a" = "$b" ] || { echo "MISMATCH $rel"; return 1; }
      echo "MATCH $rel"
    done
  fi
}

# 完了フラグがあり検証も通るなら、コピーはスキップする
if [ -f "$FLAG" ]; then
  if verify >/dev/null 2>&1; then
    log "already localized and verified ($FLAG present); skipping copy"
    exit 0
  fi
  log "flag present but verification failed; redoing copy"
  rm -f "$FLAG"
fi

# コピー元の存在確認と必要容量の見積もり
required=0
for rel in $FILES; do
  [ -f "$SRC/$rel" ] || die "source file missing: $SRC/$rel"
  required=$((required + $(stat -c %s "$SRC/$rel")))
done
if [ -d "$SRC/insightface" ]; then
  required=$((required + $(du -sb "$SRC/insightface" | awk '{print $1}')))
fi
mkdir -p "$DST"
avail=$(df -B1 --output=avail "$DST" | tail -1 | tr -d ' ')
need=$((required + MARGIN))
log "required bytes: $required (+margin $MARGIN) = $need; available: $avail"
[ "$avail" -ge "$need" ] || die "not enough free space for $DST: need $need, have $avail (nothing copied)"

# コピー本体（rsync は --partial --inplace で中断後の再開が効く）
for rel in $FILES; do
  mkdir -p "$DST/$(dirname "$rel")"
  log "copy $rel"
  rsync -a --partial --inplace "$SRC/$rel" "$DST/$rel" || die "rsync failed: $rel"
done

# insightface: リンクでなく実コピーにする
if [ -d "$SRC/insightface" ]; then
  target=$COMFY_MODELS/insightface
  if [ -L "$target" ]; then rm -f "$target"; fi
  mkdir -p "$target"
  log "copy insightface (real copy) -> $target"
  rsync -a --delete "$SRC/insightface/" "$target/" || die "rsync failed: insightface"
fi

# 検証（通らなければフラグを置かず、エラーで止まる）
log "verifying hashes..."
if ! verify; then
  die "hash verification FAILED; not starting ComfyUI. Check volume files / manifest, then restart the pod."
fi
touch "$FLAG"
log "done: localized set verified; flag set at $FLAG"
