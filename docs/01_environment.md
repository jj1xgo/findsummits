# 環境定義

| 項目 | 内容 |
|---|---|
| 作成日 | 2026-04-30 |
| 最終更新日 | 2026-12-06 |
| ステータス | ドラフト |

## 目次

1. [動作前提環境](#動作前提環境)
2. [参考: 開発に使っているマシン](#参考-開発に使っているマシン)
3. [Python 環境セットアップ](#python-環境セットアップ)
4. [Python パッケージ（`requirements.txt` で管理）](#python-パッケージrequirementstxt-で管理)
5. [開発環境](#開発環境)

## 動作前提環境

本ツールの最低動作条件（ソフトウェア要件仕様書（SRS）の [NFR-006](20_SRS.md#nfr-006-可搬性環境)）。以下をすべて満たす環境を前提とし、
満たさない環境での動作は保証しない。

### ハードウェアと OS

| 項目 | 条件 |
|---|---|
| OS | Linux（x86_64）。動作確認は Debian GNU/Linux testing |
| メモリ | 物理メモリ 62.72 GiB 以上（[NFR-002](20_SRS.md#nfr-002-メモリ使用量)） |
| スワップ | 48 GiB 以上（[NFR-002](20_SRS.md#nfr-002-メモリ使用量)） |
| ディスク | データ置き場に、タイルキャッシュ用として 150 GB 以上の空き（出力分は別）。置き場は `params/config.ini` の `DATA_DIR` で指定する（[README](../README.md)） |
| ネットワーク | 次の段階で HTTPS 接続できること: タイル取得（国土地理院の標高タイル配信サーバー。参照: [SOURCES.md](../ref/SOURCES.md)）、`make venv`（PyPI）、HTML ビューアの利用（背景地図タイル・ライブラリを実行時に取得）。解析・成果物生成のバッチ処理はオフラインで可（[SRS §3.5](20_SRS.md#35-制約前提条件)） |

ディスクの 150 GB は、全国処理範囲 175 メッシュのタイルキャッシュの見積り（2026-09-25 時点のキャッシュのファイルサイズ合計を
1 次メッシュごとに集計し、1 メッシュあたり最大 DEM5A 0.65 GB・DEM10B 0.18 GB、175 メッシュで約 145 GB。1 GB = 10^9 バイト）。
海域を含むメッシュは小さくなる。解析結果・標高地形図 PNG などの出力は別に要る。
CPU の性能下限は設けない（[ADR-SRS-057](decisions/ADR-SRS-057-no-cpu-floor-in-operating-requirements.md)）。

### ソフトウェア

| 依存 | 用途 |
|---|---|
| GNU make | ビルドと検証の入口（`Makefile`） |
| g++（C++20） | CMP4（地形解析エンジン）のコンパイラ（`src/*.cpp`）。動作確認は 16.2.0 |
| pkg-config（Debian では `pkgconf`） | OpenCV のコンパイルとリンクの指定を得る |
| OpenCV 4（開発用ヘッダと `opencv4.pc` を含む。Debian では `libopencv-dev`） | CMP4 の画像の読み書き（`core`・`imgcodecs` を使う）。動作確認は 4.10.0 |
| `flock` コマンド（Debian では `util-linux`） | CMP3（パイプライン制御）の bash の同時起動の排他（CMP1（行政区域前処理）・CMP2（タイル取得）は Python の `fcntl` で同じロックファイルに掛ける） |
| Python 3.13 以上と `venv` モジュール（Debian では `python3-venv`） | Python スクリプトの実行 |
| bash | CMP3 と配信の組み立ての bash の実行 |
| Web ブラウザ（JavaScript 有効） | 作業用 HTML ビューアを `file://` で直接開いて確認・編集とエクスポートを行う（HTTP サーバは不要。[SRS §6.2.5](20_SRS.md#625-作業用-html-ビューア)） |
| gcc・libpng・libm（開発用ヘッダを含む。Debian では `gcc`・`libc6-dev`・`libpng-dev`） | 試作（`src/*.c`。`make proto`）のビルド。最後の比較（[ADR-SRS-089](decisions/ADR-SRS-089-build-cod-per-lld-unit-and-compare-at-end.md)）の後に除く |

`DATA_DIR`（データ置き場）はローカルのファイルシステムに置く。CMP1・CMP2・CMP3 は同じデータ置き場の下のロックファイルに `flock` のロック（OS の排他ロック）を掛けて同時起動を防ぐが、`flock` はネットワークのファイルシステムでは確実に働かないため（概要設計書（HLD）の [2.9.3](30_HLD.md#293-同時起動の排他)）。

## 参考: 開発に使っているマシン

動作条件ではない。CPU を条件にしない理由は [ADR-SRS-057](decisions/ADR-SRS-057-no-cpu-floor-in-operating-requirements.md)。
処理時間（[NFR-005](20_SRS.md#nfr-005-処理時間目標)）は CPU に依存するため、比較のために記録する（2026-09-25 時点）。

| 項目 | 値 |
|---|---|
| CPU | AMD Ryzen 7 5700X（8 コア 16 スレッド） |
| メモリ | 62.72 GiB |
| スワップ | 48 GiB |
| データディスク | 457.38 GiB ext4 |
| OS | Debian GNU/Linux testing（x86_64） |

## Python 環境セットアップ

Python スクリプトの実行にはリポジトリ直下の `venv/` を使用する。システムの `python3` は
実行依存が揃うとは限らないため、`venv/bin/python3` で呼び出す。
`git worktree` で作業するときは worktree ごとに `make venv` で作り、本体の `venv/` を共有しない
（[開発ガイド](03_development.md)）。

```bash
make venv          # venv 作成 + 依存パッケージインストール（初回 or requirements.txt 変更時）
```

以降は venv を activate せず、`venv/bin/python3` で直接呼び出す:

```bash
venv/bin/python3 scripts/prefetch_tiles.py ...
venv/bin/python3 scripts/merge.py ...
venv/bin/python3 scripts/preprocess_pref_boundaries.py ...
venv/bin/python3 scripts/output_geojson.py ...
```

## Python パッケージ（`requirements.txt` で管理）

**ランタイム依存**（本番パイプラインと `analysis/` で import するもの。計画分を含む）。版は固定しない:

| パッケージ | 用途 |
|---|---|
| requests | タイル取得（prefetch_tiles.py） |
| openpyxl | XLSX 出力（計画分。申請書 XLSX 出力は未実装で、2026-09-25 時点で import するコードは無い） |
| shapely | 都道府県/振興局 point-in-polygon 判定（merge.py, preprocess_pref_boundaries.py） |
| numpy | `analysis/` の分析スクリプト（Keyコル距離分析など。本番パイプラインでは未使用） |
| pillow | `analysis/` の PNG タイルデコード・画像生成（本番パイプラインでは未使用） |

**開発ツール**（ランタイムで import しない）。版は固定せず、PyPI の最新の安定版に追従する:

| パッケージ | 用途 |
|---|---|
| pymarkdownlnt | Markdown lint（`make lint` → `lint-md`） |
| ruff | Python 静的解析（`make lint` → `lint-py`） |
| geojson-validator | GeoJSON 構造・ジオメトリ検証（`make lint` → `lint-geojson`） |
| djlint | HTML 構文チェック（`make lint` → `lint-html`） |
| shellcheck-py | bash の静的解析 shellcheck（`make lint` → `lint-sh`） |
| tree-sitter | 構文解析の土台。tree-sitter-javascript と組で使う（`make lint` → `lint-js`） |
| tree-sitter-javascript | tree-sitter の JavaScript の文法（`make lint` → `lint-js`） |

shellcheck-py・tree-sitter・tree-sitter-javascript は、ビルド済みの wheel だけで入れる（`make venv`・`make lint-latest` の `--only-binary`。[ADR-OPS-016](decisions/ADR-OPS-016-lint-for-cpp-javascript-bash.md)）。
wheel の無い環境では、ソースからビルドせずに止まる。

「最新の安定版」は、venv の Python で pip が既定の候補選択（`--pre` を付けない）で選ぶ版を指す。通常は、プレリリースと取り下げ（yanked）版を除き、
`Requires-Python` が venv の Python に合う最も新しい版になる。Python の版や実行した時期によって、選ばれる版は変わりうる。
pip はその回に入れるツールとその依存だけで版を決めるため、venv のほかのパッケージとの衝突は警告だけで終わることがある。
衝突が気になるときは `venv/bin/python3 -m pip check` で確かめる。

`make venv` は、依存条件を満たす導入済みの lint ツールを、最新版への追従目的では更新しない。
`venv/.installed` が `requirements.txt` より新しい間は、`make lint` は PyPI に接続しない。
既存の venv の lint ツールは、次で最新版に上げる（PyPI への接続が要る）:

```bash
make lint-latest       # lint ツールを最新版へ上げ、版を表示してから make lint を実行
```

PyPI に届かないとき、pip は警告を出さずに、導入済みの版のまま成功することもある。終了コードが 0 で警告が無くても、最新版を確認できたとは限らない。表示されるのは導入済みの版である。

新しく作る venv（初回の `make venv`、`make venv-rebuild`、新しい worktree）には、その時点の最新版が入る。
このため venv ごとに lint ツールの版がずれることがある。CI や別の worktree と lint の結果が違うときは、
先に `make lint-latest` で揃える。

版を固定しない代わりに、次を受け入れる:

- ツールの更新で新しい規則が働き、コードを変えていなくても lint が警告を出すことがある。作業の範囲外のファイルに出た警告は、その作業の変更に混ぜず、別の課題として扱う（直すか、規則の設定（`ruff.toml` など）を見直す）。
- 過去の commit を当時と同じ版で lint するには、版を指定して入れ直す（例: `venv/bin/python3 -m pip install ruff==<版>`）。
- geojson-validator は shapely と requests に依存するため、`make lint-latest` でこれらのランタイム依存が上がることがある。

push（devel・main・`release/*`）と PR では、GitHub Actions（`.github/workflows/ci.yml`）が `make -k lint`、GCC の警告の旗の確かめ（[ADR-OPS-016](decisions/ADR-OPS-016-lint-for-cpp-javascript-bash.md) の Decision 3）、`make test-tools`（`lint` のジョブ。g++・pkg-config・OpenCV と GoogleTest の開発用のパッケージと Node.js 24 を入れてから動く）、`make`・`make proto`・`make test`（`build` のジョブ。`make test` には `FINDSUMMITS_REQUIRE_BROWSERS=chrome,firefox` を渡す）を実行する。
GitHub Actions（`.github/workflows/lint-latest.yml`）が月 1 回と手動実行で `make lint-latest` を実行する（`lint` のジョブと同じものを入れてから動き、続けて更新した venv で `make test-tools` を実行する）。
CI は Python 3.13 の新しい venv で動くため、手元と選ばれる版が異なりうる。schedule は既定ブランチで走る。実行条件は同ファイルを参照。

## 開発環境

動作前提環境に加えて、開発では git を使う。並行作業は `git worktree` で分け、手順は
[開発ガイド](03_development.md) に従う。

作業用・公開用のビューアの JavaScript の試験（`make test` の `tests/public/`。[HLD 2.6.5](30_HLD.md#265-ビルド構成)）には、Node.js 24（LTS）以上を使う（動作確認は 24.21.0）。ツールの実行には要らないので、動作前提環境には含めない。

`make lint` の `lint-cpp` は、`src/`・`tests/src/` に `.cpp` があるときだけ、g++・pkg-config・OpenCV と GoogleTest の開発用のパッケージを使い、`lint-js` は、`tests/public/*.js` があるときだけ Node.js を使う（どちらも、無ければ道具を呼ばない。[ADR-OPS-016](decisions/ADR-OPS-016-lint-for-cpp-javascript-bash.md)）。

CMP4 の単体テストのテスト用の実行ファイル（`make test`。[HLD 2.6.5](30_HLD.md#265-ビルド構成)）には GoogleTest（Debian では `libgtest-dev`。`gtest_main.pc` を含む）を使う（動作確認は Debian のパッケージの 1.18.0）。ツールの実行には要らないので、動作前提環境には含めない。

ブラウザの中で値を読むテスト（[ADR-OPS-010](decisions/ADR-OPS-010-browser-automation-without-npm.md)）には、Chrome・Brave・Firefox のどれかが要る。入っていないブラウザのケースは飛ばす（[テスト方針書 §4](02_test_policy.md#4-テスト環境)）。Firefox は安定版を使う（対応ブラウザは HLD の [DEC130](30_HLD.md#4134-設計判断)「JavaScript はモジュールを使わない ES2020」のとおり安定版の最新）。Debian testing には ESR の Firefox しか無いので、安定版は Mozilla 公式の APT リポジトリ（`packages.mozilla.org`）から入れる。動作確認は Chrome 157.0.8103.78・Brave 157.1.99.57・Firefox 160.0、Node.js 24.22.2（確かめの記録は [`research/browser-automation-probe.md`](decisions/research/browser-automation-probe.md)）。ツールの実行には要らないので、動作前提環境には含めない。

`fetch_tiles` の単体テスト（`UT-fetch_tiles-054` の (d)・`UT-fetch_tiles-055`）は、自己署名の証明書を作るために `openssl` のコマンドを使い、`UT-fetch_tiles-055` の期待の文が OpenSSL 3 の文字列なので、Python が OpenSSL 3 にリンクしていることを前提にする。ツールの実行には要らないので、動作前提環境には含めない。動作確認の版は、`openssl version` の出力と、テストを実行する Python の `ssl.OPENSSL_VERSION` に書く。

コンテナ [c3c](https://github.com/JJ1XGO/c3c) 上でも同じ手順で動く。コンテナで動かすときは、checkout と
データ置き場をマウントし、`params/config.ini` の `DATA_DIR` をコンテナ内のパスにする。

c3c の設定ディレクトリ（`.c3c/`）は本リポジトリに含まない。c3c で動かすときは利用者が用意する。書式は
c3c の README の[利用側プロジェクトの設定](https://github.com/JJ1XGO/c3c#利用側プロジェクトの設定)節を参照。

- `allowed-domains.txt`: c3c の組み込み（Claude Code 用の API・GitHub 等）に加えて許可する通信先。
  [ハードウェアと OS](#ハードウェアと-os) の「ネットワーク」行の接続先として、`cyberjapandata.gsi.go.jp`（標高タイル）と
  `pypi.org`・`files.pythonhosted.org`（`make venv`）を書く。ブラウザの中で値を読むテストが使うライブラリの取得先（HLD の
  [DEC129](30_HLD.md#4134-設計判断)「ライブラリは 3 つに限り、版を固定して CDN から取る」の CDN）は書かない。そのテストをコンテナで回すときは、
  先にホストで同じテストを走らせて、checkout の `build/test-libs/` にライブラリを置く（テストは、置いてあるものの sha384 が
  DEC129 の `integrity` と合えば取りに行かない）
- `packages.txt`: [ソフトウェア](#ソフトウェア) の依存を Debian の apt パッケージ名で書く（`make`・`g++`・`pkgconf`・`libopencv-dev`・`python3-venv`、開発環境の `libgtest-dev`、試作の `gcc`・`libc6-dev`・`libpng-dev`）。
  `libc6-dev` は推奨依存を入れないビルドでは明示が要る。`flock` の `util-linux` は Debian の必須パッケージなので書かない。ブラウザの中で値を読むテスト（[開発環境](#開発環境)）をコンテナで回すときは、
  `google-chrome-stable`・`brave-browser`・`firefox` も書く（次の `apt-sources.txt` の取得元から入る）
- `apt-sources.txt`: 任意。ブラウザの中で値を読むテストをコンテナで回すときに、Google Chrome・Brave・Mozilla Firefox の
  公式の APT 取得元を、署名の鍵の主鍵の指紋と一緒に書く。書式と行の例は c3c の README の
  [利用側プロジェクトの設定](https://github.com/JJ1XGO/c3c#利用側プロジェクトの設定)節にある。外部の取得元を足すと、
  その提供元のパッケージのインストールスクリプトが、イメージのビルドのときに root で走る
- `env`: データ置き場を `EXTRA_MOUNT` でコンテナ内の `/data` にマウントする。キーは c3c の README の
  [環境変数](https://github.com/JJ1XGO/c3c#環境変数)節を参照
- `requirements.txt`: 空ファイルを置く（置かないと c3c が WARNING を出す）。Python の依存は `make venv` が venv に入れる
- `base-image.txt`: 任意。置かなければ c3c の既定の `debian:stable` になる。上の動作確認は Debian testing で行っている
