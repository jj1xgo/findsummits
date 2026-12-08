#include "common.hpp"
#include "convert.hpp"
#include "csv.hpp"
#include "grid.hpp"
#include "scan.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#include <array>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <filesystem>
#include <fstream>
#include <functional>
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
    int exits = 0;    // ExitRequest を捕まえた回数
    int code = 0;     // その code
    std::string err;
};

// 呼び出しの間の標準エラー出力と、std::invalid_argument・ExitRequest を捕まえる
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
        } catch (const ExitRequest& e) {
            ++result.exits;
            result.code = e.code;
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

namespace {

// ---- 書き出しと読み戻しの入力 ----

const std::string csv_header =
    "peak_lat,peak_lon,peak_elev,col_lat,col_lon,col_elev,prominence,key_col_resolved,col_margin_px,analysis_id";

// 見出しの行と rows の各行を、それぞれ \n で終える
std::string csv_text(const std::vector<std::string>& rows) {
    std::string text = csv_header + "\n";
    for (const std::string& row : rows) {
        text += row + "\n";
    }
    return text;
}

// 同じプロセスの csv_dir（一時のディレクトリの下に作った絶対パス）
struct CsvDir {
    TempDir tmp;
    std::string path = tmp.sub("csv");
    CsvDir() { fs::create_directory(path); }
    std::string sub(const std::string& name) const { return path + "/" + name; }
};

void write_bytes(const std::string& path, const std::string& bytes) {
    std::ofstream out(path, std::ios::binary);
    out << bytes;
    if (!out.flush()) {
        throw std::runtime_error("write_bytes: " + path);
    }
}

PeakCsvRow csv_row(const char* lat_text, const char* lon_text, float peak_elevation, double col_lat,
                   double col_lon, float col_elevation, float prominence, bool resolved, int margin) {
    PeakCsvRow row;
    row.lat_text = lat_text;
    row.lon_text = lon_text;
    row.row.peak_elevation = peak_elevation;
    row.row.col_lat = col_lat;
    row.row.col_lon = col_lon;
    row.row.col_elevation = col_elevation;
    row.row.prominence = prominence;
    row.row.key_col_resolved = resolved;
    row.row.col_margin_px = margin;
    return row;
}

// UT 008 の入力と期待の中身
std::vector<PeakCsvRow> rows_008() {
    return {csv_row("34.99999777", "135.00002146", 1234.56f, 35.01234567891, 135.1, 1000.25f, 234.31f, true, 12),
            csv_row("36.00465613", "139.99880075", 3776.12f, 0.0, 0.0, 0.0f, 0.0f, false, 1),
            csv_row("34.99999777", "135.00006437", 50.0f, 0.0, 0.0, 0.0f, 50.0f, true, -1)};
}

std::string text_008() {
    return csv_text({"34.99999777,135.00002146,1234.56,35.01234568,135.10000000,1000.25,234.31,true,12,3-5235",
                     "36.00465613,139.99880075,3776.12,0.00000000,0.00000000,,,false,1,3-5235",
                     "34.99999777,135.00006437,50.00,0.00000000,0.00000000,0.00,50.00,true,-1,3-5235"});
}

Captured write_captured(const std::vector<PeakCsvRow>& rows, const std::string& analysis_id,
                        const std::string& csv_dir) {
    return captured([&] { write_peak_csv(rows, analysis_id, csv_dir); });
}

// LLD 6.9.4 の {rerun}（通常）
const std::string rerun_normal =
    "止まったコマンドを同じ引数で起動し直す（それより前のメッシュの出力は残っていて、起動し直すと書き直す）";

// CW1 の 2 行
std::string cw1(const std::string& csv_dir, const std::string& name, const std::string& reason,
                const std::string& rerun) {
    return "ERROR: per-mesh CSV を書けない: " + csv_dir + "/" + name + ": " + reason + "\n対処: " + csv_dir +
           " の空きと権限を確かめてから、" + rerun + "\n";
}

// LLD 6.7.4 の {redo} の行
std::string redo_line(int n) {
    return "対処: ディスクの状態を確かめてから、scripts/run_pipeline.sh --phase 3 --n " + std::to_string(n) +
           " を起動し直して、その段をやり直す（設定ファイルを指定して起動したときは、同じ --config を付ける）\n";
}

std::string rb1(const std::string& path, const std::string& reason, int n) {
    return "ERROR: 早期終了の判定に読み戻す per-mesh CSV を読めない: " + path + ": " + reason + "\n" + redo_line(n);
}

std::string rb2(const std::string& path, const std::string& detail, int n) {
    return "ERROR: 早期終了の判定に読み戻した per-mesh CSV の書式が違う: " + path + ": " + detail + "\n" +
           redo_line(n);
}

TargetPeak target_peak(const char* lat_text, const char* lon_text, double lat, double lon, Z15Pixel pixel) {
    return TargetPeak{UnresolvedPeak{lat_text, lon_text, lat, lon}, pixel};
}

// UT 015 の peaks（3 件）とファイルのデータの 3 行
std::vector<TargetPeak> peaks_015() {
    return {target_peak("36.00465613", "139.99880075", 36.00465613, 139.99880075, {7456512, 3293952}),
            target_peak("34.99999777", "135.00002146", 34.99999777, 135.00002146, {7340032, 3322709}),
            target_peak("34.99999777", "135.00006437", 34.99999777, 135.00006437, {7340033, 3322709})};
}

const std::string line2_015 =
    "36.00465613,139.99880075,1234.56,35.01234568,135.10000000,1000.25,234.31,true,12,4-5439-NW";
const std::string line3_015 = "34.99999777,135.00002146,3776.12,0.00000000,0.00000000,,,false,1,4-5439-NW";
const std::string line4_015 =
    "34.99999777,135.00010729,50.00,0.00000000,0.00000000,0.00,50.00,true,-1,4-5439-NW";

std::string text_015() { return csv_text({line2_015, line3_015, line4_015}); }

// text の中の最初の from を to に替える
std::string replaced(std::string text, const std::string& from, const std::string& to) {
    const std::string::size_type at = text.find(from);
    if (at == std::string::npos) {
        throw std::runtime_error("replaced: " + from);
    }
    text.replace(at, from.size(), to);
    return text;
}

struct ReadBack {
    std::set<Z15Pixel> pixels;
    Captured got;
};

ReadBack read_back(const std::string& path, const std::vector<TargetPeak>& peaks, int n) {
    ReadBack result;
    result.got = captured([&] { result.pixels = read_back_peak_csv(path, peaks, n); });
    return result;
}

// bytes を一時のファイルに書いて読み戻す。path はメッセージの期待に使う
struct ReadBackFile {
    TempDir tmp;
    std::string path = tmp.sub("4-5439-NW.csv");
    explicit ReadBackFile(const std::string& bytes) { write_bytes(path, bytes); }
    ReadBack read(const std::vector<TargetPeak>& peaks, int n) const { return read_back(path, peaks, n); }
};

// 戻って、集合が want（大きさと要素）
void expect_pixels(const ReadBack& got, const std::vector<Z15Pixel>& want) {
    EXPECT_EQ(got.got.exits, 0);
    EXPECT_EQ(got.got.invalid, 0);
    ASSERT_EQ(got.pixels.size(), want.size());
    for (const Z15Pixel& pixel : want) {
        EXPECT_TRUE(got.pixels.contains(pixel)) << pixel.gx << " " << pixel.gy;
    }
}

// 015 の peaks と n 4 で読み、code 1 の RB2 で、標準エラー出力が 2 行
void expect_rb2(const std::string& bytes, const std::string& detail) {
    const ReadBackFile file(bytes);
    const ReadBack got = file.read(peaks_015(), 4);
    EXPECT_EQ(got.got.exits, 1);
    EXPECT_EQ(got.got.code, 1);
    EXPECT_EQ(got.got.err, rb2(file.path, detail, 4));
}

// ---- 6.6 の行の書き方（UT 022・023・026） ----

PeakColRow scan_row(int px, int py, float e, float col_elevation, float prominence, bool resolved, int margin) {
    PeakColRow row;
    row.peak = GridXY{px, py};
    row.peak_elevation = e;
    row.col_elevation = col_elevation;
    row.prominence = prominence;
    row.key_col_resolved = resolved;
    row.col_margin_px = margin;
    return row;
}

// 「海面 (px, py) e」
PeakColRow sea_row(int px, int py, float e) { return scan_row(px, py, e, 0.0f, e, true, -1); }

// 「未確定 (px, py) e」
PeakColRow open_row(int px, int py, float e) { return scan_row(px, py, e, 0.0f, 0.0f, false, 1); }

// 「コル (px, py) e → c / p / m」。col は tile_to_latlon の結果
PeakColRow key_col_row(int px, int py, float e, float c, float p, int m, const LatLon& col) {
    PeakColRow row = scan_row(px, py, e, c, p, true, m);
    row.col_lat = col.lat;
    row.col_lon = col.lon;
    return row;
}

// UT 6.6 の「1 タイルのグリッド」の range
GridRange one_tile_range(bool z14) {
    GridRange range;
    range.meshes = {"5338"};
    range.z14 = z14;
    range.box.x_min = 29036;
    range.box.x_max = 29036;
    range.box.y_min = 12925;
    range.box.y_max = 12925;
    return range;
}

// filter_peak_rows の戻りを write_peak_csv に渡し、書いた中身を返す
std::string filtered_csv(const std::vector<PeakColRow>& rows, const GridRange& range,
                         const std::string& analysis_id, const std::vector<TargetPeak>& peaks) {
    const CsvDir dir;
    const Captured got = captured([&] {
        write_peak_csv(filter_peak_rows(rows, range, analysis_id, 130, peaks), analysis_id, dir.path);
    });
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    return read_bytes(dir.sub(analysis_id + ".csv"));
}

// ---- グリッドから CSV まで（UT 6.7 の前置き） ----

struct Pixel {
    int px;
    int py;
    float value;
};

const float elevation_e = 12999.0f / 100.0f;  // 「E」

struct Piped {
    std::vector<PeakColRow> rows;      // build_col_list の戻り
    std::vector<PeakCsvRow> filtered;  // filter_peak_rows の戻り
    Captured got;
};

// 1 タイルのグリッドを作り、行まで通して、filter_peak_rows を経て csv_dir に書く
Piped grid_to_csv(const std::vector<Pixel>& pixels, const GridRange& range, const std::vector<TargetPeak>& peaks,
                  const std::string& csv_dir) {
    const int size = range.z14 ? 130 : 258;
    const std::string analysis_id = range.z14 ? "4-5338-NW" : "3-5338";
    ElevationGrid grid;
    grid.width = size;
    grid.height = size;
    grid.values.assign(static_cast<std::size_t>(size) * static_cast<std::size_t>(size), 0.0f);
    for (const Pixel& p : pixels) {
        grid.values[static_cast<std::size_t>(p.py) * static_cast<std::size_t>(size) +
                    static_cast<std::size_t>(p.px)] = p.value;
    }
    Piped result;
    result.got = captured([&] {
        const std::vector<std::int64_t> order = make_scan_order(grid);
        const std::vector<Component> components = apply_sea_level_rule(scan_peaks_and_cols(grid, order));
        result.rows = build_col_list(components, size, size, range);
        result.filtered = filter_peak_rows(result.rows, range, analysis_id, 130, peaks);
        write_peak_csv(result.filtered, analysis_id, csv_dir);
    });
    EXPECT_EQ(result.got.exits, 0);
    EXPECT_EQ(result.got.invalid, 0);
    return result;
}

// ---- 子のプロセスの待ち（UT 1.2 の待ちの上限。下の 2 つの準備が使う親の側） ----

constexpr auto child_limit = std::chrono::seconds(60);
constexpr auto reap_limit = std::chrono::seconds(5);

bool reap_until(pid_t pid, int& status, std::chrono::steady_clock::time_point deadline) {
    while (true) {
        const pid_t got = waitpid(pid, &status, WNOHANG);
        if (got == pid) {
            return true;
        }
        if (got < 0 && errno != EINTR) {
            return false;
        }
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        usleep(10000);
    }
}

struct ChildResult {
    std::string failure;  // 起動・待ち・回収の失敗（空なら無し）
    int status = 0;       // waitpid の終了状態
    std::string out;
    std::string err;
};

// パイプを EOF まで読んで子を回収する。pid は正。fd が負の要素は読まない。読む側はここで閉じる
void wait_child(pid_t pid, std::array<pollfd, 2> fds, std::chrono::steady_clock::time_point deadline,
                ChildResult& result) {
    const std::array<std::string*, 2> sinks{&result.out, &result.err};
    bool timed_out = false;
    while (fds[0].fd >= 0 || fds[1].fd >= 0) {
        const auto rest = std::chrono::duration_cast<std::chrono::milliseconds>(
            deadline - std::chrono::steady_clock::now());
        if (rest.count() <= 0) {
            timed_out = true;
            break;
        }
        if (poll(fds.data(), fds.size(), static_cast<int>(rest.count())) < 0) {
            if (errno == EINTR) {
                continue;
            }
            result.failure = "poll";
            break;
        }
        for (std::size_t i = 0; i < fds.size(); ++i) {
            if (fds[i].fd < 0 || fds[i].revents == 0) {
                continue;
            }
            std::array<char, 4096> buffer{};
            const ssize_t n = read(fds[i].fd, buffer.data(), buffer.size());
            if (n > 0) {
                sinks[i]->append(buffer.data(), static_cast<std::size_t>(n));
            } else if (n == 0 || errno != EINTR) {
                close(fds[i].fd);
                fds[i].fd = -1;
            }
        }
    }
    for (const pollfd& p : fds) {
        if (p.fd >= 0) {
            close(p.fd);
        }
    }
    if (result.failure.empty() && !timed_out && reap_until(pid, result.status, deadline)) {
        return;
    }
    if (result.failure.empty()) {
        result.failure = "待ちの上限を超えた";
    }
    if (kill(-pid, SIGKILL) != 0 && errno != ESRCH) {
        result.failure += std::string("。グループへの SIGKILL の失敗: ") + std::strerror(errno);
        kill(pid, SIGKILL);
    }
    if (!reap_until(pid, result.status, std::chrono::steady_clock::now() + reap_limit)) {
        result.failure += "。回収できない: pid " + std::to_string(pid);
    }
}

// ---- 子のプロセス（書けない）（UT 6.9 の準備） ----

[[noreturn]] void unwritable_child(rlim_t limit_bytes, const std::array<int, 2>& err_pipe,
                                   const std::vector<PeakCsvRow>& rows, const std::string& csv_dir) {
    setpgid(0, 0);
    if (dup2(err_pipe[1], 2) < 0) {
        std::_Exit(125);
    }
    close(err_pipe[0]);
    close(err_pipe[1]);
    rlimit limit{};
    if (getrlimit(RLIMIT_FSIZE, &limit) != 0) {
        std::_Exit(124);
    }
    limit.rlim_cur = limit_bytes;
    if (setrlimit(RLIMIT_FSIZE, &limit) != 0) {
        std::_Exit(123);
    }
    try {
        write_peak_csv(rows, "3-5235", csv_dir);
    } catch (const ExitRequest& e) {
        std::_Exit(e.code);
    } catch (...) {
        std::_Exit(99);
    }
    std::_Exit(EXIT_OK);
}

ChildResult write_in_unwritable_child(rlim_t limit_bytes, const std::vector<PeakCsvRow>& rows,
                                      const std::string& csv_dir) {
    ChildResult result;
    std::array<int, 2> err_pipe{};
    if (pipe(err_pipe.data()) != 0) {
        result.failure = "pipe";
        return result;
    }
    std::fflush(nullptr);
    const auto deadline = std::chrono::steady_clock::now() + child_limit;
    const pid_t pid = fork();
    if (pid == 0) {
        unwritable_child(limit_bytes, err_pipe, rows, csv_dir);
    }
    close(err_pipe[1]);
    // pid が正でなければ kill を呼ばない（0 や -1 は自分のグループや全プロセスを指す）
    if (pid <= 0) {
        close(err_pipe[0]);
        result.failure = "fork";
        return result;
    }
    setpgid(pid, pid);
    wait_child(pid, {{{-1, POLLIN, 0}, {err_pipe[0], POLLIN, 0}}}, deadline, result);
    return result;
}

// ---- 子のプロセス（UT 6.12 の準備。ExitRequest の印と戻り値の印） ----

// 全部のバイトを書き切る（EINTR と部分書き込みは書き直す）。ほかの失敗は EXIT_ERROR で終わる（子の中で使う）
void write_or_exit(int fd, const std::string& s) {
    std::size_t done = 0;
    while (done < s.size()) {
        const ssize_t n = write(fd, s.data() + done, s.size() - done);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            std::exit(EXIT_ERROR);
        }
        done += static_cast<std::size_t>(n);
    }
}

void write_return_values(const std::vector<std::string>& values) {
    for (const std::string& value : values) {
        write_or_exit(1, "RETURN_VALUE " + value + "\n");
    }
    write_or_exit(1, "RETURN_END " + std::to_string(values.size()) + "\n");
}

[[noreturn]] void logged_child(const std::string& config_path, const std::function<void()>& step,
                               const std::array<int, 2>& out_pipe, const std::array<int, 2>& err_pipe) {
    setpgid(0, 0);
    if (dup2(out_pipe[1], 1) < 0 || dup2(err_pipe[1], 2) < 0) {
        std::_Exit(125);
    }
    for (const int fd : {out_pipe[0], out_pipe[1], err_pipe[0], err_pipe[1]}) {
        close(fd);
    }
    Config config;
    StartTime start;
    // 準備の失敗は外へ出さない（子の中の GoogleTest が捕まえて、残りのテストを走らせないように）
    try {
        start = StartTime::now();
        config = load_config(config_path, {"data_dir", "log_dir"}, {"data_dir"});
    } catch (...) {
        std::_Exit(124);
    }
    try {
        start_log(config.values.at("log_dir").text, config, "test_common", {}, start);
        step();
    } catch (const ExitRequest& e) {
        write_or_exit(1, "EXITREQUEST_CODE " + std::to_string(e.code) + "\n");
        std::exit(e.code);
    } catch (...) {
        std::terminate();
    }
    std::exit(EXIT_OK);
}

// 親が一時のディレクトリに子の設定ファイルを置き、子を起こして待つ
ChildResult run_logged_child(const std::function<void()>& step) {
    const TempDir tmp;
    const std::string config_path = tmp.sub("c.ini");
    write_bytes(config_path, "[paths]\ndata_dir = " + tmp.sub("data") + "\nlog_dir = " + tmp.sub("logs") + "\n");
    ChildResult result;
    std::array<int, 2> out_pipe{};
    std::array<int, 2> err_pipe{};
    if (pipe(out_pipe.data()) != 0) {
        result.failure = "pipe";
        return result;
    }
    if (pipe(err_pipe.data()) != 0) {
        close(out_pipe[0]);
        close(out_pipe[1]);
        result.failure = "pipe";
        return result;
    }
    std::fflush(nullptr);
    const auto deadline = std::chrono::steady_clock::now() + child_limit;
    const pid_t pid = fork();
    if (pid == 0) {
        logged_child(config_path, step, out_pipe, err_pipe);
    }
    close(out_pipe[1]);
    close(err_pipe[1]);
    // pid が正でなければ kill を呼ばない
    if (pid <= 0) {
        close(out_pipe[0]);
        close(err_pipe[0]);
        result.failure = "fork";
        return result;
    }
    setpgid(pid, pid);
    wait_child(pid, {{{out_pipe[0], POLLIN, 0}, {err_pipe[0], POLLIN, 0}}}, deadline, result);
    return result;
}

// 子の標準出力を \n のバイトでだけ行に分け、prefixes のどれかで始まる行を順に取り出す
std::vector<std::string> marked_lines(const std::string& out, const std::vector<std::string>& prefixes) {
    std::vector<std::string> lines;
    std::string::size_type start = 0;
    for (std::string::size_type end = out.find('\n'); end != std::string::npos; end = out.find('\n', start)) {
        const std::string line = out.substr(start, end - start);
        start = end + 1;
        for (const std::string& prefix : prefixes) {
            if (line.starts_with(prefix)) {
                lines.push_back(line);
            }
        }
    }
    // \n で終わらない RETURN_ の断片は不合格
    EXPECT_FALSE(out.substr(start).starts_with("RETURN_")) << out.substr(start);
    return lines;
}

}  // namespace

