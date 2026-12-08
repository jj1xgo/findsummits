// trace: LLD-analyze_terrain_scan
#include "scan.hpp"

#include "common.hpp"
#include "convert.hpp"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace {

using Index = std::vector<float>::size_type;  // 配列の添字と大きさ

constexpr std::uint32_t _not_component = 0xFFFFFFFFu;  // 人工ボーダー・海面・NODATA
constexpr std::uint32_t _unprocessed = 0xFFFFFFFEu;    // まだ処理していない陸地

// キー（標高を 0.01m 単位の整数にしたもの）。掛け算は倍精度で行う
std::int64_t _scan_key(float v) {
    return std::llround(static_cast<double>(v) * 100.0);
}

// グリッドを確かめて陸地の画素の数を返す
std::int64_t _check_grid(const char* func, const ElevationGrid& grid) {
    const std::string name(func);
    const int width = grid.width;
    const int height = grid.height;
    if (width < 3 || height < 3) {
        throw std::invalid_argument(name + ": グリッドの幅か高さが 3 未満");
    }
    if (std::cmp_not_equal(grid.values.size(), static_cast<std::int64_t>(width) * height)) {
        throw std::invalid_argument(name + ": values の数が幅×高さと違う");
    }
    std::int64_t land = 0;
    for (int py = 0; py < height; ++py) {
        check_signal();
        for (int px = 0; px < width; ++px) {
            const float v = grid.values[static_cast<Index>(static_cast<std::int64_t>(py) * width + px)];
            if (px == 0 || px == width - 1 || py == 0 || py == height - 1) {
                if (!(v == 0.0f)) {
                    throw std::invalid_argument(name + ": 外周の画素が 0 でない: (" + std::to_string(px) + ", " +
                                                std::to_string(py) + ")");
                }
            } else if (v > 0.0f && static_cast<double>(v) * 100.0 < 8388607.5) {
                ++land;
            } else if (!(v == NODATA_ELEVATION || v == 0.0f)) {
                throw std::invalid_argument(name + ": 画素の値が NODATA でも 0 でも陸地の標高でもない: (" +
                                            std::to_string(px) + ", " + std::to_string(py) + ")");
            }
        }
    }
    return land;
}

// 経路の半減で根を返す
std::uint32_t _find(std::vector<Component>& c, std::uint32_t x) {
    while (c[x].parent != x) {
        c[x].parent = c[c[x].parent].parent;
        x = c[x].parent;
    }
    return x;
}

}  // namespace

std::vector<std::int64_t> make_scan_order(const ElevationGrid& grid) {
    const std::int64_t land = _check_grid("make_scan_order", grid);
    if (land == 0) {
        return {};
    }
    const int width = grid.width;
    const int height = grid.height;

    std::int64_t key_max = 0;
    for (int py = 0; py < height; ++py) {
        check_signal();
        for (int px = 0; px < width; ++px) {
            const float v = grid.values[static_cast<Index>(static_cast<std::int64_t>(py) * width + px)];
            if (v > 0.0f) {
                key_max = std::max(key_max, _scan_key(v));
            }
        }
    }
    std::vector<std::int64_t> count(static_cast<Index>(key_max + 1));
    for (int py = 0; py < height; ++py) {
        check_signal();
        for (int px = 0; px < width; ++px) {
            const float v = grid.values[static_cast<Index>(static_cast<std::int64_t>(py) * width + px)];
            if (v > 0.0f) {
                ++count[static_cast<Index>(_scan_key(v))];
            }
        }
    }

    // キーの大きい順に、数を置き場所の始まりに置き換える
    std::int64_t start = 0;
    for (std::int64_t step = 0; step <= key_max; ++step) {
        if (step % (1 << 20) == 0) {
            check_signal();
        }
        const auto key = static_cast<Index>(key_max - step);
        const std::int64_t n = count[key];
        count[key] = start;
        start += n;
    }

    std::vector<std::int64_t> order(static_cast<Index>(land));
    for (int py = 0; py < height; ++py) {
        check_signal();
        for (int px = 0; px < width; ++px) {
            const std::int64_t p = static_cast<std::int64_t>(py) * width + px;
            const float v = grid.values[static_cast<Index>(p)];
            if (v > 0.0f) {
                order[static_cast<Index>(count[static_cast<Index>(_scan_key(v))]++)] = p;
            }
        }
    }
    return order;
}

