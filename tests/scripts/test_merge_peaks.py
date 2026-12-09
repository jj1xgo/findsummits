"""scripts/merge_peaks.py の単体テスト（UT 7.2 per-mesh CSV の統合）。

期待値は LLD 2.1.4・2.2・2.4・7.2 と UT 7.2 から写した値で、merge_peaks の定数や出力から写していない。
"""

import contextlib
import dataclasses
import importlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
merge_peaks = importlib.import_module("merge_peaks")
common = importlib.import_module("common")

CHILD_LIMIT = 60.0  # 子が終わるのを待つ上限（秒。UT 1.2「待ちの上限」）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）

# UT 7.2 の「per-mesh CSV の行」
PEAK_HEADER = (
    "peak_lat,peak_lon,peak_elev,col_lat,col_lon,col_elev,prominence,key_col_resolved,col_margin_px,analysis_id"
)
ROW_U = "35.36058364,138.72739077,1500.00,0.00000000,0.00000000,,,false,1,3-5338"
ROW_L = "35.36058364,138.72781992,1600.00,35.34308245,138.74884844,1000.00,600.00,true,20,3-5338"
ROW_S = "35.36058364,138.77030611,800.00,0.00000000,0.00000000,0.00,800.00,true,-1,3-5338"
ROW_E2 = "35.36058364,138.72747660,1490.00,0.00000000,0.00000000,,,false,1,3-5338"
ROW_B10 = "35.36023365,138.72739077,1800.00,35.34308245,138.74884844,1000.00,800.00,true,20,3-5338"

# LLD 2.1.4・7.2.4 の対処の行
MA1_ACTION = (
    "merge_peaks は run_pipeline が起動する内部の起動口。"
    "使える名前は --config・--mesh（値は次の引数で渡す）と --check-land-peaks（値をとらない）"
)
MESH_ACTION = "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す"
RERUN = "止まったコマンドを同じ引数で起動し直す"
REDO = "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"


def make_tmp(test: unittest.TestCase) -> str:
    """一時のディレクトリを作って絶対パスを返す。テストの後に消す。"""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return os.path.abspath(tmp.name)


def write_file(path: str, data: bytes | str) -> str:
    """ファイルを書いてパスを返す。str は UTF-8 で、改行を変えずに書く。"""
    Path(path).write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


class SameProcessTest(unittest.TestCase):
    """UT 7.2 の「同じプロセス」。"""

    def setUp(self):
        merge_peaks._config_opt = ""
        merge_peaks._replacing = False
        merge_peaks._land_count = None

    def call(self, func, *args):
        """func を呼ぶ。(終了コード〈戻れば None〉, 戻り値, 標準出力, 標準エラー出力) を返す。"""
        out, err = io.StringIO(), io.StringIO()
        code, result = None, None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = func(*args)
            except SystemExit as e:
                code = e.code
        return code, result, out.getvalue(), err.getvalue()

    def assert_returns(self, func, *args):
        code, result, _, err = self.call(func, *args)
        self.assertIsNone(code, err)
        return result

    def assert_stops(self, func, args, code, what, action):
        """終了コードと、標準エラー出力の 2 行を照らして、標準出力を返す。"""
        got, _, out, err = self.call(func, *args)
        self.assertEqual(got, code, err)
        self.assertEqual(err, f"ERROR: {what}\n対処: {action}\n")
        return out