TEST(AnalyzeTerrainCsv, Ut008) {  // trace: UT-analyze_terrain_csv-008
    const CsvDir dir;
    const Captured got = write_captured(rows_008(), "3-5235", dir.path);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("3-5235.csv")), text_008());
    EXPECT_FALSE(fs::exists(dir.sub("3-5235.csv.tmp")));
    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainCsv, Ut009) {  // trace: UT-analyze_terrain_csv-009
    const CsvDir dir;
    const Captured got = write_captured({}, "4-5439-NW", dir.path);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("4-5439-NW.csv")), csv_header + "\n");
}

TEST(AnalyzeTerrainCsv, Ut010) {  // trace: UT-analyze_terrain_csv-010
    const CsvDir dir;
    write_bytes(dir.sub("3-5235.csv"), "old");
    write_bytes(dir.sub("3-5235.csv.tmp"), std::string(1000, 'x'));
    const Captured got = write_captured(rows_008(), "3-5235", dir.path);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("3-5235.csv")), text_008());
    EXPECT_FALSE(fs::exists(dir.sub("3-5235.csv.tmp")));
}

TEST(AnalyzeTerrainCsv, Ut011) {  // trace: UT-analyze_terrain_csv-011
    struct Input {
        const char* mark;
        const char* analysis_id;
        std::string rerun;
    };
    const std::vector<Input> inputs = {
        {"(a)", "3-5235", rerun_normal},
        {"(b)", "5-5439-SE",
         "scripts/run_pipeline.sh --phase 3 --n 5 を起動し直す（設定ファイルを指定して起動したときは、同じ --config "
         "を付ける）"},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const TempDir tmp;
        const std::string csv_dir = tmp.sub("missing");
        const Captured got = write_captured({}, input.analysis_id, csv_dir);
        EXPECT_EQ(got.exits, 1);
        EXPECT_EQ(got.code, 1);
        EXPECT_EQ(got.err, cw1(csv_dir, std::string(input.analysis_id) + ".csv", "No such file or directory",
                               input.rerun));
    }
}

