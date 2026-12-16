# Jaime（ジェミー）開発引き継ぎメモ / Current Progress

## プロジェクト方針

- **名前・キャラクター**: 副操縦士 **Jaime Sommers（ジェイミー・ソマーズ）**（Gemini × ドラマ『バイオニック・ジェミー』、リンゼイ・ワグナー／田島令子さんの落ち着いた知的な大人の女性イメージ）
- **機長への呼称**: **「機長」**（冷静沈着・有能・簡潔な敬語。巡航中の雑談や異常値確認時は品のあるウィットも可）
- **設計思想**: ローカル PC の GPU / VRAM 負荷をほぼゼロに保ち、音声認識・判断・音声合成はクラウド側 Gemini API に委譲。ローカルは「常時飛行監視（SimConnect）」「PTT 入力」「音声入出力」のみを担当する。
- **公開方針**: **MIT ライセンス**で GitHub 公開＋YouTube 紹介。他のフライトシマーが自分の環境・AI ツールで自由にカスタムできるクリーンな基盤とソースコードを提供する。

## 完了・実機検証済みの土台

| 領域 | 状態 | 確定仕様・備考 |
|---|---|---|
| Python / パッケージ基盤 | 完了 | Python 3.13 `.venv`、PEP 621/639 `pyproject.toml`、警告ゼロビルド＆`pytest -W error` 全 7 件パス |
| SimConnect 通信層 | 完了 | `vendor/simconnect-py313`（MIT の `patricksurry/pysimconnect` をゼロ依存・Python 3.13・MSFS 2024 向けにフォーク＆改修。※`odwdinc/Python-SimConnect` は AGPL-3.0 のため不採用）。64-bit DLL 72 exports バインド検証済み |
| PTT ハードウェア入力 | 実機確認済 | **MOZA MTQ Throttle Panel**（`VID=0x346E`, `PID=0x1101`）左手小指 **Button 65**。Windows 標準 `hid.dll` 共有オーバーラップ読み取り（JoyToKey 不使用、PUSH/RELEASE ともに確認済み） |
| マイク・スピーカー | 実機確認済 | マイク: Windows Hello IR カメラ（`VID_0C6A&PID_646A`）内蔵 **`マイク (USB Microphone)`**（WASAPI 共有、`RawInputStream`）。出力: Windows 既定再生デバイス（`RawOutputStream`、Virtual Desktop 経由の PC＋Quest 同時再生と非競合） |
| Gemini API 認証 | 実機確認済 | Windows ユーザー環境変数 `GEMINI_API_KEY` に永続登録済み（`tools/set_gemini_key.py` で `HTTP 200` 確認済み、Git 対象外） |
| 応答・音声モデル | 実機確認済 | 応答: **`gemini-flash-latest`**（`thinkingBudget=0`、約 2.5〜2.8 秒）<br>音声合成: **`gemini-2.5-flash-preview-tts`** / 声質 **`Despina`**（お姉さんボイス・オーディション 5 番で確定） |

## 現在の検証スクリプト

- `test_simconnect.py`: MSFS 2024 接続・`TITLE` / `PLANE ALTITUDE` / `PLANE HEADING DEGREES MAGNETIC` 読み取り・`HEADING_BUG_SET` 書き込み＆再読み取り検証（`--mock` 検証済み）
- `test_ptt_hid.py`: MOZA MTQ Button 65 の PUSH / RELEASE 検出テスト（実機検証済み）
- `test_voice_jaime.py`: Button 65 PTT → カメラマイク録音 → Gemini 応答 → `Despina` 音声再生の一連の対話テスト（実機検証済み）
- `tools/set_gemini_key.py`: API キーをチャットへ出さずに Windows ユーザー環境変数へ永続登録＋疎通確認する GUI ツール
- `tools/check_public_tree.py`: 公開前の秘密情報・`.dll`・個人パス混入監査スクリプト

## 次回のステップ（再開時の予定）

1. **MSFS 2024 実機での SimConnect 疎通確認**
   - MSFS 2024 SDK の 64-bit `SimConnect.dll` を配置（標準 SDK パス、または `SIMCONNECT_DLL_PATH`、または Git 対象外の `lib/SimConnect.dll`）。
   - MSFS 2024 のフライト画面で `.\.venv\Scripts\python.exe test_simconnect.py` を実行し、実機での読み書きを確認。
2. **Jaime 本体の詳細仕様を確定**
   - 常時飛行監視ループの監視項目・コールアウト条件（高度・速度・降下率・ギア・フラップ等）
   - Gemini Function Calling で許可する AP / 計器操作の一覧と異常値ガード（復唱＋確認ルール）
   - Virtual Desktop / VR 飛行時の起動・終了・エラー復帰フロー
3. **Jaime 本体実装 → 実機飛行テスト → 日英 README 整備 → MIT で GitHub 公開**
