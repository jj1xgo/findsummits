#include "common.hpp"
#include "window.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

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
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>
#include <utility>
#include <vector>

namespace {

using namespace std::string_literals;
namespace fs = std::filesystem;
using Strings = std::vector<std::string>;
using Meshes = std::set<std::string>;

// ---- 一時のディレクトリとファイル ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_window_XXXXXX").string();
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

// ---- 同じプロセス（UT 6.3 の準備） ----

// 記述子 2 を一時のファイルに付け替え、抜けるときに戻す
class RedirectStderr {
public:
    explicit RedirectStderr(const std::string& path) : saved_(dup(2)) {
        const int file = open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
        if (saved_ < 0 || file < 0 || dup2(file, 2) < 0) {
            throw std::runtime_error("RedirectStderr");
        }
        close(file);
    }
    RedirectStderr(const RedirectStderr&) = delete;
    RedirectStderr& operator=(const RedirectStderr&) = delete;
    ~RedirectStderr() {
        dup2(saved_, 2);
        close(saved_);
    }

private:
    int saved_;
};

struct Captured {
    int exits = 0;  // ExitRequest を捕まえた回数
    int code = -1;  // ExitRequest の code
    std::string err;
};

Captured run_captured(const std::function<void()>& step) {
    const TempDir capture;
    Captured result;
    std::fflush(nullptr);
    {
        const RedirectStderr err(capture.sub("stderr"));
        try {
            step();
        } catch (const ExitRequest& e) {
            ++result.exits;
            result.code = e.code;
        }
        std::fflush(nullptr);
    }
    result.err = read_bytes(capture.sub("stderr"));
    return result;
}

// 止まらず、標準エラー出力に何も出ない
void expect_quiet(const Captured& got) {
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.err, "");
}

// code が 1 で止まり、標準エラー出力が message の全文
void expect_stopped(const Captured& got, const std::string& message) {
    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 1);
    EXPECT_EQ(got.err, message);
}

// 投げるのが std::invalid_argument で、標準エラー出力に何も出ない
void expect_invalid_argument(const std::function<void()>& call) {
    bool invalid_argument = false;
    const Captured got = run_captured([&] {
        try {
            call();
        } catch (const std::invalid_argument&) {
            invalid_argument = true;
        }
    });
    EXPECT_TRUE(invalid_argument);
    expect_quiet(got);
}

// ---- メッセージの 2 行（LLD 6.3.4 の文面の写し） ----

std::string error_lines(const std::string& what, const std::string& action) {
    return "ERROR: " + what + "\n対処: " + action + "\n";
}

std::string redo(const std::string& path, int n) {
    return path + " を消してから、scripts/run_pipeline.sh --phase 3 --n " + std::to_string(n) +
           " を起動し直す（.meshset は省略の判定にだけ使うので、消しても解析の結果は変わらない。"
           "設定ファイルを指定して起動したときは、同じ --config を付ける）";
}

std::string ms1(const std::string& path, const std::string& reason, int n) {
    return error_lines("省略の判定に使う .meshset を読めない: " + path + ": " + reason, redo(path, n));
}

std::string ms2(const std::string& path, const std::string& detail, int n) {
    return error_lines("省略の判定に使う .meshset の書式が違う: " + path + ": " + detail, redo(path, n));
}

std::string ms3(const std::string& dir, const std::string& reason, int n) {
    return error_lines(".meshset の置き場を読めない: " + dir + ": " + reason,
                       dir + " の権限を確かめてから、scripts/run_pipeline.sh --phase 3 --n " + std::to_string(n) +
                           " を起動し直す（設定ファイルを指定して起動したときは、同じ --config を付ける）");
}

// ---- 窓の期待と入力 ----

// 緯度の番号 lat_from〜lat_to と経度の番号 lon_from〜lon_to（両端を含む。2 桁の番号に限る）のすべてのコード
Meshes codes(int lat_from, int lat_to, int lon_from, int lon_to) {
    Meshes out;
    for (int lat = lat_from; lat <= lat_to; ++lat) {
        for (int lon = lon_from; lon <= lon_to; ++lon) {
            out.insert(std::to_string(lat) + std::to_string(lon));
        }
    }
    return out;
}

// UT 004 の existing（005 も同じ）
Meshes existing_004() {
    return codes(46, 56, 30, 40);
}

// csv_dir を tmp の下に作る
std::string make_csv_dir(const TempDir& tmp) {
    const std::string csv_dir = tmp.sub("csv");
    if (!fs::create_directory(csv_dir)) {
        throw std::runtime_error("make_csv_dir: " + csv_dir);
    }
    return csv_dir;
}

