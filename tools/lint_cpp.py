#!/usr/bin/env python3
"""C++ の規約の検査（LLD 1.2 の C++ の規約のうち、GCC の警告では見られないもの）

- CPP-EXIT: `exit`・`_Exit`・`_exit`・`quick_exit`・`abort` の呼び出し（src/。src/common.cpp を除く）
- CPP-SIGNAL: `signal`・`sigaction` の呼び出し（src/。src/common.cpp を除く）
- CPP-OUTPUT: `std::cout`・`std::cerr`・`std::clog`・`printf`・`puts`（src/）
- CPP-TYPE: `std::optional`・`std::variant`・`std::any` とそのヘッダ（src/）
- CPP-NAME: `__` を含む名前と、`_` と英大文字で始まる名前（src/・tests/src/。RESERVED_ALLOWED を除く）
- CPP-PRAGMA: ヘッダーの最初の `// trace:` の行の次の行が `#pragma once`（src/ の .hpp）

コメント・文字列・文字のリテラル・raw 文字列は strip_code で空白にしてから見る。
抑止のコメントは設けない（ADR-OPS-016）。
"""
import os
import re
import sys

from lint_trace import RAW_OPEN_RE, skip_quoted

# 標準・処理系・ABI が決める名前だけを足す（ADR-OPS-016）
RESERVED_ALLOWED = frozenset({
    '__func__', '__FILE__', '__LINE__', '__cplusplus', '__GNUC__',
    '__has_include', '__attribute__', '__VA_ARGS__', '__PRETTY_FUNCTION__',
    '__cxa_demangle', '_Pragma', '_Exit',
})

_EXIT_NAMES = ('exit', '_Exit', '_exit', 'quick_exit', 'abort')
_SIGNAL_NAMES = ('signal', 'sigaction')
_PRINT_NAMES = ('printf', 'puts')
_CALL_RE = re.compile(r'(?<![\w])(' + '|'.join(
    _EXIT_NAMES + _SIGNAL_NAMES + _PRINT_NAMES) + r')\s*\(')
_STREAM_RE = re.compile(r'(?<![\w])std\s*::\s*(cout|cerr|clog)(?![\w])')
_TYPE_RE = re.compile(
    r'(?<![\w])std\s*::\s*(optional|variant|any)(?![\w])'
    r'|#\s*include\s*<(optional|variant|any)>')
_IDENT_RE = re.compile(r'(?<![\w])[A-Za-z_]\w*')
_QUALIFIER_RE = re.compile(r'(\w+)\s*::\s*$')
_WORD_BEFORE_RE = re.compile(r'\w+$')
# 直後に式を置けるキーワード。この後の名前は、型や名前空間でなく呼び出しになりうる
_CALL_KEYWORDS = frozenset({
    'return', 'else', 'do', 'throw', 'case', 'co_return', 'co_yield', 'co_await',
    'not', 'and', 'or', 'xor', 'bitand', 'bitor', 'compl', 'not_eq',
})


def _word_before(text, i):
    j = i
    while j > 0 and (text[j - 1].isalnum() or text[j - 1] == '_'):
        j -= 1
    return text[j:i]


