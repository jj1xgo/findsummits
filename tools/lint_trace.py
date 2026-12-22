#!/usr/bin/env python3
"""要求の追跡と整合の検査（docs/03_development.md「6. 要求の追跡と整合」、ADR-URD-020）

T1: 宣言の欠落・書式違い・欠番・重複、確定した段の文書と上位の段の欠落、IMPLEMENTED_STAGES の段の名前と確定、
    読めないファイル、単位の集合（CLOSED_UNITS と --unit）の書式・実在・重複と、LLD・UT の確定
T2: 参照先（ID・見出しのアンカー・ファイル）の実在（LLD の「ファイル」のパスは、製品のコードがそろった後
    〈LLD が IMPLEMENTED_STAGES に入った後〉だけ。単位の集合にある単位は、その単位の分だけ先に。
    製品のコードが名乗る LLD のモジュールの実在は LLD の確定後）
T3: 被覆（下位の段が確定済みのときだけ）
T4: 追跡マトリクス（SRS・ST・HLD）と宣言の照合、HLD 2.2.4 の FR の表と第 3 章の宣言の照合、
    SRS の検証の表と品質特性の表の照合、IT の対応表と ST の印の照合
T5: 製品のコード・テストのコードと文書の双方向（製品のコードは、名乗ったモジュールの「ファイル」の欄に無いことは
    LLD の確定後、ほかは LLD が IMPLEMENTED_STAGES に入った後だけ。テストのコードはそのレベルのコードがそろった後だけ。
    単位の集合にある単位は、その単位の「ファイル」の対象外・名乗りの欠けと、UT の自動のケースのテストのコードの欠けが
    先に効く。どのモジュールも名乗らない製品のファイルと、どのケースも名乗らないテストのファイルは段のまま。ADR-OPS-017）
"""
import argparse
import io
import os
import re
import subprocess
import sys
import tokenize
import unicodedata
from collections import Counter, defaultdict
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent

# 確定した段。設計の文書の段はゲートの判定が Go / 条件付きGo なら、テスト文書の段はヘッダーのステータスを
# 「確定」にしたときに足す（docs/03_development.md §4、ADR-OPS-005）。
# T3 と LLD の名乗りの誤りの検査は下位の段の名前で効くので、最上位の URD は入れない。
CONFIRMED_STAGES = frozenset({'SRS', 'HLD', 'LLD', 'UT'})

# コードがそろった段（LLD は製品のコード、UT・IT・ST はそのレベルの自動のケースのテストのコード）。
# 製品のコードと LLD の照合（名乗りの誤りを除く。それは LLD の確定から効く）と、テストのコードとテスト文書の照合は、
# この段だけで効く。
# CONFIRMED_STAGES の部分集合に限る（ADR-OPS-005・ADR-OPS-011）。
IMPLEMENTED_STAGES = frozenset()

# 閉じた単位（LLD の ID）。製造（COD）で単位を閉じる変更で足し、その単位の T2・T5 を段より先に常に効かせる。
# 外すのは、再審査の No-Go で LLD か UT を CONFIRMED_STAGES から外すとき（空にする）と、取りまとめのときだけ
# （docs/03_development.md §4・6.2・7.4、ADR-OPS-017）。重複を T1 で見るので tuple にする
CLOSED_UNITS = ('LLD-common', 'LLD-preprocess_boundaries', 'LLD-fetch_tiles', 'LLD-run_pipeline', 'LLD-resolve_config',
                'LLD-analyze_terrain_common', 'LLD-analyze_terrain_convert', 'LLD-analyze_terrain_record',
                'LLD-analyze_terrain_target', 'LLD-analyze_terrain_window', 'LLD-analyze_terrain_grid',
                'LLD-analyze_terrain_image', 'LLD-analyze_terrain_scan', 'LLD-analyze_terrain_csv',
                'LLD-analyze_terrain_zone', 'LLD-analyze_terrain_stage', 'LLD-analyze_terrain_launch',
                'LLD-cmp5_common', 'LLD-merge_peaks', 'LLD-merge_zones', 'LLD-check_cols',
                'LLD-match_summits')

# 単体テスト仕様書（50_UT.md）にカバレッジ項目の表を必ず置くモジュール（LLD の ID。ADR-OPS-013）。
# ここにあるモジュールの節は、正しい表がちょうど 1 つ無ければ止める。ほかの節は、表を置いたときだけ照らす
UT_COVERAGE_TRIAL = ('LLD-common', 'LLD-preprocess_boundaries', 'LLD-fetch_tiles', 'LLD-run_pipeline',
                     'LLD-resolve_config', 'LLD-analyze_terrain_launch', 'LLD-analyze_terrain_target',
                     'LLD-analyze_terrain_window', 'LLD-analyze_terrain_grid', 'LLD-analyze_terrain_image',
                     'LLD-analyze_terrain_scan', 'LLD-analyze_terrain_csv', 'LLD-analyze_terrain_zone',
                     'LLD-analyze_terrain_record', 'LLD-analyze_terrain_convert', 'LLD-analyze_terrain_stage',
                     'LLD-analyze_terrain_common', 'LLD-cmp5_common', 'LLD-merge_peaks', 'LLD-merge_zones',
                     'LLD-check_cols', 'LLD-match_summits', 'LLD-generate_viewer', 'LLD-index_calc',
                     'LLD-index_screen', 'LLD-build_public_site')

# 欠番と、削除の根拠の ADR
RETIRED_IDS = {
    'UR-006': 'docs/decisions/ADR-URD-022-split-ur-006-into-geojson-and-two-viewers.md',
    'UR-009': 'docs/decisions/ADR-URD-020-requirement-traceability-and-consistency.md',
    'FR-010': 'docs/decisions/ADR-SRS-028-nationwide-batch-matching-fr010-removal.md',
}

# 構造上の例外。Finding.key → 根拠の ADR。ADR が git に無い項目は例外にならない。
EXEMPTIONS = {
    # ブラウザを動かす試験の道具（LLD 2.6）は、どのテストケースにも属さない
    'T5:tests/public/browser.js': 'docs/decisions/ADR-OPS-011-separate-lld-confirmation-from-code-checks.md',
}

URD = 'docs/10_URD.md'
SRS = 'docs/20_SRS.md'
HLD = 'docs/30_HLD.md'
LLD = 'docs/40_LLD.md'
CASE_DOCS = {'UT': 'docs/50_UT.md', 'IT': 'docs/60_IT.md', 'ST': 'docs/70_ST.md'}
# 段の名前と文書の対応。CONFIRMED_STAGES の段はここにある名前に限る。パスの正本は上の定数
STAGE_DOCS = {'SRS': SRS, 'HLD': HLD, 'LLD': LLD, **CASE_DOCS}
# 各段の上位の段。テスト方針書（docs/02_test_policy.md §1）の V 字の対応で、各段の検査はこの段の文書を読む
# （UT の T3 は LLD のモジュール、LLD の T3 は HLD の節、HLD・ST の T3 は SRS の FR/NFR）
STAGE_PARENT = {'HLD': 'SRS', 'LLD': 'HLD', 'UT': 'LLD', 'IT': 'HLD', 'ST': 'SRS'}
# EXEMPTIONS で外せない指摘。外すと以降の検査が黙って止まるため
UNEXEMPTABLE = ('T1:stage:', 'T1:doc:', 'T1:unit:')

NO_PARENT = 'なし（横断の設計）'
ALL_COMPONENTS = '全体'
MANUAL_MARK = '（手動）'
PRODUCT_DIRS = ('src/', 'scripts/', 'public/')
# テストのコードは製品のテスト（HLD §2.6.4 DEC18）。tests/tools/ の道具のテストと、tests/ 直下の試作は数えない
TEST_DIRS = ('tests/src/', 'tests/scripts/', 'tests/public/')
CODE_SUFFIXES = ('.c', '.h', '.cpp', '.hpp', '.py', '.sh', '.html', '.js')

HEADING_RE = re.compile(r'^(#{1,6})\s+(.*?)\s*#*\s*$')
HTML_ANCHOR_RE = re.compile(r'<a\s+(?:id|name)=["\']?([^"\'\s>]+)')
LINK_RE = re.compile(r'\[([^\]]*)\]\(([^)\s#]*)(?:#([^)\s]+))?\)')
INLINE_CODE_RE = re.compile(r'`[^`\n]+`')
ID_LABEL_RE = re.compile(r'^(?:UR|FR|NFR)-\d+$')
SECTION_LABEL_RE = re.compile(r'^(?:SRS §(\d+(?:\.\d+)*)|(\d+(?:\.\d+)*))$')
SECTION_NUMBER_RE = re.compile(r'^(\d+(?:\.\d+)*)\.?(?:\s|$)')
UR_ID_RE = re.compile(r'^UR-\d+$')
REQ_ID_RE = re.compile(r'^(?:FR|NFR)-\d+$')
FR_ID_RE = re.compile(r'^FR-\d+$')
SRS_SECTION_LABEL_RE = re.compile(r'^SRS §\d+(?:\.\d+)*$')
HLD_SECTION_LABEL_RE = re.compile(r'^\d+\.\d+(?:\.\d+)*$')


class Finding(NamedTuple):
    key: str   # 例外の照合とテストに使う。'<検査>:<対象>'
    text: str  # 表示する文


def finding(check, subject, where, message):
    return Finding(f'{check}:{subject}', f'{where}: {check} {message}')


class Repo:
    """git 管理下のファイルだけを見る（CI と手元で結果をそろえるため）"""

    def __init__(self, root, files):
        self.root = Path(root)
        self.files = {os.path.normpath(f) for f in files}
        self.unreadable = {}
        self.dirs = set()
        for f in self.files:
            parent = Path(f).parent
            while str(parent) != '.':
                self.dirs.add(str(parent))
                parent = parent.parent

    def has(self, rel):
        return os.path.normpath(rel) in self.files

    def exists(self, rel):
        rel = os.path.normpath(rel)
        return rel in self.files or rel in self.dirs

    def read(self, rel):
        """読めないファイルは空として扱い、unreadable に残す（run_checks が T1 にする）"""
        try:
            return (self.root / rel).read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError) as e:
            self.unreadable.setdefault(os.path.normpath(rel), type(e).__name__)
            return ''

    def md_files(self):
        return sorted(f for f in self.files if f.endswith('.md'))


FENCE_RE = re.compile(r'^\s*(`{3,}|~{3,})(.*)$')


def iter_lines(text):
    """コードブロックの外の行を (行番号, 行) で返す。

    フェンスは ``` と ~~~。閉じるには、開いたのと同じ文字で、同じ長さ以上で、説明の無い行が要る
    （4 個のフェンスの中に 3 個のフェンスの例を書ける）。
    """
    fence = None
    for no, line in enumerate(text.split('\n'), 1):
        m = FENCE_RE.match(line)
        if fence is None:
            if m and not (m.group(1)[0] == '`' and '`' in m.group(2)):
                fence = m.group(1)
                continue
            yield no, line
        elif m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2).strip():
            fence = None


def github_slug(text):
    """GitHub が見出しに付けるアンカーと同じ文字列を作る"""
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('`', '').strip().lower()
    kept = ''.join(
        c for c in text
        if c in ' -' or unicodedata.category(c)[0] in 'LMN' or unicodedata.category(c) == 'Pc'
    )
    return kept.replace(' ', '-')


def anchors_of(text):
    """アンカー → 見出しの節番号（番号の無い見出しと HTML のアンカーは None）"""
    found, seen = {}, Counter()
    for _, line in iter_lines(text):
        m = HEADING_RE.match(line)
        if m:
            base = github_slug(m.group(2))
            n = seen[base]
            seen[base] += 1
            number = SECTION_NUMBER_RE.match(m.group(2))
            found[base if n == 0 else f'{base}-{n}'] = number.group(1) if number else None
        for a in HTML_ANCHOR_RE.findall(line):
            found.setdefault(a, None)
    return found

def label_mismatch(label, anchor, numbers):
    """リンク文字列が ID（UR/FR/NFR）か節番号なら、アンカーがその要素を指すかを見る。

    節番号は点を残したまま、リンク先の見出しの番号と比べる（3.1.1 と 3.11 はアンカーの頭がどちらも 311- になる）。
    点の無い番号が番号の無い見出しを指すときは見ない（「FR-005〜[007]」のような ID の略記のため）。
    """
    if ID_LABEL_RE.match(label):
        prefix = label.lower()
        return not (anchor == prefix or anchor.startswith(prefix + '-'))
    m = SECTION_LABEL_RE.match(label)
    if m:
        number, heading = m.group(1) or m.group(2), numbers.get(anchor)
        if heading is None and m.group(2) and '.' not in number:
            return False
        return heading != number
    return False


def decl_ids(value, label_re, doc=None):
    """宣言や表のセルの値から、コード表記の外にある、アンカー付きの完全なリンクのリンク文字列を取り出す。

    doc を渡すと、リンク先の書き方が doc か ./doc の字面そのものでなければ数えない（許す形だけを列挙する。
    URL・別のディレクトリ・クエリ・エスケープ・文字参照・大文字小文字違いなどは、正規化せずにすべて数えない）。
    """
    ids = set()
    for m in LINK_RE.finditer(INLINE_CODE_RE.sub('', value)):
        label, target, anchor = m.group(1), m.group(2), m.group(3)
        if not anchor or not label_re.match(label):
            continue
        if doc is None or target in (doc, './' + doc):
            ids.add(label)
    return ids