// UT 011 の 3 つのファイル（012〜014 も使う）
void write_files_011(const std::string& csv_dir) {
    write_file(csv_dir + "/3-5135.meshset", "5134\n5135\n");
    write_file(csv_dir + "/3-5236.meshset", "5135\n5136\n5236\n");
    write_file(csv_dir + "/4-5135-NW.meshset", "5135\n5136\n");
}

// ---- タイルの置き方（UT 018〜026・030） ----

// tiles_dir の下の <サービス名>/<z>/<x>/<y>.png のパス
std::string tile_path(const std::string& tiles_dir, const std::string& service, int z, int x, int y) {
    return tiles_dir + "/" + service + "/" + std::to_string(z) + "/" + std::to_string(x) + "/" +
           std::to_string(y) + ".png";
}

// 空のファイルのタイルを置く（あるかだけを見るため）
void put_tile(const std::string& tiles_dir, const std::string& service, int z, int x, int y) {
    const std::string path = tile_path(tiles_dir, service, z, x, y);
    fs::create_directories(fs::path(path).parent_path());
    write_file(path, "");
}

// tiles_dir を tmp の下に作る
std::string make_tiles_dir(const TempDir& tmp) {
    const std::string tiles_dir = tmp.sub("tiles");
    if (!fs::create_directory(tiles_dir)) {
        throw std::runtime_error("make_tiles_dir: " + tiles_dir);
    }
    return tiles_dir;
}

// タイル番号の組
struct Position {
    int x;
    int y;
};

// y が y0 と y0 + 2 の x が x0 から偶数の 46 か所ずつと、y が y0 + 4 の x が x0 から偶数の 8 か所（100 の位置）
std::vector<Position> even_positions(int x0, int y0) {
    std::vector<Position> positions;
    for (const int y : {y0, y0 + 2}) {
        for (int i = 0; i < 46; ++i) {
            positions.push_back({x0 + 2 * i, y});
        }
    }
    for (int i = 0; i < 8; ++i) {
        positions.push_back({x0 + 2 * i, y0 + 4});
    }
    return positions;
}

// DEM5a を positions（y・x の昇順で、親はすべて違う）に置き、親の DEM10b を、先頭の k 枚を除いて置く
void put_with_missing_parents(const std::string& tiles_dir, const std::vector<Position>& positions, std::size_t k) {
    ASSERT_EQ(positions.size(), 100U);
    for (std::size_t i = 0; i < positions.size(); ++i) {
        const Position& p = positions[i];
        put_tile(tiles_dir, "dem5a_png", 15, p.x, p.y);
        if (i >= k) {
            put_tile(tiles_dir, "dem_png", 14, p.x / 2, p.y / 2);
        }
    }
}

// UT 020 の 4934 の置き方
void put_4934(const std::string& tiles_dir, std::size_t k) {
    put_with_missing_parents(tiles_dir, even_positions(28580, 13162), k);
}

// UT 021 の (a) の 5235 の置き方
void put_5235(const std::string& tiles_dir) {
    put_with_missing_parents(tiles_dir, even_positions(28672, 12942), 2);
}

// ---- TT1・TT2 の 2 行（LLD 6.3.4 の文面の写し） ----

const std::string refetch =
    "メッシュごとに venv/bin/python3 scripts/fetch_tiles.py --mesh <コード> を起動してタイルを取り直してから、"
    "解析を起動し直す（設定ファイルを指定して起動したときは、どちらにも同じ --config を付ける）";

std::string tt1(const std::string& meshes) {
    return error_lines("4 つの DEM 種別のどのローカルキャッシュにもタイルが無いメッシュがある: " + meshes, refetch);
}

std::string tt2(const std::string& entries) {
    return error_lines("DEM10b のタイルの欠けが 1% を超える解析対象メッシュがある: " + entries, refetch);
}

// UT 020 の (b) の 4934 の 1 件（022 も同じ）
const std::string entry_4934 =
    "4934（DEM5 のタイルがある位置 100、うち DEM10b のタイルが無い位置 2、2.000%、"
    "DEM10b のタイルが無い先頭のタイル: 14/14290/6581 14/14291/6581）";

// 抜けるときに権限を 0o755 に戻す（UT 026 の後始末）
struct RestoreMode {
    std::string path;
    ~RestoreMode() { chmod(path.c_str(), 0755); }
};

// ---- 子のプロセス（UT 6.12 の準備と UT 1.2 の待ちの上限） ----

