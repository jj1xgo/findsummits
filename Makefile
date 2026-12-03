# CMP4（地形解析エンジン）の C++ のビルド。指定は HLD 2.6.5、ターゲット名と置き場は LLD 2.5。
# 試作（src/*.c・tests/test_*.c）は proto の名前で build/proto/ に作る。最後の比較（ADR-SRS-089）まで残し、
# 取りまとめで除く。
BUILDDIR = build
OBJDIR = $(BUILDDIR)/obj

# pkg-config は C++ のビルドに入るターゲットでだけ走らせる（= の再帰展開。CI の lint には OpenCV が無い）
PKG_CONFIG ?= pkg-config
CXX = g++
CXXFLAGS = -std=c++20 -Wall -Wextra -pedantic -O2 -ffp-contract=off -pthread -MMD -MP \
	-I src $(patsubst -I%,-isystem %,$(shell $(PKG_CONFIG) --cflags opencv4))
LDLIBS_CMP4 = -pthread $(shell $(PKG_CONFIG) --libs-only-L opencv4) -lopencv_core -lopencv_imgcodecs
GTEST_CFLAGS = $(shell $(PKG_CONFIG) --cflags gtest_main)
GTEST_LIBS = $(shell $(PKG_CONFIG) --libs gtest_main)

CXX_SRCS := $(wildcard src/*.cpp)
CXX_OBJS = $(CXX_SRCS:src/%.cpp=$(OBJDIR)/%.o)
# main を持つのは src/analyze_terrain.cpp だけ（LLD 2.5）。テストは main を持たない .cpp をリンクする
LIB_OBJS = $(filter-out $(OBJDIR)/analyze_terrain.o,$(CXX_OBJS))
TEST_OBJS = $(patsubst tests/src/%.cpp,$(OBJDIR)/tests/%.o,$(wildcard tests/src/*.cpp))
# src/*.cpp の集合（足した・消した）が変わったらリンクし直すための印。中身が変わったときだけ書き直す
SRCS_LIST = $(OBJDIR)/cxx_srcs.list

# .cpp が無い間は何もしない。main が入るまではオブジェクトだけを作る
all: $(CXX_OBJS) $(if $(wildcard src/analyze_terrain.cpp),$(BUILDDIR)/analyze_terrain)
	@:

$(BUILDDIR)/analyze_terrain: $(CXX_OBJS) $(SRCS_LIST)
	$(CXX) $(CXXFLAGS) -o $@ $(filter %.o,$^) $(LDLIBS_CMP4)

$(SRCS_LIST): FORCE
	@mkdir -p $(@D)
	@echo '$(CXX_SRCS)' | cmp -s - $@ || echo '$(CXX_SRCS)' > $@

FORCE:

$(OBJDIR)/%.o: src/%.cpp
	@mkdir -p $(@D)
	$(CXX) $(CXXFLAGS) -c $< -o $@

# テスト用の実行ファイル（LLD 2.5）: tests/src/test_<群>.cpp ごとに 1 本
$(BUILDDIR)/test_%: $(OBJDIR)/tests/test_%.o $(LIB_OBJS) $(SRCS_LIST)
	$(CXX) $(CXXFLAGS) -o $@ $(filter %.o,$^) $(LDLIBS_CMP4) $(GTEST_LIBS)

# main の振る舞いを確かめる試験用（gtest_main をリンクしない）
$(BUILDDIR)/test_launch_main: $(OBJDIR)/analyze_terrain.o $(OBJDIR)/launch.o $(OBJDIR)/common.o \
		$(OBJDIR)/tests/stub_stage.o
	$(CXX) $(CXXFLAGS) -o $@ $^ $(LDLIBS_CMP4)

# 呼ぶ順などを確かめる試験用
$(BUILDDIR)/flow_stage: $(OBJDIR)/tests/flow_stage.o $(OBJDIR)/tests/stub_analysis.o $(OBJDIR)/stage.o \
		$(OBJDIR)/common.o $(OBJDIR)/convert.o $(OBJDIR)/target.o
	$(CXX) $(CXXFLAGS) -o $@ $^ $(LDLIBS_CMP4) $(GTEST_LIBS)

# GoogleTest を使うテストのソース
$(OBJDIR)/tests/test_%.o: tests/src/test_%.cpp
	@mkdir -p $(@D)
	$(CXX) $(CXXFLAGS) $(GTEST_CFLAGS) -c $< -o $@

$(OBJDIR)/tests/flow_stage.o: tests/src/flow_stage.cpp
	@mkdir -p $(@D)
	$(CXX) $(CXXFLAGS) $(GTEST_CFLAGS) -c $< -o $@

# スタブなど、ほかのテストの補助のソース
$(OBJDIR)/tests/%.o: tests/src/%.cpp
	@mkdir -p $(@D)
	$(CXX) $(CXXFLAGS) -c $< -o $@

-include $(wildcard $(OBJDIR)/*.d $(OBJDIR)/tests/*.d)

# 試作（C）。成果物は build/proto/、中間のファイルは build/proto/obj/
PROTO_CC = gcc
PROTO_CFLAGS = -O2 -Wall -I./src
PROTO_LIBS = -lpng -lm
PROTO_DIR = $(BUILDDIR)/proto
PROTO_OBJDIR = $(PROTO_DIR)/obj
PROTO_CORE_SRCS = $(filter-out src/main.c, $(wildcard src/*.c))
PROTO_CORE_OBJS = $(PROTO_CORE_SRCS:src/%.c=$(PROTO_OBJDIR)/%.o)
PROTO_TEST_OBJS = $(patsubst tests/test_%.c,$(PROTO_OBJDIR)/test_%.o,$(wildcard tests/test_*.c))

proto: proto-findsummits proto-test_mesh_analyze proto-test_analyze proto-test_terrain_image

proto-findsummits: $(PROTO_DIR)/findsummits
proto-test_mesh_analyze: $(PROTO_DIR)/test_mesh_analyze
proto-test_analyze: $(PROTO_DIR)/test_analyze
proto-test_terrain_image: $(PROTO_DIR)/test_terrain_image

$(PROTO_DIR)/findsummits: $(PROTO_CORE_OBJS) $(PROTO_OBJDIR)/main.o
	$(PROTO_CC) $(PROTO_CFLAGS) -o $@ $^ $(PROTO_LIBS)

$(PROTO_DIR)/test_%: $(PROTO_OBJDIR)/test_%.o $(PROTO_CORE_OBJS)
	$(PROTO_CC) $(PROTO_CFLAGS) -o $@ $^ $(PROTO_LIBS)

$(PROTO_OBJDIR)/test_%.o: tests/test_%.c
	@mkdir -p $(@D)
	$(PROTO_CC) $(PROTO_CFLAGS) -c $< -o $@

$(PROTO_OBJDIR)/%.o: src/%.c
	@mkdir -p $(@D)
	$(PROTO_CC) $(PROTO_CFLAGS) -c $< -o $@

# パターンで作るテストのオブジェクトを中間のファイルとして消さない（消すと毎回作り直す）。.PRECIOUS は
# 割り込まれたときの作りかけも残すので使わない。レシピが失敗したターゲットは消す
.SECONDARY: $(TEST_OBJS) $(PROTO_TEST_OBJS)
.DELETE_ON_ERROR:

clean:
	rm -rf $(BUILDDIR)

# Python 仮想環境のセットアップ
venv: venv/.installed

venv/.installed: requirements.txt
	python3 -m venv venv
	venv/bin/python3 -m pip install --upgrade pip
	# コンパイル済み拡張はビルド済み wheel のみ許可（ソースビルドに落ちると OS の共有ライブラリに依存し、別環境で動かない venv になる）
	venv/bin/python3 -m pip install --only-binary numpy,shapely,pillow -r requirements.txt
	@touch venv/.installed

# venv をクリーン再構築（孤立パッケージを除去し requirements.txt と完全一致させる）
# 定期実行・requirements.txt から外したパッケージの除去に使う
venv-rebuild:
	rm -rf venv
	$(MAKE) venv

# 機械的チェックの集約エントリ。ツール追加時はここに依存を足す（例: lint: lint-md lint-c lint-py）
lint: lint-md lint-py lint-geojson lint-html lint-trace

# Markdown lint（チェックのみ・ファイルは書き換えない）。
# 既定対象: git 管理下の全 .md。
# .claude/ は別途管理されるため本体の git ls-files では拾えず、
# git -C .claude ls-files で個別に列挙し .claude/ プレフィックスを付与して連結する。
# archives/ は凍結スナップショット、spec-findings/ は spec-panel レビュー成果物のため除外。
# plans/ は docs/ の本文を逐語で写し、相対リンクが解決できないため除外（findsummits-ops#54）。
# LINT_MD_PATHS を指定した場合はそのパスを再帰走査する（override、この場合 .claude/ 側は対象外）。
# pymarkdown は対象ごとに並列で走らせる（tools/pymarkdown_parallel.py。並列数は環境変数 LINT_JOBS、既定は CPU 数）。
# 1 本ずつ順に走らせると、全体で約 27 秒（並列なら約 16 秒。2MB の docs/40_LLD.md 1 本が下限の約 14 秒。静かなマシンでの実測）。
LINT_MD_PATHS ?=
lint-md: venv
	@if [ -n "$(LINT_MD_PATHS)" ]; then targets="$(LINT_MD_PATHS)"; ropt="-r"; \
	else targets=$$(git -c core.quotepath=false ls-files '*.md'); \
	ops_targets=""; \
	if [ -e .claude/.git ]; then \
	  ops_targets=$$(git -C .claude ls-files '*.md' ':!:archives/**' ':!:spec-findings/**' ':!:plans/**' | sed 's#^#.claude/#'); \
	fi; \
	targets="$$targets $$ops_targets"; ropt=""; fi; \
	venv/bin/python3 tools/pymarkdown_parallel.py -c .pymarkdown $$ropt $$targets; s1=$$?; \
	venv/bin/python3 tools/lint_docs.py $$targets; s2=$$?; \
	exit $$([ $$s1 -ge $$s2 ] && echo $$s1 || echo $$s2)

# Python lint（チェックのみ・ファイルは書き換えない）。
# 既定対象: git 管理下の全 .py。
# LINT_PY_PATHS を指定した場合はそのパスを対象にする（override）。
LINT_PY_PATHS ?=
lint-py: venv
	@if [ -n "$(LINT_PY_PATHS)" ]; then targets="$(LINT_PY_PATHS)"; \
	else targets=$$(git ls-files '*.py'); fi; \
	venv/bin/python3 -m ruff check $$targets

# GeoJSON lint（チェックのみ・ファイルは書き換えない）。
# 既定対象: git 管理下の全 .geojson。
# LINT_GEOJSON_PATHS を指定した場合はそのパスを対象にする（override）。
LINT_GEOJSON_PATHS ?=
lint-geojson: venv
	@if [ -n "$(LINT_GEOJSON_PATHS)" ]; then targets="$(LINT_GEOJSON_PATHS)"; \
	else targets=$$(git ls-files '*.geojson'); fi; \
	venv/bin/python3 tools/lint_geojson.py $$targets

# HTML lint（チェックのみ・ファイルは書き換えない）。
# 既定対象: git 管理下の全 .html。
# LINT_HTML_PATHS を指定した場合はそのパスを対象にする（override）。
LINT_HTML_PATHS ?=
lint-html: venv
	@if [ -n "$(LINT_HTML_PATHS)" ]; then targets="$(LINT_HTML_PATHS)"; \
	else targets=$$(git ls-files '*.html'); fi; \
	venv/bin/python3 -m djlint $$targets --lint --profile html

# 要求の追跡と整合の検査（docs/03_development.md「6. 要求の追跡と整合」）。
# 文書をまたいで照合するため、LINT_*_PATHS に関係なく常にリポジトリ全体（git ls-files）を見る。
lint-trace: venv
	venv/bin/python3 tools/lint_trace.py

# tools/ の道具のテスト（標準ライブラリの unittest）
test-tools: venv
	venv/bin/python3 -m unittest discover -s tests/tools -p 'test_*.py'

# lint ツールを PyPI の最新の安定版へ上げてからチェック（既存 venv の更新 + CI 用）。
# requirements.txt は lint ツールの版を固定しないため、実行後に venv を戻す必要はない。
# make venv は導入済みの版を上げないので、既存 venv の lint ツールはこの target で上げる。
# 対象は requirements.txt の lint ツールと揃え、ランタイム依存を -r で一括に上げない。
# geojson-validator は shapely に依存するため、make venv と同じ --only-binary を付ける。
# 更新後に 4 ツールの版を表示する（PyPI に届かず更新されなかった場合も、表示された版で確かめられるように）。
lint-latest: venv
	venv/bin/python3 -m pip install --upgrade --only-binary numpy,shapely,pillow pymarkdownlnt ruff geojson-validator djlint
	venv/bin/python3 -m pip list --format=freeze | grep -iE '^(pymarkdownlnt|ruff|geojson[-_]validator|djlint)=='
	@$(MAKE) lint

.PHONY: all clean FORCE proto proto-findsummits proto-test_mesh_analyze proto-test_analyze proto-test_terrain_image venv venv-rebuild lint-md lint-py lint-geojson lint-html lint-trace test-tools lint-latest
