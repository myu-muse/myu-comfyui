#!/bin/bash
# myu-comfyui (v0.1.4): Volume 上のモデル一式を Pod 内蔵ディスクへ寄せる（裏流し版）。
# entrypoint からバックグラウンドで呼ばれる。ComfyUI は本スクリプトの完了を
# 待たずに起動しており、コピー前は Volume 側（extra_model_paths.yaml の
# フォールバック）から読み、ファイルが揃ったものから内蔵側へ切り替わる
# （稼働中の ComfyUI が追加ファイルを再起動なしで拾うことは v0.1.3 の
# 実 Pod スモーク (e) で確認済み）。
#
# v0.1.3 との差分:
# - ファイル単位の原子的公開: コピーは $DST/.incoming/<rel> へ行い、sha256 が
#   ハッシュ表（または元ファイル）と一致してから実名へ rename する。
#   コピー途中の不完全なファイルが実名で見える状態は作らない。
# - 1ファイルの検証失敗で全体を止めない。再コピーを1回試し、それでも
#   通らなければそのファイルは公開せず Volume 読みのままにして続行する。
# - 完了フラグ /opt/local-models/.copy_done は「対象全ファイル＋insightface が
#   検証済みで揃った時」だけ置く。揃わなければフラグなしで終了し、
#   次回起動時に残りだけ再開する（検証済みファイルはスキップされる）。
# - ログは全行タイムスタンプ付き（開始・ファイルごとの公開・完了/失敗）。
#
# 維持する安全弁（v0.1.3 と同じ判定）:
# - Volume が無い場合はスキップして正常終了する。
# - 容量チェックはコピー開始前に行い、不足なら何もコピーせずエラー終了する
#   （バックグラウンド実行のため ComfyUI 自体は止まらない）。
# - コピー元ファイルが無い場合はそのファイルを失敗として扱う。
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
INCOMING=$DST/.incoming
START_EPOCH=$(date +%s)

log() { echo "[localize $(date '+%Y-%m-%d %H:%M:%S')] $*"; }
err() { echo "[localize $(date '+%Y-%m-%d %H:%M:%S')] ERROR: $*" >&2; }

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