TEST(AnalyzeTerrainCsv, Ut012) {  // trace: UT-analyze_terrain_csv-012
    const CsvDir dir;
    fs::create_directory(dir.sub("3-5235.csv"));
    const Captured got = write_captured(rows_008(), "3-5235", dir.path);
    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 1);
    EXPECT_EQ(got.err, cw1(dir.path, "3-5235.csv", "Is a directory", rerun_normal));
    EXPECT_FALSE(fs::exists(dir.sub("3-5235.csv.tmp")));
    EXPECT_TRUE(fs::is_directory(dir.sub("3-5235.csv")));
}

TEST(AnalyzeTerrainCsv, Ut013) {  // trace: UT-analyze_terrain_csv-013
    struct Input {
        const char* mark;
        rlim_t limit;
    };
    const std::vector<Input> inputs = {{"(a)", 0}, {"(b)", 5}};
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const CsvDir dir;
        write_bytes(dir.sub("3-5235.csv"), "old");
        const ChildResult got = write_in_unwritable_child(input.limit, rows_008(), dir.path);
        ASSERT_EQ(got.failure, "");
        ASSERT_TRUE(WIFEXITED(got.status));
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        EXPECT_EQ(got.err, cw1(dir.path, "3-5235.csv", "File too large", rerun_normal));
        EXPECT_EQ(read_bytes(dir.sub("3-5235.csv")), "old");
        EXPECT_FALSE(fs::exists(dir.sub("3-5235.csv.tmp")));
    }
}