std::vector<Component> scan_peaks_and_cols(const ElevationGrid& grid, const std::vector<std::int64_t>& order) {
    const std::int64_t land = _check_grid("scan_peaks_and_cols", grid);
    const int width = grid.width;
    const int height = grid.height;
    const std::int64_t pixels = static_cast<std::int64_t>(width) * height;

    // 走査の順の確かめ
    std::int64_t previous_key = 0;
    std::int64_t previous_pixel = 0;
    for (Index k = 0; k < order.size(); ++k) {
        if (k % (1 << 20) == 0) {
            check_signal();
        }
        const std::int64_t p = order[k];
        if (p < 0 || p >= pixels) {
            throw std::invalid_argument("scan_peaks_and_cols: 走査の順の画素の番号が範囲の外: " + std::to_string(p));
        }
        const float v = grid.values[static_cast<Index>(p)];
        if (!(v > 0.0f)) {
            throw std::invalid_argument("scan_peaks_and_cols: 走査の順に陸地でない画素がある: " + std::to_string(p));
        }
        const std::int64_t key = _scan_key(v);
        if (k >= 1 && !(previous_key > key || (previous_key == key && previous_pixel < p))) {
            throw std::invalid_argument("scan_peaks_and_cols: 走査の順がキーの降順と番号の昇順でない: " +
                                        std::to_string(k));
        }
        previous_key = key;
        previous_pixel = p;
    }
    if (std::cmp_not_equal(order.size(), land)) {
        throw std::invalid_argument("scan_peaks_and_cols: 走査の順の数が陸地の画素の数と違う");
    }

    // 画素ごとの成分の番号
    std::vector<std::uint32_t> labels(static_cast<Index>(pixels), _not_component);
    for (int py = 0; py < height; ++py) {
        check_signal();
        for (int px = 0; px < width; ++px) {
            const auto p = static_cast<Index>(static_cast<std::int64_t>(py) * width + px);
            if (grid.values[p] > 0.0f) {
                labels[p] = _unprocessed;
            }
        }
    }

    std::vector<Component> components;
    const std::int64_t w = width;
    const std::int64_t neighbors[8] = {-w - 1, -w, -w + 1, -1, 1, w - 1, w, w + 1};
    for (Index k = 0; k < order.size(); ++k) {
        if (k % (1 << 20) == 0) {
            check_signal();
        }
        const std::int64_t p = order[k];
        const std::int64_t px = p % w;
        const std::int64_t py = p / w;
        const float v = grid.values[static_cast<Index>(p)];

        // 8 近傍の成分の根（重なりを除く）。陸地は外周に無いので、近傍はいつもグリッドの中
        std::uint32_t roots[8] = {};
        int root_count = 0;
        for (const std::int64_t offset : neighbors) {
            const std::uint32_t label = labels[static_cast<Index>(p + offset)];
            if (label < _unprocessed) {
                const std::uint32_t root = _find(components, label);
                if (std::find(roots, roots + root_count, root) == roots + root_count) {
                    roots[root_count++] = root;
                }
            }
        }

        std::uint32_t own = 0;
        if (root_count == 0) {
            own = static_cast<std::uint32_t>(components.size());
            Component c;
            c.peak_pixel = p;
            c.peak_elevation = v;
            c.parent = own;
            components.push_back(c);
        } else {
            // 合流: 最も高いピーク（同じなら番号の小さい方）の根が勝つ。根が 1 個ならその根
            own = roots[0];
            for (int i = 1; i < root_count; ++i) {
                const float elevation = components[roots[i]].peak_elevation;
                const float best = components[own].peak_elevation;
                if (elevation > best || (elevation == best && roots[i] < own)) {
                    own = roots[i];
                }
            }
            bool touched = components[own].border;
            for (int i = 0; i < root_count; ++i) {
                if (roots[i] == own) {
                    continue;
                }
                Component& lost = components[roots[i]];
                lost.key_col = KeyCol::Pixel;
                lost.col_pixel = p;
                lost.col_elevation = v;
                lost.key_col_resolved = !lost.border;
                lost.parent = own;
                touched = touched || lost.border;
            }
            components[own].border = touched;
        }
        labels[static_cast<Index>(p)] = own;

        // 外周から 2 番目の行か列（合流の後にだけ数える）
        if (px == 1 || px == width - 2 || py == 1 || py == height - 2) {
            components[own].border = true;
        }
    }
    return components;
}

