"""tools/lint_cpp.py のテスト（標準ライブラリの unittest）"""
import contextlib
import io
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
import lint_cpp as lc  # noqa: E402


class StripCodeTest(unittest.TestCase):
    def test_strip_code(self):
        text = '\n'.join([
            'const char* a = "exit(1)";',
            '// exit(1)',
            '/* std::cout */',
            'auto r = R"x(abort())x";',
            "char q = '\\'';",
            "auto c = u8'a';",
            "int n = 1'000; exit(2);",
        ])
        out = lc.strip_code(text)
        self.assertEqual(out.count('\n'), text.count('\n'))
        self.assertEqual(len(out), len(text))
        self.assertEqual(re.findall(r'\b(?:exit|abort|cout)\b', out), ['exit'])
        self.assertIn('exit(2)', out)
        self.assertIn('int n = 1', out)


class CheckFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)
        os.makedirs('src')
        os.makedirs('tests/src')

    def check(self, lines, path='src/grid.cpp'):
        Path(path).write_text('\n'.join(lines) + '\n', encoding='utf-8')
        return lc.check_file(path)

    def codes(self, violations, code):
        return [v for v in violations if f': {code}: ' in v]

    def test_exit(self):
        bad = ['std::exit(1);', 'abort();', '_Exit(0);', '_exit(0);',
               'quick_exit(0);']
        self.assertEqual(len(self.codes(self.check(bad), 'CPP-EXIT')), 5)
        ok = ['obj.exit();', 'obj . exit();', 'p->exit();',
              'void Job::abort() {', 'on_exit_request();']
        self.assertEqual(self.codes(self.check(ok), 'CPP-EXIT'), [])
        self.assertEqual(
            self.codes(self.check(bad, 'src/common.cpp'), 'CPP-EXIT'), [])

    def test_global_namespace_call(self):
        v = self.check(['::abort();', 'x = 1; :: exit(1);', '::puts("a");'])
        self.assertEqual(len(self.codes(v, 'CPP-EXIT')), 2)
        self.assertEqual(len(self.codes(v, 'CPP-OUTPUT')), 1)
        self.assertEqual(self.codes(self.check(['ns::abort();']), 'CPP-EXIT'), [])

    def test_call_after_keyword(self):
        v = self.check(['if (a) f(); else exit(1);', 'do abort(); while (0);',
                        'return printf("x");', 'return ::puts("x");',
                        'else signal(SIGINT, h);'])
        self.assertEqual(len(self.codes(v, 'CPP-EXIT')), 2)
        self.assertEqual(len(self.codes(v, 'CPP-OUTPUT')), 2)
        self.assertEqual(len(self.codes(v, 'CPP-SIGNAL')), 1)
        ok = ['void abort();', 'int exit = 0;', 'Job::exit();', 'void Job::abort() {']
        self.assertEqual(self.check(ok), [])

    def test_absolute_path(self):
        v = self.check(['std::cout << 1;'], os.path.abspath('src/grid.cpp'))
        self.assertEqual(len(self.codes(v, 'CPP-OUTPUT')), 1)

    def test_signal(self):
        bad = ['std::signal(SIGINT, h);', 'sigaction(SIGTERM, &a, nullptr);']
        self.assertEqual(len(self.codes(self.check(bad), 'CPP-SIGNAL')), 2)
        self.assertEqual(
            self.codes(self.check(bad, 'src/common.cpp'), 'CPP-SIGNAL'), [])

    def test_output(self):
        bad = ['std::cout << x;', 'std::cerr << x;', 'std::clog << x;',
               'printf("x");', 'puts("x");']
        v = self.check(bad, 'src/common.cpp')
        self.assertEqual(len(self.codes(v, 'CPP-OUTPUT')), 5)
        self.assertEqual(self.check(['snprintf(b, n, "x");']), [])

    def test_type(self):
        bad = ['#include <optional>', 'std::optional<int> a;',
               'std::variant<int, double> b;', 'std::any c;']
        self.assertEqual(len(self.codes(self.check(bad), 'CPP-TYPE')), 4)
        self.assertEqual(
            self.check(['bool b = std::any_of(v.begin(), v.end(), f);']), [])

    def test_name(self):
        v = self.check(['int __x;', 'int _Foo;'])
        self.assertEqual(len(self.codes(v, 'CPP-NAME')), 2)
        ok = ['const char* f = __func__;',
              'char* d = abi::__cxa_demangle(n, nullptr, nullptr, &s);',
              '__attribute__((unused)) int u;', 'int _zone_key;']
        self.assertEqual(self.check(ok), [])

    def test_pragma(self):
        self.assertEqual(self.check(
            ['// trace: LLD-analyze_terrain_grid', '#pragma once'],
            'src/grid.hpp'), [])
        v = self.check(['// trace: LLD-analyze_terrain_grid', ''],
                       'src/grid.hpp')
        self.assertEqual(len(self.codes(v, 'CPP-PRAGMA')), 1)

    def test_pragma_in_block_comment(self):
        v = self.check(['/*', '// trace: LLD-analyze_terrain_grid', '#pragma once',
                        '*/'], 'src/grid.hpp')
        self.assertEqual(len(self.codes(v, 'CPP-PRAGMA')), 1)

    def test_tests_dir(self):
        v = self.check(['std::cout << 1; std::optional<int> a; int __y;'],
                       'tests/src/test_grid.cpp')
        self.assertEqual(len(v), 1)
        self.assertEqual(len(self.codes(v, 'CPP-NAME')), 1)

    def test_line_number(self):
        v = self.check(['int a;', '', 'abort();'])
        self.assertTrue(v[0].startswith('src/grid.cpp:3: CPP-EXIT: '))

    def test_main(self):
        Path('src/grid.cpp').write_text('abort();\n', encoding='utf-8')
        Path('src/ok.cpp').write_text('int a;\n', encoding='utf-8')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(lc.main(['src/ok.cpp']), 0)
            self.assertEqual(lc.main(['src/ok.cpp', 'src/grid.cpp']), 1)
        self.assertIn('src/grid.cpp:1: CPP-EXIT: ', out.getvalue())


if __name__ == '__main__':
    unittest.main()