class LatlonToMeshTest(SameProcessTest):
    def test_ut_merge_peaks_001(self):  # trace: UT-merge_peaks-001
        # 2.4 の表 5
        table = (
            (35.5, 139.5, "5339"),
            (35.333333333333336, 139.0, "5339"),
            (34.666666666666664, 135.0, "5235"),
            (36.0, 140.0, "5440"),
            (35.33333334, 139.5, "5339"),
            (35.33333333, 139.5, "5239"),
            (35.5, 138.99999999, "5338"),
            (20.0, 122.0, "3022"),
            (21.33333320, 136.49999857, "3136"),
            (21.33337317, 136.49999857, "3236"),
            (26.50001531, 127.00000048, "3927"),
            (26.50001531, 126.99995756, "3926"),
            (35.99999999, 139.5, "5339"),
            (36.0, 139.5, "5439"),
            (35.5, 140.0, "5340"),
        )
        for lat, lon, want in table:
            with self.subTest(lat=lat, lon=lon):
                self.assertEqual(merge_peaks.latlon_to_mesh(lat, lon), want)

    def test_ut_merge_peaks_002(self):  # trace: UT-merge_peaks-002
        for label, lat, lon in (("a", -1.0, 139.0), ("b", 35.0, 99.5), ("c", 66.7, 139.0), ("d", 35.0, 200.0)):
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    merge_peaks.latlon_to_mesh(lat, lon)
        for label, lat, lon, want in (("e", 0.5, 100.0, "0000"), ("f", 66.5, 199.5, "9999")):
            with self.subTest(label):
                self.assertEqual(merge_peaks.latlon_to_mesh(lat, lon), want)


class ParseArgsTest(SameProcessTest):
    def test_ut_merge_peaks_003(self):  # trace: UT-merge_peaks-003
        tmp = make_tmp(self)
        mesh_file = write_file(os.path.join(tmp, "m.txt"), "5338\n5339\n")
        args = merge_peaks._Args
        cases = (
            ("a", ["--config", "/a.ini"], args("/a.ini", None, False)),
            ("b", ["--mesh", "5338", "--config", "/a.ini"], args("/a.ini", {"5338"}, False)),
            ("c", ["--config", "/a.ini", "--mesh", mesh_file], args("/a.ini", {"5338", "5339"}, False)),
            ("d", ["--check-land-peaks", "--config", "/a.ini"], args("/a.ini", None, True)),
        )
        for label, argv, want in cases:
            with self.subTest(label):
                self.assertEqual(self.assert_returns(merge_peaks._parse_args, argv), want)
        with self.subTest("e"):
            self.addCleanup(os.chdir, os.getcwd())  # 後始末は逆順なので、<tmp> を消す前に戻る
            os.chdir(tmp)
            out = self.assert_stops(
                merge_peaks._parse_args,
                (["--mesh", "--x", "--config", "/a.ini"],),
                2,
                f"--mesh のファイルが無い: {os.path.join(os.getcwd(), '--x')}",
                MESH_ACTION,
            )
            self.assertEqual(out, "")

    def test_ut_merge_peaks_004(self):  # trace: UT-merge_peaks-004
        def unknown(arg):
            return f"merge_peaks の知らない引数: {arg}", MA1_ACTION

        def missing(option):
            return f"{option} の値が無い", f"{option} の後に値を渡す"

        def twice(option):
            return f"{option} を 2 回渡した", f"{option} は 1 回だけ渡す"

        def relative(value):
            return f"--config のパスが絶対パスでない: {value}", "--config に設定ファイルの絶対パスを渡す"

        no_config = ("--config が無い", "--config と設定ファイルの絶対パスを渡す")
        ma6 = (
            "--mesh は --check-land-peaks と一緒に使えない",
            "陸地最高峰リストだけを確かめるときは --mesh を渡さない",
        )
        cases = (
            ("a", [], no_config),
            ("b", ["--config"], missing("--config")),
            ("c", ["--config", "a.ini"], relative("a.ini")),
            ("d", ["--config", "/a", "--config", "/b"], twice("--config")),
            ("e", ["--config", "/a", "--help"], unknown("--help")),
            ("f", ["--config=/a"], unknown("--config=/a")),
            ("g", ["--config", "/a", "--check-land-peaks=x"], unknown("--check-land-peaks=x")),
            ("h", ["--config", "/a", "--check-land-peaks", "--mesh", "5338"], ma6),
            ("i", ["--config", "/a", "--mesh", ""], ("--mesh の値が空", MESH_ACTION)),
            ("j", ["--config", "/a", "x"], unknown("x")),
            ("k", ["--check-land-peaks", "--check-land-peaks", "--config", "/a"], twice("--check-land-peaks")),
            ("l", ["--config", ""], relative("''")),
            ("m", ["--config", "/a", "--n", "3"], unknown("--n")),
            ("n", ["--config", "/a", "--"], unknown("--")),
            ("o", ["--config", "/a", ""], unknown("''")),
            ("p", ["--config", "/a", "--config"], twice("--config")),
        )
        for label, argv, (what, action) in cases:
            with self.subTest(label):
                out = self.assert_stops(merge_peaks._parse_args, (argv,), 2, what, action)
                self.assertEqual(out, "")


