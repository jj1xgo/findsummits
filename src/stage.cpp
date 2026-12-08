// trace: LLD-analyze_terrain_stage
#include "stage.hpp"

#include "common.hpp"
#include "csv.hpp"
#include "grid.hpp"
#include "image.hpp"
#include "record.hpp"
#include "scan.hpp"
#include "target.hpp"
#include "window.hpp"
#include "zone.hpp"

#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <set>
#include <string>
#include <sys/stat.h>
#include <utility>
#include <vector>

namespace {

// 広域のコーナーの並び（HLD 4.14.2 の順）
const std::vector<std::string> _corners = {"NW", "NE", "SW", "SE"};

// 北方領土除外メッシュリストの案内（LLD 6.11.4）
const std::string _excluded_guidance =
    "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、止まったコマンドを同じ引数で起動し直す。"
    "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
    "venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動して正常に終えてから、"
    "止まったコマンドを同じ引数で起動し直す（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す。"
    "設定ファイルを指定して起動したときは、どちらにも同じ --config を付ける）";

// 段の名前（SL1 の {stage}）
const char* const _stage_grid = "解析範囲標高グリッド";  // 広域だけ
const char* const _stage_terrain = "標高地形図";
const char* const _stage_scan = "ピーク候補とコル";
const char* const _stage_csv = "per-mesh CSV";
const char* const _stage_geojson = "per-mesh ピーク候補 GeoJSON";  // 通常だけ
const char* const _stage_meshset = ".meshset";

std::string _join(const std::string& a, const std::string& b) {
    return a.ends_with('/') ? a + b : a + "/" + b;
}

// 6.12.3 の _make_dirs と同じ決まり
bool _make_dirs(const std::string& path, int& err) {
    std::vector<std::size_t> ends;  // 空でない各段の終わりの位置
    std::size_t start = 0;
    while (start < path.size()) {
        const std::size_t end = std::min(path.find('/', start), path.size());
        if (end > start) {
            ends.push_back(end);
        }
        start = end + 1;
    }
    for (std::size_t i = 0; i < ends.size(); ++i) {
        const std::string step = path.substr(0, ends[i]);
        if (mkdir(step.c_str(), 0777) == 0) {
            continue;
        }
        const int failed = errno;
        if (failed == EEXIST) {
            // 途中の段がディレクトリでなければ、次の段の mkdir が本当の理由で失敗する
            struct stat st{};
            if (i + 1 < ends.size() || (stat(step.c_str(), &st) == 0 && S_ISDIR(st.st_mode))) {
                continue;
            }
        }
        err = failed;
        return false;
    }
    return true;
}

// 出力のディレクトリを作る。作れなければ SD1 で止まる。restart は 2 行目の起動し直しの案内
void _make_output_dir(const std::string& path, const std::string& restart) {
    int err = 0;
    if (!_make_dirs(path, err)) {
        log_error("出力のディレクトリを作れない: " + path + ": " + std::strerror(err),
                  path + " とその上のディレクトリの権限を確かめてから、" + restart);
        throw ExitRequest(EXIT_ERROR);
    }
}

// 段の始まり: シグナルの区切りの後に SL1
void _begin_stage(const char* stage, const std::string& analysis_id) {
    check_signal();
    log_info(std::string("段の始まり: ") + stage + "（" + analysis_id + "）");
}

// SL4・SL6 の件数の並び。has_targets が偽なら対象メッシュは未定
std::string _normal_counts(bool has_targets, std::size_t targets, std::size_t csv_meshes, std::size_t rows_total) {
    return "対象メッシュ " + (has_targets ? std::to_string(targets) : std::string("-")) +
           "、per-mesh CSV を書いたメッシュ " + std::to_string(csv_meshes) + "、ピークの行 " +
           std::to_string(rows_total);
}

}  // namespace

