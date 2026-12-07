// trace: LLD-analyze_terrain_common
#pragma once
#include <chrono>
#include <map>
#include <set>
#include <string>
#include <vector>

constexpr int EXIT_OK = 0;
constexpr int EXIT_ERROR = 1;
constexpr int EXIT_USAGE = 2;

struct ExitRequest {
    int code;
    explicit ExitRequest(int exit_code);
};

struct ConfigValue {
    bool is_set;       // 偽は未設定（デフォルトの無いキーで書かれていないとき。CMP4 の 6 キーでは常に真）
    bool is_integer;   // 整数の種類のキーなら真
    long long integer; // 整数の値。is_integer が偽なら 0
    std::string text;  // パスの種類のキーの値。整数の種類なら空
    bool from_file;    // ファイルに書いてあれば真
};

struct Config {
    std::string path;                             // 設定ファイルの絶対パス（_abspath したもの）
    std::map<std::string, ConfigValue> values;    // load_config に渡したキーだけ
};

struct StartTime {
    std::chrono::system_clock::time_point wall;
    std::chrono::steady_clock::time_point mono;
    static StartTime now();   // 2 つの時計を続けて読む
};

Config load_config(const std::string& config_path,
                   const std::vector<std::string>& keys,
                   const std::vector<std::string>& required);
void start_log(const std::string& log_dir, const Config& config,
               const std::string& program, const std::vector<std::string>& args,
               const StartTime& start);
void log_info(const std::string& message);
void log_warning(const std::string& what, const std::string& action);
void log_error(const std::string& what, const std::string& action);
std::set<std::string> read_mesh_arg(const std::string& value);
std::set<std::string> read_mesh_list_file(const std::string& path, const std::string& guidance);
void check_signal();
