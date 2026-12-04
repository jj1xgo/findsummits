# AGENTS.md

このリポジトリの全開発者・開発エージェント向け共通規則の正本。詳細は必要な作業時に下記の公開文書で確認する。

国土地理院の標高タイル（DEM5/DEM10b）を解析し、SOTA 日本支部のサミットリスト更新申請を支援する。
成果物は申請書 XLSX、エビデンス CSV、目視確認用 GeoJSON/HTML ビューア。
要件の正は [URD](docs/10_URD.md)、機能・制約は [SRS](docs/20_SRS.md)、出典は [SOURCES](ref/SOURCES.md)。

## 仕様優先と変更範囲

- 現在のコードはプロトタイプ。URD/SRS/HLD/LLD が目標状態で、コードを正式な仕様として扱わない。
- 仕様を決めてからコードを書く。SRS/HLD/LLD のレビュー中は実装に手を入れない。
- HLD/LLD が未完成の間は、意図的な仕様とコードの乖離を許容する。設計確定後は、要求が仕様・設計に落とされ、
  仕様・設計とプログラム・テストが一致していることを保つ。変更で他の更新が漏れたら CI が止まり、意図して許すずれは
  ADR に記録したものだけとする。手順は [開発ガイド「要求の追跡と整合」](docs/03_development.md#6-要求の追跡と整合)。

## 作業時の必須事項

- 開始時に branch・差分・worktree を確認し、既存の変更を保持する。
- ファイルを編集したら、そのターン内で `make lint` を実行し警告ゼロを確認してから次へ進む。
  新規ファイルは先に `git add` し、`git ls-files` による lint 対象に含める。
- 変更に関係する検証を実行し、CI 定義（[push・PR](.github/workflows/ci.yml)・[月 1 回](.github/workflows/lint-latest.yml)）の対象と実行条件を確認する。再現・回帰確認を優先し、未実行は `not run` と理由を記録する。
  lint 成功とテスト実行・実環境の動作確認を区別する。テストの定義は [テスト方針書](docs/02_test_policy.md)。
- `docs/` または `ref/SOURCES.md` の編集前に [文書管理ルール](docs/CLAUDE.md) を読む。
  採番・書式・ADR・相互参照・更新日の規則に従う。新しいデータソースの追加は用語集と SOURCES の両方を更新する。
- 次の段の本体の作業に入る前に（段ごとの時機と合格の基準は [開発ガイド §4](docs/03_development.md#4-フェーズゲート)）
  フェーズゲートを実施し、承認者の判定を記録する。
- 課題を起票するとき、欠陥を見つけたとき、レビューの段階を決めるときは [開発ガイド「課題とレビュー」](docs/03_development.md#7-課題とレビュー) を読む。
- 決定や確認を記録するときは [開発ガイド「役割と決定権」](docs/03_development.md#8-役割と決定権) を読む。
- Python の実行・依存変更・lint チェック追加時は [開発ガイド](docs/03_development.md) を読む。
- 完了時は変更内容、実際の検証結果、未解決事項を簡潔に報告する。

## ビルドと検証の入口

```bash
make venv               # Python の依存をセットアップ
make                    # build/analyze_terrain をビルド（src/*.cpp が無い間は何もせず、main が入るまではオブジェクトだけを作る）
make proto              # 試作を build/proto/ にビルド
make test               # テストをビルドして実行（HLD 2.6.5）
make lint               # Markdown/Python/GeoJSON/HTML/C++/JavaScript/bash を検証（ADR-OPS-016）
```

環境・実行例は [README](README.md) と [開発ガイド](docs/03_development.md) を参照。

## リリース

`devel → main` の直接マージは禁止。リリースは `release/*` ブランチを介す。
`release/*` → main のマージ後、main のマージコミットに annotated tag `vX.Y.Z` を打つ。採番規則と手順は
[開発ガイド](docs/03_development.md#5-バージョンとタグ)。

## 個人運用の補足

このチェックアウトに `.claude/AGENTS.md` が存在する場合は読み、メンテナ個人の課題管理・レビュー・
保存先等の補足として適用する。共通規則を全面的に上書きする正本ではない。
補足は個人運用の手順や制約を追加できるが、共通規則を重複定義・緩和しない。矛盾する場合は公開の共通規則に従う。
存在しない場合も、本ファイルとリンク先の公開文書だけで共通開発規則は成立する。
