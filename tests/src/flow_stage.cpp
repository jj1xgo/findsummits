#include "common.hpp"
#include "stage.hpp"
#include "stub_analysis.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <regex>
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace {

using namespace std::string_literals;
namespace fs = std::filesystem;
using MeshSet = std::set<std::string>;
using Lines = std::vector<std::string>;

// ---- 一時のディレクトリとファイル ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "flow_stage_XXXXXX").string();
        if (mkdtemp(name.data()) == nullptr) {
            throw std::runtime_error("mkdtemp");
        }
        path = name;
    }
    TempDir(const TempDir&) = delete;
    TempDir& operator=(const TempDir&) = delete;
    ~TempDir() {
        std::error_code ec;
        fs::remove_all(path, ec);
    }
    std::string sub(const std::string& name) const { return path + "/" + name; }
};

void write_file(const std::string& path, const std::string& bytes) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    out.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
    out.close();
    if (!out) {
        throw std::runtime_error("write_file: " + path);
    }
}

std::string read_bytes(const std::string& path) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        throw std::runtime_error("read_bytes: " + path);
    }
    return std::string(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
}

// \n で終わる行に分ける。終わりの無い断片があれば失敗にする
Lines lines_of(const std::string& text) {
    Lines lines;
    std::size_t begin = 0;
    for (std::size_t end = text.find('\n'); end != std::string::npos; end = text.find('\n', begin)) {
        lines.push_back(text.substr(begin, end - begin));
        begin = end + 1;
    }
    EXPECT_EQ(text.substr(begin), "");
    return lines;
}

// ---- 設定とリスト（UT 6.11 の「同じプロセス」と「子のプロセス」の共通の置き方） ----

const Lines six_keys = {"data_dir", "log_dir", "prominence_primary_m",
                        "activation_zone_drop_m", "delete_zone_max_drop_m", "prominence_final_m"};

struct Fixture {
    TempDir tmp{};
    std::string japan = tmp.sub("japan.txt");
    std::string excluded = tmp.sub("data/boundaries/nt_excluded_meshes.txt");
    std::string tiles = tmp.sub("data/tiles");
    std::string csv = tmp.sub("data/results/csv");
    std::string images = tmp.sub("data/images");
    std::string log_dir = tmp.sub("logs");
    std::string config_path = tmp.sub("c.ini");

    Fixture() {
        fs::create_directories(tmp.sub("data/boundaries"));
        write_file(excluded, "6848\n");
        write_file(japan, "5235\n5236\n6848\n");
        write_ini(tmp.sub("data"), "");
    }
    void write_ini(const std::string& data_dir, const std::string& more) const {
        write_file(config_path, "[paths]\ndata_dir = " + data_dir + "\n" + more);
    }
    Config load() const { return load_config(config_path, six_keys, {"data_dir"}); }
};

// ---- 同じプロセス（UT 6.12 の準備） ----

// 記述子 1 か 2 を一時のファイルに付け替え、抜けるときに戻す
class Redirect {
public:
    Redirect(int fd, const std::string& path) : fd_(fd), saved_(dup(fd)) {
        const int file = open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
        if (saved_ < 0 || file < 0 || dup2(file, fd_) < 0) {
            throw std::runtime_error("Redirect");
        }
        close(file);
    }
    Redirect(const Redirect&) = delete;
    Redirect& operator=(const Redirect&) = delete;
    ~Redirect() {
        dup2(saved_, fd_);
        close(saved_);
    }

private:
    int fd_;
    int saved_;
};

struct Captured {
    int exits = 0;  // ExitRequest を捕まえた回数
    int code = -1;  // ExitRequest の code
    std::string out;
    std::string err;
};

Captured run_captured(const std::function<void()>& step) {
    const TempDir capture;
    Captured result;
    std::fflush(nullptr);
    {
        const Redirect out(1, capture.sub("stdout"));
        const Redirect err(2, capture.sub("stderr"));
        try {
            step();
        } catch (const ExitRequest& e) {
            ++result.exits;
            result.code = e.code;
        }
        std::fflush(nullptr);
    }
    result.out = read_bytes(capture.sub("stdout"));
    result.err = read_bytes(capture.sub("stderr"));
    return result;
}

Captured run_normal(const Fixture& setup, bool has_mesh, const MeshSet& codes) {
    const Config config = setup.load();
    return run_captured([&] { run_normal_mode(setup.japan, has_mesh, codes, config); });
}

void expect_returned(const Captured& got) { EXPECT_EQ(got.exits, 0); }

void expect_exit_error(const Captured& got) {
    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 1);
}

// ---- メッセージと行（LLD 2.1.4・6.2.4・6.11.4 の文面の写し） ----

std::string message(const std::string& head, const std::string& what, const std::string& action) {
    return head + ": " + what + "\n対処: " + action + "\n";
}

std::string tm1(const std::string& code, const std::string& list_path) {
    return message("WARNING", "--mesh のメッシュコードを飛ばした（日本全土1次メッシュコードリストに無い）: " + code,
                   "日本全土1次メッシュコードリスト " + list_path +
                       " にあるコードを渡す（残りのメッシュは続けて解析する）");
}

std::string tm2(const std::string& code) {
    return message("WARNING", "--mesh のメッシュコードを飛ばした（北方領土除外メッシュ）: " + code,
                   "北方領土除外メッシュは解析しない（残りのメッシュは続けて解析する）");
}

const std::string excluded_guidance =
    "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、止まったコマンドを同じ引数で起動し直す。"
    "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
    "venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動して正常に終えてから、"
    "止まったコマンドを同じ引数で起動し直す（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す。"
    "設定ファイルを指定して起動したときは、どちらにも同じ --config を付ける）";

std::string sd1(const std::string& path, const std::string& reason) {
    return message("ERROR", "出力のディレクトリを作れない: " + path + ": " + reason,
                   path + " とその上のディレクトリの権限を確かめてから、止まったコマンドを同じ引数で起動し直す");
}

const std::string stub_error = "ERROR: stub\n対処: stub\n";
const std::string tm3_6848 = "北方領土除外メッシュなので対象メッシュにしなかった: 6848";

std::string sl1(const std::string& stage, const std::string& id) {
    return "段の始まり: " + stage + "（" + id + "）";
}

std::string sl3(const std::string& code, int done, int total, int pct) {
    return "途中経過: 通常解析のメッシュ（" + code + " まで） " + std::to_string(done) + "/" +
           std::to_string(total) + "（" + std::to_string(pct) + "%）";
}

// targets が負なら未定（-）
std::string counts(int targets, int csv_meshes, int rows) {
    return "対象メッシュ " + (targets < 0 ? "-"s : std::to_string(targets)) + "、per-mesh CSV を書いたメッシュ " +
           std::to_string(csv_meshes) + "、ピークの行 " + std::to_string(rows);
}

std::string sl4(int targets, int csv_meshes, int rows) {
    return "結果の要約: 通常解析を終えた。" + counts(targets, csv_meshes, rows);
}

