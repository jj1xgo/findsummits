#include "common.hpp"
#include "image.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <unistd.h>

#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace {

namespace fs = std::filesystem;

// ---- 一時のディレクトリ ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_image_XXXXXX").string();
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

std::string read_bytes(const std::string& path) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        throw std::runtime_error("read_bytes: " + path);
    }
    return std::string(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
}

// ---- 同じプロセス（UT 6.9 の準備。csv_dir を images_dir に読み替える） ----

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

struct Captured {
    int exits = 0;     // ExitRequest を捕まえた回数
    int code = -1;     // ExitRequest の code
    int invalid = 0;   // std::invalid_argument を捕まえた回数
    std::string err;
};

Captured render_captured(const ElevationGrid& grid, const GridRange& range, const std::string& analysis_id) {
    const TempDir tmp;
    fs::create_directory(tmp.sub("images"));
    Captured result;
    std::fflush(nullptr);
    {
        const RedirectStderr err(tmp.sub("stderr"));
        try {
            render_terrain(grid, range, analysis_id);
        } catch (const ExitRequest& e) {
            ++result.exits;
            result.code = e.code;
        } catch (const std::invalid_argument&) {
            ++result.invalid;
        }
        std::fflush(nullptr);
    }
    result.err = read_bytes(tmp.sub("stderr"));
    return result;
}

// ---- グリッドと range（UT 6.5 の前置き） ----

GridRange base_range() {
    GridRange range;
    range.meshes = {"5339"};
    range.z14 = false;
    range.box.y_min = 12900;
    return range;
}

ElevationGrid make_grid(int width, int height, float value) {
    ElevationGrid grid;
    grid.width = width;
    grid.height = height;
    grid.values.assign(static_cast<std::size_t>(width) * static_cast<std::size_t>(height), value);
    return grid;
}

void set_pixel(ElevationGrid& grid, int px, int py, float value) {
    grid.values[static_cast<std::size_t>(py) * static_cast<std::size_t>(grid.width) +
                static_cast<std::size_t>(px)] = value;
}

std::vector<std::string> split(const std::string& row) {
    std::istringstream in(row);
    std::vector<std::string> tokens;
    std::string token;
    while (in >> token) {
        tokens.push_back(token);
    }
    return tokens;
}

// 行ごとに北から、空白で区切った標高の字句で書いたグリッド
ElevationGrid grid_from_rows(const std::vector<std::string>& rows) {
    ElevationGrid grid;
    for (const std::string& row : rows) {
        const std::vector<std::string> tokens = split(row);
        for (const std::string& token : tokens) {
            grid.values.push_back(std::stof(token));
        }
        grid.width = static_cast<int>(tokens.size());
        ++grid.height;
    }
    return grid;
}

// UT-analyze_terrain_image-001 の入力（009 も使う）
ElevationGrid grid_001() {
    return grid_from_rows({"0 0 0 0 0 0", "0 120 340 560 300 0", "0 80 900 1200 450 0", "0 0 650 -9999 200 0",
                           "0 0 0 0 0 0"});
}

// ---- 色の比べ方（UT 6.5 の前置き） ----

std::size_t offset_of(const TerrainImage& image, int i, int j) {
    return (static_cast<std::size_t>(j) * static_cast<std::size_t>(image.width) + static_cast<std::size_t>(i)) * 3;
}

// 12407A と FFFFFF は 3 チャンネルとも一致、ほかは各チャンネルの差が 1 以下
void expect_color(const TerrainImage& image, int i, int j, const std::string& expected) {
    SCOPED_TRACE("画素 (" + std::to_string(i) + ", " + std::to_string(j) + ") の期待 " + expected);
    const int tolerance = (expected == "12407A" || expected == "FFFFFF") ? 0 : 1;
    const std::size_t at = offset_of(image, i, j);
    ASSERT_LT(at + 2, image.rgb.size());
    for (std::size_t c = 0; c < 3; ++c) {
        const int want = std::stoi(expected.substr(c * 2, 2), nullptr, 16);
        const int actual = image.rgb[at + c];
        EXPECT_LE(std::abs(actual - want), tolerance) << "チャンネル " << c << " の実際の値 " << actual;
    }
}

