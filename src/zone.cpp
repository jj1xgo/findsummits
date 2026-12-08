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

// z14 を確かめて、range.box から W・H を求める
GridSize _grid_size(const char* function, const GridRange& range) {
    if (range.z14) {
        throw std::invalid_argument(std::string(function) + ": z14 が真");
    }
    const AnalysisBox& box = range.box;
    return {256 * (static_cast<std::int64_t>(box.x_max) - box.x_min + 1) + 2,
            256 * (static_cast<std::int64_t>(box.y_max) - box.y_min + 1) + 2};
}

// z14・グリッドの大きさ・値の数を確かめて、range.box から求めた W・H を返す
GridSize _check_grid(const char* function, const ElevationGrid& grid, const GridRange& range) {
    const std::string name(function);
    const GridSize size = _grid_size(function, range);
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

// グリッドの角 (cx, cy)。cy は南へ増える
struct Corner {
    int cx = 0;
    int cy = 0;
};

// 単位の辺の向き。並べ替えの順で、次の値が左に 90 度回した向き
enum class Heading : std::uint8_t { East, North, West, South };

struct Edge {
    Corner from;
    Heading heading = Heading::East;
    std::uint32_t component = 0;
};

struct CornerRing {
    std::vector<Corner> corners;  // 閉じる前
    std::uint32_t component = 0;
};

struct CornerPolygon {
    std::vector<Corner> outer;
    std::vector<std::vector<Corner>> holes;
};

// 通常の解析識別子の形（3-<4 桁>）
void _check_analysis_id_normal(const char* function, const std::string& analysis_id) {
    if (analysis_id.size() != 6 || analysis_id.compare(0, 2, "3-") != 0 ||
        analysis_id.find_first_not_of("0123456789", 2) != std::string::npos) {
        throw std::invalid_argument(std::string(function) + ": analysis_id が通常の解析識別子の形でない: " +
                                    analysis_id);
    }
}

// 6.7.2 の同じ名前の内部の関数と同じ形（[+-]?数字(.数字)? だけを読む）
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

// 環を 1 つ確かめる（頂点が 4 つ以上で、閉じている）
void _check_ring(const std::vector<ZoneVertex>& ring, SignalCounter& counter) {
    counter.step();
    if (ring.size() < 4 || ring.front().lat_text != ring.back().lat_text ||
        ring.front().lon_text != ring.back().lon_text) {
        throw std::invalid_argument("write_zone_geojson: 環の頂点が 4 つ未満か閉じていない");
    }
}

// 座標の組 [経度, 緯度] を 1 つ書く
void _append_point(std::string& body, const std::string& lon_text, const std::string& lat_text,
                   SignalCounter& counter) {
    counter.step();
    body += "[" + lon_text + "," + lat_text + "]";
}

void _append_ring(std::string& body, const std::vector<ZoneVertex>& ring, SignalCounter& counter) {
    body += "[";
    const char* separator = "";
    for (const ZoneVertex& vertex : ring) {
        body += separator;
        _append_point(body, vertex.lon_text, vertex.lat_text, counter);
        separator = ",";
    }
    body += "]";
}

// 外周の環、穴の環の順
void _append_rings(std::string& body, const ZonePolygon& polygon, SignalCounter& counter) {
    _append_ring(body, polygon.outer, counter);
    for (const std::vector<ZoneVertex>& hole : polygon.holes) {
        body += ",";
        _append_ring(body, hole, counter);
    }
}

// Feature の頭（geometry の前まで）。前の Feature があれば行末に , を置く
void _open_feature(std::string& body, bool& first, const PeakCsvRow& row, const char* type,
                   const std::string& rest) {
    body += first ? "\n" : ",\n";
    first = false;
    body += "{\"type\":\"Feature\",\"properties\":{\"peak_lat\":" + row.lat_text + ",\"peak_lon\":" +
            row.lon_text + ",\"feature_type\":\"" + type + "\"," + rest + "},\"geometry\":";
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

std::vector<ZonePolygon> trace_outline(const std::vector<std::int64_t>& pixels,
                                       const GridRange& range) {
    // 1. 呼ぶ側の誤り
    const GridSize size = _grid_size("trace_outline", range);
    const std::int64_t width = size.width;
    if (pixels.empty()) {
        throw std::invalid_argument("trace_outline: pixels が空");
    }
    SignalCounter counter;
    std::vector<std::int64_t> painted(pixels);  // S
    std::sort(painted.begin(), painted.end());
    for (Index i = 0; i < painted.size(); ++i) {
        counter.step();
        if (painted[i] < 0 || painted[i] >= width * size.height || (i > 0 && painted[i] == painted[i - 1])) {
            throw std::invalid_argument("trace_outline: 画素の番号がグリッドの外か重なる");
        }
    }
    const auto in_grid = [&size](std::int64_t px, std::int64_t py) {
        return px >= 0 && px < size.width && py >= 0 && py < size.height;
    };

    // 2. 4 連結の成分の番号。近傍は北・西・南・東の順の (dx, dy)
    constexpr int sides[4][2] = {{0, -1}, {-1, 0}, {0, 1}, {1, 0}};
    constexpr std::uint32_t unnumbered = UINT32_MAX;
    std::vector<std::uint32_t> component(painted.size(), unnumbered);
    std::uint32_t components = 0;
    std::vector<Index> todo;  // S の位置の明示のスタック
    for (Index i = 0; i < painted.size(); ++i) {
        counter.step();
        if (component[i] != unnumbered) {
            continue;
        }
        component[i] = components;
        todo.push_back(i);
        while (!todo.empty()) {
            counter.step();
            const std::int64_t p = painted[todo.back()];
            todo.pop_back();
            for (const auto& [dx, dy] : sides) {
                const std::int64_t qx = p % width + dx;
                const std::int64_t qy = p / width + dy;
                if (!in_grid(qx, qy)) {
                    continue;
                }
                const std::int64_t q = qy * width + qx;
                const auto it = std::lower_bound(painted.begin(), painted.end(), q);
                if (it == painted.end() || *it != q) {
                    continue;
                }
                const Index at = static_cast<Index>(it - painted.begin());
                if (component[at] == unnumbered) {
                    component[at] = components;
                    todo.push_back(at);
                }
            }
        }
        ++components;
    }

    // 3. 塗った画素を左に見る向きの辺。sides の順の、辺の始まりの角（画素の北西の角から）と向き
    constexpr int starts[4][2] = {{1, 0}, {0, 0}, {0, 1}, {1, 1}};
    constexpr Heading headings[4] = {Heading::West, Heading::South, Heading::East, Heading::North};
    std::vector<Edge> edges;
    for (Index i = 0; i < painted.size(); ++i) {
        counter.step();
        const std::int64_t px = painted[i] % width;
        const std::int64_t py = painted[i] / width;
        for (int side = 0; side < 4; ++side) {
            const std::int64_t qx = px + sides[side][0];
            const std::int64_t qy = py + sides[side][1];
            if (in_grid(qx, qy) && std::binary_search(painted.begin(), painted.end(), qy * width + qx)) {
                continue;
            }
            const Corner from{static_cast<int>(px) + starts[side][0], static_cast<int>(py) + starts[side][1]};
            edges.push_back({from, headings[side], component[i]});
        }
    }
    const auto corner_before = [](const Corner& a, const Corner& b) {
        return a.cy != b.cy ? a.cy < b.cy : a.cx < b.cx;
    };
    std::sort(edges.begin(), edges.end(), [&corner_before](const Edge& a, const Edge& b) {
        if (corner_before(a.from, b.from)) {
            return true;
        }
        return !corner_before(b.from, a.from) && a.heading < b.heading;
    });

    // 4. たどって閉じた歩みを作り、5. 同じ角を 2 度通らない環に分ける
    std::vector<bool> used(edges.size(), false);
    std::map<std::pair<int, int>, Index> positions;  // 角 (cy, cx) からスタックの位置。古い項目は消さない
    std::vector<CornerRing> rings;
    for (Index first = 0; first < edges.size(); ++first) {
        counter.step();
        if (used[first]) {
            continue;
        }
        std::vector<Corner> walk{edges[first].from};
        Index cur = first;
        while (true) {
            counter.step();
            used[cur] = true;
            const Edge& edge = edges[cur];
            Corner v = edge.from;  // cur の終わりの角
            switch (edge.heading) {
                case Heading::East: ++v.cx; break;
                case Heading::North: --v.cy; break;
                case Heading::West: --v.cx; break;
                case Heading::South: ++v.cy; break;
            }
            auto next = std::lower_bound(
                edges.begin(), edges.end(), v,
                [&corner_before](const Edge& e, const Corner& c) { return corner_before(e.from, c); });
            // v から出る辺が 2 本なら、左に 90 度回した向きの辺
            const auto second = next + 1;
            if (second != edges.end() && !corner_before(v, second->from)) {
                const Heading left = static_cast<Heading>((static_cast<int>(edge.heading) + 1) % 4);
                if (next->heading != left) {
                    next = second;
                }
            }
            const Index following = static_cast<Index>(next - edges.begin());
            if (following == first) {
                break;
            }
            walk.push_back(v);
            cur = following;
        }

        std::vector<Corner> stack;
        for (const Corner& c : walk) {
            counter.step();
            const std::pair<int, int> key(c.cy, c.cx);
            const auto found = positions.find(key);
            if (found != positions.end() && found->second < stack.size() && stack[found->second].cx == c.cx &&
                stack[found->second].cy == c.cy) {
                const auto from = stack.begin() + static_cast<std::vector<Corner>::difference_type>(found->second);
                rings.push_back({{from, stack.end()}, edges[first].component});
                stack.resize(found->second + 1);
            } else {
                positions.insert_or_assign(key, stack.size());
                stack.push_back(c);
            }
        }
        rings.push_back({std::move(stack), edges[first].component});
    }

    // 6. 一直線の角を除き、cy が最小で cx が最小の角から始まるように回す
    for (CornerRing& ring : rings) {
        const std::vector<Corner>& all = ring.corners;
        const Index n = all.size();
        std::vector<Corner> kept;
        for (Index i = 0; i < n; ++i) {
            counter.step();
            const Corner& before = all[(i + n - 1) % n];
            const Corner& here = all[i];
            const Corner& after = all[(i + 1) % n];
            if (here.cx - before.cx != after.cx - here.cx || here.cy - before.cy != after.cy - here.cy) {
                kept.push_back(here);
            }
        }
        auto start = kept.begin();
        for (auto it = kept.begin(); it != kept.end(); ++it) {
            counter.step();
            if (corner_before(*it, *start)) {
                start = it;
            }
        }
        std::rotate(kept.begin(), start, kept.end());
        ring.corners = std::move(kept);
    }

    // 7. A が正なら外周、負なら穴。成分ごとに 1 つの Polygon
    std::vector<CornerPolygon> polygons(components);
    for (CornerRing& ring : rings) {
        const Index n = ring.corners.size();
        std::int64_t a = 0;
        for (Index i = 0; i < n; ++i) {
            counter.step();
            const Corner& here = ring.corners[i];
            const Corner& after = ring.corners[(i + 1) % n];
            a += static_cast<std::int64_t>(after.cx) * static_cast<std::int64_t>(here.cy) -
                 static_cast<std::int64_t>(here.cx) * static_cast<std::int64_t>(after.cy);
        }
        counter.step();
        CornerPolygon& polygon = polygons[ring.component];
        if (a > 0) {
            polygon.outer = std::move(ring.corners);
        } else {
            polygon.holes.push_back(std::move(ring.corners));
        }
    }
    std::stable_sort(polygons.begin(), polygons.end(),
                     [&corner_before](const CornerPolygon& a, const CornerPolygon& b) {
                         return corner_before(a.outer.front(), b.outer.front());
                     });
    for (CornerPolygon& polygon : polygons) {
        std::stable_sort(polygon.holes.begin(), polygon.holes.end(),
                         [&corner_before](const std::vector<Corner>& a, const std::vector<Corner>& b) {
                             return corner_before(a.front(), b.front());
                         });
    }

    // 8. 角を Z15 の画素の角の緯度経度の文字列にし、始まりの角で閉じる
    const std::int64_t origin_gx = 256 * static_cast<std::int64_t>(range.box.x_min) - 1;
    const std::int64_t origin_gy = 256 * static_cast<std::int64_t>(range.box.y_min) - 1;
    const auto vertices = [&](const std::vector<Corner>& corners) {
        std::vector<ZoneVertex> out;
        for (const Corner& corner : corners) {
            counter.step();
            const LatLon c = tile_to_latlon(static_cast<double>(origin_gx + corner.cx),
                                            static_cast<double>(origin_gy + corner.cy), 23);
            out.push_back({format_coord(c.lat), format_coord(c.lon)});
        }
        out.push_back(ZoneVertex(out.front()));
        return out;
    };
    std::vector<ZonePolygon> result;
    for (const CornerPolygon& polygon : polygons) {
        ZonePolygon zone;
        zone.outer = vertices(polygon.outer);
        for (const std::vector<Corner>& hole : polygon.holes) {
            zone.holes.push_back(vertices(hole));
        }
        result.push_back(std::move(zone));
    }
    return result;
}

void write_zone_geojson(const std::vector<PeakCsvRow>& rows, const std::vector<RowZones>& zones,
                        const std::string& analysis_id, const std::string& csv_dir) {
    // 1. 呼ぶ側の誤り（ファイルに触れる前に確かめる）
    if (csv_dir.empty() || csv_dir.back() == '/') {
        throw std::invalid_argument("write_zone_geojson: csv_dir が空か / で終わる: " + csv_dir);
    }
    _check_analysis_id_normal("write_zone_geojson", analysis_id);
    if (zones.size() != rows.size()) {
        throw std::invalid_argument("write_zone_geojson: ゾーンの数が行の数と合わない");
    }
    SignalCounter counter;
    for (Index i = 0; i < rows.size(); ++i) {
        counter.step();
        const PeakCsvRow& item = rows[i];
        double value = 0.0;
        if (!_parse_decimal(item.lat_text, value) || !_parse_decimal(item.lon_text, value)) {
            throw std::invalid_argument("write_zone_geojson: 緯度経度が数として読めない: " + item.lat_text + ", " +
                                        item.lon_text);
        }
        if (item.row.key_col_resolved) {
            // 有限でないか ±180 の外なら format_coord が投げる
            format_coord(item.row.col_lat);
            format_coord(item.row.col_lon);
        }
        if (zones[i].delete_zone.empty() || zones[i].activation_zone.empty()) {
            throw std::invalid_argument("write_zone_geojson: ゾーンが空");
        }
        for (const auto* zone : {&zones[i].delete_zone, &zones[i].activation_zone}) {
            for (const ZonePolygon& polygon : *zone) {
                _check_ring(polygon.outer, counter);
                for (const std::vector<ZoneVertex>& hole : polygon.holes) {
                    _check_ring(hole, counter);
                }
            }
        }
    }

    // 2. 中身を組み立てる。Feature の順は delete判定ゾーン、アクティベーションゾーン、接続線、コル、ピーク
    std::string body = "{\"type\":\"FeatureCollection\",\"features\":[";
    bool first = true;
    const auto append_zone = [&](const PeakCsvRow& row, const char* type, const std::vector<ZonePolygon>& zone,
                                 bool complete, const char* style) {
        _open_feature(body, first, row, type,
                      std::string("\"area_complete\":") + (complete ? "true," : "false,") + style);
        if (zone.size() == 1) {
            body += "{\"type\":\"Polygon\",\"coordinates\":[";
            _append_rings(body, zone.front(), counter);
        } else {
            body += "{\"type\":\"MultiPolygon\",\"coordinates\":[";
            const char* separator = "[";
            for (const ZonePolygon& polygon : zone) {
                body += separator;
                _append_rings(body, polygon, counter);
                body += "]";
                separator = ",[";
            }
        }
        body += "]}}";
    };
    for (Index i = 0; i < rows.size(); ++i) {
        append_zone(rows[i], "delete_zone", zones[i].delete_zone, zones[i].delete_complete,
                    "\"_color\":\"#ef6c00\",\"_weight\":2,\"_opacity\":1,\"_fill\":false");
    }
    for (Index i = 0; i < rows.size(); ++i) {
        append_zone(rows[i], "activation_zone", zones[i].activation_zone, zones[i].activation_complete,
                    "\"_color\":\"#2e7d32\",\"_weight\":1,\"_opacity\":1,\"_fillColor\":\"#2e7d32\","
                    "\"_fillOpacity\":0.3");
    }

    // 接続線とコルは、Key コルが画素で決まった行だけ
    const auto has_col = [&counter](const PeakCsvRow& item) {
        counter.step();
        return item.row.key_col_resolved && item.row.col_lat != 0.0 && item.row.col_lon != 0.0;
    };
    for (const PeakCsvRow& item : rows) {
        if (!has_col(item)) {
            continue;
        }
        _open_feature(body, first, item, "peak_col_link",
                      "\"_color\":\"#616161\",\"_weight\":2,\"_opacity\":1");
        body += "{\"type\":\"LineString\",\"coordinates\":[";
        _append_point(body, item.lon_text, item.lat_text, counter);
        body += ",";
        _append_point(body, format_coord(item.row.col_lon), format_coord(item.row.col_lat), counter);
        body += "]}}";
    }
    for (const PeakCsvRow& item : rows) {
        if (!has_col(item)) {
            continue;
        }
        _open_feature(body, first, item, "key_col",
                      "\"_markerType\":\"CircleMarker\",\"_radius\":5,\"_color\":\"#ffffff\",\"_weight\":1,"
                      "\"_opacity\":1,\"_fillColor\":\"#1565c0\",\"_fillOpacity\":1");
        body += "{\"type\":\"Point\",\"coordinates\":";
        _append_point(body, format_coord(item.row.col_lon), format_coord(item.row.col_lat), counter);
        body += "}}";
    }
    for (const PeakCsvRow& item : rows) {
        _open_feature(body, first, item, "peak",
                      "\"_markerType\":\"CircleMarker\",\"_radius\":6,\"_color\":\"#ffffff\",\"_weight\":1,"
                      "\"_opacity\":1,\"_fillColor\":\"#d32f2f\",\"_fillOpacity\":1");
        body += "{\"type\":\"Point\",\"coordinates\":";
        _append_point(body, item.lon_text, item.lat_text, counter);
        body += "}}";
    }
    body += "\n]}\n";

    // 3. 一時ファイルに書いて置き換える
    const std::string path = csv_dir + "/" + analysis_id + ".geojson";
    const std::string tmp = path + ".tmp";
    // 一時ファイルを消してから ZW1 を出して止まる。err は失敗した呼び出しの errno
    const auto stop = [&](int err) {
        unlink(tmp.c_str());
        log_error("per-mesh ピーク候補 GeoJSON を書けない: " + path + ": " + std::strerror(err),
                  csv_dir +
                      " の空きと権限を確かめてから、止まったコマンドを同じ引数で起動し直す"
                      "（それより前のメッシュの出力は残っていて、起動し直すと書き直す）");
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
