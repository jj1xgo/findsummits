// trace: LLD-analyze_terrain_zone
#include "zone.hpp"

#include "common.hpp"
#include "convert.hpp"
#include "csv.hpp"
#include "grid.hpp"

#include <algorithm>
#include <cerrno>
#include <charconv>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <map>
#include <stdexcept>
#include <string>
#include <system_error>
#include <unistd.h>
#include <utility>
#include <vector>

namespace {

using Index = std::vector<float>::size_type;  // 配列の添字と大きさ

constexpr std::int64_t _signal_interval = std::int64_t{1} << 20;

// 8 近傍の (dy, dx)。確かめる順は LLD 6.8.3 の fill_zone の 3 のとおり
constexpr int _neighbors[8][2] = {{-1, -1}, {-1, 0}, {-1, 1}, {0, -1}, {0, 1}, {1, -1}, {1, 0}, {1, 1}};

// 呼び出しごとのシグナルの数え（LLD 6.8.3 の前置き）。走査をまたいで数え続ける
struct SignalCounter {
    std::int64_t count = 0;

    void step() {
        if (count % _signal_interval == 0) {
            check_signal();
        }
        ++count;
    }
};

struct GridSize {
    std::int64_t width = 0;
    std::int64_t height = 0;
};

// キー（標高を 0.01m 単位の整数にしたもの）。掛け算は倍精度で行う
std::int64_t _zone_key(float v) {
    return std::llround(static_cast<double>(v) * 100.0);
}

bool _satisfies(std::int64_t key, const ZoneThreshold& threshold) {
    return threshold.exclusive ? key > threshold.key : key >= threshold.key;
}

// z14・グリッドの大きさ・値の数を確かめて、range.box から求めた W・H を返す
GridSize _check_grid(const char* function, const ElevationGrid& grid, const GridRange& range) {
    const std::string name(function);
    if (range.z14) {
        throw std::invalid_argument(name + ": z14 が真");
    }
    const AnalysisBox& box = range.box;
    const GridSize size{256 * (static_cast<std::int64_t>(box.x_max) - box.x_min + 1) + 2,
                        256 * (static_cast<std::int64_t>(box.y_max) - box.y_min + 1) + 2};
    if (grid.width != size.width || grid.height != size.height) {
        throw std::invalid_argument(name + ": グリッドの大きさがタイルの範囲と合わない");
    }
    if (grid.values.size() != static_cast<Index>(size.width * size.height)) {
        throw std::invalid_argument(name + ": 値の数がグリッドの大きさと合わない");
    }
    return size;
}

// 外周でないグリッドの中か
bool _is_inner(std::int64_t px, std::int64_t py, const GridSize& size) {
    return px >= 1 && px <= size.width - 2 && py >= 1 && py <= size.height - 2;
}

// 行の上 2 桁か列の下 2 桁の控え。text が空なら番号の範囲の外
struct CodePart {
    bool known = false;
    std::string text;
};

// 範囲の判定の控え（LLD 6.8.3）。基準の画素 (base_px, base_py) は中心が範囲の中にあるもの
struct CenterCache {
    int origin_gx;   // グリッドの画素 (0, 0) の全球の Z15 の画素の列
    int origin_gy;
    std::int64_t base_px;
    std::int64_t base_py;
    std::vector<CodePart> upper;   // 行 py の上 2 桁
    std::vector<CodePart> lower;   // 列 px の下 2 桁

    CenterCache(const GridRange& range, const GridSize& size, std::int64_t px, std::int64_t py)
        : origin_gx(256 * range.box.x_min - 1), origin_gy(256 * range.box.y_min - 1), base_px(px), base_py(py),
          upper(static_cast<Index>(size.height)), lower(static_cast<Index>(size.width)) {}

    std::string mesh_at(std::int64_t px, std::int64_t py) const {
        return pixel_center_mesh({origin_gx + static_cast<int>(px), origin_gy + static_cast<int>(py)});
    }
};

// 画素 (px, py) の中心が入るメッシュコード（番号の範囲の外は空）
std::string _center_code(CenterCache& cache, std::int64_t px, std::int64_t py) {
    CodePart& upper = cache.upper[static_cast<Index>(py)];
    if (!upper.known) {
        const std::string code = cache.mesh_at(cache.base_px, py);
        upper = {true, code.empty() ? code : code.substr(0, 2)};
    }
    CodePart& lower = cache.lower[static_cast<Index>(px)];
    if (!lower.known) {
        const std::string code = cache.mesh_at(px, cache.base_py);
        lower = {true, code.empty() ? code : code.substr(2)};
    }
    if (upper.text.empty() || lower.text.empty()) {
        return {};
    }
    return upper.text + lower.text;
}

ZoneThreshold _zone_threshold(const PeakColRow& row, ZoneKind kind, long long activation_zone_drop_m,
                              long long delete_zone_max_drop_m) {
    const std::int64_t peak_key = _zone_key(row.peak_elevation);
    if (kind == ZoneKind::Activation) {
        return {peak_key - 100 * activation_zone_drop_m, false};
    }
    const std::int64_t limit = peak_key - 100 * delete_zone_max_drop_m;
    // key_col_resolved が偽の行の col_elevation は読まない
    if (row.key_col_resolved) {
        const std::int64_t col_key = _zone_key(row.col_elevation);
        if (col_key >= limit) {
            return {col_key, true};  // コルの標高は含めない（DEC70）
        }
    }
    return {limit, false};
}

}  // namespace

