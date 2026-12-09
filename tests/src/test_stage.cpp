#include "common.hpp"
#include "convert.hpp"
#include "csv.hpp"
#include "grid.hpp"
#include "record.hpp"
#include "scan.hpp"
#include "stage.hpp"
#include "window.hpp"
#include "zone.hpp"

#include <gtest/gtest.h>

#include <opencv2/core.hpp>
#include <opencv2/imgcodecs.hpp>

#include <fcntl.h>
#include <unistd.h>

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>
#include <utility>
#include <vector>

namespace {

namespace fs = std::filesystem;
using MeshSet = std::set<std::string>;

// ---- 同じプロセス（UT 6.11 の準備） ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_stage_XXXXXX").string();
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

void write_file(const std::string& path, const std::string& bytes) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    out.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
    out.close();
    if (!out) {
        throw std::runtime_error("write_file: " + path);
    }
}

std::string read_bytes(const std::string& path) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        throw std::runtime_error("read_bytes: " + path);
    }
    return std::string(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
}

// 一時のディレクトリ <tmp> と、その下の設定ファイル、除外のリスト、日本全土のリスト
struct SameProcess {
    TempDir tmp{};
    Config config{};
    SameProcess() {
        write_file(tmp.sub("c.ini"), "[paths]\ndata_dir = " + tmp.sub("data") + "\n");
        fs::create_directories(tmp.sub("data/boundaries"));
        write_file(tmp.sub("data/boundaries/nt_excluded_meshes.txt"), "6848\n");
        write_file(tmp.sub("japan.txt"), "5235\n5236\n6848\n");
        config = load_config(tmp.sub("c.ini"),
                             {"data_dir", "log_dir", "prominence_primary_m", "activation_zone_drop_m",
                              "delete_zone_max_drop_m", "prominence_final_m"},
                             {"data_dir"});
    }
};

// \n で終わる行に分ける（終わりの \n の無い断片は失敗にする）
std::vector<std::string> lines_of(const std::string& text) {
    std::vector<std::string> lines;
    std::size_t begin = 0;
    while (begin < text.size()) {
        const std::size_t end = text.find('\n', begin);
        if (end == std::string::npos) {
            throw std::runtime_error("終わりの改行が無い");
        }
        lines.push_back(text.substr(begin, end - begin));
        begin = end + 1;
    }
    return lines;
}

// "<key>": の後から、次の , か } の前まで
std::string json_lexeme(const std::string& line, const std::string& key) {
    const std::string head = "\"" + key + "\":";
    const std::size_t at = line.find(head);
    if (at == std::string::npos) {
        return {};
    }
    const std::size_t begin = at + head.size();
    return line.substr(begin, line.find_first_of(",}", begin) - begin);
}

// Feature の行の頭（{"type":"Feature",）の直後の "properties":{ から、その閉じの } まで（値に { } は無い）。
// 行がその形で始まらなければ空。行のどこかの "properties":{ でなく、Feature 自身の properties を切り出すため
std::string properties_of(const std::string& line) {
    const std::string head = "{\"type\":\"Feature\",";
    if (line.compare(0, head.size(), head) != 0 ||
        line.compare(head.size(), std::string("\"properties\":{").size(), "\"properties\":{") != 0) {
        return {};
    }
    const std::size_t begin = head.size();
    const std::size_t end = line.find('}', begin);
    return end == std::string::npos ? std::string{} : line.substr(begin, end - begin + 1);
}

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

struct Captured {
    int exits = 0;  // ExitRequest を捕まえた回数
    int code = -1;  // ExitRequest の code
    std::string out;
    std::string err;
};

Captured run_captured(const std::function<void()>& step) {
    const TempDir capture;
    Captured result;
    std::fflush(nullptr);
    {
        const Redirect out(1, capture.sub("stdout"));
        const Redirect err(2, capture.sub("stderr"));
        try {
            step();
        } catch (const ExitRequest& e) {
            ++result.exits;
            result.code = e.code;
        }
        std::fflush(nullptr);
    }
    result.out = read_bytes(capture.sub("stdout"));
    result.err = read_bytes(capture.sub("stderr"));
    return result;
}

