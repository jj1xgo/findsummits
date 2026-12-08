#include "launch.hpp"

#include "common.hpp"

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

namespace fs = std::filesystem;
using MeshSet = std::set<std::string>;
using Argv = std::vector<std::string>;

// ---- 一時のディレクトリとファイル ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_launch_XXXXXX").string();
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

// 作業ディレクトリを移し、抜けるときに戻す
struct ChangeDir {
    fs::path before;
    explicit ChangeDir(const std::string& to) : before(fs::current_path()) { fs::current_path(to); }
    ChangeDir(const ChangeDir&) = delete;
    ChangeDir& operator=(const ChangeDir&) = delete;
    ~ChangeDir() {
        std::error_code ec;
        fs::current_path(before, ec);
    }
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

Captured parse(const Argv& argv, Args& args) {
    return run_captured([&] { args = parse_args(argv); });
}

// ---- 引数の並び ----

// UT-analyze_terrain_launch の 001 の引数
const Argv normal_args = {"--config", "/c/a.ini", "--mode", "normal", "--japan-mesh-list", "/p/j.txt"};
// 004 の (a) の引数
const Argv wide_args = {"--config", "/c/a.ini", "--mode", "wide",         "--japan-mesh-list",
                        "/p/j.txt", "--n",      "5",      "--unresolved", "/d/u.csv"};

Argv plus(Argv base, const Argv& more) {
    base.insert(base.end(), more.begin(), more.end());
    return base;
}

// from に一致する 1 つの引数を to に置き換える（1 つでなければ失敗）
Argv replaced(Argv base, const std::string& from, const std::string& to) {
    int count = 0;
    for (std::string& a : base) {
        if (a == from) {
            a = to;
            ++count;
        }
    }
    if (count != 1) {
        throw std::runtime_error("replaced: " + from);
    }
    return base;
}

// ---- メッセージの 2 行（LLD 6.1.4・2.1.4 の文面の写し） ----

std::string error_lines(const std::string& what, const std::string& action) {
    return "ERROR: " + what + "\n対処: " + action + "\n";
}

std::string la1(const std::string& arg) {
    return error_lines("analyze_terrain の知らない引数: " + arg,
                       "analyze_terrain は run_pipeline が起動する内部の起動口。使える名前は "
                       "--config・--mode・--japan-mesh-list・--n・--unresolved・--mesh で、値は次の引数で渡す");
}
std::string la2(const std::string& option) {
    return error_lines(option + " の値が無い", option + " の後に値を渡す");
}
std::string la3(const std::string& option) {
    return error_lines(option + " を 2 回渡した", option + " は 1 回だけ渡す");
}
std::string la4(const std::string& option) {
    return error_lines(option + " が無い",
                       "--config・--mode・--japan-mesh-list は必ず渡し、--mode wide ではさらに --n・--unresolved を渡す");
}
std::string la5(const std::string& value) {
    return error_lines("--mode の値が違う: " + value, "--mode には normal か wide を渡す");
}
std::string la6(const std::string& option, const std::string& value) {
    return error_lines(option + " のパスが絶対パスでない: " + value, option + " に絶対パスを渡す");
}
std::string la7(const std::string& value) {
    return error_lines("--n の値が違う: " + value, "--n には 4・5・6 のどれかを渡す");
}
std::string la8(const std::string& option, const std::string& mode) {
    return error_lines(option + " は --mode " + mode + " と一緒に使えない",
                       "--n と --unresolved は --mode wide だけ、--mesh は --mode normal だけで使う");
}
const std::string a1_action = "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す";

// 終了コード 2 で止まり、標準出力は空で、標準エラー出力は expected の 2 行
void expect_stop(const Argv& argv, const std::string& expected) {
    Args args;
    const Captured got = parse(argv, args);
    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 2);
    EXPECT_EQ(got.out, "");
    EXPECT_EQ(got.err, expected);
}

// 止まらず、何も出力しない
void expect_quiet(const Captured& got) {
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.out, "");
    EXPECT_EQ(got.err, "");
}

// ---- 起動（UT 6.1 の準備と UT 1.2 の待ちの上限） ----

struct Launch {
    Argv args;                         // argv[1] から後
    const char* stub_stage = nullptr;  // STUB_STAGE の値
    bool broken_stderr = false;        // 024: 標準エラー出力を読む相手のいないパイプにする
};

