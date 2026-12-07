#include "common.hpp"
#include "target.hpp"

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
#include <map>
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>
#include <tuple>
#include <utility>
#include <vector>

namespace {

using namespace std::string_literals;
namespace fs = std::filesystem;
using Strings = std::vector<std::string>;

// ---- 一時のディレクトリとファイル ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_target_XXXXXX").string();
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

// ---- 同じプロセス（UT 6.2 の準備） ----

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

// ---- メッセージの 2 行（LLD 6.2.4 の文面の写し） ----

std::string error_lines(const std::string& what, const std::string& action) {
    return "ERROR: " + what + "\n対処: " + action + "\n";
}

const std::string redo_n4 =
    "scripts/run_pipeline.sh --phase 2 を起動し直して、このリストを作り直す"
    "（設定ファイルを指定して起動したときは、同じ --config を付ける）";
const std::string redo_n5 =
    "scripts/run_pipeline.sh --phase 3 --n 4 を起動し直して、このリストを作り直す"
    "（設定ファイルを指定して起動したときは、同じ --config を付ける）";
const std::string redo_n6 =
    "scripts/run_pipeline.sh --phase 3 --n 5 を起動し直して、このリストを作り直す"
    "（設定ファイルを指定して起動したときは、同じ --config を付ける）";

std::string up1(const std::string& path, const std::string& reason, const std::string& redo) {
    return error_lines("コル未確定ピーク座標リストを読めない: " + path + ": " + reason, redo);
}

std::string up2(const std::string& path, const std::string& detail) {
    return error_lines("コル未確定ピーク座標リストの書式が違う: " + path + ": " + detail, redo_n4);
}

std::string up3(int count, const std::string& peaks) {
    return error_lines(
        "所属メッシュが解析の対象でない対象ピークがある: " + std::to_string(count) + " 件: " + peaks,
        "日本全土1次メッシュコードリストか北方領土除外メッシュリストを、このリストを作った後に変えたか、"
        "リストを手で書き換えたときに起きる。設定ファイルの data_dir の下の results/csv/ の中を消してから、"
        "scripts/run_pipeline.sh を --phase を付けずに起動し、フェーズ2 から通しでやり直す"
        "（設定ファイルを指定して起動したときは、同じ --config を付ける）");
}

// ---- 返り値を比べる形（公開の型は比較の演算子を持たない） ----

std::vector<std::pair<std::string, bool>> skipped_of(const TargetMeshes& meshes) {
    std::vector<std::pair<std::string, bool>> out;
    for (const SkippedMesh& mesh : meshes.skipped) {
        out.emplace_back(mesh.code, mesh.excluded);
    }
    return out;
}

using Texts = std::vector<std::pair<std::string, std::string>>;

Texts texts_of(const std::vector<UnresolvedPeak>& peaks) {
    Texts out;
    for (const UnresolvedPeak& peak : peaks) {
        out.emplace_back(peak.lat_text, peak.lon_text);
    }
    return out;
}

// ---- UT 005 のリスト ----

const std::string list_005 = "peak_lat,peak_lon\n35.12345678,139.12345678\n-0.50000000,+140.5\n";

void expect_result_005(const std::vector<UnresolvedPeak>& peaks) {
    ASSERT_EQ(peaks.size(), 2U);
    EXPECT_EQ(peaks[0].lat_text, "35.12345678");
    EXPECT_EQ(peaks[0].lon_text, "139.12345678");
    EXPECT_EQ(peaks[0].lat, 35.12345678);
    EXPECT_EQ(peaks[0].lon, 139.12345678);
    EXPECT_EQ(peaks[1].lat_text, "-0.50000000");
    EXPECT_EQ(peaks[1].lon_text, "+140.5");
    EXPECT_EQ(peaks[1].lat, -0.5);
    EXPECT_EQ(peaks[1].lon, 140.5);
}

// bytes をリストのファイルに書いて n = 4 で読み、UP2（detail）で止まることを確かめる
void expect_up2(const std::string& bytes, const std::string& detail) {
    const TempDir tmp;
    const std::string path = tmp.sub("list.csv");
    write_file(path, bytes);
    const Captured got = run_captured([&] { read_unresolved_peaks(path, 4); });
    expect_stopped(got, up2(path, detail));
}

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

TEST(AnalyzeTerrainTarget, Ut001) {  // trace: UT-analyze_terrain_target-001
    TargetMeshes got;
    const Captured captured = run_captured([&] {
        got = select_target_meshes({"5339", "5340", "6841", "6842"}, {"6841", "6848"}, false, {});
    });
    EXPECT_EQ(got.targets, (Strings{"5339", "5340", "6842"}));
    EXPECT_TRUE(got.skipped.empty());
    EXPECT_EQ(got.not_targeted, Strings{"6841"});
    expect_quiet(captured);
}

TEST(AnalyzeTerrainTarget, Ut002) {  // trace: UT-analyze_terrain_target-002
    const TargetMeshes got = select_target_meshes({"5339", "5340", "6841", "6842"}, {"6841", "6848"}, true,
                                                  {"1234", "5339", "6841", "6848"});
    EXPECT_EQ(got.targets, Strings{"5339"});
    EXPECT_EQ(skipped_of(got),
              (std::vector<std::pair<std::string, bool>>{{"1234", false}, {"6841", true}, {"6848", false}}));
    EXPECT_EQ(got.not_targeted, Strings{"6841"});
}

TEST(AnalyzeTerrainTarget, Ut003) {  // trace: UT-analyze_terrain_target-003
    TargetMeshes got;
    const Captured captured = run_captured([&] {
        got = select_target_meshes({"5339", "5340", "6841", "6842"}, {"6841", "6848"}, true, {"1234", "6841"});
    });
    EXPECT_EQ(captured.exits, 0);
    EXPECT_TRUE(got.targets.empty());
    EXPECT_EQ(got.skipped.size(), 2U);
    EXPECT_EQ(got.not_targeted, Strings{"6841"});
}

TEST(AnalyzeTerrainTarget, Ut004) {  // trace: UT-analyze_terrain_target-004
    const auto expect_invalid_argument = [](const std::function<void()>& call) {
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
    };
    {
        SCOPED_TRACE("(a)");
        expect_invalid_argument([] { select_target_meshes({"5339"}, {}, false, {"5339"}); });
    }
    for (const auto& [mark, n] : std::vector<std::pair<std::string, int>>{{"(b)", 3}, {"(c)", 7}}) {
        SCOPED_TRACE(mark);
        const TempDir tmp;
        const std::string path = tmp.sub("list.csv");
        write_file(path, list_005);
        expect_invalid_argument([&] { read_unresolved_peaks(path, n); });
    }
}

TEST(AnalyzeTerrainTarget, Ut005) {  // trace: UT-analyze_terrain_target-005
    const TempDir tmp;
    const std::string path = tmp.sub("list.csv");
    write_file(path, list_005);
    expect_result_005(read_unresolved_peaks(path, 4));
}

TEST(AnalyzeTerrainTarget, Ut006) {  // trace: UT-analyze_terrain_target-006
    const std::string crlf_005 =
        "peak_lat,peak_lon\r\n35.12345678,139.12345678\r\n-0.50000000,+140.5\r\n";
    const std::vector<std::pair<char, std::string>> inputs = {
        {'a', crlf_005},
        {'b', "\xEF\xBB\xBF" + list_005},
        {'c', "foo,peak_lon,peak_lat\nx,139.5,35.5\n"},
        {'d', "peak_lat,peak_lon\n\n35.5,139.5\n\n36.0,140.0\n\n"},
        {'e', "peak_lat,peak_lon\n35.5,139.5\n36.0,140.0\n35.50,139.500\n"},
        {'f', "peak_lat,peak_lon\n"},
        {'g', list_005.substr(0, list_005.size() - 1)},
        {'h', "peak_lat,peak_lon\n-0.0,139.5\n0.0,139.5\n"},
        {'i', "peak_lat,peak_lon,foo\n35.5,139.5,\n"},
        {'j', "peak_lat,peak_lon\r\n\r\n35.5,139.5\r\n"},
    };
    ASSERT_EQ(inputs.size(), 10U);
    for (const auto& [mark, bytes] : inputs) {
        SCOPED_TRACE(std::string("(") + mark + ")");
        const TempDir tmp;
        const std::string path = tmp.sub("list.csv");
        write_file(path, bytes);
        std::vector<UnresolvedPeak> got;
        const Captured captured = run_captured([&] { got = read_unresolved_peaks(path, 4); });
        expect_quiet(captured);
        switch (mark) {
        case 'a':
        case 'b':
        case 'g':
            expect_result_005(got);
            break;
        case 'c':
            ASSERT_EQ(got.size(), 1U);
            EXPECT_EQ(got[0].lat, 35.5);
            EXPECT_EQ(got[0].lon, 139.5);
            break;
        case 'd':
            EXPECT_EQ(texts_of(got), (Texts{{"35.5", "139.5"}, {"36.0", "140.0"}}));
            break;
        case 'e':
            ASSERT_EQ(got.size(), 2U);
            EXPECT_EQ(got[0].lat_text, "35.5");
            EXPECT_EQ(got[0].lon_text, "139.5");
            break;
        case 'f':
            EXPECT_TRUE(got.empty());
            break;
        case 'h':
            ASSERT_EQ(got.size(), 1U);
            EXPECT_EQ(got[0].lat_text, "-0.0");
            break;
        default:  // (i)・(j)
            EXPECT_EQ(got.size(), 1U);
            break;
        }
    }
}

TEST(AnalyzeTerrainTarget, Ut007) {  // trace: UT-analyze_terrain_target-007
    const std::string no_header = "見出しの行が無い";
    const std::string no_columns = "見出しの行に peak_lat と peak_lon の列が 1 つずつ無い: ";
    const std::vector<std::pair<std::string, std::string>> inputs = {
        {"", no_header},
        {"\npeak_lat,peak_lon\n", no_header},
        {"lat,lon\n", no_columns + "lat,lon"},
        {"peak_lat,peak_lon,peak_lat\n", no_columns + "peak_lat,peak_lon,peak_lat"},
        {"\"peak_lat\",\"peak_lon\"\n", no_columns + "\"peak_lat\",\"peak_lon\""},
        {"\xEF\xBB\xBF", no_header},
        {"peak_lat ,peak_lon\n", no_columns + "peak_lat ,peak_lon"},
    };
    ASSERT_EQ(inputs.size(), 7U);
    char mark = 'a';
    for (const auto& [bytes, detail] : inputs) {
        SCOPED_TRACE(std::string("(") + mark++ + ")");
        expect_up2(bytes, detail);
    }
}

TEST(AnalyzeTerrainTarget, Ut008) {  // trace: UT-analyze_terrain_target-008
    const std::string head = "peak_lat,peak_lon\n35.5,139.5\n";
    const std::string unreadable = "3 行目の peak_lat か peak_lon が数として読めない: ";
    const Strings values = {
        "1e5", "35.", ".5", "NaN", "inf", " 35.0", "\xEF\xBC\x93\xEF\xBC\x95", "", "\"35.0\"",
        "1" + std::string(400, '0'), "--5",
    };
    ASSERT_EQ(values.size(), 11U);  // (a)〜(k)
    char mark = 'a';
    for (const std::string& value : values) {
        SCOPED_TRACE(std::string("(") + mark++ + ")");
        const std::string line = value + ",139.5";
        expect_up2(head + line + "\n", unreadable + line);
    }
    {
        SCOPED_TRACE("(l)");
        expect_up2(head + "35.5,139.5,1\n", "3 行目の列の数が見出しの行と違う: 35.5,139.5,1");
    }
    {
        SCOPED_TRACE("(m)");
        expect_up2(head + "x,139.5\n36.0,140.0\ny,139.5\n", unreadable + "x,139.5");
    }
    {
        SCOPED_TRACE("(n)");
        expect_up2(head + "35.0 ,139.5\n", unreadable + "35.0 ,139.5");
    }
}

TEST(AnalyzeTerrainTarget, Ut009) {  // trace: UT-analyze_terrain_target-009
    for (const char mark : {'a', 'b'}) {
        SCOPED_TRACE(std::string("(") + mark + ")");
        const TempDir tmp;
        const std::string path = mark == 'a' ? tmp.sub("missing.csv") : tmp.path;
        const std::string reason = mark == 'a' ? "No such file or directory" : "Is a directory";
        const Captured got = run_captured([&] { read_unresolved_peaks(path, 4); });
        expect_stopped(got, up1(path, reason, redo_n4));
    }
}

TEST(AnalyzeTerrainTarget, Ut010) {  // trace: UT-analyze_terrain_target-010
    for (const auto& [n, redo] : std::vector<std::pair<int, std::string>>{{5, redo_n5}, {6, redo_n6}}) {
        SCOPED_TRACE("n = " + std::to_string(n));
        const TempDir tmp;
        const std::string path = tmp.sub("missing.csv");
        const Captured got = run_captured([&] { read_unresolved_peaks(path, n); });
        expect_stopped(got, up1(path, "No such file or directory", redo));
    }
}

TEST(AnalyzeTerrainTarget, Ut011) {  // trace: UT-analyze_terrain_target-011
    // 2.4 の表 6（3〜5 行目と 2 行目）
    const std::vector<UnresolvedPeak> peaks = {
        {"34.99999777", "134.99997854", 34.99999777, 134.99997854},
        {"34.99999777", "135.00002146", 34.99999777, 135.00002146},
        {"35.0", "135.0", 35.0, 135.0},
        {"36.00465613", "139.99880075", 36.00465613, 139.99880075},
    };
    const PeakGroups groups = group_peaks_by_mesh(peaks, {"5234", "5235", "5439"}, {});

    Strings keys;
    for (const auto& [code, group] : groups) {
        keys.push_back(code);
    }
    ASSERT_EQ(keys, (Strings{"5234", "5235", "5439"}));
    ASSERT_EQ(groups.at("5234").size(), 1U);
    ASSERT_EQ(groups.at("5235").size(), 2U);
    ASSERT_EQ(groups.at("5439").size(), 1U);

    const auto expect_target = [](const TargetPeak& got, const UnresolvedPeak& peak, const Z15Pixel& pixel) {
        EXPECT_EQ(got.peak.lat_text, peak.lat_text);
        EXPECT_EQ(got.peak.lon_text, peak.lon_text);
        EXPECT_EQ(got.peak.lat, peak.lat);
        EXPECT_EQ(got.peak.lon, peak.lon);
        EXPECT_EQ(got.pixel.gx, pixel.gx);
        EXPECT_EQ(got.pixel.gy, pixel.gy);
    };
    expect_target(groups.at("5234")[0], peaks[0], {7340031, 3322709});
    expect_target(groups.at("5235")[0], peaks[1], {7340032, 3322709});
    expect_target(groups.at("5235")[1], peaks[2], {7340032, 3322709});
    expect_target(groups.at("5439")[0], peaks[3], {7456512, 3293952});
}

TEST(AnalyzeTerrainTarget, Ut012) {  // trace: UT-analyze_terrain_target-012
    const std::vector<UnresolvedPeak> peaks = {
        {"35.0", "135.0", 35.0, 135.0},
        {"35.5", "139.5", 35.5, 139.5},
        {"45.5", "141.5", 45.5, 141.5},
        {"-10.0", "139.0", -10.0, 139.0},
    };
    const Captured got = run_captured([&] { group_peaks_by_mesh(peaks, {"5235", "6841"}, {"6841"}); });
    expect_stopped(got, up3(3,
                            "35.5,139.5（5339、日本全土1次メッシュコードリストに無い）、"
                            "45.5,141.5（6841、北方領土除外メッシュ）、"
                            "-10.0,139.0（1 次メッシュの範囲の外）"));
}

TEST(AnalyzeTerrainTarget, Ut013) {  // trace: UT-analyze_terrain_target-013
    for (const auto& [mark, lon_text, lon] : {std::tuple{"(a)", "180.5", 180.5}, std::tuple{"(b)", "180.0", 180.0}}) {
        SCOPED_TRACE(mark);
        const std::vector<UnresolvedPeak> peaks = {
            {"35.0", "135.0", 35.0, 135.0},
            {"35.5", lon_text, 35.5, lon},
        };
        const Captured got = run_captured([&] { group_peaks_by_mesh(peaks, {"5235", "5380"}, {}); });
        expect_stopped(got, up3(1, "35.5,"s + lon_text + "（5380、経度が 180 以上で 1 次メッシュの範囲の外）"));
    }
}

TEST(AnalyzeTerrainTarget, Ut014) {  // trace: UT-analyze_terrain_target-014
    PeakGroups groups;
    const Captured got = run_captured([&] { groups = group_peaks_by_mesh({}, {"5235"}, {}); });
    EXPECT_TRUE(groups.empty());
    expect_quiet(got);
}

TEST(AnalyzeTerrainTarget, Ut015) {  // trace: UT-analyze_terrain_target-015
    const std::string name = "key_col_unresolved_peaks-3.csv";
    const std::string content = "peak_lat,peak_lon\n35.5,139.5\n";
    // (a) の (権限) は root では飛ばす。ほかの入力を先に行うため最後に置く
    for (const char input : {'b', 'c', 'a'}) {
        if (input == 'a' && geteuid() == 0) {
            GTEST_SKIP() << "(a) は root では確かめられない";
        }
        SCOPED_TRACE(std::string("(") + input + ")");
        const TempDir tmp;
        const std::string config_path = tmp.sub("config.ini");
        write_file(config_path,
                   "[paths]\ndata_dir = " + tmp.sub("data") + "\nlog_dir = " + tmp.sub("log") + "\n");
        std::string path = tmp.sub(name);
        std::string reason;
        if (input == 'a') {
            ASSERT_TRUE(fs::create_directory(tmp.sub("locked")));
            path = tmp.sub("locked/" + name);
            write_file(path, content);
            ASSERT_EQ(chmod(tmp.sub("locked").c_str(), 0000), 0);
            reason = "Permission denied";
        } else if (input == 'b') {
            ASSERT_EQ(mkfifo(path.c_str(), 0600), 0);
            reason = "通常のファイルでない";
        } else {
            ASSERT_TRUE(fs::create_directory(tmp.sub("real")));
            write_file(tmp.sub("real/" + name), content);
            fs::create_symlink(tmp.sub("real/" + name), path);
        }

        const ChildResult got = run_child(config_path, [&] {
            const std::vector<UnresolvedPeak> peaks = read_unresolved_peaks(path, 4);
            Strings values;
            for (const UnresolvedPeak& peak : peaks) {
                values.push_back(peak.lat_text + " " + peak.lon_text);
            }
            write_return_values(values);
        });
        if (input == 'a') {
            chmod(tmp.sub("locked").c_str(), 0755);
        }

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

        if (input == 'c') {
            EXPECT_EQ(WEXITSTATUS(got.status), EXIT_OK);
            EXPECT_EQ(got.err, "");
            EXPECT_EQ(returned, (Strings{"RETURN_VALUE 35.5 139.5", "RETURN_END 1"}));
            EXPECT_EQ(marks, Strings{});
            continue;
        }
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        EXPECT_EQ(got.err, up1(path, reason, redo_n4));
        EXPECT_EQ(returned, Strings{});
        EXPECT_EQ(marks, Strings{"EXITREQUEST_CODE 1"});
    }
}

}  // namespace
