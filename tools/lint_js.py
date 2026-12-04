#!/usr/bin/env python3
"""JavaScript の規約の検査（LLD 1.2 の index.html の JavaScript の規約のうち、機械で見られるもの）

HTML のすべての script 要素を取り出し、src= の無い要素の中身を tree-sitter-javascript で読む。

- JS-MODULE: 開始タグの type="module"（src= の要素・始めの要素も）、中身の import・export の文、
  import(…)、import.meta（DEC130）
- JS-SYNTAX: 構文の誤り（tree-sitter の ERROR・MISSING、`</script>` で閉じない script 要素）
- JS-ES2021: ES2021 以降の構文のうち列挙したもの（論理代入、数の区切りの _、クラスのフィールドと # の名前、
  static のブロック、正規表現の d・v の旗、関数の外の await）
- JS-BUILTIN: ES2021 以降の組み込みのうち列挙したもの（メソッドの呼び出し〈呼び出し先を見ず名前で見る〉、
  静的なメソッド、グローバル）
- JS-STRICT: 中身の最初が `// trace: LLD-` のコメントで、次が `'use strict';` の文
- JS-VAR: var の宣言
- JS-START: 始めの要素の中身が `start_page();` の 1 文だけでない、`src` を持つ、2 つ以上ある

JS-STRICT・JS-VAR は始めの要素（id="findsummits-start"。LLD 9.2.1）に当てない。
列挙の外の ES2021 以降のものは見ないので、レビューで見る（docs/03_development.md §3）。
抑止のコメントは設けない（ADR-OPS-016）。
"""
import sys
from html.parser import HTMLParser

import tree_sitter_javascript
from tree_sitter import Language, Parser

START_ID = 'findsummits-start'

_PARSER = Parser(Language(tree_sitter_javascript.language()))

_LOGICAL_ASSIGN = frozenset({'??=', '||=', '&&='})
_FUNCTION_TYPES = frozenset({
    'function_declaration', 'function_expression', 'arrow_function', 'method_definition',
    'generator_function_declaration', 'generator_function',
})
_METHODS = frozenset({
    'replaceAll', 'at', 'findLast', 'findLastIndex', 'toSorted', 'toReversed', 'toSpliced', 'with',
    'union', 'intersection', 'difference', 'symmetricDifference', 'isSubsetOf', 'isSupersetOf',
    'isDisjointFrom', 'isWellFormed', 'toWellFormed',
})
_STATICS = frozenset({
    ('Object', 'hasOwn'), ('Object', 'groupBy'), ('Map', 'groupBy'), ('Promise', 'any'),
    ('Promise', 'withResolvers'), ('Array', 'fromAsync'),
})
_GLOBALS = frozenset({'AggregateError', 'WeakRef', 'FinalizationRegistry'})


class _ScriptCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.blocks = []
        self._open = None

    def handle_starttag(self, tag, attrs):
        if tag != 'script':
            return
        line, _ = self.getpos()
        line += self.get_starttag_text().count('\n')
        self._open = [dict(attrs), line, []]

    def handle_data(self, data):
        if self._open is not None:
            self._open[2].append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self._open is not None:
            attrs, line, parts = self._open
            self.blocks.append((attrs, line, ''.join(parts)))
            self._open = None


def _collect(html):
    collector = _ScriptCollector()
    collector.feed(html)
    collector.close()
    return collector


def script_blocks(html):
    """すべての script 要素の (属性, 中身の 1 行目の行番号, 中身)"""
    return _collect(html).blocks


def _text(node):
    return node.text.decode('utf-8')


def _in_function(node):
    parent = node.parent
    while parent is not None:
        if parent.type in _FUNCTION_TYPES:
            return True
        parent = parent.parent
    return False


def _member_parts(node):
    """member_expression の (オブジェクトの名前か None, プロパティの名前)"""
    obj = node.child_by_field_name('object')
    prop = node.child_by_field_name('property')
    if prop is None:
        return None, None
    return (_text(obj) if obj is not None and obj.type == 'identifier' else None), _text(prop)


