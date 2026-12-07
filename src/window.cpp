// trace: LLD-analyze_terrain_window
#include "window.hpp"

#include "common.hpp"
#include "convert.hpp"

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <dirent.h>
#include <fcntl.h>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

namespace {

// 6.12.3 の同じ名前の内部の関数と同じ形（LLD 2.3 の「入力ファイルの開き方」の 3・5）
bool _read_file(const std::string& path, std::string& data, std::string& reason, bool& missing) {
    missing = false;
    reason.clear();
    data.clear();
    const int fd = open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) {
        const int err = errno;
        missing = err == ENOENT || err == ENOTDIR;
        reason = std::strerror(err);
        return false;
    }
    struct stat st{};
    if (fstat(fd, &st) != 0) {
        const int err = errno;
        close(fd);
        reason = std::strerror(err);
        return false;
    }
    if (S_ISDIR(st.st_mode)) {
        close(fd);
        reason = std::strerror(EISDIR);
        return false;
    }
    if (!S_ISREG(st.st_mode)) {
        close(fd);
        reason = "通常のファイルでない";
        return false;
    }
    std::string buffer(65536, '\0');
    while (true) {
        const ssize_t n = read(fd, buffer.data(), buffer.size());
        if (n > 0) {
            data.append(buffer, 0, static_cast<std::size_t>(n));
        } else if (n == 0) {
            break;
        } else if (errno != EINTR) {
            const int err = errno;
            close(fd);
            reason = std::strerror(err);
            return false;
        }
    }
    close(fd);
    return true;
}

// ---- 引数の検査 ----

bool _is_mesh_code(const std::string& s) {
    return s.size() == 4 && s.find_first_not_of("0123456789") == std::string::npos;
}

bool _is_corner(const std::string& s) {
    return s == "NW" || s == "NE" || s == "SW" || s == "SE";
}

void _check_mesh_code(const std::string& value, const std::string& name) {
    if (!_is_mesh_code(value)) {
        throw std::invalid_argument(name + " が 4 桁の数字でない: " + value);
    }
}

void _check_n(int n, const std::string& function) {
    if (n < 4 || n > 6) {
        throw std::invalid_argument(function + ": n が 4・5・6 でない: " + std::to_string(n));
    }
}

// ---- 窓 ----

// メッシュのコードの pos バイト目からの 2 桁の数
int _two_digits(const std::string& code, std::size_t pos) {
    return 10 * (code[pos] - '0') + (code[pos + 1] - '0');
}

// 緯度の番号 p_from〜p_to と経度の番号 u_from〜u_to（両端を含む）のうち、番号がどちらも 0〜99 の組で、
// meshes にあるコードの集合
std::set<std::string> _window(int p_from, int p_to, int u_from, int u_to, const std::set<std::string>& meshes) {
    std::set<std::string> window;
    for (int p = std::max(p_from, 0); p <= std::min(p_to, 99); ++p) {
        for (int u = std::max(u_from, 0); u <= std::min(u_to, 99); ++u) {
            const std::string code{static_cast<char>('0' + p / 10), static_cast<char>('0' + p % 10),
                                   static_cast<char>('0' + u / 10), static_cast<char>('0' + u % 10)};
            if (meshes.contains(code)) {
                window.insert(code);
            }
        }
    }
    return window;
}

// ---- .meshset ----

[[noreturn]] void _stop(const std::string& what, const std::string& action) {
    log_error(what, action);
    throw ExitRequest(EXIT_ERROR);
}

// LLD 6.3.4 の {redo}
std::string _redo(const std::string& path, int n) {
    return path + " を消してから、scripts/run_pipeline.sh --phase 3 --n " + std::to_string(n) +
           " を起動し直す（.meshset は省略の判定にだけ使うので、消しても解析の結果は変わらない。"
           "設定ファイルを指定して起動したときは、同じ --config を付ける）";
}

// MS2
[[noreturn]] void _stop_format(const std::string& path, const std::string& detail, int n) {
    _stop("省略の判定に使う .meshset の書式が違う: " + path + ": " + detail, _redo(path, n));
}

// MS3
[[noreturn]] void _stop_dir(const std::string& dir, int err, int n) {
    _stop(".meshset の置き場を読めない: " + dir + ": " + std::strerror(err),
          dir + " の権限を確かめてから、scripts/run_pipeline.sh --phase 3 --n " + std::to_string(n) +
              " を起動し直す（設定ファイルを指定して起動したときは、同じ --config を付ける）");
}

// 省略の判定に読む名前: 3-<4 桁>.meshset と <4・5・6>-<target>-<コーナー>.meshset
bool _is_selected(const std::string& name, const std::string& target) {
    const std::string suffix = ".meshset";
    if (!name.ends_with(suffix)) {
        return false;
    }
    const std::string stem = name.substr(0, name.size() - suffix.size());
    if (stem.size() == 6) {
        return stem.starts_with("3-") && _is_mesh_code(stem.substr(2));
    }
    return stem.size() == 9 && (stem[0] == '4' || stem[0] == '5' || stem[0] == '6') && stem[1] == '-' &&
           stem.substr(2, 4) == target && stem[6] == '-' && _is_corner(stem.substr(7));
}