struct Launched {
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

Launched launch(const Launch& spec) {
    Launched result;
    const std::string program = (fs::read_symlink("/proc/self/exe").parent_path() / "test_launch_main").string();
    Argv words = plus({"analyze_terrain"}, spec.args);
    std::vector<char*> argv;
    for (std::string& word : words) {
        argv.push_back(word.data());
    }
    argv.push_back(nullptr);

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
    if (spec.broken_stderr) {
        close(err_pipe[0]);
        err_pipe[0] = -1;  // poll は負の fd を読み飛ばす
    }
    std::fflush(nullptr);
    const auto deadline = std::chrono::steady_clock::now() + child_limit;
    const pid_t pid = fork();
    if (pid == 0) {
        setpgid(0, 0);
        if (dup2(out_pipe[1], 1) < 0 || dup2(err_pipe[1], 2) < 0) {
            _exit(127);
        }
        for (const int fd : {out_pipe[0], out_pipe[1], err_pipe[0], err_pipe[1]}) {
            if (fd >= 0) {
                close(fd);
            }
        }
        unsetenv("STUB_STAGE");
        if (spec.stub_stage != nullptr) {
            setenv("STUB_STAGE", spec.stub_stage, 1);
        }
        execv(program.c_str(), argv.data());
        _exit(127);
    }
    close(out_pipe[1]);
    close(err_pipe[1]);
    // pid が正でなければ kill を呼ばない（0 や -1 は自分のグループや全プロセスを指す）
    if (pid <= 0) {
        close(out_pipe[0]);
        if (err_pipe[0] >= 0) {
            close(err_pipe[0]);
        }
        result.failure = "fork";
        return result;
    }
    setpgid(pid, pid);
    result.pid = pid;

    std::array<pollfd, 2> fds{{{out_pipe[0], POLLIN, 0}, {err_pipe[0], POLLIN, 0}}};
    const std::array<std::string*, 2> sinks{&result.out, &result.err};
    int open_pipes = spec.broken_stderr ? 1 : 2;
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
        result.failure += std::string("。グループへの SIGKILL の失敗: ") + std::strerror(errno);
        kill(pid, SIGKILL);
    }
    if (!reap_until(pid, result.status, std::chrono::steady_clock::now() + reap_limit)) {
        result.failure += "。回収できない: pid " + std::to_string(pid);
    }
    return result;
}

// 正常終了で、終了コードが code（シグナルで死んでいたら失敗）
testing::AssertionResult exited_with(const Launched& got, int code) {
    if (!got.failure.empty()) {
        return testing::AssertionFailure() << got.failure << "\n" << got.err;
    }
    if (WIFSIGNALED(got.status)) {
        return testing::AssertionFailure() << "シグナル " << WTERMSIG(got.status) << " で死んだ\n" << got.err;
    }
    if (!WIFEXITED(got.status) || WEXITSTATUS(got.status) != code) {
        return testing::AssertionFailure()
               << "終了コード " << WEXITSTATUS(got.status) << "（期待は " << code << "）\n" << got.err;
    }
    return testing::AssertionSuccess();
}

// 起動のケースの <tmp>。config.ini は write_config を呼んだときだけ置く
struct LaunchDir {
    TempDir tmp;
    std::string config_path = tmp.sub("config.ini");
    std::string data_dir = tmp.sub("data");
    std::string log_dir = tmp.sub("logs");

    void write_config(const std::string& more = "") const {
        write_file(config_path, "[paths]\ndata_dir = " + data_dir + "\nlog_dir = " + log_dir + "\n" + more);
    }
    // 通常の既定の引数
    Argv default_args() const {
        return {"--config", config_path, "--mode", "normal", "--japan-mesh-list", "/nonexistent/j.txt"};
    }
};

// 改行で終わる行に分ける。終わりの無い断片があれば失敗にする
std::vector<std::string> split_lines(const std::string& text) {
    std::vector<std::string> lines;
    std::size_t start = 0;
    for (std::size_t end = text.find('\n'); end != std::string::npos; end = text.find('\n', start)) {
        lines.push_back(text.substr(start, end - start));
        start = end + 1;
    }
    EXPECT_EQ(text.substr(start), "");
    return lines;
}

const std::string time_pattern = R"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})";

