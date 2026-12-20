# Jaime（ジェミー）v0.1 設計・アーキテクチャドキュメント（公開用）

**Jaime（ジェミー / Jaime Sommers）** は、Microsoft Flight Simulator 2024（VR 飛行対応）のための MIT ライセンス音声副操縦士（PM: Pilot Monitoring）です。
ローカル PC の GPU / VRAM 負荷を増やさず、誰でも自分の環境・AI ツールで拡張・カスタムできるクリーンな基盤を目指して設計されています。

---

## 1. 基本方針と技術選定

| 観点 | 設計判断 | 理由 |
|---|---|---|
| 実行環境 | **Python 3.13**（`.venv`） | 現行の 3D / VFX ツール（Blender 5.2 LTS / 5.3 等）と世代を揃えつつ長期サポートを確保 |
| SimConnect 基盤 | `patricksurry/pysimconnect`（**MIT**）を `vendor/simconnect-py313/` としてローカルフォーク | `odwdinc/Python-SimConnect` は **AGPL-3.0** のため MIT 公開と非互換。MIT ベースから不要依存を除きゼロ依存コア化 |
| `SimConnect.dll` | リポジトリへ同梱せず外部参照（`SIMCONNECT_DLL_PATH` / MSFS 2024 SDK 標準パス / `lib/SimConnect.dll`） | Microsoft のプロプライエタリ DLL を再配布せず、64-bit PE 検証付きで安全に読み込むため |
| PTT 入力 | Windows 標準 HID API（`hid.dll` + `OVERLAPPED` 共有読み取り） | JoyToKey 等の常駐ツールを不要にし、32 ボタン上限（`winmm.dll`）を超えて 128 ボタン級スロットルに非競合対応 |
| 音声入出力 | `sounddevice` の `RawInputStream` / `RawOutputStream`（WASAPI 共有モード）＋ 200 ms プリロール常時リングバッファ・150 ms ポストロール・前後 150 ms 無音パディング・非同期ビープ | MSFS 2024 / VR オーディオ（Virtual Desktop 等）と非競合で同時再生しつつ、「チェック」「OK」等の短い 1 単語でも頭切れ・語尾切れを完全に防ぐため（PTT 開始遅延 0.7 ms） |
| AI 推論・音声 | **Gemini 4 Live API（`gemini-4-live` / WebSocket 双方向音声ストリーミング）** ＋ オンデマンド自動接続＆無操作 25 秒自動切断（REST フォールバック併用） | VR 飛行中のローカル GPU / VRAM 消費をゼロに保ちつつ、初声まで約 **0.5〜0.9 秒**の高速応答と待機中コスト 0 円を両立するため |
| 画面読取・メモ帳 | `mss` + `Pillow` オンデマンド JPEG キャプチャ（最大 1920×1080）＋ UTF-8 プレーンテキストメモ帳（`jaime_memo.local.txt`） | 待機コスト 0 円を維持しつつ MSFS 2024 や事前準備ツール（下見・チャート等）の画面を高精細に読み取り、必要な要点だけを永続メモ化してフライト中に活用するため |

---

## 2. 3 カテゴリー・アーキテクチャ

```
[Category 1: Knowledge, Screen Vision & Notepad]     [Category 2: Glass Cockpit]
  - Gemini MSFS Expertise / Web Search                 - TelemetryMonitor (1 Hz, 48 SimVars)
  - ScreenCapturer (On-demand Fullscreen Vision)       - Position/Alt/IAS/AP/NAV1/ILS/Flaps/Gear
  - FlightNotepad (jaime_memo.local.txt)               - Live GPS Legs + Approach + Mission Events
  - FlightPlanStore + AirportDatabase (OurAirports)
                      \                                   /
                       v                                 v
                  +-------------------------------------------+
                  |  GeminiLiveBrain / JaimeBrain             |
                  |  - Audio-in -> Reasoning + Function Tools |
                  |  - Instant AP / ILS / Direct-To Execution |
                  |  - inspect_screen / add_note / clear_notes|
                  |  - reload_flight_plan / lookup_airport    |
                  +-------------------------------------------+
                     ^                                     |
                     | PTT (PUSH/RELEASE) + Mic            | Validated AP / NAV1
                     |                                     v
         [jaime/ptt.py & audio.py]              [Category 3: AutopilotController]
                                                  - Safety Envelope Guard
                                                  - SimConnect Event Dispatch
                                                  - Readback Verification
```

