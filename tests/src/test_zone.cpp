#include "convert.hpp"
#include "csv.hpp"
#include "grid.hpp"
#include "zone.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <unistd.h>

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <random>
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>
#include <utility>
#include <vector>

namespace {

namespace fs = std::filesystem;
using Pixels = std::vector<std::int64_t>;
using Marks = std::vector<std::uint64_t>;
using Meshes = std::set<std::string>;

// ---- 同じプロセス（UT 6.8 の準備）の出力を捕まえる部分 ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_zone_XXXXXX").string();
        if (mkdtemp(name.data()) == nullptr) {
            throw std::runtime_error("mkdtemp");
        }
        path = name;
    }
    TempDir(const TempDir&) = delete;
    TempDir& operator=(const TempDir&) = delete;
    ~TempDir() {
        std::error_code ec;
        fs::remove_all(path, ec);
    }
    std::string sub(const std::string& name) const { return path + "/" + name; }
};

// 記述子 1 か 2 を一時のファイルに付け替え、抜けるときに戻す
class Redirect {
public:
    Redirect(int fd, const std::string& path) : fd_(fd), saved_(dup(fd)) {
        const int file = open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
        if (saved_ < 0 || file < 0 || dup2(file, fd_) < 0) {
            throw std::runtime_error("Redirect");
        }
        close(file);
    }
    Redirect(const Redirect&) = delete;
    Redirect& operator=(const Redirect&) = delete;
    ~Redirect() {
        dup2(saved_, fd_);
        close(saved_);
    }

private:
    int fd_;
    int saved_;
};

std::string read_bytes(const std::string& path) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        throw std::runtime_error("read_bytes: " + path);
    }
    return std::string(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
}

struct Output {
    std::string out;
    std::string err;
};

// 呼び出しの間の標準出力と標準エラー出力を捕まえる。付け替えの間は EXPECT を置かない
Output capture_output(const std::function<void()>& call) {
    const TempDir capture;
    std::fflush(nullptr);
    {
        const Redirect out(1, capture.sub("stdout"));
        const Redirect err(2, capture.sub("stderr"));
        call();
        std::fflush(nullptr);
    }
    return {read_bytes(capture.sub("stdout")), read_bytes(capture.sub("stderr"))};
}

// std::invalid_argument を投げれば真（ほかの例外はそのまま出る）
bool throws_invalid_argument(const std::function<void()>& call) {
    try {
        call();
    } catch (const std::invalid_argument&) {
        return true;
    }
    return false;
}

// ---- 基本の範囲、広い bbox、小さいグリッド（UT 6.8 の準備） ----

constexpr int width = 514;
constexpr int height = 258;
constexpr long long activation_drop_m = 25;
constexpr long long delete_drop_m = 250;

GridRange base_range() {
    GridRange range;
    range.meshes = {"5235"};
    range.z14 = false;
    range.box.bbox = mesh_to_latlon("5235");
    range.box.x_min = 28671;
    range.box.x_max = 28672;
    range.box.y_min = 12979;
    range.box.y_max = 12979;
    return range;
}

GridRange wide_range() {
    GridRange range = base_range();
    range.box.bbox = MeshBounds{34.666666666666664, 134.0, 35.333333333333336, 136.0};
    return range;
}

constexpr std::int64_t number(int px, int py) {
    return static_cast<std::int64_t>(py) * width + px;
}

struct Pixel {
    int px;
    int py;
    float value;
};

void put(ElevationGrid& grid, int px, int py, float value) {
    grid.values[static_cast<std::size_t>(number(px, py))] = value;
}

ElevationGrid small_grid(const std::vector<Pixel>& pixels) {
    ElevationGrid grid;
    grid.width = width;
    grid.height = height;
    grid.values.assign(static_cast<std::size_t>(width) * height, 0.0f);
    for (const Pixel& p : pixels) {
        put(grid, p.px, p.py, p.value);
    }
    return grid;
}

Marks new_marks() {
    return Marks(static_cast<std::size_t>((static_cast<std::int64_t>(width) * height + 63) / 64), 0);
}

PeakCsvRow peak_row(int px, int py, float peak_elevation) {
    PeakCsvRow row;
    row.row.peak = GridXY{px, py};
    row.row.peak_elevation = peak_elevation;
    row.lat_text = "34.99952318";
    row.lon_text = "135.00184536";
    return row;
}

