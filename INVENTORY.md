# 現行環境の棚卸し（RunPod 本番 ComfyUI スタック）

作成：2026-12-15（Docker イメージ化の準備作業）
出典：ランブック `myu-photo-pipeline-runbook.md`、セッション記録（sakura-sexy-set／rp1218-ayaka-home／rp1216-night／volume-cleanup-20261214）、デプロイスクリプト `~/workspace/runpod-build/rp_ops.py`、Volume 控えスクリプト `~/workspace/runpod-flowfix/work/{boot_comfy.sh,bake_env.sh}`。
**推測で埋めた項目はない。不明なものは「未確認」と明記した。**

## 1. Pod の土台（現行デプロイ）

| 項目 | 値 | 出典 |
|---|---|---|
| ベースイメージ | `runpod/pytorch:2.4.0-py3.11-cuda12.4.1-devel-ubuntu22.04` | rp_ops.py の deploy 指定 |
| Python | 3.11（イメージ同梱） | イメージタグ |
| torch | イメージタグ上は 2.4.0。ただし bake_env.sh のコメントとランブック複数箇所は「イメージの torch 2.4.1 を再利用」「torch 2.4.1 不変」と記載。**実バージョンは未確認**（venv 側で 2.4.1 に上がっている可能性。ビルド前に Pod 上で `torch.__version__` を取ること） | イメージタグ／bake_env.sh／ランブック（不整合あり） |
| GPU / リージョン | RTX 4090 Secure（$0.89/h）中心、EU-RO-1。整理用セッションでは L4 も使用 | 各 SESSION_MEMO |
| コンテナディスク | 20GB | rp_ops.py |
| ポート | `22/tcp, 8188/http` | rp_ops.py |
| 環境変数（デプロイ時） | `PUBLIC_KEY`（SSH 公開鍵）のみ | rp_ops.py |
| Volume | Network Volume `myu-prod`（ID ouq8nnimtd、25GB、EU-RO-1）を `/workspace` にマウント | rp_ops.py／各 SESSION_MEMO |

## 2. ComfyUI 本体

| 項目 | 内容 |
|---|---|
| 配置 | Volume 上 `/workspace/ComfyUI`（本体一式 約17GB、うち大半は models/） |
| 取得元 | **未確認**（`.git` が 22M 残っており git clone 由来とみられるが、リポジトリ URL と commit は記録なし） |
| バージョン / commit | **未確認**（ビルド前に Pod 上で `git -C /workspace/ComfyUI rev-parse HEAD` と `git remote -v` を取得すること） |
| 起動方法 | `/workspace/boot_comfy.sh`：`cd /workspace/ComfyUI && /workspace/venv/bin/python main.py --listen 127.0.0.1 --port 8188` を nohup 起動し、`/system_stats` が応答するまで待つ |
| 起動実測 | 旧スタック（SeedVR2 ノード追加前）62〜70秒／現行 108.1秒（sakura-sexy-set 実測。プロセス起動→API 応答） |
| ログ出力先 | boot_comfy.sh の控えでは `/workspace/comfy.log`。ただし Volume クォータ枯渇事故（rp1216-night）以降、運用方針はコンテナ側 `/tmp/comfy.log` に固定（rp1218・sakura の実績も /tmp）。**Pod 側 boot_comfy.sh の現行内容は未確認** |

## 3. カスタムノード（現役は3点のみ、rp1218 の実物確認で確定）