def check_links(repo):
    out, cache = [], {}
    for path in repo.md_files():
        for no, line in iter_lines(repo.read(path)):
            for m in LINK_RE.finditer(INLINE_CODE_RE.sub('', line)):
                label, target, anchor = m.group(1), m.group(2), m.group(3)
                if target.startswith(('http://', 'https://', 'mailto:')):
                    continue
                where = f'{path}:{no}'
                dest = path
                if target:
                    dest = os.path.normpath(os.path.join(os.path.dirname(path), unquote(target)))
                if not repo.exists(dest):
                    out.append(finding('T2', f'{path}->{target}', where,
                                       f'リンク先のファイルがありません: {target}'))
                    continue
                if anchor and dest.endswith('.md'):
                    if dest not in cache:
                        cache[dest] = anchors_of(repo.read(dest))
                    if unquote(anchor) not in cache[dest]:
                        out.append(finding('T2', f'{path}->{target}#{anchor}', where,
                                           f'リンク先の見出し・アンカーがありません: {target}#{anchor}'))
                    elif label_mismatch(label, unquote(anchor), cache[dest]):
                        out.append(finding('T2', f'{path}->{target}#{anchor}:label', where,
                                           f'リンク文字列 {label} とリンク先 #{anchor} が違う要素を指しています'))
    return out



UR_ANCHOR_RE = re.compile(r'<a\s+id="ur-(\d+)"')
SRS_REQ_RE = re.compile(r'^#{3,4}\s+((?:FR|NFR)-\d+)')
DECL_RE = re.compile(r'^- \*\*([^*]+)\*\*:\s*(.*)$')
COMPONENT_ROW_RE = re.compile(r'^\|\s*(CMP\d+)\s*\|')
ID_NUM_RE = re.compile(r'^(UR|FR|NFR)-(\d+)$')
SRS_MATRIX_HEAD_RE = re.compile(r'^## \d+\. 要求追跡マトリクス')
SRS_VERIFY_HEAD_RE = re.compile(r'^## \d+\. 検証\s*$')
# 検証方法の言葉と、並べる順（docs/00_GLOSSARY.md「要求の検証」、ADR-SRS-070）
VERIFY_METHODS = ('試験', '分析', '検査', '実演')
ST_LINK_TARGETS = (os.path.basename(CASE_DOCS['ST']), './' + os.path.basename(CASE_DOCS['ST']))
ST_CASE_REQ_RE = re.compile(r'^\|\s*`ST-((?:FR|NFR)-\d+)-')
SEPARATOR_CELL_RE = re.compile(r'^:?-+:?$')
SRS_NFR_HEAD_RE = re.compile(r'^## \d+\. 非機能要件\s*$')
# 25010:2023 の製品品質モデルの 9 特性（ADR-SRS-071）
QUALITY_CHARACTERISTICS = (
    'Functional suitability', 'Performance efficiency', 'Compatibility', 'Interaction capability',
    'Reliability', 'Security', 'Maintainability', 'Flexibility', 'Safety',
)
QUALITY_NAME_RE = re.compile(r'（([A-Za-z ]+)）')
QUALITY_HEAD = ['特性', '対応する副特性と NFR', 'NFR を持たない理由']
NO_VALUE = '—'


def section_decls(text, start_re):
    """start_re に合う見出しごとに、次の見出しまでの宣言（太字ラベルの箇条書き）を集める"""
    out, cur = [], None
    for no, line in iter_lines(text):
        if HEADING_RE.match(line):
            m = start_re.match(line)
            cur = {'key': m.group(1), 'line': no, 'decl': {}} if m else None
            if cur:
                out.append(cur)
            continue
        d = DECL_RE.match(line)
        if cur is not None and d:
            cur['decl'].setdefault(d.group(1), (no, d.group(2).strip()))
    return out


def table_rows(text, heading_re):
    """heading_re に合う見出しの節にある表の行を (行番号, セルの list) で返す"""
    rows, inside = [], False
    for no, line in iter_lines(text):
        if HEADING_RE.match(line):
            if inside:
                break
            inside = bool(heading_re.match(line))
            continue
        if inside and line.startswith('|'):
            body = line.strip()[1:]
            if body.endswith('|'):
                body = body[:-1]
            rows.append((no, [c.strip() for c in body.split('|')]))
    return rows


def ur_anchors(repo):
    """URD のコードブロックの外にある UR のアンカーを (行番号, 番号) で返す"""
    return [(no, n) for no, line in iter_lines(repo.read(URD)) for n in UR_ANCHOR_RE.findall(line)]


def load_requirements(repo):
    urs = {f'UR-{n}' for _, n in ur_anchors(repo)}
    srs_text = repo.read(SRS)
    reqs = section_decls(srs_text, SRS_REQ_RE)
    comps = set()
    for _, line in iter_lines(srs_text):
        m = COMPONENT_ROW_RE.match(line)
        if m:
            comps.add(m.group(1))
    return urs, reqs, comps


def check_duplicates(repo, reqs):
    """URD の UR のアンカーと SRS の FR/NFR の見出しの重複。重なると後ろの宣言だけが残り、片方が黙って消える"""
    out = []
    seen_urs = set()
    for no, n in ur_anchors(repo):
        if n in seen_urs:
            out.append(finding('T1', f'UR-{n}:重複', f'{URD}:{no}', f'UR-{n} のアンカーが重複しています'))
        seen_urs.add(n)
    seen = set()
    for r in reqs:
        if r['key'] in seen:
            out.append(finding('T1', f'{r["key"]}:重複', f'{SRS}:{r["line"]}', f'{r["key"]} の見出しが重複しています'))
        seen.add(r['key'])
    return out


def check_numbering(ids, retired, repo):
    out, nums = [], defaultdict(set)
    for i in ids:
        m = ID_NUM_RE.match(i)
        if m:
            nums[m.group(1)].add(int(m.group(2)))
    for prefix, present in sorted(nums.items()):
        for n in range(1, max(present) + 1):
            rid = f'{prefix}-{n:03d}'
            if n not in present and rid not in retired:
                out.append(finding('T1', rid, 'tools/lint_trace.py',
                                   f'{rid} が欠番ですが、欠番の一覧（RETIRED_IDS）にありません'))
    for rid, adr in sorted(retired.items()):
        if rid in ids:
            out.append(finding('T1', f'{rid}:retired', 'tools/lint_trace.py',
                               f'{rid} は欠番の一覧にありますが、文書に残っています'))
        if not repo.has(adr):
            out.append(finding('T2', f'{rid}->{adr}', 'tools/lint_trace.py',
                               f'{rid} の根拠の ADR がありません: {adr}'))
    return out


def check_srs(urs, reqs, confirmed):
    out, declared = [], {}
    for r in reqs:
        rid = r['key']
        if '対応 UR' not in r['decl']:
            out.append(finding('T1', rid, f'{SRS}:{r["line"]}', f'{rid} に「対応 UR」の宣言がありません'))
            continue
        no, value = r['decl']['対応 UR']
        parents = decl_ids(value, UR_ID_RE, '10_URD.md')
        if not parents:
            out.append(finding('T1', rid, f'{SRS}:{no}', f'{rid} の「対応 UR」に UR へのリンクがありません'))
        for p in sorted(parents - urs):
            out.append(finding('T2', f'{rid}->{p}', f'{SRS}:{no}', f'{rid} の対応 UR {p} は URD にありません'))
        declared[rid] = parents & urs
    if 'SRS' in confirmed:
        covered = set().union(*declared.values())
        for u in sorted(urs - covered):
            out.append(finding('T3', f'SRS:{u}', URD, f'{u} を対応 UR に持つ FR/NFR がありません'))
    return out, declared


def check_srs_matrix(repo, urs, declared):
    rows = table_rows(repo.read(SRS), SRS_MATRIX_HEAD_RE)
    if not rows:
        return [finding('T4', 'SRS-matrix:table', SRS, '要求追跡マトリクスの表がありません')]
    out = []
    head_no, head = rows[0]
    cols = []
    for cell in head[2:]:
        cols.append(next(iter(decl_ids(cell, UR_ID_RE)), None))
    col_set = {c for c in cols if c}
    if col_set != urs:
        out.append(finding('T4', 'SRS-matrix:columns', f'{SRS}:{head_no}',
                           f'列の UR が URD と違います（足りない {sorted(urs - col_set)}、'
                           f'余分 {sorted(col_set - urs)}）'))
    seen = set()
    for no, cells in rows[1:]:
        ids = decl_ids(cells[0], REQ_ID_RE) if cells else set()
        if not ids:
            continue
        rid = next(iter(ids))
        seen.add(rid)
        marks = {cols[j] for j, c in enumerate(cells[2:]) if j < len(cols) and cols[j] and '✅' in c}
        if rid not in declared:
            out.append(finding('T4', f'SRS-matrix:{rid}', f'{SRS}:{no}', f'{rid} の行がありますが、宣言がありません'))
        elif marks != declared[rid]:
            out.append(finding('T4', f'SRS-matrix:{rid}', f'{SRS}:{no}',
                               f'{rid} の行 {sorted(marks)} が対応 UR の宣言 {sorted(declared[rid])} と違います'))
    for rid in sorted(set(declared) - seen):
        out.append(finding('T4', f'SRS-matrix:{rid}', SRS, f'要求追跡マトリクスに {rid} の行がありません'))
    return out


def st_case_sections(repo):
    """ST で、FR/NFR ごとに、そのテストケースの行を持つ見出しのアンカーを集める"""
    found, seen, cur = defaultdict(set), Counter(), None
    st = CASE_DOCS['ST']
    if not repo.has(st):
        return found
    for _, line in iter_lines(repo.read(st)):
        m = HEADING_RE.match(line)
        if m:
            base = github_slug(m.group(2))
            cur = base if seen[base] == 0 else f'{base}-{seen[base]}'
            seen[base] += 1
            continue
        c = ST_CASE_REQ_RE.match(line)
        if c and cur:
            found[c.group(1)].add(cur)
    return found


def method_ok(method):
    """検証方法が、決めた言葉をこの順に重複なく「・」で並べたものか"""
    parts = method.split('・')
    if not all(p in VERIFY_METHODS for p in parts):
        return False
    return len(set(parts)) == len(parts) and parts == sorted(parts, key=VERIFY_METHODS.index)


def check_srs_verification(repo, req_ids):
    """SRS の検証の表が FR/NFR を 1 行ずつ持ち、検証方法と検証先が決まりどおりかを見る（ADR-SRS-070）"""
    rows = table_rows(repo.read(SRS), SRS_VERIFY_HEAD_RE)
    if not rows:
        return [finding('T4', 'SRS-verify:table', SRS, '検証の表（SRS の「検証」の節）がありません')]
    sections = st_case_sections(repo)
    out, seen = [], set()
    for no, cells in rows[1:]:
        where = f'{SRS}:{no}'
        if all(SEPARATOR_CELL_RE.match(c) for c in cells):
            continue
        ids = decl_ids(cells[0], REQ_ID_RE) if cells else set()
        links = list(LINK_RE.finditer(INLINE_CODE_RE.sub('', cells[0]))) if cells else []
        if len(cells) != 3 or len(links) != 1 or len(ids) != 1 or links[0].group(2):
            out.append(finding('T4', 'SRS-verify:row', where,
                               '検証の表の行は 3 列で、1 列目に SRS の FR/NFR の見出しへの'
                               'リンクを 1 つだけ置きます'))
            continue
        rid = next(iter(ids))
        key = f'SRS-verify:{rid}'
        if rid in seen:
            out.append(finding('T4', key, where, f'検証の表に {rid} の行が 2 つ以上あります'))
            continue
        seen.add(rid)
        if rid not in req_ids:
            out.append(finding('T4', key, where, f'{rid} の行がありますが、FR/NFR の見出しがありません'))
            continue
        if not method_ok(cells[1]):
            out.append(finding('T4', key, where,
                               f'{rid} の検証方法「{cells[1]}」は、試験・分析・検査・'
                               '実演をこの順に重複なく「・」で並べたものではありません'))
        target_links = list(LINK_RE.finditer(INLINE_CODE_RE.sub('', cells[2])))
        st_links = [m for m in target_links if m.group(2) in ST_LINK_TARGETS and m.group(3)]
        anchors = {unquote(m.group(3)) for m in st_links}
        if not st_links or len(st_links) != len(target_links):
            out.append(finding('T4', key, where,
                               f'{rid} の検証先には、ST の節へのリンク（アンカー付き）を置き、'
                               'それ以外のリンクは置きません'))
        elif not anchors <= sections.get(rid, set()):
            out.append(finding('T4', key, where,
                               f'{rid} の検証先が、{rid} のテストケースを'
                               '持つ ST の節を指していません'))
    for rid in sorted(req_ids - seen):
        out.append(finding('T4', f'SRS-verify:{rid}', SRS, f'検証の表に {rid} の行がありません'))
    return out