// <log_dir> の下の、子の PID の名前のログファイルの行（先頭の時刻と空白 1 つを照らして除く）。
// ファイルがその 1 つでなければ失敗にして空を返す
std::vector<std::string> log_lines(const std::string& log_dir, pid_t pid) {
    const std::regex name(R"(analyze_terrain_\d{8}T\d{6}_)" + std::to_string(pid) + R"(\.log)");
    std::vector<std::string> names;
    std::error_code ec;
    for (const auto& entry : fs::directory_iterator(log_dir, ec)) {
        names.push_back(entry.path().filename().string());
    }
    if (names.size() != 1 || !std::regex_match(names.front(), name)) {
        ADD_FAILURE() << "子のログファイルが 1 つでない: " << names.size() << " 個";
        return {};
    }
    const std::regex head(time_pattern + " ");
    std::vector<std::string> lines;
    for (const std::string& line : split_lines(read_bytes(log_dir + "/" + names.front()))) {
        std::smatch match;
        if (std::regex_search(line, match, head, std::regex_constants::match_continuous)) {
            lines.push_back(match.suffix().str());
        } else {
            ADD_FAILURE() << "時刻の無い行: " << line;
            lines.push_back(line);
        }
    }
    return lines;
}

// 終わりの行が LLD 2.2 の L3。signame が空でなければシグナルで止まった形
testing::AssertionResult ends_with_l3(const std::vector<std::string>& lines, int code,
                                      const std::string& signame = "") {
    if (lines.empty()) {
        return testing::AssertionFailure() << "行が無い";
    }
    const std::string stopped = signame.empty() ? std::string() : "（" + signame + " を受けて止まった）";
    const std::regex form("終了: 終了コード " + std::to_string(code) + stopped + "、終了時刻 " + time_pattern +
                          R"(、所要時間 \d+\.\d{3} 秒)");
    if (std::regex_match(lines.back(), form)) {
        return testing::AssertionSuccess();
    }
    return testing::AssertionFailure() << "終了コード " << code << " の L3 でない: " << lines.back();
}

// 行の並びの全体が、before の後に終了コード code の L3 の 1 行
void expect_lines_then_l3(std::vector<std::string> lines, const std::vector<std::string>& before, int code) {
    ASSERT_TRUE(ends_with_l3(lines, code));
    lines.pop_back();
    EXPECT_EQ(lines, before);
}

// LLD 2.2 の L1・L2（keys は 6.1.2 の 6 キー。順とデフォルトは LLD 2.1.2 の表）
std::vector<std::string> start_lines(const LaunchDir& dir, const std::string& l1_args) {
    return {"開始: analyze_terrain " + l1_args,
            "設定ファイル: " + dir.config_path,
            "設定: [paths] data_dir = " + dir.data_dir + "（ファイル）",
            "設定: [paths] log_dir = " + dir.log_dir + "（ファイル）",
            "設定: [analysis] prominence_primary_m = 130（デフォルト）",
            "設定: [analysis] activation_zone_drop_m = 25（デフォルト）",
            "設定: [analysis] delete_zone_max_drop_m = 250（デフォルト）",
            "設定: [merge] prominence_final_m = 150（デフォルト）"};
}

// start_log の前の誤り: 終了コード 2、標準エラー出力は expected の 2 行だけ、標準出力は空、<tmp>/logs が無い
void expect_stop_before_log(const LaunchDir& dir, const Argv& args, const std::string& expected) {
    const Launched got = launch({args});
    EXPECT_TRUE(exited_with(got, 2));
    EXPECT_EQ(got.err, expected);
    EXPECT_EQ(got.out, "");
    EXPECT_FALSE(fs::exists(dir.log_dir));
}

}  // namespace

TEST(AnalyzeTerrainLaunch, Ut001) {  // trace: UT-analyze_terrain_launch-001
    Args args;
    expect_quiet(parse(normal_args, args));
    EXPECT_EQ(args.config_path, "/c/a.ini");
    EXPECT_FALSE(args.wide);
    EXPECT_EQ(args.japan_mesh_list, "/p/j.txt");
    EXPECT_EQ(args.n, 0);
    EXPECT_EQ(args.unresolved, "");
    EXPECT_FALSE(args.has_mesh);
    EXPECT_EQ(args.mesh_value, "");
    EXPECT_EQ(args.mesh_codes, MeshSet{});
}

