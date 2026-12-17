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

---

## 2. 3 カテゴリー・アーキテクチャ（v0.1）

```
[Category 1: Knowledge & Flight Plan]        [Category 2: Glass Cockpit]
  - Gemini World Knowledge / Web Search        - TelemetryMonitor (1 Hz)
  - FlightPlanStore (MSFS 2024 .PLN XML)       - 23 SimVars (Position/Alt/IAS/AP/Flaps/Gear)
                     \                              /
                      v                            v
                 +--------------------------------------+
                 |      JaimeBrain (jaime/brain.py)     |
                 |  - Audio-in -> Reasoning + Tools     |
                 |  - Two-Phase CRM State Machine       |
                 |  - TTS Voice Synthesis               |
                 +--------------------------------------+
                    ^                                |
                    | PTT (PUSH/RELEASE) + Mic       | Confirmed AP Only
                    |                                v
        [jaime/ptt.py & audio.py]         [Category 3: AutopilotController]
                                           - Safety Envelope Guard
                                           - SimConnect Event Dispatch
                                           - Readback Verification
```

### カテゴリー1：知識とフライトプラン（`jaime/flight_plan.py`, `jaime/brain.py`）
- **手動保存不要の自動フライトプラン取得**: `SimConnect.RequestSystemState("FlightPlan")` により、MSFS 2024 がミッション／フリーフライト開始時に自動生成する内部 `.PLN`（`CUSTOMFLIGHT.PLN` 等）のパスを取得し、標準ライブラリ `xml.etree.ElementTree` で解析します（優先順位: 明示 `--pln` ＞ SimConnect 自動取得 ＞ デスクトップ `.pln` フォールバック）。出発／到着 ICAO、滑走路（`L/R/C`）、SID / STAR、ILS 等の進入・トランジション、ビジュアルパターン、巡航高度、全ウェイポイントを自動ホットリロードします。
- 地理や真下に見える島・街などの質問には、必要に応じて `web_search` ツール経由で Google Search Grounding を実行し、現在の緯度・経度・高度・磁方位を踏まえて回答します。

### カテゴリー2：副操縦士用グラスコックピット（`jaime/telemetry.py`）
- バックグラウンドスレッドが SimConnect 経由で 32 項目の計器・航法データ（緯度経度・海抜/対地高度・IAS/GS・VS・磁方位・ピッチ・バンク・接地状態・AP 各種モード＆目標値・フラップ・ギア・**ライブ GPS 航法：アクティブレグ・次ウェイポイント・距離 NM・DTK・ETE**）を軽量に更新し、スレッドセーフな最新スナップショットを保持します。
- MSFS 2024 実機検証で確認した符号規約（`PLANE PITCH DEGREES`: 負＝機首上げ、`PLANE BANK DEGREES`: 負＝右バンク）を反映し、自然な日本語の姿勢表現としてコンテキスト化します。

### カテゴリー3：実行できる操作（`jaime/autopilot.py` — v0.1 は AP 限定＋2段階 CRM 確認）
誤認識による意図しない機体操作を防ぐため、**2 段階確認（Two-Phase CRM）** を必須としています：

1. **提案（Propose）**: 機長の音声指示を受け、Gemini が `propose_autopilot_actions` を呼び出す。安全範囲チェック（高度 `0〜50,000 ft`、VS `±6,000 fpm`、地上での AP Master ON 禁止等）を通過した場合のみ提案を保留（有効期限 60 秒）し、音声で復唱（リードバック）する。**この段階では SimConnect に一切書き込まない。**
2. **承認・実行（Confirm & Execute）**: 機長が「チェック」「OK」「コレクト」等で承認すると `confirm_pending_autopilot(decision="approve")` が発火し、`AutopilotController` がターゲット値設定 → モード切替 → 0.55 秒後の再読み取り検証を行い、実機への反映結果を報告する（「キャンセル」等で即座に破棄）。

対応イベント（v0.1）：
- 目標値: `HEADING_BUG_SET`（数値または現在磁方位同期）、`AP_ALT_VAR_SET_ENGLISH`（数値または現在高度同期）、`AP_VS_VAR_SET_ENGLISH`
- モード: `AP_PANEL_HEADING_ON/OFF`（未反映時 `AP_HDG_HOLD_ON/OFF` フォールバック）、`AP_ALT_HOLD_ON/OFF`、`AP_VS_ON/OFF`、`AP_NAV1_HOLD_ON/OFF`、`AUTOPILOT_ON/OFF`

---

## 3. ローカルフォーク `vendor/simconnect-py313` の主要改修点

1. **PEP 621 / PEP 639 化と依存ゼロ化**: `setup.py` / `pkg_resources` / `distutils` / 外部 CLI・Web UI 依存を排除し、`importlib.resources` + `pathlib.Path` へ移行。
2. **Python 3.13 `ctypes` 厳格化対応**: `DispatchProc` コールバックのキャッシュ、`STRING256` 書き込み時の UTF-8 変換、`send_event` の 32-bit `DWORD` マスク、MSFS 2024 SDK で廃止された旧 FSX エクスポート欠損への耐性確保（必須 8 関数は厳格チェック）。
3. **実機飛行テストで発見したキャッシュバグの修正**: フォーク元の `get_simdata()` が `while not dd.simdata:` で待機していたため 2 回目以降の呼び出しで初回キャッシュを返し続ける不具合を修正し、毎回新しい応答パケット受信を待つよう改修（回帰テスト追加済み）。

---

## 4. リポジトリ構成

| パス | 役割 |
|---|---|
| `jaime/` | Jaime v0.1 本体パッケージ（`flight_plan.py`, `telemetry.py`, `autopilot.py`, `audio.py`, `ptt.py`, `brain.py`, `app.py`） |
| `run_jaime.py` | Jaime v0.1 起動エントリーポイント |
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
