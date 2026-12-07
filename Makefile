# CMP4（地形解析エンジン）の C++ のビルド。指定は HLD 2.6.5、ターゲット名と置き場は LLD 2.5。
# 試作（src/*.c・tests/test_*.c）は proto の名前で build/proto/ に作る。最後の比較（ADR-SRS-089）まで残し、
# 取りまとめで除く。
BUILDDIR = build
OBJDIR = $(BUILDDIR)/obj

# pkg-config は C++ のビルドに入るターゲットと、.cpp があるときの make lint-cpp でだけ、初めて使うときに
# 1 回だけ走らせる（OpenCV と gtest が無い環境でも、.cpp が無ければ make lint が通る）。
# VAR = $(eval VAR := …)$(VAR) は、最初の参照で値を決めて単純展開の変数に置き換える
PKG_CONFIG ?= pkg-config
OPENCV_CFLAGS = $(eval OPENCV_CFLAGS := $(patsubst -I%,-isystem %,$(shell $(PKG_CONFIG) --cflags opencv4)))$(OPENCV_CFLAGS)
OPENCV_LIBDIRS = $(eval OPENCV_LIBDIRS := $(shell $(PKG_CONFIG) --libs-only-L opencv4))$(OPENCV_LIBDIRS)
GTEST_CFLAGS = $(eval GTEST_CFLAGS := $(shell $(PKG_CONFIG) --cflags gtest_main))$(GTEST_CFLAGS)
GTEST_LIBS = $(eval GTEST_LIBS := $(shell $(PKG_CONFIG) --libs gtest_main))$(GTEST_LIBS)
CXX = g++
# 警告の旗（HLD 2.6.5 の DEC23。採った旗と採らなかった旗は ADR-OPS-016）。make lint-cpp はこれに -Werror を掛ける
CXX_WARNINGS = -Wall -Wextra -pedantic -Wshadow -Wconversion -Wold-style-cast -Wuseless-cast -Wnull-dereference \
	-Wduplicated-cond -Wduplicated-branches -Wlogical-op -Wformat=2 -Wdouble-promotion -Wcast-qual -Woverloaded-virtual
CXXFLAGS = -std=c++20 $(CXX_WARNINGS) -O2 -ffp-contract=off -pthread -MMD -MP \
	-I src $(OPENCV_CFLAGS)
LDLIBS_CMP4 = -pthread $(OPENCV_LIBDIRS) -lopencv_core -lopencv_imgcodecs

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

# テストの入口（HLD 2.6.5 の表の make test、LLD 2.5）。集合は、その時点にあるソースのファイルから決める
# （build/ のグロブで集めない。古い checkout の試作の実行ファイルを拾わないため）。ビルドやリンクの失敗
# （後の単位の src/*.cpp が無いためのものを含む）は前提の段で止まり、実行に入らずに失敗で終わる。実行の
# 失敗は最後まで走らせて名前を並べる。gtest はテストが 1 件も登録されていなければ失敗にする。
# FINDSUMMITS_REQUIRE_BROWSERS は呼んだ側の環境をそのまま node に渡す（CI は chrome,firefox。LLD 2.6 の 4）。
# FINDSUMMITS_LARGE_TESTS は設定しない（UT 6.6 の scan-022 は飛ぶ）
TEST_SRCS := $(sort $(wildcard tests/src/test_*.cpp))
TEST_BINS = $(TEST_SRCS:tests/src/%.cpp=$(BUILDDIR)/%)
FLOW_BIN = $(if $(wildcard tests/src/flow_stage.cpp),$(BUILDDIR)/flow_stage)
LAUNCH_MAIN_BIN = $(if $(wildcard tests/src/stub_stage.cpp),$(BUILDDIR)/test_launch_main)
# 段の有無は、直下の通常のファイルだけで決める（同じ名前のディレクトリは除く）。Python は unittest の discover が
# 数える形、JavaScript は node --test に渡すグロブの形
PY_TESTS := $(shell find tests/scripts -maxdepth 1 -type f -name 'test*.py' 2>/dev/null | sort)
JS_TESTS := $(shell find tests/public -maxdepth 1 -type f -name 'test_*.js' 2>/dev/null | sort)

# SIGXFSZ は既定の扱いに戻して起動する（UT 6.12 の子の準備の前提。起動元が無視にしていると、製品が無視にしなくてもテストが通る）
test: $(FLOW_BIN) $(TEST_BINS) $(LAUNCH_MAIN_BIN) $(if $(PY_TESTS),venv)
	@failed=''; \
	if [ -n '$(strip $(FLOW_BIN) $(TEST_BINS))' ]; then \
		for t in $(FLOW_BIN) $(TEST_BINS); do \
			echo "make test: $$t"; \
			GTEST_FAIL_IF_NO_TEST_LINKED=1 env --default-signal=XFSZ ./$$t ||failed="$$failed $$t"; \
		done; \
	else echo 'make test: tests/src のテストが無いので飛ばした'; fi; \
	if [ -n '$(PY_TESTS)' ]; then \
		echo 'make test: tests/scripts'; \
		venv/bin/python3 -m unittest discover -s tests/scripts -t . || failed="$$failed tests/scripts"; \
	else echo 'make test: tests/scripts のテストが無いので飛ばした'; fi; \
	if [ -n '$(JS_TESTS)' ]; then \
		echo 'make test: tests/public'; \
		node --test 'tests/public/test_*.js' || failed="$$failed tests/public"; \
	else echo 'make test: tests/public のテストが無いので飛ばした'; fi; \
	if [ -n "$$failed" ]; then echo "make test: 失敗:$$failed"; exit 1; fi; \
	echo 'make test: すべて通った'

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
	venv/bin/python3 -m pip install --only-binary numpy,shapely,pillow,shellcheck-py,tree-sitter,tree-sitter-javascript -r requirements.txt
	@touch venv/.installed