// dir の項目の名前の全部。dir が無ければ空
std::vector<std::string> _entry_names(const std::string& dir, int n) {
    std::vector<std::string> names;
    DIR* handle = opendir(dir.c_str());
    if (handle == nullptr) {
        const int err = errno;
        if (err == ENOENT) {
            return names;
        }
        _stop_dir(dir, err, n);
    }
    while (true) {
        errno = 0;
        const dirent* entry = readdir(handle);
        if (entry == nullptr) {
            break;
        }
        names.emplace_back(entry->d_name);
    }
    const int err = errno;
    closedir(handle);
    if (err != 0) {
        _stop_dir(dir, err, n);
    }
    return names;
}

}  // namespace

std::set<std::string> normal_window(const std::string& center, const std::set<std::string>& meshes) {
    _check_mesh_code(center, "normal_window: center");
    const int p = _two_digits(center, 0);
    const int u = _two_digits(center, 2);
    return _window(p - 1, p + 1, u - 1, u + 1, meshes);
}

std::set<std::string> pattern_window(const std::string& target, int n, const std::string& corner,
                                     const std::set<std::string>& existing) {
    _check_mesh_code(target, "pattern_window: target");
    _check_n(n, "pattern_window");
    if (!_is_corner(corner)) {
        throw std::invalid_argument("pattern_window: corner が NW・NE・SW・SE でない: " + corner);
    }
    const int p = _two_digits(target, 0);
    const int u = _two_digits(target, 2);
    // 対象メッシュが窓の corner の隅に来る
    const int p_from = corner[0] == 'N' ? p - (n - 1) : p;
    const int u_from = corner[1] == 'W' ? u : u - (n - 1);
    return _window(p_from, p_from + (n - 1), u_from, u_from + (n - 1), existing);
}

std::set<std::string> read_meshset(const std::string& path, int n) {
    _check_n(n, "read_meshset");
    std::string data;
    std::string reason;
    bool missing = false;
    if (!_read_file(path, data, reason, missing)) {
        _stop("省略の判定に使う .meshset を読めない: " + path + ": " + reason, _redo(path, n));
    }
    if (data.empty()) {
        _stop_format(path, "行が無い", n);
    }
    if (data.back() != '\n') {
        const std::size_t last_lf = data.rfind('\n');
        const std::size_t start = last_lf == std::string::npos ? 0 : last_lf + 1;
        const auto line_no = std::count(data.begin(), data.end(), '\n') + 1;
        _stop_format(path, std::to_string(line_no) + " 行目（最後の行）が改行（LF）で終わっていない: " +
                               data.substr(start), n);
    }
    std::set<std::string> meshes;
    long long line_no = 0;
    std::size_t start = 0;
    for (std::size_t end = data.find('\n'); end != std::string::npos; end = data.find('\n', start)) {
        const std::string line = data.substr(start, end - start);
        start = end + 1;
        ++line_no;
        const std::string where = std::to_string(line_no) + " 行目";
        if (line.ends_with('\r')) {
            _stop_format(path, where + "の行末に CR がある: " + line.substr(0, line.size() - 1), n);
        }
        if (!_is_mesh_code(line)) {
            _stop_format(path, where + "が 4 桁のメッシュコードでない: " + line, n);
        }
        // それまでの行は昇順なので、集合の最後が 1 つ前の行のコード
        if (!meshes.empty() && line <= *meshes.rbegin()) {
            _stop_format(path, where + "のコードが前の行より大きくない（昇順でないか、重なっている）: " + line, n);
        }
        meshes.insert(line);
    }
    return meshes;
}

PatternCover is_pattern_covered(const std::string& csv_dir, const std::string& target,
                                const std::set<std::string>& window, int n) {
    if (csv_dir.empty() || csv_dir.back() == '/') {
        throw std::invalid_argument("is_pattern_covered: csv_dir が空か / で終わる: " + csv_dir);
    }
    _check_mesh_code(target, "is_pattern_covered: target");
    if (window.empty()) {
        throw std::invalid_argument("is_pattern_covered: window が空");
    }
    _check_n(n, "is_pattern_covered");

    std::vector<std::string> names = _entry_names(csv_dir, n);
    std::erase_if(names, [&](const std::string& name) { return !_is_selected(name, target); });
    std::sort(names.begin(), names.end());

    PatternCover cover;
    // 含むものが見つかった後も残りを読む（壊れたファイルで止まるかを並びで変えない）
    for (const std::string& name : names) {
        const std::string path = csv_dir + "/" + name;
        const std::set<std::string> meshes = read_meshset(path, n);
        if (!cover.covered && std::includes(meshes.begin(), meshes.end(), window.begin(), window.end())) {
            cover.covered = true;
            cover.meshset_path = path;
        }
    }
    return cover;
}
