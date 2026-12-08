// trace: LLD-analyze_terrain_grid
#include "grid.hpp"

#include "common.hpp"
#include "convert.hpp"

#include <opencv2/imgcodecs.hpp>

#include <algorithm>
#include <cerrno>
#include <climits>
#include <cmath>
#include <cstring>
#include <fcntl.h>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>
#include <vector>

namespace {

constexpr int _tile_size = 256;
constexpr const char* _dem5_services[] = {"dem5a_png", "dem5b_png", "dem5c_png"};
constexpr const char* _dem10b_service = "dem_png";
constexpr int _dem5_zoom = 15;
constexpr int _dem10b_zoom = 14;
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

// ---- タイルのパスと引数の検査 ----

std::string _tile_path(const std::string& tiles_dir, const char* service, int z, int x, int y) {
    return tiles_dir + "/" + service + "/" + std::to_string(z) + "/" + std::to_string(x) + "/" + std::to_string(y) +
           ".png";
}

void _check_tiles_dir(const std::string& function, const std::string& tiles_dir) {
    if (tiles_dir.empty() || tiles_dir.back() == '/') {
        throw std::invalid_argument(function + ": tiles_dir が空か / で終わる: " + tiles_dir);
    }
}

// ---- TR1 ----

// 読めないタイルの位置（_tile_path の末尾の <サービス名>/<z>/<x>/<y>.png から読む）
struct TilePosition {
    bool dem10b = false;
    int x = 0;
    int y = 0;
};

TilePosition _tile_position(const std::string& path) {
    const std::size_t y_slash = path.rfind('/');
    const std::size_t x_slash = path.rfind('/', y_slash - 1);
    const std::size_t z_slash = path.rfind('/', x_slash - 1);
    const std::size_t service_slash = path.rfind('/', z_slash - 1);
    return {path.substr(service_slash + 1, z_slash - service_slash - 1) == _dem10b_service,
            std::stoi(path.substr(x_slash + 1, y_slash - x_slash - 1)), std::stoi(path.substr(y_slash + 1))};
}

// LLD 6.4.4 の {meshes}: bounding box に入るメッシュのうち、読めないタイルを取得範囲に含むもの
std::string _tr1_meshes(const std::set<std::string>& meshes, const std::vector<UnreadableTile>& unreadable) {
    std::vector<TilePosition> positions;
    for (const UnreadableTile& tile : unreadable) {
        positions.push_back(_tile_position(tile.path));
    }
    int aa_min = 99;
    int aa_max = 0;
    int bb_min = 99;
    int bb_max = 0;
    for (const std::string& mesh : meshes) {
        const int aa = std::stoi(mesh.substr(0, 2));
        const int bb = std::stoi(mesh.substr(2));
        aa_min = std::min(aa_min, aa);
        aa_max = std::max(aa_max, aa);
        bb_min = std::min(bb_min, bb);
        bb_max = std::max(bb_max, bb);
    }
    std::string listed;
    for (int aa = aa_min; aa <= aa_max; ++aa) {
        for (int bb = bb_min; bb <= bb_max; ++bb) {
            const std::string code{static_cast<char>('0' + aa / 10), static_cast<char>('0' + aa % 10),
                                   static_cast<char>('0' + bb / 10), static_cast<char>('0' + bb % 10)};
            const AnalysisBox box = tile_range({code});
            const bool covers = std::any_of(positions.begin(), positions.end(), [&](const TilePosition& tile) {
                const int scale = tile.dem10b ? 2 : 1;
                return tile.x >= box.x_min / scale && tile.x <= box.x_max / scale && tile.y >= box.y_min / scale &&
                       tile.y <= box.y_max / scale;
            });
            if (covers) {
                listed += (listed.empty() ? "" : "、") + code;
            }
        }
    }
    return listed;
}

[[noreturn]] void _stop_unreadable(const std::set<std::string>& meshes,
                                   const std::vector<UnreadableTile>& unreadable) {
    std::string entries;
    for (const UnreadableTile& tile : unreadable) {
        entries += (entries.empty() ? "" : "、") + tile.path + "（" + tile.reason + "）";
    }
    log_error("読めない標高タイルがある: " + entries,
              "挙げたファイルを消してから、それを取得範囲に含むメッシュ " + _tr1_meshes(meshes, unreadable) +
                  " のメッシュごとに venv/bin/python3 scripts/fetch_tiles.py --mesh <コード> を起動してタイルを取り直し、"
                  "解析を起動し直す（消さずに取り直すと、提供元のタイルが変わっていなければ取り直さない。"
                  "設定ファイルを指定して起動したときは、どちらにも同じ --config を付ける）");
    throw ExitRequest(EXIT_ERROR);
}

// ---- グリッド ----

// Z15 と Z14 の共通の走り方。範囲の位置ごとに標高を作って write_tile に渡し、全部の位置を終えた後に
// 読めないタイルがあれば TR1 で止まる
template <typename WriteTile>
void _fill_grid(const std::set<std::string>& meshes, const AnalysisBox& box, const std::string& tiles_dir,
                const WriteTile& write_tile) {
    std::vector<UnreadableTile> unreadable;
    std::set<std::string> listed;
    for (int y = box.y_min; y <= box.y_max; ++y) {
        for (int x = box.x_min; x <= box.x_max; ++x) {
            check_signal();
            const TileElevation elevation = build_tile_elevation({x, y}, meshes, box.bbox, tiles_dir);
            for (const UnreadableTile& tile : elevation.unreadable) {
                if (listed.insert(tile.path).second) {
                    unreadable.push_back(tile);
                }
            }
            write_tile(TileXY{x, y}, elevation.values);
        }
    }
    check_signal();
    if (!unreadable.empty()) {
        _stop_unreadable(meshes, unreadable);
    }
}

// Z14 の 1 画素: タイルの 2×2 から採った値と、その画素のタイルの中の列と行
struct Picked {
    float value = 0.0f;
    int col = 0;
    int row = 0;
};

// 北の行が先、同じ行は西が先の順に見て、大きいときだけ採る
Picked _reduce_block(const std::vector<float>& values, int i, int j) {
    Picked best{values[(2 * j) * _tile_size + 2 * i], 2 * i, 2 * j};
    for (int k = 1; k < 4; ++k) {
        const int col = 2 * i + k % 2;
        const int row = 2 * j + k / 2;
        const float value = values[row * _tile_size + col];
        if (value > best.value) {
            best = {value, col, row};
        }
    }
    return best;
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
    // 1. O_NONBLOCK は、名前付きパイプが置かれていても書き手を待たないため
    const int fd = open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) {
        const int err = errno;
        if (err == ENOENT || err == ENOTDIR) {
            return _no_data_tile(false, {});
        }
        return _unreadable_errno(err);
    }
    // 2. 種類を見る（LLD 2.3 の「入力ファイルの開き方」の 3 と同じ判定）
    struct stat info {};
    if (fstat(fd, &info) != 0) {
        const int err = errno;
        close(fd);
        return _unreadable_errno(err);
    }
    if (S_ISDIR(info.st_mode)) {
        close(fd);
        return _unreadable_errno(EISDIR);
    }
    if (!S_ISREG(info.st_mode)) {
        close(fd);
        return _unreadable_tile("PNG として読めない（通常のファイルでない）");
    }
    // 3. 先頭の 8 バイト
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
    // 4. 署名
    if (got < sizeof head || std::memcmp(head, _png_signature, sizeof head) != 0) {
        close(fd);
        return _unreadable_tile("PNG の署名でない");
    }
    // 5. 同じ記述子から終わりまで読む。cv::Mat の列の数は int なので、INT_MAX を超える前にやめる
    std::vector<unsigned char> data(head, head + sizeof head);
    std::vector<unsigned char> buffer(65536);
    while (true) {
        const ssize_t n = read(fd, buffer.data(), buffer.size());
        if (n > 0) {
            if (data.size() + static_cast<std::size_t>(n) > static_cast<std::size_t>(INT_MAX)) {
                close(fd);
                return _unreadable_tile("PNG として読めない");
            }
            data.insert(data.end(), buffer.begin(), buffer.begin() + n);
        } else if (n == 0) {
            break;
        } else if (errno != EINTR) {
            const int err = errno;
            close(fd);
            return _unreadable_errno(err);
        }
    }
    close(fd);