TEST(AnalyzeTerrainCsv, Ut014) {  // trace: UT-analyze_terrain_csv-014
    // (a)(b) は csv_dir 自体を替える
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(write_captured(rows_008(), "3-5235", "").invalid, 1);
    }
    {
        SCOPED_TRACE("(b)");
        const CsvDir dir;
        EXPECT_EQ(write_captured(rows_008(), "3-5235", dir.path + "/").invalid, 1);
    }
    const auto expect_invalid = [](const std::vector<PeakCsvRow>& rows, const std::string& analysis_id) {
        const CsvDir dir;
        EXPECT_EQ(write_captured(rows, analysis_id, dir.path).invalid, 1);
        EXPECT_TRUE(fs::is_empty(dir.path));
    };
    {
        SCOPED_TRACE("(c)");
        expect_invalid(rows_008(), "3-5235-NW");
    }
    {
        SCOPED_TRACE("(d)");
        std::vector<PeakCsvRow> rows = rows_008();
        rows[0].row.peak_elevation = std::numeric_limits<float>::quiet_NaN();
        expect_invalid(rows, "3-5235");
    }
    {
        SCOPED_TRACE("(e)");
        std::vector<PeakCsvRow> rows = rows_008();
        rows[0].row.prominence = std::numeric_limits<float>::infinity();
        expect_invalid(rows, "3-5235");
    }
    {
        SCOPED_TRACE("(f)");
        std::vector<PeakCsvRow> rows = rows_008();
        rows[0].lat_text = "";
        expect_invalid(rows, "3-5235");
    }
    {
        SCOPED_TRACE("(g)");
        std::vector<PeakCsvRow> rows = rows_008();
        rows[0].lon_text = "abc";
        expect_invalid(rows, "3-5235");
    }
    {
        SCOPED_TRACE("(h)");
        std::vector<PeakCsvRow> rows = rows_008();
        rows[1].row.col_elevation = std::numeric_limits<float>::quiet_NaN();
        rows[1].row.prominence = std::numeric_limits<float>::quiet_NaN();
        const CsvDir dir;
        const Captured got = write_captured(rows, "3-5235", dir.path);
        EXPECT_EQ(got.invalid, 0);
        EXPECT_EQ(got.exits, 0);
        EXPECT_EQ(read_bytes(dir.sub("3-5235.csv")), text_008());
    }
}