TEST(AnalyzeTerrainLaunch, Ut002) {  // trace: UT-analyze_terrain_launch-002
    Args args;
    expect_quiet(parse(plus(normal_args, {"--mesh", "5339"}), args));
    EXPECT_TRUE(args.has_mesh);
    EXPECT_EQ(args.mesh_value, "5339");
    EXPECT_EQ(args.mesh_codes, MeshSet{"5339"});
    EXPECT_EQ(args.config_path, "/c/a.ini");
    EXPECT_FALSE(args.wide);
    EXPECT_EQ(args.japan_mesh_list, "/p/j.txt");
    EXPECT_EQ(args.n, 0);
    EXPECT_EQ(args.unresolved, "");
}

TEST(AnalyzeTerrainLaunch, Ut003) {  // trace: UT-analyze_terrain_launch-003
    const TempDir tmp;
    write_file(tmp.sub("m.txt"), " 5339 \r\n\t5340\n");  // MV-02 の中身
    Args args;
    Captured got;
    {
        const ChangeDir cwd(tmp.path);
        got = parse(plus(normal_args, {"--mesh", "m.txt"}), args);
    }
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(args.mesh_value, "m.txt");
    EXPECT_EQ(args.mesh_codes, (MeshSet{"5339", "5340"}));
}

TEST(AnalyzeTerrainLaunch, Ut004) {  // trace: UT-analyze_terrain_launch-004
    const Argv reordered = {"--unresolved",      "/d/u.csv", "--n",      "5",       "--mode", "wide",
                            "--japan-mesh-list", "/p/j.txt", "--config", "/c/a.ini"};
    for (const bool use_reordered : {false, true}) {
        SCOPED_TRACE(use_reordered ? "(b)" : "(a)");
        Args args;
        expect_quiet(parse(use_reordered ? reordered : wide_args, args));
        EXPECT_TRUE(args.wide);
        EXPECT_EQ(args.n, 5);
        EXPECT_EQ(args.unresolved, "/d/u.csv");
        EXPECT_FALSE(args.has_mesh);
        EXPECT_EQ(args.config_path, "/c/a.ini");
        EXPECT_EQ(args.japan_mesh_list, "/p/j.txt");
        EXPECT_EQ(args.mesh_value, "");
        EXPECT_EQ(args.mesh_codes, MeshSet{});
    }
}

TEST(AnalyzeTerrainLaunch, Ut005) {  // trace: UT-analyze_terrain_launch-005
    // 完全一致で比べるので、LA3 でないことも確かめる
    expect_stop({"--config", "--mode", "--mode", "normal", "--japan-mesh-list", "/p/j.txt"},
                la6("--config", "--mode"));
}