// ---- 本物のタイル（UT 6.4 の「タイルを置く」の書き方。tiles_dir は <tmp>/data/tiles） ----

// UT は色を RGB で書く。OpenCV の並びは B・G・R
cv::Vec3b rgb(int r, int g, int b) {
    return {static_cast<unsigned char>(b), static_cast<unsigned char>(g), static_cast<unsigned char>(r)};
}

const cv::Vec3b color_100m = rgb(0, 39, 16);
const cv::Vec3b color_130m = rgb(0, 50, 200);
const cv::Vec3b color_129m99 = rgb(0, 50, 199);
const cv::Vec3b color_400m = rgb(0, 156, 64);
const cv::Vec3b color_500m = rgb(0, 195, 80);
const cv::Vec3b color_600m = rgb(0, 234, 96);
const cv::Vec3b color_nodata = rgb(128, 0, 0);

// 256×256 の 1 色のタイル
cv::Mat solid_tile(const cv::Vec3b& color) {
    return cv::Mat(256, 256, CV_8UC3, cv::Scalar(color[0], color[1], color[2]));
}

void put_tile(const std::string& tiles_dir, const std::string& service, int z, int x, int y, const cv::Mat& image) {
    const std::string dir = tiles_dir + "/" + service + "/" + std::to_string(z) + "/" + std::to_string(x);
    fs::create_directories(dir);
    const std::string path = dir + "/" + std::to_string(y) + ".png";
    if (!cv::imwrite(path, image)) {
        throw std::runtime_error("put_tile: " + path);
    }
}

// UT 6.3 の 025 の (a)(b)(c) の位置に、全画素 100m のタイルを置く
void put_window_025(const std::string& tiles_dir, char mark) {
    const cv::Mat tile = solid_tile(color_100m);
    if (mark == 'c') {
        put_tile(tiles_dir, "dem_png", 14, 14290, 6581, tile);  // S1 だけ
        return;
    }
    // DEM10b のタイル 53 枚（y・x の昇順）。先頭の 4 枚（S1〜S4）の DEM5a は子の 1 位置だけ
    std::vector<std::pair<int, int>> parents;
    for (int x = 14290; x <= 14335; ++x) {
        parents.emplace_back(x, 6581);
    }
    for (int x = 14290; x <= 14296; ++x) {
        parents.emplace_back(x, 6582);
    }
    for (std::size_t i = 0; i < parents.size(); ++i) {
        const int x = 2 * parents[i].first;
        const int y = 2 * parents[i].second;
        put_tile(tiles_dir, "dem5a_png", 15, x, y, tile);
        if (i >= 4) {
            put_tile(tiles_dir, "dem5a_png", 15, x + 1, y, tile);
            put_tile(tiles_dir, "dem5a_png", 15, x, y + 1, tile);
            put_tile(tiles_dir, "dem5a_png", 15, x + 1, y + 1, tile);
        }
    }
    const int excluded = mark == 'a' ? 2 : 3;  // DEM10b から除く先頭の枚数
    for (int y = 6581; y <= 6617; ++y) {
        for (int x = 14290; x <= 14335; ++x) {
            if (y != 6581 || x >= 14290 + excluded) {
                put_tile(tiles_dir, "dem_png", 14, x, y, tile);
            }
        }
    }
}

bool is_non_empty_file(const std::string& path) {
    return fs::is_regular_file(path) && fs::file_size(path) > 0;
}

