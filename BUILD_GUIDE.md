# ビルド・登録の手順書（GitHub Actions → GHCR → RunPod）

作成：2026-12-15（Docker イメージ化の準備作業）
ビルド環境は本人が「GitHub でいい」と決定済み。本書が正式版の手順。
前提資料：[INVENTORY.md](INVENTORY.md)（現行環境の棚卸し）、[Dockerfile](Dockerfile)。

## 1. 全体像

```
GitHub リポジトリ（Dockerfile 等）
  └─ GitHub Actions（.github/workflows/build.yml）
       └─ ビルド → GHCR (ghcr.io/<owner>/myu-comfyui:<tag>) へ push
            └─ RunPod デプロイ時に imageName を差し替えて Pod 起動
                 └─ Network Volume (myu-prod) を /workspace にマウント（従来どおり）
```

- イメージに入るのはコードと依存だけ（ComfyUI 本体＋ノード3点＋venv 依存）。モデル類は従来どおり Volume 据え置きで、イメージ側 ComfyUI からは `extra_model_paths.yaml` で参照する。**モデルファイルの移動は不要**。
- 完成イメージは 15GB 前後の見込み（ベースの runpod/pytorch devel が大半）。

## 2. リポジトリ構成

リポジトリ直下に以下を置く（本フォルダ `~/workspace/docker-prep/` の中身がそのまま雛形）：

```
.github/workflows/build.yml   ← 本書の雛形ファイル
Dockerfile
requirements-pins.txt
extra_model_paths.yaml
entrypoint.sh
INVENTORY.md / BUILD_GUIDE.md （ドキュメント。置いても害はない）
```

## 3. ビルドの前に潰すこと（INVENTORY.md §8 の未確認事項）

ワークフローの入力（COMFYUI_REF 等）が実測値でないと、現行と違うバージョンのノードが焼かれてしまう。**短時間の Pod セッションを1回立てて、Volume 実物から以下を取得する**のが実行段の最初の作業：

1. `git -C /workspace/ComfyUI remote -v` と `rev-parse HEAD`
2. PuLID_ComfyUI／ComfyUI-Impact-Pack／seedvr2_videoupscaler 各フォルダの `rev-parse HEAD` と remote
3. `/workspace/venv/bin/python -c "import torch; print(torch.__version__)"`（2.4.0 か 2.4.1 かの確定。ベースイメージのタグ選択に影響）
4. `/workspace/venv/bin/pip freeze` 全量（Dockerfile の依存と突き合わせ。特に rotary-embedding-torch／gguf／omegaconf の版）
5. EVA-CLIP モデルの実配置パス、pylibs の用途、Pod 側 boot_comfy.sh の現行ログ出力先

取得した値は Dockerfile の ARG 初期値にも反映しておくと、タグ push だけでも同じ内容が焼ける。

## 4. GitHub Actions でのビルド手順

1. §7 の判断事項（アカウント・公開範囲）が決まったら、リポジトリを作成する。
2. §2 のファイルをリポジトリへ push する。
3. Actions タブ → `build-image` → **Run workflow** で、§3 で取得した3つの commit を入力して実行する。
   - 以後は Git タグ `v*` の push でも同じワークフローが回る（タグ名がそのままイメージタグになる）。
4. 完了後、GHCR のパッケージ `myu-comfyui` にタグが付いていることを確認する。
   - タグ運用：`latest` は動作確認が済んだものだけに付け替え、普段の指定は **`sha-xxxxxxx` か `v*` の固定タグ**を使う（`latest` 追随だと「昨日と同じ環境」が崩れるため）。

### 既知のリスク（ビルド段）
- **ランナーのディスク不足**：GitHub ホストランナーの空き容量は大型イメージのビルドで逼迫しやすい。雛形にはディスク解放ステップ（jlumbroso/free-disk-space）を入れてある。それでも不足する場合は、レイヤーを分けた中間イメージ化や、self-hosted ランナーが次の手になる。
- **ビルド時間**：初回は pip 投入が重く 30〜60 分の見込み。GitHub Actions の無料枠（プライベートリポジトリは月 2,000 分が目安。要・最新確認）との兼ね合いは §7。
- **GHCR の保存容量**：プライベートパッケージは無料枠の保存容量が小さい（目安 500MB。要・最新確認）ため、15GB 級のイメージは従量課金の対象になる見込み。§7 の公開範囲の判断と直結する。