PeakCsvRow resolved_row(int px, int py, float peak_elevation, float col_elevation) {
    PeakCsvRow row = peak_row(px, py, peak_elevation);
    row.row.col_elevation = col_elevation;
    row.row.key_col_resolved = true;
    return row;
}

// ---- 期待の形の書き方: 塗った画素は番号を昇順に並べた集合で比べる ----

Pixels sorted(Pixels pixels) {
    std::sort(pixels.begin(), pixels.end());
    return pixels;
}

void expect_painted(const ZoneFill& got, const Pixels& expected, std::int64_t peak) {
    EXPECT_EQ(sorted(got.pixels), sorted(expected));
    ASSERT_FALSE(got.pixels.empty());
    EXPECT_EQ(got.pixels.front(), peak);
}

void expect_threshold(const ZoneThreshold& got, std::int64_t key, bool exclusive) {
    EXPECT_EQ(got.key, key);
    EXPECT_EQ(got.exclusive, exclusive);
}

// ---- UT 01・05・06 の準備 ----

ElevationGrid grid_001() {
    return small_grid({{300, 100, 1000.0f},
                       {301, 100, 975.0f},
                       {302, 100, 974.99f},
                       {299, 101, 980.0f},
                       {298, 102, 990.0f},
                       {297, 103, 990.0f},
                       {299, 99, -9999.0f},
                       {295, 105, 990.0f}});
}

ZoneFill call_001(const ElevationGrid& grid, const GridRange& range, Marks& marks) {
    return fill_zone(peak_row(300, 100, 1000.0f), ZoneKind::Activation, grid, range, activation_drop_m,
                     delete_drop_m, marks);
}

void expect_001(const ZoneFill& got) {
    expect_painted(got,
                   {number(300, 100), number(301, 100), number(299, 101), number(298, 102), number(297, 103)},
                   number(300, 100));
    expect_threshold(got.threshold, 97500, false);
}

// ---- 期待の形の書き方: 環は角 (cx, cy) の並びで書き、各角を文字列にして比べる（基本の範囲） ----

using Cells = std::vector<std::pair<int, int>>;                 // 画素か角の (x, y) の並び
using Ring = std::vector<std::pair<std::string, std::string>>;  // (緯度, 経度)
using Polygon = std::vector<Ring>;                              // 先頭が外周、続きが穴

Ring text_ring(const std::vector<ZoneVertex>& vertices) {
    Ring ring;
    for (const ZoneVertex& v : vertices) {
        ring.emplace_back(v.lat_text, v.lon_text);
    }
    return ring;
}

std::vector<Polygon> text_shape(const std::vector<ZonePolygon>& polygons) {
    std::vector<Polygon> shape;
    for (const ZonePolygon& polygon : polygons) {
        Polygon rings{text_ring(polygon.outer)};
        for (const auto& hole : polygon.holes) {
            rings.push_back(text_ring(hole));
        }
        shape.push_back(rings);
    }
    return shape;
}

Ring corner_ring(const Cells& corners) {
    Ring ring;
    for (const auto& [cx, cy] : corners) {
        const LatLon c = tile_to_latlon(7339775 + cx, 3322623 + cy, 23);
        ring.emplace_back(format_coord(c.lat), format_coord(c.lon));
    }
    return ring;
}

std::vector<Polygon> expected_shape(const std::vector<std::vector<Cells>>& polygons) {
    std::vector<Polygon> shape;
    for (const auto& polygon : polygons) {
        Polygon rings;
        for (const Cells& corners : polygon) {
            rings.push_back(corner_ring(corners));
        }
        shape.push_back(rings);
    }
    return shape;
}

std::vector<ZonePolygon> outline_of(const Cells& pixels) {
    Pixels numbers;
    for (const auto& [px, py] : pixels) {
        numbers.push_back(number(px, py));
    }
    return trace_outline(numbers, base_range());
}

// ---- UT 18 の期待の性質 ----

using Walk = std::vector<std::pair<long long, long long>>;  // 閉じる頂点を含む角の並び

// 頂点の文字列を、UT 18 の (2) の式でグリッドの角 (cx, cy) に戻す
Walk corners_of(const std::vector<ZoneVertex>& ring) {
    const double pi = std::acos(-1.0);
    const double scale = 8388608.0;  // 2^23
    Walk walk;
    for (const ZoneVertex& vertex : ring) {
        const double r = std::stod(vertex.lat_text) * pi / 180.0;
        const long long gx = std::llround((std::stod(vertex.lon_text) + 180.0) / 360.0 * scale);
        const long long gy = std::llround((1.0 - std::log(std::tan(r) + 1.0 / std::cos(r)) / pi) / 2.0 * scale);
        walk.emplace_back(gx - 7339775, gy - 3322623);
    }
    return walk;
}

