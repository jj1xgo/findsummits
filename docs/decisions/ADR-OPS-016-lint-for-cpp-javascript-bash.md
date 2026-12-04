# ADR-OPS-016: C++・JavaScript・bash の機械的な検査を make lint に足す

| 項目 | 内容 |
|---|---|
| 状態 | 採用・実装済み |
| 決定日 | 2026-12-04 |

---

## Context

`make lint` は、これまで文書・Python・GeoJSON・HTML と要求の追跡だけを見ていた。製造（COD）では、CMP4（地形解析エンジン）の C++（`src/`・`tests/src/`）、CMP3（パイプライン制御）と CMP8（公開用ビューア）の組み立ての bash（`scripts/run_pipeline.sh`・`scripts/build_public_site.sh`）、CMP7・CMP8 の `public/index.html` の JavaScript を書く。詳細設計書（LLD）の 1.2 は、この 3 つの言語に規約を置いている（C++ の止まり方・シグナル・出力・使う型・名前・`#pragma once`、JavaScript の ES2020 の制限・`'use strict';`・`var` を使わないこと、bash の 3〜6 行目・足し算の書き方・`cd` を使わないこと・文字の範囲を使わないこと）。製造に入る前に、これらのうち機械で見られるものを `make lint` で見る形にしておく（[#377](https://github.com/jj1xgo/findsummits/issues/377)「COD の単位に入る前に、C++・JavaScript・bash の lint と規約の検査を make lint に足す」）。

- C++ の処理系は GCC だけを保証する（概要設計書（HLD）の [DEC10](../30_HLD.md#266-設計判断)「処理系は GCC だけを保証」）。ビルドの警告は `-Wall -Wextra -pedantic` で、ビルドは止めずに警告ゼロを完了の条件にしている（[DEC23](../30_HLD.md#266-設計判断)「警告はゼロにするがビルドは止めない」）。
- CMP4 の外部依存とテストの枠組みは、pkg-config で扱えるシステムのライブラリに限る（[DEC16](../30_HLD.md#266-設計判断)「CMP4 の外部依存は OpenCV だけ」・[DEC24](../30_HLD.md#266-設計判断)「テストの枠組みはシステムのライブラリに限る」）。これは製品とテストの実行ファイルにリンクするライブラリの決まりで、開発の道具には当たらない。
- 開発の道具は、これまで PyPI の wheel を `requirements.txt` で入れてきた（[環境定義](../01_environment.md#python-パッケージrequirementstxt-で管理)）。npm の依存は入れていない（[ADR-OPS-010](ADR-OPS-010-browser-automation-without-npm.md)）。
- 今はどの言語にも製品のファイルが無いので、検査の配線は見本のファイルで確かめる。

## Decision

1. **入口**: `make lint` の依存に `lint-cpp`・`lint-js`・`lint-sh` を足す。各ターゲットは、git 管理のファイルを対象にし、`LINT_CPP_PATHS`・`LINT_JS_PATHS`・`LINT_SH_PATHS` で対象を上書きできる（今の `LINT_PY_PATHS` と同じ形）。対象が無ければ「`make lint: <ターゲット> の対象が無いので飛ばした`」を 1 行出して成功で終わる。1 つのターゲットの中では全部のファイルを見てから失敗し、ターゲットをまたぐと今と同じく最初に失敗したもので止まる。CI は `make -k lint` で、1 回ですべての結果を出す。
2. **道具の入手元**: 道具は PyPI の wheel だけで入れる（shellcheck-py・tree-sitter・tree-sitter-javascript を `requirements.txt` に足す）。どれもソースの配布物もあるので、`make venv` と `make lint-latest` の `--only-binary` に足し、wheel が無い環境では入れずに止める（ソースからのビルドに落ちると、OS のコンパイラや共有のライブラリに頼る venv になるため）。版は今の lint の道具と同じく固定しない。[DEC16](../30_HLD.md#266-設計判断)「CMP4 の外部依存は OpenCV だけ」・[DEC24](../30_HLD.md#266-設計判断)「テストの枠組みはシステムのライブラリに限る」は道具に当たらない。jj1xgo が会話で選んだ。
3. **C++（`lint-cpp`）**:
   - 対象は `src/`・`tests/src/` の `.cpp`・`.hpp`。試作の C（`src/*.c`）は対象の外。
   - GCC だけを使う（[DEC10](../30_HLD.md#266-設計判断)「処理系は GCC だけを保証」）。clang-tidy は使わない。jj1xgo が会話で選んだ。
   - 警告の旗は Makefile の `CXX_WARNINGS` に置き、ビルドと lint で同じものを使う。ビルドは今のまま `-Werror` を付けず（[DEC23](../30_HLD.md#266-設計判断)「警告はゼロにするがビルドは止めない」）、`make lint-cpp` だけが `.cpp` ごとに、ビルドと同じ旗（依存の `.d` を書く `-MMD -MP` を除く）と gtest の旗に `-Werror` を掛けて、`-c <file> -o /dev/null` でコンパイルする。`-fsyntax-only` にしないのは、最適化の段を通らず `-Wnull-dereference` などが出ないため。
   - `-Wall -Wextra -pedantic` に足した旗: `-Wshadow`・`-Wconversion`・`-Wold-style-cast`・`-Wuseless-cast`・`-Wnull-dereference`・`-Wduplicated-cond`・`-Wduplicated-branches`・`-Wlogical-op`・`-Wformat=2`・`-Wdouble-promotion`・`-Wcast-qual`・`-Woverloaded-virtual`。
   - 旗を採る基準: (1) 外部のヘッダ（OpenCV・GoogleTest）とマクロの展開から警告が出る旗は採らない。(2) LLD の 6 章が決めた型と式のままの見本から警告が出る旗は採らない（見本を cast で直して通さない）。見本は `tests/tools/data/lint_cpp/ok_src.cpp`（6 章の型と式を写し、OpenCV のヘッダを読む）と `ok_gtest.cpp`（GoogleTest のマクロを使う）で、g++ 16.2.0 で確かめた。
   - 採らなかった旗: `-Wsign-conversion`。LLD 6.4.2 の `values[static_cast<std::int64_t>(py) * width + px]`（`std::vector` の添字を 64 ビットの符号付きで書く形）で「conversion to 'std::vector<float>::size_type' {aka 'long unsigned int'} from 'int64_t' {aka 'long int'} may change the sign of the result」が出る。
   - 旗を CI の GCC でも確かめる: 採った旗ごとに、その旗の警告で落ちる違反を 1 つ持つ見本 `tests/tools/data/lint_cpp/ng_W<名>.cpp` を置く。CI の lint のジョブは、`ok_*.cpp` が通り、`ng_W<名>.cpp` が終了コード 0 以外で出力に `-Werror=<名>` を含むことを確かめる（CI の GCC がその旗を知り、効いていることを見るため）。`-Wformat=2` の見本は、GCC が出す警告の名で `ng_Wformat-nonliteral.cpp` とする。
   - 規約の検査（`tools/lint_cpp.py`）: LLD 1.2 の C++ の規約のうち、止まり方（`exit` などの呼び出し。6.12 の `src/common.cpp` を除く）、シグナル（`signal`・`sigaction`。`src/common.cpp` を除く）、出力（`std::cout`・`std::cerr`・`std::clog`・`printf`・`puts`）、使う型（`std::optional`・`std::variant`・`std::any`）、名前（`__` を含む名前と、`_` と英大文字で始まる名前。標準・処理系・ABI が決める名前だけを許す）、ヘッダーの `#pragma once` を見る。呼び出しは、名前だけのもの（`return`・`else` などの式を置けるキーワードの直後を含む）と、`std::`・`::`（グローバルの名前空間）を付けたものを見る。`tests/src/` には名前だけを当てる。コメント・文字列・文字のリテラル・raw 文字列の中は見ない。
4. **JavaScript（`lint-js`）**:
   - 対象は `public/index.html` と `tests/public/*.js`。`docs/decisions/research/`・`docs/mockup/` は対象の外。
   - `public/index.html` は `tools/lint_js.py` がすべての script 要素を取り出し、`src=` の無い要素の中身を tree-sitter-javascript で読む。見るもの: 開始タグの `type="module"`、中身の `import`・`export`・`import(…)`・`import.meta`（HLD の [DEC130](../30_HLD.md#4134-設計判断)「JavaScript はモジュールを使わない ES2020」）、構文の誤り、ES2021 以降の構文と組み込みのうち LLD 1.2 の例に挙がったもの、中身の最初の `// trace:` のコメントと次の `'use strict';`、`var`。`'use strict';` と `var` は、ページの始めの要素（`id="findsummits-start"`。LLD 9.2.1）に当てず、始めの要素は 1 つだけで、`src` を持たず、中身が LLD 9.2.1 の決めた `start_page();` の 1 文だけかを見る。組み込みのメソッドは、呼び出し先を見ずに名前で見る（同じ名前の自前とライブラリのメソッドも止まる。2026-12-04 に jj1xgo が、検査を今のまま開発ガイドに書くと決めた）。jj1xgo が会話で tree-sitter を選んだ。
   - ES2021 以降のものは列挙したものだけを見る。列挙の外は機械では見ず、レビューで見る（LLD 1.2 の正は「ECMAScript 2020 までの構文と標準の組み込みだけを使う」の 1 文で、列挙は例のため）。
   - `tests/public/*.js` は Node.js で動かすテストで、ES2020 の制限を掛けない（LLD 1.2 のテストの枠組み）。`node --check` で構文だけを見る。Node.js が要るのは、このファイルがあるときだけ。
5. **bash（`lint-sh`）**:
   - 対象は `scripts/`・`tools/` の git 管理のファイルのうち、拡張子が `.sh` か、1 行目の `#!` に `bash` があるもの。`.github/workflows/` の中の bash と、`docs/decisions/research/`・`docs/mockup/` の `.sh` は対象の外。
   - すべての対象に shellcheck（shellcheck-py の wheel）を走らせる。
   - 規約の検査（`tools/lint_sh.py`）は、LLD が決めた bash のプログラム（`scripts/run_pipeline.sh`・`scripts/build_public_site.sh`）にだけ当てる: 1〜6 行目（1・2 行目は LLD 5.1・10.1 の shebang と trace、3〜6 行目は LLD 1.2 の規約）、足し算の `((i++))`・`let i++`、コマンドの位置の `cd`・`pushd`・`popd`、文字の範囲（配列の添字は除く）。コメント・ヒアドキュメントの本文・引用符の中は見ない（文字の範囲は引用符の中も見るので、表示の文字列でも止まる。2026-12-04 に jj1xgo が、検査を今のまま開発ガイドに書くと決めた）。
6. **規約ごとの機械化の一覧**: LLD 1.2 の規約のどれを機械で見て、どれを見ないか（見ない理由）は、[開発ガイド §3](../03_development.md#3-検証と文書更新)を正本にし、ここには写さない。
7. **抑止**: `tools/lint_cpp.py`・`tools/lint_js.py`・`tools/lint_sh.py` の検査には抑止のコメントを設けない（誤検知は検査の方を直す）。GCC の警告と shellcheck の指摘を黙らせるときは、`#pragma GCC diagnostic` と `# shellcheck disable=` だけを使い、同じ行か直前の行に理由を書く。

## Alternatives

- **Debian の apt の道具（shellcheck・clang-tidy・node-acorn）**: 開発の道具の入手元が PyPI と apt の 2 つに分かれ、CI と手元とコンテナで入れ方を別に保つことになる。PyPI の wheel で足りるので採らない。jj1xgo が PyPI の wheel を選んだ。
- **clang-tidy を足す**: 処理系を GCC だけに決めている（[DEC10](../30_HLD.md#266-設計判断)「処理系は GCC だけを保証」）ので、Clang でコードを読む道具を入れると、GCC で通るコードに Clang だけの指摘が出うる。jj1xgo が GCC だけを選んだ。
- **JavaScript を Node.js と正規表現で見る**: 文字列・コメント・正規表現の字句を正規表現で見分けるのは誤検知が多い。構文木で見る tree-sitter を選んだ。
- **esprima・acorn（npm）**: npm の依存を入れることになる（[ADR-OPS-010](ADR-OPS-010-browser-automation-without-npm.md) で避けた）。
- **`-fsyntax-only` で検査する**: 速いが、最適化の段で出る警告（`-Wnull-dereference` など）を見落とす。
- **`-Wsign-conversion` を採り、見本を cast で直す**: LLD 6 章の型と式（64 ビットの符号付きの添字）と食い違い、製造のたびに cast が増える。採らない。
- **lint をビルドと同じく `-Werror` 無しにする**: 警告ゼロ（[DEC23](../30_HLD.md#266-設計判断)「警告はゼロにするがビルドは止めない」）を機械で確かめられない。ビルドは止めず、lint で止める形にした。

## Consequences

- CI の lint のジョブに g++・pkg-config・OpenCV と GoogleTest の開発用のパッケージと Node.js 24 を入れる段が増え、所要が延びる。月 1 回の `lint-latest` のジョブも同じ。
- 手元で `src/` に `.cpp` を足すと、`make lint` に g++ と pkg-config と OpenCV・GoogleTest の開発用のパッケージが要る。`tests/public/*.js` を足すと Node.js が要る（[環境定義](../01_environment.md#開発環境)）。
- GCC の版を上げて新しい警告が出たときは、ビルドは止まらず、`make lint` が止まる。直すか、旗の扱いをこの ADR に足して見直す。
- tree-sitter-javascript の版が上がって節の名前が変わると、`tools/lint_js.py` のテストが落ちる（月 1 回の `lint-latest` のジョブも、更新した venv で `make test-tools` を動かす。製品のファイルが無い間も、検査器が動くかをこれで見る）。そのときは、新しい版の名前に合わせて直す。
- Python の版（CI の 3.13 と手元の 3.14）は、別の課題 [#442](https://github.com/jj1xgo/findsummits/issues/442)「開発と CI の Python の版のそろえ方と、最新への追従を決める」で決める。
- HLD 2.6.5 の表と DEC23、詳細設計書 2.5、開発ガイド §3、環境定義を、本 ADR に合わせて直した。