void run_normal_mode(const std::string& japan_mesh_list, bool has_mesh,
                     const std::set<std::string>& mesh_codes, const Config& config) {
    std::string where = "入力の読み込み";
    bool has_targets = false;
    std::size_t targets = 0;
    std::size_t csv_meshes = 0;
    std::size_t rows_total = 0;
    std::size_t done = 0;
    std::size_t last_pct = 0;
    try {
        const std::string data_dir = config.values.at("data_dir").text;
        const std::string tiles_dir = _join(data_dir, "tiles");
        const std::string csv_dir = _join(data_dir, "results/csv");
        const std::string images_dir = _join(data_dir, "images");

        const std::set<std::string> japan = read_mesh_list_file(japan_mesh_list, "");
        const std::set<std::string> excluded =
            read_mesh_list_file(_join(data_dir, "boundaries/nt_excluded_meshes.txt"), _excluded_guidance);
        const TargetMeshes t = select_target_meshes(japan, excluded, has_mesh, mesh_codes);
        for (const SkippedMesh& skipped : t.skipped) {
            if (skipped.excluded) {
                log_warning("--mesh のメッシュコードを飛ばした（北方領土除外メッシュ）: " + skipped.code,
                            "北方領土除外メッシュは解析しない（残りのメッシュは続けて解析する）");
            } else {
                log_warning("--mesh のメッシュコードを飛ばした（日本全土1次メッシュコードリストに無い）: " +
                                skipped.code,
                            "日本全土1次メッシュコードリスト " + japan_mesh_list +
                                " にあるコードを渡す（残りのメッシュは続けて解析する）");
            }
        }
        for (const std::string& code : t.not_targeted) {
            log_info("北方領土除外メッシュなので対象メッシュにしなかった: " + code);
        }
        targets = t.targets.size();
        has_targets = true;

        if (!t.targets.empty()) {
            where = "出力のディレクトリの用意";
            const std::string restart = "止まったコマンドを同じ引数で起動し直す";
            _make_output_dir(csv_dir, restart);
            _make_output_dir(images_dir, restart);

            const std::set<std::string> target_set(t.targets.begin(), t.targets.end());
            for (const std::string& code : t.targets) {
                const std::string id = "3-" + code;
                where = id + " の解析";
                check_signal();

                const std::set<std::string> window = normal_window(code, target_set);
                check_mesh_tiles(window, tiles_dir, true);
                const GridResult g = build_grid_z15(window, tiles_dir);

                _begin_stage(_stage_terrain, id);
                {
                    const TerrainImage image = render_terrain(g.grid, g.range, id);
                    write_terrain_png(image, id, images_dir);
                }

                _begin_stage(_stage_scan, id);
                std::vector<PeakColRow> col_rows;
                {
                    std::vector<Component> components;
                    {
                        const std::vector<std::int64_t> order = make_scan_order(g.grid);
                        components = scan_peaks_and_cols(g.grid, order);
                    }
                    components = apply_sea_level_rule(std::move(components));
                    col_rows = build_col_list(components, g.grid.width, g.grid.height, g.range);
                }

                _begin_stage(_stage_csv, id);
                const std::vector<PeakCsvRow> rows = filter_peak_rows(
                    col_rows, g.range, id, config.values.at("prominence_primary_m").integer, {});
                std::vector<PeakColRow>().swap(col_rows);
                write_peak_csv(rows, id, csv_dir);
                csv_meshes += 1;
                rows_total += rows.size();

                _begin_stage(_stage_geojson, id);
                std::vector<std::uint64_t> marks(
                    static_cast<std::size_t>((static_cast<std::int64_t>(g.grid.width) * g.grid.height + 63) / 64),
                    0);
                std::vector<RowZones> zones;
                for (const PeakCsvRow& row : rows) {
                    RowZones row_zones;
                    for (const ZoneKind kind : {ZoneKind::Activation, ZoneKind::Delete}) {
                        const ZoneFill f = fill_zone(row, kind, g.grid, g.range,
                                                     config.values.at("activation_zone_drop_m").integer,
                                                     config.values.at("delete_zone_max_drop_m").integer, marks);
                        const bool complete =
                            judge_area_complete(f.pixels, f.threshold, g.grid, g.range, japan, excluded);
                        std::vector<ZonePolygon> polygons = trace_outline(f.pixels, g.range);
                        if (kind == ZoneKind::Activation) {
                            row_zones.activation_zone = std::move(polygons);
                            row_zones.activation_complete = complete;
                        } else {
                            row_zones.delete_zone = std::move(polygons);
                            row_zones.delete_complete = complete;
                        }
                    }
                    zones.push_back(std::move(row_zones));
                }
                write_zone_geojson(rows, zones, id, csv_dir);

                _begin_stage(_stage_meshset, id);
                write_meshset(window, id, csv_dir);

                done += 1;
                const std::size_t pct = done * 100 / targets;
                if (pct > last_pct) {
                    log_info("途中経過: 通常解析のメッシュ（" + code + " まで） " + std::to_string(done) + "/" +
                             std::to_string(targets) + "（" + std::to_string(pct) + "%）");
                    last_pct = pct;
                }
            }
        }
    } catch (...) {
        log_info("結果の要約: 途中で止まった（" + where + "）。" +
                 _normal_counts(has_targets, targets, csv_meshes, rows_total));
        throw;
    }
    if (targets == 0) {
        log_info("結果の要約: 対象メッシュが 0 件なので解析しなかった。" + _normal_counts(true, 0, 0, 0));
    } else {
        log_info("結果の要約: 通常解析を終えた。" + _normal_counts(true, targets, csv_meshes, rows_total));
    }
}
