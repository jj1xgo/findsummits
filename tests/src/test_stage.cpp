#include "common.hpp"
#include "csv.hpp"
#include "record.hpp"
#include "window.hpp"
#include "zone.hpp"

#include <gtest/gtest.h>

#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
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

}  // namespace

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
        const std::string& feature = geojson[i + 1];
        EXPECT_EQ(json_lexeme(feature, "feature_type"), types[i]);
        EXPECT_EQ(json_lexeme(feature, "peak_lat"), peak_lat);
        EXPECT_EQ(json_lexeme(feature, "peak_lon"), peak_lon);
    }
}