| ノード | 取得元 | バージョン | 配置（Volume） | 備考 |
|---|---|---|---|---|
| PuLID_ComfyUI | cubiq/PuLID_ComfyUI（ランブック明記） | **未確認**（commit 記録なし） | `ComfyUI/custom_nodes/PuLID_ComfyUI` | ノード：PulidModelLoader／PulidInsightFaceLoader（antelopev2）／PulidEvaClipLoader／ApplyPulid（method=fidelity）。モデルは無加工の `ip-adapter_pulid_sdxl_fp16.safetensors`（models/pulid、755M）を使うこと（接頭辞除去版は読み込みエラーになる） |
| ComfyUI-Impact-Pack | **未確認**（フォルダ名のみ記録。一般には ltdrdata のリポジトリが本家だが、セッション記録に明記なし） | **未確認** | `ComfyUI/custom_nodes/ComfyUI-Impact-Pack` | bake_env.sh で requirements を venv に投入済み。ultralytics も併せて投入（Impact-Pack の検出系用） |
| ComfyUI-SeedVR2_VideoUpscaler | numz/ComfyUI-SeedVR2_VideoUpscaler | **v2.5.24**（確定） | Volume 上のフォルダ名は `seedvr2_videoupscaler`（rp1218 記録） | 2026-12-14 に本人の一回限り承認で実行・Volume 常駐化。以後は起動時読込のみ。モデルは `ComfyUI/models/SEEDVR2/`（seedvr2_ema_3b_fp16＋ema_vae_fp16、計 約7.3GB）で初回スモーク時に自動 DL されたもの |

- EK（目保持複合）はカスタムノードではなく、ランナースクリプト側のローカル複合処理（GPU 不要）。イメージ化の対象は「ノード」ではなく「ランナーの配置パス」（§6）。
- First Block Cache は条件付き採用（閾値 0.12・大バッチのみ）だが、どの実装（ノード）を使うかの記録はランブックに見当たらない。**未確認**（現行 custom_nodes が3点のみなら、未導入の可能性が高い）。

## 4. venv と依存パッケージ

| 項目 | 内容 |
|---|---|
| 配置 | Volume 上 `/workspace/venv`（約5.6GB） |
| 作り方 | `python3 -m venv --system-site-packages /workspace/venv`（イメージの torch を再利用）。作成手順の正本は `/workspace/bake_env.sh`（Volume 側。ローカル控えは `~/workspace/runpod-flowfix/work/bake_env.sh`） |
| 投入した requirements | ① ComfyUI 本体 `requirements.txt` ② PuLID_ComfyUI `requirements.txt` ③ ComfyUI-Impact-Pack `requirements.txt` ④ `ultralytics`（単体指定） |
| 焼き込み時の検証 | `import einops, insightface, facexlib, cv2, ultralytics, torch, onnxruntime` が通ること（bake_env.sh 内蔵） |
| SeedVR2 追加分（2026-12-14） | rotary-embedding-torch／gguf／omegaconf／peft／accelerate を追加（**この3つのバージョンは未確認**。peft・accelerate は下記ピン値に固定し直し済み） |
| **固定バージョン（時代整合セット。最新化禁止）** | transformers **4.46.3**／huggingface_hub **0.26.5**／peft **0.17.1**／accelerate **1.1.1**／diffusers **0.30.3**／tokenizers **0.20.3** |
| 固定の理由 | 最新版を入れたところ transformers の自己破損（pipeline_parallel の `nn` 未定義）に連鎖し diffusers.loaders が import 不能になった実績（rp1216-night）。ピンは最後に当て直すのが実績のある順序 |
| pip freeze 全量 | **未確認**（Volume の venv に入っている全パッケージ一覧は未取得。ビルド前に `pip freeze` を取って突き合わせること） |
| pylibs | Volume ルートに `pylibs`（26M）が存在するが、用途・中身は記録なし。**未確認**（PYTHONPATH で参照している形跡も記録に見当たらない） |

## 5. モデル類（イメージに入れない。Volume 据え置き）

Volume `/workspace` 直下および `ComfyUI/models/` 配下の現行レイアウト（volume-cleanup-20261214 時点）：

