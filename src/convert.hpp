// trace: LLD-analyze_terrain_convert
#pragma once
#include <compare>
#include <string>

struct LatLon {
    double lat = 0.0;   // 緯度（度）
    double lon = 0.0;   // 経度（度）
};

struct MeshBounds {
    double south = 0.0; // 南端の緯度
    double west = 0.0;  // 西端の経度
    double north = 0.0; // 北端の緯度
    double east = 0.0;  // 東端の経度
};

struct TileXY {
    int x = 0;
    int y = 0;
    auto operator<=>(const TileXY&) const = default;
};

struct Z15Pixel {
    int gx = 0;   // 全球の Z15 の画素の列（西から東）
    int gy = 0;   // 全球の Z15 の画素の行（北から南）
    auto operator<=>(const Z15Pixel&) const = default;
};

MeshBounds mesh_to_latlon(const std::string& mesh);
std::string latlon_to_mesh(double lat, double lon);
TileXY latlon_to_tile(double lat, double lon, int z);
LatLon tile_to_latlon(double x, double y, int z);
Z15Pixel latlon_to_z15_pixel(double lat, double lon);
LatLon z15_pixel_center_latlon(const Z15Pixel& pixel);
