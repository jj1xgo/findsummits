// trace: LLD-analyze_terrain_grid
#include "grid.hpp"

#include "common.hpp"
#include "convert.hpp"

#include <opencv2/imgcodecs.hpp>

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <cstring>
#include <fcntl.h>
#include <stdexcept>
#include <string>
#include <unistd.h>
#include <utility>
#include <vector>

namespace {

constexpr int _tile_size = 256;
constexpr int _dem5_zoom = 15;
constexpr unsigned char _png_signature[8] = {0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A};

// 無いタイル・読めないタイルの画像は、全画素が NODATA の色
TileImage _no_data_tile(bool unreadable, const std::string& reason) {
    return {cv::Mat(_tile_size, _tile_size, CV_8UC3, cv::Scalar(0, 0, 128)), unreadable, reason};
}

TileImage _unreadable_tile(const std::string& reason) {
    return _no_data_tile(true, reason);
}

// open・read の失敗の理由（err は失敗した直後の errno）
TileImage _unreadable_errno(int err) {
    return _unreadable_tile("PNG として読めない（" + std::string(std::strerror(err)) + "）");
}

}  // namespace

AnalysisBox tile_range(const std::set<std::string>& meshes) {
    if (meshes.empty()) {
        throw std::invalid_argument("tile_range: meshes が空");
    }
    for (const std::string& mesh : meshes) {
        if (mesh.size() != 4 || mesh.find_first_not_of("0123456789") != std::string::npos) {
            throw std::invalid_argument("tile_range: mesh が 4 桁の数字でない: " + mesh);
        }
        const int aa = (mesh[0] - '0') * 10 + (mesh[1] - '0');
        const int bb = (mesh[2] - '0') * 10 + (mesh[3] - '0');
        if (aa < 1 || aa > 98 || bb < 1 || bb > 78) {
            throw std::invalid_argument("tile_range: mesh の上 2 桁が 01〜98 でないか、下 2 桁が 01〜78 でない: " +
                                        mesh);
        }
    }

    AnalysisBox box;
    box.bbox = mesh_to_latlon(*meshes.begin());
    for (const std::string& mesh : meshes) {
        const MeshBounds bounds = mesh_to_latlon(mesh);
        box.bbox.south = std::min(box.bbox.south, bounds.south);
        box.bbox.west = std::min(box.bbox.west, bounds.west);
        box.bbox.north = std::max(box.bbox.north, bounds.north);
        box.bbox.east = std::max(box.bbox.east, bounds.east);
    }

    // LLD 2.4 の「メッシュの取得範囲の決まり」の 1〜4
    const TileXY north_west = latlon_to_tile(box.bbox.north, box.bbox.west, _dem5_zoom);
    const TileXY south_east = latlon_to_tile(box.bbox.south, box.bbox.east, _dem5_zoom);
    // 東端がタイルの境目に重なれば、境目の東の列は範囲の外
    const double boundary =
        ((static_cast<double>(south_east.x) / std::ldexp(1.0, _dem5_zoom)) * 360.0) - 180.0;
    box.x_min = north_west.x;
    box.x_max = boundary == box.bbox.east ? south_east.x - 1 : south_east.x;
    box.y_min = north_west.y;
    box.y_max = south_east.y;
    return box;
}

TileImage read_tile(const std::string& path) {
    // O_NONBLOCK は、名前付きパイプが置かれていても書き手を待たないため
    const int fd = open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) {
        const int err = errno;
        if (err == ENOENT || err == ENOTDIR) {
            return _no_data_tile(false, {});
        }
        return _unreadable_errno(err);
    }
    unsigned char head[sizeof _png_signature] = {};
    std::size_t got = 0;
    while (got < sizeof head) {
        const ssize_t n = read(fd, head + got, sizeof head - got);
        if (n > 0) {
            got += static_cast<std::size_t>(n);
        } else if (n == 0) {
            break;
        } else if (errno != EINTR) {
            const int err = errno;
            close(fd);
            return _unreadable_errno(err);
        }
    }
    close(fd);
    if (got < sizeof head || std::memcmp(head, _png_signature, sizeof head) != 0) {
        return _unreadable_tile("PNG の署名でない");
    }

    cv::Mat image;
    try {
        image = cv::imread(path, cv::IMREAD_UNCHANGED);
    } catch (const cv::Exception&) {
        return _unreadable_tile("PNG として読めない");
    }
    if (image.empty()) {
        return _unreadable_tile("PNG として読めない");
    }
    if (image.type() != CV_8UC3) {
        return _unreadable_tile("8 ビット・3 チャンネルでない");
    }
    if (image.rows != _tile_size || image.cols != _tile_size) {
        return _unreadable_tile("256×256 画素でない");
    }
    return {std::move(image), false, {}};
}

cv::Vec3b select_dem_rgb(const cv::Vec3b& dem5a, const cv::Vec3b& dem5b,
                         const cv::Vec3b& dem5c, const cv::Vec3b& dem10b) {
    const cv::Vec3b no_data(0, 0, 128);
    if (dem5a != no_data) {
        return dem5a;
    }
    if (dem5b != no_data) {
        return dem5b;
    }
    if (dem5c != no_data) {
        return dem5c;
    }
    return dem10b;
}

DecodedElevation decode_signed_elevation(const cv::Vec3b& bgr) {
    const std::int32_t x = bgr[2] * 65536 + bgr[1] * 256 + bgr[0];
    if (x == 0x800000) {
        return {x, NODATA_ELEVATION};
    }
    // 整数を float に変えてから float の 100 で割る
    if (x > 0x800000) {
        return {x, static_cast<float>(x - 16777216) / 100.0f};
    }
    return {x, static_cast<float>(x) / 100.0f};
}

float clamp_to_sea_level(std::int32_t x, float elevation) {
    // NODATA かは値でなく x で決める
    if (x == 0x800000) {
        return NODATA_ELEVATION;
    }
    return elevation < 0.0f ? 0.0f : elevation;
}

std::string pixel_center_mesh(const Z15Pixel& pixel) {
    const LatLon c = z15_pixel_center_latlon(pixel);
    return latlon_to_mesh(c.lat, c.lon);
}