| パス | 内容 | サイズ |
|---|---|---|
| `ComfyUI/models/checkpoints/cyberRealisticPonyV15.safetensors` | 土台チェックポイント（正本は HF `cyberdelia/CyberRealisticPony`） | 6,938,040,866 B |
| `ComfyUI/models/loras/` | Pony 版キャラ LoRA 5点（myu_pony_v1 e16／sae_pony_v1／sakura_pony_v1 e15／ayaka_pony_v1 e15／rina_pony_v1 e16）＋ nsfw-xl-2.1（×0.5 常時）。正本は HF `myu-muse/ckpt-store` | 計 約1.6G |
| `ComfyUI/models/SEEDVR2/` | seedvr2_ema_3b_fp16（DiT）＋ ema_vae_fp16 | 計 約7.3G（DiT 6.8G＋VAE 0.5G） |
| `ComfyUI/models/pulid/ip-adapter_pulid_sdxl_fp16.safetensors` | PuLID 本体モデル（無加工版） | 755M |
| `ComfyUI/models/insightface/models/antelopev2` | PuLID ノード用 InsightFace（PulidInsightFaceLoader が使用） | 約410M |
| `/workspace/insightface-root/models/buffalo_l` | ランナー側 FaceAnalysis 用（root=/workspace/insightface-root で参照。deepinsight/insightface v0.7 リリースの buffalo_l.zip 由来） | 332M |
| `ComfyUI/input/` の参照画像9点 | pulid-ref-* 8点＋src-sae-front.png（PuLID 仕上げ参照） | 小 |
| EVA-CLIP モデル（PulidEvaClipLoader 用） | 配置パスは記録なし。**未確認**（PuLID_ComfyUI が models/ 配下へ自動 DL する構成とみられるが、実パスは Pod 上で要確認） | — |

- poslora（約1.8G）は 2026-12-14 に Volume から削除済み（現行レイアウトに含めない）。
- UltraSharp（4x-UltraSharp.pth）は削除済み。拡大は SeedVR2 のみが標準。
- チェックポイント読み込み実測：約57秒（6.9GB を Network Volume から読込。sakura-sexy-set）。LoRA チェーン読み込み実測：約181秒（対象 884MB。帯域では説明できず、ComfyUI 側のパッチ適用／モデルの出し入れが支配的と推測）。

## 6. ランナー・運用スクリプト（Volume 据え置き。イメージには入れない）

| パス | 内容 |
|---|---|
| `/workspace/boot_comfy.sh` | ComfyUI 起動（§2） |
| `/workspace/bake_env.sh` | venv 焼き込み手順（再作成時のみ） |
| `/workspace/tools/`（約2.2M） | onepass.py（ベース生成→顔クロップ→PuLID 二段仕上げ→貼り戻し一気通貫）／onepass_nolora.py／runner2.py（B2r デュオ仕上げ）／runner3.py（B1＋EK 本番仕上げの標準） |
| セッション別作業 dir | 例：`/workspace/myuset/runner_set.py`、`/workspace/sakurset/runner_base.py` 等。バッチごとに作る使い捨て寄りのランナー |
| 実行時の python | **必ず `/workspace/venv/bin/python`**（システム python3 で走らせると cv2 が無く即死した実績、sakura-sexy-set 第3段で約90秒ロス）。イメージ化後はこのパスが変わる点に注意（BUILD_GUIDE 参照） |

## 7. 起動フロー（現行）

1. 冪等デプロイスクリプトで Pod 作成（成功したら即ループを抜ける）
2. Pod が RUNNING になったら真っ先に SSH 接続し、承認カードを踏む（承認待ち上限5分）
3. Volume の空き確認（25GB クォータに対し常駐物だけで約24GB。空き約1GB と際どい）
4. `/workspace/boot_comfy.sh` で ComfyUI 起動（62〜108秒）
5. 生成・検品・仕上げ（ランナーは venv の python で実行）
6. 終了時は必ず Terminate し、API で Pod 一覧が空であることを確認

## 8. 未確認事項の一覧（ビルド前に潰す）

1. ComfyUI 本体のリポジトリ URL と commit（`git -C /workspace/ComfyUI remote -v`／`rev-parse HEAD`）
2. PuLID_ComfyUI の commit、ComfyUI-Impact-Pack の取得元と commit、seedvr2 フォルダの実物が v2.5.24 のタグ取得か
3. venv の torch 実バージョン（2.4.0 か 2.4.1 か）と `pip freeze` 全量
4. rotary-embedding-torch／gguf／omegaconf の固定バージョン
5. EVA-CLIP モデルの実配置パス
6. pylibs（26M）の用途
7. Pod 側 boot_comfy.sh の現行ログ出力先（/workspace か /tmp か）
8. First Block Cache の実装有無（custom_nodes 3点構成と矛盾しないか）