ZoneFill fill_zone(const PeakCsvRow& row, ZoneKind kind, const ElevationGrid& grid,
                   const GridRange& range, long long activation_zone_drop_m,
                   long long delete_zone_max_drop_m, std::vector<std::uint64_t>& marks) {
    const GridSize size = _check_grid("fill_zone", grid, range);
    const std::int64_t width = size.width;
    if (marks.size() != static_cast<Index>((width * size.height + 63) / 64)) {
        throw std::invalid_argument("fill_zone: 印の数がグリッドの大きさと合わない");
    }
    const GridXY peak = row.row.peak;
    if (!_is_inner(peak.px, peak.py, size)) {
        throw std::invalid_argument("fill_zone: ピークが外周でないグリッドの中に無い");
    }
    const std::int64_t start = peak.py * width + peak.px;
    const float peak_value = grid.values[static_cast<Index>(start)];
    if (!(peak_value > 0.0f)) {
        throw std::invalid_argument("fill_zone: ピークの画素が陸地でない");
    }
    if (!(peak_value == row.row.peak_elevation)) {
        throw std::invalid_argument("fill_zone: ピークの画素の値が peak_elevation と違う");
    }
    CenterCache cache(range, size, peak.px, peak.py);
    if (range.meshes.find(_center_code(cache, peak.px, peak.py)) == range.meshes.end()) {
        throw std::invalid_argument("fill_zone: ピークの画素の中心が範囲の中でない");
    }

    const ZoneThreshold threshold =
        _zone_threshold(row.row, kind, activation_zone_drop_m, delete_zone_max_drop_m);

    const auto bit = [](std::int64_t p) { return std::uint64_t{1} << (p % 64); };
    SignalCounter counter;
    std::vector<std::int64_t> pixels{start};  // 塗った順の並びが待ち行列を兼ねる
    marks[static_cast<Index>(start / 64)] |= bit(start);
    for (Index i = 0; i < pixels.size(); ++i) {
        counter.step();
        const std::int64_t px = pixels[i] % width;
        const std::int64_t py = pixels[i] / width;
        for (const auto& [dy, dx] : _neighbors) {
            const std::int64_t qx = px + dx;
            const std::int64_t qy = py + dy;
            const std::int64_t q = qy * width + qx;
            if ((marks[static_cast<Index>(q / 64)] & bit(q)) != 0 || !_is_inner(qx, qy, size)) {
                continue;
            }
            const float v = grid.values[static_cast<Index>(q)];
            if (!(v > 0.0f) || !_satisfies(_zone_key(v), threshold) ||
                range.meshes.find(_center_code(cache, qx, qy)) == range.meshes.end()) {
                continue;
            }
            marks[static_cast<Index>(q / 64)] |= bit(q);
            pixels.push_back(q);
        }
    }
    for (const std::int64_t p : pixels) {
        counter.step();
        marks[static_cast<Index>(p / 64)] &= ~bit(p);
    }
    return {std::move(pixels), threshold};
}

bool judge_area_complete(const std::vector<std::int64_t>& pixels, const ZoneThreshold& threshold,
                         const ElevationGrid& grid, const GridRange& range,
                         const std::set<std::string>& japan_meshes,
                         const std::set<std::string>& excluded_meshes) {
    const GridSize size = _check_grid("judge_area_complete", grid, range);
    const std::int64_t width = size.width;
    if (pixels.empty()) {
        throw std::invalid_argument("judge_area_complete: pixels が空");
    }
    SignalCounter counter;
    for (const std::int64_t p : pixels) {
        counter.step();
        if (p < 0 || p >= width * size.height) {
            throw std::invalid_argument("judge_area_complete: 画素の番号がグリッドの外");
        }
    }
    for (const std::int64_t p : pixels) {
        counter.step();
        if (!_is_inner(p % width, p / width, size)) {
            throw std::invalid_argument("judge_area_complete: 外周の画素がある");
        }
    }
    const std::int64_t first_px = pixels.front() % width;
    const std::int64_t first_py = pixels.front() / width;
    CenterCache cache(range, size, first_px, first_py);
    if (range.meshes.find(_center_code(cache, first_px, first_py)) == range.meshes.end()) {
        throw std::invalid_argument("judge_area_complete: 先頭の画素の中心が範囲の中でない");
    }

    const MeshBounds& bbox = range.box.bbox;
    for (const std::int64_t p : pixels) {
        counter.step();
        const std::int64_t px = p % width;
        const std::int64_t py = p / width;
        for (const auto& [dy, dx] : _neighbors) {
            const std::int64_t qx = px + dx;
            const std::int64_t qy = py + dy;
            // 外周は人工ボーダー。中心のコードより先に位置で見分ける
            if (!_is_inner(qx, qy, size)) {
                return false;
            }
            const std::string mesh = _center_code(cache, qx, qy);
            if (range.meshes.find(mesh) != range.meshes.end()) {
                continue;
            }
            if (mesh.empty() || japan_meshes.find(mesh) == japan_meshes.end() ||
                excluded_meshes.find(mesh) != excluded_meshes.end()) {
                continue;
            }
            const MeshBounds m = mesh_to_latlon(mesh);
            if (m.south >= bbox.south && m.west >= bbox.west && m.north <= bbox.north && m.east <= bbox.east) {
                return false;  // NODATA で埋めた範囲は値によらず途切れ
            }
            const float v = grid.values[static_cast<Index>(qy * width + qx)];
            if (v > 0.0f && _satisfies(_zone_key(v), threshold)) {
                return false;
            }
        }
    }
    return true;
}
