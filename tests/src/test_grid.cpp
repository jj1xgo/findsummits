#include "common.hpp"
#include "convert.hpp"
#include "grid.hpp"

#include <gtest/gtest.h>

#include <opencv2/core.hpp>
#include <opencv2/imgcodecs.hpp>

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
#include <cstdint>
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
using Meshes = std::set<std::string>;
using Strings = std::vector<std::string>;

// ---- 一時のディレクトリとファイル ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_grid_XXXXXX").string();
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

TileImage read_tile_captured(const std::string& path) {
    TileImage tile;
    run_captured([&] { tile = read_tile(path); });
    return tile;
}

// ---- タイルを置く（UT 6.4 の準備） ----

// UT は色を RGB で書く。OpenCV の並びは B・G・R
cv::Vec3b rgb(int r, int g, int b) {
    return {static_cast<unsigned char>(b), static_cast<unsigned char>(g), static_cast<unsigned char>(r)};
}

const cv::Vec3b color_100m = rgb(0, 39, 16);
const cv::Vec3b color_200m = rgb(0, 78, 32);

// 256×256 の 1 色のタイル
cv::Mat solid_tile(const cv::Vec3b& color) {
    return cv::Mat(256, 256, CV_8UC3, cv::Scalar(color[0], color[1], color[2]));
}

void write_png(const std::string& path, const cv::Mat& image) {
    if (!cv::imwrite(path, image)) {
        throw std::runtime_error("write_png: " + path);
    }
}

// <tiles_dir>/<サービス名>/<z>/<x>/<y>.png にディレクトリを作ってから書き、そのパスを返す
std::string put_tile(const std::string& tiles_dir, const std::string& service, int z, int x, int y,
                     const cv::Mat& image) {
    const std::string dir = tiles_dir + "/" + service + "/" + std::to_string(z) + "/" + std::to_string(x);
    fs::create_directories(dir);
    const std::string path = dir + "/" + std::to_string(y) + ".png";
    write_png(path, image);
    return path;
}

// 256×256 の CV_8UC3 で、全画素が cv::Vec3b(0, 0, 128)
void expect_no_data_image(const cv::Mat& image) {
    ASSERT_EQ(image.type(), CV_8UC3);
    ASSERT_EQ(image.rows, 256);
    ASSERT_EQ(image.cols, 256);
    int differs = 0;
    for (int row = 0; row < image.rows; ++row) {
        for (int col = 0; col < image.cols; ++col) {
            differs += image.at<cv::Vec3b>(row, col) != cv::Vec3b(0, 0, 128) ? 1 : 0;
        }
    }
    EXPECT_EQ(differs, 0);
}

// 抜けるときに権限を 0o600 に戻す（UT 010 の後始末）
struct RestoreMode {
    std::string path;
    ~RestoreMode() { chmod(path.c_str(), 0600); }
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

// 子は start_log を呼んでから step を行う。mark_exit_request が真なら UT 6.12 の「ExitRequest の印」を書く
[[noreturn]] void child_main(const std::string& config_path, const std::function<void()>& step,
                             bool mark_exit_request, const std::array<int, 2>& out_pipe,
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
        if (mark_exit_request) {
            write_or_exit(1, "EXITREQUEST_CODE " + std::to_string(e.code) + "\n");
        }
        std::exit(e.code);
    } catch (...) {
        std::terminate();
    }
    std::exit(EXIT_OK);
}

// 親が一時のディレクトリに子の設定ファイルを置き、子を起こして待つ
ChildResult run_child(const std::function<void()>& step, bool mark_exit_request = false) {
    const TempDir tmp;
    const std::string config_path = tmp.sub("c.ini");
    write_file(config_path, "[paths]\ndata_dir = " + tmp.sub("data") + "\nlog_dir = " + tmp.sub("logs") + "\n");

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
        child_main(config_path, step, mark_exit_request, out_pipe, err_pipe);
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

// 子の標準出力の印の行
struct Marks {
    Strings returned;       // RETURN_VALUE・RETURN_END の行
    Strings exit_requests;  // EXITREQUEST_CODE の行
    std::string fragment;   // \n で終わらない最後の断片
};

// \n のバイトでだけ行に分ける（start_log の L1〜L3 などのほかの行は取り出さない）
Marks read_marks(const std::string& out) {
    Marks marks;
    std::size_t start = 0;
    for (std::size_t end = out.find('\n'); end != std::string::npos; end = out.find('\n', start)) {
        const std::string line = out.substr(start, end - start);
        start = end + 1;
        if (line.starts_with("RETURN_VALUE ") || line.starts_with("RETURN_END ")) {
            marks.returned.push_back(line);
        }
        if (line.starts_with("EXITREQUEST_CODE ")) {
            marks.exit_requests.push_back(line);
        }
    }
    marks.fragment = out.substr(start);
    return marks;
}

}  // namespace