// 全部のバイトを書き切る（EINTR と部分書き込みは書き直す）。ほかの失敗は EXIT_ERROR で終わる（子の中で使う）
void write_or_exit(int fd, const std::string& s) {
    std::size_t done = 0;
    while (done < s.size()) {
        const ssize_t n = write(fd, s.data() + done, s.size() - done);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            std::exit(EXIT_ERROR);
        }
        done += static_cast<std::size_t>(n);
    }
}

// UT 6.12 の「戻り値の印」
void write_return_values(const Strings& values) {
    for (const std::string& value : values) {
        write_or_exit(1, "RETURN_VALUE " + value + "\n");
    }
    write_or_exit(1, "RETURN_END " + std::to_string(values.size()) + "\n");
}

struct ChildResult {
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

// 子は start_log を呼んでから step を行う。ExitRequest の印を書く
[[noreturn]] void child_main(const std::string& config_path, const std::function<void()>& step,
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
        config = load_config(config_path, {"data_dir", "log_dir"}, {"data_dir"});
    } catch (...) {
        std::_Exit(124);
    }
    try {
        start_log(config.values.at("log_dir").text, config, "test_common", {}, start);
        step();
    } catch (const ExitRequest& e) {
        write_or_exit(1, "EXITREQUEST_CODE " + std::to_string(e.code) + "\n");
        std::exit(e.code);
    } catch (...) {
        std::terminate();
    }
    std::exit(EXIT_OK);
}

ChildResult run_child(const std::string& config_path, const std::function<void()>& step) {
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

// ---- ケース ----

TEST(AnalyzeTerrainWindow, Ut001) {  // trace: UT-analyze_terrain_window-001
    const Meshes got = normal_window(
        "5339", {"5238", "5239", "5240", "5338", "5339", "5340", "5438", "5439", "5440", "5341"});
    EXPECT_EQ(got.size(), 9U);
    EXPECT_EQ(got, (Meshes{"5238", "5239", "5240", "5338", "5339", "5340", "5438", "5439", "5440"}));
}

TEST(AnalyzeTerrainWindow, Ut002) {  // trace: UT-analyze_terrain_window-002
    EXPECT_EQ(normal_window("5339", {"5339", "5440", "6841"}), (Meshes{"5339", "5440"}));
}

TEST(AnalyzeTerrainWindow, Ut003) {  // trace: UT-analyze_terrain_window-003
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(normal_window("0099", {"0098", "0099", "0198", "0199", "0100", "0000"}),
                  (Meshes{"0098", "0099", "0198", "0199"}));
    }
    {
        SCOPED_TRACE("(b)");
        EXPECT_EQ(normal_window("9900", {"9899", "9900", "9800", "9801", "9901", "0000"}),
                  (Meshes{"9800", "9801", "9900", "9901"}));
    }
}

TEST(AnalyzeTerrainWindow, Ut004) {  // trace: UT-analyze_terrain_window-004
    const Meshes existing = existing_004();
    ASSERT_EQ(existing.size(), 121U);
    {
        SCOPED_TRACE("NW");
        const Meshes got = pattern_window("5135", 4, "NW", existing);
        EXPECT_EQ(got.size(), 16U);
        EXPECT_EQ(got, codes(48, 51, 35, 38));
    }
    {
        SCOPED_TRACE("NE");
        EXPECT_EQ(pattern_window("5135", 4, "NE", existing), codes(48, 51, 32, 35));
    }
    {
        SCOPED_TRACE("SW");
        EXPECT_EQ(pattern_window("5135", 4, "SW", existing), codes(51, 54, 35, 38));
    }
    {
        SCOPED_TRACE("SE");
        EXPECT_EQ(pattern_window("5135", 4, "SE", existing), codes(51, 54, 32, 35));
    }
}

TEST(AnalyzeTerrainWindow, Ut005) {  // trace: UT-analyze_terrain_window-005
    const Meshes existing = existing_004();
    ASSERT_EQ(existing.size(), 121U);
    {
        SCOPED_TRACE("n = 5");
        const Meshes got = pattern_window("5135", 5, "NW", existing);
        EXPECT_EQ(got.size(), 25U);
        EXPECT_EQ(got, codes(47, 51, 35, 39));
    }
    {
        SCOPED_TRACE("n = 6");
        const Meshes got = pattern_window("5135", 6, "NW", existing);
        EXPECT_EQ(got.size(), 36U);
        EXPECT_EQ(got, codes(46, 51, 35, 40));
    }
}