### カテゴリー1：MSFS 専門知識・画面読取・テキストメモ帳・フライトプラン・空港 DB（`jaime/screen.py`, `jaime/notepad.py`, `jaime/flight_plan.py`, `jaime/airports.py`, `jaime/live_brain.py`）
- **オンデマンド画面読取（`inspect_screen`）**: 機長から画面確認を依頼された瞬間だけモニター画面（MSFS 2024、下見ソフト、フライトプラン、チャート等）を 1 枚 JPEG キャプチャし、Gemini Vision で高精細に解析します。常時動画送信を行わないため待機コストは 0 円のまま維持されます。
- **永続テキストメモ帳（`add_note` / `clear_notes` / `jaime_memo.local.txt`）**: 画面から読み取った必要な項目（目的地空港名・標高・座標・ILS 周波数等）や口頭メモを UTF-8 プレーンテキストファイルへ保存し、毎ターンのコンテキストへ自動添付します（Windows メモ帳での手動編集も即反映）。25 秒の Live アイドル切断やミッション切替後もメモは保持され、機長が「メモをすべて消去して」と指示したときだけメモ帳と会話記憶を同時に完全リセットします。
- **ミッション分離＆自動フライトプラン取得**: `SimConnect.RequestSystemState("FlightPlan")` およびシステムイベント（`FlightLoaded` / `FlightPlanActivated` / `FlightPlanDeactivated`）を監視し、新しいミッション／フライトへ切り替わると前回のフライトプランキャッシュと Live/REST の会話記憶を自動リセットします。SimConnect が空を返した場合も MSFS 2024 標準の `CUSTOMFLIGHT.PLN` を探索し、現在位置・ライブ GPS との整合性チェックを通過したもののみ採用します（前回フライトの残骸を自動除外）。
- **音声ツールによる明示的な再読込（`reload_flight_plan`）**: 「フライトプランを読み直して」と指示するとキャッシュを破棄して最新プランを再取得します（必要時は `force=true` による強制読込にも対応）。
- **全世界の空港4桁 ICAO 座標検索（`lookup_airport_coordinates`）**: OurAirports のパブリックドメイン CSV（`airports.csv`）を初回オンデマンド取得＋ローカルディスクキャッシュし、任意の 4 桁 ICAO コード（例: `RJTT`, `OMDB`, `OMAL`, `LFLJ`）から空港名・正確な WGS84 緯度経度・標高・現在地からの磁方位＆距離を瞬時に算出します。座標が省略された `.PLN` の自動補完や、仮想 Direct-To / ILS 検索にも内部連携します。
- 地理や真下に見える島・街などの質問には、必要に応じて `web_search` ツール経由で Google Search Grounding を実行し、現在の緯度・経度・高度・磁方位を踏まえて回答します。

### カテゴリー2：副操縦士用グラスコックピット（`jaime/telemetry.py`）
- バックグラウンドスレッドが SimConnect 経由で 48 項目の計器・航法データ（緯度経度・海抜/対地高度・IAS/GS・VS・磁方位/真方位・ピッチ・バンク・接地状態・AP 各種モード＆目標値・**NAV1 Active/Standby 周波数・CRS・LOC/GS 受信状態**・フラップ・ギア・**ライブ GPS 航法：アクティブレグ・次ウェイポイント座標/方位/距離 NM/DTK/ETE・GPS 進入情報**）を常時更新します。
- MSFS 2024 実機検証で確認した符号規約（`PLANE PITCH DEGREES`: 負＝機首上げ、`PLANE BANK DEGREES`: 負＝右バンク）および実測の磁気偏差（`HDG_MAG - HDG_TRUE`）を用いて正確な日本語の姿勢・方位計算を行います。

### カテゴリー3：実行できる操作（`jaime/autopilot.py` — 復唱なし即時実行＋安全ガード）
実フライト（特に悪天候・進入・繁忙局面）でのタイムラグをなくすため、**安全範囲ガード付き 1 段階即時実行**を採用しています：

1. **安全ガード検証**: 高度 `0〜50,000 ft`、VS `±6,000 fpm`、NAV1 周波数 `108.00〜117.95 MHz`、地上での AP Master ON 禁止などをコード側で厳格チェック。異常値のみ実行せず理由を報告。
2. **即時実行＆再読取検証**: `AutopilotController` が SimConnect へ即時送信し、約 0.45 秒後に再読み取りして実機反映を検証（未反映時は `AP_HDG_HOLD_*` や `NAV1_STBY_SET_HZ` + `NAV1_RADIO_SWAP` の自動フォールバックを実行）。
3. **極短完了報告**: 「ヘディング335、セットしました。」「RWY 12L ILS 109.50、コース121、セットしました。」のように設定値＋「セットしました。」だけで返答。

