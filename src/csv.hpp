// trace: LLD-analyze_terrain_csv
#pragma once
#include <set>
#include <string>
#include <vector>
#include "convert.hpp"
#include "grid.hpp"
#include "scan.hpp"
#include "target.hpp"

struct PeakCsvRow {
    PeakColRow row;          // build_col_list の行（peak はグリッドの画素のまま）
    std::string lat_text;    // peak_lat（format_coord の文字列）
    std::string lon_text;    // peak_lon（同じ）
};

std::vector<PeakCsvRow> filter_peak_rows(const std::vector<PeakColRow>& rows,
                                         const GridRange& range,
                                         const std::string& analysis_id,
                                         long long prominence_primary_m,
                                         const std::vector<TargetPeak>& peaks);
bool is_in_analysis_meshes(const std::string& lat_text, const std::string& lon_text,
                           const std::set<std::string>& meshes);
std::string format_coord(double value);
void write_peak_csv(const std::vector<PeakCsvRow>& rows, const std::string& analysis_id,
                    const std::string& csv_dir);
std::set<Z15Pixel> read_back_peak_csv(const std::string& path,
                                      const std::vector<TargetPeak>& peaks, int n);