def check_srs_quality(repo, req_ids):
    """SRS §5 の品質特性の表が 9 特性を 1 行ずつ持ち、どの NFR も対応づけるかを見る（ADR-SRS-071）"""
    rows = table_rows(repo.read(SRS), SRS_NFR_HEAD_RE)
    if not rows:
        return [finding('T4', 'SRS-quality:table', SRS, '非機能要件の節に品質特性の表がありません')]
    out, seen, mapped = [], set(), set()
    if rows[0][1] != QUALITY_HEAD:
        out.append(finding('T4', 'SRS-quality:head', f'{SRS}:{rows[0][0]}',
                           '品質特性の表の頭は「特性 | 対応する副特性と NFR | NFR を持たない理由」にします'))
    for no, cells in rows[1:]:
        where = f'{SRS}:{no}'
        if all(SEPARATOR_CELL_RE.match(c) for c in cells):
            continue
        names = QUALITY_NAME_RE.findall(cells[0]) if cells else []
        name = names[0] if len(names) == 1 else None
        if len(cells) != 3 or name not in QUALITY_CHARACTERISTICS:
            out.append(finding('T4', 'SRS-quality:row', where,
                               '品質特性の表の行は 3 列で、1 列目に 25010:2023 の'
                               '特性の英語名を括弧で書きます'))
            continue
        key = f'SRS-quality:{name}'
        if name in seen:
            out.append(finding('T4', key, where, f'品質特性の表に {name} の行が 2 つ以上あります'))
            continue
        seen.add(name)
        links = [x for x in LINK_RE.finditer(INLINE_CODE_RE.sub('', cells[1]))
                 if REQ_ID_RE.match(x.group(1)) and x.group(1).startswith('NFR-')]
        valid = [x for x in links if not x.group(2) and x.group(3)]
        if len(re.findall(r'NFR-\d+', cells[1])) != len(valid):
            out.append(finding('T4', key, where,
                               f'{name} の行の NFR は、SRS の見出しへのリンク'
                               '（ファイル名なし）で書きます'))
        nfrs = {x.group(1) for x in valid}
        for i in sorted(nfrs - req_ids):
            out.append(finding('T4', key, where, f'{name} の行の {i} は SRS にありません'))
        mapped |= nfrs
        if nfrs and cells[2] != NO_VALUE:
            out.append(finding('T4', key, where,
                               f'{name} の行は NFR を持つので、理由の列は「—」にします'))
        if not nfrs and (cells[1] != NO_VALUE or cells[2] in ('', NO_VALUE)):
            out.append(finding('T4', key, where,
                               f'{name} の行は NFR を持たないので、2 列目を「—」にし、'
                               '理由を書きます'))
    for name in QUALITY_CHARACTERISTICS:
        if name not in seen:
            out.append(finding('T4', f'SRS-quality:{name}', SRS, f'品質特性の表に {name} の行がありません'))
    for i in sorted(r for r in req_ids if r.startswith('NFR-') and r not in mapped):
        out.append(finding('T4', f'SRS-quality:{i}', SRS, f'{i} が品質特性の表のどの行にもありません'))
    return out


def apply_exemptions(findings, exemptions, repo):
    out = [f for f in findings if not (f.key in exemptions and repo.has(exemptions[f.key]))]
    for key, adr in sorted(exemptions.items()):
        if not repo.has(adr):
            out.append(finding('T2', f'exemption->{adr}', 'tools/lint_trace.py',
                               f'{key} の根拠の ADR がありません: {adr}'))
    return out



CASE_ROW_RE = re.compile(r'^\|\s*`((?:UT|IT|ST)-[^`]+)`([^|]*)\|')
CASE_HEAD_RE = re.compile(r'^#{2,6}\s+((?:UT|IT|ST)-[A-Za-z0-9_０-９-]+)(.*)$')
BARE_CASE_ROW_RE = re.compile(r'^\|\s*((?:UT|IT|ST)-[A-Za-z0-9_０-９-]+)')
CASE_FORMAT = {
    'UT': re.compile(r'^UT-([A-Za-z0-9_]+)-(?:00[1-9]|0[1-9][0-9]|[1-9][0-9]{2})$'),
    'IT': re.compile(r'^IT-(CMP[1-8]-(?:INT|EXT)[1-9][0-9]*)-(?:0[1-9]|[1-9][0-9])$'),
    'ST': re.compile(r'^ST-((?:FR|NFR|UR)-[0-9]{3})-(?:0[1-9]|[1-9][0-9])$'),
}
ST_COVERAGE_HEAD_RE = re.compile(r'^## \d+\. URカバレッジ表')
CASE_REF_RE = re.compile(r'`(ST-(?:FR|NFR|UR)-\d{3}-)(\d{2}|\*)`(?:〜`(\d{2})`)?')
# HLD 3.1.5〜3.8.5 の結合のつなぎ目の表（ADR-HLD-001）。表の 1 列目のコード表記の ID だけを数える
HLD_SEAM_HEAD_RE = re.compile(r'^#### 3\.[1-8]\.5 ')
SEAM_ROW_RE = re.compile(r'^\|\s*`(CMP[1-8]-(?:INT|EXT)[1-9]\d*)`\s*\|')
# 60_IT.md の、ST から移したケースの対応表と、ST の行の印（ADR-IT-001）
IT_MOVED_HEAD_RE = re.compile(r'^## \d+\. ST から移したケースの対応表')
MOVED_MARK = 'UT/IT で実施'
MOVED_TO_UT = 'UT（`50_UT.md` で作る）'
MOVED_SOURCE_RE = re.compile(r'`(ST-[A-Za-z0-9_-]+)`')
MOVED_DEST_RE = re.compile(r'`(?:UT|IT)-[A-Za-z0-9_-]+`(?:・`(?:UT|IT)-[A-Za-z0-9_-]+`)*')
MOVED_DEST_ID_RE = re.compile(r'`((?:UT|IT)-[A-Za-z0-9_-]+)`')
# ST と IT の本文に書いた IT のケース ID（範囲の略記の番号だけのものは数えない）
IT_REF_RE = re.compile(r'`(IT-CMP[1-8]-(?:INT|EXT)[1-9]\d*-\d{2})`')


def hld_seams(text):
    """HLD の結合のつなぎ目の小節（3.1.5〜3.8.5）の表の 1 列目にある ID。小節の中の下位の見出し（#####）の下も数える"""
    seams, inside = set(), False
    for _, line in iter_lines(text):
        h = HEADING_RE.match(line)
        if h:
            if len(h.group(1)) <= 4:
                inside = bool(HLD_SEAM_HEAD_RE.match(line))
            continue
        m = SEAM_ROW_RE.match(line) if inside else None
        if m:
            seams.add(m.group(1))
    return seams


SEAM_CELL_RE = re.compile(r'CMP[1-8]-(?:INT|EXT)\d')


def check_hld_seam_tables(text, has_it):
    """つなぎ目の表の形の崩れで hld_seams がつなぎ目を数え落とす経路を止める（ADR-HLD-001）。

    3.1.5〜3.8.5 の表で 1 列目につなぎ目の ID を含むのに形が違う行、それらの小節の外の表の 1 列目に
    つなぎ目の ID だけを書いた行、IT の文書があるのにつなぎ目が 1 つも読めないことを T1 にする。
    """
    out, inside, found = [], False, False
    for no, line in iter_lines(text):
        h = HEADING_RE.match(line)
        if h:
            if len(h.group(1)) <= 4:
                inside = bool(HLD_SEAM_HEAD_RE.match(line))
            continue
        if not line.startswith('|'):
            continue
        first = line.strip()[1:].split('|')[0].strip()
        m = SEAM_ROW_RE.match(line)
        where = f'{HLD}:{no}'
        if inside:
            if m:
                found = True
            elif SEAM_CELL_RE.search(first):
                out.append(finding('T1', f'HLD-seam-row:{first}', where,
                                   f'結合のつなぎ目の表の 1 列目 {first} が、'
                                   'コード表記のつなぎ目の ID 1 つではありません'))
        elif m:
            out.append(finding('T1', f'HLD-seam-outside:{m.group(1)}', where,
                               f'つなぎ目の ID {m.group(1)} の行が、'
                               '3.1.5〜3.8.5 の「結合のつなぎ目」の小節の外にあります'))
    if has_it and not found:
        out.append(finding('T1', 'HLD-seam:none', HLD,
                           '結合のつなぎ目の表が読めません'
                           '（3.1.5〜3.8.5 の表の 1 列目に、つなぎ目の ID が 1 つもありません）'))
    return out


def moved_marked(note):
    """ST の行の ID の直後の全角の括弧の中に、「。」で区切った項目として「UT/IT で実施」があるか

    括弧の中の入れ子の括弧（`（境界値（N=4）。UT/IT で実施）`）は項目の一部として読み、その中の「。」では区切らない
    """
    body = note.lstrip()
    if not body.startswith('（'):
        return False
    items, cur, depth = [], '', 0
    for ch in body[1:]:
        if ch == '（':
            depth += 1
        elif ch == '）':
            if depth == 0:
                items.append(cur)
                return MOVED_MARK in items
            depth -= 1
        elif ch == '。' and depth == 0:
            items.append(cur)
            cur = ''
            continue
        cur += ch
    return False


def load_cases(repo):
    cases, out = {}, []
    for level, path in CASE_DOCS.items():
        if not repo.has(path):
            continue
        for no, line in iter_lines(repo.read(path)):
            m = CASE_ROW_RE.match(line) or CASE_HEAD_RE.match(line)
            if not m:
                bare = BARE_CASE_ROW_RE.match(line)
                if bare and bare.group(1).startswith(level + '-'):
                    out.append(finding('T1', f'{bare.group(1)}:コード表記', f'{path}:{no}',
                                       f'テストケース ID {bare.group(1)} をコード表記（バッククォート）'
                                       'で書いていません'))
                continue
            if not m.group(1).startswith(level + '-'):
                continue
            cid = m.group(1)
            if cid in cases:
                out.append(finding('T1', f'{cid}:重複', f'{path}:{no}', f'テストケース ID {cid} が重複しています'))
                continue
            cases[cid] = {'level': level, 'path': path, 'line': no, 'note': m.group(2),
                          'manual': m.group(2).lstrip().startswith(MANUAL_MARK)}
    return cases, out


def check_cases(cases, req_ids, urs, modules, seams, confirmed):
    out, st_parents, ut_modules, it_seams = [], set(), set(), set()
    for cid, c in sorted(cases.items()):
        where = f'{c["path"]}:{c["line"]}'
        m = CASE_FORMAT[c['level']].match(cid)
        if not m:
            out.append(finding('T1', cid, where,
                               f'テストケース ID {cid} の書式が規則（02_test_policy.md §6）と違います'))
            continue
        if c['level'] == 'ST':
            st_parents.add(m.group(1))
            if m.group(1) not in req_ids | urs:
                out.append(finding('T2', cid, where, f'{cid} の対象 {m.group(1)} は URD・SRS にありません'))
        elif c['level'] == 'UT':
            ut_modules.add(f'LLD-{m.group(1)}')
            if modules is not None and f'LLD-{m.group(1)}' not in modules:
                out.append(finding('T2', cid, where, f'{cid} の対象 LLD-{m.group(1)} は LLD にありません'))
        elif c['level'] == 'IT':
            it_seams.add(m.group(1))
            if seams is not None and m.group(1) not in seams:
                out.append(finding('T2', cid, where,
                                   f'{cid} の対象 {m.group(1)} は HLD 第 3 章の結合のつなぎ目にありません'))
    if 'ST' in confirmed:
        for rid in sorted(req_ids - st_parents):
            out.append(finding('T3', f'ST:{rid}', CASE_DOCS['ST'], f'{rid} の ST がありません'))
    if 'UT' in confirmed and modules is not None:
        for mid in sorted(set(modules) - ut_modules):
            out.append(finding('T3', f'UT:{mid}', CASE_DOCS['UT'], f'{mid} の UT がありません'))
    if 'IT' in confirmed and seams is not None:
        for s in sorted(seams - it_seams):
            out.append(finding('T3', f'IT:{s}', CASE_DOCS['IT'], f'{s} の IT がありません'))
    return out


def unresolved_case_refs(cell, cases):
    """`ST-FR-001-02`・`ST-FR-006-*`・`ST-NFR-001-02`〜`05` の形の参照のうち、実在するケースに解決しないもの"""
    out = []
    for prefix, start, end in CASE_REF_RE.findall(cell):
        if start == '*':
            if not any(c.startswith(prefix) for c in cases):
                out.append(prefix + '*')
            continue
        numbers = [start] if not end else [f'{n:02d}' for n in range(int(start), int(end) + 1)]
        out += [prefix + n for n in numbers if prefix + n not in cases]
    return out


def check_st_matrix(repo, urs, declared, cases):
    path = CASE_DOCS['ST']
    if not repo.has(path):
        return []
    inverse = defaultdict(set)
    for rid, parents in declared.items():
        for u in parents:
            inverse[u].add(rid)
    out, seen = [], set()
    for no, cells in table_rows(repo.read(path), ST_COVERAGE_HEAD_RE):
        ur_ids = decl_ids(cells[0], UR_ID_RE) if cells else set()
        if not ur_ids or len(cells) < 3:
            continue
        u = next(iter(ur_ids))
        seen.add(u)
        got = decl_ids(cells[2], REQ_ID_RE)
        if got != inverse[u]:
            out.append(finding('T4', f'ST-coverage:{u}', f'{path}:{no}',
                               f'{u} の行 {sorted(got)} が SRS の対応 UR の宣言 {sorted(inverse[u])} と違います'))
        for prefix, start, end in CASE_REF_RE.findall(cells[3] if len(cells) > 3 else ''):
            if end and start != '*' and int(end) < int(start):
                out.append(finding('T1', f'ST-coverage:{u}:{prefix}{start}〜{end}', f'{path}:{no}',
                                   f'{u} の行の範囲 {prefix}{start}〜{end} が逆順です'))
        for ref in unresolved_case_refs(cells[3] if len(cells) > 3 else '', cases):
            out.append(finding('T2', f'ST-coverage:{u}->{ref}', f'{path}:{no}',
                               f'{u} の行のテストケース {ref} は ST にありません'))
    for u in sorted(urs - seen):
        out.append(finding('T4', f'ST-coverage:{u}', path, f'URカバレッジ表に {u} の行がありません'))
    return out


