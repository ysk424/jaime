# Jaime（ジェミー）開発引き継ぎメモ / Status & Next Steps

## 現在の到達点（実機キャリアミッション運用・悪天候 ILS 進入対応レベル）

- **キャラクター・声**: 副操縦士 **Jaime Sommers（ジェイミー・ソマーズ）** ／ 呼称 **「機長」** ／ **`gemini-4-live`** ＋ **`Despina`** 音声
- **ワンコマンド起動**: `./start.ps1`（引数透過対応：`./start.ps1 --mock` 等）
- **3 カテゴリー機能 ＋ オンデマンド音声ツール群**:
  1. **知識 ＋ フライトプラン ＋ 空港データベース**:
     - Gemini 世界知識 ＋ 必要時 `web_search`（Google Search Grounding）
     - **ミッション分離＆自動リセット**: SimConnect のシステムイベント（`FlightLoaded` / `FlightPlanActivated` / `FlightPlanDeactivated`）および機体変更・長距離移動を検知し、ミッション切替時に前回のフライトプランキャッシュと会話記憶を自動クリア
     - **前回残骸の自動除外＋再読込ツール（`reload_flight_plan`）**: SimConnect `RequestSystemState("FlightPlan")` および MSFS 2024 標準 `CUSTOMFLIGHT.PLN` を現在位置・ライブ GPS とクロスチェックして読み込み。音声から「フライトプラン読み直して」でいつでも再取得可能
     - **全世界の空港 4 桁 ICAO 座標検索（`lookup_airport_coordinates`）**: OurAirports パブリックドメイン CSV（ローカルキャッシュ）から空港名・WGS84 緯度経度・標高・現在地からの磁方位＆距離（NM）を即取得。`.PLN` 座標補完・仮想 Direct-To・ILS 検索にも自動連携
     - **オンデマンド画面読取＆永続テキストメモ帳（`inspect_screen` / `add_note` / `clear_notes`）**: MSFS 2024・下見・フライトプラン画面などのフルスクリーンを質問時だけ 1 枚キャプチャし Gemini Vision で読み取り。必要な項目（目的地空港名・標高・座標・ILS 番号など）だけを `jaime_memo.local.txt` へ保存して毎ターン自動添付（25 秒アイドル切断やミッション開始後も保持）。「メモをすべて消去して」でメモ帳と会話記憶を完全リセット
  2. **副操縦士用グラスコックピット**: `vendor/simconnect-py313`（MIT・Python 3.13・ゼロ依存）で 48 SimVar（計器・AP・NAV1 Active/Standby 周波数・CRS・LOC/GS・ライブ GPS 航法＆進入）を常時 1 Hz 監視
  3. **復唱なし即時実行（AP ＋ ILS ＋ 仮想 Direct-To）**:
     - `set_autopilot_actions`: HDG / ALT / VS / NAV / APR / AP マスター・NAV1/ILS 周波数・コースを安全ガード付きで即実行＆再読取検証し、「ヘディング335、セットしました。」のように設定値＋一言で完了報告
     - `set_ils_for_runway`: 到着滑走路・指定滑走路の ILS 周波数とコースを MSFS SimConnect 施設キャッシュ（遠距離時は Web 検索補完）から自動取得して即 NAV1 アクティブへセット
     - `direct_to_waypoint`: 次ウェイポイント・目的地・4 桁 ICAO 等への実測磁気偏差補正済み磁方位＆距離を計算し、即座に HDG バグ＋HDG モード ON で機首を目標方向へ誘導
- **レスポンス・コスト最適化**:
  - **オンデマンド Gemini 4 Live**: PTT 押下と同時に裏で WebSocket 接続（~0.4–0.7 秒）、初声 **0.5〜1.3 秒** でストリーミング再生
  - **無音送信ゼロ＆自動切断**: PTT 押下中のみ送信、無操作 **25 秒** で自動切断し待機コスト 0 円へ復帰
  - **短単語対策済み**: 常時リングバッファ（200 ms プリロール、開始遅延 0.7 ms）＋ 非同期ビープ ＋ 150 ms ポストロール ＋ 前後 150 ms 無音パディング
- **テスト・品質**:
  - `pytest -W error -v`: **22 / 22 PASS**（警告ゼロ）
  - `tools/check_public_tree.py` & `--history`: 全コミット PASS（MIT 公開中）

## 今後の進め方

1. **実フライト運用でのさらなる磨き込み（v0.2+）**
   - 高度・降下率・アプローチ時の能動コールアウト自動化、悪天候 IFR 進入ワークフローの強化など
2. **最終目標 v1.0**: **Gemini Decision 2**（ミリ秒応答の非生成型マルチモーダル判断モデル）を統合し、フランス・アルプスの難関山岳空港 **LFLJ（Courchevel Altiport）** への着陸を達成する