// ---- tile_range ----

TEST(AnalyzeTerrainGrid, Ut001) {  // trace: UT-analyze_terrain_grid-001
    struct Row {
        Meshes meshes;
        int x_min;
        int x_max;
        int y_min;
        int y_max;
        double south;
        double west;
        double north;
        double east;
    };
    const std::vector<Row> rows{
        // 2.4 の表 4（ズーム 15）。bbox は 2.4 の表 1
        {{"4934"}, 28580, 28671, 13162, 13235, 32.666666666666664, 134.0, 33.333333333333336, 135.0},
        {{"5235"}, 28672, 28763, 12942, 13016, 34.666666666666664, 135.0, 35.333333333333336, 136.0},
        {{"5339"}, 29036, 29127, 12867, 12942, 35.333333333333336, 139.0, 36.0, 140.0},
        {{"6848"}, 29855, 29946, 11657, 11744, 45.333333333333336, 148.0, 46.0, 149.0},
        // 2.4 の表 8
        {{"4934", "5034"}, 28580, 28671, 13089, 13235, 32.666666666666664, 134.0, 34.0, 135.0},
        {{"5235", "5336"}, 28672, 28854, 12867, 13016, 34.666666666666664, 135.0, 36.0, 137.0},
        {{"4934", "5235"}, 28580, 28763, 12942, 13235, 32.666666666666664, 134.0, 35.333333333333336, 136.0},
    };
    for (const Row& row : rows) {
        SCOPED_TRACE(*row.meshes.begin() + "〜" + *row.meshes.rbegin());
        const AnalysisBox box = tile_range(row.meshes);
        EXPECT_EQ(box.x_min, row.x_min);
        EXPECT_EQ(box.x_max, row.x_max);
        EXPECT_EQ(box.y_min, row.y_min);
        EXPECT_EQ(box.y_max, row.y_max);
        EXPECT_EQ(box.bbox.south, row.south);
        EXPECT_EQ(box.bbox.west, row.west);
        EXPECT_EQ(box.bbox.north, row.north);
        EXPECT_EQ(box.bbox.east, row.east);
    }
}

TEST(AnalyzeTerrainGrid, Ut002) {  // trace: UT-analyze_terrain_grid-002
    const std::vector<std::pair<std::string, Meshes>> inputs{
        {"(a)", {}},       {"(b)", {"53a9"}}, {"(c)", {"0035"}},        {"(d)", {"9935"}},
        {"(e)", {"5200"}}, {"(f)", {"5279"}}, {"(g)", {"5235", "533"}},
    };
    for (const auto& [mark, meshes] : inputs) {
        SCOPED_TRACE(mark);
        EXPECT_THROW(tile_range(meshes), std::invalid_argument);
    }
    EXPECT_NO_THROW(tile_range({"0101"}));
    EXPECT_NO_THROW(tile_range({"9878"}));
}

// ---- 画素の関数 ----

TEST(AnalyzeTerrainGrid, Ut003) {  // trace: UT-analyze_terrain_grid-003
    const cv::Vec3b a = rgb(0, 39, 16);
    const cv::Vec3b b = rgb(0, 78, 32);
    const cv::Vec3b c = rgb(0, 117, 48);
    const cv::Vec3b d = rgb(0, 156, 64);
    const cv::Vec3b n = rgb(128, 0, 0);
    EXPECT_EQ(select_dem_rgb(a, b, c, d), a) << "(a)";
    EXPECT_EQ(select_dem_rgb(n, b, c, d), b) << "(b)";
    EXPECT_EQ(select_dem_rgb(n, n, c, d), c) << "(c)";
    EXPECT_EQ(select_dem_rgb(n, n, n, d), d) << "(d)";
    EXPECT_EQ(select_dem_rgb(n, n, n, n), cv::Vec3b(0, 0, 128)) << "(e)";
    EXPECT_EQ(select_dem_rgb(rgb(128, 0, 1), b, c, d), rgb(128, 0, 1)) << "(f)";
    EXPECT_EQ(select_dem_rgb(n, b, n, d), b) << "(g)";
}

