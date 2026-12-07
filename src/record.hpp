// trace: LLD-analyze_terrain_record
#pragma once
#include <set>
#include <string>

void write_meshset(const std::set<std::string>& meshes, const std::string& analysis_id,
                   const std::string& csv_dir);
