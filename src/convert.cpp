// trace: LLD-analyze_terrain_convert
#include "convert.hpp"

#include <cmath>
#include <numbers>
#include <stdexcept>
#include <string>

MeshBounds mesh_to_latlon(const std::string& mesh) {
    bool valid = mesh.size() == 4;
    for (const char c : mesh) {
        valid = valid && c >= '0' && c <= '9';
    }
    if (!valid) {
        throw std::invalid_argument("mesh_to_latlon の引数が 4 桁の数字でない: " + mesh);
    }
    const int aa = (mesh[0] - '0') * 10 + (mesh[1] - '0');
    const int bb = (mesh[2] - '0') * 10 + (mesh[3] - '0');
    MeshBounds bounds;
    bounds.south = static_cast<double>(2 * aa) / 3.0;
    bounds.west = static_cast<double>(100 + bb);
    bounds.north = static_cast<double>(2 * (aa + 1)) / 3.0;
    bounds.east = static_cast<double>(101 + bb);
    return bounds;
}

std::string latlon_to_mesh(double lat, double lon) {
    const double a = std::floor((lat * 3.0) / 2.0);
    const double b = std::floor(lon) - 100.0;
    // int に変える前に比べる（NaN と無限大はここで外れる）
    if (!(a >= 0.0 && a <= 99.0 && b >= 0.0 && b <= 99.0)) {
        return {};
    }
    const int aa = static_cast<int>(a);
    const int bb = static_cast<int>(b);
    return {static_cast<char>('0' + aa / 10), static_cast<char>('0' + aa % 10),
            static_cast<char>('0' + bb / 10), static_cast<char>('0' + bb % 10)};
}

TileXY latlon_to_tile(double lat, double lon, int z) {
    const double n = std::ldexp(1.0, z);
    const double x = std::floor(((lon + 180.0) / 360.0) * n);
    const double r = (lat * std::numbers::pi) / 180.0;
    const double y = std::floor(((1.0 - std::log(std::tan(r) + 1.0 / std::cos(r)) / std::numbers::pi) / 2.0) * n);
    return {static_cast<int>(x), static_cast<int>(y)};
}

LatLon tile_to_latlon(double x, double y, int z) {
    const double n = std::ldexp(1.0, z);
    const double lon = ((x / n) * 360.0) - 180.0;
    const double lat = (std::atan(std::sinh(std::numbers::pi * (1.0 - (2.0 * y) / n))) * 180.0) / std::numbers::pi;
    return {lat, lon};
}

Z15Pixel latlon_to_z15_pixel(double lat, double lon) {
    const TileXY tile = latlon_to_tile(lat, lon, 23);
    return {tile.x, tile.y};
}

LatLon z15_pixel_center_latlon(const Z15Pixel& pixel) {
    return tile_to_latlon(static_cast<double>(pixel.gx) + 0.5, static_cast<double>(pixel.gy) + 0.5, 23);
}