def check_it_moved(repo, cases):
    """60_IT.md の対応表と、ST で「UT/IT で実施」の印を付けたケースを照合する（ADR-IT-001）"""
    path = CASE_DOCS['IT']
    if not repo.has(path):
        return []
    marked = {cid for cid, c in cases.items() if c['level'] == 'ST' and moved_marked(c['note'])}
    out, seen, dests = [], set(), {}
    for no, cells in table_rows(repo.read(path), IT_MOVED_HEAD_RE):
        where = f'{path}:{no}'
        if not cells or cells[0] == 'ST のケース' or all(c and not c.strip('-: ') for c in cells):
            continue
        src = MOVED_SOURCE_RE.fullmatch(cells[0])
        if not src:
            out.append(finding('T1', f'IT-moved:{cells[0]}', where,
                               f'対応表の 1 列目 {cells[0] or "（空）"} が、'
                               'コード表記の ST のケース ID 1 つではありません'))
            continue
        sid = src.group(1)
        if sid in seen:
            out.append(finding('T1', f'IT-moved:{sid}:重複', where, f'対応表に {sid} の行が重複しています'))
            continue
        seen.add(sid)
        if sid not in cases or cases[sid]['level'] != 'ST':
            out.append(finding('T2', f'IT-moved:{sid}', where, f'対応表の {sid} は ST にありません'))
            continue
        dest = cells[1] if len(cells) > 1 else ''
        dests[sid] = set(MOVED_DEST_ID_RE.findall(dest))
        if dest == MOVED_TO_UT:
            continue
        if not MOVED_DEST_RE.fullmatch(dest):
            out.append(finding('T1', f'IT-moved:{sid}', where,
                               f'{sid} の移した先が、コード表記の UT・IT のケース ID を「・」で並べたものでも'
                               f'「{MOVED_TO_UT}」でもありません'))
            continue
        for t in MOVED_DEST_ID_RE.findall(dest):
            if t not in cases:
                out.append(finding('T2', f'IT-moved:{sid}->{t}', where, f'{sid} の移した先 {t} は UT・IT にありません'))
    for sid in sorted(marked - seen):
        out.append(finding('T4', f'IT-moved:{sid}', path,
                           f'{sid} は ST で「{MOVED_MARK}」としているのに、対応表に行がありません'))
    for sid in sorted({s for s in seen if s in cases and cases[s]['level'] == 'ST'} - marked):
        out.append(finding('T4', f'IT-moved:{sid}', f'{cases[sid]["path"]}:{cases[sid]["line"]}',
                           f'{sid} は対応表にあるのに、ST の ID の直後の括弧に「{MOVED_MARK}」がありません'))
    return out + check_it_refs(repo, cases, dests)


def check_it_refs(repo, cases, dests):
    """ST と IT の本文に書いた IT のケース ID が IT にあるか、移した ST の行が指す IT が対応表の移した先にあるか

    対応表の行は check_it_moved が見るので数えない。dests は対応表の ST のケース ID から移した先の ID の集合
    """
    out = []
    for level in ('ST', 'IT'):
        path = CASE_DOCS[level]
        if not repo.has(path):
            continue
        in_moved = False
        for no, line in iter_lines(repo.read(path)):
            if HEADING_RE.match(line):
                in_moved = level == 'IT' and bool(IT_MOVED_HEAD_RE.match(line))
                continue
            if in_moved:
                continue
            row = CASE_ROW_RE.match(line)
            sid = row.group(1) if row and level == 'ST' else None
            for t in IT_REF_RE.findall(line):
                if row and t == row.group(1):
                    continue
                where = f'{path}:{no}'
                if t not in cases or cases[t]['level'] != 'IT':
                    out.append(finding('T2', f'IT-ref:{t}', where, f'IT のケース {t} は IT にありません'))
                elif sid in dests and t not in dests[sid]:
                    out.append(finding('T4', f'IT-ref:{sid}->{t}', where,
                                       f'{sid} が参照する {t} は、IT の対応表の {sid} の移した先にありません'))
    return out


HLD_SEC_RE = re.compile(r'^### ([2345]\.\d+) ')
# プログラム構造の章（ADR-HLD-001・ADR-HLD-002）。この章の宣言は T3 に数えない
HLD_PROGRAM_CHAPTER = '3.'
# HLD 末尾の要求追跡マトリクスの列の見出し（コンポーネントの列は 2 列目と最後の列の間。ADR-HLD-005）
HLD_MATRIX_HEAD = ('FR/NFR', 'タイトル', '設計の節')
# HLD 2.2.4 のコンポーネントごとの FR の表（プログラムの割り当て。ADR-HLD-005）
HLD_PROGRAM_TABLE_RE = re.compile(r'^#### 2\.2\.4 ')
HLD_PROGRAM_HEAD = ('コンポーネント ID', 'FR', '処理方式の節')
# リンクを \0 に置き換えたセルが、リンクを「・」で並べただけ（空も可）の形か
LINK_LIST_RE = re.compile('(?:\0(?:・\0)*)?')


def check_hld(repo, req_ids, comps, confirmed):
    if not repo.has(HLD):
        return [], set()
    out, covered, sections = [], set(), set()
    for s in section_decls(repo.read(HLD), HLD_SEC_RE):
        sec, d = s['key'], s['decl']
        where = f'{HLD}:{s["line"]}'
        if sec in sections:
            out.append(finding('T1', f'HLD-{sec}:重複', where, f'節番号 {sec} の見出しが重複しています'))
            continue
        sections.add(sec)
        if '対応 SRS' not in d:
            out.append(finding('T1', f'HLD-{sec}:対応 SRS', where, f'{sec} に「対応 SRS」の宣言がありません'))
        else:
            no, value = d['対応 SRS']
            ids = decl_ids(value, REQ_ID_RE, '20_SRS.md')
            has_section = bool(decl_ids(value, SRS_SECTION_LABEL_RE, '20_SRS.md'))
            if value != NO_PARENT and not ids and not has_section:
                out.append(finding('T1', f'HLD-{sec}:対応 SRS', f'{HLD}:{no}',
                                   f'{sec} の「対応 SRS」に FR/NFR か SRS の節へのリンクがありません'
                                   f'（上位が無い節は「{NO_PARENT}」）'))
            for rid in sorted(ids - req_ids):
                out.append(finding('T2', f'HLD-{sec}->{rid}', f'{HLD}:{no}',
                                   f'{sec} の対応 SRS {rid} は SRS にありません'))
            # 3 章（プログラム構造）の節の「対応 SRS」には FR だけを書く（docs/CLAUDE.md「追跡の宣言」）
            if sec.startswith(HLD_PROGRAM_CHAPTER):
                for rid in sorted(i for i in ids if i.startswith('NFR-')):
                    out.append(finding('T1', f'HLD-{sec}:対応 SRS:{rid}', f'{HLD}:{no}',
                                       f'{sec} の「対応 SRS」に {rid} があります'
                                       '（第 3 章の節の「対応 SRS」には FR だけを書き、NFR は書けません）'))
            # 3 章（プログラム構造）の宣言は、処理方式の節（2・4・5 章）の代わりに数えない
            if not sec.startswith(HLD_PROGRAM_CHAPTER):
                covered |= ids & req_ids
        if '担当コンポーネント' not in d:
            out.append(finding('T1', f'HLD-{sec}:担当コンポーネント', where,
                               f'{sec} に「担当コンポーネント」の宣言がありません'))
        else:
            no, value = d['担当コンポーネント']
            if value != ALL_COMPONENTS:
                names = [v.strip() for v in value.split('・') if v.strip()]
                if not names:
                    out.append(finding('T1', f'HLD-{sec}:担当コンポーネント', f'{HLD}:{no}',
                                       f'{sec} の「担当コンポーネント」が空です'))
                for n in names:
                    if n not in comps:
                        out.append(finding('T2', f'HLD-{sec}->{n}', f'{HLD}:{no}',
                                           f'{sec} の担当コンポーネント {n} は SRS §3.2 にありません'))
    if 'HLD' in confirmed:
        for rid in sorted(req_ids - covered):
            out.append(finding('T3', f'HLD:{rid}', HLD, f'{rid} を対応 SRS に持つ HLD の節がありません'))
    return out, sections


def component_order(name):
    """CMP1〜CMP8 を番号の順に並べるための鍵"""
    return int(name[len('CMP'):])


def section_order(sec):
    """節番号（'4.10' など）を番号の順に並べるための鍵"""
    return tuple(int(x) for x in sec.split('.'))


def is_separator_row(cells):
    return all(SEPARATOR_CELL_RE.match(c) for c in cells)


def link_list(cell, accept):
    """セルがリンクを「・」で並べただけの形（空も可）なら、リンク文字列を書かれた順の list で返す。
    リンクの外に別の文字（コード表記を含む）があるか、accept(リンク文字列, リンク先, アンカー) が偽のリンクが
    あれば None"""
    if not LINK_LIST_RE.fullmatch(LINK_RE.sub('\0', cell)):
        return None
    labels = []
    for m in LINK_RE.finditer(cell):
        if not accept(m.group(1), m.group(2), m.group(3)):
            return None
        labels.append(m.group(1))
    return labels


def internal_section_links(cell):
    """HLD の中の節（リンク先が # で始まるアンカーで、リンク文字列が節番号）へのリンクを「・」で並べただけのセルなら、
    節番号を書かれた順の list で返す。それ以外は None"""
    return link_list(cell, lambda label, target, anchor:
                     target == '' and bool(anchor) and bool(HLD_SECTION_LABEL_RE.match(label)))


def srs_links(cell, label_re):
    """SRS の要求（リンク先が 20_SRS.md か ./20_SRS.md のアンカーで、リンク文字列が label_re に合う）へのリンクを
    「・」で並べただけのセルなら、ID を書かれた順の list で返す。それ以外は None"""
    return link_list(cell, lambda label, target, anchor:
                     target in ('20_SRS.md', './20_SRS.md') and bool(anchor) and bool(label_re.match(label)))


def hld_declared(text, req_ids, comps):
    """第 2・4・5 章の節の宣言から、FR/NFR ごとに担当コンポーネントの和と、節の集合を返す。

    「全体」は SRS §3.2 のすべてのコンポーネントに数える。第 3 章（プログラム構造）の節は数えない（ADR-HLD-005）。
    """
    marks, secs = defaultdict(set), defaultdict(set)
    for s in section_decls(text, HLD_SEC_RE):
        sec, d = s['key'], s['decl']
        if sec.startswith(HLD_PROGRAM_CHAPTER) or '対応 SRS' not in d or '担当コンポーネント' not in d:
            continue
        ids = decl_ids(d['対応 SRS'][1], REQ_ID_RE, '20_SRS.md') & req_ids
        value = d['担当コンポーネント'][1]
        names = set(comps) if value == ALL_COMPONENTS else {v.strip() for v in value.split('・')} & comps
        for rid in ids:
            marks[rid] |= names
            secs[rid].add(sec)
    return marks, secs


def check_hld_matrix(repo, req_ids, comps):
    """HLD 末尾の要求追跡マトリクスを、第 2・4・5 章の節の宣言と照合する（ADR-HLD-005）"""
    if not repo.has(HLD):
        return []
    text = repo.read(HLD)
    rows = table_rows(text, SRS_MATRIX_HEAD_RE)
    if not rows:
        return [finding('T4', 'HLD-matrix:table', HLD, '要求追跡マトリクスの表がありません')]
    head_no, head = rows[0]
    order = sorted(comps, key=component_order)
    cols = head[2:-1]
    if tuple(head[:2] + head[-1:]) != HLD_MATRIX_HEAD or cols != order:
        expected = '｜'.join(HLD_MATRIX_HEAD[:2] + tuple(order) + HLD_MATRIX_HEAD[2:])
        return [finding('T4', 'HLD-matrix:columns', f'{HLD}:{head_no}', f'列の見出しが「{expected}」と違います')]
    marks, secs = hld_declared(text, req_ids, comps)
    out, seen = [], set()
    for no, cells in rows[1:]:
        if is_separator_row(cells):
            continue
        where = f'{HLD}:{no}'
        ids = srs_links(cells[0], REQ_ID_RE)
        if ids is None or len(ids) != 1:
            out.append(finding('T4', 'HLD-matrix:row', where,
                               '要求追跡マトリクスの行の 1 列目は、SRS の FR/NFR へのリンクを 1 つだけにします'))
            continue
        rid = ids[0]
        if rid in seen:
            out.append(finding('T4', f'HLD-matrix:{rid}:duplicate', where,
                               f'要求追跡マトリクスに {rid} の行が 2 つ以上あります'))
            continue
        seen.add(rid)
        if rid not in req_ids:
            out.append(finding('T4', f'HLD-matrix:{rid}', where, f'{rid} の行がありますが、SRS にありません'))
            continue
        if len(cells) != len(head):
            out.append(finding('T4', f'HLD-matrix:{rid}', where, f'{rid} の行の列の数が見出しと違います'))
            continue
        if any(c not in ('', '✅') for c in cells[2:-1]):
            out.append(finding('T4', f'HLD-matrix:{rid}', where, f'{rid} の行のコンポーネントの列は ✅ か空にします'))
            continue
        got = {cols[j] for j, c in enumerate(cells[2:-1]) if c == '✅'}
        if got != marks[rid]:
            out.append(finding('T4', f'HLD-matrix:{rid}', where,
                               f'{rid} の行の ✅ {sorted(got, key=component_order)} が担当コンポーネントの宣言 '
                               f'{sorted(marks[rid], key=component_order)} と違います'))
        got_secs = internal_section_links(cells[-1])
        want_secs = sorted(secs[rid], key=section_order)
        if got_secs != want_secs:
            out.append(finding('T4', f'HLD-matrix:{rid}:sections', where,
                               f'{rid} の行の設計の節 {got_secs} が対応 SRS の宣言の節を番号の順に並べたもの '
                               f'{want_secs} と違うか、HLD の中の節へのリンク以外があります'))
    for rid in sorted(req_ids - seen):
        out.append(finding('T4', f'HLD-matrix:{rid}', HLD, f'要求追跡マトリクスに {rid} の行がありません'))
    return out