TEST(AnalyzeTerrainGrid, Ut004) {  // trace: UT-analyze_terrain_grid-004
    struct Input {
        std::string mark;
        cv::Vec3b bgr;
        std::int32_t x;
        float elevation;
    };
    const std::vector<Input> inputs{
        {"(a)", rgb(0, 39, 16), 10000, 10000.0f / 100.0f},
        {"(b)", rgb(0, 0, 0), 0, 0.0f},
        {"(c)", rgb(127, 255, 255), 8388607, 8388607.0f / 100.0f},
        {"(d)", rgb(128, 0, 0), 8388608, -9999.0f},
        {"(e)", rgb(128, 0, 1), 8388609, -8388607.0f / 100.0f},
        {"(f)", rgb(240, 190, 36), 15777316, -999900.0f / 100.0f},
        {"(g)", rgb(255, 255, 255), 16777215, -1.0f / 100.0f},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const DecodedElevation got = decode_signed_elevation(input.bgr);
        EXPECT_EQ(got.x, input.x);
        EXPECT_EQ(got.elevation, input.elevation);
    }
}

TEST(AnalyzeTerrainGrid, Ut005) {  // trace: UT-analyze_terrain_grid-005
    EXPECT_EQ(clamp_to_sea_level(8388608, -9999.0f), -9999.0f) << "(a)";
    EXPECT_EQ(clamp_to_sea_level(15777316, -9999.0f), 0.0f) << "(b)";
    EXPECT_EQ(clamp_to_sea_level(16777215, -0.01f), 0.0f) << "(c)";
    EXPECT_EQ(clamp_to_sea_level(10000, 100.0f), 100.0f) << "(d)";
    EXPECT_EQ(clamp_to_sea_level(0, 0.0f), 0.0f) << "(e)";
}

TEST(AnalyzeTerrainGrid, Ut006) {  // trace: UT-analyze_terrain_grid-006
    // 2.4 の表 7 の画素
    EXPECT_EQ(pixel_center_mesh({7374984, 3685299}), "3236");
    EXPECT_EQ(pixel_center_mesh({7374984, 3685300}), "3136");
    EXPECT_EQ(pixel_center_mesh({7153617, 3553537}), "3926");
    EXPECT_EQ(pixel_center_mesh({7153618, 3553537}), "3927");
    EXPECT_EQ(pixel_center_mesh({7340031, 3322709}), "5234");
    EXPECT_EQ(pixel_center_mesh({7340032, 3322709}), "5235");
}

// ---- read_tile ----

TEST(AnalyzeTerrainGrid, Ut007) {  // trace: UT-analyze_terrain_grid-007
    const TempDir tmp;
    cv::Mat image = solid_tile(color_100m);
    image.at<cv::Vec3b>(5, 3) = color_200m;
    const std::string path = put_tile(tmp.sub("tiles"), "dem5a_png", 15, 28700, 12980, image);

    const TileImage got = read_tile_captured(path);

    EXPECT_FALSE(got.unreadable);
    EXPECT_EQ(got.reason, "");
    ASSERT_EQ(got.bgr.type(), CV_8UC3);
    ASSERT_EQ(got.bgr.rows, 256);
    ASSERT_EQ(got.bgr.cols, 256);
    EXPECT_EQ(got.bgr.at<cv::Vec3b>(5, 3), cv::Vec3b(32, 78, 0));
    EXPECT_EQ(got.bgr.at<cv::Vec3b>(0, 0), cv::Vec3b(16, 39, 0));
}