const std::string sl5 =
    "結果の要約: 対象メッシュが 0 件なので解析しなかった。対象メッシュ 0、per-mesh CSV を書いたメッシュ 0、ピークの行 0";

std::string sl6(const std::string& where, int targets, int csv_meshes, int rows) {
    return "結果の要約: 途中で止まった（" + where + "）。" + counts(targets, csv_meshes, rows);
}

// UT 6.11 の「期待の書き方」の「1 メッシュの並び」
struct MeshRun {
    std::string code;
    std::string w;       // normal_window の第 2 引数
    std::string window;  // normal_window が返す集合
    int rows = 2;
};

Lines mesh_lines(const Fixture& setup, const MeshRun& run) {
    const std::string id = "3-" + run.code;
    const std::string rows = std::to_string(run.rows);
    Lines lines = {
        "stub: normal_window " + run.code + " " + run.w,
        "stub: check_mesh_tiles " + run.window + " " + setup.tiles + " 1",
        "stub: build_grid_z15 " + run.window + " " + setup.tiles,
        sl1("標高地形図", id),
        "stub: render_terrain 4x3 " + id,
        "stub: write_terrain_png " + id + " " + setup.images,
        sl1("ピーク候補とコル", id),
        "stub: make_scan_order 4x3",
        "stub: scan_peaks_and_cols 1",
        "stub: apply_sea_level_rule 1",
        "stub: build_col_list 1 4 3",
        sl1("per-mesh CSV", id),
        "stub: filter_peak_rows " + rows + " " + id + " 130 0",
        "stub: write_peak_csv " + rows + " " + id + " " + setup.csv,
        sl1("per-mesh ピーク候補 GeoJSON", id),
    };
    for (int i = 0; i < run.rows; ++i) {
        for (const char* kind : {"A", "D"}) {
            lines.push_back("stub: fill_zone "s + kind + " r" + std::to_string(i) + " 25 250 1");
            lines.push_back("stub: judge_area_complete 1 5235,5236,6848 6848");
            lines.push_back("stub: trace_outline 1");
        }
    }
    lines.push_back("stub: write_zone_geojson " + rows + " " + rows + " " + (run.rows == 0 ? "-" : "A0D1,A0D1") +
                    " " + id + " " + setup.csv);
    lines.push_back(sl1(".meshset", id));
    lines.push_back("stub: write_meshset " + run.window + " " + id + " " + setup.csv);
    return lines;
}

void append(Lines& to, const Lines& more) { to.insert(to.end(), more.begin(), more.end()); }

// UT 001 の (a) の形の標準出力の全体
Lines one_mesh_output(const Fixture& setup, const MeshRun& run) {
    Lines lines = {tm3_6848};
    append(lines, mesh_lines(setup, run));
    lines.push_back(sl3("5235", 1, 1, 100));
    lines.push_back(sl4(1, 1, run.rows));
    return lines;
}

bool has_stub_line(const Lines& lines) {
    return std::any_of(lines.begin(), lines.end(), [](const std::string& line) { return line.starts_with("stub:"); });
}

bool contains(const Lines& lines, const std::string& line) {
    return std::find(lines.begin(), lines.end(), line) != lines.end();
}

// ---- 広域（UT 6.11 の 11 の準備と、LLD 6.2.4・6.3.4・6.11.4 の文面の写し） ----

// 11 の準備（stub_reset の後に呼ぶ）
void prepare_wide(const Fixture& setup, const std::string& peaks = "35.1,135.1\n") {
    stub_script.rows = 1;
    write_file(setup.japan, "5235\n5236\n");
    write_file(setup.excluded, "");
    write_file(setup.tmp.sub("u.csv"), "peak_lat,peak_lon\n" + peaks);
}

Captured run_wide(const Fixture& setup) {
    const Config config = setup.load();
    return run_captured([&] { run_wide_mode(setup.japan, 4, setup.tmp.sub("u.csv"), config); });
}

// pattern_window と is_pattern_covered の 2 行（1 パターンの並びの 1・2）
Lines cover_lines(const Fixture& setup, const std::string& target, const std::string& corner,
                  const std::string& window) {
    return {"stub: pattern_window " + target + " 4 " + corner + " 5235,5236",
            "stub: is_pattern_covered " + setup.csv + " " + target + " " + window + " 4"};
}

// UT 6.11 の「期待の書き方」の「1 パターンの並び」。k は組の対象ピークの数
Lines pattern_lines(const Fixture& setup, const std::string& target, const std::string& corner, int k,
                    const std::string& window) {
    const std::string id = "4-" + target + "-" + corner;
    const std::string peaks = std::to_string(k);
    Lines lines = cover_lines(setup, target, corner, window);
    append(lines, {
        "stub: check_mesh_tiles " + window + " " + setup.tiles + " 1",
        sl1("解析範囲標高グリッド", id),
        "stub: build_grid_z14 " + window + " " + peaks + " " + setup.tiles,
        sl1("標高地形図", id),
        "stub: render_terrain 4x3 " + id,
        "stub: write_terrain_png " + id + " " + setup.images,
        sl1("ピーク候補とコル", id),
        "stub: make_scan_order 4x3",
        "stub: scan_peaks_and_cols 1",
        "stub: apply_sea_level_rule 1",
        "stub: build_col_list 1 4 3",
        sl1("per-mesh CSV", id),
        "stub: filter_peak_rows 1 " + id + " 130 " + peaks,
        "stub: write_peak_csv 1 " + id + " " + setup.csv,
        sl1(".meshset", id),
        "stub: write_meshset " + window + " " + id + " " + setup.csv,
        "stub: read_back_peak_csv " + setup.csv + "/" + id + ".csv " + peaks + " 4",
    });
    return lines;
}

// 対象メッシュの始まりの 2 行（3×3 の窓と検査）
Lines target_lines(const Fixture& setup, const std::string& target, const std::string& window) {
    return {"stub: normal_window " + target + " 5235,5236",
            "stub: check_mesh_tiles " + window + " " + setup.tiles + " 0"};
}

const Lines corners = {"NW", "NE", "SW", "SE"};

std::string wide_sl3(const std::string& code, int done, int total, int pct) {
    return "途中経過: 広域解析のメッシュ（" + code + " まで） " + std::to_string(done) + "/" +
           std::to_string(total) + "（" + std::to_string(pct) + "%）";
}

std::string sl2(int k, const std::string& target, const std::string& corner) {
    return "残りのパターンを行わない（組の対象ピーク " + std::to_string(k) + " 件がすべて確定した）: " + target +
           "（最後に解析したパターン 4-" + target + "-" + corner + "）";
}

// meshes が負なら未定（-）
std::string wide_counts(int peaks, int meshes, int analyzed, int skipped, int rows) {
    return "対象ピーク " + std::to_string(peaks) + "、対象メッシュ " + (meshes < 0 ? "-"s : std::to_string(meshes)) +
           "、解析したパターン " + std::to_string(analyzed) + "、省略したパターン " + std::to_string(skipped) +
           "、ピークの行 " + std::to_string(rows);
}