// 024・025 の 4934 だけのリストと、通常解析の出力のパス
struct Mesh4934 {
    SameProcess same{};
    std::string japan = same.tmp.sub("japan.txt");
    std::string tiles = same.tmp.sub("data/tiles");
    std::string csv = same.tmp.sub("data/results/csv");
    std::string png = same.tmp.sub("data/images/3-4934_terrain.png");
    std::string peak_csv = csv + "/3-4934.csv";
    std::string geojson = csv + "/3-4934.geojson";
    std::string meshset = csv + "/3-4934.meshset";
    Mesh4934() {
        write_file(japan, "4934\n");
        write_file(same.tmp.sub("data/boundaries/nt_excluded_meshes.txt"), "");
    }
    Captured run() const {
        return run_captured([&] { run_normal_mode(japan, true, {"4934"}, same.config); });
    }
};

// 終えた通常解析の要約の行（SL4）
std::string sl4_of_4934(int rows) {
    return "結果の要約: 通常解析を終えた。対象メッシュ 1、per-mesh CSV を書いたメッシュ 1、ピークの行 " +
           std::to_string(rows);
}

const std::string peak_csv_header =
    "peak_lat,peak_lon,peak_elev,col_lat,col_lon,col_elev,prominence,key_col_resolved,col_margin_px,"
    "analysis_id\n";

// ---- 差し替える rename（UT 6.11） ----

struct RenameHook {
    std::string to;  // このパスへの rename が成功したら、返す前に action を呼ぶ
    std::function<void()> action;
    int calls = 0;
    bool failed = false;  // action が例外を投げた
};

// 空でない間だけ、下の rename が見る
std::vector<RenameHook>* rename_hooks = nullptr;

class RenameHooks {
public:
    explicit RenameHooks(std::vector<RenameHook>& hooks) { rename_hooks = &hooks; }
    RenameHooks(const RenameHooks&) = delete;
    RenameHooks& operator=(const RenameHooks&) = delete;
    ~RenameHooks() { rename_hooks = nullptr; }
};

// 022・023 の広域の起動の準備（日本全土、空の除外のリスト、コル未確定ピーク座標リスト）と、出力のパス
struct Wide {
    SameProcess same{};
    std::string japan = same.tmp.sub("japan.txt");
    std::string peaks = same.tmp.sub("u.csv");
    std::string tiles = same.tmp.sub("data/tiles");
    std::string csv = same.tmp.sub("data/results/csv");
    std::string images = same.tmp.sub("data/images");

    Wide(const std::string& japan_meshes, const std::string& peak_row) {
        write_file(japan, japan_meshes);
        write_file(same.tmp.sub("data/boundaries/nt_excluded_meshes.txt"), "");
        write_file(peaks, "peak_lat,peak_lon\n" + peak_row);
    }
    std::string peak_csv(const std::string& corner) const { return csv + "/4-5235-" + corner + ".csv"; }
    std::string meshset(const std::string& corner) const { return csv + "/4-5235-" + corner + ".meshset"; }
    std::string png(const std::string& corner) const { return images + "/4-5235-" + corner + "_terrain.png"; }
    Captured run() const {
        return run_captured([&] { run_wide_mode(japan, 4, peaks, same.config); });
    }
};

}  // namespace

// C の rename の代わりに、この実行ファイルの全体で使われる
extern "C" int rename(const char* from, const char* to) noexcept {
    const int result = renameat(AT_FDCWD, from, AT_FDCWD, to);
    if (result == 0 && rename_hooks != nullptr) {
        for (RenameHook& hook : *rename_hooks) {
            if (hook.to == to) {
                ++hook.calls;
                try {
                    hook.action();
                } catch (...) {
                    hook.failed = true;
                }
            }
        }
    }
    return result;
}

TEST(AnalyzeTerrainStage, Ut017) {  // trace: UT-analyze_terrain_stage-017
    const SameProcess same;
    const std::string csv_dir = same.tmp.sub("csv");
    fs::create_directory(csv_dir);
    write_meshset({"5235", "5236", "5335"}, "3-5235", csv_dir);
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(read_meshset(csv_dir + "/3-5235.meshset", 4), (MeshSet{"5235", "5236", "5335"}));
    }
    {
        SCOPED_TRACE("(b)");
        const PatternCover got = is_pattern_covered(csv_dir, "5235", {"5235", "5236"}, 4);
        EXPECT_TRUE(got.covered);
        EXPECT_EQ(got.meshset_path, csv_dir + "/3-5235.meshset");
    }
    {
        SCOPED_TRACE("(c)");
        EXPECT_FALSE(is_pattern_covered(csv_dir, "5235", {"5235", "5237"}, 4).covered);
    }
}