// LLD 6.8.3 の trace_outline の 7 の A
long long area_of(const Walk& ring) {
    long long a = 0;
    for (std::size_t i = 0; i + 1 < ring.size(); ++i) {
        a += ring[i + 1].first * ring[i].second - ring[i].first * ring[i + 1].second;
    }
    return a;
}

// 画素 (px, py) の中心から東への半直線と、縦の辺の交わりの数が奇数なら内側
bool encloses(const Walk& ring, int px, int py) {
    bool inside = false;
    for (std::size_t i = 0; i + 1 < ring.size(); ++i) {
        const auto& [x0, y0] = ring[i];
        const auto& [x1, y1] = ring[i + 1];
        if (x0 == x1 && x0 > px && std::min(y0, y1) <= py && py < std::max(y0, y1)) {
            inside = !inside;
        }
    }
    return inside;
}

}  // namespace

TEST(AnalyzeTerrainZone, Ut001) {  // trace: UT-analyze_terrain_zone-001
    const ElevationGrid grid = grid_001();
    Marks marks = new_marks();
    const ZoneFill got = call_001(grid, base_range(), marks);
    expect_001(got);
    EXPECT_EQ(marks, new_marks());
}

TEST(AnalyzeTerrainZone, Ut002) {  // trace: UT-analyze_terrain_zone-002
    const ElevationGrid grid =
        small_grid({{257, 50, 500.0f}, {258, 50, 500.0f}, {256, 50, 500.0f}, {255, 50, 500.0f}});
    Marks marks = new_marks();
    const ZoneFill got = fill_zone(peak_row(258, 50, 500.0f), ZoneKind::Activation, grid, base_range(),
                                   activation_drop_m, delete_drop_m, marks);
    expect_painted(got, {number(258, 50), number(257, 50)}, number(258, 50));
}

TEST(AnalyzeTerrainZone, Ut003) {  // trace: UT-analyze_terrain_zone-003
    struct Input {
        const char* mark;
        float peak;
        bool resolved;
        float col;
        std::vector<Pixel> neighbors;
        std::int64_t key;
        bool exclusive;
        Pixels painted;
    };
    const std::vector<Pixel> pixels_b = {{301, 100, 750.0f}, {299, 100, 749.99f}};
    const Pixels painted_b = {number(300, 100), number(301, 100)};
    const std::vector<Input> inputs = {
        {"(a)", 1000.0f, true, 800.0f, {{301, 100, 800.0f}, {299, 100, 800.01f}}, 80000, true,
         {number(300, 100), number(299, 100)}},
        {"(b)", 1000.0f, true, 700.0f, pixels_b, 75000, false, painted_b},
        {"(c)", 1000.0f, false, 0.0f, pixels_b, 75000, false, painted_b},
        {"(d)", 1000.0f, true, 750.0f, {{301, 100, 750.0f}, {299, 100, 750.01f}}, 75000, true,
         {number(300, 100), number(299, 100)}},
        {"(e)", 200.0f, true, 0.0f, {{301, 100, 0.01f}}, 0, true, {number(300, 100), number(301, 100)}},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        ElevationGrid grid = small_grid(input.neighbors);
        put(grid, 300, 100, input.peak);
        PeakCsvRow row = resolved_row(300, 100, input.peak, input.col);
        row.row.key_col_resolved = input.resolved;
        Marks marks = new_marks();
        const ZoneFill got = fill_zone(row, ZoneKind::Delete, grid, base_range(), activation_drop_m,
                                       delete_drop_m, marks);
        expect_threshold(got.threshold, input.key, input.exclusive);
        expect_painted(got, input.painted, number(300, 100));
    }
}

TEST(AnalyzeTerrainZone, Ut004) {  // trace: UT-analyze_terrain_zone-004
    const ElevationGrid grid = small_grid({{300, 100, 500.0f}, {301, 100, 500.0f}});
    Marks marks = new_marks();
    const ZoneFill got = fill_zone(resolved_row(300, 100, 500.0f, 500.0f), ZoneKind::Delete, grid, base_range(),
                                   activation_drop_m, delete_drop_m, marks);
    expect_threshold(got.threshold, 50000, true);
    expect_painted(got, {number(300, 100)}, number(300, 100));
}