std::string sl7(int peaks, int meshes, int analyzed, int skipped, int rows) {
    return "結果の要約: 広域解析（N=4）を終えた。" + wide_counts(peaks, meshes, analyzed, skipped, rows);
}

const std::string sl8 =
    "結果の要約: 対象ピークが 0 件なので解析しなかった（N=4）。"
    "対象ピーク 0、対象メッシュ 0、解析したパターン 0、省略したパターン 0、ピークの行 0";

std::string sl9(const std::string& where, int peaks, int meshes, int analyzed, int skipped, int rows) {
    return "結果の要約: 途中で止まった（" + where + "）。" + wide_counts(peaks, meshes, analyzed, skipped, rows);
}

// ---- 子のプロセス（UT 6.11 の準備。形は UT 6.12、待ちは UT 1.2） ----

struct ChildResult {
    pid_t pid = -1;
    std::string failure;  // 起動・待ち・回収の失敗（空なら無し）
    int status = 0;       // waitpid の終了状態
    std::string out;
    std::string err;
};

constexpr auto child_limit = std::chrono::seconds(60);
constexpr auto reap_limit = std::chrono::seconds(5);

bool reap_until(pid_t pid, int& status, std::chrono::steady_clock::time_point deadline) {
    while (true) {
        const pid_t got = waitpid(pid, &status, WNOHANG);
        if (got == pid) {
            return true;
        }
        if (got < 0 && errno != EINTR) {
            return false;
        }
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        usleep(10000);
    }
}

[[noreturn]] void child_main(const std::string& config_path, const std::function<void(const Config&)>& step,
                             const std::array<int, 2>& out_pipe, const std::array<int, 2>& err_pipe) {
    setpgid(0, 0);
    if (dup2(out_pipe[1], 1) < 0 || dup2(err_pipe[1], 2) < 0) {
        std::_Exit(125);
    }
    for (const int fd : {out_pipe[0], out_pipe[1], err_pipe[0], err_pipe[1]}) {
        close(fd);
    }
    Config config;
    StartTime start;
    // 準備の失敗は外へ出さない（子の中の GoogleTest が捕まえて、残りのテストを走らせないように）
    try {
        start = StartTime::now();
        config = load_config(config_path, six_keys, {"data_dir"});
    } catch (...) {
        std::_Exit(124);
    }
    try {
        start_log(config.values.at("log_dir").text, config, "flow_stage", {}, start);
        step(config);
    } catch (const ExitRequest& e) {
        std::exit(e.code);
    } catch (...) {
        std::terminate();
    }
    std::exit(EXIT_OK);
}

ChildResult run_child(const std::string& config_path, const std::function<void(const Config&)>& step) {
    ChildResult result;
    std::array<int, 2> out_pipe{};
    std::array<int, 2> err_pipe{};
    if (pipe(out_pipe.data()) != 0) {
        result.failure = "pipe";
        return result;
    }
    if (pipe(err_pipe.data()) != 0) {
        close(out_pipe[0]);
        close(out_pipe[1]);
        result.failure = "pipe";
        return result;
    }
    std::fflush(nullptr);
    const auto deadline = std::chrono::steady_clock::now() + child_limit;
    const pid_t pid = fork();
    if (pid == 0) {
        child_main(config_path, step, out_pipe, err_pipe);
    }
    close(out_pipe[1]);
    close(err_pipe[1]);
    // pid が正でなければ kill を呼ばない（0 や -1 は自分のグループや全プロセスを指す）
    if (pid <= 0) {
        close(out_pipe[0]);
        close(err_pipe[0]);
        result.failure = "fork";
        return result;
    }
    setpgid(pid, pid);
    result.pid = pid;

    std::array<pollfd, 2> fds{{{out_pipe[0], POLLIN, 0}, {err_pipe[0], POLLIN, 0}}};
    const std::array<std::string*, 2> sinks{&result.out, &result.err};
    int open_pipes = 2;
    bool timed_out = false;
    while (open_pipes > 0) {
        const auto rest = std::chrono::duration_cast<std::chrono::milliseconds>(
            deadline - std::chrono::steady_clock::now());
        if (rest.count() <= 0) {
            timed_out = true;
            break;
        }
        if (poll(fds.data(), fds.size(), static_cast<int>(rest.count())) < 0) {
            if (errno == EINTR) {
                continue;
            }
            result.failure = "poll";
            break;
        }
        for (std::size_t i = 0; i < fds.size(); ++i) {
            if (fds[i].fd < 0 || fds[i].revents == 0) {
                continue;
            }
            std::array<char, 4096> buffer{};
            const ssize_t n = read(fds[i].fd, buffer.data(), buffer.size());
            if (n > 0) {
                sinks[i]->append(buffer.data(), static_cast<std::size_t>(n));
            } else if (n == 0 || errno != EINTR) {
                close(fds[i].fd);
                fds[i].fd = -1;
                --open_pipes;
            }
        }
    }
    for (const pollfd& p : fds) {
        if (p.fd >= 0) {
            close(p.fd);
        }
    }
    if (result.failure.empty() && !timed_out && reap_until(pid, result.status, deadline)) {
        return result;
    }
    if (result.failure.empty()) {
        result.failure = "待ちの上限を超えた";
    }
    if (kill(-pid, SIGKILL) != 0 && errno != ESRCH) {
        result.failure += "。グループへの SIGKILL の失敗: "s + std::strerror(errno);
        kill(pid, SIGKILL);
    }
    if (!reap_until(pid, result.status, std::chrono::steady_clock::now() + reap_limit)) {
        result.failure += "。回収できない: pid " + std::to_string(pid);
    }
    return result;
}

const std::string time_pattern = R"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})";

// <log_dir> の下の flow_stage_*_<子の PID>.log の行から、先頭の時刻と空白 1 つを照らして除く
Lines child_log_lines(const std::string& log_dir, pid_t pid) {
    const std::regex name(R"(flow_stage_\d{8}T\d{6}_)" + std::to_string(pid) + R"(\.log)");
    Lines found;
    for (const auto& entry : fs::directory_iterator(log_dir)) {
        if (std::regex_match(entry.path().filename().string(), name)) {
            found.push_back(entry.path().string());
        }
    }
    EXPECT_EQ(found.size(), 1u);
    if (found.size() != 1) {
        return {};
    }
    const std::regex head(time_pattern + " ");
    Lines lines;
    for (const std::string& line : lines_of(read_bytes(found.front()))) {
        std::smatch match;
        if (std::regex_search(line, match, head, std::regex_constants::match_continuous)) {
            lines.push_back(match.suffix().str());
        } else {
            ADD_FAILURE() << "時刻の無い行: " << line;
        }
    }
    return lines;
}