TEST(AnalyzeTerrainCsv, Ut015) {  // trace: UT-analyze_terrain_csv-015
    const ReadBackFile file(text_015());
    expect_pixels(file.read(peaks_015(), 4), {{7456512, 3293952}});
}

TEST(AnalyzeTerrainCsv, Ut016) {  // trace: UT-analyze_terrain_csv-016
    // UT 005 の (a)(d) の結果を書いて読み戻す
    const CsvDir dir;
    const Captured wrote = captured([&] {
        const std::vector<PeakColRow> rows = {col_row(10, 10, true, 50.0f), col_row(10, 10, false, 0.0f)};
        write_peak_csv(filter_peak_rows(rows, wide_range(), "4-5439-NW", 130, wide_peaks()), "4-5439-NW",
                       dir.path);
    });
    ASSERT_EQ(wrote.exits, 0);
    ASSERT_EQ(wrote.invalid, 0);
    expect_pixels(read_back(dir.sub("4-5439-NW.csv"), wide_peaks(), 4), {{7456512, 3293952}});
}

TEST(AnalyzeTerrainCsv, Ut017) {  // trace: UT-analyze_terrain_csv-017
    {
        SCOPED_TRACE("(a)");
        const ReadBackFile file(csv_header + "\n");  // UT 009 のファイル
        expect_pixels(file.read(peaks_015(), 4), {});
    }
    const auto without_last_newline = [](std::string text) {
        text.pop_back();
        return text;
    };
    struct Input {
        const char* mark;
        std::string bytes;
    };
    const std::vector<Input> inputs = {
        {"(b)", without_last_newline(text_015())},
        {"(c)", csv_text({replaced(line2_015, ",1234.56,", ",x,") + ",extra", line3_015, line4_015})},
        {"(d)", text_015() + "89.00000000,139.99880075,1.00,0.00000000,0.00000000,0.00,1.00,true,-1,4-5439-NW\n"},
        {"(e)", text_015() + "36.00465613,180.00000000,1.00,0.00000000,0.00000000,0.00,1.00,true,-1,4-5439-NW\n"},
        {"(f)", without_last_newline(csv_text({line3_015, line4_015, line2_015}))},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const ReadBackFile file(input.bytes);
        const ReadBack got = file.read(peaks_015(), 4);
        expect_pixels(got, {{7456512, 3293952}});
        EXPECT_EQ(got.got.err, "");
    }
}