TEST(AnalyzeTerrainLaunch, Ut006) {  // trace: UT-analyze_terrain_launch-006
    {
        SCOPED_TRACE("(a)");
        expect_stop(plus(normal_args, {"x"}), la1("x"));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop(plus(normal_args, {"--help"}), la1("--help"));
    }
    {
        SCOPED_TRACE("(c)");
        expect_stop({"--config=/c/a.ini", "--mode", "normal", "--japan-mesh-list", "/p/j.txt"},
                    la1("--config=/c/a.ini"));
    }
    {
        SCOPED_TRACE("(d)");
        expect_stop(plus(normal_args, {"--"}), la1("--"));
    }
    {
        SCOPED_TRACE("(e)");
        expect_stop(plus(normal_args, {""}), la1("''"));
    }
    {
        SCOPED_TRACE("(f)");
        expect_stop(plus({"--conf", "/c/a.ini"}, normal_args), la1("--conf"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut007) {  // trace: UT-analyze_terrain_launch-007
    {
        SCOPED_TRACE("(a)");
        expect_stop({"--config"}, la2("--config"));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop(plus(normal_args, {"--mesh"}), la2("--mesh"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut008) {  // trace: UT-analyze_terrain_launch-008
    {
        SCOPED_TRACE("(a)");
        expect_stop(plus(normal_args, {"--mode", "wide"}), la3("--mode"));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop(plus(normal_args, {"--config"}), la3("--config"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut009) {  // trace: UT-analyze_terrain_launch-009
    {
        SCOPED_TRACE("(a)");
        expect_stop({}, la4("--config"));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop({"--mode", "normal", "--japan-mesh-list", "/p/j.txt"}, la4("--config"));
    }
    {
        SCOPED_TRACE("(c)");
        expect_stop({"--config", "/c/a.ini", "--japan-mesh-list", "/p/j.txt"}, la4("--mode"));
    }
    {
        SCOPED_TRACE("(d)");
        expect_stop({"--config", "/c/a.ini", "--mode", "normal"}, la4("--japan-mesh-list"));
    }
    {
        SCOPED_TRACE("(e)");
        expect_stop({"--config", "/c/a.ini", "--mode", "wide", "--japan-mesh-list", "/p/j.txt", "--unresolved",
                     "/d/u.csv"},
                    la4("--n"));
    }
    {
        SCOPED_TRACE("(f)");
        expect_stop({"--config", "/c/a.ini", "--mode", "wide", "--japan-mesh-list", "/p/j.txt", "--n", "4"},
                    la4("--unresolved"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut010) {  // trace: UT-analyze_terrain_launch-010
    {
        SCOPED_TRACE("(a)");
        expect_stop(replaced(normal_args, "normal", "Normal"), la5("Normal"));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop(replaced(normal_args, "normal", ""), la5("''"));
    }
    {
        SCOPED_TRACE("(c)");
        expect_stop(replaced(normal_args, "normal", "wide "), la5("'wide '"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut011) {  // trace: UT-analyze_terrain_launch-011
    {
        SCOPED_TRACE("(a)");
        Args args;
        const Captured got = parse(replaced(wide_args, "5", "4"), args);
        EXPECT_EQ(got.exits, 0);
        EXPECT_EQ(args.n, 4);
    }
    {
        SCOPED_TRACE("(b)");
        Args args;
        const Captured got = parse(replaced(wide_args, "5", "6"), args);
        EXPECT_EQ(got.exits, 0);
        EXPECT_EQ(args.n, 6);
    }
    {
        SCOPED_TRACE("(c)");
        expect_stop(replaced(wide_args, "5", "3"), la7("3"));
    }
    {
        SCOPED_TRACE("(d)");
        expect_stop(replaced(wide_args, "5", "7"), la7("7"));
    }
    {
        SCOPED_TRACE("(e)");
        expect_stop(replaced(wide_args, "5", "04"), la7("04"));
    }
    {
        SCOPED_TRACE("(f)");
        expect_stop(replaced(wide_args, "5", "+4"), la7("+4"));
    }
    {
        SCOPED_TRACE("(g)");
        expect_stop(replaced(wide_args, "5", ""), la7("''"));
    }
    {
        SCOPED_TRACE("(h)");
        expect_stop(replaced(wide_args, "5", "4.0"), la7("4.0"));
    }
    {
        SCOPED_TRACE("(i)");
        expect_stop(replaced(wide_args, "5", " 4"), la7("' 4'"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut012) {  // trace: UT-analyze_terrain_launch-012
    {
        SCOPED_TRACE("(a)");
        expect_stop(replaced(normal_args, "/c/a.ini", "a.ini"), la6("--config", "a.ini"));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop(replaced(normal_args, "/p/j.txt", "j.txt"), la6("--japan-mesh-list", "j.txt"));
    }
    {
        SCOPED_TRACE("(c)");
        expect_stop(replaced(wide_args, "/d/u.csv", "u.csv"), la6("--unresolved", "u.csv"));
    }
    {
        SCOPED_TRACE("(d)");
        expect_stop(replaced(normal_args, "/c/a.ini", ""), la6("--config", "''"));
    }
    {
        SCOPED_TRACE("(e)");
        expect_stop(replaced(replaced(normal_args, "/c/a.ini", "a.ini"), "/p/j.txt", "j.txt"),
                    la6("--config", "a.ini"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut013) {  // trace: UT-analyze_terrain_launch-013
    {
        SCOPED_TRACE("(a)");
        expect_stop(plus(normal_args, {"--n", "4"}), la8("--n", "normal"));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop(plus(normal_args, {"--unresolved", "/d/u.csv"}), la8("--unresolved", "normal"));
    }
    {
        SCOPED_TRACE("(c)");
        expect_stop(plus(wide_args, {"--mesh", "5339"}), la8("--mesh", "wide"));
    }
    {
        SCOPED_TRACE("(d)");
        expect_stop({"--config", "c.ini", "--mode", "normal", "--japan-mesh-list", "/p/j.txt", "--n", "4",
                     "--unresolved", "u.csv"},
                    la8("--n", "normal"));
    }
    {
        SCOPED_TRACE("(e)");
        expect_stop({"--config", "/c/a.ini", "--mode", "wide", "--japan-mesh-list", "/p/j.txt", "--unresolved",
                     "/d/u.csv", "--mesh", "5339"},
                    la8("--mesh", "wide"));
    }
    {
        SCOPED_TRACE("(f)");
        expect_stop(plus(replaced(replaced(wide_args, "5", "9"), "/d/u.csv", "u.csv"), {"--mesh", "5339"}),
                    la8("--mesh", "wide"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut014) {  // trace: UT-analyze_terrain_launch-014
    {
        SCOPED_TRACE("(a)");
        expect_stop({"--mesh", "12", "--mode", "normal"}, la4("--config"));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop({"--config", "a.ini", "--mode", "bad", "--japan-mesh-list", "/p/j.txt"}, la5("bad"));
    }
    {
        SCOPED_TRACE("(c)");
        expect_stop(replaced(replaced(wide_args, "5", "9"), "/d/u.csv", "u.csv"), la7("9"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut015) {  // trace: UT-analyze_terrain_launch-015
    {
        SCOPED_TRACE("(a)");
        expect_stop(plus(normal_args, {"--mesh", ""}), error_lines("--mesh の値が空", a1_action));
    }
    {
        SCOPED_TRACE("(b)");
        expect_stop(plus(normal_args, {"--mesh", "/nonexistent/m.txt"}),
                    error_lines("--mesh のファイルが無い: /nonexistent/m.txt", a1_action));
    }
}

TEST(AnalyzeTerrainLaunch, Ut016) {  // trace: UT-analyze_terrain_launch-016
    const LaunchDir dir;
    dir.write_config();
    const Launched got = launch({plus(dir.default_args(), {"--mesh", "5339"})});
    ASSERT_TRUE(exited_with(got, 0));
    std::vector<std::string> expected = start_lines(
        dir, "--config " + dir.config_path + " --mode normal --japan-mesh-list /nonexistent/j.txt --mesh 5339");
    expected.push_back("stub: run_normal_mode japan=/nonexistent/j.txt has_mesh=1 meshes=5339 threads=1 data_dir=" +
                       dir.data_dir);
    const std::vector<std::string> out = split_lines(got.out);
    expect_lines_then_l3(out, expected, 0);
    EXPECT_EQ(got.err, "");
    EXPECT_EQ(log_lines(dir.log_dir, got.pid), out);
}

TEST(AnalyzeTerrainLaunch, Ut017) {  // trace: UT-analyze_terrain_launch-017
    const LaunchDir dir;
    dir.write_config();
    const Launched got = launch({{"--config", dir.config_path, "--mode", "wide", "--japan-mesh-list",
                                  "/nonexistent/j.txt", "--n", "4", "--unresolved", "/nonexistent/u.csv"}});
    ASSERT_TRUE(exited_with(got, 0));
    std::vector<std::string> expected =
        start_lines(dir, "--config " + dir.config_path +
                             " --mode wide --japan-mesh-list /nonexistent/j.txt --n 4 --unresolved /nonexistent/u.csv");
    expected.push_back(
        "stub: run_wide_mode japan=/nonexistent/j.txt n=4 unresolved=/nonexistent/u.csv threads=1 data_dir=" +
        dir.data_dir);
    expect_lines_then_l3(split_lines(got.out), expected, 0);
}

TEST(AnalyzeTerrainLaunch, Ut018) {  // trace: UT-analyze_terrain_launch-018
    const LaunchDir dir;
    dir.write_config();
    expect_stop_before_log(dir, {"--config", dir.config_path, "--japan-mesh-list", "/nonexistent/j.txt"},
                           la4("--mode"));
}

TEST(AnalyzeTerrainLaunch, Ut019) {  // trace: UT-analyze_terrain_launch-019
    const LaunchDir dir;
    expect_stop_before_log(dir, dir.default_args(),
                           error_lines("設定ファイルが無い: " + dir.config_path, "--config に渡したパスを確かめる"));
}

TEST(AnalyzeTerrainLaunch, Ut020) {  // trace: UT-analyze_terrain_launch-020
    {
        SCOPED_TRACE("(a)");
        const LaunchDir dir;
        dir.write_config("[analysis]\nprominence_primary_m = 149\n");
        const Launched got = launch({dir.default_args()});
        ASSERT_TRUE(exited_with(got, 0));
        const std::vector<std::string> out = split_lines(got.out);
        EXPECT_EQ(std::count(out.begin(), out.end(),
                             "stub: run_normal_mode japan=/nonexistent/j.txt has_mesh=0 meshes= threads=1 data_dir=" +
                                 dir.data_dir),
                  1);
    }
    {
        SCOPED_TRACE("(b)");
        const LaunchDir dir;
        dir.write_config("[analysis]\nprominence_primary_m = 150\n");
        expect_stop_before_log(
            dir, dir.default_args(),
            error_lines("プロミネンス一次フィルタ閾値が最終フィルタ閾値以上: [analysis] prominence_primary_m = "
                        "150（ファイル）、[merge] prominence_final_m = 150（デフォルト）（" +
                            dir.config_path + "）",
                        "[analysis] prominence_primary_m を [merge] prominence_final_m より小さくする"
                        "（100 以上 150 未満の整数）"));
    }
}

TEST(AnalyzeTerrainLaunch, Ut021) {  // trace: UT-analyze_terrain_launch-021
    const LaunchDir dir;
    dir.write_config();
    const Launched got = launch({dir.default_args(), "exit1"});
    ASSERT_TRUE(exited_with(got, 1));
    std::vector<std::string> expected =
        start_lines(dir, "--config " + dir.config_path + " --mode normal --japan-mesh-list /nonexistent/j.txt");
    expected.push_back("stub: run_normal_mode japan=/nonexistent/j.txt has_mesh=0 meshes= threads=1 data_dir=" +
                       dir.data_dir);
    expected.push_back("stub: atexit");
    expect_lines_then_l3(split_lines(got.out), expected, 1);
    EXPECT_EQ(got.err, "ERROR: stub\n対処: stub\n");
    const std::vector<std::string> log = log_lines(dir.log_dir, got.pid);
    EXPECT_TRUE(ends_with_l3(log, 1));
    EXPECT_EQ(std::count(log.begin(), log.end(), "stub: atexit"), 0);
}

TEST(AnalyzeTerrainLaunch, Ut022) {  // trace: UT-analyze_terrain_launch-022
    const LaunchDir dir;
    dir.write_config();
    const Launched got = launch({dir.default_args(), "runtime"});
    ASSERT_TRUE(exited_with(got, 1));
    const std::vector<std::string> g7 = {
        "ERROR: 予期しない例外で止まった: std::runtime_error: stub runtime",
        "対処: このメッセージをログファイルから（ログに書けなかったときは画面から）写して開発者に知らせる"};
    const std::vector<std::string> err = split_lines(got.err);
    EXPECT_NE(std::search(err.begin(), err.end(), g7.begin(), g7.end()), err.end()) << got.err;
    const std::vector<std::string> log = log_lines(dir.log_dir, got.pid);
    EXPECT_NE(std::search(log.begin(), log.end(), g7.begin(), g7.end()), log.end());
    EXPECT_TRUE(ends_with_l3(log, 1));
}

TEST(AnalyzeTerrainLaunch, Ut023) {  // trace: UT-analyze_terrain_launch-023
    const LaunchDir dir;
    dir.write_config();
    const Launched got = launch({dir.default_args(), "sigterm"});
    ASSERT_TRUE(exited_with(got, 143));  // 正常終了で 143（シグナルで死んでいない）
    EXPECT_TRUE(ends_with_l3(log_lines(dir.log_dir, got.pid), 143, "SIGTERM"));
}

TEST(AnalyzeTerrainLaunch, Ut024) {  // trace: UT-analyze_terrain_launch-024
    for (const char input : {'a', 'b', 'c'}) {
        SCOPED_TRACE(std::string("(") + input + ")");
        const LaunchDir dir;
        if (input != 'b') {
            dir.write_config(input == 'c' ? "[analysis]\nprominence_primary_m = 150\n" : "");
        }
        const Argv args = input == 'a'
                              ? Argv{"--config", dir.config_path, "--japan-mesh-list", "/nonexistent/j.txt"}
                              : dir.default_args();
        const Launched got = launch({args, nullptr, true});
        EXPECT_TRUE(exited_with(got, 2));
        EXPECT_EQ(got.out, "");
        EXPECT_FALSE(fs::exists(dir.log_dir));
    }
}
