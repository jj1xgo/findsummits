#include "common.hpp"
#include "csv.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <unistd.h>

#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <limits>
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace {

namespace fs = std::filesystem;

// ---- 同じプロセス（UT 6.9 の準備を借りる UT 6.7 の準備） ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_csv_XXXXXX").string();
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
    int invalid = 0;  // std::invalid_argument を捕まえた回数
    std::string err;
};

// 呼び出しの間の標準エラー出力と std::invalid_argument を捕まえる
template <typename Call>
Captured captured(const Call& call) {
    const TempDir capture;
    Captured result;
    std::fflush(nullptr);
    {
        const RedirectStderr err(capture.sub("stderr"));
        try {
            call();
        } catch (const std::invalid_argument&) {
            ++result.invalid;
        }
        std::fflush(nullptr);
    }
    result.err = read_bytes(capture.sub("stderr"));
    return result;
}

// ---- 範囲と行（UT 6.7 の前置き） ----

GridRange normal_range() {
    GridRange range;
    range.meshes = {"5235"};
    range.z14 = false;
    range.box.x_min = 28671;
    range.box.y_min = 12979;
    return range;
}

GridRange wide_range() {
    GridRange range;
    range.meshes = {"5439"};
    range.z14 = true;
    range.picks = {{GridXY{10, 10}, Z15Pixel{7456512, 3293952}}, {GridXY{11, 10}, Z15Pixel{7456514, 3293952}}};
    return range;
}

std::vector<TargetPeak> wide_peaks() {
    return {TargetPeak{UnresolvedPeak{"36.00465613", "139.99880075", 36.00465613, 139.99880075},
                       Z15Pixel{7456512, 3293952}}};
}

// 書いた欄のほかは既定の値
PeakColRow col_row(int px, int py, bool resolved, float prominence) {
    PeakColRow row;
    row.peak = GridXY{px, py};
    row.key_col_resolved = resolved;
    row.prominence = prominence;
    return row;
}

// row の全欄が入力の行と等しい
void expect_same_row(const PeakColRow& got, const PeakColRow& want) {
    EXPECT_EQ(got.peak.px, want.peak.px);
    EXPECT_EQ(got.peak.py, want.peak.py);
    EXPECT_EQ(got.peak_elevation, want.peak_elevation);
    EXPECT_EQ(got.col_lat, want.col_lat);
    EXPECT_EQ(got.col_lon, want.col_lon);
    EXPECT_EQ(got.col_elevation, want.col_elevation);
    EXPECT_EQ(got.prominence, want.prominence);
    EXPECT_EQ(got.key_col_resolved, want.key_col_resolved);
    EXPECT_EQ(got.col_margin_px, want.col_margin_px);
}

}  // namespace

TEST(AnalyzeTerrainCsv, Ut001) {  // trace: UT-analyze_terrain_csv-001
    // 2.4 の表 7 の緯度と経度（表の 10 進の表記のまま）。期待は表 5・6 の画素の中心の行の入力
    struct Row {
        double lat;
        double lon;
        const char* lat_text;
        const char* lon_text;
    };
    const std::vector<Row> rows = {
        {85.05112692872285, -179.99997854232788, "85.05112693", "-179.99997854"},
        {36.004656128107385, 139.99880075454712, "36.00465613", "139.99880075"},
        {34.99999776698518, 134.99997854232788, "34.99999777", "134.99997854"},
        {34.99999776698518, 135.00002145767212, "34.99999777", "135.00002146"},
        {26.50001530614219, 126.99995756149292, "26.50001531", "126.99995756"},
        {26.50001530614219, 127.00000047683716, "26.50001531", "127.00000048"},
        {21.333373174657144, 136.49999856948853, "21.33337317", "136.49999857"},
        {21.333333199888905, 136.49999856948853, "21.33333320", "136.49999857"},
        {46.004578351228716, 148.99660348892212, "46.00457835", "148.99660349"},
    };
    for (const Row& row : rows) {
        SCOPED_TRACE(row.lat_text);
        EXPECT_EQ(format_coord(row.lat), row.lat_text);
        EXPECT_EQ(format_coord(row.lon), row.lon_text);
    }
}

TEST(AnalyzeTerrainCsv, Ut002) {  // trace: UT-analyze_terrain_csv-002
    struct Input {
        const char* mark;
        double value;
        const char* want;
    };
    const std::vector<Input> inputs = {
        {"(a)", 0.0, "0.00000000"},
        {"(b)", -0.0, "0.00000000"},
        {"(c)", 0.001953125, "0.00195312"},
        {"(d)", -0.001953125, "-0.00195312"},
        {"(e)", 180.0, "180.00000000"},
        {"(f)", -180.0, "-180.00000000"},
        {"(g)", -1e-10, "0.00000000"},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        EXPECT_EQ(format_coord(input.value), input.want);
    }
}

TEST(AnalyzeTerrainCsv, Ut003) {  // trace: UT-analyze_terrain_csv-003
    EXPECT_THROW(format_coord(std::numeric_limits<double>::quiet_NaN()), std::invalid_argument);
    EXPECT_THROW(format_coord(std::numeric_limits<double>::infinity()), std::invalid_argument);
    EXPECT_THROW(format_coord(180.0000001), std::invalid_argument);
    EXPECT_THROW(format_coord(-180.0000001), std::invalid_argument);
}

