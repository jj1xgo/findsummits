// trace: LLD-analyze_terrain_image
#include "image.hpp"

#include "common.hpp"
#include "convert.hpp"
#include "image_gist_earth.hpp"

#include <opencv2/core.hpp>
#include <opencv2/imgcodecs.hpp>

#include <cerrno>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <numbers>
#include <stdexcept>
#include <string>
#include <unistd.h>
#include <vector>

namespace {

// 出力の長辺の上限（画素）
constexpr std::int64_t _max_side = 6000;

// 通常は 3-<4 桁>、広域は <4・5・6>-<4 桁>-<コーナー>（6.9.3 の write_meshset の 1 の 2 つ目と同じ）
bool _check_analysis_id(const std::string& analysis_id) {
    const char* const digits = "0123456789";
    if (analysis_id.size() == 6) {
        return analysis_id.compare(0, 2, "3-") == 0 && analysis_id.find_first_not_of(digits, 2) == std::string::npos;
    }
    if (analysis_id.size() != 9) {
        return false;
    }
    const char n = analysis_id[0];
    const std::string corner = analysis_id.substr(7);
    return (n == '4' || n == '5' || n == '6') && analysis_id[1] == '-' &&
           analysis_id.substr(2, 4).find_first_not_of(digits) == std::string::npos && analysis_id[6] == '-' &&
           (corner == "NW" || corner == "NE" || corner == "SW" || corner == "SE");
}

// 6.9.4 の {rerun}。analysis_id は形を確かめた後の値
std::string _rerun(const std::string& analysis_id) {
    if (analysis_id[0] == '3') {
        return "止まったコマンドを同じ引数で起動し直す（それより前のメッシュの出力は残っていて、起動し直すと書き直す）";
    }
    return "scripts/run_pipeline.sh --phase 3 --n " + analysis_id.substr(0, 1) +
           " を起動し直す（設定ファイルを指定して起動したときは、同じ --config を付ける）";
}

// 6.5.4 の {meshes}（昇順に 、 でつなぐ）
std::string _join_meshes(const GridRange& range) {
    std::string joined;
    for (const std::string& code : range.meshes) {
        if (!joined.empty()) {
            joined += "、";
        }
        joined += code;
    }
    return joined;
}

// 全部書くか、EINTR のほかの失敗まで繰り返す。失敗したら false を返し、errno を残す
bool _write_all(int fd, const unsigned char* data, std::size_t size) {
    std::size_t done = 0;
    while (done < size) {
        const ssize_t n = write(fd, data + done, size - done);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        done += static_cast<std::size_t>(n);
    }
    return true;
}

// IW1 を出して止まる。path は一時ファイルでなく本来の名前
[[noreturn]] void _stop_write(const std::string& path, const std::string& reason, const std::string& images_dir,
                              const std::string& analysis_id) {
    log_error("標高地形図を書けない: " + path + ": " + reason,
              images_dir + " の空きと権限を確かめてから、" + _rerun(analysis_id));
    throw ExitRequest(EXIT_ERROR);
}

}  // namespace

