// trace: UT-analyze_terrain_launch-016, UT-analyze_terrain_launch-017, UT-analyze_terrain_launch-020, UT-analyze_terrain_launch-021, UT-analyze_terrain_launch-022, UT-analyze_terrain_launch-023
// UT 6.1 の「段の進行のスタブ」。build/test_launch_main にだけリンクする
#include "stage.hpp"

#include "common.hpp"

#include <opencv2/core.hpp>

#include <unistd.h>

#include <csignal>
#include <cstdlib>
#include <set>
#include <stdexcept>
#include <string>

namespace {

void write_atexit_mark() {
    const ssize_t written = write(1, "stub: atexit\n", 13);
    static_cast<void>(written);
}

// 段の行を出した後の、STUB_STAGE の値ごとの終わり方
void finish_stage(const std::string& line) {
    log_info(line);
    const char* value = std::getenv("STUB_STAGE");
    const std::string mode = value != nullptr ? value : "";
    if (mode == "exit1") {
        std::atexit(write_atexit_mark);
        log_error("stub", "stub");
        throw ExitRequest(EXIT_ERROR);
    }
    if (mode == "runtime") {
        throw std::runtime_error("stub runtime");
    }
    if (mode == "sigterm") {
        std::raise(SIGTERM);
        check_signal();
    }
}

}  // namespace

void run_normal_mode(const std::string& japan_mesh_list, bool has_mesh,
                     const std::set<std::string>& mesh_codes, const Config& config) {
    std::string meshes;
    for (const std::string& code : mesh_codes) {
        meshes += meshes.empty() ? code : "," + code;
    }
    finish_stage("stub: run_normal_mode japan=" + japan_mesh_list + " has_mesh=" + (has_mesh ? "1" : "0") +
                 " meshes=" + meshes + " threads=" + std::to_string(cv::getNumThreads()) +
                 " data_dir=" + config.values.at("data_dir").text);
}

void run_wide_mode(const std::string& japan_mesh_list, int n,
                   const std::string& unresolved, const Config& config) {
    finish_stage("stub: run_wide_mode japan=" + japan_mesh_list + " n=" + std::to_string(n) +
                 " unresolved=" + unresolved + " threads=" + std::to_string(cv::getNumThreads()) +
                 " data_dir=" + config.values.at("data_dir").text);
}