std::vector<Component> apply_sea_level_rule(std::vector<Component> components) {
    for (Index i = 0; i < components.size(); ++i) {
        if (i % (1 << 20) == 0) {
            check_signal();
        }
        const Component& c = components[i];
        if (c.parent >= components.size()) {
            throw std::invalid_argument("apply_sea_level_rule: 成分の親が範囲の外: " + std::to_string(i));
        }
        if ((c.key_col == KeyCol::Undecided) != (c.parent == i)) {
            throw std::invalid_argument("apply_sea_level_rule: 未決の成分と根が一致しない: " + std::to_string(i));
        }
    }
    for (Index i = 0; i < components.size(); ++i) {
        if (i % (1 << 20) == 0) {
            check_signal();
        }
        Component& c = components[i];
        if (c.key_col != KeyCol::Undecided) {
            continue;
        }
        if (c.border) {
            c.key_col_resolved = false;
        } else {
            c.key_col = KeyCol::Sea;
            c.col_elevation = 0.0f;
            c.key_col_resolved = true;
        }
    }
    return components;
}

std::vector<PeakColRow> build_col_list(const std::vector<Component>& components, int width, int height,
                                       const GridRange& range) {
    const AnalysisBox& box = range.box;
    const std::int64_t tile = range.z14 ? 128 : 256;
    if (width != tile * (static_cast<std::int64_t>(box.x_max) - box.x_min + 1) + 2 ||
        height != tile * (static_cast<std::int64_t>(box.y_max) - box.y_min + 1) + 2) {
        throw std::invalid_argument("build_col_list: 幅か高さが解析対象メッシュ範囲情報と合わない: " +
                                    std::to_string(width) + "×" + std::to_string(height));
    }
    const std::int64_t w = width;
    const std::int64_t pixels = w * height;
    for (Index i = 0; i < components.size(); ++i) {
        if (i % (1 << 20) == 0) {
            check_signal();
        }
        const Component& c = components[i];
        if (c.peak_pixel < 0 || c.peak_pixel >= pixels) {
            throw std::invalid_argument("build_col_list: ピークの画素の番号が範囲の外: " + std::to_string(i));
        }
        if (c.key_col == KeyCol::Undecided && (c.key_col_resolved || !c.border)) {
            throw std::invalid_argument("build_col_list: 海面確定規則を当てていない成分がある: " + std::to_string(i));
        }
        if (c.key_col_resolved && c.key_col == KeyCol::Pixel && (c.col_pixel < 0 || c.col_pixel >= pixels)) {
            throw std::invalid_argument("build_col_list: Key コルの画素の番号が範囲の外: " + std::to_string(i));
        }
    }

    std::vector<PeakColRow> rows;
    rows.reserve(components.size());
    for (Index i = 0; i < components.size(); ++i) {
        if (i % (1 << 20) == 0) {
            check_signal();
        }
        const Component& c = components[i];
        PeakColRow row;
        row.peak = {static_cast<int>(c.peak_pixel % w), static_cast<int>(c.peak_pixel / w)};
        row.peak_elevation = c.peak_elevation;
        row.key_col_resolved = c.key_col_resolved;
        if (!c.key_col_resolved) {
            row.col_margin_px = 1;
        } else if (c.key_col == KeyCol::Sea) {
            row.prominence = c.peak_elevation;
            row.col_margin_px = -1;
        } else {
            const int px = static_cast<int>(c.col_pixel % w);
            const int py = static_cast<int>(c.col_pixel / w);
            row.col_elevation = c.col_elevation;
            row.prominence = c.peak_elevation - c.col_elevation;
            row.col_margin_px = std::min({px, py, width - 1 - px, height - 1 - py});
            // コルの座標はグリッドの画素の中心（Z14 の 1 画素は z=22 の 1 タイル）
            const LatLon col =
                range.z14 ? tile_to_latlon(static_cast<double>(128 * box.x_min + px - 1) + 0.5,
                                           static_cast<double>(128 * box.y_min + py - 1) + 0.5, 22)
                          : z15_pixel_center_latlon({256 * box.x_min + px - 1, 256 * box.y_min + py - 1});
            row.col_lat = col.lat;
            row.col_lon = col.lon;
        }
        rows.push_back(row);
    }
    return rows;
}