TEST(AnalyzeTerrainWindow, Ut006) {  // trace: UT-analyze_terrain_window-006
    EXPECT_EQ(pattern_window("0099", 4, "NE", {"0096", "0097", "0098", "0099", "0100", "9999"}),
              (Meshes{"0096", "0097", "0098", "0099"}));
}

TEST(AnalyzeTerrainWindow, Ut007) {  // trace: UT-analyze_terrain_window-007
    {
        SCOPED_TRACE("(a)");
        expect_invalid_argument([] { normal_window("533", {"5339"}); });
    }
    {
        SCOPED_TRACE("(b)");
        expect_invalid_argument([] { normal_window("53a9", {"5339"}); });
    }
    {
        SCOPED_TRACE("(c)");
        expect_invalid_argument([] { pattern_window("5135", 3, "NW", {"5135"}); });
    }
    {
        SCOPED_TRACE("(d)");
        expect_invalid_argument([] { pattern_window("5135", 7, "NW", {"5135"}); });
    }
    {
        SCOPED_TRACE("(e)");
        expect_invalid_argument([] { pattern_window("5135", 4, "nw", {"5135"}); });
    }
    {
        SCOPED_TRACE("(f)");
        expect_invalid_argument([] { pattern_window("5135", 4, "N", {"5135"}); });
    }
    {
        SCOPED_TRACE("(g)");
        expect_invalid_argument([] { pattern_window("51a5", 4, "NW", {"5135"}); });
    }
}

TEST(AnalyzeTerrainWindow, Ut008) {  // trace: UT-analyze_terrain_window-008
    struct Input {
        std::string mark;
        std::string bytes;
        Meshes meshes;
    };
    const std::vector<Input> inputs{
        {"(a)", "5238\n5239\n5339\n", {"5238", "5239", "5339"}},
        {"(b)", "5339\n", {"5339"}},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const TempDir tmp;
        const std::string path = tmp.sub("a.meshset");
        write_file(path, input.bytes);
        Meshes meshes;
        const Captured got = run_captured([&] { meshes = read_meshset(path, 4); });
        EXPECT_EQ(meshes, input.meshes);
        expect_quiet(got);
    }
}

TEST(AnalyzeTerrainWindow, Ut009) {  // trace: UT-analyze_terrain_window-009
    struct Input {
        std::string mark;
        std::string bytes;
        std::string detail;
    };
    const std::string not_code = " 行目が 4 桁のメッシュコードでない: ";
    const std::string not_ascending = "2 行目のコードが前の行より大きくない（昇順でないか、重なっている）: 5339";
    const std::string bom = "\xEF\xBB\xBF";
    const std::vector<Input> inputs{
        {"(a)", "", "行が無い"},
        {"(b)", "5339", "1 行目（最後の行）が改行（LF）で終わっていない: 5339"},
        {"(c)", "5339\r\n", "1 行目の行末に CR がある: 5339"},
        {"(d)", bom + "5339\n", "1" + not_code + bom + "5339"},
        {"(e)", "5339\n\n5340\n", "2" + not_code},
        {"(f)", "5339\n5339\n", not_ascending},
        {"(g)", "5340\n5339\n", not_ascending},
        {"(h)", "5339 \n", "1" + not_code + "5339 "},
        {"(i)", "53390\n", "1" + not_code + "53390"},
    };
    ASSERT_EQ(inputs.size(), 9U);
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const TempDir tmp;
        const std::string path = tmp.sub("a.meshset");
        write_file(path, input.bytes);
        const Captured got = run_captured([&] { read_meshset(path, 4); });
        expect_stopped(got, ms2(path, input.detail, 4));
    }
}

TEST(AnalyzeTerrainWindow, Ut010) {  // trace: UT-analyze_terrain_window-010
    for (const char input : {'a', 'b'}) {
        for (const int n : {4, 5, 6}) {
            SCOPED_TRACE(std::string("(") + input + ") n = " + std::to_string(n));
            const TempDir tmp;
            const std::string path = input == 'a' ? tmp.sub("none.meshset") : tmp.path;
            const std::string reason = input == 'a' ? "No such file or directory" : "Is a directory";
            const Captured got = run_captured([&] { read_meshset(path, n); });
            expect_stopped(got, ms1(path, reason, n));
        }
    }
}

TEST(AnalyzeTerrainWindow, Ut011) {  // trace: UT-analyze_terrain_window-011
    const TempDir tmp;
    const std::string csv_dir = make_csv_dir(tmp);
    write_files_011(csv_dir);
    const PatternCover got = is_pattern_covered(csv_dir, "5135", {"5135", "5136"}, 4);
    EXPECT_TRUE(got.covered);
    EXPECT_EQ(got.meshset_path, csv_dir + "/3-5236.meshset");
}

