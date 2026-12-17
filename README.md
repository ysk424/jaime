# Jaime（ジェミー）v0.1 — MSFS 2024 Voice Co-pilot (PM)

**[日本語](#日本語) | [English](#english)**

---

## 日本語

**Jaime（ジェイミー / Jaime Sommers）** は、Microsoft Flight Simulator 2024（VR 飛行対応）向けの音声副操縦士（PM: Pilot Monitoring）アプリケーションです。
ローカル PC の GPU / VRAM 負荷をほぼゼロに保ったまま、音声認識・判断・音声合成をクラウド側の Gemini API に任せ、ローカルは **SimConnect 常時監視・HID PTT 入力・音声入出力** のみを担当します。

### v0.1 の 3 カテゴリー設計

1. **カテゴリー1：ジェイミーの知識 ＋ フライトプラン**
   - Gemini の世界知識＋必要時の Web 検索（Google Search Grounding：`「下に見える島はなにかな？」` 等に現在座標付きで回答）
   - **PC への手動保存不要でフライトプランを自動取得**：SimConnect の `RequestSystemState("FlightPlan")` で MSFS 2024 が内部生成するアクティブな `.PLN`（`CUSTOMFLIGHT.PLN` 等）を自動検出・ホットリロード（VFR / IFR・SID / STAR・到着滑走路・ILS 進入・全ウェイポイント対応。未検出時のみデスクトップの `.pln` をフォールバック、または `--pln` で明示指定可能）
2. **カテゴリー2：副操縦士用グラスコックピット（リアルタイム・テレメトリー）**
   - Python 3.13 + MIT フォーク [vendor/simconnect-py313](vendor/simconnect-py313/) により、MSFS 2024 の計器情報（位置・高度 MSL/AGL・速度・昇降率・磁方位・姿勢・AP 状態＆目標値・フラップ・ギア＋**リアルタイム GPS 航法：次ウェイポイント・残り距離 NM・推奨針路 DTK・ETE**）を常時監視
3. **カテゴリー3：実行できる操作（v0.1 はオートパイロット操作のみ ＋ 2段階 CRM 確認）**
   - 機長の指示（例：`「ジェイミー、現在の進行方向をヘディングモードにして、ヘディングモードをオンにして」`）に対し、ジェイミーはまず **設定内容を復唱（リードバック）して確認を求めます**（この時点では未実行）。
   - 機長が **`「チェック」` / `「OK」` / `「コレクト」`** 等で承認すると SimConnect で実行し、再読み取り検証して完了報告します（`「キャンセル」` で破棄）。
   - 対応 AP 操作：`HDG`（数値／現在方位同期）、`HDGモード`、`ALT`（数値／現在高度同期）、`ALTモード`、`VS`、`VSモード`、`NAVモード`、`APマスター`（安全範囲チェック・地上 AP Master 誤投入ガード付き）。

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

### 起動方法（Jaime v0.1）

```powershell
.\.venv\Scripts\python.exe run_jaime.py
```

主なオプション：
- `--mode live|rest`: 通信モード（デフォルト: `live` = **`gemini-4-live` 双方向音声ストリーミング**）
- `--idle-timeout 25`: Live セッション無操作時の自動切断秒数（デフォルト: 25 秒、待機コスト 0 円）
- `--pln <path>`: 特定の `.PLN` ファイルを明示指定（省略時は MSFS 2024 のアクティブ `.PLN` を SimConnect から自動取得、未検出時はデスクトップの最新 `.pln` へフォールバック）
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

1. **Knowledge & Flight Plan**: Gemini world knowledge + on-demand Google Search grounding (`web_search` tool for landmarks/islands below current coordinates) + **zero-save automatic flight plan loading** via SimConnect `RequestSystemState("FlightPlan")` (reads MSFS 2024's live `CUSTOMFLIGHT.PLN` including SID/STAR/ILS approaches and waypoints, with Desktop `.pln` fallback).
2. **Co-pilot Glass Cockpit (Telemetry)**: Continuous lightweight SimConnect polling via the vendored zero-dependency MIT package `vendor/simconnect-py313`, including live GPS navigation legs (next waypoint, distance NM, desired track, ETE).
3. **Confirmed Autopilot Control (v0.1)**: Two-phase CRM safety workflow—Jaime reads back proposed AP settings (HDG / ALT / VS / NAV / AP Master, including syncing heading to current magnetic heading) and only executes on SimConnect after the Captain confirms (`"チェック"` / `"OK"` / `"コレクト"`), followed by read-back verification.

### Quick Start

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .\vendor\simconnect-py313 --no-build-isolation
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" --no-build-isolation
.\.venv\Scripts\python.exe tools\set_gemini_key.py

# Run Jaime v0.1 (with MSFS 2024 running)
.\.venv\Scripts\python.exe run_jaime.py
```

Licensed under the **MIT License** ([LICENSE](LICENSE)). `SimConnect.dll` is proprietary to Microsoft and is not distributed in this repository.
