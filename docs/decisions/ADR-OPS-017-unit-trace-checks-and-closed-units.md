# ADR-OPS-017: 追跡の照合を単位ごとに掛け、閉じた単位には常に掛ける

| 項目 | 内容 |
|---|---|
| 状態 | 採用・実装済み |
| 決定日 | 2026-12-04 |

---

## Context

製造（COD）の単位は、詳細設計書（LLD）のモジュールである（[ADR-OPS-015](ADR-OPS-015-cod-tracking-and-review.md)）。単位を閉じる条件の 1 つは、その単位について、追跡の照合（`tools/lint_trace.py` の T2・T5 に当たるもの）の指摘が 0 件で、`make lint` が通ることである（[開発ガイド 7.4](../03_development.md#74-製造codの進め方)）。

`tools/lint_trace.py` は、LLD の「ファイル」のパスの実在（T2）と、「ファイル」の対象外・名乗りの欠け（T5）を、LLD を `IMPLEMENTED_STAGES` に入れたときに全体へ一度に効かせる（[ADR-OPS-011](ADR-OPS-011-separate-lld-confirmation-from-code-checks.md)。名乗りの誤り〈LLD に無いモジュールを名乗る T2、名乗ったモジュールの「ファイル」に無い T5〉は、LLD を `CONFIRMED_STAGES` に入れたときから効いている）。単体テスト（UT）の自動のケースを名乗るテストのコードの欠け（T5）も、UT を `IMPLEMENTED_STAGES` に入れたときに全体へ効く（[ADR-OPS-005](ADR-OPS-005-test-document-status-and-t5-timing.md)）。製造の段では、LLD と UT を `IMPLEMENTED_STAGES` に足すのは取りまとめ（全単位を閉じた後）の変更である。そのため次の 2 つが起きる。

- 製造の途中で 1 つの単位だけを照らす手段が無く、単位を閉じる条件を確かめられない（[#379](https://github.com/jj1xgo/findsummits/issues/379)「COD の単位に入る前に、単位ごとの追跡の照合の手段を作る」）。
- 単位を閉じた後の変更で文書とコードの対応が崩れても、取りまとめまで CI では気づけない（[#441](https://github.com/jj1xgo/findsummits/issues/441)「閉じた単位の追跡の照合（T5）を CI の既定の検査で常に掛ける」）。

どちらも、ゲート 4（LLD → COD）の条件 (t) で、どの単位にも入る前に作る作業の道具に当たる。

## Decision

案（単位の集合を検査に通す、#441 も同じ変更で行う、単位に割り当てられない検査は段のままにする）は jj1xgo が会話で選び、それを含む設計を承認した。細部（下の各項の書き方、T1 の種類、No-Go のときの扱い）は作業者が補い、計画のレビューを通した。

1. **単位の集合**: `tools/lint_trace.py` に、閉じた単位の LLD の ID を並べる定数 `CLOSED_UNITS`（初めは空）を置く。検査に使う単位の集合は、`CLOSED_UNITS` と、コマンドの行の `--unit`（`make lint-trace UNIT=<モジュール名>`。`UNIT="common LLD-index_calc"` のように空白で区切って複数を指定でき、`LLD-` の無い名前には付けて LLD の ID にそろえる。`common` と `LLD-common` は同じ単位）で指定した単位の和とする。`CLOSED_UNITS` の書式と重複は、和を取る前に見る（4）。`--unit` は検査を足す入口で、指定しても全体の検査と `CLOSED_UNITS` の単位の検査は今までどおり走る。
2. **単位に効かせる規則**: 単位の集合にある単位には、段を `IMPLEMENTED_STAGES` に入れたときと同じ規則（製品のコードの T2・T5 は LLD の段、UT のケースの T5 は UT の段の規則）を、その単位の分だけ先に効かせる。
   - その単位の「ファイル」のパスが git の管理下にある（T2）。
   - 「ファイル」のそれぞれが製品のコードの対象で、`trace: LLD-<モジュール名>` を持つ（T5）。
   - その単位の UT の自動のケース（単体テスト仕様書〈`50_UT.md`〉にあり、ID が `UT-<モジュール名>-NNN` の書式でモジュール名がその単位と同じで、ID の直後に `（手動）` の印が無いもの。段を入れたときの照合と同じ集合）のそれぞれに、`trace:` を持つテストのコードがある（T5）。「ファイル」のパスが git に無いときは、今の段の照合と同じく T2 だけを出し、そのパスの T5 は重ねない。
3. **段のまま残す規則**: どのモジュールも名乗らない製品のファイルと、どのケースも名乗らないテストのファイルは、どの単位のものか決められないので、今までどおり段を `IMPLEMENTED_STAGES` に入れたときから効かせる。単位の側は 2 の規則で覆う。結合テスト（IT）・システムテスト（ST）のテストのコードも段のままにする。名乗りの誤り（LLD に無いモジュールを名乗る T2、名乗ったモジュールの「ファイル」に無い T5。LLD を `CONFIRMED_STAGES` に入れたときから）と、テストのコードが指すケースの実在（T2。段によらない）は、今も全体に効いていて変えない。
4. **単位の集合が黙って外れないための検査**: 次は T1 で止め、`EXEMPTIONS` では外せない。`CLOSED_UNITS` が tuple でない（`('LLD-a')` のように `,` を忘れた文字列）、単位の ID の書式違い（`CLOSED_UNITS` でも `--unit` でも。末尾の改行も書式違い）、LLD に無い単位、`CLOSED_UNITS` の中の重複、単位の集合が空でないのに LLD か UT が `CONFIRMED_STAGES` に無いこと。LLD と UT が両方 `IMPLEMENTED_STAGES` に入った後は、単位の集合は全体に含まれるので、`CLOSED_UNITS` が空でないことは指摘しない（取りまとめで空にするかは、取りまとめの計画で決める）。
5. **単位を閉じる手順と一覧の維持**: 単位を閉じる変更（章のブランチで、その単位を devel へ取り込む前の commit）で、その単位を `CLOSED_UNITS` に足す。作業中は `make lint-trace UNIT=<モジュール名>` で照らす。閉じるときは、章（塊）を devel へ取り込んで push した commit（push の先端。章の途中の commit ではない）の `CLOSED_UNITS` にその ID があることと、その commit の CI の `lint` のジョブの成功を、同じ SHA で確かめる（CI の成功だけでは、一覧への足し忘れが分からないため）。閉じた単位の ID を `CLOSED_UNITS` から外してよいのは、6 の No-Go のときと、取りまとめ（LLD と UT を `IMPLEMENTED_STAGES` に入れる変更）のときだけとする。ID を外したことは T1 では分からないので、`CLOSED_UNITS` を変える差分のレビューで、外した ID が無いか、あればこの 2 つの場面か（記録に理由があるか）を確かめる。
6. **再審査の No-Go**: 再審査が No-Go になり、LLD か UT を `CONFIRMED_STAGES` から外すとき（ゲート 4 の再審査のほか、上位の段を外した結果 LLD か UT が外れるときを含む）は、同じ変更で `CLOSED_UNITS` を空にする（空にしないと 4 の T1 で CI が止まる）。再審査の記録には、空にする直前の commit（`CLOSED_UNITS` が空でない最後の commit）を書く。戻すのは、LLD と UT の両方が再び `CONFIRMED_STAGES` に入る変更（2 つの段を別の変更で戻すときは、後の方の変更）で、記録した commit の一覧を、閉じた単位の課題（閉じたままのもの）と照らして戻す。取りまとめで一覧を空にした後の No-Go では、取りまとめの直前の commit を戻す元にする（取りまとめの計画で、その commit を記録に書く）。
7. **CI**: CI の定義は変えない。CI の `make -k lint` が `CLOSED_UNITS` を読むので、閉じた単位には既定の検査で常に効く。

## Alternatives

- 全体を実装済みとして流し、指摘を単位で絞る: 作るものは最も少ないが、指摘の文字列で単位を見分けるので壊れやすく、CI で閉じた単位に常に掛けるにも同じ絞り込みが要る。jj1xgo が単位の集合の案を選んだ。
- 閉じた単位への常時の照合（#441）を、単位を指定した照合（#379）と別に進める: 段で効かせる決定の改訂を、ADR と開発ガイドで 2 回行うことになる。
- 単位に割り当てられない 2 つの検査も、テストのファイル名などで単位に割り当てる: 規則が増え、割り当ての誤りが新しい誤りの元になる。jj1xgo が設計で段のままにした。
- ADR-OPS-011 への追記で済ませる: 段の時機の記述が ADR-OPS-005・ADR-OPS-011・ADR-OPS-015・[ADR-URD-020](ADR-URD-020-requirement-traceability-and-consistency.md)・[ADR-LLD-001](ADR-LLD-001-lld-format-module-granularity-and-t2-timing.md) に分かれていて、1 つの追記では足りない。
- 再審査の No-Go で LLD か UT を外したとき、段の欠けの T1 を出さず、単位の集合を黙って外す: 単位の照合が知らせなしに止まる。

## Consequences

- [開発ガイド 6.2](../03_development.md#62-検査) の表の T1・T2・T5 の行と表の下の箇条に、単位の集合と入口を書いた。[7.4](../03_development.md#74-製造codの進め方) の単位を閉じる条件 3 を「その単位を `CLOSED_UNITS` に足した版で指摘が 0 件で、`make lint` が通る」と読める形にし、閉じるときの手順を足した。[§4](../03_development.md#4-フェーズゲート) の再審査の No-Go の段落に 6 を足した。
- ADR-OPS-005・ADR-OPS-011・ADR-OPS-015・ADR-URD-020・ADR-LLD-001 に、この ADR を指す追記を足した。
- 7.4 の条件 3 の書き換えと §4 への追加は、ゲート 4 の判定（条件付きGo とその条件）に影響しないと、jj1xgo が 2026-12-04 に判断した（求める中身〈その単位の T2・T5 が 0 件〉は変わらず、条件 (t) が作るよう求めた手段を書くだけで、No-Go のときの扱いは判定の結論に触れないため）。
- `make lint-trace` は `UNIT` を make の展開をせずに読み（`$(value UNIT)`）、各語を `'` で囲んで渡し、シェルにも解釈させない（`UNIT='a|true'` や `UNIT='$(true)'` のような値で、`tools/lint_trace.py` の失敗が make の成功に隠れたり、単位が黙って消えたりしないように。取り込みの前のレビューの指摘）。
- 単体テスト仕様書などのテスト文書の段を、文書自身の見直しで `CONFIRMED_STAGES` から外す道は、[ADR-OPS-005](ADR-OPS-005-test-document-status-and-t5-timing.md) で決めていない。その道を決めるときは、この ADR の 5（ID を外してよい場面）と 6（空にする時機）も合わせて見直す。
- 実装は commit 3e4e11f（`tools/lint_trace.py` の `CLOSED_UNITS`・`parse_units`・`check_units` と `check_lld`・`check_code`・`run_checks` の単位の集合、`Makefile` の `lint-trace` の `UNIT`、`tests/tools/test_lint_trace.py` の `UnitTest` 20 件。`make test-tools` は 472 件で成功）。
- 実物での確かめ（2026-12-04、devel e45e3d0 の上）: `make lint-trace` と `make lint-trace UNIT=` は指摘なし。`make lint-trace UNIT=common` は `LLD-common` の「ファイル」が git に無い T2 が 1 件と、`UT-common-NNN` のテストのコードが無い T5 が 46 件で止まる（製造で消える）。`UNIT=nope` は T1（LLD に無い単位）で止まる。`CLOSED_UNITS` を一時的に `('LLD-common',)` にすると、`UNIT` を指定しない `make lint-trace` でも同じ 47 件が出て、`UNIT=fetch_tiles` を足すと `LLD-fetch_tiles` の 51 件が加わる。
- LLD の 26 のモジュールをすべて単位に入れた T2・T5（903 件）は、LLD と UT を `IMPLEMENTED_STAGES` に入れたときの T2・T5（920 件）から段のままの 2 種（17 件）を除いたものと一致し、単位の側に重複は無い。