TEST(AnalyzeTerrainWindow, Ut012) {  // trace: UT-analyze_terrain_window-012
    const TempDir tmp;
    const std::string csv_dir = make_csv_dir(tmp);
    write_files_011(csv_dir);
    for (const char* name : {"4-5136-NW.meshset", "3-5135.meshset.tmp", "7-5135-NW.meshset", "4-5135-N.meshset",
                             "3-513.meshset", "5135.meshset", "4-5135-nw.meshset"}) {
        write_file(csv_dir + "/" + name, "x\n");
    }
    ASSERT_TRUE(fs::create_directory(csv_dir + "/sub"));
    PatternCover cover;
    const Captured got = run_captured([&] { cover = is_pattern_covered(csv_dir, "5135", {"5135", "5136"}, 4); });
    EXPECT_TRUE(cover.covered);
    EXPECT_EQ(cover.meshset_path, csv_dir + "/3-5236.meshset");
    expect_quiet(got);
}

TEST(AnalyzeTerrainWindow, Ut013) {  // trace: UT-analyze_terrain_window-013
    for (const char input : {'a', 'b'}) {
        SCOPED_TRACE(std::string("(") + input + ")");
        const TempDir tmp;
        std::string csv_dir = tmp.sub("none");
        Meshes window{"5135"};
        if (input == 'a') {
            csv_dir = make_csv_dir(tmp);
            write_files_011(csv_dir);
            window = {"5135", "5137"};
        }
        PatternCover cover{true, "x"};
        const Captured got = run_captured([&] { cover = is_pattern_covered(csv_dir, "5135", window, 4); });
        EXPECT_FALSE(cover.covered);
        EXPECT_EQ(cover.meshset_path, "");
        expect_quiet(got);
    }
}

TEST(AnalyzeTerrainWindow, Ut014) {  // trace: UT-analyze_terrain_window-014
    const TempDir tmp;
    const std::string csv_dir = make_csv_dir(tmp);
    write_files_011(csv_dir);
    write_file(csv_dir + "/6-5135-SW.meshset", "5135\n5134\n");
    const Captured got = run_captured([&] { is_pattern_covered(csv_dir, "5135", {"5135", "5136"}, 5); });
    expect_stopped(got, ms2(csv_dir + "/6-5135-SW.meshset",
                            "2 行目のコードが前の行より大きくない（昇順でないか、重なっている）: 5134", 5));
}

TEST(AnalyzeTerrainWindow, Ut015) {  // trace: UT-analyze_terrain_window-015
    const TempDir tmp;
    const std::string csv_dir = make_csv_dir(tmp);
    ASSERT_TRUE(fs::create_directory(csv_dir + "/3-5300.meshset"));
    const Captured got = run_captured([&] { is_pattern_covered(csv_dir, "5135", {"5135"}, 4); });
    expect_stopped(got, ms1(csv_dir + "/3-5300.meshset", "Is a directory", 4));
}

TEST(AnalyzeTerrainWindow, Ut016) {  // trace: UT-analyze_terrain_window-016
    const TempDir tmp;
    const std::string csv_dir = tmp.sub("plain");
    write_file(csv_dir, "");
    const Captured got = run_captured([&] { is_pattern_covered(csv_dir, "5135", {"5135"}, 4); });
    expect_stopped(got, ms3(csv_dir, "Not a directory", 4));
}

TEST(AnalyzeTerrainWindow, Ut017) {  // trace: UT-analyze_terrain_window-017
    {
        SCOPED_TRACE("(a)");
        expect_invalid_argument([] { is_pattern_covered("", "5135", {"5135"}, 4); });
    }
    {
        SCOPED_TRACE("(b)");
        const TempDir tmp;
        expect_invalid_argument([&] { is_pattern_covered(tmp.path + "/", "5135", {"5135"}, 4); });
    }
    {
        SCOPED_TRACE("(c)");
        const TempDir tmp;
        expect_invalid_argument([&] { is_pattern_covered(tmp.path, "51a5", {"5135"}, 4); });
    }
    {
        SCOPED_TRACE("(d)");
        const TempDir tmp;
        expect_invalid_argument([&] { is_pattern_covered(tmp.path, "5135", {}, 4); });
    }
    {
        SCOPED_TRACE("(e)");
        const TempDir tmp;
        expect_invalid_argument([&] { is_pattern_covered(tmp.path, "5135", {"5135"}, 3); });
    }
}