対応ツール＆イベント：
- **`set_autopilot_actions`**: `HEADING_BUG_SET`（数値／現在方位同期）、`AP_ALT_VAR_SET_ENGLISH`（数値／現在高度同期）、`AP_VS_VAR_SET_ENGLISH`、`AP_PANEL_HEADING_ON/OFF`、`AP_ALT_HOLD_ON/OFF`、`AP_VS_ON/OFF`、`AP_NAV1_HOLD_ON/OFF`、`AP_APR_HOLD_ON/OFF`、`AUTOPILOT_ON/OFF`、`NAV1_RADIO_SET_HZ`（未反映時 `NAV1_STBY_SET_HZ` + `NAV1_RADIO_SWAP`）、`VOR1_SET`
- **`set_ils_for_runway`**: 到着滑走路や指定滑走路の ILS 周波数・ローカライザーコースを MSFS 2024 SimConnect 施設キャッシュ（`RequestFacilitiesList` の VOR/Airport）から検索し、遠距離の場合は Web 検索で補完して即座に NAV1 アクティブ＋CRS へセット
- **`direct_to_waypoint`（仮想 Direct-To）**: 次ウェイポイント・目的地・指定 ICAO/WP への正確な磁方位（実測磁気偏差補正）と距離（NM）を計算し、即座に HDG バグ設定＋HDG モード ON で機首を目標方向へ向ける（G1000/G3000 画面を触らず全機種・キャリアミッション安全）

---

## 3. ローカルフォーク `vendor/simconnect-py313` の主要改修点

1. **PEP 621 / PEP 639 化と依存ゼロ化**: `setup.py` / `pkg_resources` / `distutils` / 外部 CLI・Web UI 依存を排除し、`importlib.resources` + `pathlib.Path` へ移行。
2. **Python 3.13 `ctypes` 厳格化対応**: `DispatchProc` コールバックのキャッシュ、`STRING256` 書き込み時の UTF-8 変換、`send_event` の 32-bit `DWORD` マスク、MSFS 2024 SDK で廃止された旧 FSX エクスポート欠損への耐性確保（必須 8 関数は厳格チェック）。
3. **実機飛行テストで発見したキャッシュバグの修正**: フォーク元の `get_simdata()` が `while not dd.simdata:` で待機していたため 2 回目以降の呼び出しで初回キャッシュを返し続ける不具合を修正し、毎回新しい応答パケット受信を待つよう改修（回帰テスト追加済み）。

---

## 4. リポジトリ構成

| パス | 役割 |
|---|---|
| `jaime/` | Jaime 本体パッケージ（`airports.py`, `flight_plan.py`, `notepad.py`, `screen.py`, `telemetry.py`, `autopilot.py`, `audio.py`, `ptt.py`, `live_brain.py`, `brain.py`, `app.py`） |
| `start.ps1` | PowerShell ワンコマンド起動ランチャー（`./start.ps1`） |
| `run_jaime.py` | Jaime 起動エントリーポイント |
| `vendor/simconnect-py313/` | Python 3.13 / MSFS 2024 対応 MIT SimConnect ラッパー |
| `test_simconnect.py` | SimConnect 接続・読み書きの最小 CLI テスト |
| `test_ptt_hid.py` | HID ボタンの PUSH / RELEASE 検出テスト |
| `test_voice_jaime.py` | PTT ＋ マイク ＋ Gemini 音声対話の単体テスト（`--audition` 付き） |
| `log_telemetry.py` | 定期（デフォルト 30 秒）テレメトリー CSV 記録ツール |
| `test_ap_button65.py` | 滑走路上でのボタン押下 → AP 書き込み＆再読み取りテスト |
| `tests/` | 自動単体テスト（`test_foundation.py`, `test_v01.py`） |
| `tools/set_gemini_key.py` | `GEMINI_API_KEY` を安全に Windows ユーザー環境変数へ永続登録する GUI |
| `tools/check_public_tree.py` | 公開前の秘密情報・`.dll`・個人パス混入監査スクリプト |

---

## 5. 今後のロードマップ

- **v0.1（完了・実機確認フェーズ）**: 3 カテゴリー基盤、2 段階 CRM AP 操作、`.PLN` 連携、Web 検索、日英ドキュメント＆MIT 公開
- **v0.2（飛行監視コールアウト）**: ローカル監視ループによる高度・降下率・ギア・フラップ等の能動コールアウト追加
- **v1.0 マイルストーン（Gemini Decision 2 統合 → LFLJ 着陸達成）**: ミリ秒応答の非生成型マルチモーダル判断モデル（Gemini Decision 2）を `telemetry.py` と制御層へ接続し、フランス・アルプスの山岳空港 **LFLJ（Courchevel Altiport）** への着陸を達成した時点で **v1.0** とする
