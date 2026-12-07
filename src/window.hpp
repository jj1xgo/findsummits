// trace: LLD-analyze_terrain_window
#pragma once
#include <set>
#include <string>

struct PatternCover {
    bool covered = false;        // 真なら、解析対象メッシュの集合を含む .meshset があった
    std::string meshset_path;    // 含んでいた .meshset のパス（covered が偽なら空）
};

std::set<std::string> normal_window(const std::string& center,
                                    const std::set<std::string>& meshes);
std::set<std::string> pattern_window(const std::string& target, int n,
                                     const std::string& corner,
                                     const std::set<std::string>& existing);
std::set<std::string> read_meshset(const std::string& path, int n);
PatternCover is_pattern_covered(const std::string& csv_dir, const std::string& target,
                                const std::set<std::string>& window, int n);
void check_mesh_tiles(const std::set<std::string>& meshes, const std::string& tiles_dir,
                      bool check_dem10b);
