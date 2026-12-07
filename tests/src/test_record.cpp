#include "common.hpp"
#include "record.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/resource.h>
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
#include <filesystem>
#include <fstream>
#include <iterator>
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace {

namespace fs = std::filesystem;
using MeshSet = std::set<std::string>;

// ---- 一時のディレクトリとファイル ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_record_XXXXXX").string();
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

// 一時のディレクトリと、その下に作った csv_dir（UT 6.9 の「同じプロセス」の準備）
struct CsvDir {
    TempDir tmp{};
    std::string csv_dir = tmp.sub("csv");
    CsvDir() { fs::create_directory(csv_dir); }
    std::string sub(const std::string& name) const { return csv_dir + "/" + name; }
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

// ---- 同じプロセス ----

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
    int exits = 0;     // ExitRequest を捕まえた回数
    int code = -1;     // ExitRequest の code
    int invalid = 0;   // std::invalid_argument を捕まえた回数
    std::string what;  // std::invalid_argument の what()
    std::string err;
};

Captured write_captured(const MeshSet& meshes, const std::string& analysis_id, const std::string& csv_dir) {
    const TempDir capture;
    Captured result;
    std::fflush(nullptr);
    {
        const RedirectStderr err(capture.sub("stderr"));
        try {
            write_meshset(meshes, analysis_id, csv_dir);
        } catch (const ExitRequest& e) {
            ++result.exits;
            result.code = e.code;
        } catch (const std::invalid_argument& e) {
            ++result.invalid;
            result.what = e.what();
        }
        std::fflush(nullptr);
    }
    result.err = read_bytes(capture.sub("stderr"));
    return result;
}

// ---- メッセージ MW1（LLD 6.9.4 の文面の写し） ----

std::string mw1(const std::string& path, const std::string& reason, const std::string& csv_dir,
                const std::string& rerun) {
    return "ERROR: .meshset を書けない: " + path + ": " + reason + "\n対処: " + csv_dir +
           " の空きと権限を確かめてから、" + rerun + "\n";
}

const std::string rerun_normal =
    "止まったコマンドを同じ引数で起動し直す（それより前のメッシュの出力は残っていて、起動し直すと書き直す）";
const std::string rerun_wide_5 =
    "scripts/run_pipeline.sh --phase 3 --n 5 を起動し直す（設定ファイルを指定して起動したときは、同じ --config を付ける）";

// ---- 子のプロセス（書けない）（UT 6.9 の準備と UT 1.2 の待ちの上限） ----

struct ChildResult {
    std::string failure;  // 起動・待ち・回収の失敗（空なら無し）
    int status = 0;       // waitpid の終了状態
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

[[noreturn]] void child_main(rlim_t limit_bytes, const std::array<int, 2>& err_pipe, const MeshSet& meshes,
                             const std::string& analysis_id, const std::string& csv_dir) {
    setpgid(0, 0);
    if (dup2(err_pipe[1], 2) < 0) {
        std::_Exit(125);
    }
    close(err_pipe[0]);
    close(err_pipe[1]);
    rlimit limit{};
    if (signal(SIGXFSZ, SIG_IGN) == SIG_ERR || getrlimit(RLIMIT_FSIZE, &limit) != 0) {
        std::_Exit(124);
    }
    limit.rlim_cur = limit_bytes;
    if (setrlimit(RLIMIT_FSIZE, &limit) != 0) {
        std::_Exit(123);
    }
    try {
        write_meshset(meshes, analysis_id, csv_dir);
    } catch (const ExitRequest& e) {
        std::_Exit(e.code);
    } catch (...) {
        std::_Exit(99);
    }
    std::_Exit(EXIT_OK);
}

ChildResult write_in_child(rlim_t limit_bytes, const MeshSet& meshes, const std::string& analysis_id,
                           const std::string& csv_dir) {
    ChildResult result;
    std::array<int, 2> err_pipe{};
    if (pipe(err_pipe.data()) != 0) {
        result.failure = "pipe";
        return result;
    }
    std::fflush(nullptr);
    const auto deadline = std::chrono::steady_clock::now() + child_limit;
    const pid_t pid = fork();
    if (pid == 0) {
        child_main(limit_bytes, err_pipe, meshes, analysis_id, csv_dir);
    }
    close(err_pipe[1]);
    // pid が正でなければ kill を呼ばない（0 や -1 は自分のグループや全プロセスを指す）
    if (pid <= 0) {
        close(err_pipe[0]);
        result.failure = "fork";
        return result;
    }
    setpgid(pid, pid);

    pollfd fd{err_pipe[0], POLLIN, 0};
    bool timed_out = false;
    while (true) {
        const auto rest = std::chrono::duration_cast<std::chrono::milliseconds>(
            deadline - std::chrono::steady_clock::now());
        if (rest.count() <= 0) {
            timed_out = true;
            break;
        }
        const int ready = poll(&fd, 1, static_cast<int>(rest.count()));
        if (ready < 0 && errno != EINTR) {
            result.failure = "poll";
            break;
        }
        if (ready <= 0) {
            continue;
        }
        std::array<char, 4096> buffer{};
        const ssize_t n = read(fd.fd, buffer.data(), buffer.size());
        if (n > 0) {
            result.err.append(buffer.data(), static_cast<std::size_t>(n));
        } else if (n == 0 || errno != EINTR) {
            break;
        }
    }
    close(err_pipe[0]);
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

TEST(AnalyzeTerrainRecord, Ut001) {  // trace: UT-analyze_terrain_record-001
    const CsvDir dir;
    const Captured got = write_captured({"5238", "5239", "5339"}, "3-5339", dir.csv_dir);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("3-5339.meshset")), "5238\n5239\n5339\n");
    EXPECT_FALSE(fs::exists(dir.sub("3-5339.meshset.tmp")));
    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainRecord, Ut002) {  // trace: UT-analyze_terrain_record-002
    const CsvDir dir;
    const Captured got = write_captured({"5135", "5136", "5235", "5236"}, "4-5135-NW", dir.csv_dir);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("4-5135-NW.meshset")), "5135\n5136\n5235\n5236\n");
    EXPECT_FALSE(fs::exists(dir.sub("4-5135-NW.meshset.tmp")));
    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainRecord, Ut003) {  // trace: UT-analyze_terrain_record-003
    const CsvDir dir;
    const Captured got = write_captured({"5340", "0099", "5339"}, "3-5339", dir.csv_dir);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("3-5339.meshset")), "0099\n5339\n5340\n");
    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainRecord, Ut004) {  // trace: UT-analyze_terrain_record-004
    const CsvDir dir;
    write_file(dir.sub("3-5339.meshset"), "9999\n");
    write_file(dir.sub("3-5339.meshset.tmp"), "5238\n5239\n5240\n5338\n");
    const Captured got = write_captured({"5339"}, "3-5339", dir.csv_dir);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("3-5339.meshset")), "5339\n");
    EXPECT_FALSE(fs::exists(dir.sub("3-5339.meshset.tmp")));
    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainRecord, Ut005) {  // trace: UT-analyze_terrain_record-005
    {
        SCOPED_TRACE("(a)");
        const TempDir tmp;
        const std::string csv_dir = tmp.sub("missing");
        const Captured got = write_captured({"5339"}, "3-5339", csv_dir);
        EXPECT_EQ(got.exits, 1);
        EXPECT_EQ(got.code, 1);
        EXPECT_EQ(got.err, mw1(csv_dir + "/3-5339.meshset", "No such file or directory", csv_dir, rerun_normal));
    }
    {
        SCOPED_TRACE("(b)");
        const TempDir tmp;
        const std::string csv_dir = tmp.sub("missing");
        const Captured got = write_captured({"5135"}, "5-5135-SE", csv_dir);
        EXPECT_EQ(got.exits, 1);
        EXPECT_EQ(got.code, 1);
        EXPECT_EQ(got.err, mw1(csv_dir + "/5-5135-SE.meshset", "No such file or directory", csv_dir, rerun_wide_5));
    }
}