TEST(AnalyzeTerrainCsv, Ut018) {  // trace: UT-analyze_terrain_csv-018
    const TempDir tmp;
    struct Input {
        const char* mark;
        std::string path;
        int n;
        const char* reason;
    };
    const std::vector<Input> inputs = {
        {"(a)", tmp.sub("missing.csv"), 4, "No such file or directory"},
        {"(b)", tmp.path, 6, "Is a directory"},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const ReadBack got = read_back(input.path, peaks_015(), input.n);
        EXPECT_EQ(got.got.exits, 1);
        EXPECT_EQ(got.got.code, 1);
        EXPECT_EQ(got.got.err, rb1(input.path, input.reason, input.n));
    }
}

TEST(AnalyzeTerrainCsv, Ut019) {  // trace: UT-analyze_terrain_csv-019
    const std::string bad_header = "見出しの行が per-mesh CSV の列の並びでない: ";
    const std::string bad_coord = " 行目の peak_lat か peak_lon が数として読めない: ";
    const std::string bad_flag = " 行目の key_col_resolved が true でも false でもない: ";
    {
        SCOPED_TRACE("(a)");
        expect_rb2("", "見出しの行が無い");
    }
    {
        SCOPED_TRACE("(b)");
        std::string crlf;
        for (const char c : text_015()) {
            if (c == '\n') {
                crlf += '\r';
            }
            crlf += c;
        }
        expect_rb2(crlf, bad_header + csv_header + "\r");
    }
    {
        SCOPED_TRACE("(c)");
        expect_rb2("\xEF\xBB\xBF" + text_015(), bad_header + "\xEF\xBB\xBF" + csv_header);
    }
    {
        SCOPED_TRACE("(d)");
        expect_rb2(replaced(text_015(), ",prominence,", ",prom,"),
                   bad_header + replaced(csv_header, ",prominence,", ",prom,"));
    }
    {
        SCOPED_TRACE("(e)");
        const std::string line = replaced(line2_015, "36.00465613", "1e5");
        expect_rb2(csv_text({line, line3_015, line4_015}), "2" + bad_coord + line);
    }
    {
        SCOPED_TRACE("(f)");
        const std::string line = replaced(line2_015, "139.99880075", "");
        expect_rb2(csv_text({line, line3_015, line4_015}), "2" + bad_coord + line);
    }
    {
        SCOPED_TRACE("(g)");
        expect_rb2(csv_text({line2_015, "", line3_015, line4_015}), "3" + bad_coord);
    }
    {
        SCOPED_TRACE("(j)");
        const std::string line = replaced(line2_015, ",true,", ",True,");
        expect_rb2(csv_text({line, line3_015, line4_015}), "2" + bad_flag + line);
    }
    {
        SCOPED_TRACE("(k)");
        const std::string line = "36.00465613,139.99880075";
        expect_rb2(csv_text({line, line3_015, line4_015}), "2" + bad_flag + line);
    }
    {
        SCOPED_TRACE("(l)");
        const std::string line = replaced(line3_015, ",false,", ",x,");
        expect_rb2(csv_text({line2_015, line, replaced(line4_015, "34.99999777", "y")}), "3" + bad_flag + line);
    }
    {
        SCOPED_TRACE("(m)");
        const std::string line = replaced(replaced(line2_015, "36.00465613", "y"), ",true,", ",x,");
        expect_rb2(csv_text({line, line3_015, line4_015}), "2" + bad_coord + line);
    }
}

TEST(AnalyzeTerrainCsv, Ut020) {  // trace: UT-analyze_terrain_csv-020
    const ReadBackFile file(text_015());
    struct Input {
        const char* mark;
        std::vector<TargetPeak> peaks;
        int n;
    };
    const std::vector<Input> inputs = {{"(a)", peaks_015(), 3}, {"(b)", peaks_015(), 7}, {"(c)", {}, 4}};
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const ReadBack got = file.read(input.peaks, input.n);
        EXPECT_EQ(got.got.invalid, 1);
        EXPECT_EQ(got.got.err, "");
    }
}

TEST(AnalyzeTerrainCsv, Ut021) {  // trace: UT-analyze_terrain_csv-021
    struct Input {
        const char* mark;
        float peak_elevation;
        const char* want;
    };
    const std::vector<Input> inputs = {{"(a)", -0.001f, "0.00"}, {"(b)", -5.5f, "-5.50"}};
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        std::vector<PeakCsvRow> rows = rows_008();
        rows[0].row.peak_elevation = input.peak_elevation;
        const CsvDir dir;
        const Captured got = write_captured(rows, "3-5235", dir.path);
        ASSERT_EQ(got.exits, 0);
        ASSERT_EQ(got.invalid, 0);
        // 2 行目の 3 列目
        const std::string text = read_bytes(dir.sub("3-5235.csv"));
        const std::string::size_type line = text.find('\n') + 1;
        const std::string::size_type column = text.find(',', text.find(',', line) + 1) + 1;
        EXPECT_EQ(text.substr(column, text.find(',', column) - column), input.want);
    }
}