# 対象リストと期待ハッシュの決定（ハッシュ表があれば、そのパス列と値を正とする）
declare -A EXPECT=()
if [ -f "$MANIFEST" ]; then
  FILES=$(awk '{print $2}' "$MANIFEST" | sed 's/^\*//' | grep -v '^$')
  while read -r h p; do
    p=${p#\*}
    [ -n "$p" ] && EXPECT["$p"]=$h
  done < "$MANIFEST"
  log "manifest: $MANIFEST ($(echo "$FILES" | grep -c .) files)"
else
  FILES=$DEFAULT_FILES
  log "WARNING: manifest $MANIFEST not found; using built-in file list + direct source comparison"
fi

expected_hash() {
  # $1 = rel path. ハッシュ表があればその値、無ければ元ファイルの実測値。
  local rel=$1
  if [ -n "${EXPECT[$rel]:-}" ]; then
    echo "${EXPECT[$rel]}"
  else
    sha256sum "$SRC/$rel" | awk '{print $1}'
  fi
}

hash_of() { sha256sum "$1" | awk '{print $1}'; }

verify_all() {
  # 完了フラグの判定用: 対象全ファイルが実名で揃い、ハッシュが通るか。
  if [ -f "$MANIFEST" ]; then
    (cd "$DST" && sha256sum -c "$MANIFEST" >/dev/null 2>&1)
  else
    local rel
    for rel in $FILES; do
      [ -f "$DST/$rel" ] || return 1
      [ "$(hash_of "$DST/$rel")" = "$(hash_of "$SRC/$rel")" ] || return 1
    done
  fi
}

# 完了フラグがあり検証も通るなら、コピーはスキップする（コンテナ再起動時の経路）
if [ -f "$FLAG" ] && verify_all; then
  log "already localized and verified ($FLAG present); skipping copy"
  exit 0
fi
[ -f "$FLAG" ] && rm -f "$FLAG"

# 容量チェック（コピー開始前に行う。対象合計＋余裕＋最大ファイル1個分
# ＝一時コピーの置き場。不足なら何もコピーしない）
required=0
largest=0
for rel in $FILES; do
  if [ -f "$SRC/$rel" ]; then
    sz=$(stat -c %s "$SRC/$rel")
    required=$((required + sz))
    [ "$sz" -gt "$largest" ] && largest=$sz
  fi
done
if [ -d "$SRC/insightface" ]; then
  required=$((required + $(du -sb "$SRC/insightface" | awk '{print $1}')))
fi
mkdir -p "$DST"
avail=$(df -B1 --output=avail "$DST" | tail -1 | tr -d ' ')
need=$((required + MARGIN + largest))
log "capacity check: required $required (+margin $MARGIN +temp headroom $largest) = $need; available: $avail"
if [ "$avail" -lt "$need" ]; then
  err "not enough free space for $DST: need $need, have $avail (nothing copied)"
  exit 1
fi

log "background localization started (target: $DST)"
FAILED=""

publish_one() {
  # $1 = rel path. 戻り値 0 = 実名で検証済みのファイルが揃っている。
  local rel=$1 src="$SRC/$1" dst="$DST/$1" tmp="$INCOMING/$1"
  local want actual attempt
  if [ ! -f "$src" ]; then
    err "source file missing: $src (left on volume)"
    return 1
  fi
  want=$(expected_hash "$rel")
  if [ -f "$dst" ] && [ "$(hash_of "$dst")" = "$want" ]; then
    log "already verified, skip: $rel"
    return 0
  fi
  # 検証に通らない既存ファイルは消してから入れ直す（Volume 側が読みを担う）
  [ -f "$dst" ] && rm -f "$dst"
  mkdir -p "$(dirname "$tmp")" "$(dirname "$dst")"
  for attempt in 1 2; do
    if ! rsync -a --partial "$src" "$tmp"; then
      err "rsync failed: $rel (attempt $attempt)"
      rm -f "$tmp"
      continue
    fi
    actual=$(hash_of "$tmp")
    if [ "$actual" = "$want" ]; then
      mv -f "$tmp" "$dst"
      log "published: $rel ($(stat -c %s "$dst") bytes, attempt $attempt, elapsed $(( $(date +%s) - START_EPOCH ))s)"
      return 0
    fi
    err "hash mismatch after copy: $rel (attempt $attempt, got $actual, want $want); retrying from scratch"
    rm -f "$tmp"
  done
  err "giving up on $rel; leaving it on volume (not published locally)"
  return 1
}

for rel in $FILES; do
  publish_one "$rel" || FAILED="$FAILED $rel"
done

# insightface: リンクでなく実コピーにする。ディレクトリ単位でステージングし、
# 中身の一致を確認してから rename で差し替える（実名の下に不完全な
# ファイルが見える状態を作らない）。
if [ -d "$SRC/insightface" ]; then
  target=$COMFY_MODELS/insightface
  staging=$COMFY_MODELS/.insightface.incoming
  old=$COMFY_MODELS/.insightface.old
  rm -rf "$staging"
  mkdir -p "$staging"
  if rsync -a "$SRC/insightface/" "$staging/" \
     && [ -z "$(rsync -rcn --delete "$SRC/insightface/" "$staging/")" ]; then
    rm -rf "$old"
    if [ -L "$target" ]; then
      rm -f "$target"
    elif [ -d "$target" ]; then
      mv "$target" "$old"
    fi
    mv "$staging" "$target"
    rm -rf "$old"
    log "published: insightface/ (real copy -> $target, elapsed $(( $(date +%s) - START_EPOCH ))s)"
  else
    err "insightface staging/verification failed; leaving existing $target as-is"
    rm -rf "$staging"
    FAILED="$FAILED insightface/"
  fi
fi

# 一時置き場の掃除（空なら消す。再開用に残っている分はそのまま）
rmdir "$INCOMING" 2>/dev/null || true
find "$INCOMING" -type d -empty -delete 2>/dev/null || true

ELAPSED=$(( $(date +%s) - START_EPOCH ))
if [ -z "$FAILED" ]; then
  touch "$FLAG"
  log "done: localized set verified; flag set at $FLAG (total ${ELAPSED}s)"
  exit 0
fi
err "localization incomplete; not published locally:$FAILED (volume fallback remains active; will retry on next start; total ${ELAPSED}s)"
exit 1
