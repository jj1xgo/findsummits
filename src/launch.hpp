// trace: LLD-analyze_terrain_launch
#pragma once
#include <set>
#include <string>
#include <vector>

struct Args {
    std::string config_path;              // --config の値（絶対パス。受け取ったまま）
    bool wide = false;                    // --mode wide なら真、normal なら偽
    std::string japan_mesh_list;          // --japan-mesh-list の値（絶対パス。受け取ったまま）
    int n = 0;                            // --n の値（4・5・6）。通常は 0
    std::string unresolved;               // --unresolved の値（絶対パス。受け取ったまま）。通常は空
    bool has_mesh = false;                // --mesh を受け取ったら真（通常だけ）
    std::string mesh_value;               // --mesh の値（受け取ったまま）。無ければ空
    std::set<std::string> mesh_codes;     // read_mesh_arg(mesh_value) の結果。無ければ空
};

Args parse_args(const std::vector<std::string>& args);   // args は argv[1] から後