TEST(AnalyzeTerrainZone, Ut005) {  // trace: UT-analyze_terrain_zone-005
    const ElevationGrid grid = grid_001();
    const GridRange range = base_range();
    Marks marks = new_marks();
    {
        SCOPED_TRACE("1 回目");
        expect_001(call_001(grid, range, marks));
    }
    {
        SCOPED_TRACE("2 回目");
        expect_001(call_001(grid, range, marks));
    }
    EXPECT_EQ(marks, new_marks());
}

TEST(AnalyzeTerrainZone, Ut006) {  // trace: UT-analyze_terrain_zone-006
    struct Input {
        const char* mark;
        std::function<void(PeakCsvRow&, ElevationGrid&, GridRange&, Marks&)> change;
    };
    const std::vector<Input> inputs = {
        {"(a)", [](PeakCsvRow&, ElevationGrid&, GridRange& range, Marks&) { range.z14 = true; }},
        {"(b)", [](PeakCsvRow&, ElevationGrid& grid, GridRange&, Marks&) { grid.width = 513; }},
        {"(c)", [](PeakCsvRow&, ElevationGrid& grid, GridRange&, Marks&) { grid.values.pop_back(); }},
        {"(d)", [](PeakCsvRow&, ElevationGrid&, GridRange&, Marks& marks) { marks.pop_back(); }},
        {"(e)",
         [](PeakCsvRow& row, ElevationGrid& grid, GridRange&, Marks&) {
             row.row.peak = GridXY{513, 100};
             put(grid, 513, 100, 1000.0f);
         }},
        {"(f)",
         [](PeakCsvRow& row, ElevationGrid& grid, GridRange&, Marks&) {
             put(grid, 300, 100, 0.0f);
             row.row.peak_elevation = 0.0f;
         }},
        {"(g)", [](PeakCsvRow& row, ElevationGrid&, GridRange&, Marks&) { row.row.peak_elevation = 999.0f; }},
        {"(h)",
         [](PeakCsvRow& row, ElevationGrid& grid, GridRange&, Marks&) {
             row.row.peak = GridXY{100, 100};
             put(grid, 100, 100, 1000.0f);
         }},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        PeakCsvRow row = peak_row(300, 100, 1000.0f);
        ElevationGrid grid = grid_001();
        GridRange range = base_range();
        Marks marks = new_marks();
        input.change(row, grid, range, marks);
        bool thrown = false;
        const Output got = capture_output([&] {
            thrown = throws_invalid_argument([&] {
                fill_zone(row, ZoneKind::Activation, grid, range, activation_drop_m, delete_drop_m, marks);
            });
        });
        EXPECT_TRUE(thrown);
        EXPECT_EQ(got.err, "");
    }
}

TEST(AnalyzeTerrainZone, Ut007) {  // trace: UT-analyze_terrain_zone-007
    const ElevationGrid grid = small_grid({{300, 100, 1000.0f}});
    EXPECT_TRUE(judge_area_complete({number(300, 100)}, {97500, false}, grid, base_range(), {"5234", "5235"}, {}));
}

TEST(AnalyzeTerrainZone, Ut008) {  // trace: UT-analyze_terrain_zone-008
    const ElevationGrid grid = small_grid({{512, 100, 1000.0f}});
    EXPECT_FALSE(judge_area_complete({number(512, 100)}, {97500, false}, grid, base_range(), {"5234", "5235"}, {}));
}

TEST(AnalyzeTerrainZone, Ut009) {  // trace: UT-analyze_terrain_zone-009
    struct Input {
        const char* mark;
        float value;
        ZoneThreshold threshold;
        Meshes japan;
        Meshes excluded;
        bool complete;
    };
    const Meshes japan = {"5234", "5235"};
    const std::vector<Input> inputs = {
        {"(a)", 600.0f, {50000, false}, japan, {}, false},
        {"(b)", 400.0f, {50000, false}, japan, {}, true},
        {"(c)", 0.0f, {50000, false}, japan, {}, true},
        {"(d)", -9999.0f, {50000, false}, japan, {}, true},
        {"(e)", 600.0f, {50000, false}, {"5235"}, {}, true},
        {"(f)", 600.0f, {50000, false}, japan, {"5234"}, true},
        {"(g)", 600.0f, {60000, true}, japan, {}, true},
        {"(h)", 600.01f, {60000, true}, japan, {}, false},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const ElevationGrid grid = small_grid(
            {{257, 100, 1000.0f}, {256, 99, input.value}, {256, 100, input.value}, {256, 101, input.value}});
        EXPECT_EQ(judge_area_complete({number(257, 100)}, input.threshold, grid, base_range(), input.japan,
                                      input.excluded),
                  input.complete);
    }
}