TEST(AnalyzeTerrainGrid, Ut008) {  // trace: UT-analyze_terrain_grid-008
    const TempDir tmp;
    write_file(tmp.sub("plain"), "x");
    const std::vector<std::pair<std::string, std::string>> inputs{
        {"(a)", tmp.sub("missing.png")},
        {"(b)", tmp.sub("plain/1.png")},
    };
    for (const auto& [mark, path] : inputs) {
        SCOPED_TRACE(mark);
        const TileImage got = read_tile_captured(path);
        EXPECT_FALSE(got.unreadable);
        EXPECT_EQ(got.reason, "");
        expect_no_data_image(got.bgr);
    }
}

TEST(AnalyzeTerrainGrid, Ut009) {  // trace: UT-analyze_terrain_grid-009
    const TempDir tmp;
    const std::string signature = "\x89PNG\r\n\x1a\n";
    write_file(tmp.sub("a.png"), "<?xml version=\"1.0\"?>");
    write_file(tmp.sub("b.png"), "");
    write_file(tmp.sub("c.png"), signature.substr(0, 7));
    write_file(tmp.sub("d.png"), signature + "xxxx");
    ASSERT_TRUE(fs::create_directory(tmp.sub("e.png")));
    write_png(tmp.sub("f.png"), cv::Mat(256, 256, CV_8UC4, cv::Scalar(16, 39, 0, 255)));
    write_png(tmp.sub("g.png"), cv::Mat(256, 256, CV_16UC3, cv::Scalar(16, 39, 0)));
    write_png(tmp.sub("h.png"), cv::Mat(256, 256, CV_8UC1, cv::Scalar(16)));
    write_png(tmp.sub("i.png"), cv::Mat(256, 255, CV_8UC3, cv::Scalar(16, 39, 0)));
    write_png(tmp.sub("j.png"), cv::Mat(255, 256, CV_8UC3, cv::Scalar(16, 39, 0)));

    const std::vector<std::pair<std::string, std::string>> inputs{
        {"a", "PNG の署名でない"},
        {"b", "PNG の署名でない"},
        {"c", "PNG の署名でない"},
        {"d", "PNG として読めない"},
        {"e", "PNG として読めない（Is a directory）"},
        {"f", "8 ビット・3 チャンネルでない"},
        {"g", "8 ビット・3 チャンネルでない"},
        {"h", "8 ビット・3 チャンネルでない"},
        {"i", "256×256 画素でない"},
        {"j", "256×256 画素でない"},
    };
    for (const auto& [name, reason] : inputs) {
        SCOPED_TRACE("(" + name + ")");
        const TileImage got = read_tile_captured(tmp.sub(name + ".png"));
        EXPECT_TRUE(got.unreadable);
        EXPECT_EQ(got.reason, reason);
        expect_no_data_image(got.bgr);
    }
}

TEST(AnalyzeTerrainGrid, Ut010) {  // trace: UT-analyze_terrain_grid-010
    if (geteuid() == 0) {
        GTEST_SKIP() << "root は権限で開けない形を作れない";
    }
    const TempDir tmp;
    const std::string path = tmp.sub("x.png");
    write_png(path, solid_tile(color_100m));
    ASSERT_EQ(chmod(path.c_str(), 0000), 0);
    const RestoreMode restore{path};

    const TileImage got = read_tile_captured(path);

    EXPECT_TRUE(got.unreadable);
    EXPECT_EQ(got.reason, "PNG として読めない（Permission denied）");
}

TEST(AnalyzeTerrainGrid, Ut025) {  // trace: UT-analyze_terrain_grid-025
    const TempDir tmp;
    const std::string path = tmp.sub("x.png");
    ASSERT_EQ(mkfifo(path.c_str(), 0600), 0);

    const ChildResult got = run_child([&] {
        const TileImage tile = read_tile(path);
        write_return_values({"unreadable "s + (tile.unreadable ? "true" : "false"), "reason " + tile.reason});
    });

    ASSERT_EQ(got.failure, "") << got.err;
    ASSERT_TRUE(WIFEXITED(got.status)) << got.status;
    EXPECT_EQ(WEXITSTATUS(got.status), EXIT_OK);
    const Marks marks = read_marks(got.out);
    EXPECT_EQ(marks.returned,
              (Strings{"RETURN_VALUE unreadable true", "RETURN_VALUE reason PNG の署名でない", "RETURN_END 2"}));
    EXPECT_FALSE(marks.fragment.starts_with("RETURN_")) << marks.fragment;
}
