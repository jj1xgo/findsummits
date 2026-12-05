"""findsummits の共通部品（LLD 2.1）。標準ライブラリだけを使う。"""

# trace: LLD-common

import atexit
import errno
import fcntl
import math
import os
import re
import shlex
import signal
import stat
import sys
import time
import traceback
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import IO, NamedTuple, NoReturn, TextIO

# 終了コード（HLD 2.5.1）
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_UNRESOLVED = 3
EXIT_DEFECT = 4

# ファイルの名前（LLD 2.3。bash の run_pipeline と同じ値）
_LOCK_NAME = 'findsummits.lock'
_FETCH_RECORD_NAME = 'fetch_complete.txt'

# ソースツリーのパス
_SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG_PATH = os.path.join(_SOURCE_ROOT, 'params', 'config.ini')
_EXAMPLE_CONFIG_PATH = os.path.join(_SOURCE_ROOT, 'params', 'config.ini.example')


@dataclass(frozen=True)
class ConfigValue:
    """設定の 1 つの値。value は None なら未設定。from_file はファイルに書いてあった値かどうか。"""

    value: int | str | None
    from_file: bool


@dataclass(frozen=True)
class Config:
    """load_config の結果。path は設定ファイルの絶対パス。"""

    path: str
    values: dict[str, ConfigValue]


@dataclass(frozen=True)
class StartTime:
    """プログラムの起動の時刻。wall は時差付きのローカル時刻、mono は所要時間を測る単調時計。"""

    wall: datetime
    mono: float

    @classmethod
    def now(cls) -> 'StartTime':
        return cls(wall=datetime.now().astimezone(), mono=time.monotonic())


class LogWriteError(BaseException):
    """ログファイルに書けなくなった。Exception・OSError の子にしない（呼ぶ側の except に捕まらないため）。"""

    def __init__(self, path: str):
        super().__init__(path)
        self.path = path


class SignalStop(BaseException):
    """SIGINT・SIGTERM を受けた。"""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


class _KeySpec(NamedTuple):
    """設定のキーの表の 1 行（LLD 2.1.2）。

    kind は 'path'・'int'・'email'・'alpha'。minimum・maximum は整数の範囲（None は下限・上限なし）。
    default が _DEFAULT_LOG_DIR のときは data_dir の値から求める（load_config）。
    """

    section: str
    key: str
    kind: str
    default: int | str | None
    range_text: str
    minimum: int | None = None
    maximum: int | None = None


_DEFAULT_LOG_DIR = '<data_dir>/logs'
_CF2_ACTION = 'ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる'

_CONFIG_KEYS: tuple[_KeySpec, ...] = (
    _KeySpec('paths', 'data_dir', 'path', None, '絶対パス'),
    _KeySpec('paths', 'log_dir', 'path', _DEFAULT_LOG_DIR, '絶対パス'),
    _KeySpec('fetch', 'max_parallel', 'int', 8, '1 以上 16 以下の整数', 1, 16),
    _KeySpec('fetch', 'interval_ms', 'int', 0, '0 以上 5000 以下の整数', 0, 5000),
    _KeySpec(
        'fetch',
        'user_agent_email',
        'email',
        None,
        '空でなく、@ を含み、( ) を含まない、空白と制御文字を除く ASCII の字（U+0021〜U+007E）だけの'
        '連絡先のメールアドレス',
    ),
    _KeySpec('analysis', 'prominence_primary_m', 'int', 130, '100 以上の整数（18 桁まで）', 100, None),
    _KeySpec('analysis', 'activation_zone_drop_m', 'int', 25, '25', 25, 25),
    _KeySpec('analysis', 'delete_zone_max_drop_m', 'int', 250, '200 以上 300 以下の整数', 200, 300),
    _KeySpec('merge', 'prominence_final_m', 'int', 150, '150', 150, 150),
    _KeySpec('match', 'sota_geojson_version', 'int', None, '1 以上の整数（18 桁まで）', 1, None),
    _KeySpec('match', 'provisional_code_max_prefix', 'alpha', 'A', 'A〜Z の英大文字 1 字'),
    _KeySpec('match', 'unmatched_summit_threshold', 'int', 10, '0 以上の整数（18 桁まで）', 0, None),
)

