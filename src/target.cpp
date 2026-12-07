// trace: LLD-analyze_terrain_target
#include "target.hpp"

#include "common.hpp"
#include "convert.hpp"

#include <cerrno>
#include <charconv>
#include <cstring>
#include <fcntl.h>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <system_error>
#include <unistd.h>
#include <utility>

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

// sep のバイトで分ける（末尾の空の要素も残す）
std::vector<std::string> _split(const std::string& text, char sep) {
    std::vector<std::string> parts;
    std::size_t start = 0;
    for (std::size_t end = text.find(sep); end != std::string::npos; end = text.find(sep, start)) {
        parts.push_back(text.substr(start, end - start));
        start = end + 1;
    }
    parts.push_back(text.substr(start));
    return parts;
}

// 「数として読める」（LLD 6.2.3 の read_unresolved_peaks の 7）
bool _parse_number(const std::string& text, double& value) {
    std::size_t pos = 0;
    const auto skip_digits = [&] {
        const std::size_t before = pos;
        while (pos < text.size() && text[pos] >= '0' && text[pos] <= '9') {
            ++pos;
        }
        return pos > before;
    };
    if (pos < text.size() && (text[pos] == '+' || text[pos] == '-')) {
        ++pos;
    }
    if (!skip_digits()) {
        return false;
    }
    if (pos < text.size() && text[pos] == '.') {
        ++pos;
        if (!skip_digits()) {
            return false;
        }
    }
    if (pos != text.size()) {
        return false;
    }
    const char* const first = text.data() + (text.front() == '+' ? 1 : 0);
    const char* const last = text.data() + text.size();
    const std::from_chars_result got = std::from_chars(first, last, value, std::chars_format::fixed);
    return got.ec == std::errc{} && got.ptr == last;
}

// UP1・UP2 の 2 行目（LLD 6.2.4）
std::string _redo(int n) {
    const std::string phase = n == 4 ? std::string("2") : "3 --n " + std::to_string(n - 1);
    return "scripts/run_pipeline.sh --phase " + phase +
           " を起動し直して、このリストを作り直す（設定ファイルを指定して起動したときは、同じ --config を付ける）";
}

[[noreturn]] void _fail_format(const std::string& path, const std::string& detail, int n) {
    log_error("コル未確定ピーク座標リストの書式が違う: " + path + ": " + detail, _redo(n));
    throw ExitRequest(EXIT_ERROR);
}

}  // namespace

TargetMeshes select_target_meshes(const std::set<std::string>& japan,
                                  const std::set<std::string>& excluded,
                                  bool has_mesh,
                                  const std::set<std::string>& mesh_codes) {
    if (!has_mesh && !mesh_codes.empty()) {
        throw std::invalid_argument("select_target_meshes: has_mesh が偽なのに mesh_codes が空でない");
    }
    TargetMeshes result;
    for (const std::string& code : japan) {
        if (excluded.contains(code)) {
            result.not_targeted.push_back(code);
        } else if (!has_mesh) {
            result.targets.push_back(code);
        }
    }
    for (const std::string& code : mesh_codes) {
        if (!japan.contains(code)) {
            result.skipped.push_back({code, false});
        } else if (excluded.contains(code)) {
            result.skipped.push_back({code, true});
        } else {
            result.targets.push_back(code);
        }
    }
    return result;
}