## 5. GHCR の公開範囲と、RunPod から pull するための認証

| 方式 | RunPod 側の pull | 費用・枠 | 備考 |
|---|---|---|---|
| パッケージを **Public** | 認証なしで pull 可 | GHCR の保存・転送は実質無料の扱い（要・最新確認）。Actions の実行分数はリポジトリの公開範囲側のルールに従う | イメージの中身はコードと依存のみで、モデル・鍵・個人情報は入っていない。ただし自作スタックの構成は第三者から見える状態になる |
| パッケージを **Private** | **レジストリ認証が必須**（下記） | 保存容量の従量課金が発生する見込み | 中身を外に見せない代わりのコストと手間 |

### Private の場合の RunPod 側認証設定
1. GitHub で Personal Access Token を発行する（classic PAT で `read:packages` スコープ。対象アカウントはパッケージの所有者）。
2. RunPod のテンプレート（またはデプロイ指定）で **Container Registry Auth** に、レジストリ `ghcr.io`／ユーザー名＝GitHub ユーザー名／パスワード＝上記 PAT を登録する。
3. PAT はイメージ取得専用として扱い、他の用途と共用しない。失効・漏洩時は PAT を無効化すれば pull だけが止まる。
4. 当方の運用（rp_ops.py の API デプロイ）でレジストリ認証をどう渡すかは、実行段の初回に RunPod の現行仕様で確認する（テンプレート経由が本命）。

## 6. RunPod への指定方法

現行の `~/workspace/runpod-build/rp_ops.py` の deploy 指定を、以下だけ差し替える：

- `imageName`: `runpod/pytorch:2.4.0-py3.11-cuda12.4.1-devel-ubuntu22.04` → `ghcr.io/<owner>/myu-comfyui:<固定タグ>`
- 変更しないもの：Volume（myu-prod を `/workspace` にマウント）、ポート（`22/tcp, 8188/http`）、環境変数 `PUBLIC_KEY`、コンテナディスク 20GB（イメージ展開後の空きとして従来どおり。不足するようなら実行段で増やす）
- Private パッケージの場合は §5 のレジストリ認証をテンプレート側に設定してからデプロイする。
- **ロールバック**：imageName を標準イメージに戻せば従来フロー（Volume の boot_comfy.sh 起動）にそのまま戻れる。Volume 側の ComfyUI・venv はイメージ化後も消さずに残しておく（少なくとも移行確認が終わるまで）。

### 起動フローの変化
- 従来：SSH 接続 → `/workspace/boot_comfy.sh` を手で実行 → READY 待ち
- イメージ版：エントリポイントが SSH（sshd）を用意した上で ComfyUI を自動起動する。運用者は SSH で入ってランナーを回すだけになる想定。
- **要注意**：RunPod 標準イメージはプラットフォーム側の開始処理で SSH を用意している。当方の entrypoint.sh は `PUBLIC_KEY` から authorized_keys を作って sshd を自前で立てる設計だが、**初回起動で SSH が実際に通るかは未検証**。通らない場合は、エントリポイントを「ComfyUI を自動起動しない（従来どおり SSH 後にスクリプト起動）」形に倒すのがフォールバック。

### ランナーの python パスの扱い（移行時の作業）
- 現行ランナーは `/workspace/venv/bin/python` 前提（システム python で走らせると cv2 不足で即死する実績あり）。
- イメージ版の venv は `/opt/venv`。移行時にどちらかを実施する：
  - (a) ランナー側の参照を `/opt/venv/bin/python` に書き換える（本命。対象は tools/ とセッション用ランナーの起動方法）
  - (b) Volume の旧 venv を退避した上で、互換シンボリックリンク `/workspace/venv -> /opt/venv` を張る（応急）