TerrainImage render_terrain(const ElevationGrid& grid, const GridRange& range,
                            const std::string& analysis_id) {
    // 1. 引数の確かめ
    if (grid.width < 1 || grid.height < 1) {
        throw std::invalid_argument("render_terrain: grid の幅か高さが 1 未満: " + std::to_string(grid.width) + "x" +
                                    std::to_string(grid.height));
    }
    const std::uint64_t count = grid.values.size();
    if (count != static_cast<std::uint64_t>(grid.width) * static_cast<std::uint64_t>(grid.height)) {
        throw std::invalid_argument("render_terrain: grid.values の個数が幅 × 高さと違う: " + std::to_string(count));
    }
    if (!_check_analysis_id(analysis_id)) {
        throw std::invalid_argument("render_terrain: analysis_id が解析識別子の形でない: " + analysis_id);
    }
    if (range.meshes.empty()) {
        throw std::invalid_argument("render_terrain: range.meshes が空");
    }
    // 3 の出力の大きさ（長辺は 6000 まで。短辺は四捨五入で 0.5 は切り上げ。長辺はこの式で 6000 になる）
    const std::int64_t w = grid.width;
    const std::int64_t h = grid.height;
    const std::int64_t longer = w > h ? w : h;
    std::int64_t out_w = w;
    std::int64_t out_h = h;
    if (longer > _max_side) {
        out_w = (2 * w * _max_side + longer) / (2 * longer);
        out_h = (2 * h * _max_side + longer) / (2 * longer);
    }
    if (out_w < 2 || out_h < 2) {
        throw std::invalid_argument("render_terrain: 縮小後の幅か高さが 2 未満: " + std::to_string(out_w) + "x" +
                                    std::to_string(out_h));
    }

    // 2. vmax（縮小の前のグリッド全体の最大標高）
    float highest = grid.values.front();
    for (const float value : grid.values) {
        if (value > highest) {
            highest = value;
        }
    }
    const double vmax = static_cast<double>(highest);
    if (vmax <= 0.0) {
        const std::string meshes = _join_meshes(range);
        log_error("解析範囲標高グリッドに陸地の画素が無い: " + analysis_id + "（解析対象メッシュ: " + meshes + "）",
                  meshes + " の窓のタイルの中身が、すべて海面か NODATA になっていないかを確かめてから、" +
                      _rerun(analysis_id));
        throw ExitRequest(EXIT_ERROR);
    }

    // 4. 縮小と標高 E（0 以下は 0.0。0.0 の画素を海の色で塗る）
    const std::size_t columns = static_cast<std::size_t>(out_w);
    const std::size_t rows = static_cast<std::size_t>(out_h);
    const std::size_t pixels = columns * rows;
    std::vector<double> elevation(pixels);
    for (std::int64_t j = 0; j < out_h; ++j) {
        const std::int64_t source_row = ((2 * j + 1) * h) / (2 * out_h);
        for (std::int64_t i = 0; i < out_w; ++i) {
            const std::int64_t source = source_row * w + ((2 * i + 1) * w) / (2 * out_w);
            const double value = static_cast<double>(grid.values[static_cast<std::size_t>(source)]);
            elevation[static_cast<std::size_t>(j * out_w + i)] = value <= 0.0 ? 0.0 : value;
        }
    }

    // 6. 緯度と画素の間隔
    const double row = (range.z14 ? 128.0 : 256.0) * range.box.y_min - 1.0 + grid.height / 2.0;
    const int z = range.z14 ? 22 : 23;
    const double phi = tile_to_latlon(0.0, row, z).lat;
    const double res = 2.0 * std::numbers::pi * 6378137.0 * std::cos(phi * (std::numbers::pi / 180.0)) /
                       std::ldexp(1.0, z);
    const double dx = res * (static_cast<double>(w) / static_cast<double>(out_w));
    const double dy = res * (static_cast<double>(h) / static_cast<double>(out_h));

    // 7. 明るさ（LightSource(azdeg=180, altdeg=77.7).hillshade、vert_exag=8）
    const double az = (90.0 - 180.0) * (std::numbers::pi / 180.0);
    const double alt = 77.7 * (std::numbers::pi / 180.0);
    const double d0 = std::cos(az) * std::cos(alt);
    const double d1 = std::sin(az) * std::cos(alt);
    const double d2 = std::sin(alt);
    const double step_y = -dy;  // 北から数える行を上にする
    const auto scaled = [&elevation](std::size_t at) { return 8.0 * elevation[at]; };
    std::vector<double> intensity(pixels);
    for (std::size_t j = 0; j < rows; ++j) {
        for (std::size_t i = 0; i < columns; ++i) {
            const std::size_t at = j * columns + i;
            double ex = 0.0;
            if (i == 0) {
                ex = (scaled(at + 1) - scaled(at)) / dx;
            } else if (i == columns - 1) {
                ex = (scaled(at) - scaled(at - 1)) / dx;
            } else {
                ex = (scaled(at + 1) - scaled(at - 1)) / (2.0 * dx);
            }
            double ey = 0.0;
            if (j == 0) {
                ey = (scaled(at + columns) - scaled(at)) / step_y;
            } else if (j == rows - 1) {
                ey = (scaled(at) - scaled(at - columns)) / step_y;
            } else {
                ey = (scaled(at + columns) - scaled(at - columns)) / (2.0 * step_y);
            }
            const double nx = -ex;
            const double ny = -ey;
            const double m = std::sqrt(nx * nx + ny * ny + 1.0);
            intensity[at] = nx / m * d0 + ny / m * d1 + (1.0 / m) * d2;
        }
    }
    double imin = intensity.front();
    double imax = intensity.front();
    for (const double value : intensity) {
        if (value < imin) {
            imin = value;
        }
        if (value > imax) {
            imax = value;
        }
    }
    const bool stretch = imax - imin > 1e-6;
    for (double& value : intensity) {
        if (stretch) {
            value = (value - imin) / (imax - imin);
        }
        if (value < 0.0) {
            value = 0.0;
        } else if (value > 1.0) {
            value = 1.0;
        }
    }

    // 5・8〜10. 色、合成、海の色、8 ビット
    TerrainImage image;
    image.width = static_cast<int>(out_w);
    image.height = static_cast<int>(out_h);
    image.rgb.resize(pixels * 3);
    const double vmin = (-0.25 * vmax) / 0.75;
    for (std::size_t at = 0; at < pixels; ++at) {
        if (elevation[at] == 0.0) {
            image.rgb[at * 3] = 0x12;
            image.rgb[at * 3 + 1] = 0x40;
            image.rgb[at * 3 + 2] = 0x7A;
            continue;
        }
        const double v = (elevation[at] - vmin) / (vmax - vmin);
        int k = static_cast<int>(v * 256.0);
        if (k >= 256) {
            k = 255;
        } else if (k < 0) {
            k = 0;
        }
        const double light = intensity[at];
        for (std::size_t channel = 0; channel < 3; ++channel) {
            const double c = GIST_EARTH_LUT[k][channel];
            const double x = c <= 0.5 ? 2.0 * light * c : 1.0 - 2.0 * (1.0 - light) * (1.0 - c);
            image.rgb[at * 3 + channel] = static_cast<std::uint8_t>(x * 255.0);
        }
    }
    return image;
}

