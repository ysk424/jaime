# Jaime（ジェミー）開発引き継ぎメモ / Status & Next Steps

## 現在の到達点（v0.1 完成・VR 実機フライト実用レベル）

- **キャラクター・声**: 副操縦士 **Jaime Sommers（ジェイミー・ソマーズ）** ／ 呼称 **「機長」** ／ **`gemini-4-live`** ＋ **`Despina`** 音声
- **3 カテゴリー機能（すべて実機検証完了・既知の不具合なし）**:
  1. **知識 ＋ フライトプラン**: Gemini 世界知識 ＋ 必要時 `web_search`（Google Search Grounding）＋ **手動保存不要の SimConnect 自動 `.PLN` 取得**（`RequestSystemState("FlightPlan")` で MSFS 2024 の内部 `CUSTOMFLIGHT.PLN` を自動読込＆ホットリロード、SID/STAR/ILS/全WP対応、デスクトップフォールバック付き）
  2. **副操縦士用グラスコックピット**: `vendor/simconnect-py313`（MIT・Python 3.13・ゼロ依存・キャッシュバグ修正済み）で 32 SimVar（計器＋ライブ GPS 航法）を常時 1 Hz 監視
  3. **2 段階 CRM オートパイロット操作**: `propose_autopilot_actions`（極短復唱）→ 機長「チェック / OK / コレクト」→ `confirm_pending_autopilot(approve)` → SimConnect 実行＆再読取検証（FL250 等の大きな高度設定もノブ操作なしで一発セット可能）
- **レスポンス・コスト最適化**:
  - **オンデマンド Gemini 4 Live**: PTT 押下と同時に裏で WebSocket 接続（~0.4–0.7 秒）、初声 **0.5〜1.3 秒** でストリーミング再生
  - **無音送信ゼロ＆自動切断**: PTT 押下中のみ送信、無操作 **25 秒**（AP 承認待ち中 45 秒）で自動切断し待機コスト 0 円へ復帰
  - **短単語対策済み**: 常時リングバッファ（200 ms プリロール、開始遅延 0.7 ms）＋ 非同期ビープ ＋ 150 ms ポストロール ＋ 前後 150 ms 無音パディングで「チェック」も安定認識
- **テスト・品質**:
  - `pytest -W error -v`: **14 / 14 PASS**（警告ゼロ）
  - `tools/check_public_tree.py` & `--history`: 全コミット PASS（GitHub 公開済み）

## 明日以降の進め方

1. **しばらく v0.1 で実フライト運用しながら改善点・欲しい機能を洗い出す**
   - 例: コールアウト自動化（v0.2）、追加 AP / 航法操作、UI / ログ改善など
2. **区切りのよいタイミングで MIT として GitHub 公開 ＆ YouTube 紹介**
3. **最終目標 v1.0**: **Gemini Decision 2**（ミリ秒応答の非生成型マルチモーダル判断モデル）を統合し、フランス・アルプスの難関山岳空港 **LFLJ（Courchevel Altiport）** への着陸を達成する
