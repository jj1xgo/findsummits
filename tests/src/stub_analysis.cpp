// trace: UT-analyze_terrain_stage-001, UT-analyze_terrain_stage-002, UT-analyze_terrain_stage-003, UT-analyze_terrain_stage-004, UT-analyze_terrain_stage-005, UT-analyze_terrain_stage-006, UT-analyze_terrain_stage-007, UT-analyze_terrain_stage-008, UT-analyze_terrain_stage-009, UT-analyze_terrain_stage-010, UT-analyze_terrain_stage-011, UT-analyze_terrain_stage-012, UT-analyze_terrain_stage-013, UT-analyze_terrain_stage-014, UT-analyze_terrain_stage-015, UT-analyze_terrain_stage-016, UT-analyze_terrain_stage-019, UT-analyze_terrain_stage-020, UT-analyze_terrain_stage-021
#include "stub_analysis.hpp"

#include "common.hpp"
#include "csv.hpp"
#include "grid.hpp"
#include "image.hpp"
#include "record.hpp"
#include "scan.hpp"
#include "window.hpp"
#include "zone.hpp"

#include <algorithm>
#include <csignal>
#include <cstddef>
#include <cstdint>
#include <map>
#include <set>
#include <stdexcept>
#include <string>
#include <vector>

StubScript stub_script;

