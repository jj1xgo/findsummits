#include "common.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/stat.h>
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
#include <ctime>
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
#include <utility>
#include <vector>

namespace {

using namespace std::string_literals;
namespace fs = std::filesystem;
using MeshSet = std::set<std::string>;

// ---- 一時のディレクトリとファイル ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_common_XXXXXX").string();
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

// 作業ディレクトリを移し、抜けるときに戻す（to が空なら移さない）
struct ChangeDir {
    fs::path before;
    explicit ChangeDir(const std::string& to) : before(fs::current_path()) {
        if (!to.empty()) {
            fs::current_path(to);
        }
    }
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

const std::vector<std::string> six_keys = {
    "data_dir", "log_dir", "prominence_primary_m",
    "activation_zone_drop_m", "delete_zone_max_drop_m", "prominence_final_m"};
const std::vector<std::string> two_keys = {"data_dir", "log_dir"};
const std::vector<std::string> data_dir_only = {"data_dir"};

Captured load(const std::string& path, const std::vector<std::string>& keys,
              const std::vector<std::string>& required, Config& config) {
    return run_captured([&] { config = load_config(path, keys, required); });
}

// ---- メッセージの 2 行（LLD 2.1.4・6.12.4 の文面の写し） ----

std::string error_lines(const std::string& what, const std::string& action) {
    return "ERROR: " + what + "\n対処: " + action + "\n";
}

std::string cf1(const std::string& path) {
    return error_lines("設定ファイルが無い: " + path, "--config に渡したパスを確かめる");
}
std::string cf2(const std::string& path, const std::string& reason) {
    return error_lines("設定ファイルを読めない: " + path + ": " + reason,
                       "ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる");
}
std::string cf3(const std::string& path, const std::string& reason) {
    return error_lines("設定ファイルを INI として読めない: " + path + ": " + reason,
                       "params/config.ini.example と見比べて、節の見出しとキーの書き方を直す");
}
std::string cf4(const std::string& path, const std::string& section) {
    return error_lines("設定ファイルに知らない節がある: [" + section + "]（" + path + "）",
                       "節の名前を確かめる。使える節は paths・fetch・analysis・merge・match");
}
std::string cf5(const std::string& path, const std::string& section, const std::string& key,
                const std::string& keys) {
    return error_lines("設定ファイルに知らないキーがある: [" + section + "] " + key + "（" + path + "）",
                       "キーの名前と節を確かめる。[" + section + "] に置けるキーは " + keys);
}
std::string cf6(const std::string& path, const std::string& section, const std::string& key,
                const std::string& value, const std::string& range) {
    return error_lines("設定値が許容範囲の外にある: [" + section + "] " + key + " = " + value + "（" + path + "）",
                       "次の範囲にする: " + range);
}
std::string cf7(const std::string& path, const std::string& section, const std::string& key,
                const std::string& range) {
    return error_lines("必須の設定が無い: [" + section + "] " + key + "（" + path + "）",
                       "[" + section + "] に " + key + " を書く（" + range + "）");
}

const std::string paths_keys = "data_dir・log_dir";
const std::string fetch_keys = "max_parallel・interval_ms・user_agent_email";
const std::string analysis_keys = "prominence_primary_m・activation_zone_drop_m・delete_zone_max_drop_m";
const std::string range_path = "絶対パス";
const std::string range_primary = "100 以上の整数（18 桁まで）";
const std::string range_drop = "25";
const std::string range_delete = "200 以上 300 以下の整数";
const std::string range_final = "150";

const std::string a1_action =
    "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す";
const std::string a4_action = "1 行に 4 桁のメッシュコードを 1 つずつ書く。空行と # で始まる行は読まない";

std::string a1() { return error_lines("--mesh の値が空", a1_action); }
std::string a2(const std::string& path) { return error_lines("--mesh のファイルが無い: " + path, a1_action); }
std::string a3(const std::string& path, const std::string& reason) {
    return error_lines("--mesh のファイルを読めない: " + path + ": " + reason,
                       "ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる");
}
std::string a4(const std::string& path, int line_no, const std::string& line) {
    return error_lines("--mesh のファイルの " + std::to_string(line_no) + " 行目が 4 桁の数字でない: " + path +
                           ": " + line,
                       a4_action);
}
std::string a5(const std::string& path) {
    return error_lines("--mesh のファイルにメッシュコードが 1 つも無い: " + path, a4_action);
}

std::string r_default_action(const std::string& path) {
    return "ファイル " + path + " があり、読み取れることを確かめる";
}
std::string r1(const std::string& path, const std::string& action) {
    return error_lines("メッシュコードのリストが無い: " + path, action);
}
std::string r2(const std::string& path, const std::string& reason) {
    return error_lines("メッシュコードのリストを読めない: " + path + ": " + reason, r_default_action(path));
}
std::string r3(const std::string& path, int line_no, const std::string& line) {
    return error_lines("メッシュコードのリストの " + std::to_string(line_no) + " 行目が 4 桁の数字でない: " +
                           path + ": " + line,
                       r_default_action(path));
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
void write_return_values(const std::vector<std::string>& values) {
    for (const std::string& value : values) {
        write_or_exit(1, "RETURN_VALUE " + value + "\n");
    }
    write_or_exit(1, "RETURN_END " + std::to_string(values.size()) + "\n");
}

using LoggedStep = std::function<void(const Config&, const StartTime&)>;

// 子の動かし方。step だけを指定したときは start_log を呼ばない形
struct ChildSpec {
    bool mark_exit_request = false;  // UT 6.12 の「ExitRequest の印」を書く
    std::function<void()> step{};    // 手順の列の処理
    // start_log の形: logged_step を指定すると、子は StartTime::now() と load_config の後に step の代わりに呼ぶ
    std::string config_path{};
    std::vector<std::string> keys = two_keys;
    LoggedStep logged_step{};
    bool catch_exit_request = true;  // UT-analyze_terrain_common-031 だけが偽
};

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

[[noreturn]] void child_main(const ChildSpec& spec, const std::array<int, 2>& out_pipe,
                             const std::array<int, 2>& err_pipe) {
    setpgid(0, 0);
    if (dup2(out_pipe[1], 1) < 0 || dup2(err_pipe[1], 2) < 0) {
        std::_Exit(125);
    }
    for (const int fd : {out_pipe[0], out_pipe[1], err_pipe[0], err_pipe[1]}) {
        close(fd);
    }
    Config config;
    StartTime start;
    if (spec.logged_step) {
        // 準備の失敗は外へ出さない（子の中の GoogleTest が捕まえて、残りのテストを走らせないように）
        try {
            start = StartTime::now();
            config = load_config(spec.config_path, spec.keys, data_dir_only);
        } catch (...) {
            std::_Exit(124);
        }
    }
    const auto body = [&] {
        if (spec.logged_step) {
            spec.logged_step(config, start);
        } else {
            spec.step();
        }
    };
    if (!spec.catch_exit_request) {
        try {
            body();
        } catch (...) {
            std::terminate();
        }
        std::exit(EXIT_OK);
    }
    try {
        body();
    } catch (const ExitRequest& e) {
        if (spec.mark_exit_request) {
            write_or_exit(1, "EXITREQUEST_CODE " + std::to_string(e.code) + "\n");
        }
        std::exit(e.code);
    } catch (...) {
        std::terminate();
    }
    std::exit(EXIT_OK);
}

ChildResult run_child(const ChildSpec& spec) {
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
        child_main(spec, out_pipe, err_pipe);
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

// 標準出力を \n のバイトでだけ行に分ける。終わりの無い断片は fragment に入れる
std::vector<std::string> split_lines(const std::string& text, std::string& fragment) {
    std::vector<std::string> lines;
    std::size_t start = 0;
    for (std::size_t end = text.find('\n'); end != std::string::npos; end = text.find('\n', start)) {
        lines.push_back(text.substr(start, end - start));
        start = end + 1;
    }
    fragment = text.substr(start);
    return lines;
}

// ---- 子のプロセスの start_log の形（UT 6.12 の準備） ----

// 親が置く子の設定ファイル。log_dir は作らない
struct LogChild {
    TempDir tmp;
    std::string data_dir = tmp.sub("data");
    std::string log_dir;
    std::string config_path = tmp.sub("c.ini");
    explicit LogChild(const std::string& log_name = "logs") : log_dir(tmp.sub(log_name)) {
        write_file(config_path, "[paths]\ndata_dir = " + data_dir + "\nlog_dir = " + log_dir + "\n");
    }
};

void start_test_log(const Config& config, const StartTime& start, const std::vector<std::string>& args = {}) {
    start_log(config.values.at("log_dir").text, config, "test_common", args, start);
}

ChildSpec logged_spec(const LogChild& child, LoggedStep step) {
    ChildSpec spec;
    spec.config_path = child.config_path;
    spec.logged_step = std::move(step);
    return spec;
}

// 処理の最初に start_log を呼ぶ子
ChildSpec started_spec(const LogChild& child, std::function<void()> step) {
    return logged_spec(child, [step = std::move(step)](const Config& config, const StartTime& start) {
        start_test_log(config, start);
        step();
    });
}

testing::AssertionResult exited(const ChildResult& got) {
    if (!got.failure.empty()) {
        return testing::AssertionFailure() << got.failure << "\n" << got.err;
    }
    if (!WIFEXITED(got.status)) {
        return testing::AssertionFailure() << "終了状態 " << got.status << "\n" << got.err;
    }
    return testing::AssertionSuccess();
}

const std::string time_pattern = R"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})";

std::vector<std::string> names_in(const std::string& dir) {
    std::vector<std::string> names;
    for (const auto& entry : fs::directory_iterator(dir)) {
        names.push_back(entry.path().filename().string());
    }
    return names;
}

// <log_dir> の下の、子の PID の名前のログファイル。1 つでなければ失敗にして空を返す
std::string log_path_of(const LogChild& child, pid_t pid) {
    const std::regex name(R"(test_common_\d{8}T\d{6}_)" + std::to_string(pid) + R"(\.log)");
    std::vector<std::string> found;
    for (const std::string& entry : names_in(child.log_dir)) {
        if (std::regex_match(entry, name)) {
            found.push_back(child.log_dir + "/" + entry);
        }
    }
    EXPECT_EQ(found.size(), 1u);
    return found.size() == 1 ? found.front() : ""s;
}

// 画面の出力を行に分ける。終わりの無い断片があれば失敗にする
std::vector<std::string> screen_lines(const std::string& text) {
    std::string fragment;
    std::vector<std::string> lines = split_lines(text, fragment);
    EXPECT_EQ(fragment, "");
    return lines;
}

// ログファイルの行から、先頭の時刻と空白 1 つを照らして除く
std::vector<std::string> log_lines(const std::string& path) {
    const std::regex head(time_pattern + " ");
    std::vector<std::string> lines;
    for (const std::string& line : screen_lines(read_bytes(path))) {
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

// LLD 2.2 の L3。signame が空でなければシグナルで止まった形
testing::AssertionResult is_l3(const std::string& line, int code, const std::string& signame) {
    const std::string stopped = signame.empty() ? ""s : "（" + signame + " を受けて止まった）";
    const std::regex form("終了: 終了コード " + std::to_string(code) + stopped + "、終了時刻 " + time_pattern +
                          R"(、所要時間 \d+\.\d{3} 秒)");
    if (std::regex_match(line, form)) {
        return testing::AssertionSuccess();
    }
    return testing::AssertionFailure() << "終了コード " << code << " の L3 でない: " << line;
}

testing::AssertionResult ends_with_l3(const std::vector<std::string>& lines, int code,
                                      const std::string& signame = "") {
    if (lines.empty()) {
        return testing::AssertionFailure() << "行が無い";
    }
    return is_l3(lines.back(), code, signame);
}

// ログファイルの終わりが、message の行、終了コード code の L3 の順
void expect_message_before_l3(std::vector<std::string> lines, const std::string& message, int code) {
    ASSERT_TRUE(ends_with_l3(lines, code));
    lines.pop_back();
    const std::vector<std::string> expected = screen_lines(message);
    ASSERT_GE(lines.size(), expected.size());
    EXPECT_EQ(std::vector<std::string>(lines.end() - static_cast<std::ptrdiff_t>(expected.size()), lines.end()),
              expected);
}

std::ptrdiff_t count_line(const std::vector<std::string>& lines, const std::string& line) {
    return std::count(lines.begin(), lines.end(), line);
}

std::ptrdiff_t count_prefix(const std::vector<std::string>& lines, const std::string& prefix) {
    return std::count_if(lines.begin(), lines.end(), [&](const std::string& l) { return l.starts_with(prefix); });
}

// 先頭の count 行（足りなければある分だけ）
std::vector<std::string> head_of(const std::vector<std::string>& lines, std::size_t count) {
    return {lines.begin(), lines.begin() + static_cast<std::ptrdiff_t>(std::min(count, lines.size()))};
}

// needle の行が、この順で続けて現れる
bool has_in_order(const std::vector<std::string>& lines, const std::vector<std::string>& needle) {
    return std::search(lines.begin(), lines.end(), needle.begin(), needle.end()) != lines.end();
}

std::string join_lines(const std::vector<std::string>& lines) {
    std::string text;
    for (const std::string& line : lines) {
        text += line + "\n";
    }
    return text;
}

// LLD 2.2 の L1・L2（引数なし、keys は data_dir と log_dir）
std::vector<std::string> start_lines(const LogChild& child) {
    return {"開始: test_common", "設定ファイル: " + child.config_path,
            "設定: [paths] data_dir = " + child.data_dir + "（ファイル）",
            "設定: [paths] log_dir = " + child.log_dir + "（ファイル）"};
}

// ---- 全体に共通するメッセージの 2 行（LLD 2.2 の G3〜G7 の写し） ----

std::string g3(const std::string& path, const std::string& reason, const std::string& config_path) {
    return error_lines("ログの出力先を用意できない: " + path + ": " + reason,
                       "設定ファイル " + config_path + " の log_dir と、ディレクトリの権限を確かめてから起動し直す");
}
std::string g4(const std::string& path) {
    return error_lines("同じ名前のログファイルが既にある: " + path, "1 秒以上おいて起動し直す");
}
std::string g5(const std::string& path) {
    return error_lines("ログファイルに書けなくなった: " + path + ": File too large",
                       "ディスクの空きとログファイルの権限を確かめてから起動し直す");
}
std::string g6(const std::string& path) {
    return error_lines("ログファイルに終わりの行を書けなかった: " + path + ": File too large",
                       "ディスクの空きとログファイルの権限を確かめる。終了コード 1 はログが欠けたことを示し、"
                       "書き終えた成果物は消していない");
}
std::string g7(const std::string& type, const std::string& message) {
    return error_lines("予期しない例外で止まった: " + type + ": " + message,
                       "このメッセージをログファイルから（ログに書けなかったときは画面から）写して開発者に知らせる");
}

// ---- ログに書けない場面と切れたパイプ（UT 6.12 の準備。子の中で使う） ----

void limit_file_size(rlim_t bytes) {
    rlimit limit{};
    if (getrlimit(RLIMIT_FSIZE, &limit) != 0) {
        std::_Exit(123);
    }
    limit.rlim_cur = bytes;
    if (signal(SIGXFSZ, SIG_IGN) == SIG_ERR || setrlimit(RLIMIT_FSIZE, &limit) != 0) {
        std::_Exit(123);
    }
}

void limit_file_size_to_zero() { limit_file_size(0); }

void attach_broken_pipe(int fd) {
    std::array<int, 2> ends{};
    if (pipe(ends.data()) != 0 || close(ends[0]) != 0 || dup2(ends[1], fd) < 0) {
        std::_Exit(123);
    }
    close(ends[1]);
}

// ---- ケース ----

TEST(AnalyzeTerrainCommon, Ut001) {  // trace: UT-analyze_terrain_common-001
    for (const bool relative : {false, true}) {
        SCOPED_TRACE(relative ? "(b)" : "(a)");
        const TempDir tmp;
        const std::string data_dir = tmp.sub("data");
        const std::string log_dir = tmp.sub("logs");
        write_file(tmp.sub("c.ini"), "[paths]\ndata_dir = " + data_dir + "\nlog_dir = " + log_dir +
                                         "\n[analysis]\nprominence_primary_m = 120\nactivation_zone_drop_m = 25\n"
                                         "delete_zone_max_drop_m = 300\n[merge]\nprominence_final_m = 150\n");
        const ChangeDir cwd(relative ? tmp.path : ""s);
        Config config;
        const Captured got = load(relative ? "c.ini"s : tmp.sub("c.ini"), six_keys, data_dir_only, config);
        ASSERT_EQ(got.exits, 0) << got.err;
        EXPECT_EQ(config.path, tmp.sub("c.ini"));
        for (const std::string& key : six_keys) {
            SCOPED_TRACE(key);
            ASSERT_EQ(config.values.count(key), 1u);
            EXPECT_TRUE(config.values.at(key).is_set);
            EXPECT_TRUE(config.values.at(key).from_file);
        }
        EXPECT_TRUE(config.values.at("prominence_primary_m").is_integer);
        EXPECT_EQ(config.values.at("prominence_primary_m").integer, 120);
        EXPECT_TRUE(config.values.at("activation_zone_drop_m").is_integer);
        EXPECT_EQ(config.values.at("activation_zone_drop_m").integer, 25);
        EXPECT_TRUE(config.values.at("delete_zone_max_drop_m").is_integer);
        EXPECT_EQ(config.values.at("delete_zone_max_drop_m").integer, 300);
        EXPECT_TRUE(config.values.at("prominence_final_m").is_integer);
        EXPECT_EQ(config.values.at("prominence_final_m").integer, 150);
        EXPECT_EQ(config.values.at("data_dir").text, data_dir);
        EXPECT_EQ(config.values.at("log_dir").text, log_dir);
    }
}

TEST(AnalyzeTerrainCommon, Ut002) {  // trace: UT-analyze_terrain_common-002
    const TempDir tmp;
    const std::string data_dir = tmp.sub("data");
    write_file(tmp.sub("c.ini"), "[paths]\ndata_dir = " + data_dir + "\n");
    Config config;
    const Captured got = load(tmp.sub("c.ini"), six_keys, data_dir_only, config);
    ASSERT_EQ(got.exits, 0) << got.err;
    for (const std::string& key : six_keys) {
        SCOPED_TRACE(key);
        ASSERT_EQ(config.values.count(key), 1u);
        EXPECT_TRUE(config.values.at(key).is_set);
        EXPECT_EQ(config.values.at(key).from_file, key == "data_dir");
    }
    EXPECT_EQ(config.values.at("log_dir").text, data_dir + "/logs");
    EXPECT_EQ(config.values.at("prominence_primary_m").integer, 130);
    EXPECT_EQ(config.values.at("activation_zone_drop_m").integer, 25);
    EXPECT_EQ(config.values.at("delete_zone_max_drop_m").integer, 250);
    EXPECT_EQ(config.values.at("prominence_final_m").integer, 150);
}

TEST(AnalyzeTerrainCommon, Ut003) {  // trace: UT-analyze_terrain_common-003
    enum class Form { absolute, relative, dotdot, doubled, leading };
    struct Input {
        const char* label;
        Form form;
    };
    for (const Input& input : {Input{"絶対パス", Form::absolute}, Input{"相対パス", Form::relative},
                               Input{"(a)", Form::dotdot}, Input{"(b)", Form::doubled},
                               Input{"(c)", Form::leading}}) {
        SCOPED_TRACE(input.label);
        const TempDir tmp;
        std::string given = tmp.sub("none.ini");
        std::string shown = tmp.sub("none.ini");
        if (input.form == Form::relative) {
            given = "none.ini";
        } else if (input.form == Form::dotdot) {
            fs::create_directory(tmp.sub("sub"));
            given = tmp.path + "/sub/../none.ini";
        } else if (input.form == Form::doubled) {
            given = tmp.path + "//none.ini";
        } else if (input.form == Form::leading) {
            given = "/" + tmp.sub("none.ini");
            shown = "/" + tmp.sub("none.ini");
        }
        const ChangeDir cwd(input.form == Form::relative ? tmp.path : ""s);
        Config config;
        const Captured got = load(given, two_keys, data_dir_only, config);
        EXPECT_EQ(got.exits, 1);
        EXPECT_EQ(got.code, 2);
        EXPECT_EQ(got.out, "");
        EXPECT_EQ(got.err, cf1(shown));
        // ログファイルを作らない（一時のディレクトリに、ファイルが 1 つも増えない）
        for (const auto& entry : fs::recursive_directory_iterator(tmp.path)) {
            EXPECT_TRUE(entry.is_directory()) << entry.path();
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut004) {  // trace: UT-analyze_terrain_common-004
    struct Input {
        char label;
        std::string content;  // (e) は使わない
        std::string reason;
    };
    const std::vector<Input> inputs = {
        {'a', "\xFF\xFE", "UTF-8 として読めない"},
        {'b', "data_dir = /d\n", "1 行目のキーが節の見出しより前にある: data_dir = /d"},  // CV-17
        {'c', "[paths]\ndata_dir = /d\ndata_dir = /e\n", "3 行目でキー data_dir が [paths] に 2 回目"},  // CV-19
        {'d', "[paths]\n[paths]\n", "2 行目で節 [paths] が 2 回目"},  // CV-18
        {'e', "", "Is a directory"},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(std::string("(") + input.label + ")");
        const TempDir tmp;
        const std::string path = tmp.sub("c.ini");
        if (input.label == 'e') {
            fs::create_directory(path);
        } else {
            write_file(path, input.content);
        }
        Config config;
        const Captured got = load(path, two_keys, data_dir_only, config);
        EXPECT_EQ(got.exits, 1);
        EXPECT_EQ(got.code, 2);
        EXPECT_EQ(got.out, "");
        const bool unreadable = input.label == 'a' || input.label == 'e';
        EXPECT_EQ(got.err, unreadable ? cf2(path, input.reason) : cf3(path, input.reason));
    }
}

TEST(AnalyzeTerrainCommon, Ut005) {  // trace: UT-analyze_terrain_common-005
    for (const char label : {'a', 'b', 'c', 'd', 'e'}) {
        SCOPED_TRACE(std::string("(") + label + ")");
        const TempDir tmp;
        const std::string path = tmp.sub("c.ini");
        const std::string base = "[paths]\ndata_dir = " + tmp.sub("data") + "\n";
        std::string added;
        std::string message;
        if (label == 'a') {
            added = "[DEFAULT]\nx = 1\n";
            message = cf4(path, "DEFAULT");
        } else if (label == 'b') {
            added = "[foo]\nx = 1\n";
            message = cf4(path, "foo");
        } else if (label == 'c') {
            added = "[fetch]\ndata_dir = " + tmp.sub("data") + "\n";
            message = cf5(path, "fetch", "data_dir", fetch_keys);
        } else if (label == 'd') {
            added = "Data_Dir = " + tmp.sub("data") + "\n";  // [paths] の節の続き
            message = cf5(path, "paths", "Data_Dir", paths_keys);
        } else {
            added = "[analysis]\nfoo = 1\n";
            message = cf5(path, "analysis", "foo", analysis_keys);
        }
        write_file(path, base + added);
        Config config;
        const Captured got = load(path, two_keys, data_dir_only, config);
        EXPECT_EQ(got.exits, 1);
        EXPECT_EQ(got.code, 2);
        EXPECT_EQ(got.out, "");
        EXPECT_EQ(got.err, message);
    }
}

TEST(AnalyzeTerrainCommon, Ut006) {  // trace: UT-analyze_terrain_common-006
    struct Input {
        const char* label;
        const char* section;
        const char* key;
        std::string value;
        bool readable;
        std::string range;
        long long integer;  // 期待結果の列が integer の値を書いた入力だけ。ほかは -1
    };
    const std::string zeros17(17, '0');
    const std::string fullwidth100 = "\xEF\xBC\x91\xEF\xBC\x90\xEF\xBC\x90";  // U+FF11 FF10 FF10
    const std::vector<Input> inputs = {
        {"(a)", "analysis", "prominence_primary_m", "99", false, range_primary, -1},
        {"(a)", "analysis", "prominence_primary_m", "100", true, range_primary, -1},
        {"(a)", "merge", "prominence_final_m", "149", false, range_final, -1},
        {"(a)", "merge", "prominence_final_m", "150", true, range_final, -1},
        {"(a)", "merge", "prominence_final_m", "151", false, range_final, -1},
        {"(a)", "analysis", "activation_zone_drop_m", "24", false, range_drop, -1},
        {"(a)", "analysis", "activation_zone_drop_m", "25", true, range_drop, -1},
        {"(a)", "analysis", "activation_zone_drop_m", "26", false, range_drop, -1},
        {"(a)", "analysis", "delete_zone_max_drop_m", "199", false, range_delete, -1},
        {"(a)", "analysis", "delete_zone_max_drop_m", "200", true, range_delete, -1},
        {"(a)", "analysis", "delete_zone_max_drop_m", "300", true, range_delete, -1},
        {"(a)", "analysis", "delete_zone_max_drop_m", "301", false, range_delete, -1},
        {"(b)", "analysis", "prominence_primary_m", "+5", false, range_primary, -1},
        {"(b)", "analysis", "prominence_primary_m", "1.5", false, range_primary, -1},
        {"(b)", "analysis", "prominence_primary_m", fullwidth100, false, range_primary, -1},
        {"(b)", "analysis", "prominence_primary_m", "-1", false, range_primary, -1},
        {"(b)", "analysis", "prominence_primary_m", "", false, range_primary, -1},
        {"(c)", "analysis", "prominence_primary_m", "1" + zeros17, true, range_primary, 100000000000000000LL},
        {"(c)", "analysis", "prominence_primary_m", "1" + std::string(18, '0'), false, range_primary, -1},
        {"(c)", "analysis", "prominence_primary_m", "1" + std::string(4300, '0'), false, range_primary, -1},
        {"(c)", "analysis", "prominence_primary_m", std::string(4300, '0') + "150", true, range_primary, 150},
        {"(c)", "analysis", "prominence_primary_m", "01" + zeros17, true, range_primary, 100000000000000000LL},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(std::string(input.label) + " " + input.key + " = " + input.value.substr(0, 30) + " (" +
                     std::to_string(input.value.size()) + " バイト)");
        const TempDir tmp;
        const std::string path = tmp.sub("c.ini");
        std::string content = "[paths]\ndata_dir = " + tmp.sub("data") + "\n";
        content += "["s + input.section + "]\n" + input.key + " = " + input.value + "\n";
        write_file(path, content);
        Config config;
        const Captured got = load(path, six_keys, data_dir_only, config);
        if (input.readable) {
            EXPECT_EQ(got.exits, 0) << got.err;
            if (input.integer >= 0 && got.exits == 0) {
                EXPECT_EQ(config.values.at(input.key).integer, input.integer);
            }
        } else {
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 2);
            EXPECT_EQ(got.out, "");
            EXPECT_EQ(got.err, cf6(path, input.section, input.key, input.value, input.range));
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut007) {  // trace: UT-analyze_terrain_common-007
    for (const char label : {'a', 'b', 'c', 'd', 'e', 'f'}) {
        SCOPED_TRACE(std::string("(") + label + ")");
        const TempDir tmp;
        const std::string path = tmp.sub("c.ini");
        const std::string data_dir = tmp.sub("data");
        std::string content;
        std::string message;
        std::vector<std::string> keys = six_keys;
        std::vector<std::string> required = data_dir_only;
        if (label == 'a') {
            content = "[paths]\nlog_dir = /x\n";
            message = cf7(path, "paths", "data_dir", range_path);
        } else if (label == 'b') {
            content = "[paths]\nfoo = 1\nlog_dir = rel\n";
            message = cf5(path, "paths", "foo", paths_keys) + cf6(path, "paths", "log_dir", "rel", range_path) +
                      cf7(path, "paths", "data_dir", range_path);
        } else if (label == 'c') {
            content = "[fetch]\ndata_dir = " + data_dir + "\n";
            message = cf5(path, "fetch", "data_dir", fetch_keys) + cf7(path, "paths", "data_dir", range_path);
        } else if (label == 'd') {
            content = "[analysis]\naa = 1\ndelete_zone_max_drop_m = x\nprominence_primary_m = y\n"
                      "[paths]\nzz = 1\ndata_dir = " +
                      data_dir + "\n";
            message = cf5(path, "analysis", "aa", analysis_keys) + cf5(path, "paths", "zz", paths_keys) +
                      cf6(path, "analysis", "prominence_primary_m", "y", range_primary) +
                      cf6(path, "analysis", "delete_zone_max_drop_m", "x", range_delete);
        } else if (label == 'e') {
            content = "[paths]\ndata_dir = " + data_dir +
                      "\n[analysis]\ndelete_zone_max_drop_m = 301\n[fetch]\nmax_parallel = 99\n";
            keys = two_keys;
        } else {
            content = "[paths]\ndata_dir = " + data_dir + "\n";
            required = {"data_dir", "prominence_primary_m"};
            message = cf7(path, "analysis", "prominence_primary_m", range_primary);
        }
        write_file(path, content);
        Config config;
        const Captured got = load(path, keys, required, config);
        if (label == 'e') {
            EXPECT_EQ(got.exits, 0) << got.err;
            EXPECT_EQ(config.values.size(), 2u);
            EXPECT_EQ(config.values.count("data_dir"), 1u);
            EXPECT_EQ(config.values.count("log_dir"), 1u);
        } else {
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 2);
            EXPECT_EQ(got.out, "");
            EXPECT_EQ(got.err, message);
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut008) {  // trace: UT-analyze_terrain_common-008
    const TempDir tmp;
    const std::string path = tmp.sub("c.ini");
    write_file(path, "[paths]\ndata_dir = data\nlog_dir = logs\n");
    Config config;
    const Captured got = load(path, two_keys, data_dir_only, config);
    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 2);
    EXPECT_EQ(got.out, "");
    EXPECT_EQ(got.err, cf6(path, "paths", "data_dir", "data", range_path) +
                           cf6(path, "paths", "log_dir", "logs", range_path));
}

TEST(AnalyzeTerrainCommon, Ut009) {  // trace: UT-analyze_terrain_common-009
    struct Input {
        const char* label;
        std::vector<std::string> keys;
        std::vector<std::string> required;
    };
    const std::vector<std::string> without_data_dir = {
        "log_dir", "prominence_primary_m", "activation_zone_drop_m", "delete_zone_max_drop_m", "prominence_final_m"};
    const std::vector<std::string> without_log_dir = {
        "data_dir", "prominence_primary_m", "activation_zone_drop_m", "delete_zone_max_drop_m", "prominence_final_m"};
    auto six_and = [](const char* name) {
        std::vector<std::string> keys = six_keys;
        keys.emplace_back(name);
        return keys;
    };
    const std::vector<Input> inputs = {
        {"(a)", without_data_dir, data_dir_only},
        {"(b)", without_log_dir, data_dir_only},
        {"(c)", six_keys, {}},
        {"(d)", six_and("foo"), data_dir_only},
        {"(e)", two_keys, {"data_dir", "prominence_final_m"}},
        {"(f)", six_and("user_agent_email"), data_dir_only},
        {"(g)", six_and("max_parallel"), data_dir_only},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.label);
        const TempDir tmp;
        const std::string path = tmp.sub("c.ini");
        write_file(path, "[paths]\ndata_dir = " + tmp.sub("data") + "\nlog_dir = " + tmp.sub("logs") + "\n");
        bool invalid = false;
        const Captured got = run_captured([&] {
            try {
                load_config(path, input.keys, input.required);
            } catch (const std::invalid_argument&) {
                invalid = true;
            }
        });
        EXPECT_TRUE(invalid);
        EXPECT_EQ(got.exits, 0);
        EXPECT_EQ(got.err, "");
    }
}

TEST(AnalyzeTerrainCommon, Ut010) {  // trace: UT-analyze_terrain_common-010
    for (const int input : {1, 2, 3}) {
        SCOPED_TRACE(input == 1 ? "(i)" : input == 2 ? "(ii)" : "(iii)");
        const TempDir tmp;
        const std::string path = tmp.sub("c.ini");
        const std::string data_dir = tmp.sub("data");
        const std::string base = "[paths]\ndata_dir = " + data_dir + "\n";
        if (input == 1) {
            write_file(path, base + "[\0]\n"s);
        } else if (input == 2) {
            write_file(path, "[paths]\ndata_dir = " + data_dir + "\0\n"s);
        } else {
            write_file(path, "\xEF\xBB\xBF" + base);
        }
        Config config;
        const Captured got = load(path, six_keys, data_dir_only, config);
        if (input == 3) {
            ASSERT_EQ(got.exits, 0) << got.err;
            EXPECT_EQ(config.values.at("data_dir").text, data_dir);
        } else {
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 2);
            EXPECT_EQ(got.out, "");
            EXPECT_EQ(got.err, cf3(path, "NUL の文字がある"));
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut011) {  // trace: UT-analyze_terrain_common-011
    // LLD 2.1.3 の設定ファイルの書式のテストベクトル（CV-01〜CV-27）の写し
    struct Vector {
        const char* id;
        std::string content;
        std::string data_dir;  // 読めるときの data_dir の text
        std::function<std::string(const std::string&)> messages;  // 止まるとき。引数は設定ファイルのパス
    };
    auto ok = [](const char* id, std::string content, std::string data_dir) {
        return Vector{id, std::move(content), std::move(data_dir), nullptr};
    };
    auto bad3 = [](const char* id, std::string content, std::string reason) {
        return Vector{id, std::move(content), "", [reason](const std::string& path) { return cf3(path, reason); }};
    };
    auto missing = [](const std::string& path) { return cf7(path, "paths", "data_dir", range_path); };
    const Vector vectors[] = {
        ok("CV-01", "[paths]\ndata_dir = /d\n", "/d"),
        ok("CV-02", "[paths]\r\ndata_dir=/d\r\n", "/d"),
        ok("CV-03", "\xEF\xBB\xBF" "[paths]\ndata_dir = /d\n", "/d"),
        ok("CV-04", " \t[paths] \n\tdata_dir\t=\t/d \n", "/d"),
        ok("CV-05", "# a\n; b\n  # c\n\n[paths]\ndata_dir = /d # x ; y\n", "/d # x ; y"),
        ok("CV-06", "[paths]\ndata_dir = /d=e\n", "/d=e"),
        {"CV-07", "[paths]\ndata_dir =\n", "",
         [](const std::string& path) { return cf6(path, "paths", "data_dir", "", range_path); }},
        ok("CV-08", "[paths]\ndata_dir=/d", "/d"),
        {"CV-09", "", "", missing},
        {"CV-10", "[ paths ]\ndata dir = /d\n", "",
         [missing](const std::string& path) { return cf4(path, " paths ") + missing(path); }},
        {"CV-11", "[DEFAULT]\nx = 1\n", "",
         [missing](const std::string& path) { return cf4(path, "DEFAULT") + missing(path); }},
        ok("CV-12", "[paths]\ndata_dir = /d\xC2\xA0\n", "/d\xC2\xA0"),
        ok("CV-13", "[paths]\ndata_dir = /d\x0C\n", "/d\f"),
        bad3("CV-14", "[paths]\ndata_dir: /d\n", "2 行目に = が無い: data_dir: /d"),
        bad3("CV-15", "[paths]\ndata_dir = /d\n  more\n", "3 行目に = が無い: more"),
        bad3("CV-16", "[paths]\ndata_dir\n", "2 行目に = が無い: data_dir"),
        bad3("CV-17", "data_dir = /d\n", "1 行目のキーが節の見出しより前にある: data_dir = /d"),
        bad3("CV-18", "[paths]\n[paths]\n", "2 行目で節 [paths] が 2 回目"),
        bad3("CV-19", "[paths]\ndata_dir = /d\ndata_dir = /e\n", "3 行目でキー data_dir が [paths] に 2 回目"),
        bad3("CV-20", "[paths] x\n", "1 行目が節の見出しの形でない: [paths] x"),
        bad3("CV-21", "[]\n", "1 行目が節の見出しの形でない: []"),
        bad3("CV-22", "[pa]ths]\n", "1 行目が節の見出しの形でない: [pa]ths]"),
        bad3("CV-23", "[paths]\n= /d\n", "2 行目のキーの名前が空: = /d"),
        bad3("CV-24", "[paths]\rdata_dir = /d\n", "1 行目が節の見出しの形でない: [paths]\rdata_dir = /d"),
        bad3("CV-25", "[paths]\nda\0ta = /d\n"s, "NUL の文字がある"),
        {"CV-26", "\xFF\xFE", "", [](const std::string& path) { return cf2(path, "UTF-8 として読めない"); }},
        bad3("CV-27", "\xEF\xBB\xBF\xEF\xBB\xBF" "[paths]\ndata_dir = /d\n",
             "1 行目のキーが節の見出しより前にある: \xEF\xBB\xBF" "[paths]"),
    };
    static_assert(std::size(vectors) == 27);
    for (const Vector& vector : vectors) {
        SCOPED_TRACE(vector.id);
        const TempDir tmp;
        const std::string path = tmp.sub("c.ini");
        write_file(path, vector.content);
        Config config;
        const Captured got = load(path, two_keys, data_dir_only, config);
        if (vector.messages) {
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 2);
            EXPECT_EQ(got.out, "");
            EXPECT_EQ(got.err, vector.messages(path));
        } else {
            EXPECT_EQ(got.exits, 0) << got.err;
            if (got.exits == 0) {
                EXPECT_EQ(config.values.at("data_dir").text, vector.data_dir);
            }
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut012) {  // trace: UT-analyze_terrain_common-012
    {
        SCOPED_TRACE("5339");
        MeshSet got;
        EXPECT_EQ(run_captured([&] { got = read_mesh_arg("5339"); }).exits, 0);
        EXPECT_EQ(got, MeshSet{"5339"});
    }
    {
        SCOPED_TRACE("0123");
        MeshSet got;
        EXPECT_EQ(run_captured([&] { got = read_mesh_arg("0123"); }).exits, 0);
        EXPECT_EQ(got, MeshSet{"0123"});
    }
    {
        SCOPED_TRACE("(i)");
        const TempDir tmp;
        write_file(tmp.sub("mesh.txt"),
                   "\x20\x35\x33\x33\x39\x20\x0D\x0A\x0A\x23\x20\x78\x0A\x35\x33\x34\x30\x0D\x0A\x35\x33\x33\x39\x0A");
        MeshSet got;
        EXPECT_EQ(run_captured([&] { got = read_mesh_arg(tmp.sub("mesh.txt")); }).exits, 0);
        EXPECT_EQ(got, (MeshSet{"5339", "5340"}));
    }
    {
        SCOPED_TRACE("(ii)");
        const TempDir tmp;
        write_file(tmp.sub("m.txt"), "5236\n");
        const ChangeDir cwd(tmp.path);
        MeshSet got;
        EXPECT_EQ(run_captured([&] { got = read_mesh_arg("m.txt"); }).exits, 0);
        EXPECT_EQ(got, MeshSet{"5236"});
    }
}

TEST(AnalyzeTerrainCommon, Ut013) {  // trace: UT-analyze_terrain_common-013
    const std::string fullwidth = "\xEF\xBC\x95\xEF\xBC\x93\xEF\xBC\x93\xEF\xBC\x99";  // U+FF15 FF13 FF13 FF19
    for (const char label : {'a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i'}) {
        SCOPED_TRACE(std::string("(") + label + ")");
        const TempDir tmp;
        const std::string path = tmp.sub("mesh.txt");
        std::string value = path;
        std::string message;
        if (label == 'a') {
            value = "";
            message = a1();
        } else if (label == 'b') {
            message = a2(path);
        } else if (label == 'c') {
            fs::create_directory(path);
            message = a3(path, "Is a directory");
        } else if (label == 'd') {
            write_file(path, "5339\n53a9\n5340\n12\n");
            message = a4(path, 2, "53a9");
        } else if (label == 'e') {
            write_file(path, fullwidth + "\n");
            message = a4(path, 1, fullwidth);
        } else if (label == 'f') {
            write_file(path, "# c\n\n");
            message = a5(path);
        } else if (label == 'g') {
            value = "533";
            message = a2(tmp.sub("533"));
        } else if (label == 'h') {
            write_file(path, "\xFF\xFE");
            message = a3(path, "UTF-8 として読めない");
        } else {
            value = "533";
            write_file(tmp.sub("533"), "5339\n");
        }
        const ChangeDir cwd(label == 'g' || label == 'i' ? tmp.path : ""s);
        MeshSet got_set;
        const Captured got = run_captured([&] { got_set = read_mesh_arg(value); });
        if (label == 'i') {
            EXPECT_EQ(got.exits, 0) << got.err;
            EXPECT_EQ(got_set, MeshSet{"5339"});
        } else {
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 2);
            EXPECT_EQ(got.out, "");
            EXPECT_EQ(got.err, message);
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut014) {  // trace: UT-analyze_terrain_common-014
    for (const char label : {'a', 'b', 'c', 'd', 'e', 'f', 'g'}) {
        SCOPED_TRACE(std::string("(") + label + ")");
        const TempDir tmp;
        const std::string path = tmp.sub("list.txt");
        std::string guidance;
        std::string message;  // 空なら止まらない
        MeshSet expected;
        if (label == 'a') {
            write_file(path, "5339\n5340\n");
            expected = {"5339", "5340"};
        } else if (label == 'b') {
            write_file(path, "");
        } else if (label == 'c') {
            guidance = "この案内";
            message = r1(path, "この案内");
        } else if (label == 'd') {
            message = r1(path, r_default_action(path));
        } else if (label == 'e') {
            write_file(path, "5339\n53a9\n");
            message = r3(path, 2, "53a9");
        } else if (label == 'f') {
            fs::create_directory(path);
            message = r2(path, "Is a directory");
        } else {
            write_file(path, "\xFF\xFE");
            message = r2(path, "UTF-8 として読めない");
        }
        MeshSet got_set;
        const Captured got = run_captured([&] { got_set = read_mesh_list_file(path, guidance); });
        if (message.empty()) {
            EXPECT_EQ(got.exits, 0) << got.err;
            EXPECT_EQ(got_set, expected);
        } else {
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 1);
            EXPECT_EQ(got.err, message);
        }
    }
    {
        SCOPED_TRACE("(h)");
        const TempDir near_dir;
        const TempDir far_dir;
        fs::create_directory(far_dir.sub("sub"));
        fs::create_directory_symlink(far_dir.sub("sub"), near_dir.sub("link"));
        write_file(near_dir.sub("list.txt"), "5339\n");
        write_file(far_dir.sub("list.txt"), "5340\n");
        MeshSet got_set;
        const Captured got =
            run_captured([&] { got_set = read_mesh_list_file(near_dir.path + "/link/../list.txt", ""); });
        EXPECT_EQ(got.exits, 0) << got.err;
        EXPECT_EQ(got_set, MeshSet{"5340"});
    }
}

TEST(AnalyzeTerrainCommon, Ut015) {  // trace: UT-analyze_terrain_common-015
    // LLD 2.1.3 のメッシュの読み方のテストベクトル（MV-01〜MV-21）の写し
    enum class Kind { set, error_line, not_utf8 };
    struct Vector {
        const char* id;
        std::string content;
        Kind kind;
        MeshSet meshes;    // Kind::set（空の集合を含む）
        int line_no;       // Kind::error_line
        std::string line;  // Kind::error_line
    };
    auto ok = [](const char* id, std::string content, MeshSet meshes) {
        return Vector{id, std::move(content), Kind::set, std::move(meshes), 0, ""};
    };
    auto bad = [](const char* id, std::string content, int line_no, std::string line) {
        return Vector{id, std::move(content), Kind::error_line, {}, line_no, std::move(line)};
    };
    auto utf = [](const char* id, std::string content) {
        return Vector{id, std::move(content), Kind::not_utf8, {}, 0, ""};
    };
    const std::string fullwidth = "\xEF\xBC\x95\xEF\xBC\x93\xEF\xBC\x93\xEF\xBC\x99";  // U+FF15 FF13 FF13 FF19
    const Vector vectors[] = {
        ok("MV-01", "5339\n", {"5339"}),
        ok("MV-02", " 5339 \r\n\t5340\n", {"5339", "5340"}),
        ok("MV-03", "\xEF\xBB\xBF" "5339\n", {"5339"}),
        ok("MV-04", "# c\n\n5339\n5339\n", {"5339"}),
        ok("MV-05", "5339", {"5339"}),
        ok("MV-06", "#only\n  \n", {}),
        ok("MV-07", "", {}),
        ok("MV-08", "#a\0b\n5339\n"s, {"5339"}),
        bad("MV-09", "5339\n53a9\n5340\n12\n", 2, "53a9"),
        bad("MV-10", "5339\n\xEF\xBB\xBF" "5340\n", 2, "\xEF\xBB\xBF" "5340"),
        bad("MV-11", "\xEF\xBB\xBF\xEF\xBB\xBF" "5339\n", 1, "\xEF\xBB\xBF" "5339"),
        bad("MV-12", std::string("53\0" "39\n", 6), 1, std::string("53\0" "39", 5)),
        bad("MV-13", fullwidth + "\n", 1, fullwidth),
        bad("MV-14", "5339\r5340\n", 1, "5339\r5340"),
        bad("MV-15", "\v5339\n", 1, "\v5339"),
        utf("MV-16", "\xFF\xFE"),
        utf("MV-17", "\xED\xA0\x80\n"),
        utf("MV-18", "#\xF4\x90\x80\x80\n5339\n"),
        utf("MV-19", "#\xF8\x88\x80\x80\x80\n5339\n"),
        utf("MV-20", "#\xC0\x80\n5339\n"),
        ok("MV-21", " # c\n5339\n", {"5339"}),
    };
    static_assert(std::size(vectors) == 21);
    for (const Vector& vector : vectors) {
        SCOPED_TRACE(vector.id);
        const TempDir tmp;
        const std::string path = tmp.sub("mesh.txt");
        write_file(path, vector.content);

        MeshSet arg_set;
        const Captured arg = run_captured([&] { arg_set = read_mesh_arg(path); });
        MeshSet list_set;
        const Captured list = run_captured([&] { list_set = read_mesh_list_file(path, ""); });

        if (vector.kind == Kind::set && !vector.meshes.empty()) {
            EXPECT_EQ(arg.exits, 0) << arg.err;
            EXPECT_EQ(arg_set, vector.meshes);
            EXPECT_EQ(list.exits, 0) << list.err;
            EXPECT_EQ(list_set, vector.meshes);
            continue;
        }
        EXPECT_EQ(arg.exits, 1);
        EXPECT_EQ(arg.code, 2);
        EXPECT_EQ(arg.out, "");
        if (vector.kind == Kind::set) {
            EXPECT_EQ(arg.err, a5(path));
            EXPECT_EQ(list.exits, 0) << list.err;
            EXPECT_EQ(list_set, MeshSet{});
            continue;
        }
        EXPECT_EQ(list.exits, 1);
        EXPECT_EQ(list.code, 1);
        if (vector.kind == Kind::error_line) {
            EXPECT_EQ(arg.err, a4(path, vector.line_no, vector.line));
            EXPECT_EQ(list.err, r3(path, vector.line_no, vector.line));
        } else {
            EXPECT_EQ(arg.err, a3(path, "UTF-8 として読めない"));
            EXPECT_EQ(list.err, r2(path, "UTF-8 として読めない"));
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut016) {  // trace: UT-analyze_terrain_common-016
    {
        SCOPED_TRACE("(a)");
        const Captured got = run_captured([] {
            log_info("x");
            log_warning("w", "a");
            log_error("e", "b");
        });
        EXPECT_EQ(got.out, "x\n");
        EXPECT_EQ(got.err, "WARNING: w\n対処: a\nERROR: e\n対処: b\n");
    }
    {
        SCOPED_TRACE("(b)");
        const Captured got = run_captured([] {
            log_info("m1\nm2");
            log_warning("w1\nw2", "a1\na2");
            log_error("w1\nw2", "a1\na2");
        });
        EXPECT_EQ(got.out, "m1\nm2\n");
        EXPECT_EQ(got.err, "WARNING: w1\nw2\n対処: a1\na2\nERROR: w1\nw2\n対処: a1\na2\n");
    }
}

TEST(AnalyzeTerrainCommon, Ut017) {  // trace: UT-analyze_terrain_common-017
    const LogChild child;
    ChildSpec spec = logged_spec(child, [](const Config& config, const StartTime& start) {
        start_test_log(config, start);
        log_info("hello");
        log_warning("w", "a");
    });
    spec.keys = {"data_dir", "log_dir", "prominence_primary_m"};
    const ChildResult got = run_child(spec);
    ASSERT_TRUE(exited(got));

    ASSERT_TRUE(fs::is_directory(child.log_dir));
    std::vector<std::string> head = start_lines(child);
    head.push_back("設定: [analysis] prominence_primary_m = 130（デフォルト）");
    std::vector<std::string> logged = head;
    logged.insert(logged.end(), {"hello", "WARNING: w", "対処: a"});
    EXPECT_EQ(head_of(log_lines(log_path_of(child, got.pid)), logged.size()), logged);
    head.push_back("hello");
    EXPECT_EQ(head_of(screen_lines(got.out), head.size()), head);
    EXPECT_EQ(got.err, "WARNING: w\n対処: a\n");
}

TEST(AnalyzeTerrainCommon, Ut018) {  // trace: UT-analyze_terrain_common-018
    struct Input {
        const char* label;
        std::function<void()> step;
        int code;
    };
    const std::vector<Input> inputs = {
        {"(a)", [] {}, 0},
        {"(b)", [] { throw ExitRequest(2); }, 2},
        {"(c)", [] { throw ExitRequest(1); }, 1},
        {"(d)", [] { throw ExitRequest(EXIT_OK); }, 0},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.label);
        const LogChild child;
        const ChildResult got = run_child(started_spec(child, input.step));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(WEXITSTATUS(got.status), input.code);
        const std::vector<std::string> logged = log_lines(log_path_of(child, got.pid));
        ASSERT_TRUE(ends_with_l3(logged, input.code));
        const std::vector<std::string> out = screen_lines(got.out);
        ASSERT_FALSE(out.empty());
        EXPECT_EQ(out.back(), logged.back());
    }
}

TEST(AnalyzeTerrainCommon, Ut019) {  // trace: UT-analyze_terrain_common-019
    struct Input {
        const char* label;
        std::function<void()> step;
        std::string message;
    };
    const std::vector<Input> inputs = {
        {"(a)", [] { throw std::runtime_error("x"); }, g7("std::runtime_error", "x")},
        {"(b)", [] { throw 42; }, g7("不明な型", "")},
        {"(c)", [] { std::terminate(); }, g7("std::terminate", "例外なしで呼ばれた")},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.label);
        const LogChild child;
        const ChildResult got = run_child(started_spec(child, input.step));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        EXPECT_EQ(got.err, input.message);
        // Traceback は出ない: 標準エラー出力は G7 だけで、ログファイルは G7 の直後が L3
        expect_message_before_l3(log_lines(log_path_of(child, got.pid)), input.message, 1);
    }
}

TEST(AnalyzeTerrainCommon, Ut020) {  // trace: UT-analyze_terrain_common-020
    struct Input {
        const char* name;
        int signum;
        int code;
    };
    for (const Input& input : {Input{"SIGTERM", SIGTERM, 143}, Input{"SIGINT", SIGINT, 130}}) {
        SCOPED_TRACE(input.name);
        const LogChild child;
        const ChildResult got = run_child(started_spec(child, [signum = input.signum] {
            try {
                kill(getpid(), signum);
                check_signal();
            } catch (...) {
                log_info("CLEANUP");
                throw;
            }
        }));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(WEXITSTATUS(got.status), input.code);
        EXPECT_EQ(count_line(screen_lines(got.out), "CLEANUP"), 1);
        EXPECT_TRUE(ends_with_l3(log_lines(log_path_of(child, got.pid)), input.code, input.name));
    }
}

TEST(AnalyzeTerrainCommon, Ut021) {  // trace: UT-analyze_terrain_common-021
    const LogChild child;
    const ChildResult got = run_child(started_spec(child, [] {
        kill(getpid(), SIGTERM);
        log_info("BEFORE");
        check_signal();
    }));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(count_line(screen_lines(got.out), "BEFORE"), 1);
    EXPECT_EQ(WEXITSTATUS(got.status), 143);
}

TEST(AnalyzeTerrainCommon, Ut022) {  // trace: UT-analyze_terrain_common-022
    struct Input {
        const char* label;
        int second;
    };
    for (const Input& input : {Input{"(a)", SIGTERM}, Input{"(b)", SIGINT}}) {
        SCOPED_TRACE(input.label);
        const LogChild child;
        const ChildResult got = run_child(started_spec(child, [second = input.second] {
            try {
                kill(getpid(), SIGTERM);
                check_signal();
            } catch (...) {
                kill(getpid(), second);
                check_signal();
                log_info("MARK");
                throw;
            }
        }));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(count_line(screen_lines(got.out), "MARK"), 1);
        EXPECT_EQ(WEXITSTATUS(got.status), 143);
        const std::vector<std::string> logged = log_lines(log_path_of(child, got.pid));
        EXPECT_EQ(count_prefix(logged, "終了: "), 1);
        EXPECT_TRUE(ends_with_l3(logged, 143, "SIGTERM"));
    }
}

TEST(AnalyzeTerrainCommon, Ut023) {  // trace: UT-analyze_terrain_common-023
    const LogChild child;
    const ChildResult got = run_child(logged_spec(child, [](const Config& config, const StartTime& start) {
        const std::time_t seconds = std::chrono::system_clock::to_time_t(start.wall);
        std::tm local{};
        localtime_r(&seconds, &local);
        std::array<char, 32> stamp{};
        std::strftime(stamp.data(), stamp.size(), "%Y%m%dT%H%M%S", &local);
        const std::string& log_dir = config.values.at("log_dir").text;
        fs::create_directories(log_dir);
        write_file(log_dir + "/test_common_" + stamp.data() + "_" + std::to_string(getpid()) + ".log", "");
        start_test_log(config, start);
    }));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(WEXITSTATUS(got.status), 1);
    const std::string placed = log_path_of(child, got.pid);
    EXPECT_EQ(got.err, g4(placed));
    EXPECT_EQ(read_bytes(placed), "");
}

TEST(AnalyzeTerrainCommon, Ut024) {  // trace: UT-analyze_terrain_common-024
    for (const char input : {'a', 'b', 'c'}) {
        SCOPED_TRACE(std::string("(") + input + ")");
        const LogChild child(input == 'b' ? "plain/logs" : "logs");
        if (input == 'a') {
            write_file(child.log_dir, "");
        } else if (input == 'b') {
            write_file(child.tmp.sub("plain"), "");
        }
        const std::string program = input == 'c' ? std::string(300, 'p') : "test_common"s;
        const ChildResult got = run_child(logged_spec(child, [program](const Config& config, const StartTime& start) {
            start_log(config.values.at("log_dir").text, config, program, {}, start);
        }));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        if (input == 'c') {
            // ログファイルの名前の時刻は形で照らし、その時刻を入れた全文と比べる
            std::smatch stamp;
            ASSERT_TRUE(std::regex_search(got.err, stamp, std::regex(R"(p_(\d{8}T\d{6})_)"))) << got.err;
            const std::string path =
                child.log_dir + "/" + program + "_" + stamp[1].str() + "_" + std::to_string(got.pid) + ".log";
            EXPECT_EQ(got.err, g3(path, "File name too long", child.config_path));
            ASSERT_TRUE(fs::is_directory(child.log_dir));
            EXPECT_EQ(names_in(child.log_dir), std::vector<std::string>{});
        } else {
            const std::string reason = input == 'a' ? "File exists" : "Not a directory";
            EXPECT_EQ(got.err, g3(child.log_dir, reason, child.config_path));
            for (const auto& entry : fs::recursive_directory_iterator(child.tmp.path)) {
                EXPECT_NE(entry.path().extension(), ".log") << entry.path();
            }
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut025) {  // trace: UT-analyze_terrain_common-025
    struct Input {
        char label;
        std::function<void()> step;
        std::string written;  // 標準出力で L1・L2 の後に出る行（(d) は照らさない）
    };
    const std::vector<Input> inputs = {
        {'a', [] { log_info("x"); }, "x"},
        {'b',
         [] {
             try {
                 log_info("x");
             } catch (const std::exception&) {
                 write_or_exit(1, "CAUGHT\n");
             }
         },
         "x"},
        {'c',
         [] {
             try {
                 log_info("x");
             } catch (...) {
                 log_info("要約");
                 throw;
             }
         },
         "x"},
        {'d', [] { throw std::runtime_error("x"); }, ""},
        {'e', [] { log_info("xxxxxxxxxx"); }, "xxxxxxxxxx"},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(std::string("(") + input.label + ")");
        const LogChild child;
        const ChildResult got = run_child(logged_spec(child, [&](const Config& config, const StartTime& start) {
            start_test_log(config, start);
            rlim_t limit = 0;
            if (input.label == 'e') {
                // ログファイルの大きさに 5 を足した値
                const std::string& log_dir = config.values.at("log_dir").text;
                limit = fs::file_size(log_dir + "/" + names_in(log_dir).at(0)) + 5;
            }
            limit_file_size(limit);
            input.step();
        }));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        const std::string path = log_path_of(child, got.pid);
        EXPECT_EQ(read_bytes(path).find("終了: "), std::string::npos);
        if (input.label == 'd') {
            EXPECT_EQ(got.err, g7("std::runtime_error", "x") + g5(path));
        } else {
            EXPECT_EQ(got.err, g5(path));
            std::vector<std::string> out = start_lines(child);
            out.push_back(input.written);
            EXPECT_EQ(got.out, join_lines(out));
        }
    }
}

TEST(AnalyzeTerrainCommon, Ut026) {  // trace: UT-analyze_terrain_common-026
    const LogChild child;
    const ChildResult got = run_child(started_spec(child, [] {
        if (signal(SIGXFSZ, SIG_IGN) == SIG_ERR || std::atexit(limit_file_size_to_zero) != 0) {
            std::_Exit(123);
        }
    }));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(WEXITSTATUS(got.status), 1);
    EXPECT_EQ(got.err, g6(log_path_of(child, got.pid)));
    EXPECT_EQ(count_prefix(screen_lines(got.out), "終了: "), 0);
}

TEST(AnalyzeTerrainCommon, Ut027) {  // trace: UT-analyze_terrain_common-027
    struct Input {
        const char* label;
        std::vector<std::string> args;
        std::vector<std::string> first;
    };
    const std::vector<Input> inputs = {
        {"(a)", {"--config", "/a b", "it's", ""}, {R"(開始: test_common --config '/a b' 'it'"'"'s' '')"}},
        {"(b)", {"x\ny"}, {"開始: test_common 'x", "y'"}},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.label);
        const LogChild child;
        const ChildResult got = run_child(logged_spec(child, [&](const Config& config, const StartTime& start) {
            start_test_log(config, start, input.args);
        }));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(head_of(log_lines(log_path_of(child, got.pid)), input.first.size()), input.first);
        EXPECT_EQ(head_of(screen_lines(got.out), input.first.size()), input.first);
    }
}

TEST(AnalyzeTerrainCommon, Ut028) {  // trace: UT-analyze_terrain_common-028
    {
        SCOPED_TRACE("(a)");
        const LogChild child;
        const ChildResult got = run_child(started_spec(child, [] {
            attach_broken_pipe(1);
            throw ExitRequest(2);
        }));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(WEXITSTATUS(got.status), 2);
        EXPECT_TRUE(ends_with_l3(log_lines(log_path_of(child, got.pid)), 2));
    }
    {
        SCOPED_TRACE("(b)");
        const LogChild child;
        const ChildResult got = run_child(started_spec(child, [] {
            attach_broken_pipe(1);
            log_info("x");
        }));
        ASSERT_TRUE(exited(got));
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        const std::vector<std::string> logged = log_lines(log_path_of(child, got.pid));
        EXPECT_TRUE(has_in_order(logged, screen_lines(g7("std::system_error", "標準出力: Broken pipe"))))
            << join_lines(logged);
        EXPECT_TRUE(ends_with_l3(logged, 1));
    }
}

TEST(AnalyzeTerrainCommon, Ut029) {  // trace: UT-analyze_terrain_common-029
    const LogChild child;
    const ChildResult got = run_child(started_spec(child, [] {
        attach_broken_pipe(2);
        throw std::runtime_error("x");
    }));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(WEXITSTATUS(got.status), 1);
    expect_message_before_l3(log_lines(log_path_of(child, got.pid)), g7("std::runtime_error", "x"), 1);
}

TEST(AnalyzeTerrainCommon, Ut030) {  // trace: UT-analyze_terrain_common-030
    const LogChild child;
    const ChildResult got = run_child(started_spec(child, [] {
        limit_file_size(0);
        attach_broken_pipe(2);
        try {
            try {
                log_info("x");
            } catch (const ExitRequest& e) {
                if (e.code == EXIT_ERROR) {
                    write_or_exit(1, "EXITREQUEST\n");
                }
                throw;
            }
        } catch (const std::exception&) {
            write_or_exit(1, "CAUGHT\n");
        }
    }));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(WEXITSTATUS(got.status), 1);
    const std::vector<std::string> out = screen_lines(got.out);
    EXPECT_EQ(count_line(out, "EXITREQUEST"), 1);
    EXPECT_EQ(count_line(out, "CAUGHT"), 0);
}

TEST(AnalyzeTerrainCommon, Ut031) {  // trace: UT-analyze_terrain_common-031
    const LogChild child;
    ChildSpec spec = started_spec(child, [] { throw ExitRequest(2); });
    spec.catch_exit_request = false;
    const ChildResult got = run_child(spec);
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(WEXITSTATUS(got.status), 2);
    EXPECT_EQ(got.err.find("予期しない例外で止まった"), std::string::npos) << got.err;
    const std::string path = log_path_of(child, got.pid);
    EXPECT_EQ(read_bytes(path).find("予期しない例外で止まった"), std::string::npos);
    EXPECT_TRUE(ends_with_l3(log_lines(path), 2));
}

TEST(AnalyzeTerrainCommon, Ut032) {  // trace: UT-analyze_terrain_common-032
    EXPECT_EQ(EXIT_OK, 0);
    EXPECT_EQ(EXIT_ERROR, 1);
    EXPECT_EQ(EXIT_USAGE, 2);
}

TEST(AnalyzeTerrainCommon, Ut033) {  // trace: UT-analyze_terrain_common-033
    const LogChild child;
    const ChildResult got = run_child(started_spec(child, [] {
        try {
            kill(getpid(), SIGTERM);
            check_signal();
        } catch (...) {
            throw std::runtime_error("cleanup");
        }
    }));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(WEXITSTATUS(got.status), 143);
    EXPECT_EQ(got.err, g7("std::runtime_error", "cleanup"));
    const std::vector<std::string> logged = log_lines(log_path_of(child, got.pid));
    EXPECT_TRUE(has_in_order(logged, screen_lines(g7("std::runtime_error", "cleanup")))) << join_lines(logged);
    EXPECT_TRUE(ends_with_l3(logged, 143, "SIGTERM"));
}

TEST(AnalyzeTerrainCommon, Ut034) {  // trace: UT-analyze_terrain_common-034
    const TempDir tmp;
    Config config;
    const Captured stopped = load(tmp.sub("none.ini"), six_keys, data_dir_only, config);
    ASSERT_EQ(stopped.exits, 1);

    const LogChild child;
    const ChildResult got = run_child(started_spec(child, [] {}));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(WEXITSTATUS(got.status), 0);
    EXPECT_TRUE(ends_with_l3(log_lines(log_path_of(child, got.pid)), 0));
}

TEST(AnalyzeTerrainCommon, Ut035) {  // trace: UT-analyze_terrain_common-035
    const LogChild child;
    const ChildResult got = run_child(started_spec(child, [] {
        limit_file_size(0);
        try {
            log_info("x");
        } catch (const ExitRequest&) {
            log_warning("w", "a");
            log_error("e", "b");
            std::exit(EXIT_OK);
        }
    }));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(WEXITSTATUS(got.status), 1);
    const std::string path = log_path_of(child, got.pid);
    EXPECT_EQ(got.err, g5(path) + "WARNING: w\n対処: a\nERROR: e\n対処: b\n");
    std::vector<std::string> out = start_lines(child);
    out.push_back("x");
    EXPECT_EQ(got.out, join_lines(out));
    const std::string logged = read_bytes(path);
    for (const char* absent : {"終了: ", "WARNING: w", "対処: a", "ERROR: e", "対処: b"}) {
        EXPECT_EQ(logged.find(absent), std::string::npos) << absent;
    }
}

TEST(AnalyzeTerrainCommon, Ut036) {  // trace: UT-analyze_terrain_common-036
    const LogChild child;
    const ChildResult got = run_child(logged_spec(child, [](const Config& config, const StartTime& start) {
        start_test_log(config, start);
        try {
            start_test_log(config, start);
        } catch (const std::logic_error&) {
            log_info("LOGIC");
        }
    }));
    ASSERT_TRUE(exited(got));
    EXPECT_EQ(count_line(screen_lines(got.out), "LOGIC"), 1);
    EXPECT_EQ(WEXITSTATUS(got.status), 0);
    EXPECT_EQ(names_in(child.log_dir).size(), 1u);
    const std::vector<std::string> logged = log_lines(log_path_of(child, got.pid));
    EXPECT_EQ(count_prefix(logged, "開始: "), 1);
    EXPECT_TRUE(ends_with_l3(logged, 0));
}

TEST(AnalyzeTerrainCommon, Ut037) {  // trace: UT-analyze_terrain_common-037
    enum class Function { config, arg, list };
    // (a) の (権限) は root では飛ばす。ほかの入力を先に行うため最後に置く
    for (const char input : {'b', 'c', 'd', 'a'}) {
        if (input == 'a' && geteuid() == 0) {
            GTEST_SKIP() << "(a) は root では確かめられない";
        }
        for (const Function function : {Function::config, Function::arg, Function::list}) {
            SCOPED_TRACE(std::string("(") + input + ") " +
                         (function == Function::config ? "load_config"
                          : function == Function::arg  ? "read_mesh_arg"
                                                       : "read_mesh_list_file"));
            const TempDir tmp;
            const std::string content = function == Function::config
                                            ? "[paths]\ndata_dir = " + tmp.sub("data") + "\n"
                                            : "5339\n"s;
            std::string path = tmp.sub("c.ini");
            std::string reason;
            if (input == 'a') {
                fs::create_directory(tmp.sub("locked"));
                path = tmp.sub("locked/c.ini");
                write_file(path, content);
                ASSERT_EQ(chmod(tmp.sub("locked").c_str(), 0000), 0);
                reason = "Permission denied";
            } else if (input == 'b') {
                ASSERT_EQ(mkfifo(path.c_str(), 0600), 0);
                reason = "通常のファイルでない";
            } else if (input == 'c') {
                write_file(tmp.sub("plain"), content);
                path = tmp.sub("plain/c.ini");
            } else {
                fs::create_directory(tmp.sub("real"));
                write_file(tmp.sub("real/c.ini"), content);
                fs::create_symlink(tmp.sub("real/c.ini"), path);
            }

            ChildSpec spec;
            spec.mark_exit_request = true;
            spec.step = [&] {
                if (function == Function::config) {
                    const Config config = load_config(path, two_keys, data_dir_only);
                    write_return_values({"data_dir " + config.values.at("data_dir").text});
                } else {
                    const MeshSet meshes =
                        function == Function::arg ? read_mesh_arg(path) : read_mesh_list_file(path, "");
                    write_return_values(std::vector<std::string>(meshes.begin(), meshes.end()));
                }
            };
            const ChildResult got = run_child(spec);
            if (input == 'a') {
                chmod(tmp.sub("locked").c_str(), 0755);
            }

            ASSERT_EQ(got.failure, "") << got.err;
            ASSERT_TRUE(WIFEXITED(got.status)) << got.status;

            std::string fragment;
            std::vector<std::string> returned;
            std::vector<std::string> marks;
            for (const std::string& line : split_lines(got.out, fragment)) {
                if (line.starts_with("RETURN_VALUE ") || line.starts_with("RETURN_END ")) {
                    returned.push_back(line);
                }
                if (line.starts_with("EXITREQUEST_CODE ")) {
                    marks.push_back(line);
                }
            }
            EXPECT_FALSE(fragment.starts_with("RETURN_")) << fragment;

            if (input == 'd') {
                EXPECT_EQ(WEXITSTATUS(got.status), EXIT_OK);
                EXPECT_EQ(got.err, "");
                EXPECT_EQ(marks, std::vector<std::string>{});
                const std::string value = function == Function::config ? "data_dir " + tmp.sub("data") : "5339"s;
                EXPECT_EQ(returned, (std::vector<std::string>{"RETURN_VALUE " + value, "RETURN_END 1"}));
                continue;
            }

            const int code = function == Function::list ? 1 : 2;
            std::string message;
            if (function == Function::config) {
                message = input == 'c' ? cf1(path) : cf2(path, reason);
            } else if (function == Function::arg) {
                message = input == 'c' ? a2(path) : a3(path, reason);
            } else {
                message = input == 'c' ? r1(path, r_default_action(path)) : r2(path, reason);
            }
            EXPECT_EQ(WEXITSTATUS(got.status), code);
            EXPECT_EQ(got.err, message);
            EXPECT_EQ(marks, std::vector<std::string>{"EXITREQUEST_CODE " + std::to_string(code)});
            EXPECT_EQ(returned, std::vector<std::string>{});
            if (code == 2) {
                EXPECT_EQ(got.out, "EXITREQUEST_CODE 2\n");
            }
        }
    }
}

}  // namespace
