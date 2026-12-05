# findsummits

国土地理院の標高タイルを解析してSOTA日本支部の対象サミットを最新化する支援ツール

## 概要

- 国土地理院DEM5標高タイル(ズームレベル15)を使用
- Union-Findアルゴリズムでプロミネンス150m以上の山頂を検出
- SOTA日本支部サミットリストと照合して未登録候補を抽出

## 使用する標高データについて

国土地理院の標高タイルは DEM1a（1m メッシュ）も公開されているが、本ツールでは **DEM5a/b/c（5m メッシュ）→ DEM10b（10m メッシュ）のフォールバック構成** を採用している。

理由：SOTA のプロミネンス判定基準は 150m であり、5m 解像度で十分な精度が得られる。DEM1a を使用した場合、データ量・処理時間が約 25 倍になるがプロミネンス計算の精度向上はほぼない。

## 必要環境

- Linux（x86_64）、物理メモリ 62.72 GiB とスワップ 48 GiB 以上、データ置き場に 150 GB 以上の空き
- GNU make、g++（C++20）、pkg-config、OpenCV 4（開発用ヘッダ）、flock（util-linux）
- Python 3.13 以上 + python3-venv パッケージ
- Web ブラウザ（作業用 HTML ビューアの確認・編集とエクスポート）。タイル取得・`make venv`・ビューアの利用にはインターネット接続が要る

条件の詳細と根拠は [環境定義](docs/01_environment.md) を参照。試作をビルドするときに要る gcc と libpng と、`make test` に要るもの（GoogleTest、Node.js、Chrome・Firefox の安定版。[開発環境](docs/01_environment.md#開発環境)）も同じ文書に書いてある。

## セットアップ

```bash
# Python 仮想環境の作成（初回・requirements.txt 変更時）
make venv

# CMP4（地形解析エンジン）のビルド
make

# 試作のビルド（build/proto/）
make proto

# テストのビルドと実行
make test
```

## 使い方

今の手順は試作のもの（`build/proto/findsummits` など）で、製品のコマンドの手順は各コンポーネントを作るときに書き足す（概要設計書の DEC183）。

### 1. タイルの事前取得

```bash
# params/fetch_config.ini を用意してから実行
venv/bin/python3 scripts/prefetch_tiles.py \
  --mesh-list params/mesh_list_japan.txt \
  --config params/fetch_config.ini \
  --tile-dir /path/to/data/tiles
```

### 2. サミット候補の検出

```bash
./build/proto/findsummits 4929                        # 1次メッシュコード指定
./build/proto/findsummits params/mesh_list_japan.txt  # メッシュリスト指定
```

### 3. 結果の統合・出力

```bash
venv/bin/python3 scripts/merge.py ...
```

## データディレクトリ設定

試作は `params/proto_config.ini.example` を複製して `params/config.ini` を作り、`DATA_DIR` を記入する。製品のコマンド（今は `scripts/preprocess_boundaries.py`）の設定は、`params/config.ini.example` を `params/product_config.ini` に複製して、`data_dir` と `user_agent_email` を書く。試作を除くまで（取りまとめまで）は、試作が `params/config.ini` を読むので、製品のコマンドには `--config params/product_config.ini` を付ける。取りまとめで試作を除くときに、`params/config.ini` へ移す。製品のコマンドは、データ置き場への同時起動の排他に `flock` のロックを使うので、データ置き場はローカルのファイルシステムに置く（`flock` はネットワークのファイルシステムでは確実に働かないため。今の試作はロックを掛けない）。

## データソース・出典

本ツールは [国土地理院](https://www.gsi.go.jp/) が提供する [地理院タイル](https://maps.gsi.go.jp/development/ichiran.html)（標高タイル DEM5a / DEM5b / DEM5c / DEM10b）を加工して作成しています。

- 出典: 国土地理院ウェブサイト (https://maps.gsi.go.jp/development/ichiran.html)
- 利用規約: [国土地理院コンテンツ利用規約](https://www.gsi.go.jp/kikakuchousei/kikakuchousei40182.html)

本ツールが生成する GeoJSON / CSV / XLSX には地理院タイルの標高値から解析した派生データが含まれます。再配布時も上記出典の明示をお願いします。

## 開発

共通規則は [AGENTS.md](AGENTS.md)、作業別の詳細は [開発ガイド](docs/03_development.md) を参照してください。

## ライセンス

GPL-3.0