def check_hld_program_table(repo, req_ids, comps):
    """HLD 2.2.4 の FR の表を、第 3 章の節の宣言と照合する（ADR-HLD-005）。

    FR の列は第 3 章の節の「対応 SRS」の FR と、処理方式の節の列は、その FR を「対応 SRS」に持つ第 2・4・5 章の節と
    一致させる。表は、第 3 章に FR を宣言する節があるときだけ求める。
    """
    if not repo.has(HLD):
        return []
    text = repo.read(HLD)
    program = defaultdict(set)
    for s in section_decls(text, HLD_SEC_RE):
        d = s['decl']
        if not s['key'].startswith(HLD_PROGRAM_CHAPTER) or '対応 SRS' not in d or '担当コンポーネント' not in d:
            continue
        ids = {i for i in decl_ids(d['対応 SRS'][1], REQ_ID_RE, '20_SRS.md') & req_ids if i.startswith('FR-')}
        if not ids:
            continue
        for name in (v.strip() for v in d['担当コンポーネント'][1].split('・')):
            if name in comps:
                program[name] |= ids
    rows = table_rows(text, HLD_PROGRAM_TABLE_RE)
    if not rows:
        return [finding('T4', 'HLD-program:table', HLD, '2.2.4 の FR の表がありません')] if program else []
    head_no, head = rows[0]
    if tuple(head) != HLD_PROGRAM_HEAD:
        return [finding('T4', 'HLD-program:columns', f'{HLD}:{head_no}',
                        f'2.2.4 の FR の表の列の見出しが「{"｜".join(HLD_PROGRAM_HEAD)}」と違います')]
    _, secs = hld_declared(text, req_ids, comps)
    out, seen = [], set()
    for no, cells in rows[1:]:
        if is_separator_row(cells):
            continue
        comp, where = cells[0], f'{HLD}:{no}'
        if comp not in comps:
            out.append(finding('T4', 'HLD-program:row', where,
                               f'2.2.4 の FR の表の 1 列目「{comp}」は SRS §3.2 のコンポーネント ID ではありません'))
            continue
        if comp in seen:
            out.append(finding('T4', f'HLD-program:{comp}:duplicate', where,
                               f'2.2.4 の FR の表に {comp} の行が 2 つ以上あります'))
            continue
        seen.add(comp)
        if len(cells) != 3:
            out.append(finding('T4', f'HLD-program:{comp}', where, f'2.2.4 の {comp} の行が 3 列ではありません'))
            continue
        want = program.get(comp, set())
        fr_list = srs_links(cells[1], FR_ID_RE)
        got = set(fr_list or [])
        if fr_list is None or len(fr_list) != len(got) or got != want:
            out.append(finding('T4', f'HLD-program:{comp}', where,
                               f'2.2.4 の {comp} の行の FR {sorted(got)} が第 3 章の宣言 {sorted(want)} と違うか、'
                               'SRS の FR へのリンクを「・」で重複なく並べたものでありません'))
        want_secs = set().union(*(secs[r] for r in got)) if got else set()
        sec_list = internal_section_links(cells[2])
        got_secs = set(sec_list or [])
        if sec_list is None or len(sec_list) != len(got_secs) or got_secs != want_secs:
            out.append(finding('T4', f'HLD-program:{comp}:sections', where,
                               f'2.2.4 の {comp} の行の処理方式の節 {sorted(got_secs, key=section_order)} が、'
                               f'その FR を対応 SRS に持つ節 {sorted(want_secs, key=section_order)} と違うか、'
                               'HLD の中の節へのリンクを「・」で重複なく並べたものでありません'))
    for comp in sorted(set(program) - seen, key=component_order):
        out.append(finding('T4', f'HLD-program:{comp}', HLD, f'2.2.4 の FR の表に {comp} の行がありません'))
    return out


LLD_ID_RE = re.compile(r'^LLD-[A-Za-z0-9_]+$')
ANY_HEADING_RE = re.compile(r'^#{1,6}\s+(.+?)\s*$')
CODE_SPAN_RE = re.compile(r'`([^`]+)`')
TRACE_ID = r'(?:LLD|UT|IT|ST)-[A-Za-z0-9_０-９-]+'
# コメントの trace: だけを拾う。Python と C/C++ は行末のコメントも、bash・JavaScript・HTML の script 要素は
# 行頭の # か // の行だけ（comment_texts）。
# 1 つのコメントに複数の ID を「,」で並べられる。文字列リテラルの中の trace: は拾わない
TRACE_RE = re.compile(rf'^\s*(?://+|#+|/?\*+)\s*trace:\s*({TRACE_ID}(?:\s*,\s*{TRACE_ID})*)', re.M)
MODULE_LABELS = {'ID', '対応 HLD', 'ファイル'}


def check_lld(repo, hld_sections, confirmed, implemented, units=frozenset()):
    if not repo.has(LLD):
        return [], None
    out, modules = [], {}
    for s in section_decls(repo.read(LLD), ANY_HEADING_RE):
        d = s['decl']
        if not MODULE_LABELS & set(d):
            continue
        if 'ID' not in d:
            out.append(finding('T1', f'LLD:{s["line"]}:ID', f'{LLD}:{s["line"]}',
                               'モジュールの節に「ID」の宣言がありません'))
            continue
        no, mid = d['ID']
        where = f'{LLD}:{no}'
        if not LLD_ID_RE.match(mid):
            out.append(finding('T1', f'LLD:{no}:ID', where,
                               f'LLD の ID「{mid}」の書式が LLD-<モジュール名> と違います'))
            continue
        if mid in modules:
            out.append(finding('T1', f'{mid}:重複', where, f'LLD の ID {mid} が重複しています'))
            continue
        secs, files = set(), set()
        if '対応 HLD' not in d:
            out.append(finding('T1', f'{mid}:対応 HLD', where, f'{mid} に「対応 HLD」の宣言がありません'))
        else:
            hno, value = d['対応 HLD']
            secs = {'.'.join(label.split('.')[:2])
                    for label in decl_ids(value, HLD_SECTION_LABEL_RE, '30_HLD.md')}
            if not secs:
                out.append(finding('T1', f'{mid}:対応 HLD', f'{LLD}:{hno}',
                                   f'{mid} の「対応 HLD」に HLD の節へのリンクがありません'))
            for sec in sorted(secs - hld_sections):
                out.append(finding('T2', f'{mid}->{sec}', f'{LLD}:{hno}',
                                   f'{mid} の対応 HLD {sec} は HLD にありません'))
        if 'ファイル' not in d:
            out.append(finding('T1', f'{mid}:ファイル', where, f'{mid} に「ファイル」の宣言がありません'))
        else:
            fno, value = d['ファイル']
            files = set(CODE_SPAN_RE.findall(value))
            if not files:
                out.append(finding('T1', f'{mid}:ファイル', f'{LLD}:{fno}',
                                   f'{mid} の「ファイル」にコード表記のパスがありません'))
            # パスの実在は、製品のコードがそろった後（LLD が IMPLEMENTED_STAGES に入った後）から見る。
            # それまではコードが HLD の名前にそろっていない（ADR-LLD-001、ADR-OPS-011）。
            # 単位の集合にある単位は、その単位の分だけ先に見る（ADR-OPS-017）
            for f in sorted(files) if 'LLD' in implemented or mid in units else ():
                if not repo.has(f):
                    out.append(finding('T2', f'{mid}->{f}', f'{LLD}:{fno}',
                                       f'{mid} のファイル {f} は git にありません'))
        modules[mid] = {'files': files, 'hld': secs, 'where': where}
    if 'LLD' in confirmed:
        covered = set().union(*(m['hld'] for m in modules.values()))
        for sec in sorted(x for x in hld_sections if x.startswith(('3.', '4.', '5.')) and x not in covered):
            out.append(finding('T3', f'LLD:{sec}', LLD, f'HLD {sec} を対応 HLD に持つ LLD のモジュールがありません'))
    ut_out, ut_info = check_lld_ut_candidates(repo.read(LLD))
    out += ut_out
    for mid, m in modules.items():
        u = ut_info.get(mid, {})
        m.update(ut_number=u.get('number'), ut_rows=u.get('rows'), ut_refs=u.get('refs', []))
    return out, modules


UT_CANDIDATE_HEAD_RE = re.compile(r'^\d+(?:\.\d+)*\s+UT 候補$')
UT_CELL_RE = re.compile(r'^`(UT-[^`]*)`(.*)$')


def check_lld_ut_candidates(text):
    """LLD の UT 候補の表の UT のケース ID を見る（ADR-LLD-001 の追記、#349）。

    UT 候補の小節（見出しが「<節番号> UT 候補」で、それより深い見出しの下を含む）の表は、ヘッダーの
    1 列目が ID で、2 行目が区切りの行で、データの行の 1 列目がコード表記の ID 1 つ（とその後の（手動））で
    あること、ID の書式、LLD の中の重なり、ID のモジュール名とその節の LLD の ID を見る。箇条の中に字下げした
    表も読み、ヘッダーの 1 列目が ID でない字下げした表は準備の表として、1 列目の UT の ID だけを止める。
    小節の外の表は、どの行でも 1 列目に UT の ID があれば止める（見出しの書き方がずれて、検査が黙って外れない
    ため）。並び順と欠番は見ない。

    2 つ目の戻り値は、宣言を読んだモジュールごとの {'number': モジュールの見出しの頭の節の番号,
    'rows': UT 候補の小節の表で 1 列目が UT の ID の最初の行（ほかの指摘の有無によらない）,
    'refs': UT 候補の小節の表でない行の、50_UT.md へのアンカー付きのリンクの (行, アンカー)}。
    check_ut_moved が単体テスト仕様書との突き合わせに使う。
    """
    out, seen, info = [], set(), {}
    module = module_level = ut_level = head_level = head_text = None
    decl_seen, table, prev_no, header_no = False, None, None, None

    def no_second_row():
        # ヘッダーの行の後に 2 行目が無いまま表が切れた
        return finding('T1', f'LLD-UT:{header_no}:表', f'{LLD}:{header_no}',
                       'LLD の UT 候補の小節の表に 2 行目（区切りの行）がありません')

    pairs = list(iter_lines(text))
    for (no, line), visible in zip(pairs, strip_html_comments(pairs), strict=True):
        if prev_no is not None and no != prev_no + 1:
            if table == 'sep':
                out.append(no_second_row())
            table = None  # iter_lines がコードブロックを飛ばした。表はそこで切れる
        prev_no = no
        h = HEADING_RE.match(line)
        if h:
            if table == 'sep':
                out.append(no_second_row())
            n = len(h.group(1))
            head_level, head_text, decl_seen, table = n, h.group(2), False, None
            if module_level is not None and n <= module_level:
                module = module_level = None
            if ut_level is not None and n > ut_level:
                continue
            ut_level = None
            if UT_CANDIDATE_HEAD_RE.match(h.group(2)):
                ut_level = n
            continue
        row = line.lstrip()  # 箇条の中の字下げした表も読む
        if not row.startswith('|'):
            if table == 'sep':
                out.append(no_second_row())
            table = None
            d = DECL_RE.match(line)
            if d and d.group(1) == 'ID' and head_level is not None and not decl_seen:
                module, module_level, decl_seen = d.group(2).strip(), head_level, True
                number = SECTION_NUMBER_RE.match(head_text)
                info.setdefault(module, {'number': number.group(1) if number else None, 'rows': None, 'refs': []})
            elif ut_level is not None and module is not None:
                shown = INLINE_CODE_RE.sub('', visible)
                for m in LINK_RE.finditer(shown):
                    if m.start() > 0 and shown[m.start() - 1] in '!\\':
                        continue  # 画像の記法とエスケープした [ は、表示されるリンクでない
                    dest = os.path.normpath(os.path.join(os.path.dirname(LLD), unquote(m.group(2))))
                    if m.group(2) and m.group(3) and dest == CASE_DOCS['UT']:
                        info[module]['refs'].append((no, unquote(m.group(3))))
            continue
        first = row[1:].split('|')[0].strip()
        where = f'{LLD}:{no}'
        cell = UT_CELL_RE.match(first)
        bare = BARE_CASE_ROW_RE.match(row)
        has_ut = bool(cell or (bare and bare.group(1).startswith('UT-')))
        if ut_level is None:
            # 小節の外は、表のどの行（ヘッダー・区切りを含む）でも 1 列目の UT の ID を止める
            cid = cell.group(1) if cell else (bare.group(1) if bare and bare.group(1).startswith('UT-') else None)
            if cid:
                out.append(finding('T1', f'LLD-UT:{cid}:小節の外', where,
                                   f'UT のケース ID {cid} の行が、LLD の UT 候補の小節の外にあります'))
            continue
        if table is None:
            if first == 'ID':
                table, header_no = 'sep', no
            elif row != line:
                table = 'prep'  # 箇条の中に字下げした準備の表（`| 名 | 値 |` など）
                if has_ut:
                    out.append(finding('T1', f'LLD-UT:{no}:表', where,
                                       'LLD の UT 候補の小節の準備の表（ヘッダーの 1 列目が ID でない字下げした表）の'
                                       ' 1 列目に UT のケース ID があります'))
            else:
                out.append(finding('T1', f'LLD-UT:{no}:表', where,
                                   'LLD の UT 候補の小節の表のヘッダーの 1 列目が ID ではありません'))
                table = 'skip'
            continue
        if table == 'skip':
            continue
        if table == 'prep':
            if has_ut:
                out.append(finding('T1', f'LLD-UT:{no}:表', where,
                                   'LLD の UT 候補の小節の準備の表（ヘッダーの 1 列目が ID でない字下げした表）の'
                                   ' 1 列目に UT のケース ID があります'))
            continue
        if table == 'sep':
            table = 'data'
            if all(SEPARATOR_CELL_RE.match(c.strip()) for c in row.strip().strip('|').split('|')):
                continue
            out.append(finding('T1', f'LLD-UT:{no}:表', where,
                               'LLD の UT 候補の小節の表の 2 行目が区切りの行ではありません'))
            # 区切りが無い表の 2 行目はデータの行として読む
        if cell and module is not None and info[module]['rows'] is None:
            info[module]['rows'] = no
        if not (cell and cell.group(2) in ('', MANUAL_MARK)):
            if not cell and bare and bare.group(1).startswith('UT-'):
                cid = bare.group(1)
                out.append(finding('T1', f'LLD-UT:{cid}:コード表記', where,
                                   f'LLD の UT 候補の ID {cid} をコード表記（バッククォート）で書いていません'))
            else:
                out.append(finding('T1', f'LLD-UT:{no}:1列目', where,
                                   f'LLD の UT 候補の表の 1 列目 {first} が、'
                                   'コード表記の UT のケース ID 1 つではありません'))
            continue
        cid = cell.group(1)
        if cid in seen:
            out.append(finding('T1', f'LLD-UT:{cid}:重複', where, f'LLD の UT 候補の ID {cid} が重複しています'))
            continue
        seen.add(cid)
        m = CASE_FORMAT['UT'].match(cid)
        if not m:
            out.append(finding('T1', f'LLD-UT:{cid}', where,
                               f'LLD の UT 候補の ID {cid} の書式が規則（02_test_policy.md §6）と違います'))
        elif module is None:
            out.append(finding('T2', f'LLD-UT:{cid}->なし', where,
                               f'LLD の UT 候補の ID {cid} の小節が、モジュールの節の外にあります'))
        elif f'LLD-{m.group(1)}' != module:
            out.append(finding('T2', f'LLD-UT:{cid}->{module}', where,
                               f'LLD の UT 候補の ID {cid} のモジュール名がその節の {module} と違います'))
    if table == 'sep':
        out.append(no_second_row())
    return out, info


