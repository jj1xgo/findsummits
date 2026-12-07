// trace: LLD-analyze_terrain_image
#pragma once
#include <cstdint>
#include <string>
#include <vector>
#include "grid.hpp"

struct TerrainImage {
    int width = 0;                  // W'
    int height = 0;                 // H'
    std::vector<std::uint8_t> rgb;  // 画素 (i, j) の赤・緑・青は rgb[(static_cast<std::int64_t>(j) * width + i) * 3 + 0〜2]
};

TerrainImage render_terrain(const ElevationGrid& grid, const GridRange& range,
                            const std::string& analysis_id);
void write_terrain_png(const TerrainImage& image, const std::string& analysis_id,
                       const std::string& images_dir);
