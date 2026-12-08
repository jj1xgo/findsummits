#include "launch.hpp"

#include "common.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <unistd.h>

#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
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