TEST(AnalyzeTerrainStage, Ut018) {  // trace: UT-analyze_terrain_stage-018
    const SameProcess same;
    const std::string csv_dir = same.tmp.sub("csv");
    fs::create_directory(csv_dir);

    // UT 6.8 の「基本の範囲」と「小さいグリッド」
    GridRange range;
    range.meshes = {"5235"};
    range.z14 = false;
    range.box.bbox = mesh_to_latlon("5235");
    range.box.x_min = 28671;
    range.box.x_max = 28672;
    range.box.y_min = 12979;
    range.box.y_max = 12979;
    ElevationGrid grid;
    grid.width = 514;
    grid.height = 258;
    grid.values.assign(static_cast<std::size_t>(grid.width) * static_cast<std::size_t>(grid.height), 0.0f);
    grid.values[static_cast<std::size_t>(100 * grid.width + 300)] = 200.0f;

    PeakColRow col_row;
    col_row.peak = {300, 100};
    col_row.peak_elevation = 200.0f;
    col_row.key_col_resolved = true;
    col_row.col_elevation = 0.0f;
    col_row.prominence = 200.0f;

    const std::vector<PeakCsvRow> rows = filter_peak_rows({col_row}, range, "3-5235", 100, {});
    ASSERT_EQ(rows.size(), 1u);
    write_peak_csv(rows, "3-5235", csv_dir);

    // LLD 6.11.3 の run_normal_mode の 6 の 6 の順
    std::vector<std::uint64_t> marks(
        static_cast<std::size_t>((static_cast<std::int64_t>(grid.width) * grid.height + 63) / 64), 0);
    std::vector<RowZones> zones;
    for (const PeakCsvRow& row : rows) {
        RowZones row_zones;
        for (const ZoneKind kind : {ZoneKind::Activation, ZoneKind::Delete}) {
            const ZoneFill fill = fill_zone(row, kind, grid, range,
                                            same.config.values.at("activation_zone_drop_m").integer,
                                            same.config.values.at("delete_zone_max_drop_m").integer, marks);
            const bool complete = judge_area_complete(fill.pixels, fill.threshold, grid, range, {"5235"}, {});
            std::vector<ZonePolygon> polygons = trace_outline(fill.pixels, range);
            if (kind == ZoneKind::Activation) {
                row_zones.activation_zone = std::move(polygons);
                row_zones.activation_complete = complete;
            } else {
                row_zones.delete_zone = std::move(polygons);
                row_zones.delete_complete = complete;
            }
        }
        zones.push_back(std::move(row_zones));
    }
    write_zone_geojson(rows, zones, "3-5235", csv_dir);

    const std::vector<std::string> csv = lines_of(read_bytes(csv_dir + "/3-5235.csv"));
    ASSERT_EQ(csv.size(), 2u);  // 見出しの行とデータの行 1 つ
    const std::size_t first_comma = csv[1].find(',');
    const std::size_t second_comma = csv[1].find(',', first_comma + 1);
    ASSERT_NE(second_comma, std::string::npos);
    const std::string peak_lat = csv[1].substr(0, first_comma);
    const std::string peak_lon = csv[1].substr(first_comma + 1, second_comma - first_comma - 1);

    // 6.8.3 の書き方: 1 行目と最後の行の間が、1 行に 1 つの Feature
    const std::vector<std::string> geojson = lines_of(read_bytes(csv_dir + "/3-5235.geojson"));
    ASSERT_EQ(geojson.size(), 5u);
    EXPECT_EQ(geojson.front(), "{\"type\":\"FeatureCollection\",\"features\":[");
    EXPECT_EQ(geojson.back(), "]}");
    const std::vector<std::string> types = {"\"delete_zone\"", "\"activation_zone\"", "\"peak\""};
    for (std::size_t i = 0; i < types.size(); ++i) {
        SCOPED_TRACE("Feature " + types[i]);
        const std::string properties = properties_of(geojson[i + 1]);
        EXPECT_EQ(json_lexeme(properties, "feature_type"), types[i]);
        EXPECT_EQ(json_lexeme(properties, "peak_lat"), peak_lat);
        EXPECT_EQ(json_lexeme(properties, "peak_lon"), peak_lon);
    }
}

