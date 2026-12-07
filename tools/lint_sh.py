#!/usr/bin/env python3
"""bash の規約の検査（LLD 1.2 の bash の規約のうち、機械で見られるもの）

shellcheck では見られない規約を、LLD が決めた bash のプログラム（LLD_PROGRAMS）にだけ当てる。

- SH-HEADER: 1・2 行目が LLD 5.1・10.1 の shebang と trace、3〜6 行目が規約の 1・2 の 4 行と同じ
- SH-INCR: `((i++))`・`let i++` のような増減（規約の 3）
- SH-CD: コマンドの位置の `cd`・`pushd`・`popd`（規約の 4）
- SH-RANGE: 文字の範囲 `[0-9]` など（規約の 5。引用符の中の文字列も見る。配列の添字は除く）

コメント・ヒアドキュメントの本文・引用符の中は、1 つの字句の読み取りで見分ける。
抑止のコメントは設けない（ADR-OPS-016）。

使い方: lint_sh.py <path>...      規約の検査（違反があれば 1）
        lint_sh.py --list <path>... bash のファイルだけを 1 行 1 つで出す
"""
import os
import re
import sys

LLD_PROGRAMS = ('scripts/run_pipeline.sh', 'scripts/build_public_site.sh')

HEADER = {
    3: 'set -euo pipefail',
    4: 'set +o posix +o noglob',
    5: 'shopt -u failglob nullglob nocasematch nocaseglob extglob',
    6: "trap '' PIPE XFSZ",
}

_WORD_START = ' \t\n;&|()<>'
_HEREDOC_RE = re.compile(r"<<(-?)[ \t]*(['\"]?)\\?([A-Za-z_][A-Za-z0-9_]*)\2")
_CMD_POS = r'(?:^|[;&|(){}`]|\$\(|(?<![\w-])(?:then|do|else|elif|if|while|until|!))[ \t]*'
_INCR_RE = re.compile(r'\(\([^)]*(?:\+\+|--)|' + _CMD_POS + r'let\b[^;\n]*(?:\+\+|--)')
_CD_RE = re.compile(_CMD_POS + r'(cd|pushd|popd)(?=[ \t;]|$)')
_RANGE_RE = re.compile(r'\[[!^]?\]?[^\]\s]*?[0-9A-Za-z]-[0-9A-Za-z]')
_SUBSCRIPT_EXPANSION_RE = re.compile(r'\$\{[A-Za-z_]\w*$')
_SUBSCRIPT_ASSIGN_RE = re.compile(r'(?:^|\s)[A-Za-z_]\w*$')


def is_bash_file(path):
    """拡張子が .sh か、1 行目が #! で語 bash を含めば真"""
    if path.endswith('.sh'):
        return True
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            first = f.readline()
    except OSError:
        return False
    return first.startswith('#!') and re.search(r'\bbash\b', first) is not None


def mask(text):
    """(コメントとヒアドキュメントの本文を空白にした写し, さらに引用符の中も空白にした写し)

    どちらも改行と長さを元の文と同じに保つ。
    """
    m1 = list(text)
    m2 = list(text)
    n = len(text)
    i = 0
    pending = []  # (区切りの語, 先頭のタブを除くか)

    def blank(a, b, both):
        for k in range(a, b):
            if text[k] != '\n':
                m2[k] = ' '
                if both:
                    m1[k] = ' '

    while i < n:
        c = text[i]
        if c == '\n':
            i += 1
            while pending:
                word, strip_tabs = pending.pop(0)
                while i < n:
                    end = text.find('\n', i)
                    end = n if end < 0 else end
                    line = text[i:end]
                    if (line.lstrip('\t') if strip_tabs else line) == word:
                        i = end + 1
                        break
                    blank(i, end, True)
                    i = end + 1
            continue
        if c == '\\':
            i += 2
            continue
        if c == '#' and (i == 0 or text[i - 1] in _WORD_START):
            end = text.find('\n', i)
            end = n if end < 0 else end
            blank(i, end, True)
            i = end
            continue
        if c == "'" or (c == '$' and text.startswith("$'", i)):
            ansi = c == '$'
            j = i + (2 if ansi else 1)
            while j < n and text[j] != "'":
                j += 2 if (ansi and text[j] == '\\') else 1
            blank(i + (2 if ansi else 1), min(j, n), False)
            i = j + 1
            continue
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == '\\' else 1
            blank(i + 1, min(j, n), False)
            i = j + 1
            continue
        if text.startswith('<<<', i):
            i += 3
            continue
        if text.startswith('<<', i):
            seg = text[text.rfind('\n', 0, i) + 1:i]
            if seg.count('((') > seg.count('))'):
                i += 2  # 算術式の中の左シフト
                continue
            m = _HEREDOC_RE.match(text, i)
            if m:
                pending.append((m.group(3), m.group(1) == '-'))
                i = m.end()
                continue
            i += 2
            continue
        i += 1
    return ''.join(m1), ''.join(m2)


def _range_hits(line):
    hits = []
    for m in re.finditer(r'\[', line):
        start = m.start()
        prefix = line[:start]
        if _SUBSCRIPT_EXPANSION_RE.search(prefix):
            continue
        if _SUBSCRIPT_ASSIGN_RE.search(prefix):
            close = line.find(']', start)
            if close >= 0 and re.match(r'\+?=', line[close + 1:]):
                continue
        if _RANGE_RE.match(line, start):
            hits.append(start)
    return hits


def check_file(path):
    if os.path.normpath(os.path.relpath(path)) not in LLD_PROGRAMS:
        return []
    try:
        with open(path, encoding='utf-8') as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        return [f'{path}:1: LOAD-ERROR: {e}']
    raw = text.split('\n')
    if raw and raw[-1] == '':
        raw.pop()
    violations = []
    name = os.path.splitext(os.path.basename(path))[0]
    expected = {1: '#!/usr/bin/env bash', 2: f'# trace: LLD-{name}', **HEADER}
    for no, want in expected.items():
        got = raw[no - 1] if no <= len(raw) else None
        if got != want:
            where = 'LLD 5.1・10.1 のファイル割付' if no <= 2 else 'LLD 1.2 の bash の規約の 1・2'
            violations.append(f'{path}:{no}: SH-HEADER: {no} 行目は `{want}` にする（{where}）')
    m1, m2 = mask(text)
    for no, (l1, l2) in enumerate(zip(m1.split('\n'), m2.split('\n'), strict=True), 1):
        for _ in _INCR_RE.finditer(l2):
            violations.append(
                f'{path}:{no}: SH-INCR: 足し算は `i=$((i + 1))` と書く（LLD 1.2 の bash の規約の 3）')
        for m in _CD_RE.finditer(l2):
            violations.append(
                f'{path}:{no}: SH-CD: `{m.group(1)}` で作業ディレクトリを変えない（LLD 1.2 の bash の規約の 4）')
        for _ in _range_hits(l1):
            violations.append(
                f'{path}:{no}: SH-RANGE: 文字の範囲を使わず字を並べて書く（LLD 1.2 の bash の規約の 5）')
    return violations


def main(argv):
    if argv and argv[0] == '--list':
        for path in argv[1:]:
            if is_bash_file(path):
                print(path)
        return 0
    violations = []
    for path in argv:
        violations.extend(check_file(path))
    for v in violations:
        print(v)
    return 1 if violations else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