TEST(AnalyzeTerrainWindow, Ut018) {  // trace: UT-analyze_terrain_window-018
    // 2.4 の表 4（4934 は z15 の x が 28580〜28671、z14 の x が 14290〜14335。5235 は z15 の北西が 28672, 12942）
    const TempDir tmp;
    const std::string tiles_dir = make_tiles_dir(tmp);
    put_tile(tiles_dir, "dem5b_png", 15, 28672, 12942);
    put_tile(tiles_dir, "dem5a_png", 15, 28672, 13162);
    put_tile(tiles_dir, "dem_png", 14, 14336, 6581);
    const Captured got = run_captured([&] { check_mesh_tiles({"4934", "5235"}, tiles_dir, false); });
    expect_stopped(got, tt1("4934"));
}

TEST(AnalyzeTerrainWindow, Ut019) {  // trace: UT-analyze_terrain_window-019
    // 2.4 の表 4（4934 は z15 が x 28580〜28671・y 13162〜13235、z14 が x 14290〜14335・y 6581〜6617）
    for (const char input : {'a', 'b', 'c', 'd'}) {
        SCOPED_TRACE(std::string("(") + input + ")");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        if (input == 'a') {
            put_tile(tiles_dir, "dem5c_png", 15, 28671, 13235);
        } else if (input == 'b' || input == 'c') {
            put_tile(tiles_dir, "dem_png", 14, 14335, 6617);
        } else {
            ASSERT_TRUE(fs::create_directories(tile_path(tiles_dir, "dem5a_png", 15, 28580, 13162)));
        }
        const Captured got = run_captured([&] { check_mesh_tiles({"4934"}, tiles_dir, input == 'c'); });
        expect_quiet(got);
    }
}

TEST(AnalyzeTerrainWindow, Ut020) {  // trace: UT-analyze_terrain_window-020
    struct Input {
        std::string mark;
        std::size_t k;
        bool check_dem10b;
        std::string message;  // 空なら止まらない
    };
    const std::string head = "4934（DEM5 のタイルがある位置 100、うち DEM10b のタイルが無い位置 ";
    const std::string tiles_head = "DEM10b のタイルが無い先頭のタイル: ";
    const std::vector<Input> inputs{
        {"(a)", 1, true, ""},
        {"(b)", 2, true, tt2(entry_4934)},
        {"(c)", 6, true,
         tt2(head + "6、6.000%、" + tiles_head +
             "14/14290/6581 14/14291/6581 14/14292/6581 14/14293/6581 14/14294/6581）")},
        {"(d)", 2, false, ""},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        put_4934(tiles_dir, input.k);
        const Captured got = run_captured([&] { check_mesh_tiles({"4934"}, tiles_dir, input.check_dem10b); });
        if (input.message.empty()) {
            expect_quiet(got);
        } else {
            expect_stopped(got, input.message);
        }
    }
    {
        SCOPED_TRACE("(e)");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        int positions = 0;
        for (const int y : {13162, 13163}) {
            for (int x = 28580; x <= 28629; ++x) {
                put_tile(tiles_dir, "dem5a_png", 15, x, y);
                ++positions;
            }
        }
        ASSERT_EQ(positions, 100);
        int parents = 0;
        for (int x = 14291; x <= 14314; ++x) {
            put_tile(tiles_dir, "dem_png", 14, x, 6581);
            ++parents;
        }
        ASSERT_EQ(parents, 24);
        const Captured got = run_captured([&] { check_mesh_tiles({"4934"}, tiles_dir, true); });
        expect_stopped(got, tt2(head + "4、4.000%、" + tiles_head + "14/14290/6581）"));
    }
}

TEST(AnalyzeTerrainWindow, Ut021) {  // trace: UT-analyze_terrain_window-021
    {
        SCOPED_TRACE("(a)");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        put_5235(tiles_dir);
        const Captured got = run_captured([&] { check_mesh_tiles({"4934", "5235"}, tiles_dir, true); });
        expect_stopped(got, tt1("4934"));
    }
    {
        SCOPED_TRACE("(b)");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        put_4934(tiles_dir, 2);
        const Captured got = run_captured([&] { check_mesh_tiles({"4934", "5235"}, tiles_dir, true); });
        expect_stopped(got, tt1("5235"));
    }
}