// 子の終了コードが 143 で、ログファイルの最後の 2 行が summary と、SIGTERM を受けて止まった形の L3
void expect_signal_stop(const Fixture& setup, const ChildResult& got, const std::string& summary) {
    ASSERT_EQ(got.failure, "") << got.err;
    ASSERT_TRUE(WIFEXITED(got.status)) << "終了状態 " << got.status << "\n" << got.err;
    EXPECT_EQ(WEXITSTATUS(got.status), 143) << got.err;
    const Lines log = child_log_lines(setup.log_dir, got.pid);
    ASSERT_GE(log.size(), 2u);
    EXPECT_EQ(log[log.size() - 2], summary);
    const std::regex l3("終了: 終了コード 143（SIGTERM を受けて止まった）、終了時刻 " + time_pattern +
                        R"(、所要時間 \d+\.\d{3} 秒)");
    EXPECT_TRUE(std::regex_match(log.back(), l3)) << log.back();
}

// 子のプロセスの設定（log_dir を足す）で、run_wide_mode を 11 と同じに呼ぶ
ChildResult run_wide_child(const Fixture& setup) {
    setup.write_ini(setup.tmp.sub("data"), "log_dir = " + setup.log_dir + "\n");
    return run_child(setup.config_path, [&](const Config& config) {
        run_wide_mode(setup.japan, 4, setup.tmp.sub("u.csv"), config);
    });
}

}  // namespace

TEST(AnalyzeTerrainStageFlow, Ut001) {  // trace: UT-analyze_terrain_stage-001
    struct Input {
        std::string mark;
        std::size_t rows;
        std::string window_set;
        std::string window;
    };
    const std::vector<Input> inputs = {
        {"(a)", 2, "", "5235"}, {"(b)", 0, "", "5235"}, {"(c)", 2, "5235,5236", "5235,5236"}};
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        stub_reset();
        stub_script.rows = input.rows;
        stub_script.normal_window_set = input.window_set;
        const Fixture setup;
        const Captured got = run_normal(setup, true, {"5235"});
        expect_returned(got);
        const MeshRun run{"5235", "5235", input.window, static_cast<int>(input.rows)};
        EXPECT_EQ(lines_of(got.out), one_mesh_output(setup, run));
        EXPECT_EQ(got.err, "");
        EXPECT_TRUE(fs::is_directory(setup.csv));
        EXPECT_TRUE(fs::is_directory(setup.images));
    }
}

TEST(AnalyzeTerrainStageFlow, Ut002) {  // trace: UT-analyze_terrain_stage-002
    stub_reset();
    const Fixture setup;
    const Captured got = run_normal(setup, true, {"5235", "6848", "9999"});
    EXPECT_EQ(got.err, tm2("6848") + tm1("9999", setup.japan));
    const Lines out = lines_of(got.out);
    EXPECT_EQ(out, one_mesh_output(setup, {"5235", "5235", "5235"}));
    ASSERT_FALSE(out.empty());
    EXPECT_EQ(out.front(), tm3_6848);
}

TEST(AnalyzeTerrainStageFlow, Ut003) {  // trace: UT-analyze_terrain_stage-003
    stub_reset();
    const Fixture setup;
    const Captured got = run_normal(setup, true, {"9999"});
    expect_returned(got);
    EXPECT_EQ(got.err, tm1("9999", setup.japan));
    EXPECT_EQ(lines_of(got.out), (Lines{tm3_6848, sl5}));
    EXPECT_FALSE(fs::exists(setup.tmp.sub("data/results")));
    EXPECT_FALSE(fs::exists(setup.images));
}

TEST(AnalyzeTerrainStageFlow, Ut004) {  // trace: UT-analyze_terrain_stage-004
    {
        SCOPED_TRACE("(a)");
        stub_reset();
        const Fixture setup;
        const Captured got = run_normal(setup, false, {});
        expect_returned(got);
        Lines expected = {tm3_6848};
        append(expected, mesh_lines(setup, {"5235", "5235,5236", "5235"}));
        expected.push_back(sl3("5235", 1, 2, 50));
        append(expected, mesh_lines(setup, {"5236", "5235,5236", "5236"}));
        expected.push_back(sl3("5236", 2, 2, 100));
        expected.push_back(sl4(2, 2, 4));
        EXPECT_EQ(lines_of(got.out), expected);
    }
    {
        SCOPED_TRACE("(b)");
        stub_reset();
        const Fixture setup;
        std::string japan;
        for (int code = 5000; code <= 5149; ++code) {
            japan += std::to_string(code) + "\n";
        }
        write_file(setup.japan, japan);
        write_file(setup.excluded, "");
        const Captured got = run_normal(setup, false, {});
        expect_returned(got);
        Lines progress;
        for (const std::string& line : lines_of(got.out)) {
            if (line.starts_with("途中経過: ")) {
                progress.push_back(line);
            }
        }
        ASSERT_EQ(progress.size(), 100u);
        EXPECT_EQ(progress.front(), sl3("5001", 2, 150, 1));
        EXPECT_EQ(progress.back(), sl3("5149", 150, 150, 100));
    }
}

TEST(AnalyzeTerrainStageFlow, Ut005) {  // trace: UT-analyze_terrain_stage-005
    for (const std::string& mark : {"(a)"s, "(b)"s, "(c)"s}) {
        SCOPED_TRACE(mark);
        stub_reset();
        const Fixture setup;
        std::string expected;
        if (mark == "(a)") {
            fs::remove(setup.japan);
            expected = message("ERROR", "メッシュコードのリストが無い: " + setup.japan,
                               "ファイル " + setup.japan + " があり、読み取れることを確かめる");
        } else if (mark == "(b)") {
            fs::remove(setup.excluded);
            expected = message("ERROR", "メッシュコードのリストが無い: " + setup.excluded, excluded_guidance);
        } else {
            write_file(setup.excluded, "68x1\n");
            expected = message("ERROR",
                               "メッシュコードのリストの 1 行目が 4 桁の数字でない: " + setup.excluded + ": 68x1",
                               excluded_guidance);
        }
        const Captured got = run_normal(setup, true, {"5235"});
        expect_exit_error(got);
        EXPECT_EQ(got.err, expected);
        const Lines out = lines_of(got.out);
        ASSERT_FALSE(out.empty());
        EXPECT_EQ(out.back(), sl6("入力の読み込み", -1, 0, 0));
        EXPECT_FALSE(has_stub_line(out));
    }
}

TEST(AnalyzeTerrainStageFlow, Ut006) {  // trace: UT-analyze_terrain_stage-006
    stub_reset();
    stub_script.fail = "write_zone_geojson#2";
    const Fixture setup;
    const Captured got = run_normal(setup, false, {});
    expect_exit_error(got);
    Lines expected = {tm3_6848};
    append(expected, mesh_lines(setup, {"5235", "5235,5236", "5235"}));
    expected.push_back(sl3("5235", 1, 2, 50));
    Lines second = mesh_lines(setup, {"5236", "5235,5236", "5236"});
    second.resize(second.size() - 2);  // SL1（.meshset）と write_meshset の行は出ない
    append(expected, second);
    expected.push_back(sl6("3-5236 の解析", 2, 2, 4));
    EXPECT_EQ(lines_of(got.out), expected);
    EXPECT_EQ(got.err, stub_error);
}

