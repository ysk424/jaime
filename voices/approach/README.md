# 進入補助（Approach Assist）事前録音音声フォルダ

このフォルダ（`voices/approach/`）に **PCM WAV 形式（16-bit 推奨、モノラル／ステレオ可）** の音声ファイルを置くと、Jaime の進入補助プログラムが起動時にメモリへ事前読み込みし、遅延ほぼゼロ・API コスト 0 円で自動コールします。

> **Git / 著作権・音声データの保護について**  
> 本リポジトリの `.gitignore` および `tools/check_public_tree.py` により、`.wav` / `.mp3` / `.ogg` / `.m4a` / `.flac` 等の音声ファイルは **すべて Git 追跡・公開対象から除外** されています。ご自身の録音や権利のある音声ファイルがこのフォルダにあっても、GitHub に誤ってアップロードされることはありません。

## ファイル名一覧（計 27 ファイル）

| ファイル名 | 役割・発話内容の目安 |
|---|---|
| `retry.wav` | もう一度お願いします（通信・処理エラー時の自動復旧コール） |
| `minor_airport.wav` | マイナー飛行場のためデーターが不完全です |
| `papi_high.wav` | 高い（3.50° 超） |
| `papi_slightly_high.wav` | 高め（3.17°〜3.50°） |
| `papi_ok.wav` | OK（2.83°〜3.17° / 3.0° オンパス） |
| `papi_slightly_low.wav` | ひくめ（2.50°〜2.83°） |
| `papi_low.wav` | 低い（2.50° 未満） |
| `gear_warning.wav` | ギアがでてません（500 ft で脚未展開時） |
| `alt_400.wav` | 400（フィートなし） |
| `alt_300.wav` | 300 |
| `alt_200.wav` | 200 |
| `alt_100.wav` | 100 |
| `alt_50.wav` | 50 |
| `alt_10.wav` | 10（短め推奨） |
| `alt_5.wav` | 5（短め推奨） |
| `warn_speed_250.wav` | 1万フィート未満、250ノット制限接近（240 kt） |
| `warn_vmo.wav` | 高度別 Vmo/Mmo / Vne レッドライン接近 |
| `warn_overspeed.wav` | 速度超過・減速警告（248 kt / レッドライン到達） |
| `warn_flaps_speed.wav` | フラップ速度接近警告（PC-12: 160/125 kt, C172: 105/80 kt） |
| `warn_bank.wav` | 急バンク警告（35° 超を 1.5 秒継続） |
| `warn_landing_lights.wav` | 1万フィート降下通過時の着陸灯オフ警告 |
| `warn_taxi_speed.wav` | （NeoFly Online）タキシング速度注意（着陸灯オフで地上 35 kt 以上 / 74 km/h ≒ 40 kt 制限） |
| `warn_taxi_landing_light.wav` | （予備）低速タキシング中の着陸灯オン注意（NeoFly Online 小型単発・昼間は任意のため現在未使用） |
| `warn_beacon_off.wav` | （NeoFly Online）エンジン始動直後のビーコン／ストロボ未点灯警告 |
| `warn_g_force.wav` | （NeoFly Online）過 G 荷重注意（+2.5 G 以上 / -0.5 G 以下） |
| `warn_landing_lights_approach.wav` | （予備）対地 1,000 ft 降下通過時の着陸灯オフ警告（NeoFly Online 小型単発・昼間は任意のため現在未使用） |
| `warn_hard_landing.wav` | （NeoFly Online）ハードランディング通知（着地直前 -500 fpm 以下） |

※ 失速警告（`warn_stall.wav`）は機体のストール警報音との干渉防止のため不使用です。  
※ 未配置のファイルがある場合でもエラーにはならず、コンソールにコール内容と未配置ファイル名を表示して動作を継続します。