TEST(AnalyzeTerrainWindow, Ut022) {  // trace: UT-analyze_terrain_window-022
    const TempDir tmp;
    const std::string tiles_dir = make_tiles_dir(tmp);
    put_4934(tiles_dir, 2);
    put_5235(tiles_dir);
    const Captured got = run_captured([&] { check_mesh_tiles({"4934", "5235"}, tiles_dir, true); });
    expect_stopped(got, tt2(entry_4934 +
                            "、5235（DEM5 のタイルがある位置 100、うち DEM10b のタイルが無い位置 2、2.000%、"
                            "DEM10b のタイルが無い先頭のタイル: 14/14336/6471 14/14337/6471）"));
}

TEST(AnalyzeTerrainWindow, Ut023) {  // trace: UT-analyze_terrain_window-023
    {
        SCOPED_TRACE("(a)");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        expect_invalid_argument([&] { check_mesh_tiles({"53a9"}, tiles_dir, false); });
    }
    {
        SCOPED_TRACE("(b)");
        expect_invalid_argument([] { check_mesh_tiles({"4934"}, "", false); });
    }
    {
        SCOPED_TRACE("(c)");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        expect_invalid_argument([&] { check_mesh_tiles({"4934"}, tiles_dir + "/", false); });
    }
    {
        SCOPED_TRACE("(d)");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        expect_invalid_argument([&] { check_mesh_tiles({"5380"}, tiles_dir, false); });
    }
    {
        SCOPED_TRACE("(e)");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        expect_invalid_argument([&] { check_mesh_tiles({"5379"}, tiles_dir, false); });
    }
}

TEST(AnalyzeTerrainWindow, Ut024) {  // trace: UT-analyze_terrain_window-024
    const TempDir tmp;
    const std::string tiles_dir = make_tiles_dir(tmp);
    put_tile(tiles_dir, "dem5a_png", 15, 32585, 12867);
    const Captured got = run_captured([&] { check_mesh_tiles({"5378"}, tiles_dir, false); });
    expect_quiet(got);
}

TEST(AnalyzeTerrainWindow, Ut025) {  // trace: UT-analyze_terrain_window-025
    // 4934 の DEM10b のタイル 53 枚（y・x の昇順）。先頭の 4 枚が S1〜S4
    std::vector<Position> parents;
    for (int x = 14290; x <= 14335; ++x) {
        parents.push_back({x, 6581});
    }
    for (int x = 14290; x <= 14296; ++x) {
        parents.push_back({x, 6582});
    }
    ASSERT_EQ(parents.size(), 53U);
    struct Input {
        std::string mark;
        int excluded;         // DEM10b から除く先頭の枚数
        std::string message;  // 空なら止まらない
    };
    const std::vector<Input> inputs{
        {"(a)", 2, ""},
        {"(b)", 3,
         tt2("4934（DEM5 のタイルがある位置 200、うち DEM10b のタイルが無い位置 3、1.500%、"
             "DEM10b のタイルが無い先頭のタイル: 14/14290/6581 14/14291/6581 14/14292/6581）")},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        int positions = 0;
        for (std::size_t i = 0; i < parents.size(); ++i) {
            const int x = 2 * parents[i].x;
            const int y = 2 * parents[i].y;
            put_tile(tiles_dir, "dem5a_png", 15, x, y);
            ++positions;
            if (i >= 4) {
                put_tile(tiles_dir, "dem5a_png", 15, x + 1, y);
                put_tile(tiles_dir, "dem5a_png", 15, x, y + 1);
                put_tile(tiles_dir, "dem5a_png", 15, x + 1, y + 1);
                positions += 3;
            }
        }
        ASSERT_EQ(positions, 200);
        int present = 0;
        for (int y = 6581; y <= 6617; ++y) {
            for (int x = 14290; x <= 14335; ++x) {
                if (y == 6581 && x < 14290 + input.excluded) {
                    continue;
                }
                put_tile(tiles_dir, "dem_png", 14, x, y);
                ++present;
            }
        }
        ASSERT_EQ(present, 1702 - input.excluded);
        const Captured got = run_captured([&] { check_mesh_tiles({"4934"}, tiles_dir, true); });
        if (input.message.empty()) {
            expect_quiet(got);
        } else {
            expect_stopped(got, input.message);
        }
    }
    {
        SCOPED_TRACE("(c)");
        const TempDir tmp;
        const std::string tiles_dir = make_tiles_dir(tmp);
        put_tile(tiles_dir, "dem_png", 14, 14290, 6581);
        const Captured got = run_captured([&] { check_mesh_tiles({"4934"}, tiles_dir, true); });
        expect_quiet(got);
    }
}