std::vector<UnresolvedPeak> read_unresolved_peaks(const std::string& path, int n) {
    if (n != 4 && n != 5 && n != 6) {
        throw std::invalid_argument("read_unresolved_peaks: n が 4・5・6 でない: " + std::to_string(n));
    }
    std::string data;
    std::string reason;
    bool missing = false;
    if (!_read_file(path, data, reason, missing)) {
        log_error("コル未確定ピーク座標リストを読めない: " + path + ": " + reason, _redo(n));
        throw ExitRequest(EXIT_ERROR);
    }
    if (data.starts_with("\xEF\xBB\xBF")) {
        data.erase(0, 3);
    }
    std::vector<std::string> lines = _split(data, '\n');
    for (std::string& line : lines) {
        if (line.ends_with('\r')) {
            line.pop_back();
        }
    }

    const std::string& header = lines.front();
    if (header.empty()) {
        _fail_format(path, "見出しの行が無い", n);
    }
    const std::vector<std::string> names = _split(header, ',');
    std::size_t lat_column = 0;
    std::size_t lon_column = 0;
    int lat_count = 0;
    int lon_count = 0;
    for (std::size_t i = 0; i < names.size(); ++i) {
        if (names[i] == "peak_lat") {
            lat_column = i;
            ++lat_count;
        } else if (names[i] == "peak_lon") {
            lon_column = i;
            ++lon_count;
        }
    }
    if (lat_count != 1 || lon_count != 1) {
        _fail_format(path, "見出しの行に peak_lat と peak_lon の列が 1 つずつ無い: " + header, n);
    }

    std::vector<UnresolvedPeak> peaks;
    std::set<std::pair<double, double>> seen;  // 同じ座標は数の値で比べる（-0.0 と 0.0 は同じ）
    for (std::size_t i = 1; i < lines.size(); ++i) {
        const std::string& line = lines[i];
        if (line.empty()) {
            continue;
        }
        const std::vector<std::string> fields = _split(line, ',');
        if (fields.size() != names.size()) {
            _fail_format(path, std::to_string(i + 1) + " 行目の列の数が見出しの行と違う: " + line, n);
        }
        UnresolvedPeak peak;
        peak.lat_text = fields[lat_column];
        peak.lon_text = fields[lon_column];
        if (!_parse_number(peak.lat_text, peak.lat) || !_parse_number(peak.lon_text, peak.lon)) {
            _fail_format(path, std::to_string(i + 1) + " 行目の peak_lat か peak_lon が数として読めない: " + line, n);
        }
        if (seen.insert({peak.lat, peak.lon}).second) {
            peaks.push_back(std::move(peak));
        }
    }
    return peaks;
}

PeakGroups group_peaks_by_mesh(const std::vector<UnresolvedPeak>& peaks,
                               const std::set<std::string>& japan,
                               const std::set<std::string>& excluded) {
    PeakGroups groups;
    std::string rejected;  // UP3 の {peaks}
    std::size_t count = 0;
    for (const UnresolvedPeak& peak : peaks) {
        const std::string code = latlon_to_mesh(peak.lat, peak.lon);
        std::string why;
        if (code.empty()) {
            why = "1 次メッシュの範囲の外";
        } else if (peak.lon >= 180.0) {
            why = code + "、経度が 180 以上で 1 次メッシュの範囲の外";
        } else if (!japan.contains(code)) {
            why = code + "、日本全土1次メッシュコードリストに無い";
        } else if (excluded.contains(code)) {
            why = code + "、北方領土除外メッシュ";
        } else {
            groups[code].push_back({peak, latlon_to_z15_pixel(peak.lat, peak.lon)});
            continue;
        }
        if (count > 0) {
            rejected += "、";
        }
        rejected += peak.lat_text + "," + peak.lon_text + "（" + why + "）";
        ++count;
    }
    if (count > 0) {
        log_error("所属メッシュが解析の対象でない対象ピークがある: " + std::to_string(count) + " 件: " + rejected,
                  "日本全土1次メッシュコードリストか北方領土除外メッシュリストを、このリストを作った後に変えたか、"
                  "リストを手で書き換えたときに起きる。設定ファイルの data_dir の下の results/csv/ の中を消してから、"
                  "scripts/run_pipeline.sh を --phase を付けずに起動し、フェーズ2 から通しでやり直す"
                  "（設定ファイルを指定して起動したときは、同じ --config を付ける）");
        throw ExitRequest(EXIT_ERROR);
    }
    return groups;
}
