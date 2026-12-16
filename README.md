# Jaime（ジェミー）— SimConnect 通信基盤（Python 3.13 / MSFS 2024）

**[日本語](#日本語) | [English](#english)**

---

## 日本語

本リポジトリは、MSFS 2024 用音声副操縦士プロジェクト **Jaime（ジェミー）** の**土台（MSFS 2024 と Python 3.13 を繋ぐ SimConnect 通信基盤）**です。
※ 現フェーズでは意図的に通信基盤と疎通テストのみを収録しており、音声処理・Gemini API 連携・UI などのアプリ本体は含んでいません。

### 構成

| パス | 役割 |
|---|---|
| `vendor/simconnect-py313/` | MIT ライセンスの [patricksurry/pysimconnect](https://github.com/patricksurry/pysimconnect) をローカルフォークし、Python 3.13・MSFS 2024 向けに改修した依存ゼロのコア SimConnect パッケージ（単体で `pip install -e ./vendor/simconnect-py313` 可能） |
| `pyproject.toml` | Jaime 基盤用プロジェクト定義（Python `>=3.13`） |
| `test_simconnect.py` | MSFS 2024 との接続・読み取り・書き込み（`HEADING_BUG_SET`）を確認する最小 CLI テストスクリプト |
| `test_ptt_hid.py` | MOZA MTQ Throttle Panel の Button 65（小指ボタン）の PUSH / RELEASE 検出を確認する最小 HID テストスクリプト |
| `tests/test_foundation.py` | MSFS 未起動時でも実行できる単体テスト（DLL パス探索、Python 3.13 `ctypes` パッキング、Mock 疎通） |
| `tools/check_public_tree.py` | 公開前の秘密情報・バイナリ（`.dll`）・個人パス混入チェック |

> **ライセンス選定について**: 有名な `odwdinc/Python-SimConnect` は **AGPL-3.0** であるため、MIT ライセンスで公開する本プロジェクトでは **MIT ライセンス**の `patricksurry/pysimconnect` をベースにフォークし、不要な Web UI / CLI 依存を取り除いて Python 3.13＋MSFS 2024 向けに整備しています。

### Python 3.13 ＆ MSFS 2024 向け主な改修点

1. **ビルド・リソース管理の刷新**: `setup.py` / `pkg_resources` / `distutils` を使わず PEP 621 / PEP 639 準拠の `pyproject.toml`（`setuptools>=77`）に統一。`scvars.json` 読み込みを `importlib.resources` + `with` 句へ変更し、ファイルハンドルリークや非推奨警告を解消。
2. **Python 3.13 `ctypes` の厳格化対応**:
   - `DispatchProc` コールバックをインスタンスに保持して GC 安全性と性能を確保
   - `STRING256` 書き込み時の `str` → UTF-8 `bytes` 変換を追加
   - `send_event()` のペイロードを 32-bit 符号なし `DWORD` に安全変換
   - MSFS 2024 SDK の新旧 `SimConnect.dll` で廃止された旧 FSX エクスポートが欠けていても初期化が落ちないよう任意シンボルを安全バインド（必須コア 8 関数は厳格チェック）
3. **64-bit `SimConnect.dll` の柔軟な探索と検証**:
   - プロプライエタリな `SimConnect.dll` はリポジトリに含めず、以下の優先順で自動探索＋64-bit PE アーキテクチャ検証を行います：
     1. `SimConnect(dll_path=...)` または `--dll` 引数
     2. 環境変数 `SIMCONNECT_DLL_PATH`
     3. MSFS 2024 SDK / MSFS 2024 標準インストール先（`%MSFS2024_SDK%`、`C:\MSFS 2024 SDK\SimConnect SDK\lib\SimConnect.dll`、`C:\XboxGames\Microsoft Flight Simulator 2024\Content\SimConnect.dll`、Steam 版パス等）
     4. リポジトリ内 `lib\SimConnect.dll`（`.gitignore` 対象）

### セットアップ（Python 3.13）

```powershell
# 1. Python 3.13 の仮想環境を作成
py -3.13 -m venv .venv

# 2. ローカルフォークした simconnect-py313 と開発ツールをインストール
.\.venv\Scripts\python.exe -m pip install -U pip setuptools wheel
.\.venv\Scripts\python.exe -m pip install -e .\vendor\simconnect-py313
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" --no-build-isolation
```

### `SimConnect.dll` の配置方法（MSFS 2024 SDK）

1. MSFS 2024 の開発者モード（Developer Mode）メニュー **Help → SDK Installer (Core)** から **MSFS 2024 SDK** をインストールします（標準インストール先: `C:\MSFS 2024 SDK\SimConnect SDK\lib\SimConnect.dll`）。
2. 標準パス以外に置いた場合は、以下のいずれかで指定します：
   - **方法 A（環境変数）**:
     ```powershell
     $env:SIMCONNECT_DLL_PATH = "C:\MSFS 2024 SDK\SimConnect SDK\lib\SimConnect.dll"
     ```
   - **方法 B（リポジトリ内のローカル配置・Git 管理対象外）**:
     `lib\SimConnect.dll` に 64-bit 版 `SimConnect.dll` をコピーする。
   - **方法 C（実行時引数）**:
     `--dll "C:\path\to\SimConnect.dll"` を渡す。

### 疎通テストの実行

#### MSFS 2024 起動状態での実機テスト

MSFS 2024 を起動し、任意の機体でフライト画面に入った状態で実行します：

```powershell
# 接続確認 + TITLE / 高度 / 磁方位読み取り + HEADING_BUG_SET(270°) 書き込み＆再読み取り確認
.\.venv\Scripts\python.exe test_simconnect.py

# 角度や DLL パスを指定する場合
.\.venv\Scripts\python.exe test_simconnect.py --heading 090 --dll "C:\MSFS 2024 SDK\SimConnect SDK\lib\SimConnect.dll"

# 読み取りのみ確認したい場合
.\.venv\Scripts\python.exe test_simconnect.py --no-write
```

#### MSFS 2024 未起動時のオフライン検証

```powershell
.\.venv\Scripts\python.exe test_simconnect.py --mock
.\.venv\Scripts\python.exe -W error -m pytest
```

### ライセンス

アプリケーションおよび本フォークの改修コードは **MIT License** です（[LICENSE](LICENSE) / [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。

---

## English

This repository provides the **SimConnect communication foundation** for **Jaime**, a voice co-pilot project for **Microsoft Flight Simulator 2024** running on **Python 3.13**.
At this foundation stage, it intentionally contains only the vendored Python 3.13 SimConnect package (`vendor/simconnect-py313`), minimal CLI connectivity test (`test_simconnect.py`), and offline unit tests—no audio, TTS, Gemini API, or UI code.

### Quick Start

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .\vendor\simconnect-py313
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" --no-build-isolation

# Offline verification
.\.venv\Scripts\python.exe test_simconnect.py --mock
.\.venv\Scripts\python.exe -W error -m pytest

# Live MSFS 2024 test (with MSFS 2024 running in flight)
$env:SIMCONNECT_DLL_PATH = "C:\MSFS 2024 SDK\SimConnect SDK\lib\SimConnect.dll"
.\.venv\Scripts\python.exe test_simconnect.py --heading 270
```

Licensed under the **MIT License** ([LICENSE](LICENSE)). `SimConnect.dll` is proprietary to Microsoft and is not redistributed here.