# venv をクリーン再構築（孤立パッケージを除去し requirements.txt と完全一致させる）
# 定期実行・requirements.txt から外したパッケージの除去に使う
venv-rebuild:
	rm -rf venv
	$(MAKE) venv

# 機械的チェックの集約エントリ。ツール追加時はここに依存を足す。
# 最初に失敗した依存で止まる（GNU make の既定）。すべての結果を 1 回で見るときは make -k lint（CI はこの形）
lint: lint-md lint-py lint-geojson lint-html lint-trace lint-cpp lint-js lint-sh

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

# C++ の検査（チェックのみ・ファイルは書き換えない。ADR-OPS-016）。
# 既定対象: git 管理下の src/・tests/src/ の .cpp・.hpp。LINT_CPP_PATHS を指定した場合はそのパスを対象にする（override）。
# .cpp ごとに、ビルドと同じ CXXFLAGS（依存の .d を書く -MMD -MP を除く）と gtest の旗に -Werror を掛けて
# -c -o /dev/null でコンパイルし（-fsyntax-only は最適化の段を通らず -Wnull-dereference などが出ないため）、
# 続けて LLD 1.2 の C++ の規約の検査（tools/lint_cpp.py）をすべての対象に走らせる。全部を見てから失敗をまとめる。
# .cpp が無ければ CXXFLAGS を展開しないので、pkg-config も g++ も要らない。試作の C（src/*.c）は対象の外。
# 抑止は GCC の #pragma GCC diagnostic だけで、同じ行か直前の行に理由を書く（docs/03_development.md §3）。
# 既定の対象の列挙は、git の終了コードを末尾の lint-cpp-rc=<n> で受け、同じ 1 回の結果で対象と成否を決める。
LINT_CPP_PATHS ?=
LINT_CPP_GIT = $(if $(LINT_CPP_PATHS),lint-cpp-rc=0,$(shell git ls-files 'src/*.cpp' 'src/*.hpp' 'tests/src/*.cpp' 'tests/src/*.hpp' 2>/dev/null; echo "lint-cpp-rc=$$?"))
lint-cpp: venv
	@$(eval LINT_CPP_LIST := $(LINT_CPP_GIT)) \
	$(eval LINT_CPP_FILES := $(or $(LINT_CPP_PATHS),$(filter-out lint-cpp-rc=%,$(LINT_CPP_LIST)))) \
	$(if $(filter lint-cpp-rc=0,$(LINT_CPP_LIST)),,echo "make lint: lint-cpp の対象を git で列挙できない"; exit 2;) \
	$(if $(LINT_CPP_FILES),,echo "make lint: lint-cpp の対象が無いので飛ばした"; exit 0;) \
	s1=0; \
	$(if $(filter %.cpp,$(LINT_CPP_FILES)),for f in $(filter %.cpp,$(LINT_CPP_FILES)); do \
	  $(CXX) $(filter-out -MMD -MP,$(CXXFLAGS)) $(GTEST_CFLAGS) -Werror -c "$$f" -o /dev/null || s1=1; \
	done;) \
	venv/bin/python3 tools/lint_cpp.py $(LINT_CPP_FILES); s2=$$?; \
	exit $$([ $$s1 -ge $$s2 ] && echo $$s1 || echo $$s2)

# 要求の追跡と整合の検査（docs/03_development.md「6. 要求の追跡と整合」）。
# 文書をまたいで照合するため、LINT_*_PATHS に関係なく常にリポジトリ全体（git ls-files）を見る。
# UNIT=<モジュール名> で、その単位（LLD のモジュール）に T2・T5 を段より先に掛ける（LLD- は付けても付けなくてもよい。
# 空白で区切って複数を指定できる。例: make lint-trace UNIT="common LLD-index_calc"）。指定しても全体の検査と
# tools/lint_trace.py の CLOSED_UNITS の単位の検査は走る（docs/03_development.md 6.2、ADR-OPS-017）。
# UNIT は $(value) で make の展開をせずに読み、各語を ' で囲んで渡してシェルにも解釈させない
# （| や ; や $(…) で lint_trace.py の失敗が隠れたり、単位が黙って消えたりしないように）。
lint-trace: venv
	venv/bin/python3 tools/lint_trace.py $(foreach u,$(value UNIT),'--unit=$(subst ','\'',$(u))')

