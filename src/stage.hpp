// trace: LLD-analyze_terrain_stage
#pragma once
#include <set>
#include <string>
#include "common.hpp"

void run_normal_mode(const std::string& japan_mesh_list, bool has_mesh,
                     const std::set<std::string>& mesh_codes, const Config& config);
void run_wide_mode(const std::string& japan_mesh_list, int n,
                   const std::string& unresolved, const Config& config);