TEST(AnalyzeTerrainZone, Ut010) {  // trace: UT-analyze_terrain_zone-010
    struct Input {
        const char* mark;
        float middle;  // (256,100) の値
        Meshes japan;
        Meshes excluded;
        bool complete;
    };
    const Meshes japan = {"5234", "5235"};
    const std::vector<Input> inputs = {
        {"(a)", -9999.0f, japan, {}, false},
        {"(b)", -9999.0f, {"5235"}, {}, true},
        {"(c)", -9999.0f, japan, {"5234"}, true},
        {"(d)", 400.0f, japan, {}, false},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const ElevationGrid grid = small_grid(
            {{257, 100, 1000.0f}, {256, 99, -9999.0f}, {256, 100, input.middle}, {256, 101, -9999.0f}});
        EXPECT_EQ(judge_area_complete({number(257, 100)}, {50000, false}, grid, wide_range(), input.japan,
                                      input.excluded),
                  input.complete);
    }
}

TEST(AnalyzeTerrainZone, Ut011) {  // trace: UT-analyze_terrain_zone-011
    struct Input {
        const char* mark;
        std::function<void(Pixels&, ElevationGrid&, GridRange&)> change;
    };
    const std::vector<Input> inputs = {
        {"(a)", [](Pixels&, ElevationGrid&, GridRange& range) { range.z14 = true; }},
        {"(b)", [](Pixels&, ElevationGrid& grid, GridRange&) { grid.height = 257; }},
        {"(c)", [](Pixels& pixels, ElevationGrid&, GridRange&) { pixels.clear(); }},
        {"(d)",
         [](Pixels& pixels, ElevationGrid&, GridRange&) {
             pixels = {static_cast<std::int64_t>(width) * height};
         }},
        {"(e)", [](Pixels& pixels, ElevationGrid&, GridRange&) { pixels = {number(100, 100)}; }},
        {"(f)",
         [](Pixels& pixels, ElevationGrid&, GridRange&) { pixels = {number(300, 100), number(513, 100)}; }},
        {"(g)", [](Pixels&, ElevationGrid& grid, GridRange&) { grid.values.pop_back(); }},
        {"(h)", [](Pixels& pixels, ElevationGrid&, GridRange&) { pixels = {number(300, 100), -1}; }},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        Pixels pixels = {number(300, 100)};
        ElevationGrid grid = small_grid({{300, 100, 1000.0f}});
        GridRange range = base_range();
        input.change(pixels, grid, range);
        EXPECT_TRUE(throws_invalid_argument(
            [&] { judge_area_complete(pixels, {97500, false}, grid, range, {"5234", "5235"}, {}); }));
    }
}

TEST(AnalyzeTerrainZone, Ut012) {  // trace: UT-analyze_terrain_zone-012
    // 2.4 の tile_to_latlon
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(text_shape(outline_of({{300, 100}})),
                  expected_shape({{{{300, 100}, {300, 101}, {301, 101}, {301, 100}, {300, 100}}}}));
    }
    {
        SCOPED_TRACE("(b)");
        const std::vector<ZonePolygon> got = outline_of({{300, 100}, {301, 100}, {302, 100}, {300, 101}});
        ASSERT_FALSE(got.empty());
        EXPECT_EQ(text_ring(got.front().outer),
                  corner_ring(
                      {{300, 100}, {300, 102}, {301, 102}, {301, 101}, {303, 101}, {303, 100}, {300, 100}}));
    }
}

TEST(AnalyzeTerrainZone, Ut013) {  // trace: UT-analyze_terrain_zone-013
    // 2.4 の tile_to_latlon
    const std::vector<ZonePolygon> got = outline_of(
        {{300, 100}, {301, 100}, {302, 100}, {300, 101}, {302, 101}, {300, 102}, {301, 102}, {302, 102}});
    EXPECT_EQ(text_shape(got), expected_shape({{{{300, 100}, {300, 103}, {303, 103}, {303, 100}, {300, 100}},
                                                {{301, 101}, {302, 101}, {302, 102}, {301, 102}, {301, 101}}}}));
}