TEST(AnalyzeTerrainStage, Ut022) {  // trace: UT-analyze_terrain_stage-022
    const std::string ne_row =
        "34.98695452,135.00002146,500.00,0.00000000,0.00000000,0.00,500.00,true,-1,4-5235-NE";
    std::string altered_row = ne_row;
    altered_row.replace(altered_row.find("true"), 4, "TRUE");
    const std::string altered_header =
        "peak_lon,peak_lat,peak_elev,col_lat,col_lon,col_elev,prominence,key_col_resolved,col_margin_px,"
        "analysis_id";
    for (const char mark : {'a', 'b'}) {
        SCOPED_TRACE(std::string("(") + mark + ")");
        const Wide wide("5234\n5235\n", "34.98695452,135.00002146\n");
        cv::Mat dem5a = solid_tile(color_nodata);
        dem5a.at<cv::Vec3b>(200, 0) = color_500m;  // (行, 列)
        put_tile(wide.tiles, "dem5a_png", 15, 28672, 12980, dem5a);
        put_tile(wide.tiles, "dem_png", 14, 14336, 6490, solid_tile(color_nodata));
        put_tile(wide.tiles, "dem_png", 14, 14300, 6490, solid_tile(color_nodata));

        std::string kept_csv;
        std::string kept_meshset;
        std::string kept_png;
        std::string ne_written;
        std::vector<RenameHook> hooks = {
            {wide.meshset("NW"),
             [&] {
                 kept_csv = read_bytes(wide.peak_csv("NW"));
                 kept_meshset = read_bytes(wide.meshset("NW"));
                 kept_png = read_bytes(wide.png("NW"));
             }},
            {wide.peak_csv("NE"),
             [&] {
                 ne_written = read_bytes(wide.peak_csv("NE"));
                 write_file(wide.peak_csv("NE"), mark == 'a' ? peak_csv_header + altered_row + "\n"
                                                             : altered_header + "\n" + ne_row + "\n");
             }},
        };
        Captured got;
        {
            const RenameHooks installed(hooks);
            got = wide.run();
        }

        // (1) 止まり方
        EXPECT_EQ(got.exits, 1);
        EXPECT_EQ(got.code, 1);
        for (const RenameHook& hook : hooks) {
            EXPECT_EQ(hook.calls, 1) << hook.to;
            EXPECT_FALSE(hook.failed) << hook.to;
        }
        EXPECT_EQ(ne_written, peak_csv_header + ne_row + "\n");
        // (2) 標準エラー出力
        const std::string detail =
            mark == 'a' ? "2 行目の key_col_resolved が true でも false でもない: " + altered_row
                        : "見出しの行が per-mesh CSV の列の並びでない: " + altered_header;
        EXPECT_EQ(got.err, "ERROR: 早期終了の判定に読み戻した per-mesh CSV の書式が違う: " + wide.peak_csv("NE") +
                               ": " + detail +
                               "\n対処: ディスクの状態を確かめてから、scripts/run_pipeline.sh --phase 3 --n 4 "
                               "を起動し直して、その段をやり直す"
                               "（設定ファイルを指定して起動したときは、同じ --config を付ける）\n");
        // (3) パターンごとの出力
        ASSERT_TRUE(fs::is_regular_file(wide.peak_csv("NW")));
        ASSERT_TRUE(fs::is_regular_file(wide.meshset("NW")));
        ASSERT_TRUE(fs::is_regular_file(wide.png("NW")));
        EXPECT_EQ(read_bytes(wide.peak_csv("NW")), kept_csv);
        EXPECT_EQ(read_bytes(wide.meshset("NW")), kept_meshset);
        EXPECT_TRUE(read_bytes(wide.png("NW")) == kept_png);  // PNG は中身を出力しない
        EXPECT_EQ(kept_csv, peak_csv_header +
                                "34.98695452,135.00002146,500.00,0.00000000,0.00000000,,,false,1,4-5235-NW\n");
        EXPECT_EQ(kept_meshset, "5235\n");
        EXPECT_FALSE(kept_png.empty());
        for (const std::string corner : {"SW", "SE"}) {
            EXPECT_FALSE(fs::exists(wide.peak_csv(corner))) << corner;
            EXPECT_FALSE(fs::exists(wide.meshset(corner))) << corner;
            EXPECT_FALSE(fs::exists(wide.png(corner))) << corner;
        }
        // (4) 標準出力
        const std::vector<std::string> out = lines_of(got.out);
        ASSERT_FALSE(out.empty());
        EXPECT_EQ(out.back(),
                  "結果の要約: 途中で止まった（4-5235-NE の解析）。対象ピーク 1、対象メッシュ 1、"
                  "解析したパターン 1、省略したパターン 0、ピークの行 2");
    }
}