void expect_size(const TerrainImage& image, int width, int height) {
    ASSERT_EQ(image.width, width);
    ASSERT_EQ(image.height, height);
    ASSERT_EQ(image.rgb.size(), static_cast<std::size_t>(width) * static_cast<std::size_t>(height) * 3);
}

// 全画素を、行ごとに北から空白で区切った RRGGBB の期待と比べる
void expect_rows(const TerrainImage& image, const std::vector<std::string>& rows) {
    const std::size_t width = split(rows.front()).size();
    ASSERT_NO_FATAL_FAILURE(expect_size(image, static_cast<int>(width), static_cast<int>(rows.size())));
    for (std::size_t j = 0; j < rows.size(); ++j) {
        const std::vector<std::string> tokens = split(rows[j]);
        ASSERT_EQ(tokens.size(), width);
        for (std::size_t i = 0; i < width; ++i) {
            expect_color(image, static_cast<int>(i), static_cast<int>(j), tokens[i]);
        }
    }
}

bool is_sea(const TerrainImage& image, int i, int j) {
    const std::size_t at = offset_of(image, i, j);
    return image.rgb[at] == 0x12 && image.rgb[at + 1] == 0x40 && image.rgb[at + 2] == 0x7A;
}

// ---- メッセージ IM1（LLD 6.5.4 と 6.9.4 の文面の写し） ----

std::string im1(const std::string& analysis_id, const std::string& meshes, const std::string& rerun) {
    return "ERROR: 解析範囲標高グリッドに陸地の画素が無い: " + analysis_id + "（解析対象メッシュ: " + meshes +
           "）\n対処: " + meshes + " の窓のタイルの中身が、すべて海面か NODATA になっていないかを確かめてから、" +
           rerun + "\n";
}

const std::string rerun_normal =
    "止まったコマンドを同じ引数で起動し直す（それより前のメッシュの出力は残っていて、起動し直すと書き直す）";
const std::string rerun_wide_4 =
    "scripts/run_pipeline.sh --phase 3 --n 4 を起動し直す（設定ファイルを指定して起動したときは、同じ --config を付ける）";

}  // namespace

TEST(AnalyzeTerrainImage, Ut001) {  // trace: UT-analyze_terrain_image-001
    const TerrainImage image = render_terrain(grid_001(), base_range(), "3-5339");
    expect_rows(image, {"12407A 12407A 12407A 12407A 12407A 12407A",
                        "12407A 0E2F1F 023902 1C5800 093D0A 12407A",
                        "12407A 143831 A0661F FCF9F9 2B6D1F 12407A",
                        "12407A 12407A 8D9C41 12407A 2A6D46 12407A",
                        "12407A 12407A 12407A 12407A 12407A 12407A"});
}

TEST(AnalyzeTerrainImage, Ut002) {  // trace: UT-analyze_terrain_image-002
    const ElevationGrid grid = grid_from_rows({"100 100 101 101 102 102", "100 101 102 103 103 102",
                                               "101 102 104 105 104 103", "101 102 103 104 103 102",
                                               "100 101 102 102 101 101"});
    {
        SCOPED_TRACE("(a)");
        expect_rows(render_terrain(grid, base_range(), "3-5339"),
                    {"FFFFFF EBCECD EFD8D6 EBCECC F2E1E0 FFFFFF", "EDD4D2 EED6D4 F0DCDB F4E5E4 F6EAEA F4E4E3",
                     "F1DCDB F3E1E0 FAF4F3 FDFBFB FBF7F6 F8F0EF", "F4E5E4 F7EBEA F9F1F0 FBF8F8 F8F0EF F6EAEA",
                     "F1DEDD F4E4E3 F8EEEE F6E9E8 F3E2E1 F7ECEC"});
    }
    {
        SCOPED_TRACE("(b)");
        GridRange range = base_range();
        range.z14 = true;
        expect_rows(render_terrain(grid, range, "3-5339"),
                    {"FFFFFF EFD8D6 F2DFDE EBCECC F5E7E6 FFFFFF", "F1DEDC F0DBDA F1DDDC F4E5E4 F8EEEE F6EAEA",
                     "F4E4E3 F4E5E4 FAF5F5 FDFCFC FCF9F9 FAF4F4", "F8EDED F9F1F1 FAF4F4 FCFAF9 F9F2F2 F8F0EF",
                     "F5E6E6 F7EBEA FBF5F5 F7ECEB F5E6E5 FBF5F5"});
    }
}