namespace {

using MeshSet = std::set<std::string>;
template <class T>
using Returned = std::map<int, T>;  // 鍵はその関数の何回目の呼び出しか

// 呼び出しの回数と、返した値の控え
struct Records {
    std::map<std::string, int> calls;
    Returned<MeshSet> normal_windows;
    Returned<MeshSet> pattern_windows;
    Returned<GridResult> grids;
    Returned<TerrainImage> images;
    Returned<std::vector<std::int64_t>> orders;
    Returned<std::vector<Component>> scanned;
    Returned<std::vector<Component>> sea_level;
    Returned<std::vector<PeakColRow>> col_rows;
    Returned<std::vector<PeakCsvRow>> csv_rows;
    Returned<ZoneFill> fills;
    Returned<std::vector<std::uint64_t>> marks;
    Returned<std::vector<ZonePolygon>> outlines;
};

Records records;

// ---- 全メンバーの比べ（構造化束縛で取り出し、メンバーが増えたらコンパイルを止める） ----

bool same(const GridXY& a, const GridXY& b) {
    const auto& [apx, apy] = a;
    const auto& [bpx, bpy] = b;
    return apx == bpx && apy == bpy;
}

bool same(const Z15Pixel& a, const Z15Pixel& b) {
    const auto& [agx, agy] = a;
    const auto& [bgx, bgy] = b;
    return agx == bgx && agy == bgy;
}

bool same(const MeshBounds& a, const MeshBounds& b) {
    const auto& [asouth, awest, anorth, aeast] = a;
    const auto& [bsouth, bwest, bnorth, beast] = b;
    return asouth == bsouth && awest == bwest && anorth == bnorth && aeast == beast;
}

bool same(const AnalysisBox& a, const AnalysisBox& b) {
    const auto& [abounds, ax0, ax1, ay0, ay1] = a;
    const auto& [bbounds, bx0, bx1, by0, by1] = b;
    return same(abounds, bbounds) && ax0 == bx0 && ax1 == bx1 && ay0 == by0 && ay1 == by1;
}

bool same(const GridRange& a, const GridRange& b) {
    const auto& [ameshes, az14, abox, apicks] = a;
    const auto& [bmeshes, bz14, bbox, bpicks] = b;
    return ameshes == bmeshes && az14 == bz14 && same(abox, bbox) &&
           std::equal(apicks.begin(), apicks.end(), bpicks.begin(), bpicks.end(), [](const auto& x, const auto& y) {
               return same(x.first, y.first) && same(x.second, y.second);
           });
}

bool same(const ElevationGrid& a, const ElevationGrid& b) {
    const auto& [awidth, aheight, avalues] = a;
    const auto& [bwidth, bheight, bvalues] = b;
    return awidth == bwidth && aheight == bheight && avalues == bvalues;
}

bool same(const TerrainImage& a, const TerrainImage& b) {
    const auto& [awidth, aheight, argb] = a;
    const auto& [bwidth, bheight, brgb] = b;
    return awidth == bwidth && aheight == bheight && argb == brgb;
}

bool same(const Component& a, const Component& b) {
    const auto& [app, acp, apar, ape, ace, akey, aborder, ares] = a;
    const auto& [bpp, bcp, bpar, bpe, bce, bkey, bborder, bres] = b;
    return app == bpp && acp == bcp && apar == bpar && ape == bpe && ace == bce && akey == bkey &&
           aborder == bborder && ares == bres;
}

bool same(const PeakColRow& a, const PeakColRow& b) {
    const auto& [apeak, ape, alat, alon, ace, aprom, ares, amargin] = a;
    const auto& [bpeak, bpe, blat, blon, bce, bprom, bres, bmargin] = b;
    return same(apeak, bpeak) && ape == bpe && alat == blat && alon == blon && ace == bce && aprom == bprom &&
           ares == bres && amargin == bmargin;
}

bool same(const PeakCsvRow& a, const PeakCsvRow& b) {
    const auto& [arow, alat, alon] = a;
    const auto& [brow, blat, blon] = b;
    return same(arow, brow) && alat == blat && alon == blon;
}

bool same(const ZoneThreshold& a, const ZoneThreshold& b) {
    const auto& [akey, aexclusive] = a;
    const auto& [bkey, bexclusive] = b;
    return akey == bkey && aexclusive == bexclusive;
}

bool same(const ZoneVertex& a, const ZoneVertex& b) {
    const auto& [alat, alon] = a;
    const auto& [blat, blon] = b;
    return alat == blat && alon == blon;
}

bool same(const std::vector<ZoneVertex>& a, const std::vector<ZoneVertex>& b) {
    return std::equal(a.begin(), a.end(), b.begin(), b.end(),
                      [](const ZoneVertex& x, const ZoneVertex& y) { return same(x, y); });
}

bool same(const UnresolvedPeak& a, const UnresolvedPeak& b) {
    const auto& [alat_text, alon_text, alat, alon] = a;
    const auto& [blat_text, blon_text, blat, blon] = b;
    return alat_text == blat_text && alon_text == blon_text && alat == blat && alon == blon;
}

bool same(const TargetPeak& a, const TargetPeak& b) {
    const auto& [apeak, apixel] = a;
    const auto& [bpeak, bpixel] = b;
    return same(apeak, bpeak) && same(apixel, bpixel);
}

bool same(const ZonePolygon& a, const ZonePolygon& b);

// 要素の数と順と各要素
template <class T>
bool same_each(const std::vector<T>& a, const std::vector<T>& b) {
    return std::equal(a.begin(), a.end(), b.begin(), b.end(), [](const T& x, const T& y) { return same(x, y); });
}

bool same(const ZonePolygon& a, const ZonePolygon& b) {
    const auto& [aouter, aholes] = a;
    const auto& [bouter, bholes] = b;
    return same(aouter, bouter) && same_each(aholes, bholes);
}

// ---- 行と印の字句 ----

std::string joined(const MeshSet& meshes) {
    std::string text;
    for (const std::string& mesh : meshes) {
        text += (text.empty() ? "" : ",") + mesh;
    }
    return text.empty() ? "-" : text;
}

MeshSet split(const std::string& text) {
    MeshSet meshes;
    std::size_t begin = 0;
    while (begin <= text.size()) {
        const std::size_t end = std::min(text.find(',', begin), text.size());
        meshes.insert(text.substr(begin, end - begin));
        begin = end + 1;
    }
    return meshes;
}

std::string size_text(const ElevationGrid& grid) {
    return std::to_string(grid.width) + "x" + std::to_string(grid.height);
}

std::string suffix(const std::string& marks) { return stub_script.trace ? " " + marks : std::string(); }

// 控えた値のうち equal が真になる最初の呼び出しの番号。無ければ !
template <class T, class Equal>
std::string mark_of(const Returned<T>& returned, Equal equal) {
    for (const auto& [k, value] : returned) {
        if (equal(value)) {
            return std::to_string(k);
        }
    }
    return "!";
}

std::string window_mark(const MeshSet& window) {
    const auto equal = [&](const MeshSet& value) { return value == window; };
    const std::string normal = mark_of(records.normal_windows, equal);
    if (normal != "!") {
        return "n" + normal;
    }
    const std::string pattern = mark_of(records.pattern_windows, equal);
    return pattern != "!" ? "p" + pattern : "!";
}

std::string grid_mark(const ElevationGrid& grid) {
    return mark_of(records.grids, [&](const GridResult& value) { return same(value.grid, grid); });
}

std::string range_mark(const GridRange& range) {
    return mark_of(records.grids, [&](const GridResult& value) { return same(value.range, range); });
}

std::string row_mark(const PeakCsvRow& row) {
    for (const auto& [k, rows] : records.csv_rows) {
        for (std::size_t i = 0; i < rows.size(); ++i) {
            if (same(rows[i], row)) {
                return std::to_string(k) + "-" + std::to_string(i + 1);
            }
        }
    }
    return "!";
}

std::string rows_mark(const std::vector<PeakCsvRow>& rows) {
    return mark_of(records.csv_rows, [&](const auto& value) { return same_each(value, rows); });
}

std::string marks_mark(const std::vector<std::uint64_t>& marks) {
    if (std::all_of(marks.begin(), marks.end(), [](std::uint64_t word) { return word == 0; })) {
        return "0";
    }
    return mark_of(records.marks, [&](const auto& value) { return value == marks; });
}

std::string pixels_mark(const std::vector<std::int64_t>& pixels) {
    return mark_of(records.fills, [&](const ZoneFill& value) { return value.pixels == pixels; });
}

std::string outline_mark(const std::vector<ZonePolygon>& polygons) {
    return mark_of(records.outlines, [&](const auto& value) { return same_each(value, polygons); });
}

std::string zones_mark(const std::vector<RowZones>& zones) {
    std::string text;
    for (const RowZones& zone : zones) {
        const auto& [delete_zone, delete_complete, activation_zone, activation_complete] = zone;
        text += (text.empty() ? "" : ",");
        text += "A" + outline_mark(activation_zone) + "D" + outline_mark(delete_zone);
    }
    return text.empty() ? "-" : text;
}

std::string group_mark(const std::vector<TargetPeak>& peaks) {
    if (peaks.empty()) {
        return "-";
    }
    for (std::size_t i = 0; i < stub_script.groups.size(); ++i) {
        if (same_each(stub_script.groups[i], peaks)) {
            return std::to_string(i + 1);
        }
    }
    return "!";
}

// 行を出してから台本を見る。戻り値はその関数の何回目の呼び出しか
int called(const std::string& name, const std::string& line) {
    const int k = ++records.calls[name];
    log_info("stub: " + name + " " + line);
    const std::string here = name + "#" + std::to_string(k);
    if (stub_script.fail == here) {
        log_error("stub", "stub");
        throw ExitRequest(EXIT_ERROR);
    }
    if (stub_script.runtime == here) {
        throw std::runtime_error("stub runtime");
    }
    if (stub_script.signal == here) {
        std::raise(SIGTERM);
    }
    return k;
}

// ---- 返す値 ----

GridResult grid_result(int k, const MeshSet& meshes, bool z14) {
    GridResult result;
    result.range.z14 = z14;
    if (!stub_script.trace) {
        result.grid.width = 4;
        result.grid.height = 3;
        result.grid.values.assign(12, 0.0f);
        result.range.meshes = meshes;
        return result;
    }
    result.grid.width = k % 2 == 1 ? 24 : 15;
    result.grid.height = k % 2 == 1 ? 8 : 13;
    for (int i = 0; i < result.grid.width * result.grid.height; ++i) {
        result.grid.values.push_back(static_cast<float>(1000 * k + i) + 0.25f);
    }
    result.range.meshes = {std::to_string(9000 + k), std::to_string(9100 + k), std::to_string(9200 + k)};
    const double base = 100 * k + 0.1;
    result.range.box.bbox = {base + 1, base + 2, base + 3, base + 4};
    result.range.box.x_min = 100 * k + 5;
    result.range.box.x_max = 100 * k + 6;
    result.range.box.y_min = 100 * k + 7;
    result.range.box.y_max = 100 * k + 8;
    if (z14) {
        for (int i = 0; i < 3; ++i) {
            const int n = 100 * k + 10 * i;
            result.range.picks[GridXY{n, n + 1}] = Z15Pixel{n + 2, n + 3};
        }
    }
    return result;
}

std::vector<Component> three_components(int first) {
    std::vector<Component> components(3);
    for (int j = 0; j < 3; ++j) {
        const int n = first + 10 * j;
        Component& c = components[static_cast<std::size_t>(j)];
        c.peak_pixel = n;
        c.col_pixel = n + 1;
        c.parent = static_cast<std::uint32_t>(n + 2);
        c.peak_elevation = static_cast<float>(n) + 3.25f;
        c.col_elevation = static_cast<float>(n) + 4.25f;
        c.key_col = j == 0 ? KeyCol::Undecided : j == 1 ? KeyCol::Pixel : KeyCol::Sea;
        c.border = j != 1;
        c.key_col_resolved = j != 0;
    }
    return components;
}

PeakColRow col_row(int n, std::size_t i) {
    PeakColRow row;
    row.peak = {n, n + 1};
    row.peak_elevation = static_cast<float>(n) + 2.25f;
    row.col_lat = (n + 3) + 0.1;
    row.col_lon = (n + 4) + 0.1;
    row.col_elevation = static_cast<float>(n) + 5.25f;
    row.prominence = i == 1 ? 0.0f : static_cast<float>(n) + 6.25f;
    row.key_col_resolved = i % 2 == 1;
    row.col_margin_px = n + 7;
    return row;
}

std::vector<ZonePolygon> three_polygons(int k) {
    std::vector<ZonePolygon> polygons(3);
    for (std::size_t p = 0; p < polygons.size(); ++p) {
        polygons[p].holes.resize(3);
        for (std::size_t r = 0; r < 4; ++r) {
            std::vector<ZoneVertex>& ring = r == 0 ? polygons[p].outer : polygons[p].holes[r - 1];
            for (int v = 0; v < 5; ++v) {
                const std::string tail = std::to_string(k) + "-" + std::to_string(p) + "-" + std::to_string(r) +
                                         "-" + std::to_string(v % 4);
                ring.push_back({"a" + tail, "o" + tail});
            }
        }
    }
    return polygons;
}

}  // namespace

