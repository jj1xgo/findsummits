// trace: LLD-analyze_terrain_csv
#include "csv.hpp"

#include "common.hpp"
#include "convert.hpp"

#include <cerrno>
#include <charconv>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <system_error>
#include <unistd.h>

namespace {

// 見出しの行（FR-007 の出力カラムの順）
const char* const _header =
    "peak_lat,peak_lon,peak_elev,col_lat,col_lon,col_elev,prominence,key_col_resolved,col_margin_px,analysis_id";

// 数の書き方（LLD 6.7.3）。呼ぶ値は有限で 64 バイトに収まる
std::string _format_fixed(double value, int digits) {
    char buf[64];
    const std::to_chars_result got = std::to_chars(buf, buf + 64, value, std::chars_format::fixed, digits);
    std::string text(buf, got.ptr);
    // -0.00 の形は符号を除く
    if (text.front() == '-' && text.find_first_not_of("0.", 1) == std::string::npos) {
        text.erase(0, 1);
    }
    return text;
}

// 「数として読める」（LLD 6.2.3 の read_unresolved_peaks の 7）
bool _parse_decimal(const std::string& s, double& out) {
    std::string::size_type pos = 0;
    const auto skip_digits = [&] {
        const std::string::size_type before = pos;
        while (pos < s.size() && s[pos] >= '0' && s[pos] <= '9') {
            ++pos;
        }
        return pos > before;
    };
    if (pos < s.size() && (s[pos] == '+' || s[pos] == '-')) {
        ++pos;
    }
    if (!skip_digits()) {
        return false;
    }
    if (pos < s.size() && s[pos] == '.') {
        ++pos;
        if (!skip_digits()) {
            return false;
        }
    }
    if (pos != s.size()) {
        return false;
    }
    const char* const first = s.data() + (s.front() == '+' ? 1 : 0);
    const char* const last = s.data() + s.size();
    const std::from_chars_result got = std::from_chars(first, last, out, std::chars_format::fixed);
    return got.ec == std::errc{} && got.ptr == last;
}

// 通常は 3-<4 桁>、広域は <4・5・6>-<4 桁>-<コーナー>（LLD 6.9.3 の write_meshset の 1 の 2 つ目の判定）
void _check_analysis_id(const char* function, const std::string& analysis_id) {
    const char* const digits = "0123456789";
    const bool normal = analysis_id.size() == 6 && analysis_id.compare(0, 2, "3-") == 0 &&
                        analysis_id.find_first_not_of(digits, 2) == std::string::npos;
    bool wide = false;
    if (analysis_id.size() == 9) {
        const char n = analysis_id[0];
        const std::string corner = analysis_id.substr(7);
        wide = (n == '4' || n == '5' || n == '6') && analysis_id[1] == '-' &&
               analysis_id.substr(2, 4).find_first_not_of(digits) == std::string::npos && analysis_id[6] == '-' &&
               (corner == "NW" || corner == "NE" || corner == "SW" || corner == "SE");
    }
    if (!normal && !wide) {
        throw std::invalid_argument(std::string(function) + ": analysis_id が解析識別子の形でない: " + analysis_id);
    }
}

// 全部書くか、EINTR のほかの失敗まで繰り返す。失敗したら false を返し、errno を残す（LLD 6.9.2 と同じ形）
bool _write_all(int fd, const std::string& s) {
    std::string::size_type done = 0;
    while (done < s.size()) {
        const ssize_t n = write(fd, s.data() + done, s.size() - done);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        done += static_cast<std::string::size_type>(n);
    }
    return true;
}

// 6.2.3 の同じ名前の内部の関数と同じ形（LLD 2.3 の「入力ファイルの開き方」の 3・5）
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
            data.append(buffer, 0, static_cast<std::string::size_type>(n));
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
    std::string::size_type start = 0;
    for (std::string::size_type end = text.find(sep); end != std::string::npos; end = text.find(sep, start)) {
        parts.push_back(text.substr(start, end - start));
        start = end + 1;
    }
    parts.push_back(text.substr(start));
    return parts;
}

// RB2 を出して止まる（LLD 6.7.4）
[[noreturn]] void _fail_format(const std::string& path, const std::string& detail, const std::string& redo) {
    log_error("早期終了の判定に読み戻した per-mesh CSV の書式が違う: " + path + ": " + detail, redo);
    throw ExitRequest(EXIT_ERROR);
}

}  // namespace