TEST(AnalyzeTerrainStage, Ut023) {  // trace: UT-analyze_terrain_stage-023
    // UT 6.11 の「広域の山」
    const Wide wide("5234\n5235\n5335\n", "34.98695452,135.30781031\n");
    cv::Mat dem5a = solid_tile(color_nodata);
    dem5a.at<cv::Vec3b>(200, 4) = color_500m;  // (行, 列)
    dem5a.at<cv::Vec3b>(200, 5) = color_400m;
    dem5a.at<cv::Vec3b>(200, 6) = color_400m;
    dem5a.at<cv::Vec3b>(200, 7) = color_600m;
    put_tile(wide.tiles, "dem5a_png", 15, 28700, 12980, dem5a);
    put_tile(wide.tiles, "dem_png", 14, 14350, 6490, solid_tile(color_nodata));
    put_tile(wide.tiles, "dem_png", 14, 14300, 6490, solid_tile(color_nodata));
    put_tile(wide.tiles, "dem_png", 14, 14350, 6450, solid_tile(color_nodata));

    const Captured got = wide.run();
    // (1) 止まり方
    EXPECT_EQ(got.exits, 0);
    // (2) 標準エラー出力
    EXPECT_EQ(got.err, "");
    // (3) パターンごとの出力
    for (const std::string corner : {"NW", "NE"}) {
        EXPECT_TRUE(is_non_empty_file(wide.peak_csv(corner))) << corner;
        EXPECT_TRUE(is_non_empty_file(wide.meshset(corner))) << corner;
        EXPECT_TRUE(is_non_empty_file(wide.png(corner))) << corner;
    }
    EXPECT_EQ(read_bytes(wide.peak_csv("NW")), peak_csv_header);
    EXPECT_EQ(read_bytes(wide.meshset("NW")), "5235\n");
    EXPECT_EQ(read_bytes(wide.meshset("NE")), "5234\n5235\n");
    EXPECT_EQ(read_bytes(wide.meshset("SW")), "5235\n5335\n");
    EXPECT_EQ(read_bytes(wide.meshset("SE")), "5234\n5235\n5335\n");
    // (4) 標準出力
    const std::vector<std::string> out = lines_of(got.out);
    for (const std::string& line : out) {
        EXPECT_FALSE(line.starts_with("残りのパターンを行わない")) << line;
    }
    ASSERT_FALSE(out.empty());
    EXPECT_EQ(out.back(),
              "結果の要約: 広域解析（N=4）を終えた。対象ピーク 1、対象メッシュ 1、解析したパターン 4、"
              "省略したパターン 0、ピークの行 0");
}