CONFIG_KEY_NAMES: tuple[str, ...] = tuple(spec.key for spec in _CONFIG_KEYS)


def fetch_record_path(data_dir: str) -> str:
    """取得完了の記録のパスを返す。ファイルの有無は見ない。"""
    return os.path.join(data_dir, 'tiles', _FETCH_RECORD_NAME)


def mesh_to_latlon(mesh: str) -> tuple[tuple[float, float], tuple[float, float]]:
    """1 次メッシュコードを ((南端の緯度, 西端の経度), (北端の緯度, 東端の経度)) にする。範囲は見ない。"""
    if not re.fullmatch(r'[0-9]{4}', mesh):
        raise ValueError(f'メッシュコードは数字 4 字: {mesh!r}')
    aa = int(mesh[:2])
    bb = int(mesh[2:])
    south = (2 * aa) / 3
    north = (2 * (aa + 1)) / 3
    west = float(100 + bb)
    east = float(101 + bb)
    return (south, west), (north, east)


def latlon_to_tile(lat: float, lon: float, z: int) -> tuple[int, int]:
    """緯度経度を XYZ タイル番号 (x, y) にする。引数は検査しない。"""
    n = float(2**z)
    x = math.floor(((lon + 180) / 360) * n)
    r = (lat * math.pi) / 180
    y = math.floor(((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2) * n)
    return x, y


@dataclass
class _State:
    """モジュールの状態（LLD 2.1.2）。_state という 1 つのインスタンスで持つ。"""

    file: TextIO | None = None  # ログファイル
    path: str | None = None  # ログファイルの絶対パス
    program: str = ''
    start: StartTime | None = None
    broken: bool = False  # ログファイルに書けなくなった
    exit_code: int | None = None  # 記録した終了コード
    signum: int | None = None  # 受けたシグナル（_on_signal の 1 回目で入れる）
    lock_fd: int | None = None  # ロックファイルの記述子（閉じないために持つ）


_state = _State()
_real_exit = sys.exit  # start_log が sys.exit を差し替える前の関数


def _screen(stream: TextIO, text: str) -> None:
    """画面へ書いて flush する。OSError・ValueError は呼ぶ側へ伝える。"""
    stream.write(text)
    stream.flush()


def _screen_quiet(stream: TextIO, text: str) -> None:
    """画面へ書いて flush する。出せなくても（OSError・ValueError）無視する。"""
    try:
        _screen(stream, text)
    except (OSError, ValueError):
        pass


def _emit(lines: list[str], stream: TextIO, ignore_screen_errors: bool = False) -> None:
    """渡された全行を、改行で分けてから画面（stream）へ時刻なしで出して flush し、続けてログファイルへ時刻付きで書く。

    ログファイルに書けなければ broken にして G5 を標準エラー出力にだけ出し、LogWriteError を上げる。
    ignore_screen_errors が真なら、画面の OSError・ValueError を無視してログファイルへ進む。
    """
    split = [part for line in lines for part in line.split('\n')]
    try:
        _screen(stream, ''.join(f'{line}\n' for line in split))
    except (OSError, ValueError):
        if not ignore_screen_errors:
            raise
    if _state.file is None or _state.broken:
        return
    stamp = datetime.now().astimezone().isoformat(timespec='seconds')
    try:
        _state.file.write(''.join(f'{stamp} {line}\n' for line in split))
        _state.file.flush()
    except OSError as e:
        _state.broken = True
        path = _state.path or ''
        _screen_quiet(
            sys.stderr,
            f'ERROR: ログファイルに書けなくなった: {path}: {e.strerror or e}\n'
            '対処: ディスクの空きとログファイルの権限を確かめてから起動し直す\n',
        )
        raise LogWriteError(path) from e


def log_info(message: str) -> None:
    """message を標準出力に出す（改行があれば、分けたそれぞれが 1 行）。ログに書けなくなった後は何も出さない。"""
    if _state.broken:
        return
    _emit([message], sys.stdout)


def log_warning(what: str, action: str) -> None:
    """`WARNING: {what}` と `対処: {action}` を標準エラー出力に出す。"""
    _emit([f'WARNING: {what}', f'対処: {action}'], sys.stderr)


def log_error(what: str, action: str) -> None:
    """`ERROR: {what}` と `対処: {action}` を標準エラー出力に出す。"""
    _emit([f'ERROR: {what}', f'対処: {action}'], sys.stderr)


def _open_input(path: str, mode: str, **kwargs) -> IO:
    """ローカルの入力ファイルを開く（LLD 2.3「入力ファイルの開き方」の 3・4）。呼ぶ側は with で閉じる。

    名前付きパイプでも待たないよう O_NONBLOCK で開き、fstat で種類を見る。ディレクトリと通常のファイルでない
    ものは、記述子を閉じてから IsADirectoryError・OSError(EINVAL) を上げる。
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    if stat.S_ISDIR(st.st_mode):
        os.close(fd)
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, '通常のファイルでない', path)
    try:
        return os.fdopen(fd, mode, **kwargs)
    except BaseException:
        # fdopen が記述子を引き取る前に失敗したときの後始末。引き取った後の失敗なら既に閉じている。
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _parse_ini(data: bytes) -> tuple[list[tuple[str, list[tuple[str, str]]]], tuple[str, str] | None]:
    """設定ファイルのバイト列を、節の名前と（キー, 値）の並びをファイルの順に並べたリストに読む（LLD 2.1.3）。

    止まらず、メッセージも出さない。誤りがなければ (リスト, None)、あれば ([], (記号, reason))。
    """
    if data.startswith(b'\xef\xbb\xbf'):
        data = data[3:]
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return [], ('CF2', 'UTF-8 として読めない')
    if '\x00' in text:
        return [], ('CF3', 'NUL の文字がある')
    sections: list[tuple[str, list[tuple[str, str]]]] = []
    for line_no, raw in enumerate(text.split('\n'), start=1):
        line = raw[:-1] if raw.endswith('\r') else raw
        line = line.strip(' \t')
        if line == '' or line[0] in '#;':
            continue
        if line.startswith('['):
            name = line[1:-1]
            if not (line.endswith(']') and len(line) >= 3 and '[' not in name and ']' not in name):
                return [], ('CF3', f'{line_no} 行目が節の見出しの形でない: {line}')
            if any(existing == name for existing, _ in sections):
                return [], ('CF3', f'{line_no} 行目で節 [{name}] が 2 回目')
            sections.append((name, []))
            continue
        if not sections:
            return [], ('CF3', f'{line_no} 行目のキーが節の見出しより前にある: {line}')
        if '=' not in line:
            return [], ('CF3', f'{line_no} 行目に = が無い: {line}')
        key, _, value = line.partition('=')
        key = key.strip(' \t')
        value = value.strip(' \t')
        if key == '':
            return [], ('CF3', f'{line_no} 行目のキーの名前が空: {line}')
        section_name, pairs = sections[-1]
        if any(existing == key for existing, _ in pairs):
            return [], ('CF3', f'{line_no} 行目でキー {key} が [{section_name}] に 2 回目')
        pairs.append((key, value))
    return sections, None


def _show_value(value: str) -> str:
    """CF6 の `{value}`。ファイルに書いたままだが、制御文字（U+0000〜U+001F と U+007F）は `\\xNN` にする。"""
    return re.sub(r'[\x00-\x1f\x7f]', lambda m: f'\\x{ord(m.group()):02x}', value)


def _check_value(spec: _KeySpec, value: str) -> int | str | None:
    """設定値を型と範囲の判定に掛ける（LLD 2.1.2）。合えば判定後の値、合わなければ None。"""
    if spec.kind == 'path':
        return value if value != '' and os.path.isabs(value) else None
    if spec.kind == 'int':
        if not re.fullmatch(r'[0-9]+', value):
            return None
        digits = value.lstrip('0') or '0'
        if len(digits) > 18:
            return None
        number = int(digits)
        if spec.minimum is not None and number < spec.minimum:
            return None
        if spec.maximum is not None and number > spec.maximum:
            return None
        return number
    if spec.kind == 'email':
        ok = value != '' and '@' in value and all('!' <= c <= '~' and c not in '()' for c in value)
        return value if ok else None
    if spec.kind == 'alpha':
        return value if re.fullmatch(r'[A-Z]', value) else None
    raise AssertionError(spec.kind)


def load_config(config_path: str, keys: Collection[str], required: Collection[str]) -> Config:
    """設定ファイルを読み、keys のキーの値を Config にして返す。誤りは全部出してから sys.exit(EXIT_USAGE)。"""
    if 'data_dir' not in keys or 'log_dir' not in keys or 'data_dir' not in required:
        raise ValueError('keys に data_dir と log_dir、required に data_dir が要る')
    unknown = [name for name in keys if name not in CONFIG_KEY_NAMES]
    if unknown:
        raise ValueError(f'keys に表に無い名前がある: {unknown}')
    outside = [name for name in required if name not in keys]
    if outside:
        raise ValueError(f'required に keys に無い名前がある: {outside}')
    path = os.path.abspath(config_path)
    try:
        with _open_input(path, 'rb') as f:
            data = f.read()
    except (FileNotFoundError, NotADirectoryError):
        if path == DEFAULT_CONFIG_PATH:
            action = f'{_EXAMPLE_CONFIG_PATH} を複製して {path} を作り、data_dir と user_agent_email を書く'
        else:
            action = '--config に渡したパスを確かめる'
        log_error(f'設定ファイルが無い: {path}', action)
        sys.exit(EXIT_USAGE)
    except OSError as e:
        log_error(f'設定ファイルを読めない: {path}: {e.strerror or e}', _CF2_ACTION)
        sys.exit(EXIT_USAGE)
    sections, error = _parse_ini(data)
    if error is not None:
        code, reason = error
        if code == 'CF2':
            log_error(f'設定ファイルを読めない: {path}: {reason}', _CF2_ACTION)
        else:
            log_error(
                f'設定ファイルを INI として読めない: {path}: {reason}',
                f'{_EXAMPLE_CONFIG_PATH} と見比べて、節の見出しとキーの書き方を直す',
            )
        sys.exit(EXIT_USAGE)
    known_sections = list(dict.fromkeys(spec.section for spec in _CONFIG_KEYS))
    file_values = {name: dict(pairs) for name, pairs in sections}
    errors: list[tuple[str, str]] = []
    for name, pairs in sections:
        if name not in known_sections:
            errors.append(
                (
                    f'設定ファイルに知らない節がある: [{name}]（{path}）',
                    '節の名前を確かめる。使える節は ' + '・'.join(known_sections),
                )
            )
            continue
        section_keys = [spec.key for spec in _CONFIG_KEYS if spec.section == name]
        for key, _ in pairs:
            if key not in section_keys:
                errors.append(
                    (
                        f'設定ファイルに知らないキーがある: [{name}] {key}（{path}）',
                        f'キーの名前と節を確かめる。[{name}] に置けるキーは ' + '・'.join(section_keys),
                    )
                )
    checked: dict[str, int | str] = {}
    for spec in _CONFIG_KEYS:
        if spec.key not in keys or spec.key not in file_values.get(spec.section, {}):
            continue
        raw = file_values[spec.section][spec.key]
        value = _check_value(spec, raw)
        if value is None:
            errors.append(
                (
                    f'設定値が許容範囲の外にある: [{spec.section}] {spec.key} = {_show_value(raw)}（{path}）',
                    f'次の範囲にする: {spec.range_text}',
                )
            )
        else:
            checked[spec.key] = value
    for spec in _CONFIG_KEYS:
        if spec.key in required and spec.key not in file_values.get(spec.section, {}):
            errors.append(
                (
                    f'必須の設定が無い: [{spec.section}] {spec.key}（{path}）',
                    f'[{spec.section}] に {spec.key} を書く（{spec.range_text}）',
                )
            )
    if errors:
        for what, action in errors:
            log_error(what, action)
        sys.exit(EXIT_USAGE)
    values: dict[str, ConfigValue] = {}
    for spec in _CONFIG_KEYS:
        if spec.key not in keys:
            continue
        if spec.key in checked:
            values[spec.key] = ConfigValue(checked[spec.key], True)
        elif spec.default == _DEFAULT_LOG_DIR:
            values[spec.key] = ConfigValue(os.path.join(str(checked['data_dir']), 'logs'), False)
        else:
            values[spec.key] = ConfigValue(spec.default, False)
    return Config(path, values)


def _quote_args(argv: Sequence[str]) -> str:
    """起動の引数を、切れ目と中身が読み取れる形で 1 行にする（LLD 2.2 の引用の決まり。shlex.join と同じ）。"""
    return shlex.join(argv)


def _config_lines(config: Config) -> list[str]:
    """L2 の行（設定ファイルと、設定値を _CONFIG_KEYS の順に）。"""
    lines = [f'設定ファイル: {config.path}']
    for spec in _CONFIG_KEYS:
        if spec.key not in config.values:
            continue
        item = config.values[spec.key]
        shown = '未設定' if item.value is None else str(item.value)
        source = 'ファイル' if item.from_file and item.value is not None else 'デフォルト'
        lines.append(f'設定: [{spec.section}] {spec.key} = {shown}（{source}）')
    return lines


def start_log(log_dir: str, config: Config, program: str, argv: Sequence[str], start: StartTime) -> None:
    """ログファイルを作り、始まりの行を出し、終わりの行と例外の扱いを取り付ける（LLD 2.1.3）。"""
    global _real_exit
    if _state.file is not None:
        raise RuntimeError('start_log は 1 回しか呼べない')
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError as e:
        _log_output_error(log_dir, e, config)
    path = os.path.join(log_dir, f'{program}_{start.wall:%Y%m%dT%H%M%S}_{os.getpid()}.log')
    try:
        file = open(path, 'x', encoding='utf-8', newline='\n')
    except FileExistsError:
        log_error(f'同じ名前のログファイルが既にある: {path}', '1 秒以上おいて起動し直す')
        sys.exit(EXIT_ERROR)
    except OSError as e:
        _log_output_error(path, e, config)
    _state.file = file
    _state.path = path
    _state.program = program
    _state.start = start
    atexit.register(_finish_log)
    _real_exit = sys.exit
    sys.exit = _exit
    sys.excepthook = _excepthook
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    head = f'開始: {program}' + (f' {_quote_args(argv)}' if argv else '')
    _emit([head, *_config_lines(config)], sys.stdout)


def _log_output_error(path: str, error: OSError, config: Config) -> NoReturn:
    """G3（ログの出力先を用意できない）を出して EXIT_ERROR で止まる。"""
    log_error(
        f'ログの出力先を用意できない: {path}: {error.strerror or error}',
        f'設定ファイル {config.path} の log_dir と、ディレクトリの権限を確かめてから起動し直す',
    )
    sys.exit(EXIT_ERROR)


def _exit(code=None) -> NoReturn:
    """sys.exit の差し替え。終了コードを記録してから、差し替える前の sys.exit を呼ぶ。"""
    if code is None:
        _state.exit_code = 0
    elif isinstance(code, int):
        _state.exit_code = code
    else:
        _state.exit_code = 1
    _real_exit(code)


def _flush_quiet() -> None:
    """標準出力と標準エラー出力をこの順に flush する。出せなくても無視する。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass


def _finish_log() -> None:
    """終わりの行（L3）をログファイルと標準出力に出して閉じる（atexit から呼ばれる。LLD 2.1.3）。"""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if _state.broken:
        _flush_quiet()
        os._exit(EXIT_ERROR)
    assert _state.start is not None and _state.file is not None
    signum = _state.signum
    if signum is not None:
        code = 128 + signum
    else:
        code = _state.exit_code if _state.exit_code is not None else 0
    end = datetime.now().astimezone().isoformat(timespec='seconds')
    seconds = time.monotonic() - _state.start.mono
    how = f'（{signal.Signals(signum).name} を受けて止まった）' if signum is not None else ''
    text = f'終了: 終了コード {code}{how}、終了時刻 {end}、所要時間 {seconds:.3f} 秒'
    try:
        _state.file.write(f'{end} {text}\n')
        _state.file.flush()
        _state.file.close()
    except OSError as e:
        _screen_quiet(
            sys.stderr,
            f'ERROR: ログファイルに終わりの行を書けなかった: {_state.path}: {e.strerror or e}\n'
            '対処: ディスクの空きとログファイルの権限を確かめる。'
            '終了コード 1 はログが欠けたことを示し、書き終えた成果物は消していない\n',
        )
        _flush_quiet()
        os._exit(EXIT_ERROR)
    _screen_quiet(sys.stdout, f'{text}\n')
    if signum is not None:
        _flush_quiet()
        os._exit(code)
    # Python は atexit の後にもう一度 flush し、失敗すると終了コードを 120 にする。出せないものは捨てる先に替える。
    for name in ('stdout', 'stderr'):
        try:
            getattr(sys, name).flush()
        except (OSError, ValueError):
            setattr(sys, name, open(os.devnull, 'w'))  # noqa: SIM115


def _on_signal(signum: int, frame) -> None:
    """SIGINT・SIGTERM のハンドラ。1 回目だけ SignalStop を上げ、2 回目からは何もしない。"""
    if _state.signum is not None:
        return
    _state.signum = signum
    raise SignalStop(signum)


def _excepthook(exc_type, exc, tb) -> None:
    """捕まらなかった例外で止まるとき、終了コードを記録し、必要なら G7 と Traceback を出す。"""
    if issubclass(exc_type, SignalStop):
        _state.exit_code = 128 + exc.signum
        return
    _state.exit_code = EXIT_ERROR
    if issubclass(exc_type, LogWriteError):
        return
    try:
        _emit(
            [
                f'ERROR: 予期しない例外で止まった: {exc_type.__name__}: {exc}',
                '対処: このメッセージと続く Traceback をログファイルから'
                '（ログに書けなかったときは画面から）写して開発者に知らせる',
            ],
            sys.stderr,
            ignore_screen_errors=True,
        )
    except LogWriteError:
        pass
    trace = ''.join(traceback.format_exception(exc_type, exc, tb)).removesuffix('\n')
    try:
        _emit(trace.split('\n'), sys.stderr, ignore_screen_errors=True)
    except LogWriteError:
        pass


_MESH_ACTION = '--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す'
_MESH_LINE_ACTION = '1 行に 4 桁のメッシュコードを 1 つずつ書く。空行と # で始まる行は読まない'


def _parse_mesh_lines(text: str) -> tuple[set[str], int | None, str | None]:
    """メッシュコードの行を読む（LLD 2.1.3）。

    (有効な行の集合, 最初の誤りの行番号, その行の中身)を返す。誤りが無ければ後ろの 2 つは None。
    """
    meshes: set[str] = set()
    for line_no, raw in enumerate(text.split('\n'), start=1):
        line = raw.strip(' \t\r')
        if line == '' or line.startswith('#'):
            continue
        if not re.fullmatch(r'[0-9]{4}', line):
            return meshes, line_no, line
        meshes.add(line)
    return meshes, None, None


def _read_mesh_text(path: str) -> str:
    """メッシュコードのファイルを UTF-8（先頭の BOM は 1 つだけ除く）で読む。"""
    with _open_input(path, 'r', encoding='utf-8-sig', newline='') as f:
        return f.read()


def read_mesh_arg(value: str) -> set[str]:
    """`--mesh` の値（4 桁のメッシュコードか、リストのファイルのパス）を読み、メッシュコードの集合を返す。"""
    if value == '':
        log_error('--mesh の値が空', _MESH_ACTION)
        sys.exit(EXIT_USAGE)
    if re.fullmatch(r'[0-9]{4}', value):
        return {value}
    path = os.path.abspath(value)
    try:
        text = _read_mesh_text(path)
    except (FileNotFoundError, NotADirectoryError):
        log_error(f'--mesh のファイルが無い: {path}', _MESH_ACTION)
        sys.exit(EXIT_USAGE)
    except UnicodeDecodeError:
        log_error(f'--mesh のファイルを読めない: {path}: UTF-8 として読めない', _CF2_ACTION)
        sys.exit(EXIT_USAGE)
    except OSError as e:
        log_error(f'--mesh のファイルを読めない: {path}: {e.strerror or e}', _CF2_ACTION)
        sys.exit(EXIT_USAGE)
    meshes, line_no, line = _parse_mesh_lines(text)
    if line_no is not None:
        log_error(f'--mesh のファイルの {line_no} 行目が 4 桁の数字でない: {path}: {line}', _MESH_LINE_ACTION)
        sys.exit(EXIT_USAGE)
    if not meshes:
        log_error(f'--mesh のファイルにメッシュコードが 1 つも無い: {path}', _MESH_LINE_ACTION)
        sys.exit(EXIT_USAGE)
    return meshes


def read_mesh_list_file(path: str, guidance: str | None) -> set[str]:
    """メッシュコードのリストのファイルを読み、集合を返す。有効な行が無ければ空の集合。誤りは EXIT_ERROR で止まる。

    開くのは渡されたパスのまま（`..` を畳むと、シンボリックリンクの先では別のファイルになる）。
    メッセージには絶対パスを出す。
    """
    shown = os.path.abspath(path)
    action = guidance if guidance is not None else f'ファイル {shown} があり、読み取れることを確かめる'
    try:
        text = _read_mesh_text(path)
    except (FileNotFoundError, NotADirectoryError):
        log_error(f'メッシュコードのリストが無い: {shown}', action)
        sys.exit(EXIT_ERROR)
    except UnicodeDecodeError:
        log_error(f'メッシュコードのリストを読めない: {shown}: UTF-8 として読めない', action)
        sys.exit(EXIT_ERROR)
    except OSError as e:
        log_error(f'メッシュコードのリストを読めない: {shown}: {e.strerror or e}', action)
        sys.exit(EXIT_ERROR)
    meshes, line_no, line = _parse_mesh_lines(text)
    if line_no is not None:
        log_error(f'メッシュコードのリストの {line_no} 行目が 4 桁の数字でない: {shown}: {line}', action)
        sys.exit(EXIT_ERROR)
    return meshes


def _lock_error(lock_path: str, error: OSError) -> NoReturn:
    """G2（ロックファイルを開けないか、ロックを掛けられない）を出して EXIT_ERROR で止まる。"""
    log_error(
        f'ロックファイルを開けないか、ロックを掛けられない: {lock_path}: {error.strerror or error}',
        '設定ファイルの data_dir と、そのディレクトリの書き込みの権限を確かめる',
    )
    sys.exit(EXIT_ERROR)


def acquire_lock(data_dir: str) -> None:
    """データ置き場のロックを取る。取れなければ G1・G2 で EXIT_ERROR。取ったロックはプロセスが終わるまで持つ。"""
    path = os.path.join(data_dir, _LOCK_NAME)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as e:
        _lock_error(path, e)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        log_error(f'同じデータ置き場で別のコマンドが動いている: {path}', '動いているコマンドが終わってから起動し直す')
        sys.exit(EXIT_ERROR)
    except OSError as e:
        os.close(fd)
        _lock_error(path, e)
    _state.lock_fd = fd