---

## 9. 値取り結果（2026-12-15、rina-nude-set セッション開始時タスクAで Volume 実物から取得）

§8 の未確認事項への回答。取得は Pod xtodhtf4cy4q6v 上で実施。

1. **ComfyUI 本体**：`.git` は存在しない（rp1218-ayaka-home セッション開始時整理で削除済みのため、remote URL と commit は Volume からは**取得不可**と確定）。代わりに `comfyui_version.py` からバージョン **0.3.49** を特定。Dockerfile の ARG にはこのバージョンに対応するタグ/コミットを別途対応付ける必要がある。
2. **カスタムノードの取得元と commit**：
   - PuLID_ComfyUI：`https://github.com/cubiq/PuLID_ComfyUI.git`、commit `93e0c4c226b87b23c0009d671978bad0e77289ff`
   - ComfyUI-Impact-Pack：`https://github.com/ltdrdata/ComfyUI-Impact-Pack.git`、commit `e98ec4afb0d917b2848d1454b160395e805e7522`
   - seedvr2_videoupscaler：`https://github.com/numz/ComfyUI-SeedVR2_VideoUpscaler`、HEAD `f7362118d67db1045f4374428a0f5c814c7d0b7a`。タグは未取得（`git describe` 不可）だが、`pyproject.toml` の version = **2.5.24** で v2.5.24 と確定。
3. **venv の torch 実バージョン**：**2.4.1+cu124**（`torch.__version__` と pip freeze の両方で一致）。イメージタグの 2.4.0 表記との不整合は「venv 側が 2.4.1」で確定。`pip freeze` 全量（230行）は `~/workspace/runpod-tests/rina-nude-set/work/pip_freeze.txt` に保存。時代整合ピンは全て一致を確認（transformers 4.46.3／huggingface_hub 0.26.5／peft 0.17.1／accelerate 1.1.1／diffusers 0.30.3／tokenizers 0.20.3）。
4. **rotary-embedding-torch／gguf／omegaconf の固定バージョン**：rotary-embedding-torch **0.9.2**／gguf **0.19.0**／omegaconf **2.4.0**（いずれも pip freeze 実測）。
5. **EVA-CLIP の実配置パス**：恒常的な配置パスは**存在しない**。PulidEvaClipLoader は実行時に `create_model_and_transforms('EVA02-CLIP-L-14-336', 'eva_clip')` を呼び、重み `QuanSun/EVA-CLIP` の `EVA02_CLIP_L_336_psz14_s6B.pt` を hf_hub_download で HF キャッシュへ取得する方式（Volume・コンテナのどちらにも重みファイルの常駐は確認できず）。Docker 化では初回 PuLID 実行時の DL が発生する点に注意。
6. **pylibs（26M）の用途**：中身は psutil 7.2.2／torchsde 0.2.6／tqdm 4.70.1／trampoline 0.1.2＋`bin/tqdm`。現行の boot スクリプト・ランナー・bake_env.sh のいずれからも参照されておらず、PYTHONPATH への組み込み形跡もない。初期環境構築時の `pip install --target` の残置とみられ、**現行運用では未使用**（Docker 化の対象外としてよい）。
7. **boot_comfy.sh の現行ログ出力先**：Volume 上の実物スクリプトは **`/workspace/comfy.log`**（`nohup ... > /workspace/comfy.log`）。「/tmp に固定」という運用メモとは異なるため注意（sakura-sexy-set の Pod 情報では /tmp/comfy.log と記録されており、セッション側の起動方法が異なった可能性がある。実物スクリプトの正は /workspace）。
8. **First Block Cache の実装有無**：custom_nodes（3点）と ComfyUI 本体 `comfy/` のいずれにも該当コード（FirstBlockCache 等）なし。**未導入と確定**（STANDARD_VALUES の「条件付き採用」は実態なし。小バッチでは使わない方針とも整合）。
- 参考：今回の ComfyUI 起動実測は **38秒**（boot_comfy.sh の READY 表示。sakura-sexy-set の 108.1秒より大幅に短い。条件差の切り分けは未実施）。