def strip_code(text):
    """コメント・文字列・文字のリテラル・raw 文字列を空白にした写し（改行と長さを保つ）"""
    out = list(text)
    n = len(text)

    def blank(a, b):
        for k in range(a, min(b, n)):
            if out[k] != '\n':
                out[k] = ' '

    i = 0
    while i < n:
        c, two = text[i], text[i:i + 2]
        if two == '//':
            j = text.find('\n', i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif two == '/*':
            j = text.find('*/', i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c == '"' and i > 0 and text[i - 1] == 'R' and RAW_OPEN_RE.match(text, i):
            delim = RAW_OPEN_RE.match(text, i).group(1)
            end = text.find(')' + delim + '"', i)
            j = n if end < 0 else end + len(delim) + 2
            blank(i, j)
            i = j
        elif c == '"':
            j = skip_quoted(text, i)
            blank(i, j)
            i = j
        elif c == "'":
            word = _word_before(text, i)
            if word and word[0].isdigit():
                i += 1  # 数の区切り（1'000）
                continue
            j = skip_quoted(text, i)
            blank(i, j)
            i = j
        else:
            i += 1
    return ''.join(out)


def _role(path):
    p = os.path.normpath(os.path.relpath(path)).replace(os.sep, '/')
    if p.startswith('src/'):
        return 'src'
    if p.startswith('tests/src/'):
        return 'tests'
    return None


def _is_call(code, start):
    """start の名前が、メンバーでも別の名前空間でもない呼び出しなら真"""
    j = start
    while j > 0 and code[j - 1] in ' \t\n':
        j -= 1
    if j == 0:
        return True
    prev = code[j - 1]
    if prev.isalnum() or prev == '_':
        return _WORD_BEFORE_RE.search(code[:j]).group(0) in _CALL_KEYWORDS
    if prev == '.':
        return False
    if prev == '>' and j >= 2 and code[j - 2] == '-':
        return False
    if prev == ':' and j >= 2 and code[j - 2] == ':':
        m = _QUALIFIER_RE.search(code[:j])
        if m is None or m.group(1) in _CALL_KEYWORDS:
            return True
        return m.group(1) == 'std'
    return True


def check_file(path):
    role = _role(path)
    if role is None:
        return []
    try:
        with open(path, encoding='utf-8') as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        return [f'{path}:1: LOAD-ERROR: {e}']
    code = strip_code(text)
    found = []  # (位置, CODE, メッセージ)

    def add(pos, kind, msg):
        found.append((pos, kind, msg))

    if role == 'src':
        common = os.path.normpath(path).replace(os.sep, '/') == 'src/common.cpp'
        for m in _CALL_RE.finditer(code):
            name = m.group(1)
            if not _is_call(code, m.start()):
                continue
            if name in _EXIT_NAMES and not common:
                add(m.start(), 'CPP-EXIT',
                    f'`{name}` を呼ばず `throw ExitRequest(...)` で止まる（LLD 1.2 の止まり方）')
            elif name in _SIGNAL_NAMES and not common:
                add(m.start(), 'CPP-SIGNAL',
                    f'`{name}` を呼ぶのは 6.12 の start_log だけ（LLD 1.2 のシグナル）')
            elif name in _PRINT_NAMES:
                add(m.start(), 'CPP-OUTPUT',
                    f'`{name}` を使わず log_info・log_warning・log_error で出す（LLD 1.2 の出力）')
        for m in _STREAM_RE.finditer(code):
            add(m.start(), 'CPP-OUTPUT',
                f'`std::{m.group(1)}` を使わず log_info・log_warning・log_error で出す（LLD 1.2 の出力）')
        for m in _TYPE_RE.finditer(code):
            add(m.start(), 'CPP-TYPE',
                f'`{m.group(1) or m.group(2)}` を使わない（LLD 1.2 の使う機能）')
        if path.endswith('.hpp'):
            lines = text.split('\n')
            trace = next((k for k, s in enumerate(lines) if s.startswith('// trace:')), None)
            code_lines = code.split('\n')
            # コメントの中の #pragma once は strip_code で空白になるので、コードの写しでも比べる
            if (trace is None or trace + 1 >= len(lines) or lines[trace + 1] != '#pragma once'
                    or code_lines[trace + 1].strip() != '#pragma once'):
                line_no = 1 if trace is None else trace + 2
                found.append((None, 'CPP-PRAGMA', line_no,
                              '先頭の trace のコメントの次の行を `#pragma once` にする（LLD 1.2 のファイル）'))
    for m in _IDENT_RE.finditer(code):
        name = m.group(0)
        if name in RESERVED_ALLOWED:
            continue
        if '__' in name or re.match(r'_[A-Z]', name):
            add(m.start(), 'CPP-NAME',
                f'名前 `{name}` は予約されている（LLD 1.2 の名前）')

    violations = []
    for item in found:
        if item[0] is None:
            _, kind, line_no, msg = item
        else:
            pos, kind, msg = item
            line_no = code.count('\n', 0, pos) + 1
        violations.append((line_no, f'{path}:{line_no}: {kind}: {msg}'))
    violations.sort(key=lambda v: v[0])
    return [v for _, v in violations]


def main(argv):
    violations = []
    for path in argv:
        violations.extend(check_file(path))
    for v in violations:
        print(v)
    return 1 if violations else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
