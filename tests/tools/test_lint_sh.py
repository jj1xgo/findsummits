"""tools/lint_sh.py のテスト（標準ライブラリの unittest）"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
import lint_sh as ls  # noqa: E402

HEADER = [
    '#!/usr/bin/env bash',
    '# trace: LLD-run_pipeline',
    'set -euo pipefail',
    'set +o posix +o noglob',
    'shopt -u failglob nullglob nocasematch nocaseglob extglob',
    "trap '' PIPE XFSZ",
]


class LintShTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)
        os.makedirs('scripts')

    def write(self, lines, path='scripts/run_pipeline.sh'):
        Path(path).write_text('\n'.join(lines) + '\n', encoding='utf-8')
        return path

    def check(self, body, path='scripts/run_pipeline.sh'):
        return ls.check_file(self.write(HEADER + body, path))

    def codes(self, violations, code):
        return [v for v in violations if f': {code}: ' in v]

    def test_header_ok(self):
        self.assertEqual(self.check([]), [])

    def test_header_line5_blank(self):
        lines = list(HEADER)
        lines[4] = ''
        v = self.codes(ls.check_file(self.write(lines)), 'SH-HEADER')
        self.assertEqual(len(v), 1)
        self.assertTrue(v[0].startswith('scripts/run_pipeline.sh:5: '))

    def test_header_lines_1_2(self):
        lines = ['#!/bin/bash', '# trace: LLD-build_public_site'] + HEADER[2:]
        v = self.codes(ls.check_file(self.write(lines)), 'SH-HEADER')
        self.assertEqual([x.split(':')[1] for x in v], ['1', '2'])
        lines = HEADER[:1] + ['# trace: LLD-build_public_site'] + HEADER[2:]
        path = 'scripts/build_public_site.sh'
        self.assertEqual(ls.check_file(self.write(lines, path)), [])

    def test_header_line5_deleted(self):
        lines = HEADER[:4] + HEADER[5:]
        v = self.codes(ls.check_file(self.write(lines)), 'SH-HEADER')
        self.assertEqual([x.split(':')[1] for x in v], ['5', '6'])

    def test_increment(self):
        v = self.check(['((i++))', '(( n-- ))', 'let i++'])
        self.assertEqual(len(self.codes(v, 'SH-INCR')), 3)
        self.assertEqual(self.check(['i=$((i + 1))']), [])
        self.assertEqual(self.check(["printf '%s\\n' let i++", 'echo let i--']), [])
        v = self.check(['x=1; let i++'])
        self.assertEqual(len(self.codes(v, 'SH-INCR')), 1)

    def test_cd(self):
        v = self.check([
            'cd "$dir"', 'pushd x', 'popd', 'if cd x; then :; fi',
            'a && cd x'])
        self.assertEqual(len(self.codes(v, 'SH-CD')), 5)
        ok = self.check([
            "echo 'cd x'", '# cd x', 'cat <<EOF', 'cd x', 'EOF',
            'abcd=1', 'printf %s cd', 'local cd=0'])
        self.assertEqual(ok, [])

    def test_shift_is_not_heredoc(self):
        v = self.check(['n=$((1<<SHIFT))', 'cd /tmp', '(( m = 1 <<EOF2 ))', 'cd y'])
        self.assertEqual([x.split(':')[1] for x in self.codes(v, 'SH-CD')], ['8', '10'])

    def test_absolute_path(self):
        path = self.write(HEADER + ['cd x'])
        v = ls.check_file(os.path.abspath(path))
        self.assertEqual(len(self.codes(v, 'SH-CD')), 1)

    def test_lexer(self):
        v = self.check([
            'echo "a #b"', 'cd x', 'cat <<< "$x"', 'cd y'])
        cd = self.codes(v, 'SH-CD')
        self.assertEqual([x.split(':')[1] for x in cd], ['8', '10'])

    def test_range(self):
        v = self.check([
            "grep -E '[0-9]+'", "re='^[a-f]{4}$'", "grep -E 'x[0-9]'",
            '[[ $m =~ ^M[0-9]{4}$ ]]', 'case $x in x[A-Z]*) ;; esac',
            'ls *.tif[0-9]'])
        self.assertEqual(len(self.codes(v, 'SH-RANGE')), 6)
        ok = self.check([
            'echo ${arr[i-1]}', 'echo "${arr[i-1]}"', 'arr[i-1]=x',
            '[[ -n "$x" ]]', 'echo [0123456789]', '# [0-9]'])
        self.assertEqual(ok, [])

    def test_not_lld_program(self):
        self.assertEqual(
            ls.check_file(self.write(['#!/bin/bash', 'cd x'],
                                     'scripts/run_all.sh')), [])
        self.write(HEADER + ['cd x'])
        v = ls.check_file('./scripts/run_pipeline.sh')
        self.assertEqual(len(self.codes(v, 'SH-CD')), 1)

    def test_is_bash_file(self):
        self.assertTrue(ls.is_bash_file(self.write(['echo'], 'a.sh')))
        self.assertTrue(ls.is_bash_file(self.write(['#!/bin/bash'], 'b')))
        self.assertFalse(ls.is_bash_file(self.write(['x = 1'], 'a.py')))


class MainTest(unittest.TestCase):
    def test_list_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as d:
            cwd = os.getcwd()
            os.chdir(d)
            self.addCleanup(os.chdir, cwd)
            os.makedirs('scripts')
            Path('a.sh').write_text('echo\n', encoding='utf-8')
            Path('a.py').write_text('x = 1\n', encoding='utf-8')
            Path('scripts/run_pipeline.sh').write_text(
                '\n'.join(HEADER + ['cd x']) + '\n', encoding='utf-8')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(ls.main(['--list', 'a.sh', 'a.py']), 0)
            self.assertEqual(out.getvalue(), 'a.sh\n')
            self.assertEqual(ls.main(['a.sh']), 0)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(ls.main(['scripts/run_pipeline.sh']), 1)
            self.assertIn('scripts/run_pipeline.sh:7: SH-CD: ', out.getvalue())


if __name__ == '__main__':
    unittest.main()