void stub_reset() {
    stub_script = StubScript{};
    records = Records{};
}

// ---- 窓と省略 ----

std::set<std::string> normal_window(const std::string& center, const std::set<std::string>& meshes) {
    const int k = called("normal_window",
                         center + " " + joined(meshes) + suffix("n=" + std::to_string(meshes.size())));
    MeshSet window{center};
    if (!stub_script.normal_window_set.empty()) {
        window = split(stub_script.normal_window_set);
    } else if (stub_script.trace) {
        window = {center, std::to_string(7000 + k), std::to_string(8000 + k)};
    }
    records.normal_windows[k] = window;
    return window;
}

std::set<std::string> pattern_window(const std::string& target, int n, const std::string& corner,
                                     const std::set<std::string>& existing) {
    const int k = called("pattern_window", target + " " + std::to_string(n) + " " + corner + " " +
                                               joined(existing) + suffix("n=" + std::to_string(existing.size())));
    MeshSet window{target};
    if (!stub_script.pattern_window_set.empty()) {
        window = split(stub_script.pattern_window_set);
    } else if (stub_script.trace) {
        window = {target, std::to_string(7100 + k), std::to_string(8100 + k)};
    }
    records.pattern_windows[k] = window;
    return window;
}

PatternCover is_pattern_covered(const std::string& csv_dir, const std::string& target,
                                const std::set<std::string>& window, int n) {
    const int k = called("is_pattern_covered", csv_dir + " " + target + " " + joined(window) + " " +
                                                   std::to_string(n) + suffix("s=" + window_mark(window)));
    PatternCover cover;
    const auto index = static_cast<std::size_t>(k - 1);
    if (index < stub_script.cover.size() && stub_script.cover[index]) {
        cover.covered = true;
        cover.meshset_path = "/m/" + std::to_string(k) + ".meshset";
    }
    return cover;
}