TEST(AnalyzeTerrainZone, Ut014) {  // trace: UT-analyze_terrain_zone-014
    // 2.4 の tile_to_latlon
    EXPECT_EQ(text_shape(outline_of({{300, 100}, {301, 101}})),
              expected_shape({{{{300, 100}, {300, 101}, {301, 101}, {301, 100}, {300, 100}}},
                              {{{301, 101}, {301, 102}, {302, 102}, {302, 101}, {301, 101}}}}));
}

TEST(AnalyzeTerrainZone, Ut015) {  // trace: UT-analyze_terrain_zone-015
    // 2.4 の tile_to_latlon
    {
        SCOPED_TRACE("(a)");
        const std::vector<ZonePolygon> got = outline_of(
            {{300, 100}, {301, 100}, {302, 100}, {300, 101}, {302, 101}, {300, 102}, {301, 102}});
        EXPECT_EQ(text_shape(got),
                  expected_shape(
                      {{{{300, 100}, {300, 103}, {302, 103}, {302, 102}, {303, 102}, {303, 100}, {300, 100}},
                        {{301, 101}, {302, 101}, {302, 102}, {301, 102}, {301, 101}}}}));
    }
    {
        SCOPED_TRACE("(b)");
        const std::vector<ZonePolygon> got = outline_of({{257, 86}});
        ASSERT_FALSE(got.empty());
        const Ring outer = text_ring(got.front().outer);
        ASSERT_GE(outer.size(), 3u);
        EXPECT_EQ(outer[0], Ring::value_type("35.00001534", "135.00000000"));
        EXPECT_EQ(outer[2], Ring::value_type("34.99998019", "135.00004292"));
    }
}

TEST(AnalyzeTerrainZone, Ut016) {  // trace: UT-analyze_terrain_zone-016
    // 2.4 の tile_to_latlon
    Cells pixels;
    for (const auto& [first, last] : {std::pair(0, 6), std::pair(2, 4)}) {  // 枠と島
        for (int dy = first; dy <= last; ++dy) {
            for (int dx = first; dx <= last; ++dx) {
                if (dx == first || dx == last || dy == first || dy == last) {
                    pixels.emplace_back(300 + dx, 100 + dy);
                }
            }
        }
    }
    ASSERT_EQ(pixels.size(), 24u + 8u);
    EXPECT_EQ(text_shape(outline_of(pixels)),
              expected_shape({{{{300, 100}, {300, 107}, {307, 107}, {307, 100}, {300, 100}},
                               {{301, 101}, {306, 101}, {306, 106}, {301, 106}, {301, 101}}},
                              {{{302, 102}, {302, 105}, {305, 105}, {305, 102}, {302, 102}},
                               {{303, 103}, {304, 103}, {304, 104}, {303, 104}, {303, 103}}}}));
}

TEST(AnalyzeTerrainZone, Ut017) {  // trace: UT-analyze_terrain_zone-017
    // 2.4 の tile_to_latlon
    {
        SCOPED_TRACE("(a)");
        const std::vector<Polygon> got = text_shape(outline_of({{310, 100}, {305, 100}, {300, 101}}));
        ASSERT_EQ(got.size(), 3u);
        const Ring starts = corner_ring({{305, 100}, {310, 100}, {300, 101}});
        for (std::size_t i = 0; i < got.size(); ++i) {
            ASSERT_FALSE(got[i].front().empty());
            EXPECT_EQ(got[i].front().front(), starts[i]);
        }
    }
    {
        SCOPED_TRACE("(b)");
        Cells pixels;
        for (int py = 100; py <= 103; ++py) {
            for (int px = 300; px <= 304; ++px) {
                if (!(px == 303 && py == 101) && !(px == 301 && py == 102)) {
                    pixels.emplace_back(px, py);
                }
            }
        }
        ASSERT_EQ(pixels.size(), 18u);
        EXPECT_EQ(text_shape(outline_of(pixels)),
                  expected_shape({{{{300, 100}, {300, 104}, {305, 104}, {305, 100}, {300, 100}},
                                   {{303, 101}, {304, 101}, {304, 102}, {303, 102}, {303, 101}},
                                   {{301, 102}, {302, 102}, {302, 103}, {301, 103}, {301, 102}}}}));
    }
}