    // 6. 中身を画像にする（パスを開き直さない）
    cv::Mat image;
    try {
        const cv::Mat encoded(1, static_cast<int>(data.size()), CV_8UC1, data.data());
        image = cv::imdecode(encoded, cv::IMREAD_UNCHANGED);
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

TileElevation build_tile_elevation(const TileXY& tile, const std::set<std::string>& meshes,
                                   const MeshBounds& bbox, const std::string& tiles_dir) {
    _check_tiles_dir("build_tile_elevation", tiles_dir);
    if (meshes.empty()) {
        throw std::invalid_argument("build_tile_elevation: meshes が空");
    }

    TileElevation result;
    const auto read_bgr = [&](const char* service, int z, int x, int y) {
        const std::string path = _tile_path(tiles_dir, service, z, x, y);
        const TileImage image = read_tile(path);
        if (image.unreadable) {
            result.unreadable.push_back({path, image.reason});
        }
        return image.bgr;
    };
    const cv::Mat dem5a = read_bgr(_dem5_services[0], _dem5_zoom, tile.x, tile.y);
    const cv::Mat dem5b = read_bgr(_dem5_services[1], _dem5_zoom, tile.x, tile.y);
    const cv::Mat dem5c = read_bgr(_dem5_services[2], _dem5_zoom, tile.x, tile.y);
    const cv::Mat dem10b = read_bgr(_dem10b_service, _dem10b_zoom, tile.x / 2, tile.y / 2);

    // 画素の中心のメッシュは、上 2 桁が行だけ、下 2 桁が列だけで決まる。対角の 256 画素で行と列の番号を求める
    std::vector<std::string> upper;  // 現れる上 2 桁
    std::vector<std::string> lower;  // 現れる下 2 桁
    std::vector<std::size_t> row_upper(_tile_size);
    std::vector<std::size_t> col_lower(_tile_size);
    for (int k = 0; k < _tile_size; ++k) {
        const std::string code = pixel_center_mesh({_tile_size * tile.x + k, _tile_size * tile.y + k});
        if (code.empty()) {
            throw std::invalid_argument("build_tile_elevation: 画素の中心がメッシュの番号の範囲の外: " +
                                        std::to_string(tile.x) + "/" + std::to_string(tile.y));
        }
        if (upper.empty() || upper.back() != code.substr(0, 2)) {
            upper.push_back(code.substr(0, 2));
        }
        if (lower.empty() || lower.back() != code.substr(2)) {
            lower.push_back(code.substr(2));
        }
        row_upper[k] = upper.size() - 1;
        col_lower[k] = lower.size() - 1;
    }
    // bounding box の中で解析対象でないメッシュの画素は NODATA。コードの組ごとに 1 回だけ判定する
    std::vector<bool> blank;
    for (const std::string& aa : upper) {
        for (const std::string& bb : lower) {
            const std::string code = aa + bb;
            const MeshBounds bounds = mesh_to_latlon(code);
            const bool inside = bounds.south >= bbox.south && bounds.west >= bbox.west &&
                                bounds.north <= bbox.north && bounds.east <= bbox.east;
            blank.push_back(inside && !meshes.contains(code));
        }
    }

    result.values.assign(_tile_size * _tile_size, NODATA_ELEVATION);
    const int dem10b_col = (_tile_size / 2) * (tile.x % 2);
    const int dem10b_row = (_tile_size / 2) * (tile.y % 2);
    for (int j = 0; j < _tile_size; ++j) {
        for (int i = 0; i < _tile_size; ++i) {
            if (blank[row_upper[j] * lower.size() + col_lower[i]]) {
                continue;
            }
            const DecodedElevation decoded = decode_signed_elevation(
                select_dem_rgb(dem5a.at<cv::Vec3b>(j, i), dem5b.at<cv::Vec3b>(j, i), dem5c.at<cv::Vec3b>(j, i),
                               dem10b.at<cv::Vec3b>(dem10b_row + j / 2, dem10b_col + i / 2)));
            result.values[j * _tile_size + i] = clamp_to_sea_level(decoded.x, decoded.elevation);
        }
    }
    return result;
}

GridResult build_grid_z15(const std::set<std::string>& meshes, const std::string& tiles_dir) {
    _check_tiles_dir("build_grid_z15", tiles_dir);
    const AnalysisBox box = tile_range(meshes);

    GridResult result;
    ElevationGrid& grid = result.grid;
    grid.width = (box.x_max - box.x_min + 1) * _tile_size + 2;
    grid.height = (box.y_max - box.y_min + 1) * _tile_size + 2;
    grid.values.assign(static_cast<std::int64_t>(grid.width) * grid.height, 0.0f);
    _fill_grid(meshes, box, tiles_dir, [&](const TileXY& tile, const std::vector<float>& values) {
        const int px = _tile_size * (tile.x - box.x_min) + 1;
        const int py = _tile_size * (tile.y - box.y_min) + 1;
        for (int j = 0; j < _tile_size; ++j) {
            std::copy(values.begin() + j * _tile_size, values.begin() + (j + 1) * _tile_size,
                      grid.values.begin() + static_cast<std::int64_t>(py + j) * grid.width + px);
        }
    });
    result.range = {meshes, false, box, {}};
    return result;
}

GridResult build_grid_z14(const std::set<std::string>& meshes,
                          const std::vector<TargetPeak>& peaks, const std::string& tiles_dir) {
    _check_tiles_dir("build_grid_z14", tiles_dir);
    const AnalysisBox box = tile_range(meshes);
    for (const TargetPeak& peak : peaks) {
        const int gx = peak.pixel.gx;
        const int gy = peak.pixel.gy;
        if (gx < _tile_size * box.x_min || gx >= _tile_size * (box.x_max + 1) || gy < _tile_size * box.y_min ||
            gy >= _tile_size * (box.y_max + 1)) {
            throw std::invalid_argument("build_grid_z14: 対象ピークの画素が範囲の外: " + std::to_string(gx) + "/" +
                                        std::to_string(gy));
        }
    }

    constexpr int half = _tile_size / 2;
    GridResult result;
    ElevationGrid& grid = result.grid;
    grid.width = (box.x_max - box.x_min + 1) * half + 2;
    grid.height = (box.y_max - box.y_min + 1) * half + 2;
    grid.values.assign(static_cast<std::int64_t>(grid.width) * grid.height, 0.0f);
    std::map<GridXY, Z15Pixel> picks;
    _fill_grid(meshes, box, tiles_dir, [&](const TileXY& tile, const std::vector<float>& values) {
        const int px = half * (tile.x - box.x_min) + 1;
        const int py = half * (tile.y - box.y_min) + 1;
        for (int j = 0; j < half; ++j) {
            for (int i = 0; i < half; ++i) {
                grid.values[static_cast<std::int64_t>(py + j) * grid.width + px + i] =
                    _reduce_block(values, i, j).value;
            }
        }
        // 縮約で採った画素の座標は、対象ピークを含む 2×2 だけ控える
        for (const TargetPeak& peak : peaks) {
            if (peak.pixel.gx / _tile_size != tile.x || peak.pixel.gy / _tile_size != tile.y) {
                continue;
            }
            const int i = (peak.pixel.gx % _tile_size) / 2;
            const int j = (peak.pixel.gy % _tile_size) / 2;
            const Picked picked = _reduce_block(values, i, j);
            picks[{px + i, py + j}] = {_tile_size * tile.x + picked.col, _tile_size * tile.y + picked.row};
        }
    });
    result.range = {meshes, true, box, std::move(picks)};
    return result;
}
