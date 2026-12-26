# Jaime（ジェミー）v0.2 — MSFS 2024 Voice Co-pilot (PM)

**[日本語](#日本語) | [English](#english)**

---

## 日本語

**Jaime（ジェイミー / Jaime Sommers）** は、Microsoft Flight Simulator 2024（VR 飛行対応）向けの音声副操縦士（PM: Pilot Monitoring）アプリケーションです。
ローカル PC の GPU / VRAM 負荷をほぼゼロに保ったまま、音声対話・判断・画面読取をクラウド側の Gemini API に任せ、ローカルは **SimConnect 常時監視・HID PTT 入力・事前読み込み音声による進入補助＆減点防止アラート** を担当します。

### 主な機能（4 カテゴリー）

1. **MSFS 専門知識 ＋ フライトプラン ＋ 36方位時計案内 ＋ 画面読取＆テキストメモ帳**
   - Gemini の世界知識＋MSFS 2024 専門知識＋必要時の Web 検索（Google Search Grounding：`「下に見える島はなにかな？」` 等に現在座標付きで回答）
   - **36 方位・時計表現による空港／ウェイポイント位置案内（`lookup_airport_coordinates`）**：機首正面を 12 時とした 10° 刻みの 36 方位表現（例：`「3時より少し右、距離4.8マイルです。」`）で、上空から見失った空港・次 WP・VOR/NDB・最寄り空港の方向と距離を即案内します（OurAirports `airports.csv`＋ライブ GPS＋`.PLN`＋SimConnect 施設キャッシュ連携）。
   - **オンデマンド画面読取＆永続テキストメモ帳（`inspect_screen` / `add_note` / `clear_notes`）**：MSFS 2024 や事前準備ツール（下見・チャート等）のフルスクリーン画面を質問時だけ 1 枚キャプチャして Gemini Vision で解析（待機コスト 0 円）。必要な項目だけを `jaime_memo.local.txt` に保存し、「メモをすべて消去して」で完全リセットできます。
   - **ミッションごとの自動切り分け＆フライトプラン再読込ツール**：SimConnect の `RequestSystemState("FlightPlan")`・MSFS 2024 標準 `CUSTOMFLIGHT.PLN`・システムイベント（`FlightLoaded` / `FlightPlanActivated` / `FlightPlanDeactivated`）を監視し、ミッション切替時に前回のプラン・会話記憶を自動リセット。
2. **副操縦士用グラスコックピット ＋ 常時フライト監視（`FlightGuard`）＋ 進入補助（`ApproachAssistant`）**
   - Python 3.13 + MIT フォーク [vendor/simconnect-py313](vendor/simconnect-py313/) により、63 項目の SimVar（計器・AP・NAV1/ILS・ライブ GPS・`AIRSPEED BARBER POLE`・ギア実展開率・オーバーヘッドライト＆キャビンサイン）を常時監視。
   - **進入補助（`start_approach_assist` / `stop_approach_assist`）**：「〇〇空港の滑走路〇〇で進入補助を開始してください」で 10 Hz 高速監視を起動（着地 1.2 秒継続で自動停止／音声で即中止可）。OurAirports `runways.csv` から滑走路開始点座標・標高・真方位を取得し（不完全なマイナー飛行場は「マイナー飛行場のためデーターが不完全です」と通知して推定モード稼働）、**3.0° 固定・5 段階仮想 PAPI**（`高い / 高め / OK / ひくめ / 低い`）・**自動高度コール**（`400 / 300 / 200 / 100 / 50 / 10 / 5`、フィート省略）・**500 ft ギア未展開警告**（`ギアがでてません`）をローカル WAV で遅延ほぼゼロ・API コスト 0 円再生します。
   - **常時フライト監視（`FlightGuard` / `set_flight_guard`）**：MSFS 2024 キャリアモードの減点前にローカル音声で先回り注意（10,000 ft 未満 250 kt 制限・高度連動 `AIRSPEED BARBER POLE` Vmo/Mmo・フラップ速度・急バンク 35° 超・10,000 ft 降下通過時の着陸灯オフ。失速警報は機体ストール警報音との干渉防止のため無効）。
   - **無音クラッシュ防止（エラー自動復旧）**：通信タイムアウトや API エラー発生時はローカルの `retry.wav`（「もう一度お願いします。」）を再生し、裏で Live 接続を静かにリセットして次回 PTT で即復帰します。
3. **即実行・復唱不要のコックピット操作（オートパイロット・ILS・オーバーヘッド）**
   - 指示を受けたら復唱確認なしで **即座に SimConnect へ送信＆再読取検証**し、設定値＋「セットしました。」で応答（安全範囲チェック・地上 AP Master 誤投入ガード・トグル誤反転防止付き）。
   - **AP / NAV1 / Direct-To**：`HDG`（数値／現在方位同期）、`HDG/ALT/VS/NAV/APR モード`、`ALT`、`VS`、`AP マスター`、`NAV1 / ILS 周波数 & CRS`（自動取得対応）、**仮想 Direct-To**（次 WP・目的地・任意ポイントへの磁方位計算＋HDG モード誘導）。
   - **オーバーヘッド（ライト＆キャビンサイン：`set_lights_and_cabin_signs`）**：着陸灯・タキシング灯・ビーコン・ナビ灯・ストロボ・レコグニション・ウィング・ロゴライト、および **禁煙サイン・シートベルトサイン** の ON/OFF（複数同時実行対応）。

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

# 4. （任意）進入補助・常時監視用のローカル音声 WAV を配置またはローカル生成
#    ご自身の録音を voices/approach/ に置くか、Gemini TTS でローカル生成（Git 除外対象）
.\.venv\Scripts\python.exe tools\generate_approach_voices.py
```

### 起動方法

```powershell
./start.ps1
```
（または `.\.venv\Scripts\python.exe run_jaime.py`）

主なオプション：
- `--mode live|rest`: 通信モード（デフォルト: `live` = **`gemini-4-live` 双方向音声ストリーミング**）
- `--idle-timeout 25`: Live セッション無操作時の自動切断秒数（デフォルト: 25 秒、待機コスト 0 円）
- `--button 5` / `--vid 0x231D` / `--pid 0x0200`: PTT HID デバイスとボタン番号（デフォルト: **VKBsim Gladiator EVO R / Button 5**。MOZA MTQ を使う場合は `--vid 0x346E --pid 0x1101 --button 65`）
- `--voices-dir voices/approach`: 進入補助・常時監視用の事前録音 WAV フォルダ（デフォルト: `voices/approach`）
- `--no-flight-guard`: 起動時の常時フライト監視をオフにする
- `--pln <path>`: 特定の `.PLN` ファイルを明示指定（省略時は MSFS 2024 のアクティブ `.PLN` を自動取得＆整合性検証）
- `--memo <path>`: テキストメモ帳ファイルのパス（デフォルト: リポジトリ直下の `jaime_memo.local.txt`）
- `--monitor <num>`: 画面読み取り対象のモニター番号（`1`=メイン画面、`0`=全モニター結合 / デフォルト: `1`）
- `--mic "USB Microphone"`: マイク検索語
- `--voice Despina`: 音声合成ボイス（デフォルト: `Despina`）
- `--mock`: MSFS 2024 なしでオフライン動作確認

### テストと公開前監査

```powershell
.\.venv\Scripts\python.exe -W error -m pytest -v
.\.venv\Scripts\python.exe tools\check_public_tree.py
.\.venv\Scripts\python.exe tools\check_public_tree.py --history
```

### ライセンスと公開除外ファイルについて

- アプリケーションおよびローカルフォーク `vendor/simconnect-py313` のソースコードは **MIT License** です（[LICENSE](LICENSE) / [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
- Microsoft の `SimConnect.dll` は同梱しません。
- `voices/approach/*.wav` などの音声ファイル（ご自身の録音および `tools/generate_approach_voices.py` で生成した Gemini TTS 音声）は権利保護および利用規約遵守のため **リポジトリに一切同梱せず**、`.gitignore` と `tools/check_public_tree.py` で Git 追跡から完全除外しています。

---

## English

**Jaime (Jaime Sommers) v0.2** is an MIT-licensed voice co-pilot (Pilot Monitoring) for **Microsoft Flight Simulator 2024** (VR-friendly, zero local GPU/VRAM overhead) built on **Python 3.13** and **Gemini API**.

### Key Capabilities

1. **MSFS Expertise, 36-Sector Clock Locator, Screen Vision & Persistent Notepad**:
   - Gemini world & MSFS 2024 expertise + on-demand Google Search grounding (`web_search`) + on-demand fullscreen screen capture (`inspect_screen`) + persistent plain-text notepad (`jaime_memo.local.txt`).
   - **36-Sector Clock Position Locator (`lookup_airport_coordinates`)**: Reports airports, live GPS next waypoint, `.PLN` waypoints, nearby VOR/NDBs, or the nearest open airport as nose-relative 10° clock directions (`12 o'clock`, `3 o'clock slightly right`, etc.) plus distance in NM.
   - Mission-isolated flight plan loading (`RequestSystemState("FlightPlan")`, `CUSTOMFLIGHT.PLN`, and flight lifecycle events).
2. **Co-pilot Glass Cockpit, Approach Assistant & Always-On FlightGuard**:
   - Vendored MIT `vendor/simconnect-py313` monitoring 63 SimVars including GPS, NAV1/ILS, `AIRSPEED BARBER POLE`, gear extension ratio, and overhead light/cabin sign switches.
   - **Approach Assistant (`start_approach_assist` / `stop_approach_assist`)**: Uses OurAirports `runways.csv` (with minor-airfield fallback callout + estimated mode) for 10 Hz monitoring of 3.0° 5-level virtual PAPI, auto height callouts (`400/300/200/100/50/10/5`), 500 ft gear-down warning, and touchdown auto-stop using preloaded local WAV clips (zero API cost).
   - **Always-On Career Mode FlightGuard (`set_flight_guard`)**: Local pre-penalty warnings for below-10,000 ft 250 kt speed limit, altitude-adjusted Vmo/Mmo (`AIRSPEED BARBER POLE`), PC-12 flap speed limits, excessive bank (>35°), and 10,000 ft descent landing-lights check.
   - **Graceful Recovery**: On transient API/timeout errors, plays local `retry.wav` and silently resets the Live WebSocket so the next PTT reconnects cleanly.
3. **Immediate Cockpit Actions (Autopilot, ILS, Direct-To, Overhead Lights & Cabin Signs)**:
   - Single-turn execution with safety guards and read-back verification for AP (`HDG/ALT/VS/NAV/APR/Master`), NAV1/ILS tuning, Virtual Direct-To, and overhead switches (`set_lights_and_cabin_signs`: Landing, Taxi, Beacon, Nav, Strobe, Recognition, Wing, Logo lights, No Smoking, and Seatbelt signs).

### Quick Start

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .\vendor\simconnect-py313 --no-build-isolation
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" --no-build-isolation
.\.venv\Scripts\python.exe tools\set_gemini_key.py

# Optional: generate local approach/guard WAV clips (Git-ignored)
.\.venv\Scripts\python.exe tools\generate_approach_voices.py

# Run Jaime (default PTT: VKBsim Gladiator EVO R Button 5)
./start.ps1
```

Licensed under the **MIT License** ([LICENSE](LICENSE)). Proprietary `SimConnect.dll` and local voice audio files (`voices/approach/*.wav`) are not distributed in this repository (see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