TEST(AnalyzeTerrainImage, Ut003) {  // trace: UT-analyze_terrain_image-003
    const TerrainImage image = render_terrain(make_grid(4, 3, 100.0f), base_range(), "3-5339");
    expect_rows(image, {"FEFEFE FEFEFE FEFEFE FEFEFE", "FEFEFE FEFEFE FEFEFE FEFEFE",
                        "FEFEFE FEFEFE FEFEFE FEFEFE"});
}

TEST(AnalyzeTerrainImage, Ut004) {  // trace: UT-analyze_terrain_image-004
    ElevationGrid grid = make_grid(8000, 4, 0.0f);
    for (int c = 0; c < 8000; ++c) {
        if (c % 4 == 3) {
            set_pixel(grid, c, 0, 500.0f);
            set_pixel(grid, c, 3, 500.0f);
        }
    }
    const TerrainImage image = render_terrain(grid, base_range(), "3-5339");
    ASSERT_NO_FATAL_FAILURE(expect_size(image, 6000, 3));
    int land = 0;
    int wrong = 0;
    for (int j = 0; j < 3; ++j) {
        for (int i = 0; i < 6000; ++i) {
            const bool expected_land = ((2 * i + 1) * 8000 / 12000) % 4 == 3 && (j == 0 || j == 2);
            const bool actual_land = !is_sea(image, i, j);
            land += actual_land ? 1 : 0;
            if (actual_land != expected_land && ++wrong <= 5) {
                ADD_FAILURE() << "画素 (" << i << ", " << j << ") の海の色かどうかが期待と違う";
            }
        }
    }
    EXPECT_EQ(wrong, 0);
    EXPECT_EQ(land, 4000);
}

TEST(AnalyzeTerrainImage, Ut005) {  // trace: UT-analyze_terrain_image-005
    ElevationGrid wide = make_grid(6600, 4, 0.0f);
    for (int r = 1; r <= 2; ++r) {
        for (int c = 1; c < 6599; ++c) {
            set_pixel(wide, c, r, static_cast<float>(100 + (c % 50) * 7 + r * 3));
        }
    }
    {
        SCOPED_TRACE("(a)");
        const TerrainImage image = render_terrain(wide, base_range(), "3-5339");
        ASSERT_NO_FATAL_FAILURE(expect_size(image, 6000, 4));
        expect_color(image, 0, 1, "12407A");
        expect_color(image, 1, 1, "073808");
        expect_color(image, 2, 2, "317C36");
        expect_color(image, 2999, 1, "F8F1F1");
        expect_color(image, 3000, 2, "1F5D27");
        expect_color(image, 5998, 1, "F2E1E0");
        expect_color(image, 5999, 2, "12407A");
        expect_color(image, 0, 0, "12407A");
    }
    {
        SCOPED_TRACE("(b)");
        ElevationGrid tall = make_grid(4, 6600, 0.0f);
        for (int r = 1; r < 6599; ++r) {
            for (int c = 1; c <= 2; ++c) {
                set_pixel(tall, c, r, static_cast<float>(100 + (r % 50) * 7 + c * 3));
            }
        }
        const TerrainImage image = render_terrain(tall, base_range(), "3-5339");
        ASSERT_NO_FATAL_FAILURE(expect_size(image, 4, 6000));
        expect_color(image, 1, 0, "12407A");
        expect_color(image, 1, 1, "073909");
        expect_color(image, 2, 2, "165318");
        expect_color(image, 1, 2999, "FAF5F4");
        expect_color(image, 2, 3000, "2D7539");
        expect_color(image, 1, 5998, "F5E9E8");
        expect_color(image, 2, 5999, "12407A");
        expect_color(image, 0, 1, "12407A");
    }
    {
        SCOPED_TRACE("(c)");
        set_pixel(wide, 5, 1, 2000.0f);
        const TerrainImage image = render_terrain(wide, base_range(), "3-5339");
        ASSERT_NO_FATAL_FAILURE(expect_size(image, 6000, 4));
        expect_color(image, 0, 1, "12407A");
        expect_color(image, 1, 1, "05100D");
        expect_color(image, 2, 2, "235F5A");
        expect_color(image, 2999, 1, "042E05");
        expect_color(image, 3000, 2, "173F3B");
        expect_color(image, 5998, 1, "053107");
        expect_color(image, 5999, 2, "12407A");
        expect_color(image, 0, 0, "12407A");
    }
}