# JavaScript の検査（チェックのみ・ファイルは書き換えない。ADR-OPS-016）。
# 既定対象: git 管理下の public/index.html と tests/public/*.js。LINT_JS_PATHS を指定した場合はそのパスを対象にする（override）。
# .html は tools/lint_js.py（tree-sitter-javascript の wheel）で、すべての script 要素の ES2020 の制限と
# LLD 1.2 の JavaScript の規約を見る。tests/public/*.js（Node.js で動かすテスト。ES2020 の制限は掛けない）は
# node --check で構文だけを見るので、.js があるときだけ Node.js が要る。全部を見てから失敗をまとめる。
# docs/decisions/research/・docs/mockup/ の .js と .html は対象の外。抑止のコメントは設けない。
LINT_JS_PATHS ?=
lint-js: venv
	@if [ -n "$(LINT_JS_PATHS)" ]; then targets="$(LINT_JS_PATHS)"; \
	else targets=$$(git ls-files public/index.html 'tests/public/*.js') || { echo "make lint: lint-js の対象を git で列挙できない"; exit 2; }; fi; \
	if [ -z "$$targets" ]; then echo "make lint: lint-js の対象が無いので飛ばした"; exit 0; fi; \
	html=""; s1=0; s2=0; \
	for f in $$targets; do \
	  case "$$f" in \
	    *.html) html="$$html $$f" ;; \
	    *.js) node --check "$$f" || s1=1 ;; \
	    *) echo "make lint: lint-js は $$f を扱わない（.html か .js）"; s1=1 ;; \
	  esac; \
	done; \
	if [ -n "$$html" ]; then venv/bin/python3 tools/lint_js.py $$html || s2=1; fi; \
	exit $$([ $$s1 -ge $$s2 ] && echo $$s1 || echo $$s2)

# bash の検査（チェックのみ・ファイルは書き換えない。ADR-OPS-016）。
# 既定対象: git 管理下の scripts/・tools/ のうち bash のファイル（拡張子 .sh か、1 行目の #! に bash）。
# LINT_SH_PATHS を指定した場合はそのパスを対象にする（override）。
# shellcheck（shellcheck-py の wheel）と、LLD 1.2 の bash の規約の検査（tools/lint_sh.py）の両方を走らせる。
# docs/decisions/research/・docs/mockup/ の .sh と .github/workflows/ の中の bash は対象の外。
# 抑止は shellcheck の `# shellcheck disable=` だけで、同じ行か直前の行に理由を書く（docs/03_development.md §3）。
LINT_SH_PATHS ?=
lint-sh: venv
	@if [ -n "$(LINT_SH_PATHS)" ]; then cand="$(LINT_SH_PATHS)"; \
	else cand=$$(git ls-files scripts tools) || { echo "make lint: lint-sh の対象を git で列挙できない"; exit 2; }; fi; \
	targets=$$(venv/bin/python3 tools/lint_sh.py --list $$cand) || { echo "make lint: lint-sh の対象を選べない"; exit 2; }; \
	if [ -z "$$targets" ]; then echo "make lint: lint-sh の対象が無いので飛ばした"; exit 0; fi; \
	venv/bin/shellcheck $$targets; s1=$$?; \
	venv/bin/python3 tools/lint_sh.py $$targets; s2=$$?; \
	exit $$([ $$s1 -ge $$s2 ] && echo $$s1 || echo $$s2)

# tools/ の道具のテスト（標準ライブラリの unittest）
test-tools: venv
	venv/bin/python3 -m unittest discover -s tests/tools -p 'test_*.py'

# lint ツールを PyPI の最新の安定版へ上げてからチェック（既存 venv の更新 + CI 用）。
# requirements.txt は lint ツールの版を固定しないため、実行後に venv を戻す必要はない。
# make venv は導入済みの版を上げないので、既存 venv の lint ツールはこの target で上げる。
# 対象は requirements.txt の lint ツールと揃え、ランタイム依存を -r で一括に上げない。
# make venv と同じ --only-binary を付ける（geojson-validator は shapely に依存し、shellcheck-py・tree-sitter・
# tree-sitter-javascript はソースの配布物もあるので、wheel が無ければ入れずに止める。ADR-OPS-016）。
# 更新後に 7 つの道具の版を表示する（PyPI に届かず更新されなかった場合も、表示された版で確かめられるように）。
lint-latest: venv
	venv/bin/python3 -m pip install --upgrade --only-binary numpy,shapely,pillow,shellcheck-py,tree-sitter,tree-sitter-javascript \
		pymarkdownlnt ruff geojson-validator djlint shellcheck-py tree-sitter tree-sitter-javascript
	venv/bin/python3 -m pip list --format=freeze | grep -iE '^(pymarkdownlnt|ruff|geojson[-_]validator|djlint|shellcheck[-_]py|tree[-_]sitter|tree[-_]sitter[-_]javascript)=='
	@$(MAKE) lint

.PHONY: all clean test FORCE proto proto-findsummits proto-test_mesh_analyze proto-test_analyze proto-test_terrain_image venv venv-rebuild lint-md lint-py lint-geojson lint-html lint-trace lint-cpp lint-js lint-sh test-tools lint-latest
