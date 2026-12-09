// trace: LLD-analyze_terrain_zone
#pragma once
#include <cstdint>
#include <set>
#include <string>
#include <vector>
#include "csv.hpp"
#include "grid.hpp"

enum class ZoneKind : std::uint8_t {
    Activation,   // アクティベーションゾーン
    Delete,       // delete判定ゾーン
};

struct ZoneThreshold {
    std::int64_t key = 0;   // 比べるキー（0.01m 単位）
    bool exclusive = false; // 真なら k(e) > key、偽なら k(e) >= key
};

struct ZoneFill {
    std::vector<std::int64_t> pixels;   // 塗った画素の番号（py × W + px）。先頭はピークの画素
    ZoneThreshold threshold;
};

struct ZoneVertex {
    std::string lat_text;   // format_coord の文字列
    std::string lon_text;
};

struct ZonePolygon {
    std::vector<ZoneVertex> outer;              // 外周の環（反時計回り。始まりの頂点を終わりにもう一度置く）
    std::vector<std::vector<ZoneVertex>> holes; // 穴の環（時計回り。同じく閉じる）
};

struct RowZones {
    std::vector<ZonePolygon> delete_zone;       // 1 つなら Polygon、2 つ以上なら MultiPolygon
    bool delete_complete = false;               // delete判定ゾーンの area_complete
    std::vector<ZonePolygon> activation_zone;
    bool activation_complete = false;
};

ZoneFill fill_zone(const PeakCsvRow& row, ZoneKind kind, const ElevationGrid& grid,
                   const GridRange& range, long long activation_zone_drop_m,
                   long long delete_zone_max_drop_m, std::vector<std::uint64_t>& marks);
bool judge_area_complete(const std::vector<std::int64_t>& pixels, const ZoneThreshold& threshold,
                         const ElevationGrid& grid, const GridRange& range,
                         const std::set<std::string>& japan_meshes,
                         const std::set<std::string>& excluded_meshes);
std::vector<ZonePolygon> trace_outline(const std::vector<std::int64_t>& pixels,
                                       const GridRange& range);
void write_zone_geojson(const std::vector<PeakCsvRow>& rows, const std::vector<RowZones>& zones,
                        const std::string& analysis_id, const std::string& csv_dir);