# 区切り線（3 つ以上の同じ - か * か _ と空白だけの行。CommonMark の thematic break）
THEMATIC_BREAK = r' {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$'
# 段落を切る行の頭: 見出し、表の行、箇条、区切り線、引用（>）、HTML のコメントで始まるブロック（行頭の <!--）
BLOCK_START_RE = re.compile(r'^(?:\s*(?:#{1,6}(?:\s|$)|\||(?:[-*+]|\d+[.)])(?:\s|$))'
                            r'|' + THEMATIC_BREAK + r'| {0,3}>| {0,3}<!--)')
ONE_LINE_BLOCK_RE = re.compile(r'^(?:\s*(?:#{1,6}(?:\s|$)|\|)|' + THEMATIC_BREAK + r')')
ESCAPABLE = set('!"#$%&\'()*+,-./:;<=>?@[\\]^_`{|}~')
TABLE_DELIMITER_RE = re.compile(r'^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$')


def _table_rows(pairs):
    """GFM の表の行（頭の | を省いた表を含む）の番号の集合を返す。

    区切りの行（| を含み、- と : と | と空白だけの行）と、その直前の見出しの行と、区切りの行に続く行を、
    空行・行番号の飛び・見出しの行までを表の行とする。
    """
    rows = set()
    for k in range(1, len(pairs)):
        no, line = pairs[k]
        head_no, head = pairs[k - 1]
        if '|' not in line or not TABLE_DELIMITER_RE.match(line) or no != head_no + 1 or '|' not in head:
            continue
        rows.update((k - 1, k))
        j = k + 1
        while (j < len(pairs) and pairs[j][1].strip() and pairs[j][0] == pairs[j - 1][0] + 1
               and not HEADING_RE.match(pairs[j][1])):
            rows.add(j)
            j += 1
    return rows


def _paragraphs(pairs):
    """(行番号, 行) の並びを、コード表記が閉じうる範囲（段落）ごとの番号の並びに分ける。

    段落は、空行、iter_lines が飛ばしたコードブロック（行番号の飛び）で切れ、見出し・表の行・箇条の頭・
    区切り線・引用（>）・行頭の <!--（HTML のブロック）の行の前でも切れる。見出しと表の行（頭の | を省いた
    GFM の表の行を含む）と区切り線は、それだけで 1 つの段落にする（CommonMark と GFM の表で、コード表記は
    これらの境目を越えない）。
    """
    table = _table_rows(pairs)
    block, prev = [], None
    for k, (no, line) in enumerate(pairs):
        if (not line.strip() or (prev is not None and no != prev + 1) or BLOCK_START_RE.match(line)
                or k in table):
            if block:
                yield block
            block = []
        if line.strip():
            block.append(k)
            if ONE_LINE_BLOCK_RE.match(line) or k in table:
                yield block
                block = []
        prev = no
    if block:
        yield block


def strip_html_comments(pairs):
    """各行から、HTML のコメント（<!-- … -->。行と段落をまたぐものを含む）とコード表記を除いた文字列を返す。

    pairs は iter_lines の (行番号, 行) の並びで、戻り値は同じ長さの文字列の並び。コード表記は、同じ長さの
    バッククォートの並びで閉じるところまで（段落の中なら行をまたぐ）で、閉じなければバッククォートは字のまま
    （CommonMark）。コード表記の中の <!-- はコメントでなく、コード表記の中のリンクも表示されるリンクでないので、
    どちらも除く。\\ で逃がした字（バッククォートを含む）は字のまま残す。
    """
    out = [''] * len(pairs)
    in_comment = False
    for block in _paragraphs(pairs):
        s = '\n'.join(pairs[k][1] for k in block)
        kept, i = [], 0
        while i < len(s):
            if in_comment:
                j = s.find('-->', i)
                if j < 0:
                    kept.append('\n' * s.count('\n', i))
                    i = len(s)
                    break
                kept.append('\n' * s.count('\n', i, j))
                i, in_comment = j + 3, False
                continue
            c = s[i]
            if c == '\\' and i + 1 < len(s) and s[i + 1] in ESCAPABLE:
                kept.append(s[i:i + 2])
                i += 2
            elif c == '`':
                n = len(s) - len(s[i:].lstrip('`')) - i
                close = re.compile(r'(?<!`)' + '`' * n + r'(?!`)').search(s, i + n)
                if close:  # コード表記: 中身ごと除き、行の切れ目だけ残す
                    kept.append('\n' * s.count('\n', i, close.end()))
                    i = close.end()
                else:  # 閉じないバッククォートの並びは字のまま
                    kept.append(s[i:i + n])
                    i += n
            elif s.startswith('<!--', i):
                i, in_comment = i + 4, True
            else:
                kept.append(c)
                i += 1
        for k, text in zip(block, ''.join(kept).split('\n'), strict=True):
            out[k] = text
    return out

def ut_case_sections(ut_text):
    """50_UT.md の UT のケース ID → そのケースの表の上にある、いちばん近い番号付きの見出しの番号"""
    found, number = {}, None
    for _, line in iter_lines(ut_text or ''):
        h = HEADING_RE.match(line)
        if h:
            m = SECTION_NUMBER_RE.match(h.group(2))
            if m:
                number = m.group(1)
            continue
        c = CASE_ROW_RE.match(line)
        if c and c.group(1).startswith('UT-'):
            found.setdefault(c.group(1), number)
    return found


def check_ut_moved(modules, cases, ut_text):
    """LLD の UT 候補と単体テスト仕様書（50_UT.md）の突き合わせ（ADR-LLD-001 の追記、#244）。

    1. 50_UT.md にケースがあるモジュールは、LLD の UT 候補の小節に表の行を持たない（T1）
    2. LLD の UT 候補の小節が 50_UT.md を指しているなら、50_UT.md にそのモジュールのケースがある（T2）
    3. 50_UT.md にケースがあるモジュールは、LLD の UT 候補の小節から 50_UT.md の同じ番号の節を指している（T1）
    4. 3 の参照があるとき、そのモジュールのケースが 50_UT.md の同じ番号の節（とその下の見出し）の下にある（T2）

    参照は、UT 候補の小節の表でない行（コード表記・HTML のコメント・画像の記法・エスケープした [ を
    除く）の、LLD から解いて 50_UT.md になり、アンカーの見出しの頭の節の番号がそのモジュールの節の
    番号と同じリンク。番号の違う節へのリンクとアンカーの無いリンクは数えない。ケースの無いモジュールは
    止めない（UT を確定にした後は T3 が止める）。
    """
    numbers = anchors_of(ut_text) if ut_text is not None else {}
    sections = ut_case_sections(ut_text)
    with_cases, placed = set(), set()
    for cid, c in cases.items():
        m = CASE_FORMAT['UT'].match(cid) if c['level'] == 'UT' else None
        if m and f'LLD-{m.group(1)}' in modules:
            mid = f'LLD-{m.group(1)}'
            with_cases.add(mid)
            sec, num = sections.get(cid), modules[mid]['ut_number']
            if sec is not None and num is not None and (sec == num or sec.startswith(num + '.')):
                placed.add(mid)
    out = []
    for mid in sorted(modules):
        mod = modules[mid]
        refs = [no for no, anchor in mod['ut_refs']
                if mod['ut_number'] is not None and numbers.get(anchor) == mod['ut_number']]
        if mid in with_cases and mod['ut_rows'] is not None:
            out.append(finding('T1', f'UT-move:{mid}:二重', f'{LLD}:{mod["ut_rows"]}',
                               f'{mid} のケースは 50_UT.md にあるのに、LLD の UT 候補の小節にも表の行があります'))
        if refs and mid not in with_cases:
            out.append(finding('T2', f'UT-move:{mid}->50_UT', f'{LLD}:{refs[0]}',
                               f'{mid} の UT 候補の小節は 50_UT.md を指しているのに、'
                               '50_UT.md にそのモジュールのケースがありません'))
        if mid in with_cases and not refs:
            out.append(finding('T1', f'UT-move:{mid}:参照', mod['where'],
                               f'{mid} のケースが 50_UT.md にあるのに、LLD の UT 候補の小節から'
                               ' 50_UT.md の同じ番号の節を指していません'))
        if mid in with_cases and refs and mid not in placed:
            out.append(finding('T2', f'UT-move:{mid}:置き場', f'{LLD}:{refs[0]}',
                               f'{mid} のケースが、50_UT.md の同じ番号の節（{mod["ut_number"]}）の下にありません'))
    return out


COV_HEAD = ['ID', 'LLD の関数', '覆う対象', '技法', 'ケース']
COV_HEAD_NAMES = frozenset(COV_HEAD[1:4])
COV_ID_RE = re.compile(r'^`CI-([A-Za-z0-9_]+)-(\d{3})`$')
COV_REASON_RE = re.compile(r'^なし（.+）$')
COV_ITEM_RE = re.compile(r'^(\d{3})(?: の (\([a-z]+\)(?:・\([a-z]+\))*))?$')
COV_MARKER_RE = re.compile(r'\([a-z]+\)')
COV_MARKER_RANGE_RE = re.compile(r'\([a-z]+\)\s*〜\s*\([a-z]+\)')
COV_FUNCS_RE = re.compile(r'^`[^`]+`(?:・`[^`]+`)*$')
CELL_SPLIT_RE = re.compile(r'(?<!\\)\|')


def split_cells(line):
    """表の行をセルに分ける（逃がした \\| は区切りにしない）"""
    body = line.strip()
    if body.startswith('|'):
        body = body[1:]
    if body.endswith('|') and not body.endswith('\\|'):
        body = body[:-1]
    return [c.strip() for c in CELL_SPLIT_RE.split(body)]


def numbered_lines(text, number):
    """番号 number の見出しの節（下位の番号の見出しと番号の無い見出しを含む）を (行番号, 行, 今の番号) で返す"""
    out, current = [], None
    for no, line in iter_lines(text or ''):
        h = HEADING_RE.match(line)
        # 節の番号を持つのはレベル 4 までの見出し。レベル 5 以下の「3.9 と同じ決まり」などは群の名前
        if h and len(h.group(1)) <= 4:
            m = SECTION_NUMBER_RE.match(h.group(2))
            if m:
                current = m.group(1)
        if current is not None and (current == number or current.startswith(number + '.')):
            out.append((no, line, current))
    return out


def tables_of(lines):
    """(行番号, 行) の並びから表を (最初の行番号, ヘッダーのセル, データの行の list[(行番号, セル)],
    2 行目がヘッダーと同じ列の数の区切りの行か) で返す"""
    tables, block = [], []
    for no, line in list(lines) + [(None, '')]:
        if line.startswith('|'):
            block.append((no, line))
            continue
        if block:
            rows = [(n, split_cells(x)) for n, x in block]
            body = [r for r in rows[1:] if not is_separator_row(r[1])]
            sep_ok = len(rows) > 1 and is_separator_row(rows[1][1]) and len(rows[1][1]) == len(rows[0][1])
            tables.append((rows[0][0], rows[0][1], body, sep_ok))
            block = []
    return tables