TEST(AnalyzeTerrainImage, Ut006) {  // trace: UT-analyze_terrain_image-006
    struct Case {
        const char* name;
        int width;
        int height;
        int out_width;
        int out_height;
    };
    const std::vector<Case> cases = {
        {"(a)", 6000, 3, 6000, 3},  {"(b)", 6001, 3, 6000, 3}, {"(c)", 3, 6001, 3, 6000},
        {"(d)", 8000, 10, 6000, 8}, {"(e)", 8000, 6, 6000, 5}, {"(f)", 12000, 3, 6000, 2},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.name);
        const TerrainImage image = render_terrain(make_grid(c.width, c.height, 1.0f), base_range(), "3-5339");
        EXPECT_EQ(image.width, c.out_width);
        EXPECT_EQ(image.height, c.out_height);
    }
}

TEST(AnalyzeTerrainImage, Ut007) {  // trace: UT-analyze_terrain_image-007
    ElevationGrid nodata = make_grid(3, 3, 0.0f);
    set_pixel(nodata, 1, 1, -9999.0f);
    GridRange wide_range = base_range();
    wide_range.meshes = {"5135", "5136", "5235", "5236"};
    struct Case {
        const char* name;
        ElevationGrid grid;
        GridRange range;
        std::string analysis_id;
        std::string err;
    };
    const std::vector<Case> cases = {
        {"(a)", make_grid(3, 3, 0.0f), base_range(), "3-5339", im1("3-5339", "5339", rerun_normal)},
        {"(b)", nodata, base_range(), "3-5339", im1("3-5339", "5339", rerun_normal)},
        {"(c)", make_grid(3, 3, 0.0f), wide_range, "4-5135-NW",
         im1("4-5135-NW", "5135、5136、5235、5236", rerun_wide_4)},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.name);
        const Captured result = render_captured(c.grid, c.range, c.analysis_id);
        EXPECT_EQ(result.exits, 1);
        EXPECT_EQ(result.code, 1);
        EXPECT_EQ(result.err, c.err);
    }
}

TEST(AnalyzeTerrainImage, Ut008) {  // trace: UT-analyze_terrain_image-008
    struct Case {
        const char* name;
        ElevationGrid grid;
        GridRange range;
        std::string analysis_id;
    };
    ElevationGrid short_values = make_grid(3, 2, 0.0f);
    short_values.values.pop_back();
    ElevationGrid zero_width = make_grid(3, 2, 0.0f);
    zero_width.width = 0;
    zero_width.values.clear();
    GridRange no_meshes = base_range();
    no_meshes.meshes.clear();
    const std::vector<Case> cases = {
        {"(a)", short_values, base_range(), "3-5339"},
        {"(b)", zero_width, base_range(), "3-5339"},
        {"(c)", make_grid(3, 2, 0.0f), base_range(), "3-533"},
        {"(d)", make_grid(3, 2, 0.0f), no_meshes, "3-5339"},
        {"(e)", make_grid(12001, 3, 0.0f), base_range(), "3-5339"},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.name);
        const Captured result = render_captured(c.grid, c.range, c.analysis_id);
        EXPECT_EQ(result.invalid, 1);
        EXPECT_EQ(result.err, "");
    }
}

TEST(AnalyzeTerrainImage, Ut009) {  // trace: UT-analyze_terrain_image-009
    const ElevationGrid grid = grid_001();
    const std::vector<float> before = grid.values;
    render_terrain(grid, base_range(), "3-5339");
    EXPECT_EQ(grid.values, before);  // -9999 も 0 も残る
}

TEST(AnalyzeTerrainImage, Ut020) {  // trace: UT-analyze_terrain_image-020
    ElevationGrid grid = make_grid(4, 3, 1.0f);
    for (int px = 0; px < 4; ++px) {
        set_pixel(grid, px, 1, std::nextafter(1.0f, 2.0f));
    }
    const TerrainImage image = render_terrain(grid, base_range(), "3-5339");
    expect_rows(image, {"FEFEFE FEFEFE FEFEFE FEFEFE", "FEFEFE FEFEFE FEFEFE FEFEFE",
                        "FEFEFE FEFEFE FEFEFE FEFEFE"});
}