TEST(AnalyzeTerrainRecord, Ut006) {  // trace: UT-analyze_terrain_record-006
    const CsvDir dir;
    fs::create_directory(dir.sub("3-5339.meshset"));
    const Captured got = write_captured({"5339"}, "3-5339", dir.csv_dir);
    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 1);
    EXPECT_EQ(got.err, mw1(dir.sub("3-5339.meshset"), "Is a directory", dir.csv_dir, rerun_normal));
    EXPECT_FALSE(fs::exists(dir.sub("3-5339.meshset.tmp")));
    EXPECT_TRUE(fs::is_directory(dir.sub("3-5339.meshset")));
}

TEST(AnalyzeTerrainRecord, Ut007) {  // trace: UT-analyze_terrain_record-007
    struct Input {
        const char* mark;
        rlim_t limit;
    };
    for (const Input& input : {Input{"(a)", 0}, Input{"(b)", 5}}) {
        SCOPED_TRACE(input.mark);
        const CsvDir dir;
        write_file(dir.sub("3-5339.meshset"), "5339\n");
        const ChildResult got = write_in_child(input.limit, {"5238", "5339"}, "3-5339", dir.csv_dir);
        ASSERT_EQ(got.failure, "");
        ASSERT_TRUE(WIFEXITED(got.status));
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        EXPECT_EQ(got.err, mw1(dir.sub("3-5339.meshset"), "File too large", dir.csv_dir, rerun_normal));
        EXPECT_EQ(read_bytes(dir.sub("3-5339.meshset")), "5339\n");
        EXPECT_FALSE(fs::exists(dir.sub("3-5339.meshset.tmp")));
    }
}