def lld_functions_and_symbols(lld_text, number):
    """LLD のモジュールの節 number の、N.M.3 の関数の見出しの関数の名前と、N.M.4 の下の 1 列目が「記号」の表の記号。

    関数の見出しは LLD 1.2 のとおり、レベル 5 の見出し。ただし、群の見出しで分けたモジュール（N.M.3 にレベル 6 の
    見出しがあるモジュール）では、レベル 5 の見出しは群の見出しで名前に入れず、レベル 6 の見出しを関数の見出しに
    する。見出しは括弧の外の「・」で分け、各部分の括弧の前を名前にする（空の名前と 2 度目の名前は除く）。
    HTML のコメントの中の行と、N.M.3 の後の番号の無いレベル 4 以下の見出しより後は読まない。
    """
    rows = numbered_lines(lld_text, number)
    visible = strip_html_comments([(no, line) for no, line, _ in rows])
    heads, sub4, in3 = [], [], False
    for (no, line, current), seen in zip(rows, visible, strict=True):
        h = HEADING_RE.match(line) if seen.lstrip().startswith('#') else None
        if h and len(h.group(1)) <= 4:
            in3 = current == f'{number}.3' and bool(SECTION_NUMBER_RE.match(h.group(2)))
        elif h and len(h.group(1)) in (5, 6) and in3:
            heads.append((len(h.group(1)), h.group(2)))
        elif not h and current == f'{number}.4':
            sub4.append((no, line))
    func_level = 6 if any(level == 6 for level, _ in heads) else 5
    funcs = []
    for level, text in heads:
        if level != func_level:
            continue
        for part in re.split(r'・(?![^（]*）)', text):
            name = part.split('（')[0].strip().strip('`').strip()
            if name and name not in funcs:
                funcs.append(name)
    symbols = [cells[0] for _, head, body, _ in tables_of(sub4) if head and head[0] == '記号'
               for _, cells in body if cells and cells[0]]
    return funcs, symbols


def coverage_table(lines, mid):
    """節の表からカバレッジ項目の表を選ぶ。(表, 誤りの行番号) を返し、表の形の誤りなら表は None"""
    tables = tables_of((no, line) for no, line, _ in lines)
    cands = [t for t in tables
             if t[1] == COV_HEAD
             or (t[1] and t[1][0] == 'ID' and COV_HEAD_NAMES & set(t[1]))
             or (t[2] and t[2][0][1] and t[2][0][1][0].startswith('`CI-'))]
    bad = [t for t in cands if t[1] != COV_HEAD or not t[2] or not t[3]]
    if bad or len(cands) > 1:
        return None, (bad or cands)[0][0]
    if not cands:
        return None, (lines[0][0] if mid in UT_COVERAGE_TRIAL and lines else None)
    return cands[0], None


def check_ut_coverage(modules, cases, lld_text, ut_text):
    """50_UT.md のカバレッジ項目の表の参照の整合（ADR-OPS-013）。

    表と LLD の関数の見出し・メッセージの表の記号、表と UT のケースと入力の目印の間の参照の整合だけを見る。
    「覆う対象」の文と入力の中身が合っているかは見ない。表を置いていない節は、UT_COVERAGE_TRIAL に無ければ見ない。
    """
    if lld_text is None or ut_text is None:
        return []
    out, ut_doc = [], CASE_DOCS['UT']
    for mid in sorted(modules):
        number = modules[mid].get('ut_number')
        if number is None:
            continue
        mod = mid[len('LLD-'):]
        lines = numbered_lines(ut_text, number)
        where = f'{ut_doc}:{lines[0][0]}' if lines else ut_doc
        table, bad_at = coverage_table(lines, mid)
        if table is None:
            if bad_at is not None or mid in UT_COVERAGE_TRIAL:
                out.append(finding('T1', f'UT-cov:{mid}:表', f'{ut_doc}:{bad_at}' if bad_at else where,
                                   f'{mid} の節に、ヘッダーが「{"・".join(COV_HEAD)}」で行が 1 つ以上ある'
                                   'カバレッジ項目の表を 1 つだけ置きます'))
            continue
        steps = {}
        for _, line, _ in lines:
            c = CASE_ROW_RE.match(line)
            if c and c.group(1).startswith(f'UT-{mod}-'):
                cells = split_cells(line)
                # 前提条件と手順の列（入力の目印はどちらかに書く）。範囲（(a)〜(e)）の端は入力を書いたことにしない
                steps[c.group(1)] = COV_MARKER_RANGE_RE.sub('', ' '.join(cells[2:4]))
        funcs, symbols = lld_functions_and_symbols(lld_text, number)
        seen, dup, used_cases, used_funcs, covered = set(), set(), set(), set(), []
        for no, cells in table[2]:
            at = f'{ut_doc}:{no}'
            rid = (cells[0] if cells else '').strip('`')
            if len(cells) != 5:
                out.append(finding('T1', f'UT-cov:{mid}:列:{rid}', at, f'{rid} の行の列の数が 5 でありません'))
            cells = (cells + [''] * 5)[:5]
            m = COV_ID_RE.match(cells[0])
            if not m or m.group(1) != mod:
                out.append(finding('T1', f'UT-cov:{mid}:ID:{rid}', at,
                                   f'カバレッジ項目の ID「{rid}」の書式が CI-{mod}-<3 桁> と違います'))
            elif rid in seen and rid not in dup:
                dup.add(rid)
                out.append(finding('T1', f'UT-cov:{mid}:ID重複:{rid}', at,
                                   f'カバレッジ項目の ID {rid} が重複しています'))
            seen.add(rid)
            if not COV_FUNCS_RE.match(cells[1]):
                out.append(finding('T1', f'UT-cov:{mid}:関数欄:{rid}', at,
                                   f'{rid} の「LLD の関数」は、コード表記の関数名を・で並べた形にします'))
            for name in CODE_SPAN_RE.findall(cells[1]):
                used_funcs.add(name)
                if name not in funcs:
                    out.append(finding('T2', f'UT-cov:{mid}:関数:{name}', at,
                                       f'{rid} の関数 {name} は、LLD {number} の関数の細部の見出しにありません'))
            covered.append(cells[2])
            if COV_REASON_RE.match(cells[4]):
                continue
            items = [COV_ITEM_RE.match(x.strip()) for x in cells[4].split('、')] if cells[4] else []
            if not items or not all(items):
                out.append(finding('T1', f'UT-cov:{mid}:書式:{rid}', at,
                                   f'{rid} の「ケース」は、3 桁の連番（入力の目印は「の (a)・(b)」の形）を'
                                   '読点で並べるか、「なし（理由）」にします'))
                continue
            for item in items:
                cid = f'UT-{mod}-{item.group(1)}'
                if cid not in steps:
                    out.append(finding('T2', f'UT-cov:{mid}:参照:{rid}:{item.group(1)}', at,
                                       f'{rid} のケース {item.group(1)} は 50_UT.md の {number} にありません'))
                    continue
                used_cases.add(cid)
                for mark in COV_MARKER_RE.findall(item.group(2) or ''):
                    if mark not in steps[cid]:
                        out.append(finding('T2', f'UT-cov:{mid}:目印:{cid}:{mark}', at,
                                           f'{rid} の入力の目印 {mark} が {cid} の前提条件と手順にありません'))
        for cid in sorted(set(steps) - used_cases):
            out.append(finding('T2', f'UT-cov:{mid}:ケース:{cid}', where,
                               f'{cid} がカバレッジ項目の表のどの行にも入っていません'))
        for name in funcs:
            if name not in used_funcs:
                out.append(finding('T2', f'UT-cov:{mid}:関数なし:{name}', where,
                                   f'LLD {number} の関数 {name} がカバレッジ項目の表のどの行にもありません'))
        text = '\n'.join(covered)
        for sym in symbols:
            if not re.search(rf'(?<![A-Za-z0-9]){re.escape(sym)}(?![A-Za-z0-9])', text):
                out.append(finding('T2', f'UT-cov:{mid}:記号:{sym}', where,
                                   f'LLD {number} のメッセージの記号 {sym} が、カバレッジ項目の表の'
                                   '「覆う対象」にありません'))
    return out


C_SUFFIXES = ('.c', '.h', '.cpp', '.hpp')
RAW_OPEN_RE = re.compile(r'"([^ ()\\\t\n]{0,16})\(')


def skip_quoted(text, i):
    """i の引用符（" か '）で始まる文字列・文字の、閉じの次の位置を返す（改行で打ち切る）"""
    quote = text[i]
    j = i + 1
    while j < len(text) and text[j] not in (quote, '\n'):
        j += 2 if text[j] == '\\' else 1
    return j + 1


def c_comments(text):
    """C/C++ のコメントだけを返す。文字列・文字・raw 文字列（R"x( … )x"）の中は含めない"""
    out, i, n = [], 0, len(text)
    while i < n:
        c, two = text[i], text[i:i + 2]
        if two == '//':
            j = text.find('\n', i)
            j = n if j < 0 else j
            out.append(text[i:j])
            i = j
        elif two == '/*':
            j = text.find('*/', i + 2)
            j = n if j < 0 else j + 2
            out.append(text[i:j])
            i = j
        elif c == '"' and i > 0 and text[i - 1] == 'R' and RAW_OPEN_RE.match(text, i):
            delim = RAW_OPEN_RE.match(text, i).group(1)
            end = text.find(')' + delim + '"', i)
            i = n if end < 0 else end + len(delim) + 2
        elif c == '"' or (c == "'" and not (i > 0 and text[i - 1].isalnum())):
            i = skip_quoted(text, i)
        else:
            i += 1
    return out


_JS_LINE_TERMINATORS = '\n\r\u2028\u2029'
# この語の直後の / は正規表現の始まり（それ以外の語・数・文字列・閉じ括弧の直後は割り算）
_JS_REGEX_WORDS = frozenset({'return', 'typeof', 'case', 'do', 'else', 'in', 'instanceof', 'new', 'delete', 'void',
                             'throw', 'yield', 'await', 'of'})
_JS_CONTROL_WORDS = frozenset({'if', 'while', 'for', 'with'})
# この字の直後の / は正規表現の始まり
_JS_REGEX_PUNCT = frozenset('(,=:[!&|?{};+-*%<>~^')


def _js_space(c):
    return c.isspace() or c == '\ufeff'


def _js_only_space_before(text, i):
    """i の前の、同じ行（JavaScript の行終端〈\\n \\r U+2028 U+2029〉まで）が空白だけか"""
    j = i - 1
    while j >= 0 and text[j] not in _JS_LINE_TERMINATORS:
        if not _js_space(text[j]):
            return False
        j -= 1
    return True


def _skip_regex(text, i):
    """i の / で始まる正規表現リテラルの、閉じの次の位置を返す。行の終わりまでに閉じなければ i + 1"""
    j, in_class = i + 1, False
    while j < len(text) and text[j] not in _JS_LINE_TERMINATORS:
        c = text[j]
        if c == '\\':
            j += 2
            continue
        if c == '[':
            in_class = True
        elif c == ']':
            in_class = False
        elif c == '/' and not in_class:
            return j + 1
        j += 1
    return i + 1


def _js_skip_template(text, i):
    """i のバッククォートで始まるテンプレートリテラルの、閉じの次の位置を返す（${…} の中の入れ子を読む）"""
    n = len(text)
    i += 1
    while i < n:
        c = text[i]
        if c == '\\':
            i += 2
        elif c == '`':
            return i + 1
        elif text.startswith('${', i):
            i = _js_scan(text, i + 2, None, True)
        else:
            i += 1
    return n


def _js_scan(text, i, out, in_expr):
    """JavaScript のコードを i から読み、行頭の // コメントを out に集める（out が None なら集めない）。

    in_expr のときは ${…} の中で、対応する } の次の位置を返す。そうでなければ読み終えた位置（末尾）を返す。
    直前の意味のある字句（prev）で、/ を正規表現の始まりと割り算に分ける。
    """
    n = len(text)
    prev, parens, depth = '', [], 0
    while i < n:
        c, two = text[i], text[i:i + 2]
        if _js_space(c):
            i += 1
        elif two == '//':
            j = i
            while j < n and text[j] not in _JS_LINE_TERMINATORS:
                j += 1
            if out is not None and _js_only_space_before(text, i):
                out.append(text[i:j])
            i = j
        elif two == '/*':
            j = text.find('*/', i + 2)
            i = n if j < 0 else j + 2
        elif c in '\'"':
            i, prev = skip_quoted(text, i), 'val'
        elif c == '`':
            i, prev = _js_skip_template(text, i), 'val'
        elif c == '/':
            regex = (prev in ('', 'rx', '}') or prev in _JS_REGEX_WORDS
                     or (len(prev) == 1 and prev in _JS_REGEX_PUNCT))
            i, prev = (_skip_regex(text, i), 'val') if regex else (i + 1, '/')
        elif c.isalnum() or c in '_$':
            j = i
            while j < n and (text[j].isalnum() or text[j] in '_$'):
                j += 1
            word = text[i:j]
            i, prev = j, (word if word in _JS_REGEX_WORDS or word in _JS_CONTROL_WORDS else 'val')
        elif c == '(':
            parens.append(prev in _JS_CONTROL_WORDS)
            i, prev = i + 1, '('
        elif c == ')':
            i, prev = i + 1, ('rx' if parens and parens.pop() else 'val')
        elif c == '{':
            depth += 1
            i, prev = i + 1, '{'
        elif c == '}':
            if in_expr and depth == 0:
                return i + 1
            depth = max(depth - 1, 0)
            i, prev = i + 1, '}'
        elif two in ('++', '--'):
            i, prev = i + 2, 'val'  # 後置として扱う（直後の / は割り算）
        else:
            i, prev = i + 1, c
    return n