class CheckCrossTest(SameProcessTest):
    def test_ut_merge_peaks_005(self):  # trace: UT-merge_peaks-005
        for label, primary in (("a", 150), ("b", 149), ("c", None)):
            with self.subTest(label):
                tmp = make_tmp(self)
                text = f"[paths]\ndata_dir = {tmp}/data\n"
                if primary is not None:
                    text += f"[analysis]\nprominence_primary_m = {primary}\n"
                path = write_file(os.path.join(tmp, "c.ini"), text)
                config = self.assert_returns(common.load_config, path, merge_peaks._CONFIG_KEYS_USED, ("data_dir",))
                if label != "a":
                    self.assertIsNone(self.assert_returns(merge_peaks._check_cross, config))
                    continue
                out = self.assert_stops(
                    merge_peaks._check_cross,
                    (config,),
                    2,
                    "プロミネンス一次フィルタ閾値が最終フィルタ閾値以上: "
                    "[analysis] prominence_primary_m = 150（ファイル）、"
                    f"[merge] prominence_final_m = 150（デフォルト）（{path}）",
                    "[analysis] prominence_primary_m を [merge] prominence_final_m より小さくする"
                    "（100 以上 150 未満の整数）",
                )
                self.assertEqual(out, "")


class ReadLandPeaksTest(SameProcessTest):
    def test_ut_merge_peaks_006(self):  # trace: UT-merge_peaks-006
        peak = merge_peaks.LandPeak
        cases = (
            (
                "a",
                b"\xef\xbb\xbf"
                + "name,peak_lat,peak_lon\n\n試験峰,35.36058364,138.72739077\n\n"
                "試験峰2,35.36023365,138.72739077\n".encode(),
                lambda p: [
                    peak("試験峰", "35.36058364", "138.72739077", 3, p),
                    peak("試験峰2", "35.36023365", "138.72739077", 5, p),
                ],
                2,
            ),
            ("b", b"name,peak_lat,peak_lon\n", lambda p: [], 0),
            (
                "c",
                "\nname,peak_lat,peak_lon\n試験峰,35.36058364,138.72739077".encode(),
                lambda p: [peak("試験峰", "35.36058364", "138.72739077", 3, p)],
                1,
            ),
        )
        for label, data, want, count in cases:
            with self.subTest(label):
                merge_peaks._land_count = None
                path = write_file(os.path.join(make_tmp(self), "land.csv"), data)
                self.assertEqual(self.assert_returns(merge_peaks.read_land_peaks, path), want(path))
                self.assertEqual(merge_peaks._land_count, count)

    def test_ut_merge_peaks_007(self):  # trace: UT-merge_peaks-007
        def after_header(row):
            return ("name,peak_lat,peak_lon\n" + row).encode()

        def lp3(detail):
            return (
                lambda p: f"陸地最高峰リストの書式が違う: {p}: {detail}",
                lambda p: f"{p} を name,peak_lat,peak_lon の見出しと 1 行 1 件の形に直してから、{RERUN}",
            )

        def lp2(reason):
            return (
                lambda p: f"陸地最高峰リストを読めない: {p}: {reason}",
                lambda p: f"{p} の読み取りの権限と、UTF-8 で保存されていることを確かめてから、{RERUN}",
            )

        lp1 = (lambda p: f"陸地最高峰リストが無い: {p}", lambda p: f"{p} を置いてから、{RERUN}")
        cases = (
            ("a", "missing", lp1),
            ("b", "directory", lp2("Is a directory")),
            ("c", b"\xff\xfe", lp2("UTF-8 として読めない")),
            ("d", b"", lp3("見出しの行が無い")),
            ("e", b"name,lat,lon\n", lp3("見出しの行が name,peak_lat,peak_lon でない: name,lat,lon")),
            ("f", after_header("試験峰,35.36058364\n"), lp3("2 行目の列の数が 2 で 3 でない")),
            ("g", after_header(",35.36058364,138.72739077\n"), lp3("2 行目の name が空")),
            ("h", after_header("試験峰,NaN,138.72739077\n"), lp3("2 行目の peak_lat が 座標として読めない: NaN")),
            (
                "i",
                after_header("試験峰,35.36058364,180.00000000\n"),
                lp3("2 行目の peak_lon が 座標として読めない: 180.00000000"),
            ),
            (
                "j",
                after_header("試験峰, 35.36058364,138.72739077\n"),
                lp3("2 行目の peak_lat が 座標として読めない:  35.36058364"),
            ),
            (
                "k",
                after_header('"試験峰,35.36058364,138.72739077\n'),
                lp3("2 行目を CSV として読めない: unexpected end of data"),
            ),
            ("l", after_header("試験峰,35.36058364,138.72739077,x\n"), lp3("2 行目の列の数が 4 で 3 でない")),
            ("m", b"\n\n", lp3("見出しの行が無い")),
        )
        for label, content, (what, action) in cases:
            with self.subTest(label):
                tmp = make_tmp(self)
                path = os.path.join(tmp, "land.csv")
                if content == "directory":
                    path = tmp
                elif content != "missing":
                    write_file(path, content)
                self.assert_stops(merge_peaks.read_land_peaks, (path,), 1, what(path), action(path))