TEST(AnalyzeTerrainCsv, Ut022) {  // trace: UT-analyze_terrain_csv-022
    GridRange range = one_tile_range(false);
    range.meshes = {"5338", "5339"};
    {
        SCOPED_TRACE("(a)");  // UT-analyze_terrain_scan-020 の行
        const std::vector<PeakColRow> rows = {open_row(10, 1, 200.0f),   sea_row(20, 2, 200.0f),
                                              open_row(1, 15, 200.0f),   sea_row(15, 15, 200.0f),
                                              open_row(256, 15, 200.0f), open_row(15, 256, 200.0f)};
        EXPECT_EQ(filtered_csv(rows, range, "3-5338", {}),
                  csv_text({"35.48749355,138.99943113,200.00,0.00000000,0.00000000,,,false,1,3-5338",
                            "35.48745861,138.99986029,200.00,0.00000000,0.00000000,0.00,200.00,true,-1,3-5338",
                            "35.48700434,138.99904490,200.00,0.00000000,0.00000000,,,false,1,3-5338",
                            "35.48700434,138.99964571,200.00,0.00000000,0.00000000,0.00,200.00,true,-1,3-5338",
                            "35.48700434,139.00998831,200.00,0.00000000,0.00000000,,,false,1,3-5338",
                            "35.47858247,138.99964571,200.00,0.00000000,0.00000000,,,false,1,3-5338"}));
    }
    {
        SCOPED_TRACE("(b)");  // UT-analyze_terrain_scan-025 の行
        const std::vector<PeakColRow> rows = {open_row(9, 3, 300.0f), open_row(11, 1, 200.0f)};
        EXPECT_EQ(filtered_csv(rows, range, "3-5338", {}),
                  csv_text({"35.48742367,138.99938822,300.00,0.00000000,0.00000000,,,false,1,3-5338",
                            "35.48749355,138.99947405,200.00,0.00000000,0.00000000,,,false,1,3-5338"}));
    }
    {
        SCOPED_TRACE("(c)");  // UT-analyze_terrain_scan-024 の行。コルの座標は 2.4 の tile_to_latlon
        const std::vector<PeakColRow> rows = {
            open_row(9, 2, 300.0f),
            key_col_row(11, 2, 200.0f, 150.0f, 50.0f, 1, tile_to_latlon(7433225.5, 3308800.5, 23))};
        EXPECT_EQ(filtered_csv(rows, range, "3-5338", {}),
                  csv_text({"35.48745861,138.99938822,300.00,0.00000000,0.00000000,,,false,1,3-5338"}));
    }
}

TEST(AnalyzeTerrainCsv, Ut023) {  // trace: UT-analyze_terrain_csv-023
    // UT-analyze_terrain_scan-018 の (b) の行。コルの座標は 2.4 の tile_to_latlon
    const std::vector<PeakColRow> rows = {
        sea_row(10, 10, 500.0f),
        key_col_row(12, 10, 500.0f, 500.0f, 0.0f, 11, tile_to_latlon(3716618.5, 1654410.5, 22))};
    const std::vector<TargetPeak> peaks = {
        target_peak("35.48686457", "138.99998903", 35.48686457, 138.99998903, {7433238, 3308818})};
    GridRange range = one_tile_range(true);
    range.picks = {{GridXY{12, 10}, Z15Pixel{7433238, 3308818}}};
    const std::string want =
        csv_text({"35.48686457,138.99998903,500.00,35.48677721,138.99992466,500.00,0.00,true,11,4-5338-NW"});
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(filtered_csv(rows, range, "4-5338-NW", peaks), want);
    }
    {
        SCOPED_TRACE("(b)");
        range.picks.emplace(GridXY{10, 10}, Z15Pixel{7433234, 3308818});
        EXPECT_EQ(filtered_csv(rows, range, "4-5338-NW", peaks), want);
    }
}

TEST(AnalyzeTerrainCsv, Ut024) {  // trace: UT-analyze_terrain_csv-024
    const CsvDir dir;
    grid_to_csv({{10, 10, 130.0f}, {20, 10, elevation_e}}, one_tile_range(false), {}, dir.path);
    EXPECT_EQ(read_bytes(dir.sub("3-5338.csv")),
              csv_text({"35.48717906,138.99943113,130.00,0.00000000,0.00000000,0.00,130.00,true,-1,3-5338"}));
}

TEST(AnalyzeTerrainCsv, Ut025) {  // trace: UT-analyze_terrain_csv-025
    const CsvDir dir;
    write_bytes(dir.sub("3-5338.csv"),
                csv_text({"35.48749355,138.99943113,200.00,0.00000000,0.00000000,,,false,1,3-5338"}));
    const Piped got = grid_to_csv({{20, 10, elevation_e}}, one_tile_range(false), {}, dir.path);
    EXPECT_TRUE(got.filtered.empty());
    EXPECT_EQ(read_bytes(dir.sub("3-5338.csv")), csv_header + "\n");
    EXPECT_FALSE(fs::exists(dir.sub("3-5338.csv.tmp")));
    EXPECT_EQ(got.got.err, "");
}

TEST(AnalyzeTerrainCsv, Ut026) {  // trace: UT-analyze_terrain_csv-026
    const CsvDir dir;
    GridRange range = one_tile_range(true);
    range.picks = {{GridXY{10, 10}, Z15Pixel{7433234, 3308818}}};
    const std::vector<TargetPeak> peaks = {
        target_peak("35.48686457", "138.99981737", 35.48686457, 138.99981737, {7433234, 3308818})};
    const Piped got = grid_to_csv({{10, 10, elevation_e}, {10, 20, 500.0f}}, range, peaks, dir.path);
    EXPECT_EQ(read_bytes(dir.sub("4-5338-NW.csv")),
              csv_text({"35.48686457,138.99981737,129.99,0.00000000,0.00000000,0.00,129.99,true,-1,4-5338-NW"}));
    ASSERT_EQ(got.rows.size(), 2u);
    {
        SCOPED_TRACE("海面 (10, 20) 500");
        expect_same_row(got.rows[0], sea_row(10, 20, 500.0f));
    }
    {
        SCOPED_TRACE("海面 (10, 10) 129.99");
        expect_same_row(got.rows[1], sea_row(10, 10, elevation_e));
    }
}

