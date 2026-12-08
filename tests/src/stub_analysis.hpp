// trace: UT-analyze_terrain_stage-001, UT-analyze_terrain_stage-002, UT-analyze_terrain_stage-003, UT-analyze_terrain_stage-004, UT-analyze_terrain_stage-005, UT-analyze_terrain_stage-006, UT-analyze_terrain_stage-007, UT-analyze_terrain_stage-008, UT-analyze_terrain_stage-009, UT-analyze_terrain_stage-010, UT-analyze_terrain_stage-011, UT-analyze_terrain_stage-012, UT-analyze_terrain_stage-013, UT-analyze_terrain_stage-014, UT-analyze_terrain_stage-015, UT-analyze_terrain_stage-016, UT-analyze_terrain_stage-019, UT-analyze_terrain_stage-020, UT-analyze_terrain_stage-021
#pragma once
#include <cstddef>
#include <string>
#include <vector>
#include "target.hpp"

// UT 6.11 の前置きの「スタブ」の台本
struct StubScript {
    std::string fail;                  // <関数名>#<k>
    std::string runtime;               // <関数名>#<k>
    std::string signal;                // <関数名>#<k>
    std::size_t rows = 2;              // build_col_list が返す行の数
    std::vector<bool> cover;           // is_pattern_covered の k 回目が covered を返すか
    std::vector<std::vector<std::size_t>> confirm;  // read_back_peak_csv の k 回目に返す peaks の添字
    std::string normal_window_set;     // , でつないだメッシュコード
    std::string pattern_window_set;    // 同上
    bool trace = false;                // 真なら「受け渡しの印」
    std::vector<std::vector<TargetPeak>> groups;    // 印 t が照らす組
};

extern StubScript stub_script;

// 台本と呼び出しの回数と控えた値を初期の値に戻す
void stub_reset();