class ReadTargetMeshesTest(SameProcessTest):
    def test_ut_merge_peaks_008(self):  # trace: UT-merge_peaks-008
        tmp = make_tmp(self)
        japan = write_file(os.path.join(tmp, "japan.txt"), "5337\n5338\n5339\n5438\n")
        excluded = write_file(os.path.join(tmp, "nt.txt"), "5438\n")
        missing = os.path.join(tmp, "none.txt")
        broken = write_file(os.path.join(tmp, "broken.txt"), "54x8\n")
        directory = os.path.join(tmp, "dir")
        os.mkdir(directory)
        japan_missing = os.path.join(tmp, "japan_none.txt")
        excluded_guidance = (
            "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、"
            "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す。"
            "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
            "venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動して正常に終えてから、"
            "venv/bin/python3 scripts/fetch_tiles.py を起動し"
            "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、"
            "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"
        )
        japan_guidance = (
            "日本全土1次メッシュコードリスト params/mesh_list_japan.txt をソースツリーの版に戻し、"
            "venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動して正常に終えてから、"
            "venv/bin/python3 scripts/fetch_tiles.py を起動し"
            "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、"
            "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"
        )
        excluded_guidance_with_config = (
            "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、"
            "scripts/run_pipeline.sh --config /c.ini を --phase なしで起動して、フェーズ2 から通しでやり直す。"
            "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
            "venv/bin/python3 scripts/preprocess_boundaries.py --config /c.ini --rebuild を起動して正常に終えてから、"
            "venv/bin/python3 scripts/fetch_tiles.py --config /c.ini を起動し"
            "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、"
            "scripts/run_pipeline.sh --config /c.ini を --phase なしで起動して、フェーズ2 から通しでやり直す"
        )
        with self.subTest("a"):
            got = self.assert_returns(merge_peaks.read_target_meshes, japan, excluded)
            self.assertEqual(got, {"5337", "5338", "5339"})
        cases = (
            ("b", japan, missing, f"メッシュコードのリストが無い: {missing}", excluded_guidance),
            (
                "c",
                japan,
                broken,
                f"メッシュコードのリストの 1 行目が 4 桁の数字でない: {broken}: 54x8",
                excluded_guidance,
            ),
            (
                "d",
                japan,
                directory,
                f"メッシュコードのリストを読めない: {directory}: Is a directory",
                excluded_guidance,
            ),
            ("e", japan_missing, excluded, f"メッシュコードのリストが無い: {japan_missing}", japan_guidance),
        )
        for label, japan_path, nt_path, what, action in cases:
            with self.subTest(label):
                self.assert_stops(merge_peaks.read_target_meshes, (japan_path, nt_path), 1, what, action)
        with self.subTest("f"):
            merge_peaks._config_opt = " --config /c.ini"
            self.addCleanup(setattr, merge_peaks, "_config_opt", "")
            self.assert_stops(
                merge_peaks.read_target_meshes,
                (japan, missing),
                1,
                f"メッシュコードのリストが無い: {missing}",
                excluded_guidance_with_config,
            )