TEST(AnalyzeTerrainCsv, Ut027) {  // trace: UT-analyze_terrain_csv-027
    const CsvDir dir;
    GridRange range = one_tile_range(true);
    range.picks = {{GridXY{10, 10}, Z15Pixel{7433234, 3308818}}, {GridXY{10, 30}, Z15Pixel{7433234, 3308858}}};
    // 座標の欄は照合に使わない（画素で照合する）
    const std::vector<TargetPeak> peaks = {
        target_peak("35.48686457", "138.99981737", 35.48686457, 138.99981737, {7433234, 3308818}),
        target_peak("35.48546680", "138.99981737", 35.48546680, 138.99981737, {7433234, 3308858})};
    grid_to_csv({{10, 10, 500.0f}, {11, 10, 600.0f}, {10, 30, 300.0f}}, range, peaks, dir.path);
    const std::string path = dir.sub("4-5338-NW.csv");
    EXPECT_EQ(read_bytes(path),
              csv_text({"35.48546680,138.99981737,300.00,0.00000000,0.00000000,0.00,300.00,true,-1,4-5338-NW"}));
    {
        SCOPED_TRACE("(a)");
        expect_pixels(read_back(path, peaks, 4), {{7433234, 3308858}});
    }
    {
        SCOPED_TRACE("(b)");
        expect_pixels(read_back(path, {peaks[0]}, 4), {});
    }
}

TEST(AnalyzeTerrainCsv, Ut028) {  // trace: UT-analyze_terrain_csv-028
    {
        SCOPED_TRACE("(a)");
        expect_rb2(csv_text({replaced(line2_015, ",true,", ",TRUE,"), line3_015, line4_015}),
                   "2 行目の key_col_resolved が true でも false でもない: "
                   "36.00465613,139.99880075,1234.56,35.01234568,135.10000000,1000.25,234.31,TRUE,12,4-5439-NW");
    }
    {
        SCOPED_TRACE("(b)");
        const std::string swapped =
            "peak_lon,peak_lat,peak_elev,col_lat,col_lon,col_elev,prominence,key_col_resolved,col_margin_px,"
            "analysis_id";
        expect_rb2(replaced(text_015(), csv_header, swapped),
                   "見出しの行が per-mesh CSV の列の並びでない: " + swapped);
    }
}

TEST(AnalyzeTerrainCsv, Ut031) {  // trace: UT-analyze_terrain_csv-031
    const std::vector<TargetPeak> peaks = peaks_015();
    const auto read_in_child = [&](const std::string& path) {
        return run_logged_child([&] {
            std::vector<std::string> values;
            for (const Z15Pixel& pixel : read_back_peak_csv(path, peaks, 4)) {
                values.push_back(std::to_string(pixel.gx) + " " + std::to_string(pixel.gy));
            }
            write_return_values(values);
        });
    };
    const std::vector<std::string> return_prefixes = {"RETURN_VALUE ", "RETURN_END "};
    const std::vector<std::string> exit_prefixes = {"EXITREQUEST_CODE "};
    {
        SCOPED_TRACE("(a)");  // (パイプ)
        const TempDir tmp;
        const std::string path = tmp.sub("3-5339.csv");
        ASSERT_EQ(mkfifo(path.c_str(), 0600), 0);
        const ChildResult got = read_in_child(path);
        ASSERT_EQ(got.failure, "");
        ASSERT_TRUE(WIFEXITED(got.status));
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        EXPECT_EQ(got.err, rb1(path, "通常のファイルでない", 4));
        EXPECT_EQ(marked_lines(got.out, return_prefixes), std::vector<std::string>{});
        EXPECT_EQ(marked_lines(got.out, exit_prefixes), std::vector<std::string>{"EXITREQUEST_CODE 1"});
    }
    {
        SCOPED_TRACE("(b)");  // (リンク)
        const TempDir tmp;
        const std::string path = tmp.sub("3-5339.csv");
        fs::create_directory(tmp.sub("real"));
        write_bytes(tmp.sub("real/3-5339.csv"), text_015());
        fs::create_symlink(tmp.sub("real/3-5339.csv"), path);
        const ChildResult got = read_in_child(path);
        ASSERT_EQ(got.failure, "");
        ASSERT_TRUE(WIFEXITED(got.status));
        EXPECT_EQ(WEXITSTATUS(got.status), EXIT_OK);
        EXPECT_EQ(got.err, "");
        EXPECT_EQ(marked_lines(got.out, return_prefixes),
                  (std::vector<std::string>{"RETURN_VALUE 7456512 3293952", "RETURN_END 1"}));
        EXPECT_EQ(marked_lines(got.out, exit_prefixes), std::vector<std::string>{});
    }
}

TEST(AnalyzeTerrainCsv, Ut032) {  // trace: UT-analyze_terrain_csv-032
    const auto expect_invalid = [](const std::vector<PeakCsvRow>& rows, const std::string& analysis_id) {
        const CsvDir dir;
        const Captured got = write_captured(rows, analysis_id, dir.path);
        EXPECT_EQ(got.invalid, 1);
        EXPECT_EQ(got.err, "");
        EXPECT_TRUE(fs::is_empty(dir.path));
    };
    {
        SCOPED_TRACE("(a)");
        std::vector<PeakCsvRow> rows = rows_008();
        rows[0].row.col_lat = 180.5;
        expect_invalid(rows, "3-5235");
    }
    {
        SCOPED_TRACE("(b)");
        std::vector<PeakCsvRow> rows = rows_008();
        rows[0].row.col_lon = -180.5;
        expect_invalid(rows, "3-5235");
    }
    {
        SCOPED_TRACE("(c)");
        std::vector<PeakCsvRow> rows = rows_008();
        rows[0].row.col_elevation = std::numeric_limits<float>::quiet_NaN();
        expect_invalid(rows, "3-5235");
    }
    struct Input {
        const char* mark;
        const char* analysis_id;
    };
    const std::vector<Input> inputs = {
        {"(d)", ""},
        {"(e)", "4-5135-NN"},
        {"(f)", "3-533"},
        {"(g)", "3-53\xD9\xA3"},   // U+0663
        {"(h)", "3-533\xD9\xA3"},  // U+0663
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        expect_invalid(rows_008(), input.analysis_id);
    }
}