void check_mesh_tiles(const std::set<std::string>& meshes, const std::string& tiles_dir, bool check_dem10b) {
    called("check_mesh_tiles", joined(meshes) + " " + tiles_dir + " " + (check_dem10b ? "1" : "0") +
                                   suffix("s=" + window_mark(meshes)));
}

// ---- グリッド ----

GridResult build_grid_z15(const std::set<std::string>& meshes, const std::string& tiles_dir) {
    const int k = called("build_grid_z15",
                         joined(meshes) + " " + tiles_dir + suffix("s=" + window_mark(meshes)));
    GridResult result = grid_result(k, meshes, false);
    records.grids[k] = result;
    return result;
}

GridResult build_grid_z14(const std::set<std::string>& meshes, const std::vector<TargetPeak>& peaks,
                          const std::string& tiles_dir) {
    const int k = called("build_grid_z14", joined(meshes) + " " + std::to_string(peaks.size()) + " " + tiles_dir +
                                               suffix("s=" + window_mark(meshes) + " t=" + group_mark(peaks)));
    GridResult result = grid_result(k, meshes, true);
    records.grids[k] = result;
    return result;
}

// ---- 標高地形図 ----

TerrainImage render_terrain(const ElevationGrid& grid, const GridRange& range, const std::string& analysis_id) {
    const int k = called("render_terrain", size_text(grid) + " " + analysis_id +
                                               suffix("v=" + grid_mark(grid) + " x=" + range_mark(range)));
    TerrainImage image;
    image.width = stub_script.trace ? 3 : 1;
    image.height = stub_script.trace ? 2 : 1;
    image.rgb.assign(static_cast<std::size_t>(image.width * image.height * 3), 0);
    if (stub_script.trace) {
        for (std::size_t i = 0; i < image.rgb.size(); ++i) {
            image.rgb[i] = static_cast<std::uint8_t>(18 * static_cast<std::size_t>(k) + i);
        }
    }
    records.images[k] = image;
    return image;
}