TEST(AnalyzeTerrainWindow, Ut026) {  // trace: UT-analyze_terrain_window-026
    if (geteuid() == 0) {
        GTEST_SKIP() << "root では権限で stat を失敗させられない";
    }
    const TempDir tmp;
    const std::string tiles_dir = make_tiles_dir(tmp);
    const std::string locked = tiles_dir + "/dem5a_png/15";
    ASSERT_TRUE(fs::create_directories(locked));
    const RestoreMode restore{locked};
    ASSERT_EQ(chmod(locked.c_str(), 0000), 0);
    const Captured got = run_captured([&] { check_mesh_tiles({"4934"}, tiles_dir, false); });
    expect_quiet(got);
}

TEST(AnalyzeTerrainWindow, Ut027) {  // trace: UT-analyze_terrain_window-027
    const std::string name = "3-5339.meshset";
    const std::string content = "5339\n";
    for (const char input : {'a', 'b'}) {
        SCOPED_TRACE(std::string("(") + input + ")");
        const TempDir tmp;
        const std::string config_path = tmp.sub("config.ini");
        write_file(config_path,
                   "[paths]\ndata_dir = " + tmp.sub("data") + "\nlog_dir = " + tmp.sub("log") + "\n");
        const std::string path = tmp.sub(name);
        if (input == 'a') {
            ASSERT_EQ(mkfifo(path.c_str(), 0600), 0);
        } else {
            ASSERT_TRUE(fs::create_directory(tmp.sub("real")));
            write_file(tmp.sub("real/" + name), content);
            fs::create_symlink(tmp.sub("real/" + name), path);
        }

        const ChildResult got = run_child(config_path, [&] {
            const Meshes meshes = read_meshset(path, 4);
            write_return_values(Strings(meshes.begin(), meshes.end()));
        });

        ASSERT_EQ(got.failure, "") << got.err;
        ASSERT_TRUE(WIFEXITED(got.status)) << got.status;

        // 標準出力を \n のバイトでだけ行に分ける（start_log の L1〜L3 は照らし合わせに含めない）
        Strings returned;
        Strings marks;
        std::size_t start = 0;
        for (std::size_t end = got.out.find('\n'); end != std::string::npos; end = got.out.find('\n', start)) {
            const std::string line = got.out.substr(start, end - start);
            start = end + 1;
            if (line.starts_with("RETURN_VALUE ") || line.starts_with("RETURN_END ")) {
                returned.push_back(line);
            }
            if (line.starts_with("EXITREQUEST_CODE ")) {
                marks.push_back(line);
            }
        }
        EXPECT_FALSE(got.out.substr(start).starts_with("RETURN_")) << got.out.substr(start);

        if (input == 'a') {
            EXPECT_EQ(WEXITSTATUS(got.status), 1);
            EXPECT_EQ(got.err, ms1(path, "通常のファイルでない", 4));
            EXPECT_EQ(returned, Strings{});
            EXPECT_EQ(marks, Strings{"EXITREQUEST_CODE 1"});
        } else {
            EXPECT_EQ(WEXITSTATUS(got.status), EXIT_OK);
            EXPECT_EQ(got.err, "");
            EXPECT_EQ(returned, (Strings{"RETURN_VALUE 5339", "RETURN_END 1"}));
            EXPECT_EQ(marks, Strings{});
        }
    }
}

TEST(AnalyzeTerrainWindow, Ut028) {  // trace: UT-analyze_terrain_window-028
    struct Input {
        std::string mark;
        std::string name;
        int n;
    };
    const std::vector<Input> inputs{
        {"(a)", "3-5339.meshset", 3},
        {"(b)", "3-5339.meshset", 7},
        {"(c)", "3-5338.meshset", 3},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const TempDir tmp;
        write_file(tmp.sub("3-5339.meshset"), "5339\n");
        expect_invalid_argument([&] { read_meshset(tmp.sub(input.name), input.n); });
    }
}

TEST(AnalyzeTerrainWindow, Ut029) {  // trace: UT-analyze_terrain_window-029
    Meshes meshes;
    const Captured got = run_captured([&] { meshes = normal_window("5339", {"5238", "5440", "6841"}); });
    EXPECT_EQ(meshes.size(), 2U);
    EXPECT_EQ(meshes, (Meshes{"5238", "5440"}));
    expect_quiet(got);
}

TEST(AnalyzeTerrainWindow, Ut030) {  // trace: UT-analyze_terrain_window-030
    const TempDir tmp;
    const std::string tiles_dir = make_tiles_dir(tmp);
    const Captured got = run_captured([&] { check_mesh_tiles({"5235", "4934"}, tiles_dir, false); });
    expect_stopped(got, tt1("4934、5235"));
}

}  // namespace
