// trace: LLD-analyze_terrain_grid
#pragma once
#include <compare>
#include <cstdint>
#include <map>
#include <set>
#include <string>
#include <vector>
#include <opencv2/core.hpp>
#include "convert.hpp"
#include "target.hpp"

constexpr float NODATA_ELEVATION = -9999.0f;

struct AnalysisBox {
    MeshBounds bbox;     // 解析対象メッシュを囲む最小の矩形の四隅
    int x_min = 0;       // Z15 のタイル番号の範囲（両端を含む）
    int x_max = 0;
    int y_min = 0;
    int y_max = 0;
};

struct TileImage {
    cv::Mat bgr;              // CV_8UC3・256×256。無い・読めないときは全画素が cv::Vec3b(0, 0, 128)
    bool unreadable = false;  // 真なら読めないタイル（無いタイルは偽）
    std::string reason;       // 読めないときの理由（それ以外は空）
};

struct DecodedElevation {
    std::int32_t x = 0;       // R×65536 + G×256 + B（0〜0xFFFFFF）
    float elevation = 0.0f;   // 符号付きの標高（NODATA は NODATA_ELEVATION）
};

struct UnreadableTile {
    std::string path;
    std::string reason;
};

struct TileElevation {
    std::vector<float> values;                // 65,536 個。タイル内の画素 (i, j) は values[j * 256 + i]
    std::vector<UnreadableTile> unreadable;   // 読めなかったタイル（読んだ順）
};

struct GridXY {
    int px = 0;
    int py = 0;
    auto operator<=>(const GridXY&) const = default;
};

struct ElevationGrid {
    int width = 0;
    int height = 0;
    std::vector<float> values;   // 画素 (px, py) は values[static_cast<std::int64_t>(py) * width + px]
};

struct GridRange {
    std::set<std::string> meshes;       // 解析対象メッシュ
    bool z14 = false;                   // 偽なら Z15 のグリッド（タイル 1 枚が 256 画素）、真なら Z14（128 画素）
    AnalysisBox box;                    // tile_range の結果（Z14 のグリッドも Z15 のタイル番号の範囲）
    std::map<GridXY, Z15Pixel> picks;   // Z14 だけ。縮約で採った画素の Z15 の座標の控え（Z15 は空）
};

struct GridResult {
    ElevationGrid grid;
    GridRange range;
};

AnalysisBox tile_range(const std::set<std::string>& meshes);
TileImage read_tile(const std::string& path);
cv::Vec3b select_dem_rgb(const cv::Vec3b& dem5a, const cv::Vec3b& dem5b,
                         const cv::Vec3b& dem5c, const cv::Vec3b& dem10b);
DecodedElevation decode_signed_elevation(const cv::Vec3b& bgr);
float clamp_to_sea_level(std::int32_t x, float elevation);
std::string pixel_center_mesh(const Z15Pixel& pixel);
TileElevation build_tile_elevation(const TileXY& tile, const std::set<std::string>& meshes,
                                   const MeshBounds& bbox, const std::string& tiles_dir);
GridResult build_grid_z15(const std::set<std::string>& meshes, const std::string& tiles_dir);
GridResult build_grid_z14(const std::set<std::string>& meshes,
                          const std::vector<TargetPeak>& peaks, const std::string& tiles_dir);
