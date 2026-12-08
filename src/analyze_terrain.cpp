// trace: LLD-analyze_terrain_launch
#include <opencv2/core.hpp>

#include "common.hpp"
#include "launch.hpp"
#include "stage.hpp"

#include <system_error>

namespace {

// load_config に渡すキー（HLD 2.3.2 の表で CMP4 が入っている 6 キー）と、必須のキー
const std::vector<std::string> _load_keys = {"data_dir",
                                             "log_dir",
                                             "prominence_primary_m",
                                             "activation_zone_drop_m",
                                             "delete_zone_max_drop_m",
                                             "prominence_final_m"};
const std::vector<std::string> _load_required = {"data_dir"};

// プロミネンスの一次フィルタ閾値は最終フィルタ閾値より小さい（CX1）
void _check_cross(const Config& config) {
    const ConfigValue& primary = config.values.at("prominence_primary_m");
    const ConfigValue& final_value = config.values.at("prominence_final_m");
    if (primary.integer < final_value.integer) {
        return;
    }
    const auto source = [](const ConfigValue& v) { return std::string(v.from_file ? "ファイル" : "デフォルト"); };
    const std::string final_text = std::to_string(final_value.integer);
    log_error("プロミネンス一次フィルタ閾値が最終フィルタ閾値以上: [analysis] prominence_primary_m = " +
                  std::to_string(primary.integer) + "（" + source(primary) + "）、[merge] prominence_final_m = " +
                  final_text + "（" + source(final_value) + "）（" + config.path + "）",
              "[analysis] prominence_primary_m を [merge] prominence_final_m より小さくする（100 以上 " + final_text +
                  " 未満の整数）");
    throw ExitRequest(EXIT_USAGE);
}

}  // namespace

int main(int argc, char* argv[]) {
    const StartTime start = StartTime::now();
    cv::setNumThreads(1);
    std::vector<std::string> args;
    if (argc > 1) {
        args.assign(argv + 1, argv + argc);
    }

    // start_log の前の検査。誤りは標準エラー出力だけに出し、ログファイルを作らない
    Args a;
    Config config;
    try {
        a = parse_args(args);
        config = load_config(a.config_path, _load_keys, _load_required);
        _check_cross(config);
    } catch (const ExitRequest& e) {
        return e.code;
    } catch (const std::system_error&) {
        return EXIT_USAGE;  // 標準エラー出力に書けなかった
    }

    try {
        start_log(config.values.at("log_dir").text, config, "analyze_terrain", args, start);
        if (a.wide) {
            run_wide_mode(a.japan_mesh_list, a.n, a.unresolved, config);
        } else {
            run_normal_mode(a.japan_mesh_list, a.has_mesh, a.mesh_codes, config);
        }
    } catch (const ExitRequest& e) {
        return e.code;
    }
    return EXIT_OK;
}
