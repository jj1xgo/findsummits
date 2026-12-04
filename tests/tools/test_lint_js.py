"""tools/lint_js.py のテスト（標準ライブラリの unittest）"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
import lint_js as lj  # noqa: E402

HEAD = "// trace: LLD-index_calc\n'use strict';\n"


def codes(found, code):
    return [f for f in found if f[1] == code]


class ScriptBlocksTest(unittest.TestCase):
    def test_blocks(self):
        html = ('<script src="a.js"></script>\n'
                '<script id="findsummits-calc">\n'
                "// trace: LLD-index_calc\n'use strict';\n</script>\n")
        blocks = lj.script_blocks(html)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0][0].get('src'), 'a.js')
        attrs, first_line, content = blocks[1]
        self.assertEqual(attrs.get('id'), 'findsummits-calc')
        self.assertEqual(first_line, 2)
        self.assertIn("'use strict';", content)


class CheckTextTest(unittest.TestCase):
    def check(self, body, element_id='findsummits-calc'):
        return lj.check_text(HEAD + body, 1, element_id)

    def test_ok(self):
        self.assertEqual(
            self.check('const a = b?.c ?? 1;\nfunction f() { return 1; }\n'), [])

    def test_es2021_syntax(self):
        found = self.check(
            'a ??= 1;\nx = 1_000;\nclass A { b = 1; #c; static { } }\n'
            'const r = /x/d;\nawait f();\n')
        self.assertEqual(len(codes(found, 'JS-ES2021')), 8)
        self.assertEqual(
            self.check('async function g() { await f(); }\n'), [])

    def test_builtin(self):
        found = self.check(
            "s.replaceAll('a', 'b');\na.at(-1);\nObject.hasOwn(o, 'k');\n"
            'new WeakRef(o);\nPromise.any(p);\n')
        self.assertEqual(len(codes(found, 'JS-BUILTIN')), 5)
        self.assertEqual(
            self.check("const s = 'replaceAll';\n// a.at(1)\n"), [])

    def test_module(self):
        found = self.check(
            "import x from 'y';\nexport const a = 1;\nimport('y');\n")
        self.assertEqual(len(codes(found, 'JS-MODULE')), 3)

    def test_strict_and_var(self):
        found = lj.check_text('// trace: LLD-index_calc\nconst a = 1;\n',
                              1, 'findsummits-calc')
        self.assertEqual(len(codes(found, 'JS-STRICT')), 1)
        self.assertEqual(len(codes(self.check('var a = 1;\n'), 'JS-VAR')), 1)
        self.assertEqual(
            lj.check_text('start_page();\n', 1, 'findsummits-start'), [])
        self.assertEqual(
            lj.check_text('\n  start_page();\n', 1, 'findsummits-start'), [])

    def test_start_element_is_one_call(self):
        for body in ('start_page();\nvar a = 1;\n', 'other();\n', '',
                     'start_page()\n', '// x\nstart_page();\n'):
            found = lj.check_text(body, 1, 'findsummits-start')
            self.assertEqual(len(codes(found, 'JS-START')), 1, body)

    def test_syntax_error(self):
        self.assertEqual(
            len(codes(self.check('const = ;\n'), 'JS-SYNTAX')) >= 1, True)


class CheckFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)

    def write(self, html):
        Path('index.html').write_text(html, encoding='utf-8')
        return 'index.html'

    def test_module_attribute(self):
        v = lj.check_file(self.write(
            '<script type="module" id="findsummits-start">start_page();</script>\n'))
        self.assertEqual(len([x for x in v if ': JS-MODULE: ' in x]), 1)
        v = lj.check_file(self.write(
            '<script type="module" src="a.js"></script>\n'))
        self.assertEqual(len(v), 1)
        self.assertIn(': JS-MODULE: ', v[0])

    def test_start_element_src_and_duplicate(self):
        v = lj.check_file(self.write(
            '<script id="findsummits-start" src="a.js"></script>\n'))
        self.assertEqual(len([x for x in v if ': JS-START: ' in x]), 1)
        v = lj.check_file(self.write(
            '<script id="findsummits-start">start_page();</script>\n'
            '<script id="findsummits-start">start_page();</script>\n'))
        self.assertEqual([x.split(':')[1] for x in v if ': JS-START: ' in x], ['2'])

    def test_src_content_not_checked(self):
        self.assertEqual(lj.check_file(self.write(
            '<script src="a.js">var a ??= 1;</script>\n')), [])

    def test_unclosed_script(self):
        v = lj.check_file(self.write(
            '<!doctype html>\n<script id="findsummits-calc">\n'
            "// trace: LLD-index_calc\n'use strict';\nconst a = 1;\n"))
        self.assertEqual([x.split(':')[1] for x in v if ': JS-SYNTAX: ' in x], ['2'])
        v = lj.check_file(self.write('<script src="a.js">\n'))
        self.assertEqual([x.split(':')[1] for x in v if ': JS-SYNTAX: ' in x], ['1'])

    def test_line_numbers(self):
        v = lj.check_file(self.write(
            '<!doctype html>\n<html>\n<script id="findsummits-calc">\n'
            "// trace: LLD-index_calc\n'use strict';\nconst a = 1;\n"
            'a ??= 2;\n</script>\n</html>\n'))
        self.assertEqual(v, [v[0]])
        self.assertTrue(v[0].startswith('index.html:7: JS-ES2021: '))

    def test_main(self):
        self.write('<script id="findsummits-calc">var a;</script>\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(lj.main(['index.html']), 1)
        self.assertIn('index.html:1: JS-STRICT: ', out.getvalue())


if __name__ == '__main__':
    unittest.main()