def _node_findings(node):
    """1 つの節の (CODE, メッセージ) の並び"""
    t = node.type
    out = []
    if t == 'ERROR' or node.is_missing:
        out.append(('JS-SYNTAX', '構文の誤り'))
    elif t in ('import_statement', 'export_statement'):
        out.append(('JS-MODULE', f'`{t.split("_")[0]}` を使わない（DEC130）'))
    elif t == 'meta_property' and _text(node).startswith('import'):
        out.append(('JS-MODULE', '`import.meta` を使わない（DEC130）'))
    elif t == 'augmented_assignment_expression':
        op = node.child_by_field_name('operator')
        if op is not None and _text(op) in _LOGICAL_ASSIGN:
            out.append(('JS-ES2021', f'論理代入 `{_text(op)}` は ES2021'))
    elif t == 'number' and '_' in _text(node):
        out.append(('JS-ES2021', '数の区切りの `_` は ES2021'))
    elif t == 'field_definition':
        out.append(('JS-ES2021', 'クラスのフィールドは ES2022'))
    elif t == 'private_property_identifier':
        out.append(('JS-ES2021', '`#` の名前は ES2022'))
    elif t == 'class_static_block':
        out.append(('JS-ES2021', '`static` のブロックは ES2022'))
    elif t == 'regex_flags' and ('d' in _text(node) or 'v' in _text(node)):
        out.append(('JS-ES2021', '正規表現の `d`・`v` の旗は ES2022 以降'))
    elif t == 'await_expression' and not _in_function(node):
        out.append(('JS-ES2021', '関数の外の `await` は ES2022'))
    elif t == 'variable_declaration':
        out.append(('JS-VAR', '`var` を使わず `const`・`let` で宣言する'))
    elif t == 'call_expression':
        func = node.child_by_field_name('function')
        if func is not None and func.type == 'import':
            out.append(('JS-MODULE', '`import(…)` を使わない（DEC130）'))
        elif func is not None and func.type == 'member_expression':
            _, prop = _member_parts(func)
            if prop in _METHODS:
                out.append(('JS-BUILTIN', f'`{prop}` は ES2021 以降の組み込み'))
    elif t == 'member_expression':
        obj, prop = _member_parts(node)
        if (obj, prop) in _STATICS:
            out.append(('JS-BUILTIN', f'`{obj}.{prop}` は ES2021 以降の組み込み'))
    elif t == 'identifier' and _text(node) in _GLOBALS:
        out.append(('JS-BUILTIN', f'`{_text(node)}` は ES2021 以降の組み込み'))
    return out


def _strict_ok(root):
    kids = root.named_children
    if len(kids) < 2:
        return False
    first, second = kids[0], kids[1]
    if first.type != 'comment' or not _text(first).startswith('// trace: LLD-'):
        return False
    if second.type != 'expression_statement' or not _text(second).endswith(';'):
        return False
    inner = second.named_children
    return len(inner) == 1 and inner[0].type == 'string' and _text(inner[0])[1:-1] == 'use strict'


def _start_ok(root):
    kids = root.named_children
    if len(kids) != 1 or kids[0].type != 'expression_statement':
        return False
    return _text(kids[0]) == 'start_page();'


def check_text(text, first_line, element_id):
    """script 要素の中身の (行番号, CODE, メッセージ) の並び（行番号は first_line が中身の 1 行目）"""
    root = _PARSER.parse(text.encode('utf-8')).root_node
    is_start = element_id == START_ID
    found = []
    stack = [root]
    while stack:
        node = stack.pop()
        for code, msg in _node_findings(node):
            if is_start and code == 'JS-VAR':
                continue
            found.append((first_line + node.start_point[0], code, msg))
        stack.extend(reversed(node.children))
    if not is_start and not _strict_ok(root):
        kids = root.named_children
        row = kids[0].start_point[0] if kids else 0
        found.append((first_line + row, 'JS-STRICT',
                      "最初を `// trace: LLD-…` のコメント、次を `'use strict';` にする"))
    if is_start and not _start_ok(root):
        found.append((first_line, 'JS-START',
                      '始めの要素の中身は `start_page();` の 1 文だけにする（LLD 9.2.1）'))
    found.sort(key=lambda f: f[0])
    return found


def check_file(path):
    try:
        with open(path, encoding='utf-8') as f:
            html = f.read()
    except (OSError, UnicodeDecodeError) as e:
        return [f'{path}:1: LOAD-ERROR: {e}']
    found = []
    starts = 0
    collector = _collect(html)
    if collector._open is not None:
        found.append((collector._open[1], 'JS-SYNTAX', 'script 要素が `</script>` で閉じていない'))
    for attrs, line, content in collector.blocks:
        if (attrs.get('type') or '').strip().lower() == 'module':
            found.append((line, 'JS-MODULE', '`type="module"` を使わない（DEC130）'))
        if attrs.get('id') == START_ID:
            starts += 1
            if starts > 1:
                found.append((line, 'JS-START', '始めの要素は 1 つだけにする（LLD 9.2.1）'))
            if 'src' in attrs:
                found.append((line, 'JS-START', '始めの要素に `src` を付けない（LLD 9.2.1）'))
        if 'src' in attrs:
            continue
        found.extend(check_text(content, line, attrs.get('id')))
    found.sort(key=lambda f: f[0])
    return [f'{path}:{line}: {code}: {msg}' for line, code, msg in found]


def main(argv):
    violations = []
    for path in argv:
        violations.extend(check_file(path))
    for v in violations:
        print(v)
    return 1 if violations else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