TEST(AnalyzeTerrainStage, Ut024) {  // trace: UT-analyze_terrain_stage-024
    for (const char mark : {'a', 'b', 'c'}) {
        SCOPED_TRACE(std::string("(") + mark + ")");
        const Mesh4934 mesh;
        put_window_025(mesh.tiles, mark);
        const Captured got = mesh.run();
        const std::vector<std::string> out = lines_of(got.out);
        ASSERT_FALSE(out.empty());
        if (mark == 'b') {
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 1);
            EXPECT_EQ(got.err,
                      "ERROR: DEM10b のタイルの欠けが 1% を超える解析対象メッシュがある: "
                      "4934（DEM5 のタイルがある位置 200、うち DEM10b のタイルが無い位置 3、1.500%、"
                      "DEM10b のタイルが無い先頭のタイル: 14/14290/6581 14/14291/6581 14/14292/6581）\n"
                      "対処: メッシュごとに venv/bin/python3 scripts/fetch_tiles.py --mesh <コード> "
                      "を起動してタイルを取り直してから、解析を起動し直す"
                      "（設定ファイルを指定して起動したときは、どちらにも同じ --config を付ける）\n");
            for (const std::string& path : {mesh.png, mesh.peak_csv, mesh.geojson, mesh.meshset}) {
                EXPECT_FALSE(fs::exists(path)) << path;
            }
            EXPECT_EQ(out.back(), "結果の要約: 途中で止まった（3-4934 の解析）。対象メッシュ 1、"
                                  "per-mesh CSV を書いたメッシュ 0、ピークの行 0");
        } else {
            EXPECT_EQ(got.exits, 0);
            EXPECT_EQ(got.err, "");
            for (const std::string& path : {mesh.png, mesh.peak_csv, mesh.geojson, mesh.meshset}) {
                EXPECT_TRUE(is_non_empty_file(path)) << path;
            }
            EXPECT_EQ(read_bytes(mesh.meshset), "4934\n");
            EXPECT_EQ(out.back(), sl4_of_4934(0));
        }
    }
}

TEST(AnalyzeTerrainStage, Ut025) {  // trace: UT-analyze_terrain_stage-025
    const std::string row = "32.98985760,134.20943499,130.00,0.00000000,0.00000000,0.00,130.00,true,-1,3-4934\n";
    for (const char mark : {'a', 'b'}) {
        SCOPED_TRACE(std::string("(") + mark + ")");
        const Mesh4934 mesh;
        cv::Mat dem5a = solid_tile(color_nodata);
        if (mark == 'a') {
            dem5a.at<cv::Vec3b>(10, 10) = color_130m;  // (行, 列)
        }
        dem5a.at<cv::Vec3b>(100, 100) = color_129m99;
        put_tile(mesh.tiles, "dem5a_png", 15, 28600, 13200, dem5a);
        put_tile(mesh.tiles, "dem_png", 14, 14300, 6600, solid_tile(color_nodata));
        if (mark == 'b') {
            fs::create_directories(mesh.csv);
            write_file(mesh.peak_csv, peak_csv_header + row);
        }
        const Captured got = mesh.run();
        EXPECT_EQ(got.exits, 0);
        EXPECT_EQ(got.err, "");
        EXPECT_EQ(read_bytes(mesh.peak_csv), mark == 'a' ? peak_csv_header + row : peak_csv_header);
        for (const std::string& path : {mesh.geojson, mesh.meshset, mesh.png}) {
            EXPECT_TRUE(is_non_empty_file(path)) << path;
        }
        EXPECT_EQ(read_bytes(mesh.meshset), "4934\n");
        const std::vector<std::string> out = lines_of(got.out);
        ASSERT_FALSE(out.empty());
        EXPECT_EQ(out.back(), sl4_of_4934(mark == 'a' ? 1 : 0));
    }
}
