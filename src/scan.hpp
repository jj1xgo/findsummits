// trace: LLD-analyze_terrain_scan
#pragma once
#include <cstdint>
#include <vector>
#include "grid.hpp"

constexpr std::int64_t NO_COL_PIXEL = -1;

enum class KeyCol : std::uint8_t {
    Undecided,   // Key コルが決まっていない（根の成分）
    Pixel,       // グリッドの画素で決まった（合流で残さなかった成分）
    Sea,         // 海面確定規則で海面にした
};

struct Component {
    std::int64_t peak_pixel = 0;            // ピーク候補の画素の番号（py × W + px）
    std::int64_t col_pixel = NO_COL_PIXEL;  // key_col が Pixel のときの Key コルの画素の番号
    std::uint32_t parent = 0;               // Union-Find の親（根は自分の番号。根が代表の成分を兼ねる）
    float peak_elevation = 0.0f;
    float col_elevation = 0.0f;             // Pixel なら Key コルの画素の標高、Sea なら 0.0f
    KeyCol key_col = KeyCol::Undecided;
    bool border = false;                    // 人工ボーダーへの接触の印（根のものだけが今の成分の印）
    bool key_col_resolved = false;
};
static_assert(sizeof(Component) == 32);

struct PeakColRow {
    GridXY peak;                  // ピークのグリッドの画素
    float peak_elevation = 0.0f;
    double col_lat = 0.0;         // key_col_resolved が偽の行と海面確定の行は 0.0
    double col_lon = 0.0;
    float col_elevation = 0.0f;   // key_col_resolved が偽の行は未確定（0.0f を入れ、読まない）
    float prominence = 0.0f;      // 同上
    bool key_col_resolved = false;
    int col_margin_px = 0;
};

std::vector<std::int64_t> make_scan_order(const ElevationGrid& grid);
std::vector<Component> scan_peaks_and_cols(const ElevationGrid& grid,
                                           const std::vector<std::int64_t>& order);
std::vector<Component> apply_sea_level_rule(std::vector<Component> components);
std::vector<PeakColRow> build_col_list(const std::vector<Component>& components,
                                       int width, int height, const GridRange& range);