std::vector<PeakCsvRow> filter_peak_rows(const std::vector<PeakColRow>& rows,
                                         const GridRange& range,
                                         const std::string& analysis_id,
                                         long long prominence_primary_m,
                                         const std::vector<TargetPeak>& peaks) {
    _check_analysis_id("filter_peak_rows", analysis_id);
    const bool normal = analysis_id.front() == '3';
    if (normal && (range.z14 || !peaks.empty())) {
        throw std::invalid_argument("filter_peak_rows: 通常なのに z14 が真か peaks が空でない");
    }
    if (!normal && (!range.z14 || peaks.empty())) {
        throw std::invalid_argument("filter_peak_rows: 広域なのに z14 が偽か peaks が空");
    }
    if (range.meshes.empty()) {
        throw std::invalid_argument("filter_peak_rows: meshes が空");
    }

    std::set<Z15Pixel> targets;  // 広域の対象ピークの画素（通常は空）
    for (const TargetPeak& peak : peaks) {
        targets.insert(peak.pixel);
    }

    std::vector<PeakCsvRow> result;
    for (const PeakColRow& row : rows) {
        // 一次フィルタは CSV の 2 桁の値でなく、求めた値で比べる
        if (normal && row.key_col_resolved &&
            static_cast<double>(row.prominence) < static_cast<double>(prominence_primary_m)) {
            continue;
        }
        Z15Pixel pixel;
        if (normal) {
            pixel = Z15Pixel{256 * range.box.x_min + row.peak.px - 1, 256 * range.box.y_min + row.peak.py - 1};
        } else {
            const auto pick = range.picks.find(row.peak);
            if (pick == range.picks.end()) {
                continue;
            }
            pixel = pick->second;
        }
        const LatLon center = z15_pixel_center_latlon(pixel);
        const std::string lat_text = format_coord(center.lat);
        const std::string lon_text = format_coord(center.lon);
        if (!is_in_analysis_meshes(lat_text, lon_text, range.meshes)) {
            continue;
        }
        if (!normal && !targets.contains(pixel)) {
            continue;
        }
        result.push_back(PeakCsvRow{row, lat_text, lon_text});
    }
    return result;
}

bool is_in_analysis_meshes(const std::string& lat_text, const std::string& lon_text,
                           const std::set<std::string>& meshes) {
    double lat = 0.0;
    double lon = 0.0;
    if (!_parse_decimal(lat_text, lat) || !_parse_decimal(lon_text, lon)) {
        throw std::invalid_argument("is_in_analysis_meshes: 緯度経度が数として読めない: " + lat_text + ", " +
                                    lon_text);
    }
    return meshes.contains(latlon_to_mesh(lat, lon));
}

std::string format_coord(double value) {
    if (!std::isfinite(value) || value < -180.0 || value > 180.0) {
        throw std::invalid_argument("format_coord: 値が有限でないか ±180 の外");
    }
    return _format_fixed(value, 8);
}

