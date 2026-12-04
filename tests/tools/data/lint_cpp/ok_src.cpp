// lint-cpp の見本（警告の旗を選ぶ・確かめるための、違反の無い C++）。
// LLD 6 章が決めた型と式をそのまま写す（cast で直して通さない。ADR-OPS-016）。
// make lint-cpp LINT_CPP_PATHS=<このファイル> で、手元と CI の GCC の両方で警告ゼロを確かめる。
#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <numbers>
#include <stdexcept>
#include <string>
#include <vector>

#include <unistd.h>

#include <opencv2/core.hpp>
#include <opencv2/imgcodecs.hpp>

struct ElevationGrid {
    int width = 0;
    int height = 0;
    std::vector<float> values;  // 画素 (px, py) は values[static_cast<std::int64_t>(py) * width + px]（LLD 6.4.2）
};

struct LatLon {
    double lat = 0.0;
    double lon = 0.0;
};

namespace {

constexpr std::int64_t NO_COL_PIXEL = -1;  // LLD 6.6.2

// LLD 6.6.3 の _scan_key
std::int64_t _scan_key(float v) {
    return std::llround(static_cast<double>(v) * 100.0);
}

// LLD 6.4.3 の画素の値（x = R × 65536 + G × 256 + B）
float _decode_rgb(const cv::Mat& tile, int r, int c) {
    const cv::Vec3b bgr = tile.at<cv::Vec3b>(r, c);
    const std::int32_t x = bgr[2] * 65536 + bgr[1] * 256 + bgr[0];
    if (x > 0x800000) {
        return static_cast<float>(x - 16777216) / 100.0f;
    }
    return static_cast<float>(x) / 100.0f;
}

// LLD 6.5.2 の _write_all
bool _write_all(int fd, const unsigned char* data, std::size_t size) {
    while (size > 0) {
        const ssize_t n = ::write(fd, data, size);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        data += n;
        size -= static_cast<std::size_t>(n);
    }
    return true;
}

}  // namespace

// LLD 6.4.3: グリッドを width × height 個の 0.0f で作る
ElevationGrid make_grid(int width, int height) {
    ElevationGrid grid;
    grid.width = width;
    grid.height = height;
    grid.values.assign(static_cast<std::int64_t>(width) * height, 0.0f);
    return grid;
}

// LLD 6.6.3 の make_scan_order（数え上げの並べ替え）
std::vector<std::int64_t> make_scan_order(const ElevationGrid& grid) {
    const int W = grid.width;
    const int H = grid.height;
    std::int64_t K = 0;
    for (int py = 0; py < H; ++py) {
        for (int px = 0; px < W; ++px) {
            const float v = grid.values[static_cast<std::int64_t>(py) * W + px];
            if (v > 0.0f) {
                K = std::max(K, _scan_key(v));
            }
        }
    }
    std::vector<std::int64_t> count(K + 1);
    std::vector<std::int64_t> order;
    for (int py = 0; py < H; ++py) {
        for (int px = 0; px < W; ++px) {
            const float v = grid.values[static_cast<std::int64_t>(py) * W + px];
            if (v > 0.0f) {
                count[_scan_key(v)] += 1;
                order.push_back(static_cast<std::int64_t>(py) * W + px);
            }
        }
    }
    return order;
}

// LLD 6.6.3 の build_col_list の座標
int col_margin_px(std::int64_t col_pixel, int W, int H) {
    if (col_pixel == NO_COL_PIXEL) {
        return 0;
    }
    const int px = static_cast<int>(col_pixel % W);
    const int py = static_cast<int>(col_pixel / W);
    return std::min({px, py, W - 1 - px, H - 1 - py});
}

// LLD 6.5.3 の縮小と色
std::uint8_t shade(double E, double vmax, int W, int i, int Wp) {
    const std::int64_t src = ((2 * static_cast<std::int64_t>(i) + 1) * W) / (2 * static_cast<std::int64_t>(Wp));
    const double vmin = (-0.25 * vmax) / 0.75;
    const double v = (E - vmin) / (vmax - vmin);
    int k = static_cast<int>(v * 256.0);
    if (k >= 256) {
        k = 255;
    }
    const double x = static_cast<double>(k + src % 2) / 256.0;
    return static_cast<std::uint8_t>(x * 255.0);
}

// LLD 6.5.3 の緯度と画素の間隔
double resolution(bool z14, int y_min, int H, double lat) {
    const double row = (z14 ? 128.0 : 256.0) * y_min - 1.0 + H / 2.0;
    return 2.0 * std::numbers::pi * 6378137.0 * std::cos(lat * std::numbers::pi / 180.0) / row;
}

// LLD 6.8 の訪問の印
void mark(std::vector<std::uint64_t>& marks, std::int64_t p) {
    marks[p / 64] |= std::uint64_t{1} << (p % 64);
}

// LLD 6.11 の行の数と時間
std::size_t total_rows(const std::vector<std::vector<LatLon>>& units, std::chrono::milliseconds& elapsed) {
    const auto start = std::chrono::steady_clock::now();
    std::size_t rows_total = 0;
    for (const auto& rows : units) {
        rows_total += rows.size();
    }
    elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - start);
    return rows_total;
}

// LLD 6.4.3 のタイルの読み込み
float read_tile(const std::string& path, int r, int c) {
    const cv::Mat tile = cv::imread(path, cv::IMREAD_COLOR);
    if (tile.empty()) {
        throw std::runtime_error(path + ": 読めない");
    }
    if (tile.at<float>(0, 0) < 0.0f) {
        return 0.0f;
    }
    return _decode_rgb(tile, r, c);
}

int main_like(int fd, const std::string& s) {
    return _write_all(fd, reinterpret_cast<const unsigned char*>(s.data()), s.size()) ? 0 : 1;
}