TEST(AnalyzeTerrainStageFlow, Ut007) {  // trace: UT-analyze_terrain_stage-007
    for (const std::string& mark : {"(a)"s, "(b)"s}) {
        SCOPED_TRACE(mark);
        stub_reset();
        const Fixture setup;
        std::string expected;
        if (mark == "(a)") {
            write_file(setup.tmp.sub("data/results"), "");
            expected = sd1(setup.csv, "Not a directory");
        } else {
            write_file(setup.images, "");
            expected = sd1(setup.images, "File exists");
        }
        const Captured got = run_normal(setup, true, {"5235"});
        expect_exit_error(got);
        EXPECT_EQ(got.err, expected);
        const Lines out = lines_of(got.out);
        EXPECT_FALSE(has_stub_line(out));
        if (mark == "(b)") {
            EXPECT_TRUE(fs::is_directory(setup.csv));
        }
        ASSERT_FALSE(out.empty());
        EXPECT_EQ(out.back(), sl6("出力のディレクトリの用意", 1, 0, 0));
    }
}

TEST(AnalyzeTerrainStageFlow, Ut008) {  // trace: UT-analyze_terrain_stage-008
    stub_reset();
    const Fixture setup;
    setup.write_ini(setup.tmp.sub("data/"), "");
    const Captured got = run_normal(setup, true, {"5235"});
    expect_returned(got);
    // setup.tiles などは // を含まない
    EXPECT_EQ(lines_of(got.out), one_mesh_output(setup, {"5235", "5235", "5235"}));
}

TEST(AnalyzeTerrainStageFlow, Ut009) {  // trace: UT-analyze_terrain_stage-009
    stub_reset();
    stub_script.runtime = "render_terrain#1";
    const Fixture setup;
    const Config config = setup.load();
    bool thrown = false;
    const Captured got = run_captured([&] {
        try {
            run_normal_mode(setup.japan, true, {"5235"}, config);
        } catch (const std::runtime_error&) {
            thrown = true;
        }
    });
    EXPECT_TRUE(thrown);
    const Lines out = lines_of(got.out);
    ASSERT_FALSE(out.empty());
    EXPECT_EQ(out.back(), sl6("3-5235 の解析", 1, 0, 0));
}

TEST(AnalyzeTerrainStageFlow, Ut010) {  // trace: UT-analyze_terrain_stage-010
    {
        SCOPED_TRACE("(a)");
        stub_reset();
        stub_script.signal = "build_grid_z15#1";
        const Fixture setup;
        setup.write_ini(setup.tmp.sub("data"), "log_dir = " + setup.log_dir + "\n");
        const ChildResult got = run_child(setup.config_path, [&](const Config& config) {
            run_normal_mode(setup.japan, true, {"5235"}, config);
        });
        expect_signal_stop(setup, got, sl6("3-5235 の解析", 1, 0, 0));
        const Lines out = lines_of(got.out);
        EXPECT_TRUE(contains(out, "stub: build_grid_z15 5235 " + setup.tiles));
        EXPECT_FALSE(contains(out, sl1("標高地形図", "3-5235")));
        EXPECT_TRUE(std::none_of(out.begin(), out.end(), [](const std::string& line) {
            return line.starts_with("stub: render_terrain");
        }));
    }
    {
        SCOPED_TRACE("(b)");
        stub_reset();
        stub_script.signal = "write_meshset#1";
        const Fixture setup;
        setup.write_ini(setup.tmp.sub("data"), "log_dir = " + setup.log_dir + "\n");
        const ChildResult got = run_child(setup.config_path, [&](const Config& config) {
            run_normal_mode(setup.japan, false, {}, config);
        });
        expect_signal_stop(setup, got, sl6("3-5236 の解析", 2, 1, 2));
        const Lines out = lines_of(got.out);
        EXPECT_TRUE(contains(out, "stub: write_meshset 5235 3-5235 " + setup.csv));
        EXPECT_TRUE(contains(out, sl3("5235", 1, 2, 50)));
        EXPECT_FALSE(contains(out, "stub: normal_window 5236 5235,5236"));
    }
    {
        SCOPED_TRACE("(c)");
        stub_reset();
        const Fixture setup;
        prepare_wide(setup);
        stub_script.signal = "read_back_peak_csv#1";
        const ChildResult got = run_wide_child(setup);
        expect_signal_stop(setup, got, sl9("4-5235-NE の解析", 1, 1, 1, 0, 1));
        const Lines out = lines_of(got.out);
        EXPECT_TRUE(contains(out, "stub: read_back_peak_csv " + setup.csv + "/4-5235-NW.csv 1 4"));
        EXPECT_FALSE(contains(out, "stub: pattern_window 5235 4 NE 5235,5236"));
    }
    {
        SCOPED_TRACE("(d)");
        stub_reset();
        const Fixture setup;
        prepare_wide(setup, "35.1,135.1\n35.1,136.1\n");
        stub_script.signal = "read_back_peak_csv#4";
        const ChildResult got = run_wide_child(setup);
        expect_signal_stop(setup, got, sl9("5236 の 3×3 の検査", 2, 2, 4, 0, 4));
        const Lines out = lines_of(got.out);
        EXPECT_TRUE(contains(out, "stub: read_back_peak_csv " + setup.csv + "/4-5235-SE.csv 1 4"));
        EXPECT_TRUE(contains(out, wide_sl3("5235", 1, 2, 50)));
        EXPECT_TRUE(std::none_of(out.begin(), out.end(), [](const std::string& line) {
            return line.starts_with("stub: normal_window 5236");
        }));
    }
    {
        SCOPED_TRACE("(e)");
        stub_reset();
        const Fixture setup;
        prepare_wide(setup);
        stub_script.signal = "build_grid_z14#1";
        const ChildResult got = run_wide_child(setup);
        expect_signal_stop(setup, got, sl9("4-5235-NW の解析", 1, 1, 0, 0, 0));
        const Lines out = lines_of(got.out);
        EXPECT_TRUE(contains(out, "stub: build_grid_z14 5235 1 " + setup.tiles));
        EXPECT_FALSE(contains(out, sl1("標高地形図", "4-5235-NW")));
    }
}