TEST(AnalyzeTerrainZone, Ut018) {  // trace: UT-analyze_terrain_zone-018
    std::mt19937 random(20261030);
    std::uniform_int_distribution<int> side(4, 14);
    std::uniform_real_distribution<double> density(0.35, 0.75);
    int cases = 0;
    while (cases < 500 && !HasFailure()) {
        const int n = side(random);
        std::bernoulli_distribution is_land(density(random));
        std::set<std::pair<int, int>> land;
        for (int py = 101; py < 100 + n - 1; ++py) {
            for (int px = 301; px < 300 + n - 1; ++px) {
                if (is_land(random)) {
                    land.emplace(px, py);
                }
            }
        }
        if (land.empty()) {
            continue;
        }
        SCOPED_TRACE("件 " + std::to_string(cases));
        ++cases;

        // 1 画素を選んで 8 近傍でつながる陸地を集める
        std::uniform_int_distribution<int> pick(0, static_cast<int>(land.size()) - 1);
        Cells collected{*std::next(land.begin(), pick(random))};
        std::set<std::pair<int, int>> painted{collected.front()};
        for (std::size_t i = 0; i < collected.size(); ++i) {
            const auto [px, py] = collected[i];
            for (int dy = -1; dy <= 1; ++dy) {
                for (int dx = -1; dx <= 1; ++dx) {
                    const std::pair<int, int> q(px + dx, py + dy);
                    if (land.count(q) != 0 && painted.insert(q).second) {
                        collected.push_back(q);
                    }
                }
            }
        }

        std::vector<std::vector<Walk>> polygons;  // 先頭が外周、続きが穴
        long long total = 0;
        for (const ZonePolygon& polygon : outline_of(collected)) {
            std::vector<std::vector<ZoneVertex>> rings{polygon.outer};
            rings.insert(rings.end(), polygon.holes.begin(), polygon.holes.end());
            std::vector<Walk> walks;
            for (const std::vector<ZoneVertex>& ring : rings) {
                // (1) 最初と最後が同じで、それ以外に同じ頂点が無い
                const Ring text = text_ring(ring);
                ASSERT_GE(text.size(), 2u);
                EXPECT_EQ(text.front(), text.back());
                const std::set<Ring::value_type> distinct(text.begin(), std::prev(text.end()));
                EXPECT_EQ(distinct.size(), text.size() - 1);
                // (2) 外周の A が正、穴が負
                const Walk walk = corners_of(ring);
                const long long a = area_of(walk);
                if (walks.empty()) {
                    EXPECT_GT(a, 0);
                } else {
                    EXPECT_LT(a, 0);
                }
                total += a;
                walks.push_back(walk);
            }
            polygons.push_back(walks);
        }
        // (3) A の和が画素の数の 2 倍
        EXPECT_EQ(total, 2 * static_cast<long long>(collected.size()));
        // (4) 窓のすべての画素の中心の内外
        for (int py = 100; py < 100 + n; ++py) {
            for (int px = 300; px < 300 + n; ++px) {
                const bool inside = std::any_of(polygons.begin(), polygons.end(), [&](const auto& walks) {
                    return encloses(walks.front(), px, py) &&
                           std::none_of(std::next(walks.begin()), walks.end(),
                                        [&](const Walk& hole) { return encloses(hole, px, py); });
                });
                EXPECT_EQ(inside, painted.count({px, py}) != 0) << "(" << px << "," << py << ")";
            }
        }
    }
}

TEST(AnalyzeTerrainZone, Ut019) {  // trace: UT-analyze_terrain_zone-019
    struct Input {
        const char* mark;
        std::function<void(Pixels&, GridRange&)> change;
    };
    const std::vector<Input> inputs = {
        {"(a)", [](Pixels&, GridRange& range) { range.z14 = true; }},
        {"(b)", [](Pixels& pixels, GridRange&) { pixels.clear(); }},
        {"(c)", [](Pixels& pixels, GridRange&) { pixels = {static_cast<std::int64_t>(width) * height}; }},
        {"(d)", [](Pixels& pixels, GridRange&) { pixels = {-1}; }},
        {"(e)", [](Pixels& pixels, GridRange&) { pixels = {number(300, 100), number(300, 100)}; }},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        Pixels pixels = {number(300, 100)};
        GridRange range = base_range();
        input.change(pixels, range);
        EXPECT_TRUE(throws_invalid_argument([&] { trace_outline(pixels, range); }));
    }
}