void write_terrain_png(const TerrainImage& image, const std::string& analysis_id, const std::string& images_dir) {
    const std::string mark = mark_of(records.images, [&](const TerrainImage& value) { return same(value, image); });
    called("write_terrain_png", analysis_id + " " + images_dir + suffix("i=" + mark));
}

// ---- 走査 ----

std::vector<std::int64_t> make_scan_order(const ElevationGrid& grid) {
    const int k = called("make_scan_order", size_text(grid) + suffix("v=" + grid_mark(grid)));
    std::vector<std::int64_t> order{0};
    if (stub_script.trace) {
        order = {100 * k, 100 * k + 1, 100 * k + 2};
    }
    records.orders[k] = order;
    return order;
}

std::vector<Component> scan_peaks_and_cols(const ElevationGrid& grid, const std::vector<std::int64_t>& order) {
    const std::string mark = mark_of(records.orders, [&](const auto& value) { return value == order; });
    const int k = called("scan_peaks_and_cols",
                         std::to_string(order.size()) + suffix("v=" + grid_mark(grid) + " o=" + mark));
    std::vector<Component> components = stub_script.trace ? three_components(100 * k) : std::vector<Component>(1);
    records.scanned[k] = components;
    return components;
}

std::vector<Component> apply_sea_level_rule(std::vector<Component> components) {
    const std::string mark =
        mark_of(records.scanned, [&](const auto& value) { return same_each(value, components); });
    const int k = called("apply_sea_level_rule", std::to_string(components.size()) + suffix("c=" + mark));
    if (stub_script.trace) {
        components = three_components(100 * k + 50);
    }
    records.sea_level[k] = components;
    return components;
}