TEST(AnalyzeTerrainRecord, Ut008) {  // trace: UT-analyze_terrain_record-008
    // csv_dir の渡し方
    enum class Dir { normal, empty, slash };
    struct Input {
        const char* mark;
        MeshSet meshes;
        std::string analysis_id;
        Dir csv_dir;
        bool check_what;
        std::string what;
    };
    const MeshSet meshes = {"5238", "5239", "5339"};  // UT-analyze_terrain_record-001 の値
    const std::string id = "3-5339";
    const std::string bad_dir = "write_meshset: csv_dir が空か / で終わる: ";
    const std::string bad_id = "write_meshset: analysis_id が解析識別子の形でない: ";
    const std::string bad_code = "write_meshset: meshes のコードが 4 桁の数字でない: ";
    const std::string arabic_3 = "\xD9\xA3";  // U+0663
    const std::vector<Input> inputs = {
        {"(a)", {}, id, Dir::normal, false, ""},
        {"(b)", {"5238", "5239", "5339", "53a9"}, id, Dir::normal, false, ""},
        {"(c)", {"5238", "5239", "5339", "53390"}, id, Dir::normal, false, ""},
        {"(d)", meshes, "3-533", Dir::normal, false, ""},
        {"(e)", meshes, "7-5135-NW", Dir::normal, false, ""},
        {"(f)", meshes, "4-5135", Dir::normal, false, ""},
        {"(g)", meshes, "3-5339-NW", Dir::normal, false, ""},
        {"(h)", meshes, "4-5135-nw", Dir::normal, false, ""},
        {"(i)", meshes, id, Dir::empty, false, ""},
        {"(j)", meshes, id, Dir::slash, false, ""},
        {"(k)", meshes, "", Dir::normal, true, bad_id},
        {"(l)", meshes, "3-53" + arabic_3, Dir::normal, true, bad_id + "3-53" + arabic_3},
        {"(m)", meshes, "4-5135-NN", Dir::normal, true, bad_id + "4-5135-NN"},
        {"(n)", {"533"}, id, Dir::normal, true, bad_code + "533"},
        {"(o)", {}, "3-533", Dir::empty, true, bad_dir},
        {"(p)", {}, "3-533", Dir::normal, true, bad_id + "3-533"},
        {"(q)", meshes, "3-533" + arabic_3, Dir::normal, true, bad_id + "3-533" + arabic_3},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const CsvDir dir;
        std::string csv_dir = dir.csv_dir;
        if (input.csv_dir == Dir::empty) {
            csv_dir = "";
        } else if (input.csv_dir == Dir::slash) {
            csv_dir += "/";
        }
        const Captured got = write_captured(input.meshes, input.analysis_id, csv_dir);
        EXPECT_EQ(got.invalid, 1);
        EXPECT_EQ(got.err, "");
        if (input.csv_dir == Dir::normal) {  // (i)(j)(o) を除く
            EXPECT_TRUE(fs::is_empty(dir.csv_dir));
        }
        if (input.check_what) {
            EXPECT_EQ(got.what, input.what);
        }
    }
}

}  // namespace
