# Jaime（ジェミー）開発引き継ぎメモ / Status & Next Steps

## 現在の到達点（v0.2：PC-12 キャリアミッション実戦・進入補助・常時監視・オーバーヘッド操作対応）

- **キャラクター・声**: 副操縦士 **Jaime Sommers（ジェイミー・ソマーズ）** ／ 呼称 **「機長」** ／ **`gemini-4-live`** ＋ **`Despina`** 音声
- **デフォルト PTT**: **VKBsim Gladiator EVO R / Button 5**（`VID=0x231D`, `PID=0x0200` / `--vid --pid --button` で任意 HID 変更可）
- **ワンコマンド起動**: `./start.ps1`（引数透過対応：`./start.ps1 --mock` 等）
- **主要機能**:
  1. **知識 ＋ 36 方位時計位置案内 ＋ フライトプラン ＋ 画面読取＆メモ帳**:
     - Gemini 世界知識 ＋ 必要時 `web_search`（Google Search Grounding）
     - **36 方位時計案内（`lookup_airport_coordinates`）**: 機首正面を 12 時とした 10° 刻み（`○時` / `○時より少し右` / `○時より少し左`）と距離（NM）で、空港・次 WP・`.PLN` WP・VOR/NDB・最寄り空港を即案内。
     - **ミッション分離＆自動リセット**: `FlightLoaded` / `FlightPlanActivated` / `FlightPlanDeactivated`＋機体変更・長距離移動検知で前回プラン・会話記憶・進入補助・監視クールダウンを自動リセット。
     - **オンデマンド画面読取＆永続テキストメモ帳（`inspect_screen` / `add_note` / `clear_notes`）**: フルスクリーン 1 枚キャプチャ＋`jaime_memo.local.txt` 保存・全消去。
  2. **副操縦士用グラスコックピット ＋ 進入補助 ＋ 常時フライト監視**:
     - `vendor/simconnect-py313`（MIT・Python 3.13・ゼロ依存）で 63 SimVar（計器・AP・NAV1/ILS・ライブ GPS・`AIRSPEED BARBER POLE`・ギア実展開率・オーバーヘッドライト＆サイン）を監視。
     - **進入補助（`ApproachAssistant` / `start_approach_assist` / `stop_approach_assist`）**: OurAirports `runways.csv` から滑走路開始点・標高・真方位を取得（マイナー飛行場は警告コール＋推定モード、100 NM 超誤爆ガード・方位自動滑走路選択あり）。10 Hz 監視で 3.0° 5 段階仮想 PAPI（起動時＆状態変化時）・自動高度コール（400/300/200/100/50/10/5、フィートなし）・500 ft ギア未展開警告・着地自動停止をローカル WAV で 0 円再生。
     - **常時フライト監視（`FlightGuard` / `set_flight_guard`）**: 10,000 ft 未満 250 kt 制限・高度連動 Vmo/Mmo・PC-12 フラップ速度・急バンク（35°超）・10,000 ft 降下時着陸灯オフを MSFS 減点前にローカル警告（失速警報は機体警報音との重複防止のため無効）。
     - **エラー自動復旧**: 通信エラー・タイムアウト時はローカル `retry.wav`（「もう一度お願いします。」）を再生し、Live 接続を静かにリセットして次 PTT で自動復帰。
  3. **復唱なし即時実行（AP ＋ ILS ＋ 仮想 Direct-To ＋ オーバーヘッド操作）**:
     - `set_autopilot_actions` / `set_ils_for_runway` / `direct_to_waypoint`
     - `set_lights_and_cabin_signs`: 着陸灯・タキシング灯・ビーコン・ナビ灯・ストロボ・レコグニション・ウィング・ロゴライト・禁煙サイン・シートベルトサイン（実機 PC-12 NGX VIP で 10/10 検証済み、トグル誤反転防止・再読取検証付き）。
- **音声アセット＆公開監査**:
  - `voices/approach/*.wav`（ローカル生成スクリプト `tools/generate_approach_voices.py`）は `.gitignore` と `tools/check_public_tree.py` の二重防御で Git 公開対象外。
  - `pytest -W error -v`: **28 / 28 PASS**（警告ゼロ）
  - `tools/check_public_tree.py` & `--history`: 全コミット PASS（MIT 公開中）

## 今後の進め方

1. **実フライト・YouTube デモ撮影（サバ島 TNCS 等）での仕上げ**
2. **最終目標 v1.0**: **Gemini Decision 2**（ミリ秒応答の非生成型マルチモーダル判断モデル）を統合し、フランス・アルプスの難関山岳空港 **LFLJ（Courchevel Altiport）** への着陸を達成する