- あわせて、Volume 側の旧 ComfyUI ツリーは models/ の置き場として引き続き使う（extra_model_paths.yaml が指している先）。本体コード部分は使われなくなるが、消すのは移行確認の後。

## 7. 本人の判断・用意が必要なもの

ビルド実行に進むには、以下が本人の判断または用意を要する：

1. **GitHub アカウント**：リポジトリと GHCR の所有者になるアカウント（個人／Organization のどちらか、既存アカウントの有無）。当方はアカウント作成やログイン情報の受け取りは行わない。
2. **リポジトリとパッケージの公開範囲**：Public（費用は軽いが構成が見える）か Private（保存容量の従量課金＋PAT 発行と RunPod 側認証設定の手間）。§4・§5 の費用目安は GitHub の料金ページで最新を確認してから決めること。
3. **（Private の場合）PAT の発行**：`read:packages` の classic PAT を本人が発行し、RunPod のレジストリ認証に登録する作業（トークン文字列そのものをチャットに貼る必要はない。登録は RunPod の設定画面で行う）。
4. **未確認事項の取得セッションの可否**：§3 の値取りに短時間の Pod 起動（数分・数セント規模）が要る。その実施タイミングの判断。
5. **イメージ名とタグ運用の確定**：`ghcr.io/<owner>/myu-comfyui` の owner と、固定タグ運用（§4）で進めてよいか。

## 8. 初回起動での確認項目（移行確認チェックリスト）

新しいイメージで Pod を立てたら、従来実測と比較しながら以下を確認する：

- [ ] SSH が通る（承認カード→接続。entrypoint の sshd が機能しているか）
- [ ] ComfyUI が自動起動し `/system_stats` が応答する
- [ ] **起動時間の比較計測**：ComfyUI 起動（現行 108.1秒／旧 62〜70秒）→ イメージ版で何秒か。あわせてチェックポイント読み込み（現行 約57秒）と LoRA チェーン読み込み（現行 約181秒）も同じプローブで再測する。**見込み**：速くなるのは ComfyUI 起動のうち「本体・ノード・venv の Volume 越し読み」分のみで、モデル読み込み2件は Volume 据え置きのため原則変わらない。効果判定はこの切り分けでする
- [ ] ノード登録：`/object_info` に PulidModelLoader／ApplyPulid、Impact-Pack 系、SeedVR2 系ノードが揃っている
- [ ] モデルが見える：extra_model_paths 経由でチェックポイント・LoRA・SEEDVR2・pulid・insightface が列挙される
- [ ] スモーク生成1件（標準設定：Pony V15＋キャラ LoRA＋nsfw ×0.5、832×1216）が通る
- [ ] 仕上げスモーク：PuLID 仕上げ1件＋SeedVR2 2倍拡大1件が通る（モデル初回読み込みの有無と所要も記録）
- [ ] ランナー（runner3 系）を §6 の python パスで実行できる
- [ ] 終了処理：Terminate＋API で Pod 一覧が空であることを確認（従来どおり）
- [ ] 結果をセッション記録に残し、起動時間の比較をランブックへ反映するか判断する

## 決定事項（2026-12-15 本人）
- ビルド環境は GitHub（Actions → GHCR）。
- 公開範囲は **Public**（無料枠で運用。中身はOSSソフトと設定のみで、モデル・認証情報は含めない方針を維持すること）。
- バージョン値取り（commit・pip freeze 等）は、次回 RunPod セッションの冒頭に抱き合わせで実施してよい（専用セッションは立てない）。
- GitHub アカウントは 2026-12-15 に Muse 専用として作成済み：ユーザー名 **myu-muse**（メールは mumumu@muse.ai、パスワードは Secure Vault 保存）。イメージ名は `ghcr.io/myu-muse/myu-comfyui` で確定。Actions から GHCR への push はリポジトリの GITHUB_TOKEN で行うため PAT は不要（Public 前提）。
