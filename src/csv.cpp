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