class SelectPeakCsvFilesTest(SameProcessTest):
    def test_ut_merge_peaks_009(self):  # trace: UT-merge_peaks-009
        tmp = make_tmp(self)
        csv_dir = os.path.join(tmp, "csv")
        os.mkdir(csv_dir)
        for name in (
            "3-5338.csv",
            "3-5339.csv",
            "4-5338-NW.csv",
            "5338.csv",
            "3-5338-old.csv",
            "7-5338-NW.csv",
            "3-5338.CSV",
        ):
            write_file(os.path.join(csv_dir, name), PEAK_HEADER + "\n")
        for name in ("3-5338.meshset", "3-5338.geojson", "3-5340.csv.tmp"):
            write_file(os.path.join(csv_dir, name), "x")
        peak_file = merge_peaks.PeakFile
        skipped = [f"{csv_dir}/3-5338-old.csv", f"{csv_dir}/5338.csv", f"{csv_dir}/7-5338-NW.csv"]
        with self.subTest("a"):
            got = self.assert_returns(merge_peaks.select_peak_csv_files, csv_dir, None)
            files = [
                peak_file(f"{csv_dir}/3-5338.csv", "3-5338", True),
                peak_file(f"{csv_dir}/3-5339.csv", "3-5339", True),
                peak_file(f"{csv_dir}/4-5338-NW.csv", "4-5338-NW", False),
            ]
            self.assertEqual(got, (files, skipped, []))
        with self.subTest("b"):
            got = self.assert_returns(merge_peaks.select_peak_csv_files, csv_dir, {"5338", "5340"})
            self.assertEqual(got, ([peak_file(f"{csv_dir}/3-5338.csv", "3-5338", True)], skipped, ["5340"]))
        with self.subTest("c"):
            got = self.assert_returns(merge_peaks.select_peak_csv_files, os.path.join(tmp, "none"), None)
            self.assertEqual(got, ([], [], []))
        with self.subTest("d"):
            not_dir = f"{csv_dir}/5338.csv"
            self.assert_stops(
                merge_peaks.select_peak_csv_files,
                (not_dir, None),
                1,
                f"per-mesh CSV を読めない: {not_dir}: Not a directory",
                f"{not_dir} の権限を確かめてから、{REDO}",
            )
        with self.subTest("e"):
            os.makedirs(os.path.join(tmp, "real", "child"))
            os.symlink(os.path.join(tmp, "real", "child"), os.path.join(tmp, "link"))
            os.mkdir(os.path.join(tmp, "real", "csv2"))
            write_file(os.path.join(tmp, "real", "csv2", "3-5437.csv"), PEAK_HEADER + "\n")
            got = self.assert_returns(
                merge_peaks.select_peak_csv_files, os.path.join(tmp, "link", "..", "csv2"), None
            )
            self.assertEqual(got, ([peak_file(f"{tmp}/link/../csv2/3-5437.csv", "3-5437", True)], [], []))


