# Jaime（ジェミー）v0.1 — MSFS 2024 Voice Co-pilot (PM)

**[日本語](#日本語) | [English](#english)**

---

## 日本語

**Jaime（ジェイミー / Jaime Sommers）** は、Microsoft Flight Simulator 2024（VR 飛行対応）向けの音声副操縦士（PM: Pilot Monitoring）アプリケーションです。
ローカル PC の GPU / VRAM 負荷をほぼゼロに保ったまま、音声認識・判断・音声合成をクラウド側の Gemini API に任せ、ローカルは **SimConnect 常時監視・HID PTT 入力・音声入出力** のみを担当します。

### v0.1 の 3 カテゴリー設計

1. **カテゴリー1：MSFS 専門知識 ＋ フライトプラン ＋ 画面読取＆テキストメモ帳**
   - Gemini の世界知識＋MSFS 2024 専門知識＋必要時の Web 検索（Google Search Grounding：`「下に見える島はなにかな？」` 等に現在座標付きで回答）
   - **オンデマンド画面読取＆永続テキストメモ帳（`inspect_screen` / `add_note` / `clear_notes`）**：MSFS 2024 や事前準備ツール（下見・チャート等）のフルスクリーン画面を質問時だけ 1 枚キャプチャして Gemini Vision で解析（待機コスト 0 円）。「フライトプランを見て目的地の高度・空港名・ILS 番号をメモして」で必要な項目だけを `jaime_memo.local.txt` に保存し、Live セッション切断後やミッション開始後もフライト中ずっと参照・ILS セットに活用できます。「メモをすべて消去して」でメモ帳と会話記憶を完全リセットします。
   - **ミッションごとの自動切り分け＆フライトプラン再読込ツール**：SimConnect の `RequestSystemState("FlightPlan")`・MSFS 2024 標準 `CUSTOMFLIGHT.PLN`・システムイベント（`FlightLoaded` / `FlightPlanActivated` / `FlightPlanDeactivated`）を監視し、ミッション切替時に前回のプラン・会話記憶を自動リセット。`reload_flight_plan` ツールで音声からいつでも即再読込でき、現在位置・ライブ GPS との整合性チェックで前回残骸を自動除外します（明示指定 `--pln`、デスクトップ探索 `--desktop-pln`）。
   - **空港4桁 ICAO 座標検索ツール（OurAirports 連携）**：`lookup_airport_coordinates` ツールにより、OurAirports 公開 CSV（ローカルキャッシュ）から任意の4桁 ICAO コード（`RJTT`, `OMDB`, `LFLJ` 等）の正確な緯度・経度・標高・現在地からの磁方位＆距離を瞬時に取得でき、仮想 Direct-To や `.PLN` 座標補完にも自動連携します。
2. **カテゴリー2：副操縦士用グラスコックピット（リアルタイム・テレメトリー）**
   - Python 3.13 + MIT フォーク [vendor/simconnect-py313](vendor/simconnect-py313/) により、MSFS 2024 の計器情報（位置・高度 MSL/AGL・速度・昇降率・磁方位・姿勢・AP 状態＆目標値・**NAV1 周波数 / CRS / LOC / GS**・フラップ・ギア＋**リアルタイム GPS 航法＆進入情報**）を常時監視
3. **カテゴリー3：実行できる操作（即実行・復唱不要：オートパイロット ＆ ILS 周波数セット）**
   - 機長の指示を受けたら復唱の確認待ちをせず **即座に SimConnect へ送信＆再読み取り検証**し、`「ヘディング335、セットしました。」` のように設定値＋完了の一言だけで応答します（安全範囲チェック・地上 AP Master 誤投入ガード付き）。
   - 対応操作：`HDG`（数値／現在方位同期）、`HDGモード`、`ALT`（数値／現在高度同期）、`ALTモード`、`VS`、`VSモード`、`NAVモード`、`APR（アプローチ）モード`、`APマスター`、**`NAV1 / ILS 周波数`（数値直接指定・到着滑走路からの自動取得）＆ `コース（CRS）`**、**仮想 Direct-To（次 WP・目的地・指定ポイントへの磁方位計算＋HDG モード誘導）**。

### 将来ロードマップ（v0.2+）
- `jaime/telemetry.py` と `jaime/autopilot.py` を対話層から分離しているため、今後は **Gemini Decision 2**（ミリ秒応答の非生成型マルチモーダル判断モデル）を組み合わせた山岳空港（Courchevel 等）の自動着陸支援へ拡張できる設計です。

### セットアップ（Python 3.13）

```powershell
# 1. Python 3.13 仮想環境を構築してインストール
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip setuptools wheel
.\.venv\Scripts\python.exe -m pip install -e .\vendor\simconnect-py313 --no-build-isolation
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" --no-build-isolation

# 2. Gemini API キーを Windows ユーザー環境変数へ安全に永続登録（チャットや Git に出さない）
.\.venv\Scripts\python.exe tools\set_gemini_key.py

# 3. 64-bit SimConnect.dll を配置
#    MSFS 2024 SDK 標準パス (C:\MSFS 2024 SDK\SimConnect SDK\lib\SimConnect.dll) または
#    SIMCONNECT_DLL_PATH 環境変数、あるいは Git 対象外の lib\SimConnect.dll に配置
```

### 起動方法

```powershell
./start.ps1
```
（または `.\.venv\Scripts\python.exe run_jaime.py`）

主なオプション：
- `--mode live|rest`: 通信モード（デフォルト: `live` = **`gemini-4-live` 双方向音声ストリーミング**）
- `--idle-timeout 25`: Live セッション無操作時の自動切断秒数（デフォルト: 25 秒、待機コスト 0 円）
- `--pln <path>`: 特定の `.PLN` ファイルを明示指定（省略時は MSFS 2024 のアクティブ `.PLN` を SimConnect から自動取得＆整合性検証）
- `--memo <path>`: テキストメモ帳ファイルのパス（デフォルト: リポジトリ直下の `jaime_memo.local.txt`）
- `--monitor <num>`: 画面読み取り対象のモニター番号（`1`=メイン画面、`0`=全モニター結合 / デフォルト: `1`）
- `--desktop-pln`: SimConnect で取得できない場合にデスクトップの最新 `.pln` をフォールバック使用
- `--button 65`: PTT ボタン番号（デフォルト: MOZA MTQ Throttle Panel の Button 65）
- `--mic "USB Microphone"`: マイク検索語
- `--voice Despina`: 音声合成ボイス（デフォルト: `Despina`）
- `--mock`: MSFS 2024 なしでオフライン動作確認

### 個別の単体検証ツール
- `test_simconnect.py`: MSFS 2024 SimConnect 接続・読み取り・`HEADING_BUG_SET` 書き込み検証
- `test_ptt_hid.py`: MOZA MTQ Button 65 の PUSH / RELEASE 検出検証
- `test_voice_jaime.py`: PTT ＋ マイク ＋ Gemini 音声対話の単体テスト（`--audition` で声の聴き比べ可）
- `log_telemetry.py`: 30 秒間隔（`--interval` 可変）の飛行テレメトリー CSV 記録ツール
- `test_ap_button65.py`: 滑走路上での Button 65 → AP 目標値書き込み＆再読み取りテスト

### テストと公開前監査

```powershell
.\.venv\Scripts\python.exe -W error -m pytest -v
.\.venv\Scripts\python.exe tools\check_public_tree.py
.\.venv\Scripts\python.exe tools\check_public_tree.py --history
```

### ライセンス

アプリケーションおよびローカルフォーク `vendor/simconnect-py313` のコードは **MIT License** です（[LICENSE](LICENSE) / [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。Microsoft の `SimConnect.dll` は同梱しません。

---

## English

**Jaime (Jaime Sommers) v0.1** is an MIT-licensed voice co-pilot (Pilot Monitoring) for **Microsoft Flight Simulator 2024** (VR-friendly, zero local GPU/VRAM overhead) built on **Python 3.13** and **Gemini API**.

### 3-Category Architecture (v0.1)

1. **MSFS Expertise, Flight Plan, Airport DB, Screen Vision & Plain-Text Notepad**: Gemini world & MSFS 2024 expertise + on-demand Google Search grounding (`web_search`) + **on-demand fullscreen screen capture (`inspect_screen`)** for MSFS 2024, pre-flight briefing tools, or charts (zero idle cost) + **persistent plain-text flight notepad (`jaime_memo.local.txt`, `--memo`, `add_note`, `clear_notes`)** preserved across Live idle disconnects and mission starts until explicitly cleared + **mission-isolated automatic flight plan loading** (`RequestSystemState("FlightPlan")`, default `CUSTOMFLIGHT.PLN`, and flight lifecycle events) with geographic/GPS cross-checking and on-demand `reload_flight_plan` tool + **OurAirports 4-letter ICAO coordinate lookup (`lookup_airport_coordinates`)** cached locally.
2. **Co-pilot Glass Cockpit (Telemetry)**: Continuous lightweight SimConnect polling via the vendored zero-dependency MIT package `vendor/simconnect-py313`, covering 48 SimVars including live GPS navigation/approach state and NAV1 ILS/LOC/GS receivers.
3. **Immediate Autopilot, ILS & Virtual Direct-To**: Single-turn immediate execution with envelope safety guards and read-back verification—covering HDG / ALT / VS / NAV / APR / AP Master, NAV1 ILS frequency & course tuning (`set_autopilot_actions` / `set_ils_for_runway`), and **Virtual Direct-To (`direct_to_waypoint`)** that computes magnetic bearing & distance and immediately steers via HDG mode.

### Quick Start

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .\vendor\simconnect-py313 --no-build-isolation
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" --no-build-isolation
.\.venv\Scripts\python.exe tools\set_gemini_key.py

# Run Jaime (with MSFS 2024 running)
./start.ps1
```

Licensed under the **MIT License** ([LICENSE](LICENSE)). `SimConnect.dll` is proprietary to Microsoft and is not distributed in this repository.
