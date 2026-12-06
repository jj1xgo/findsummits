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

試作は `params/proto_config.ini.example` を複製して `params/config.ini` を作り、`DATA_DIR` を記入する。製品のコマンド（今は `scripts/preprocess_boundaries.py`・`scripts/fetch_tiles.py`・`scripts/run_pipeline.sh`）の設定は、`params/config.ini.example` を `params/product_config.ini` に複製して、`data_dir` と `user_agent_email` を書く。試作を除くまで（取りまとめまで）は、試作が `params/config.ini` を読むので、製品のコマンドには `--config params/product_config.ini` を付ける。取りまとめで試作を除くときに、`params/config.ini` へ移す。製品のコマンドは、データ置き場への同時起動の排他に `flock` のロックを使うので、データ置き場はローカルのファイルシステムに置く（`flock` はネットワークのファイルシステムでは確実に働かないため。今の試作はロックを掛けない）。`scripts/run_pipeline.sh` は、設定解決の `scripts/resolve_config.py` を起動して設定を読む（`resolve_config.py` は `run_pipeline.sh` が起動する内部の起動口で、`--config` に絶対パスだけを受け、利用者は直接起動しない）。`run_pipeline.sh` は、CMP4〜CMP6 の製品のプログラム（地形解析エンジン・統合・突合・可視化生成）がそろうまで、通しでは動かない（起動前提条件の検査で起動する統合の陸地最高峰リストの検査から先が、まだ無い製品のプログラムを起動するため）。

取りまとめで試作を除くまでは、製品の `fetch_tiles` を、試作の `DATA_DIR` と別のデータ置き場（`params/product_config.ini` の `data_dir`）で動かす。製品は、DEM5a のある位置の DEM5b・5c のキャッシュと、北方領土除外のタイルのキャッシュを消すので、同じ置き場で動かすと試作の入力（DEM5a の値の無い画素を DEM5b・5c で埋めて読む）が変わり、取りまとめで試作と比べる土台が崩れるため。

空の置き場から始めると日本全土を取り直すことになるので、試作の `tiles/` が同じファイルシステムにあれば、製品の置き場の `tiles/` へハードリンクで複製してから動かせる。

1. `mkdir -p <製品の data_dir>` で親を作る。
2. `<製品の data_dir>/tiles` がまだ無いことを確かめる（あると `cp` はその下の `tiles/tiles` に写し、製品はそこを読まない）。
3. `stat -c %d <試作の DATA_DIR>/tiles <製品の data_dir>` の 2 つの値が同じ（同じファイルシステム）で、2 つのパスの実体が違うことを確かめる。
4. `find <試作の DATA_DIR>/tiles -type l` が何も出さず、`<試作の DATA_DIR>/tiles` 自体もシンボリックリンクでないことを確かめる（`cp -al` はシンボリックリンクをそのまま写すので、リンクの先のディレクトリは試作と製品で同じ物になり、製品が消したタイルは試作からも消える）。リンクがあれば、この手順を使わず、空の置き場から始める。
5. `cp -al <試作の DATA_DIR>/tiles <製品の data_dir>/tiles` で複製する。
6. `find <製品の data_dir>/tiles -name '*.png' -newermt '<試作で最初に取得を始めた日時>' -delete` で、mtime がその日時より新しいタイルを製品の側だけ消す（日時は `2026-01-01 00:00` の形。覚えていなければ、確かにそれより早い日時を書く）。消すのはハードリンクの製品の側だけなので、試作のファイルは残り、消したタイルは製品が取り直す。

ハードリンクで複製してよい理由は 3 つある。製品はキャッシュを、一時ファイルに書いて `os.replace` で置き換えるか `os.remove` で消すだけで、既にあるファイルの中身を書き換えないので、試作のファイルは変わらない。ディスクもほとんど使わない。mtime も同じなので、`If-Modified-Since` で 304 を受けて、取り直しの多くを省ける。

6 で消す理由は、mtime を引き継ぐのが、試作が応答の `Last-Modified` をタイルの mtime にしたときだけ正しいため。試作は、応答に `Last-Modified` が無いとき、日時として読めなかったとき、mtime に設定できなかった（`os.utime` が失敗した）ときも、書いた時刻の mtime のままタイルを残す。そのタイルを写すと、製品は書いた時刻を提供元の更新日として `If-Modified-Since` に載せ、304 を受ければその値のまま使い続ける。`Last-Modified` から来た mtime は提供元の更新日なので、試作が取得を始めるより前の日時になる。書いた時刻の mtime は取得を始めた後の日時になるので、6 で漏れなく消える（取得を始めた後に提供元が更新したタイルも消えるが、取り直すだけで済む）。

複製した後は、試作の `prefetch_tiles.py` を試作の `DATA_DIR` で動かさない。試作はタイルを既存のファイルへその場で書き込む（`open(path, "wb")`）ので、ハードリンクを共有するファイルは製品の置き場の側も書き換わり、途中で止まれば製品のキャッシュに書きかけのファイルが残る。試作でタイルを取り直したときは、製品の置き場の `tiles/` を別の名前（`tiles.old` など）に移してから、上の 2〜6 で複製し直す。移すと取得完了の記録（`tiles/fetch_complete.txt`）も一緒に移るので、複製し直した後は、製品の `fetch_tiles` を `--mesh` なしで起動して正常に終えてから、移した方を消す。

## データソース・出典

本ツールは [国土地理院](https://www.gsi.go.jp/) が提供する [地理院タイル](https://maps.gsi.go.jp/development/ichiran.html)（標高タイル DEM5a / DEM5b / DEM5c / DEM10b）を加工して作成しています。

- 出典: 国土地理院ウェブサイト (https://maps.gsi.go.jp/development/ichiran.html)
- 利用規約: [国土地理院コンテンツ利用規約](https://www.gsi.go.jp/kikakuchousei/kikakuchousei40182.html)

本ツールが生成する GeoJSON / CSV / XLSX には地理院タイルの標高値から解析した派生データが含まれます。再配布時も上記出典の明示をお願いします。

## 開発

共通規則は [AGENTS.md](AGENTS.md)、作業別の詳細は [開発ガイド](docs/03_development.md) を参照してください。

## ライセンス

GPL-3.0