def js_line_comments(text):
    """JavaScript の、行頭（空白を除く）の // コメントだけを返す（行末の // と /* */ は返さない）。

    文字列（' "）・テンプレートリテラル（`。${…} の中の入れ子を含む）・/* */・正規表現リテラルの中は読み飛ばす。
    / が正規表現の始まりか割り算かは、直前の字句で決める近似（式の文脈を解析しない）:
    ( , = : [ ! & | ? { ; + - * % < > ~ ^ と return・typeof・case などの語、if・while・for・with の閉じ括弧の直後は
    正規表現、語・数・文字列・閉じ括弧・
    ++ と -- の直後は割り算。} の直後は正規表現とみなす（オブジェクトリテラルを割る式は誤る）。行の終わりまでに
    閉じない正規表現は、/ だけを読み飛ばす。ずれると名乗りを拾い損ねるか、読み飛ばすべき行を拾う（既知の制限）。
    """
    out = []
    _js_scan(text, 0, out, False)
    return out


class _ScriptCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.scripts, self._in = [], False

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self._in = True
            self.scripts.append('')

    def handle_endtag(self, tag):
        if tag == 'script':
            self._in = False

    def handle_data(self, data):
        if self._in:
            self.scripts[-1] += data


def html_scripts(text):
    """HTML の script 要素の中身を 1 要素ずつ返す（標準の html.parser。HTML のコメントの中は含めない。
    textarea の中の疑似の script 要素を含めないのは、html.parser がそれを文字として扱う版だけ）"""
    p = _ScriptCollector()
    p.feed(text)
    p.close()
    return p.scripts


def comment_texts(path, text):
    """本物のコメントだけを取り出す。文字列リテラルの中の trace: を数えないため。

    Python は tokenize（三重引用符の中も除く）、C/C++ は c_comments、JavaScript は js_line_comments（行頭の
    // だけ）、HTML は script 要素の中身に js_line_comments。それ以外（bash）は行ごとに見るので、
    heredoc の中で # から始まる行はコメントとして数えてしまう（既知の制限。テストのコードに heredoc で
    trace: を書かない）。
    """
    if path.endswith(C_SUFFIXES):
        return c_comments(text)
    if path.endswith('.js'):
        return js_line_comments(text)
    if path.endswith('.html'):
        return [c for body in html_scripts(text) for c in js_line_comments(body)]
    if not path.endswith('.py'):
        return text.split('\n')
    try:
        return [tok.string for tok in tokenize.generate_tokens(io.StringIO(text).readline)
                if tok.type == tokenize.COMMENT]
    except (tokenize.TokenError, SyntaxError):
        return text.split('\n')


def code_traces(repo, dirs):
    out = {}
    for f in sorted(repo.files):
        if f.startswith(dirs) and f.endswith(CODE_SUFFIXES):
            out[f] = {i for c in comment_texts(f, repo.read(f)) for ids in TRACE_RE.findall(c)
                      for i in re.split(r'\s*,\s*', ids)}
    return out


def check_code(repo, modules, cases, confirmed, implemented, units=frozenset()):
    out = []
    if modules is not None and 'LLD' in confirmed:
        traces = code_traces(repo, PRODUCT_DIRS)
        for f, ids in traces.items():
            lld_ids = {i for i in ids if i.startswith('LLD-')}
            if not lld_ids and 'LLD' in implemented:
                out.append(finding('T5', f, f, 'どの LLD モジュールも名乗っていません（trace: LLD-…）'))
            for i in sorted(lld_ids):
                if i not in modules:
                    out.append(finding('T2', f'{f}->{i}', f, f'{i} は LLD にありません'))
                elif f not in modules[i]['files']:
                    out.append(finding('T5', f'{f}->{i}', f, f'{i} の「ファイル」欄に {f} がありません'))
        for mid, m in sorted(modules.items()):
            if 'LLD' not in implemented and mid not in units:
                continue
            for f in sorted(m['files']):
                if not repo.has(f):
                    continue  # 無いファイルは T2 が出す（対象の拡張子なのに「対象ではありません」と重ねない）
                if f not in traces:
                    out.append(finding('T5', f'{mid}->{f}', m['where'],
                                       f'{f} は製品のコードの対象（{"・".join(PRODUCT_DIRS)} の '
                                       f'{"・".join(CODE_SUFFIXES)}）ではありません'))
                elif mid not in traces[f]:
                    out.append(finding('T5', f'{mid}->{f}', m['where'], f'{f} に trace: {mid} がありません'))
    traced_cases = set()
    tests_implemented = bool(implemented & set(CASE_DOCS))
    for f, ids in code_traces(repo, TEST_DIRS).items():
        case_ids = {i for i in ids if not i.startswith('LLD-')}
        if tests_implemented and not case_ids and repo.read(f).strip():
            out.append(finding('T5', f, f, 'どのテストケースも名乗っていません（trace: <テストケース ID>）'))
        for i in sorted(case_ids):
            traced_cases.add(i)
            if i not in cases:
                out.append(finding('T2', f'{f}->{i}', f, f'テストケース {i} はテスト文書にありません'))
    for cid, c in sorted(cases.items()):
        in_unit = c['level'] == 'UT' and ut_case_module(cid) in units
        if (c['level'] in implemented or in_unit) and not c['manual'] and cid not in traced_cases:
            out.append(finding('T5', cid, f'{c["path"]}:{c["line"]}',
                               f'{cid} を実装したテストのコードがありません（trace: {cid}）'))
    return out


def normalize_unit(name):
    """単位の名前を LLD の ID にそろえる（LLD- が無ければ付ける）"""
    return name if name.startswith('LLD-') else f'LLD-{name}'


def parse_units(argv):
    """コマンドの行の --unit（0 回以上）を LLD の ID の一覧にする。ほかの引数と略した名前はエラー（終了コード 2）"""
    parser = argparse.ArgumentParser(description='要求の追跡と整合の検査', allow_abbrev=False)
    parser.add_argument('--unit', action='append', default=[],
                        help='T2・T5 を段より先に掛ける単位（LLD のモジュール名。LLD- は付けても付けなくてもよい）')
    return [normalize_unit(u) for u in parser.parse_args(argv).unit]


def ut_case_module(cid):
    """UT のケース ID の単位（LLD の ID）。書式違いはどの単位にも属さない（T1 は check_cases が出す）"""
    m = CASE_FORMAT['UT'].match(cid)
    return f'LLD-{m.group(1)}' if m else None


def check_units(closed, units, modules, confirmed):
    """単位の集合が黙って外れないか（EXEMPTIONS で外せない。ADR-OPS-017）"""
    out, where = [], 'tools/lint_trace.py'
    for mid in dict.fromkeys((*closed, *sorted(units))):
        if not LLD_ID_RE.fullmatch(mid):
            shown = mid.encode('unicode_escape').decode('ascii')  # 改行などで指摘の行が割れないように
            out.append(finding('T1', f'unit:{mid}:書式', where,
                               f'単位 {shown} の書式が LLD-<モジュール名> と違います'))
        elif modules is not None and mid not in modules:
            out.append(finding('T1', f'unit:{mid}:LLD', where, f'単位 {mid} は LLD にありません'))
    for mid, n in sorted(Counter(closed).items()):
        if n > 1:
            out.append(finding('T1', f'unit:{mid}:重複', where, f'CLOSED_UNITS の {mid} が重複しています'))
    if (closed or units) and not {'LLD', 'UT'} <= set(confirmed):
        out.append(finding('T1', 'unit:stage', where,
                           '単位の照合には LLD と UT を CONFIRMED_STAGES に入れます'
                           '（No-Go で外したときは CLOSED_UNITS を空にします。docs/03_development.md §4）'))
    return out


def check_stages(repo, confirmed, implemented):
    """確定した段（confirmed）の文書が git にあり、上位の段（たどった先まで）もすべて確定しているか。
    コードがそろった段（implemented）が、LLD かテストのレベルで、確定した段でもあるか。

    どちらかが欠けると、その段の T3（と LLD の T5）が黙って外れる
    （下位の段の検査は上位の段の文書を読んで組み立てるため）。
    implemented の段が LLD かテストのレベルでないと何も効かず、確定していないと T5 が T3 より先に効く。
    """
    out = []
    for stage in sorted(confirmed):
        path = STAGE_DOCS.get(stage)
        if path is None:
            out.append(finding('T1', f'stage:{stage}', 'tools/lint_trace.py',
                               f'CONFIRMED_STAGES の段 {stage} は {"・".join(STAGE_DOCS)} のどれでもありません'))
            continue
        if not repo.has(path):
            out.append(finding('T1', f'stage:{stage}', path,
                               f'確定した段 {stage} の文書が git にありません'))
        upper, s = [], STAGE_PARENT.get(stage)
        while s:
            if s not in confirmed:
                upper.append(s)
            s = STAGE_PARENT.get(s)
        if upper:
            out.append(finding('T1', f'stage:{stage}:order', 'tools/lint_trace.py',
                               f'段 {stage} を確定扱いにするには、上位の段 {"・".join(upper)} '
                               'も CONFIRMED_STAGES に入れます'))
    for stage in sorted(implemented):
        if stage != 'LLD' and stage not in CASE_DOCS:
            levels = '・'.join(('LLD', *CASE_DOCS))
            out.append(finding('T1', f'stage:{stage}:implemented', 'tools/lint_trace.py',
                               f'IMPLEMENTED_STAGES の段 {stage} は {levels} のどれでもありません'))
        elif stage not in confirmed:
            out.append(finding('T1', f'stage:{stage}:implemented', 'tools/lint_trace.py',
                               f'段 {stage} を IMPLEMENTED_STAGES に入れるには、CONFIRMED_STAGES にも入れます'))
    return out


def check_unexemptable(exemptions):
    return [finding('T1', f'exemption:{key}', 'tools/lint_trace.py',
                    f'{key} は EXEMPTIONS で外せません（外すと以降の検査が黙って止まります）')
            for key in sorted(exemptions) if key.startswith(UNEXEMPTABLE) or key.endswith(':read')]


def read_errors(repo):
    """読めなかったファイル。読めないとその文書・コードの検査が黙って外れるので、EXEMPTIONS を通さない"""
    return [finding('T1', f'{p}:read', p, f'読めません（{e}）') for p, e in sorted(repo.unreadable.items())]


def run_checks(repo, confirmed=CONFIRMED_STAGES, implemented=IMPLEMENTED_STAGES, retired=RETIRED_IDS,
               exemptions=EXEMPTIONS, closed_units=None, units=()):
    # closed_units は呼ばれた時点の CLOSED_UNITS を読む（定義のときに固定しない）
    closed = CLOSED_UNITS if closed_units is None else closed_units
    if isinstance(closed, str):  # ('LLD-a') のように , を忘れると文字ごとに分かれるので、1 件で止める
        closed = ()
        gate_units = [finding('T1', 'unit:CLOSED_UNITS:型', 'tools/lint_trace.py',
                              'CLOSED_UNITS は LLD の ID の tuple にします（1 つなら末尾に , を付ける）')]
    else:
        closed, gate_units = tuple(closed), []
    given = frozenset(units)
    unit_set = frozenset(closed) | given
    # 段・URD・SRS の欠落は EXEMPTIONS を通さない
    gate = check_stages(repo, confirmed, implemented) + check_unexemptable(exemptions)
    # URD・SRS は以降のすべての検査が読む。無ければ指摘して止める（段の指摘と重ねない）
    reported = {STAGE_DOCS.get(s) for s in confirmed}
    missing = [p for p in (URD, SRS) if not repo.has(p)]
    gate += [finding('T1', f'doc:{p}', p, '文書が git にありません（以降の検査を止めます）')
             for p in missing if p not in reported]
    out = check_links(repo)
    if missing:
        return apply_exemptions(out, exemptions, repo) + gate + read_errors(repo)
    urs, reqs, comps = load_requirements(repo)
    req_ids = {r['key'] for r in reqs}
    out += check_numbering(urs | req_ids, retired, repo)
    out += check_duplicates(repo, reqs)
    srs_out, declared = check_srs(urs, reqs, confirmed)
    out += srs_out
    out += check_srs_matrix(repo, urs, declared)
    out += check_srs_verification(repo, req_ids)
    out += check_srs_quality(repo, req_ids)
    hld_out, hld_sections = check_hld(repo, req_ids, comps, confirmed)
    out += hld_out
    out += check_hld_matrix(repo, req_ids, comps)
    out += check_hld_program_table(repo, req_ids, comps)
    lld_out, modules = check_lld(repo, hld_sections, confirmed, implemented, unit_set)
    out += lld_out
    gate += gate_units + check_units(closed, given, modules, confirmed)
    seams = hld_seams(repo.read(HLD)) if repo.has(HLD) else None
    if repo.has(HLD):
        out += check_hld_seam_tables(repo.read(HLD), repo.has(CASE_DOCS['IT']))
    cases, case_out = load_cases(repo)
    out += case_out + check_cases(cases, req_ids, urs, modules, seams, confirmed)
    if modules is not None:
        out += check_ut_moved(modules, cases, repo.read(CASE_DOCS['UT']) if repo.has(CASE_DOCS['UT']) else None)
        out += check_ut_coverage(modules, cases, repo.read(LLD) if repo.has(LLD) else None,
                                 repo.read(CASE_DOCS['UT']) if repo.has(CASE_DOCS['UT']) else None)
    out += check_st_matrix(repo, urs, declared, cases)
    out += check_it_moved(repo, cases)
    out += check_code(repo, modules, cases, confirmed, implemented, unit_set)
    return apply_exemptions(out, exemptions, repo) + gate + read_errors(repo)


def git_files(root):
    res = subprocess.run(['git', '-C', str(root), 'ls-files', '-z'], check=True, capture_output=True)
    return [p for p in res.stdout.decode('utf-8').split('\0') if p]


def main():
    findings = run_checks(Repo(ROOT, git_files(ROOT)), units=parse_units(sys.argv[1:]))
    for f in findings:
        print(f.text)
    sys.exit(1 if findings else 0)


if __name__ == '__main__':
    main()
