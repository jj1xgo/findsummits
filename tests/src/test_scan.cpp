#include "grid.hpp"
#include "scan.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <unistd.h>

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <limits>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace {

namespace fs = std::filesystem;
using Order = std::vector<std::int64_t>;
using Components = std::vector<Component>;

// ---- 同じプロセス（UT 6.2 の準備） ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_scan_XXXXXX").string();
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

// 記述子 2 を一時のファイルに付け替え、抜けるときに戻す
class RedirectStderr {
public:
    explicit RedirectStderr(const std::string& path) : saved_(dup(2)) {
        const int file = open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
        if (saved_ < 0 || file < 0 || dup2(file, 2) < 0) {
            throw std::runtime_error("RedirectStderr");
        }
        close(file);
    }
    RedirectStderr(const RedirectStderr&) = delete;
    RedirectStderr& operator=(const RedirectStderr&) = delete;
    ~RedirectStderr() {
        dup2(saved_, 2);
        close(saved_);
    }

private:
    int saved_;
};

// start_log を呼ばず、記述子 2 を付け替えて対象の関数を呼ぶ
template <class Call>
auto same_process(const Call& call) {
    const TempDir capture;
    std::fflush(nullptr);
    const RedirectStderr err(capture.sub("stderr"));
    return call();
}

// ---- 小さいグリッド（UT 6.6 の準備） ----

struct Pixel {
    int px;
    int py;
    float value;
};

ElevationGrid small_grid(int width, int height, const std::vector<Pixel>& pixels) {
    ElevationGrid grid;
    grid.width = width;
    grid.height = height;
    grid.values.assign(static_cast<std::size_t>(static_cast<std::int64_t>(width) * height), 0.0f);
    for (const Pixel& p : pixels) {
        grid.values[static_cast<std::size_t>(static_cast<std::int64_t>(p.py) * width + p.px)] = p.value;
    }
    return grid;
}

// UT 01 の (a) のグリッド
ElevationGrid grid_001a() {
    return small_grid(6, 4,
                      {{1, 1, 100.0f},
                       {2, 1, 200.0f},
                       {3, 1, 100.0f},
                       {1, 2, -9999.0f},
                       {2, 2, 200.0f},
                       {3, 2, 50.0f},
                       {4, 2, 100.0f}});
}

// UT 01 の (a) のグリッドの 1 画素を書き換えたもの
ElevationGrid grid_001a_with(int px, int py, float value) {
    ElevationGrid grid = grid_001a();
    grid.values[static_cast<std::size_t>(static_cast<std::int64_t>(py) * grid.width + px)] = value;
    return grid;
}

// ---- 成分の書き方と比べ方（UT 6.6 の前置き） ----

Component component(std::int64_t peak_pixel, float peak_elevation, std::uint32_t parent, KeyCol key_col,
                    std::int64_t col_pixel, float col_elevation, bool resolved, bool border) {
    Component c;
    c.peak_pixel = peak_pixel;
    c.peak_elevation = peak_elevation;
    c.parent = parent;
    c.key_col = key_col;
    c.col_pixel = col_pixel;
    c.col_elevation = col_elevation;
    c.key_col_resolved = resolved;
    c.border = border;
    return c;
}

Component undecided(std::int64_t peak_pixel, float peak_elevation, std::uint32_t parent, bool border = false) {
    return component(peak_pixel, peak_elevation, parent, KeyCol::Undecided, -1, 0.0f, false, border);
}

Component merged(std::int64_t peak_pixel, float peak_elevation, std::uint32_t parent, std::int64_t col_pixel,
                 float col_elevation, bool resolved) {
    return component(peak_pixel, peak_elevation, parent, KeyCol::Pixel, col_pixel, col_elevation, resolved, false);
}

// 海面確定の後の Sea(-1/0) res=true。ほかの項目は走査の後の値のまま
Component sea(Component scanned) {
    scanned.key_col = KeyCol::Sea;
    scanned.col_pixel = -1;
    scanned.col_elevation = 0.0f;
    scanned.key_col_resolved = true;
    return scanned;
}

// border は根（parent が自分）だけを比べる
void expect_components(const Components& got, const Components& want) {
    ASSERT_EQ(got.size(), want.size());
    for (std::size_t i = 0; i < want.size(); ++i) {
        SCOPED_TRACE("[" + std::to_string(i) + "]");
        EXPECT_EQ(got[i].peak_pixel, want[i].peak_pixel);
        EXPECT_EQ(got[i].peak_elevation, want[i].peak_elevation);
        EXPECT_EQ(got[i].parent, want[i].parent);
        EXPECT_EQ(got[i].key_col, want[i].key_col);
        EXPECT_EQ(got[i].col_pixel, want[i].col_pixel);
        EXPECT_EQ(got[i].col_elevation, want[i].col_elevation);
        EXPECT_EQ(got[i].key_col_resolved, want[i].key_col_resolved);
        if (want[i].parent == i) {
            EXPECT_EQ(got[i].border, want[i].border);
        }
    }
}

struct Scanned {
    Order order;
    Components scanned;  // 走査の後
    Components after;    // 海面確定の後
};

// make_scan_order、scan_peaks_and_cols、apply_sea_level_rule の順に呼ぶ（UT 04 の順）
Scanned run_scan(const ElevationGrid& grid) {
    return same_process([&] {
        Scanned got;
        got.order = make_scan_order(grid);
        got.scanned = scan_peaks_and_cols(grid, got.order);
        got.after = apply_sea_level_rule(got.scanned);
        return got;
    });
}

Order order_of(const ElevationGrid& grid) {
    return same_process([&] { return make_scan_order(grid); });
}

}  // namespace