TEST(AnalyzeTerrainStageFlow, Ut011) {  // trace: UT-analyze_terrain_stage-011
    struct Input {
        std::string mark;
        std::string window_3x3;
        std::string window;
    };
    const std::vector<Input> inputs = {{"(a)", "5235", "5235"}, {"(c)", "5235,5335", "5235,5236"}};
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        stub_reset();
        const Fixture setup;
        prepare_wide(setup);
        if (input.mark == "(c)") {
            stub_script.normal_window_set = "5235,5335";
            stub_script.pattern_window_set = "5235,5236";
        }
        const Captured got = run_wide(setup);
        expect_returned(got);
        Lines expected = target_lines(setup, "5235", input.window_3x3);
        for (const std::string& corner : corners) {
            append(expected, pattern_lines(setup, "5235", corner, 1, input.window));
        }
        expected.push_back(wide_sl3("5235", 1, 1, 100));
        expected.push_back(sl7(1, 1, 4, 0, 4));
        const Lines out = lines_of(got.out);
        EXPECT_EQ(out, expected);
        EXPECT_TRUE(std::none_of(out.begin(), out.end(), [](const std::string& line) {
            return line.starts_with("stub: fill_zone") || line.starts_with("stub: write_zone_geojson");
        }));
        EXPECT_TRUE(fs::is_directory(setup.csv));
        EXPECT_TRUE(fs::is_directory(setup.images));
    }
    {
        SCOPED_TRACE("(b)");
        stub_reset();
        const Fixture setup;
        prepare_wide(setup, "35.1,135.1\n35.1,136.1\n");
        const Captured got = run_wide(setup);
        expect_returned(got);
        Lines expected;
        for (const std::string& target : {"5235"s, "5236"s}) {
            append(expected, target_lines(setup, target, target));
            for (const std::string& corner : corners) {
                append(expected, pattern_lines(setup, target, corner, 1, target));
            }
            expected.push_back(target == "5235" ? wide_sl3("5235", 1, 2, 50) : wide_sl3("5236", 2, 2, 100));
        }
        expected.push_back(sl7(2, 2, 8, 0, 8));
        EXPECT_EQ(lines_of(got.out), expected);
    }
}

TEST(AnalyzeTerrainStageFlow, Ut012) {  // trace: UT-analyze_terrain_stage-012
    stub_reset();
    const Fixture setup;
    prepare_wide(setup);
    stub_script.cover = {false, true};
    const Captured got = run_wide(setup);
    expect_returned(got);
    Lines expected = target_lines(setup, "5235", "5235");
    append(expected, pattern_lines(setup, "5235", "NW", 1, "5235"));
    append(expected, cover_lines(setup, "5235", "NE", "5235"));
    expected.push_back("パターンを省略した（解析対象メッシュが /m/2.meshset に含まれる）: 4-5235-NE");
    append(expected, pattern_lines(setup, "5235", "SW", 1, "5235"));
    append(expected, pattern_lines(setup, "5235", "SE", 1, "5235"));
    expected.push_back(wide_sl3("5235", 1, 1, 100));
    expected.push_back(sl7(1, 1, 3, 1, 3));
    EXPECT_EQ(lines_of(got.out), expected);
}

TEST(AnalyzeTerrainStageFlow, Ut013) {  // trace: UT-analyze_terrain_stage-013
    struct Input {
        std::string mark;
        std::vector<std::vector<std::size_t>> confirm;
        int patterns;        // 行うパターンの数
        std::string sl2_at;  // SL2 の「最後に解析したパターン」のコーナー（空なら SL2 が無い）
    };
    const std::vector<Input> inputs = {
        {"(a)", {{0}, {1}}, 2, "NE"}, {"(b)", {{0}, {}, {}, {1}}, 4, ""}, {"(c)", {{0, 1}}, 1, "NW"}};
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        stub_reset();
        const Fixture setup;
        prepare_wide(setup, "35.1,135.1\n35.2,135.2\n");
        stub_script.confirm = input.confirm;
        const Captured got = run_wide(setup);
        expect_returned(got);
        Lines expected = target_lines(setup, "5235", "5235");
        for (int i = 0; i < input.patterns; ++i) {
            append(expected, pattern_lines(setup, "5235", corners[static_cast<std::size_t>(i)], 2, "5235"));
        }
        if (!input.sl2_at.empty()) {
            expected.push_back(sl2(2, "5235", input.sl2_at));
        }
        expected.push_back(wide_sl3("5235", 1, 1, 100));
        expected.push_back(sl7(2, 1, input.patterns, 0, input.patterns));
        EXPECT_EQ(lines_of(got.out), expected);
    }
}

TEST(AnalyzeTerrainStageFlow, Ut014) {  // trace: UT-analyze_terrain_stage-014
    stub_reset();
    const Fixture setup;
    prepare_wide(setup, "");
    const Captured got = run_wide(setup);
    expect_returned(got);
    EXPECT_EQ(lines_of(got.out), (Lines{sl8}));
    EXPECT_FALSE(fs::exists(setup.tmp.sub("data/results")));
    EXPECT_FALSE(fs::exists(setup.images));
}

TEST(AnalyzeTerrainStageFlow, Ut015) {  // trace: UT-analyze_terrain_stage-015
    {
        SCOPED_TRACE("(a)");
        stub_reset();
        const Fixture setup;
        prepare_wide(setup, "35.1,135.1\n45.4,148.5\n");
        write_file(setup.japan, "5235\n5236\n6848\n");
        write_file(setup.excluded, "6848\n");
        const Captured got = run_wide(setup);
        expect_exit_error(got);
        EXPECT_EQ(got.err,
                  message("ERROR",
                          "所属メッシュが解析の対象でない対象ピークがある: 1 件: 45.4,148.5（6848、北方領土除外メッシュ）",
                          "日本全土1次メッシュコードリストか北方領土除外メッシュリストを、このリストを作った後に変えたか、"
                          "リストを手で書き換えたときに起きる。設定ファイルの data_dir の下の results/csv/ の中を消してから、"
                          "scripts/run_pipeline.sh を --phase を付けずに起動し、フェーズ2 から通しでやり直す"
                          "（設定ファイルを指定して起動したときは、同じ --config を付ける）"));
        const Lines out = lines_of(got.out);
        ASSERT_FALSE(out.empty());
        EXPECT_EQ(out.back(), sl9("対象メッシュの決定", 2, -1, 0, 0, 0));
        EXPECT_FALSE(has_stub_line(out));
    }
    {
        SCOPED_TRACE("(b)");
        stub_reset();
        const Fixture setup;
        prepare_wide(setup);
        stub_script.fail = "check_mesh_tiles#1";
        const Captured got = run_wide(setup);
        expect_exit_error(got);
        const Lines out = lines_of(got.out);
        ASSERT_FALSE(out.empty());
        EXPECT_EQ(out.back(), sl9("5235 の 3×3 の検査", 1, 1, 0, 0, 0));
    }
    {
        SCOPED_TRACE("(c)");
        stub_reset();
        const Fixture setup;
        prepare_wide(setup);
        stub_script.fail = "write_meshset#2";
        const Captured got = run_wide(setup);
        expect_exit_error(got);
        const Lines out = lines_of(got.out);
        // 引数の違う行も数えるので、行の先頭で照らす
        const std::string ne = "stub: read_back_peak_csv " + setup.csv + "/4-5235-NE.csv";
        EXPECT_TRUE(std::none_of(out.begin(), out.end(), [&](const std::string& line) { return line.rfind(ne, 0) == 0; }));
        ASSERT_FALSE(out.empty());
        EXPECT_EQ(out.back(), sl9("4-5235-NE の解析", 1, 1, 1, 0, 2));
    }
}