void write_terrain_png(const TerrainImage& image, const std::string& analysis_id,
                       const std::string& images_dir) {
    // 1. 引数の確かめ
    if (images_dir.empty() || images_dir.back() == '/') {
        throw std::invalid_argument("write_terrain_png: images_dir が空か / で終わる: " + images_dir);
    }
    if (!_check_analysis_id(analysis_id)) {
        throw std::invalid_argument("write_terrain_png: analysis_id が解析識別子の形でない: " + analysis_id);
    }
    if (image.width < 1 || image.height < 1) {
        throw std::invalid_argument("write_terrain_png: image の幅か高さが 1 未満: " + std::to_string(image.width) +
                                    "x" + std::to_string(image.height));
    }
    const std::uint64_t count = image.rgb.size();
    if (count != static_cast<std::uint64_t>(image.width) * static_cast<std::uint64_t>(image.height) * 3) {
        throw std::invalid_argument("write_terrain_png: image.rgb の個数が幅 × 高さ × 3 と違う: " +
                                    std::to_string(count));
    }
    const std::string path = images_dir + "/" + analysis_id + "_terrain.png";
    const std::string tmp = path + ".tmp";

    // 2. 青・緑・赤の順の PNG のバイト列にする
    cv::Mat bgr(image.height, image.width, CV_8UC3);
    std::size_t at = 0;
    for (int j = 0; j < image.height; ++j) {
        std::uint8_t* const line = bgr.ptr<std::uint8_t>(j);
        for (std::size_t i = 0; i < static_cast<std::size_t>(image.width); ++i, at += 3) {
            line[i * 3] = image.rgb[at + 2];
            line[i * 3 + 1] = image.rgb[at + 1];
            line[i * 3 + 2] = image.rgb[at];
        }
    }
    std::vector<unsigned char> buf;
    bool encoded = false;
    try {
        encoded = cv::imencode(".png", bgr, buf);
    } catch (const cv::Exception&) {
        // encoded は偽のまま、下で IW1 を出す
    }
    if (!encoded) {
        _stop_write(path, "PNG のバイト列に変換できない", images_dir, analysis_id);
    }

    // 3・4. 一時ファイルに書いて置き換える。失敗したら一時ファイルを消してから止まる（err は失敗した呼び出しの errno）
    const auto discard = [&](int err) {
        unlink(tmp.c_str());
        _stop_write(path, std::strerror(err), images_dir, analysis_id);
    };
    const int fd = open(tmp.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (fd < 0) {
        discard(errno);
    }
    if (!_write_all(fd, buf.data(), buf.size()) || fsync(fd) != 0) {
        const int err = errno;
        close(fd);
        discard(err);
    }
    if (close(fd) != 0) {
        discard(errno);
    }
    if (std::rename(tmp.c_str(), path.c_str()) != 0) {
        discard(errno);
    }
}