TEST(AnalyzeTerrainScan, Ut001) {  // trace: UT-analyze_terrain_scan-001
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(order_of(grid_001a()), (Order{8, 14, 7, 9, 16, 15}));
    }
    {
        SCOPED_TRACE("(b)");
        EXPECT_EQ(order_of(small_grid(6, 4, {{1, 1, -9999.0f}})), Order{});
    }
}

TEST(AnalyzeTerrainScan, Ut002) {  // trace: UT-analyze_terrain_scan-002
    const ElevationGrid grid = small_grid(
        7, 3, {{1, 1, 6553609 / 100.0f}, {2, 1, 6553610 / 100.0f}, {4, 1, 100.0f}, {5, 1, 100.004f}});
    EXPECT_EQ(order_of(grid), (Order{9, 8, 11, 12}));
}

TEST(AnalyzeTerrainScan, Ut003) {  // trace: UT-analyze_terrain_scan-003
    const auto expect_invalid = [](const char* mark, const ElevationGrid& grid) {
        SCOPED_TRACE(mark);
        EXPECT_THROW(order_of(grid), std::invalid_argument);
    };
    expect_invalid("(a)", small_grid(2, 4, {}));
    expect_invalid("(b)", small_grid(4, 2, {}));
    ElevationGrid short_values = small_grid(4, 4, {});
    short_values.values.resize(15);
    expect_invalid("(c)", short_values);
    expect_invalid("(d)", grid_001a_with(0, 1, 5.0f));
    expect_invalid("(e)", grid_001a_with(1, 1, -1.0f));
    expect_invalid("(f)", grid_001a_with(1, 1, std::numeric_limits<float>::quiet_NaN()));
    expect_invalid("(g)", grid_001a_with(1, 1, 83886.08f));
    expect_invalid("(h)", grid_001a_with(1, 1, std::numeric_limits<float>::infinity()));

    const auto expect_accepted = [](const char* mark, const ElevationGrid& grid) {
        SCOPED_TRACE(mark);
        EXPECT_NO_THROW(order_of(grid));
    };
    expect_accepted("(i)", grid_001a_with(1, 1, 8388607 / 100.0f));
    expect_accepted("(j)", grid_001a_with(1, 1, -9999.0f));
    expect_accepted("(k)", grid_001a_with(1, 1, 0.0f));
}

TEST(AnalyzeTerrainScan, Ut004) {  // trace: UT-analyze_terrain_scan-004
    std::vector<Pixel> pixels;
    for (int py = 2; py <= 4; ++py) {
        for (int px = 2; px <= 4; ++px) {
            pixels.push_back({px, py, (px == 3 && py == 3) ? 300.0f : 100.0f});
        }
    }
    const Scanned got = run_scan(small_grid(7, 7, pixels));
    EXPECT_EQ(got.order, (Order{24, 16, 17, 18, 23, 25, 30, 31, 32}));
    const Component c0 = undecided(24, 300.0f, 0);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0)});
    }
}

TEST(AnalyzeTerrainScan, Ut005) {  // trace: UT-analyze_terrain_scan-005
    const Scanned got = run_scan(small_grid(
        9, 5, {{2, 2, 300.0f}, {3, 2, 200.0f}, {4, 2, 150.0f}, {5, 2, 250.0f}, {6, 2, 100.0f}}));
    EXPECT_EQ(got.order, (Order{20, 23, 21, 22, 24}));
    const Component c0 = undecided(20, 300.0f, 0);
    const Component c1 = merged(23, 250.0f, 0, 22, 150.0f, true);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0, c1});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0), c1});
    }
}

TEST(AnalyzeTerrainScan, Ut006) {  // trace: UT-analyze_terrain_scan-006
    const Scanned got = run_scan(small_grid(16, 16, {{10, 10, 500.0f}, {12, 10, 500.0f}, {11, 11, 500.0f}}));
    EXPECT_EQ(got.order, (Order{170, 172, 187}));
    const Component c0 = undecided(170, 500.0f, 0);
    const Component c1 = merged(172, 500.0f, 0, 187, 500.0f, true);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0, c1});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0), c1});
    }
}

TEST(AnalyzeTerrainScan, Ut007) {  // trace: UT-analyze_terrain_scan-007
    const Scanned got =
        run_scan(small_grid(11, 11, {{5, 4, 300.0f}, {6, 6, 300.0f}, {4, 6, 200.0f}, {5, 5, 50.0f}}));
    EXPECT_EQ(got.order, (Order{49, 72, 70, 60}));
    expect_components(got.scanned, {undecided(49, 300.0f, 0), merged(72, 300.0f, 0, 60, 50.0f, true),
                                    merged(70, 200.0f, 0, 60, 50.0f, true)});
}