TEST(AnalyzeTerrainCsv, Ut004) {  // trace: UT-analyze_terrain_csv-004
    const std::vector<PeakColRow> rows = {
        col_row(257, 86, true, 130.0f),    // (a)
        col_row(258, 86, true, 129.99f),   // (b)
        col_row(259, 86, true, 129.996f),  // (c)
        col_row(260, 86, false, 0.0f),     // (d)
        col_row(256, 86, true, 500.0f),    // (e)
    };
    const std::vector<PeakCsvRow> got = filter_peak_rows(rows, normal_range(), "3-5235", 130, {});
    ASSERT_EQ(got.size(), 2u);
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(got[0].lat_text, "34.99999777");
        EXPECT_EQ(got[0].lon_text, "135.00002146");
        expect_same_row(got[0].row, rows[0]);
    }
    {
        SCOPED_TRACE("(d)");
        EXPECT_EQ(got[1].lat_text, "34.99999777");
        EXPECT_EQ(got[1].lon_text, "135.00015020");
        expect_same_row(got[1].row, rows[3]);
    }
}

TEST(AnalyzeTerrainCsv, Ut005) {  // trace: UT-analyze_terrain_csv-005
    const std::vector<PeakColRow> rows = {
        col_row(10, 10, true, 50.0f),   // (a)
        col_row(11, 10, true, 999.0f),  // (b)
        col_row(12, 10, true, 999.0f),  // (c)
        col_row(10, 10, false, 0.0f),   // (d)
    };
    const std::vector<PeakCsvRow> got = filter_peak_rows(rows, wide_range(), "4-5439-NW", 130, wide_peaks());
    ASSERT_EQ(got.size(), 2u);
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(got[0].lat_text, "36.00465613");
        EXPECT_EQ(got[0].lon_text, "139.99880075");
        expect_same_row(got[0].row, rows[0]);
    }
    {
        SCOPED_TRACE("(d)");
        EXPECT_EQ(got[1].lat_text, "36.00465613");
        EXPECT_EQ(got[1].lon_text, "139.99880075");
        expect_same_row(got[1].row, rows[3]);
    }
}

TEST(AnalyzeTerrainCsv, Ut006) {  // trace: UT-analyze_terrain_csv-006
    EXPECT_TRUE(filter_peak_rows({}, normal_range(), "3-5235", 130, {}).empty());
}

TEST(AnalyzeTerrainCsv, Ut007) {  // trace: UT-analyze_terrain_csv-007
    const auto expect_invalid = [](const GridRange& range, const std::string& analysis_id,
                                   const std::vector<TargetPeak>& peaks) {
        const Captured got = captured([&] { filter_peak_rows({}, range, analysis_id, 130, peaks); });
        EXPECT_EQ(got.invalid, 1);
        EXPECT_EQ(got.err, "");
    };
    {
        SCOPED_TRACE("(a)");
        expect_invalid(normal_range(), "3-533", {});
    }
    {
        SCOPED_TRACE("(b)");
        GridRange range = normal_range();
        range.z14 = true;
        expect_invalid(range, "3-5235", {});
    }
    {
        SCOPED_TRACE("(c)");
        expect_invalid(normal_range(), "3-5235", wide_peaks());
    }
    {
        SCOPED_TRACE("(d)");
        GridRange range = wide_range();
        range.z14 = false;
        expect_invalid(range, "4-5439-NW", wide_peaks());
    }
    {
        SCOPED_TRACE("(e)");
        expect_invalid(wide_range(), "4-5439-NW", {});
    }
    {
        SCOPED_TRACE("(f)");
        GridRange range = normal_range();
        range.meshes.clear();
        expect_invalid(range, "3-5235", {});
    }
}

TEST(AnalyzeTerrainCsv, Ut029) {  // trace: UT-analyze_terrain_csv-029
    struct Input {
        const char* mark;
        const char* lat;
        const char* lon;
        std::set<std::string> meshes;
        bool want;
    };
    const std::vector<Input> inputs = {
        {"(a)", "34.00000000", "139.50000000", {"5139"}, true},
        {"(b)", "34.50000000", "139.00000000", {"5139"}, true},
        {"(c)", "35.99999999", "139.50000000", {"5339"}, true},
        {"(d)", "35.50000000", "139.99999999", {"5339"}, true},
        {"(e)", "36.00000000", "139.50000000", {"5339"}, false},
        {"(f)", "35.50000000", "140.00000000", {"5339"}, false},
        {"(g)", "36.00000000", "139.50000000", {"5339", "5439"}, true},
        {"(h)", "35.50000000", "139.50000000", {}, false},
        {"(i)", "-10.00000000", "139.50000000", {"5339"}, false},
        {"(j)", "35.50000000", "139.50000000", {"5338", "5340"}, false},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        bool value = !input.want;
        const Captured got = captured([&] { value = is_in_analysis_meshes(input.lat, input.lon, input.meshes); });
        EXPECT_EQ(value, input.want);
        EXPECT_EQ(got.invalid, 0);
        EXPECT_EQ(got.err, "");
    }
}

TEST(AnalyzeTerrainCsv, Ut030) {  // trace: UT-analyze_terrain_csv-030
    struct Input {
        const char* mark;
        const char* lat;
        const char* lon;
    };
    const std::vector<Input> inputs = {
        {"(a)", "", "139.50000000"},
        {"(b)", "35.50000000", ""},
        {"(c)", "abc", "139.50000000"},
        {"(d)", "35.50000000", "1e2"},
        {"(e)", "35.50000000 ", "139.50000000"},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const Captured got = captured([&] { is_in_analysis_meshes(input.lat, input.lon, {"5339"}); });
        EXPECT_EQ(got.invalid, 1);
        EXPECT_EQ(got.err, "");
    }
}