std::vector<PeakColRow> build_col_list(const std::vector<Component>& components, int width, int height,
                                       const GridRange& range) {
    const std::string mark =
        mark_of(records.sea_level, [&](const auto& value) { return same_each(value, components); });
    const int k = called("build_col_list", std::to_string(components.size()) + " " + std::to_string(width) + " " +
                                               std::to_string(height) +
                                               suffix("c=" + mark + " x=" + range_mark(range)));
    std::vector<PeakColRow> rows(stub_script.rows);
    if (stub_script.trace) {
        for (std::size_t i = 0; i < rows.size(); ++i) {
            rows[i] = col_row(100 * k + 10 * static_cast<int>(i), i);
        }
    }
    records.col_rows[k] = rows;
    return rows;
}

// ---- CSV と早期終了 ----

std::vector<PeakCsvRow> filter_peak_rows(const std::vector<PeakColRow>& rows, const GridRange& range,
                                         const std::string& analysis_id, long long prominence_primary_m,
                                         const std::vector<TargetPeak>& peaks) {
    const std::string mark = mark_of(records.col_rows, [&](const auto& value) { return same_each(value, rows); });
    const int k = called("filter_peak_rows",
                         std::to_string(rows.size()) + " " + analysis_id + " " +
                             std::to_string(prominence_primary_m) + " " + std::to_string(peaks.size()) +
                             suffix("r=" + mark + " x=" + range_mark(range) + " t=" + group_mark(peaks)));
    std::vector<PeakCsvRow> result;
    if (stub_script.trace) {
        for (std::size_t i = 1; i < stub_script.rows; ++i) {
            PeakCsvRow row;
            row.lat_text = "f" + std::to_string(k) + "-" + std::to_string(i);
            row.lon_text = "l" + std::to_string(k) + "-" + std::to_string(i);
            row.row = col_row(100 * k + 5000 + 10 * static_cast<int>(i), i);
            result.push_back(row);
        }
    } else {
        for (std::size_t i = 0; i < rows.size(); ++i) {
            PeakCsvRow row;
            row.lat_text = "r" + std::to_string(i);
            result.push_back(row);
        }
    }
    records.csv_rows[k] = result;
    return result;
}

void write_peak_csv(const std::vector<PeakCsvRow>& rows, const std::string& analysis_id,
                    const std::string& csv_dir) {
    called("write_peak_csv",
           std::to_string(rows.size()) + " " + analysis_id + " " + csv_dir + suffix("w=" + rows_mark(rows)));
}

std::set<Z15Pixel> read_back_peak_csv(const std::string& path, const std::vector<TargetPeak>& peaks, int n) {
    const int k = called("read_back_peak_csv", path + " " + std::to_string(peaks.size()) + " " +
                                                   std::to_string(n) + suffix("t=" + group_mark(peaks)));
    std::set<Z15Pixel> pixels;
    const auto index = static_cast<std::size_t>(k - 1);
    if (index < stub_script.confirm.size()) {
        for (const std::size_t i : stub_script.confirm[index]) {
            pixels.insert(peaks.at(i).pixel);
        }
    }
    return pixels;
}