TEST(AnalyzeTerrainScan, Ut008) {  // trace: UT-analyze_terrain_scan-008
    struct Case {
        const char* mark;
        std::vector<Pixel> pixels;
        Order order;
        Component c0;
        Component c1;
    };
    const std::vector<Case> cases = {
        {"(a)", {{3, 2, 300.0f}, {5, 2, 200.0f}, {4, 1, 100.0f}}, {21, 23, 13},
         undecided(21, 300.0f, 0, true), merged(23, 200.0f, 0, 13, 100.0f, true)},
        {"(b)", {{3, 3, 300.0f}, {5, 1, 200.0f}, {4, 2, 100.0f}}, {30, 14, 22},
         undecided(30, 300.0f, 0, true), merged(14, 200.0f, 0, 22, 100.0f, false)},
        {"(c)", {{5, 1, 300.0f}, {3, 3, 200.0f}, {4, 2, 100.0f}}, {14, 30, 22},
         undecided(14, 300.0f, 0, true), merged(30, 200.0f, 0, 22, 100.0f, true)},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.mark);
        const Scanned got = run_scan(small_grid(9, 7, c.pixels));
        EXPECT_EQ(got.order, c.order);
        {
            SCOPED_TRACE("走査の後");
            expect_components(got.scanned, {c.c0, c.c1});
        }
        {
            SCOPED_TRACE("海面確定の後");
            // [0] は Undecided(-1/0) res=false のまま。ほかの項目は走査の後の値
            expect_components(got.after, {c.c0, c.c1});
        }
    }
}

TEST(AnalyzeTerrainScan, Ut009) {  // trace: UT-analyze_terrain_scan-009
    const Scanned got = run_scan(small_grid(
        11, 7,
        {{2, 3, 100.0f}, {3, 3, 200.0f}, {5, 3, 150.0f}, {6, 3, -9999.0f}, {7, 3, 120.0f}, {8, 3, 80.0f}}));
    EXPECT_EQ(got.order, (Order{36, 38, 40, 35, 41}));
    const Component c0 = undecided(36, 200.0f, 0);
    const Component c1 = undecided(38, 150.0f, 1);
    const Component c2 = undecided(40, 120.0f, 2);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0, c1, c2});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0), sea(c1), sea(c2)});
    }
}

TEST(AnalyzeTerrainScan, Ut010) {  // trace: UT-analyze_terrain_scan-010
    const ElevationGrid grid = grid_001a();
    const auto scan = [](const ElevationGrid& g, const Order& order) {
        return same_process([&] { return scan_peaks_and_cols(g, order); });
    };
    struct Case {
        const char* mark;
        ElevationGrid grid;
        Order order;
    };
    const std::vector<Case> cases = {
        {"(a)", grid, {14, 8, 7, 9, 16, 15}},
        {"(b)", grid, {8, 14, 7, 9, 16}},
        {"(c)", grid, {8, 14, 7, 9, 16, 16}},
        {"(d)", grid, {8, 14, 7, 9, 16, 13}},
        {"(e)", grid, {8, 14, 7, 9, 16, 24}},
        {"(f)", grid, {-1, 14, 7, 9, 16, 15}},
        {"(g)", grid, {8, 14, 7, 9, 15, 16}},
        {"(h)", grid_001a_with(0, 1, 5.0f), {8, 14, 7, 9, 16, 15}},
        {"(i)", grid, {8, 14, 7, 9, 16, 10}},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.mark);
        EXPECT_THROW(scan(c.grid, c.order), std::invalid_argument);
    }
    EXPECT_NO_THROW(scan(grid, {8, 14, 7, 9, 16, 15}));
}

TEST(AnalyzeTerrainScan, Ut011) {  // trace: UT-analyze_terrain_scan-011
    const auto apply = [](const Components& components) {
        return same_process([&] { return apply_sea_level_rule(components); });
    };
    {
        SCOPED_TRACE("(a)");
        EXPECT_THROW(apply({undecided(0, 0.0f, 0), merged(0, 0.0f, 5, 5, 10.0f, true)}), std::invalid_argument);
    }
    {
        SCOPED_TRACE("(b)");
        EXPECT_THROW(apply({undecided(0, 0.0f, 0), undecided(0, 0.0f, 0)}), std::invalid_argument);
    }
    {
        SCOPED_TRACE("(c)");
        EXPECT_THROW(apply({merged(0, 0.0f, 0, 5, 10.0f, true)}), std::invalid_argument);
    }
    {
        SCOPED_TRACE("(d)");
        EXPECT_TRUE(apply({}).empty());
    }
}

TEST(AnalyzeTerrainScan, Ut028) {  // trace: UT-analyze_terrain_scan-028
    const Scanned got = run_scan(small_grid(9, 7, {{3, 3, 300.0f}, {4, 3, 200.0f}, {5, 3, 100.0f}}));
    EXPECT_EQ(got.order, (Order{30, 31, 32}));
    const Component c0 = undecided(30, 300.0f, 0);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0)});
    }
}