def place_input(test: unittest.TestCase, kind: str, name: str, content: str) -> str:
    """UT 1.2「入力ファイルの開き方の置き方」の 4 つの置き方。呼ぶごとに <tmp> を作り直し、渡すパスを返す。"""
    tmp = make_tmp(test)
    if kind == "permission":
        locked = os.path.join(tmp, "locked")
        os.mkdir(locked)
        path = write_file(os.path.join(locked, name), content)
        os.chmod(locked, 0o000)
        test.addCleanup(os.chmod, locked, 0o755)  # 後始末は逆順なので、<tmp> を消す前に戻る
        return path
    if kind == "pipe":
        path = os.path.join(tmp, name)
        os.mkfifo(path)
        return path
    if kind == "enotdir":
        write_file(os.path.join(tmp, "plain"), "plain")
        return os.path.join(tmp, "plain", name)
    if kind == "link":
        os.mkdir(os.path.join(tmp, "real"))
        real = write_file(os.path.join(tmp, "real", name), content)
        path = os.path.join(tmp, name)
        os.symlink(real, path)
        return path
    raise ValueError(kind)


def kill_group(proc: subprocess.Popen) -> str:
    """子のプロセスグループに SIGKILL を送る。送れなければ pid に送り、不合格の理由に足す文を返す。"""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as e:
        proc.kill()
        return f"。グループへの送信が失敗した（{e}）"
    return ""


def reap(proc: subprocess.Popen) -> None:
    """後始末: 子が残っていたらグループごと止めて回収する。"""
    if proc.poll() is None:
        kill_group(proc)
    proc.stdout.close()
    proc.stderr.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=RECOVER_LIMIT)


def run_child(test: unittest.TestCase, program: str) -> tuple[int, str, str]:
    """UT 1.2「子で関数を呼ぶ形」と「待ちの上限」。(終了コード, 標準出力, 標準エラー出力) を返す。"""
    deadline = time.monotonic() + CHILD_LIMIT
    proc = subprocess.Popen(
        [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r})\n{program}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        process_group=0,
    )
    test.addCleanup(reap, proc)
    try:
        out, err = proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        recover = time.monotonic() + RECOVER_LIMIT
        note = "子が上限の時間内に終わらなかった" + kill_group(proc)
        try:
            proc.communicate(timeout=max(0.0, recover - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.stdout.close()
            proc.stderr.close()
            try:
                proc.wait(timeout=max(0.0, recover - time.monotonic()))
            except subprocess.TimeoutExpired:
                note += f"。子 {proc.pid} を回収できなかった"
        test.fail(note)
    return proc.returncode, out.decode("utf-8"), err.decode("utf-8")


class OpenInputTest(unittest.TestCase):
    def read_land_in_child(self, path):
        """子で read_land_peaks を呼ぶ。戻れば LandPeak のフィールドを標準出力に JSON で書く。"""
        program = f"""
import dataclasses
import json
import merge_peaks
rows = merge_peaks.read_land_peaks({path!r})
print(json.dumps([dataclasses.asdict(r) for r in rows]))
"""
        return run_child(self, program)

    def test_ut_merge_peaks_028(self):  # trace: UT-merge_peaks-028
        content = "name,peak_lat,peak_lon\n試験峰,35.36058364,138.72739077\n"
        for label, kind in (("a", "permission"), ("b", "pipe"), ("c", "enotdir"), ("d", "link")):
            with self.subTest(label, func="read_land_peaks"):
                if kind == "permission" and os.geteuid() == 0:
                    self.skipTest("root は権限の拒否を受けない")
                path = place_input(self, kind, "land_peaks.csv", content)
                code, out, err = self.read_land_in_child(path)
                if kind == "link":
                    self.assertEqual(code, 0, err)
                    want = merge_peaks.LandPeak("試験峰", "35.36058364", "138.72739077", 2, path)
                    self.assertEqual(json.loads(out), [dataclasses.asdict(want)])
                    continue
                if kind == "enotdir":
                    what = f"陸地最高峰リストが無い: {path}"
                    action = f"{path} を置いてから、{RERUN}"
                else:
                    reason = "Permission denied" if kind == "permission" else "通常のファイルでない"
                    what = f"陸地最高峰リストを読めない: {path}: {reason}"
                    action = f"{path} の読み取りの権限と、UTF-8 で保存されていることを確かめてから、{RERUN}"
                self.assertEqual(code, 1, err)
                self.assertEqual(err, f"ERROR: {what}\n対処: {action}\n")


if __name__ == "__main__":
    unittest.main()