TEST(AnalyzeTerrainStageFlow, Ut016) {  // trace: UT-analyze_terrain_stage-016
    stub_reset();
    const Fixture setup;
    prepare_wide(setup);
    write_file(setup.tmp.sub("data/results"), "");
    const Captured got = run_wide(setup);
    expect_exit_error(got);
    EXPECT_EQ(got.err, message("ERROR", "出力のディレクトリを作れない: " + setup.csv + ": Not a directory",
                               setup.csv + " とその上のディレクトリの権限を確かめてから、"
                                           "scripts/run_pipeline.sh --phase 3 --n 4 を起動し直す"
                                           "（設定ファイルを指定して起動したときは、同じ --config を付ける）"));
    const Lines out = lines_of(got.out);
    ASSERT_FALSE(out.empty());
    EXPECT_EQ(out.back(), sl9("出力のディレクトリの用意", 1, 1, 0, 0, 0));
}

TEST(AnalyzeTerrainStageFlow, Ut019) {  // trace: UT-analyze_terrain_stage-019
    stub_reset();
    stub_script.rows = 4;
    stub_script.trace = true;
    const Fixture setup;
    write_file(setup.japan, "5235\n5236\n5237\n6848\n");
    write_file(setup.excluded, "6747\n6847\n6848\n");
    setup.write_ini(setup.tmp.sub("data"),
                    "[analysis]\nprominence_primary_m = 140\ndelete_zone_max_drop_m = 200\n");
    const Captured got = run_normal(setup, false, {});
    expect_returned(got);

    // UT 6.11 の「UT 19 の期待」
    const Lines codes = {"5235", "5236", "5237"};
    const Lines flags = {"A1D1,A0D1,A0D0", "A0D1,A1D0,A1D0", "A0D0,A1D1,A0D1"};
    const Lines pcts = {"33", "66", "100"};
    Lines expected = {tm3_6848};
    for (int g = 1; g <= 3; ++g) {
        const auto at = static_cast<std::size_t>(g - 1);
        const std::string code = codes[at];
        const std::string id = "3-" + code;
        const std::string gs = std::to_string(g);
        const std::string window = code + "," + std::to_string(7000 + g) + "," + std::to_string(8000 + g);
        const std::string w = g % 2 == 1 ? "24" : "15";
        const std::string h = g % 2 == 1 ? "8" : "13";
        const std::string b = g % 2 == 1 ? "3" : "4";
        // (a)
        append(expected, {
            "stub: normal_window " + code + " 5235,5236,5237 n=3",
            "stub: check_mesh_tiles " + window + " " + setup.tiles + " 1 s=n" + gs,
            "stub: build_grid_z15 " + window + " " + setup.tiles + " s=n" + gs,
            "段の始まり: 標高地形図（" + id + "）",
            "stub: render_terrain " + w + "x" + h + " " + id + " v=" + gs + " x=" + gs,
            "stub: write_terrain_png " + id + " " + setup.images + " i=" + gs,
            "段の始まり: ピーク候補とコル（" + id + "）",
            "stub: make_scan_order " + w + "x" + h + " v=" + gs,
            "stub: scan_peaks_and_cols 3 v=" + gs + " o=" + gs,
            "stub: apply_sea_level_rule 3 c=" + gs,
            "stub: build_col_list 3 " + w + " " + h + " c=" + gs + " x=" + gs,
            "段の始まり: per-mesh CSV（" + id + "）",
            "stub: filter_peak_rows 4 " + id + " 140 0 r=" + gs + " x=" + gs + " t=-",
            "stub: write_peak_csv 3 " + id + " " + setup.csv + " w=" + gs,
            "段の始まり: per-mesh ピーク候補 GeoJSON（" + id + "）",
        });
        // (b)
        for (int j = 1; j <= 3; ++j) {
            const int e = 6 * g + 2 * j - 7;
            const std::string m = std::to_string(j == 1 ? 0 : e - 1);
            const std::string es = std::to_string(e);
            const std::string next = std::to_string(e + 1);
            const std::string row = " f" + gs + "-" + std::to_string(j) + " 25 200 " + b + " w=" + gs + "-" +
                                    std::to_string(j) + " v=" + gs + " x=" + gs + " m=";
            const std::string judge = "stub: judge_area_complete 3 5235,5236,5237,6848 6747,6847,6848 n=4/3 p=";
            append(expected, {
                "stub: fill_zone A" + row + m,
                judge + es + " h=" + es + " v=" + gs + " x=" + gs,
                "stub: trace_outline 3 p=" + es + " x=" + gs,
                "stub: fill_zone D" + row + es,
                judge + next + " h=" + next + " v=" + gs + " x=" + gs,
                "stub: trace_outline 3 p=" + next + " x=" + gs,
            });
        }
        // (c)
        const std::string z = "A" + std::to_string(6 * g - 5) + "D" + std::to_string(6 * g - 4) + ",A" +
                              std::to_string(6 * g - 3) + "D" + std::to_string(6 * g - 2) + ",A" +
                              std::to_string(6 * g - 1) + "D" + std::to_string(6 * g);
        append(expected, {
            "stub: write_zone_geojson 3 3 " + flags[at] + " " + id + " " + setup.csv + " w=" + gs + " z=" + z,
            "段の始まり: .meshset（" + id + "）",
            "stub: write_meshset " + window + " " + id + " " + setup.csv + " s=n" + gs,
            "途中経過: 通常解析のメッシュ（" + code + " まで） " + gs + "/3（" + pcts[at] + "%）",
        });
    }
    expected.push_back("結果の要約: 通常解析を終えた。対象メッシュ 3、per-mesh CSV を書いたメッシュ 3、ピークの行 9");
    EXPECT_EQ(lines_of(got.out), expected);
    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainStageFlow, Ut020) {  // trace: UT-analyze_terrain_stage-020
    // UT 6.11 の「UT 20 の対象ピーク」（組、peak_lat、peak_lon、gx、gy。番号は組の中の並びの順）
    struct Row {
        int group;
        const char* lat;
        const char* lon;
        int gx;
        int gy;
    };
    const std::vector<Row> table = {
        {1, "34.68", "135.1", 7342362, 3331794}, {1, "34.70", "135.2", 7344692, 3331227},
        {1, "34.72", "135.3", 7347022, 3330660}, {1, "34.74", "135.4", 7349352, 3330093},
        {1, "34.76", "135.5", 7351682, 3329526}, {1, "34.78", "135.6", 7354013, 3328959},
        {2, "34.80", "136.1", 7365663, 3328391}, {2, "34.82", "136.2", 7367994, 3327824},
        {2, "34.84", "136.3", 7370324, 3327256}, {2, "34.86", "136.4", 7372654, 3326688},
        {3, "34.88", "137.1", 7388965, 3326120}, {3, "34.90", "137.2", 7391295, 3325552},
        {3, "34.92", "137.3", 7393625, 3324984}, {3, "34.94", "137.4", 7395956, 3324415},
        {4, "34.96", "138.1", 7412267, 3323847}, {4, "34.98", "138.2", 7414597, 3323278},
        {4, "35.00", "138.3", 7416927, 3322709}, {4, "35.02", "138.4", 7419257, 3322140},
        {5, "35.04", "139.1", 7435568, 3321571}, {5, "35.06", "139.2", 7437899, 3321002},
        {5, "35.08", "139.3", 7440229, 3320432}, {5, "35.10", "139.4", 7442559, 3319863},
        {5, "35.12", "139.5", 7444889, 3319293},
    };
    stub_reset();
    stub_script.rows = 4;
    stub_script.trace = true;
    stub_script.confirm = {{0, 2, 4}, {1, 3, 5}, {1, 2, 3}, {0, 1, 2}, {0, 2, 3}, {0, 1, 3},
                           {0, 1, 3}, {0, 2, 3}, {0, 1, 2}, {1, 2, 4}, {0, 3, 4}};
    stub_script.cover.assign(10, false);
    stub_script.cover.push_back(true);
    stub_script.groups.resize(5);
    std::string list = "peak_lat,peak_lon\n";
    for (const Row& row : table) {
        list += std::string(row.lat) + "," + row.lon + "\n";
        stub_script.groups[static_cast<std::size_t>(row.group - 1)].push_back(
            TargetPeak{{row.lat, row.lon, std::stod(row.lat), std::stod(row.lon)}, {row.gx, row.gy}});
    }
    const Fixture setup;
    write_file(setup.japan, "5235\n5236\n5237\n5238\n5239\n6848\n");
    write_file(setup.excluded, "6747\n6847\n6848\n");
    setup.write_ini(setup.tmp.sub("data"),
                    "[analysis]\nprominence_primary_m = 140\ndelete_zone_max_drop_m = 200\n");
    write_file(setup.tmp.sub("u.csv"), list);
    const Captured got = run_wide(setup);
    expect_returned(got);

    // UT 6.11 の「UT 20 の期待」
    const Lines codes = {"5235", "5236", "5237", "5238", "5239"};
    const Lines group_sizes = {"6", "4", "4", "4", "5"};
    const Lines pcts = {"20", "40", "60", "80", "100"};
    Lines expected;
    int p = 0;
    for (int g = 1; g <= 5; ++g) {
        const auto at = static_cast<std::size_t>(g - 1);
        const std::string code = codes[at];
        const std::string c = group_sizes[at];
        const std::string gs = std::to_string(g);
        // (a)
        append(expected, {
            "stub: normal_window " + code + " 5235,5236,5237,5238,5239 n=5",
            "stub: check_mesh_tiles " + code + "," + std::to_string(7000 + g) + "," + std::to_string(8000 + g) +
                " " + setup.tiles + " 0 s=n" + gs,
        });
        const std::size_t patterns = g == 5 ? 4 : 2;
        for (std::size_t i = 0; i < patterns; ++i) {
            ++p;
            const std::string corner = corners[i];
            const std::string id = "4-" + code + "-" + corner;
            const std::string ps = std::to_string(p);
            const std::string window = code + "," + std::to_string(7100 + p) + "," + std::to_string(8100 + p);
            // (b1)
            append(expected, {
                "stub: pattern_window " + code + " 4 " + corner + " 5235,5236,5237,5238,5239 n=5",
                "stub: is_pattern_covered " + setup.csv + " " + code + " " + window + " 4 s=p" + ps,
            });
            if (g == 5 && corner == "SW") {
                // (c2)
                expected.push_back("パターンを省略した（解析対象メッシュが /m/11.meshset に含まれる）: 4-5239-SW");
                continue;
            }
            const int q = p <= 10 ? p : 11;
            const std::string qs = std::to_string(q);
            const std::string w = q % 2 == 1 ? "24" : "15";
            const std::string h = q % 2 == 1 ? "8" : "13";
            // (b2)
            append(expected, {
                "stub: check_mesh_tiles " + window + " " + setup.tiles + " 1 s=p" + ps,
                "段の始まり: 解析範囲標高グリッド（" + id + "）",
                "stub: build_grid_z14 " + window + " " + c + " " + setup.tiles + " s=p" + ps + " t=" + gs,
                "段の始まり: 標高地形図（" + id + "）",
                "stub: render_terrain " + w + "x" + h + " " + id + " v=" + qs + " x=" + qs,
                "stub: write_terrain_png " + id + " " + setup.images + " i=" + qs,
                "段の始まり: ピーク候補とコル（" + id + "）",
                "stub: make_scan_order " + w + "x" + h + " v=" + qs,
                "stub: scan_peaks_and_cols 3 v=" + qs + " o=" + qs,
                "stub: apply_sea_level_rule 3 c=" + qs,
                "stub: build_col_list 3 " + w + " " + h + " c=" + qs + " x=" + qs,
                "段の始まり: per-mesh CSV（" + id + "）",
                "stub: filter_peak_rows 4 " + id + " 140 " + c + " r=" + qs + " x=" + qs + " t=" + gs,
                "stub: write_peak_csv 3 " + id + " " + setup.csv + " w=" + qs,
                "段の始まり: .meshset（" + id + "）",
                "stub: write_meshset " + window + " " + id + " " + setup.csv + " s=p" + ps,
                "stub: read_back_peak_csv " + setup.csv + "/" + id + ".csv " + c + " 4 t=" + gs,
            });
            if (g <= 4 && corner == "NE") {
                // (c1)
                expected.push_back("残りのパターンを行わない（組の対象ピーク " + c + " 件がすべて確定した）: " + code +
                                   "（最後に解析したパターン 4-" + code + "-NE）");
            }
        }
        // (d)
        expected.push_back("途中経過: 広域解析のメッシュ（" + code + " まで） " + gs + "/5（" + pcts[at] + "%）");
    }
    expected.push_back(
        "結果の要約: 広域解析（N=4）を終えた。対象ピーク 23、対象メッシュ 5、解析したパターン 11、"
        "省略したパターン 1、ピークの行 33");
    EXPECT_EQ(lines_of(got.out), expected);
    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainStageFlow, Ut021) {  // trace: UT-analyze_terrain_stage-021
    stub_reset();
    stub_script.fail = "check_mesh_tiles#1";
    const Fixture setup;
    const Captured got = run_normal(setup, true, {"5235"});
    expect_exit_error(got);
    EXPECT_EQ(lines_of(got.out), (Lines{tm3_6848, "stub: normal_window 5235 5235",
                                        "stub: check_mesh_tiles 5235 " + setup.tiles + " 1",
                                        sl6("3-5235 の解析", 1, 0, 0)}));
    EXPECT_EQ(got.err, stub_error);
}