// ---- ゾーン ----

ZoneFill fill_zone(const PeakCsvRow& row, ZoneKind kind, const ElevationGrid& grid, const GridRange& range,
                   long long activation_zone_drop_m, long long delete_zone_max_drop_m,
                   std::vector<std::uint64_t>& marks) {
    const int k = called("fill_zone", std::string(kind == ZoneKind::Activation ? "A" : "D") + " " + row.lat_text +
                                          " " + std::to_string(activation_zone_drop_m) + " " +
                                          std::to_string(delete_zone_max_drop_m) + " " +
                                          std::to_string(marks.size()) +
                                          suffix("w=" + row_mark(row) + " v=" + grid_mark(grid) +
                                                 " x=" + range_mark(range) + " m=" + marks_mark(marks)));
    ZoneFill fill;
    fill.pixels = {0};
    fill.threshold.exclusive = kind == ZoneKind::Delete;
    if (stub_script.trace) {
        fill.pixels = {100 * k + 60, 100 * k + 61, 100 * k + 62};
        fill.threshold.key = 100 * k + 63;
        fill.threshold.exclusive = k % 3 == 0;
        for (std::size_t w = 0; w < marks.size(); ++w) {
            marks[w] = 1000 * static_cast<std::uint64_t>(k) + w;
        }
        records.marks[k] = marks;
    }
    records.fills[k] = fill;
    return fill;
}

bool judge_area_complete(const std::vector<std::int64_t>& pixels, const ZoneThreshold& threshold,
                         const ElevationGrid& grid, const GridRange& range,
                         const std::set<std::string>& japan_meshes,
                         const std::set<std::string>& excluded_meshes) {
    const std::string threshold_mark =
        mark_of(records.fills, [&](const ZoneFill& value) { return same(value.threshold, threshold); });
    const int k = called("judge_area_complete",
                         std::to_string(pixels.size()) + " " + joined(japan_meshes) + " " + joined(excluded_meshes) +
                             suffix("n=" + std::to_string(japan_meshes.size()) + "/" +
                                    std::to_string(excluded_meshes.size()) + " p=" + pixels_mark(pixels) +
                                    " h=" + threshold_mark + " v=" + grid_mark(grid) + " x=" + range_mark(range)));
    if (!stub_script.trace) {
        return threshold.exclusive;
    }
    return k % 7 == 1 || k % 7 == 2 || k % 7 == 4;
}

std::vector<ZonePolygon> trace_outline(const std::vector<std::int64_t>& pixels, const GridRange& range) {
    const int k = called("trace_outline", std::to_string(pixels.size()) +
                                              suffix("p=" + pixels_mark(pixels) + " x=" + range_mark(range)));
    std::vector<ZonePolygon> polygons = stub_script.trace ? three_polygons(k) : std::vector<ZonePolygon>(1);
    records.outlines[k] = polygons;
    return polygons;
}

void write_zone_geojson(const std::vector<PeakCsvRow>& rows, const std::vector<RowZones>& zones,
                        const std::string& analysis_id, const std::string& csv_dir) {
    std::string flags;
    for (const RowZones& zone : zones) {
        flags += (flags.empty() ? "" : ",");
        flags += std::string("A") + (zone.activation_complete ? "1" : "0") + "D" + (zone.delete_complete ? "1" : "0");
    }
    called("write_zone_geojson", std::to_string(rows.size()) + " " + std::to_string(zones.size()) + " " +
                                     (flags.empty() ? "-" : flags) + " " + analysis_id + " " + csv_dir +
                                     suffix("w=" + rows_mark(rows) + " z=" + zones_mark(zones)));
}

// ---- 出力の記録 ----

void write_meshset(const std::set<std::string>& meshes, const std::string& analysis_id, const std::string& csv_dir) {
    called("write_meshset",
           joined(meshes) + " " + analysis_id + " " + csv_dir + suffix("s=" + window_mark(meshes)));
}
