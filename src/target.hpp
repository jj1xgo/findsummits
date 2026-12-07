// trace: LLD-analyze_terrain_target
#pragma once
#include <map>
#include <set>
#include <string>
#include <vector>
#include "convert.hpp"

struct SkippedMesh {
    std::string code;        // --mesh のコード
    bool excluded = false;   // 真なら北方領土除外メッシュ、偽なら日本全土1次メッシュコードリストに無い
};

struct TargetMeshes {
    std::vector<std::string> targets;       // 対象メッシュ（コードの昇順）
    std::vector<SkippedMesh> skipped;       // --mesh のうち飛ばしたもの（コードの昇順）
    std::vector<std::string> not_targeted;  // 日本全土1次メッシュコードリストにある北方領土除外メッシュ（コードの昇順）
};

struct UnresolvedPeak {
    std::string lat_text;   // peak_lat の文字列（読んだまま）
    std::string lon_text;   // peak_lon の文字列（読んだまま）
    double lat = 0.0;       // lat_text を数にした値
    double lon = 0.0;       // lon_text を数にした値
};

struct TargetPeak {
    UnresolvedPeak peak;
    Z15Pixel pixel;         // latlon_to_z15_pixel(peak.lat, peak.lon)
};

using PeakGroups = std::map<std::string, std::vector<TargetPeak>>;   // 鍵は対象メッシュのコード

TargetMeshes select_target_meshes(const std::set<std::string>& japan,
                                  const std::set<std::string>& excluded,
                                  bool has_mesh,
                                  const std::set<std::string>& mesh_codes);
std::vector<UnresolvedPeak> read_unresolved_peaks(const std::string& path, int n);
PeakGroups group_peaks_by_mesh(const std::vector<UnresolvedPeak>& peaks,
                               const std::set<std::string>& japan,
                               const std::set<std::string>& excluded);