void write_peak_csv(const std::vector<PeakCsvRow>& rows, const std::string& analysis_id,
                    const std::string& csv_dir) {
    if (csv_dir.empty() || csv_dir.back() == '/') {
        throw std::invalid_argument("write_peak_csv: csv_dir が空か / で終わる: " + csv_dir);
    }
    _check_analysis_id("write_peak_csv", analysis_id);
    for (const PeakCsvRow& item : rows) {
        double value = 0.0;
        if (!_parse_decimal(item.lat_text, value) || !_parse_decimal(item.lon_text, value)) {
            throw std::invalid_argument("write_peak_csv: 緯度経度が数として読めない: " + item.lat_text + ", " +
                                        item.lon_text);
        }
        const PeakColRow& row = item.row;
        // 偽の行の col_elevation・prominence は読まない
        if (!std::isfinite(row.peak_elevation) || !std::isfinite(row.col_lat) || !std::isfinite(row.col_lon) ||
            (row.key_col_resolved && (!std::isfinite(row.col_elevation) || !std::isfinite(row.prominence)))) {
            throw std::invalid_argument("write_peak_csv: 行の値が有限でない");
        }
    }

    // ファイルに触れる前に全部を組み立てる（col_lat・col_lon の ±180 の外は format_coord が投げる）
    std::string body = std::string(_header) + "\n";
    for (const PeakCsvRow& item : rows) {
        const PeakColRow& row = item.row;
        const bool resolved = row.key_col_resolved;
        body += item.lat_text + "," + item.lon_text + ",";
        body += _format_fixed(static_cast<double>(row.peak_elevation), 2) + ",";
        body += format_coord(row.col_lat) + "," + format_coord(row.col_lon) + ",";
        body += (resolved ? _format_fixed(static_cast<double>(row.col_elevation), 2) : std::string()) + ",";
        body += (resolved ? _format_fixed(static_cast<double>(row.prominence), 2) : std::string()) + ",";
        body += std::string(resolved ? "true" : "false") + ",";
        body += std::to_string(row.col_margin_px) + "," + analysis_id + "\n";
    }

    const std::string path = csv_dir + "/" + analysis_id + ".csv";
    const std::string tmp = path + ".tmp";
    // 一時ファイルを消してから CW1 を出して止まる。err は失敗した呼び出しの errno
    const auto stop = [&](int err) {
        unlink(tmp.c_str());
        const std::string rerun =
            analysis_id.front() == '3'
                ? std::string("止まったコマンドを同じ引数で起動し直す（それより前のメッシュの出力は残っていて、"
                              "起動し直すと書き直す）")
                : "scripts/run_pipeline.sh --phase 3 --n " + analysis_id.substr(0, 1) +
                      " を起動し直す（設定ファイルを指定して起動したときは、同じ --config を付ける）";
        log_error("per-mesh CSV を書けない: " + path + ": " + std::strerror(err),
                  csv_dir + " の空きと権限を確かめてから、" + rerun);
        throw ExitRequest(EXIT_ERROR);
    };

    const int fd = open(tmp.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (fd < 0) {
        stop(errno);
    }
    if (!_write_all(fd, body) || fsync(fd) != 0) {
        const int err = errno;
        close(fd);
        stop(err);
    }
    if (close(fd) != 0) {
        stop(errno);
    }
    if (std::rename(tmp.c_str(), path.c_str()) != 0) {
        stop(errno);
    }
}

std::set<Z15Pixel> read_back_peak_csv(const std::string& path,
                                      const std::vector<TargetPeak>& peaks, int n) {
    if (n != 4 && n != 5 && n != 6) {
        throw std::invalid_argument("read_back_peak_csv: n が 4・5・6 でない: " + std::to_string(n));
    }
    if (peaks.empty()) {
        throw std::invalid_argument("read_back_peak_csv: peaks が空");
    }
    const std::string redo = "ディスクの状態を確かめてから、scripts/run_pipeline.sh --phase 3 --n " +
                             std::to_string(n) +
                             " を起動し直して、その段をやり直す（設定ファイルを指定して起動したときは、"
                             "同じ --config を付ける）";
    std::string data;
    std::string reason;
    bool missing = false;
    if (!_read_file(path, data, reason, missing)) {
        log_error("早期終了の判定に読み戻す per-mesh CSV を読めない: " + path + ": " + reason, redo);
        throw ExitRequest(EXIT_ERROR);
    }
    if (data.empty()) {
        _fail_format(path, "見出しの行が無い", redo);
    }
    // BOM と \r は除かない
    if (data.back() == '\n') {
        data.pop_back();
    }
    const std::vector<std::string> lines = _split(data, '\n');
    if (lines.front() != _header) {
        _fail_format(path, "見出しの行が per-mesh CSV の列の並びでない: " + lines.front(), redo);
    }

    // 全行を確かめてから照合する。確定の行の座標だけを控える
    std::vector<LatLon> resolved;
    for (std::vector<std::string>::size_type i = 1; i < lines.size(); ++i) {
        std::vector<std::string> columns = _split(lines[i], ',');
        if (columns.size() < 8) {
            columns.resize(8);  // 無い列は空の文字列とみなす
        }
        LatLon at;
        if (!_parse_decimal(columns[0], at.lat) || !_parse_decimal(columns[1], at.lon)) {
            _fail_format(path, std::to_string(i + 1) + " 行目の peak_lat か peak_lon が数として読めない: " + lines[i],
                         redo);
        }
        if (columns[7] != "true" && columns[7] != "false") {
            _fail_format(path,
                         std::to_string(i + 1) + " 行目の key_col_resolved が true でも false でもない: " + lines[i],
                         redo);
        }
        if (columns[7] == "true") {
            resolved.push_back(at);
        }
    }

    std::set<Z15Pixel> targets;
    for (const TargetPeak& peak : peaks) {
        targets.insert(peak.pixel);
    }
    std::set<Z15Pixel> confirmed;
    for (const LatLon& at : resolved) {
        // 範囲の外は latlon_to_z15_pixel を呼ばない（6.10.3 の latlon_to_tile の渡せる範囲）
        if (at.lat < -85.0511287798066 || at.lat > 85.0511287798066 || at.lon < -180.0 || at.lon >= 180.0) {
            continue;
        }
        const Z15Pixel pixel = latlon_to_z15_pixel(at.lat, at.lon);
        if (targets.contains(pixel)) {
            confirmed.insert(pixel);
        }
    }
    return confirmed;
}
