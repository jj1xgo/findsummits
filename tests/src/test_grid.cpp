#include "common.hpp"
#include "convert.hpp"
#include "grid.hpp"

#include <gtest/gtest.h>

#include <opencv2/core.hpp>
#include <opencv2/imgcodecs.hpp>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/inotify.h>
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
#include <map>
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
using Picks = std::map<GridXY, Z15Pixel>;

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

// fork の後に親が行う処理。子の pid と子を待つ期限を受け、失敗の理由（無ければ空）を返す
using ParentTask = std::function<std::string(pid_t, std::chrono::steady_clock::time_point)>;

// 子は start_log を呼んでから step を行う。before_log は記述子の付け替えの直後（start_log より前）に行う。
// mark_exit_request が真なら UT 6.12 の「ExitRequest の印」を書く
[[noreturn]] void child_main(const std::string& config_path, const std::function<void()>& step,
                             bool mark_exit_request, const std::function<void()>& before_log,
                             const std::array<int, 2>& out_pipe, const std::array<int, 2>& err_pipe) {
    setpgid(0, 0);
    if (dup2(out_pipe[1], 1) < 0 || dup2(err_pipe[1], 2) < 0) {
        std::_Exit(125);
    }
    for (const int fd : {out_pipe[0], out_pipe[1], err_pipe[0], err_pipe[1]}) {
        close(fd);
    }
    if (before_log) {
        before_log();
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
ChildResult run_child(const std::function<void()>& step, bool mark_exit_request = false,
                      const std::function<void()>& before_log = {}, const ParentTask& parent_task = {}) {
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
        child_main(config_path, step, mark_exit_request, before_log, out_pipe, err_pipe);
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
    if (parent_task) {
        result.failure = parent_task(pid, deadline);
    }
    while (result.failure.empty() && open_pipes > 0) {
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

// ---- タイルとグリッドの補助（UT 6.4 の準備） ----

const cv::Vec3b color_50m = rgb(0, 19, 136);
const cv::Vec3b color_70m = rgb(0, 27, 88);
const cv::Vec3b color_300m = rgb(0, 117, 48);
const cv::Vec3b color_400m = rgb(0, 156, 64);
const cv::Vec3b color_500m = rgb(0, 195, 80);
const cv::Vec3b color_no_data = rgb(128, 0, 0);

// 期待の標高（UT 6.4 の準備: static_cast<float>(x) / 100.0f）
float meters(int x) { return static_cast<float>(x) / 100.0f; }

std::string make_tiles_dir(const TempDir& tmp) {
    const std::string tiles = tmp.sub("tiles");
    fs::create_directories(tiles);
    return tiles;
}

// 列 0〜127 が left、列 128〜255 が right のタイル
cv::Mat split_tile(const cv::Vec3b& left, const cv::Vec3b& right) {
    cv::Mat image = solid_tile(left);
    image.colRange(128, 256).setTo(cv::Scalar(right[0], right[1], right[2]));
    return image;
}

// 中身が XML のファイル（PNG の署名でないタイル）を置く
void put_xml_tile(const std::string& tiles_dir, const std::string& service, int z, int x, int y) {
    const std::string dir = tiles_dir + "/" + service + "/" + std::to_string(z) + "/" + std::to_string(x);
    fs::create_directories(dir);
    write_file(dir + "/" + std::to_string(y) + ".png", "<?xml version=\"1.0\"?>");
}

// 65,536 画素のうち、expected(列, 行) と違う画素の数（大きさが違えば -1）
int count_differences(const std::vector<float>& values, const std::function<float(int, int)>& expected) {
    if (values.size() != 65536) {
        return -1;
    }
    int differs = 0;
    for (int j = 0; j < 256; ++j) {
        for (int i = 0; i < 256; ++i) {
            differs += values[static_cast<std::size_t>(j * 256 + i)] != expected(i, j) ? 1 : 0;
        }
    }
    return differs;
}

float grid_at(const ElevationGrid& grid, int px, int py) {
    return grid.values.at(static_cast<std::size_t>(static_cast<std::int64_t>(py) * grid.width + px));
}

// 外周の画素のうち 0.0f でないものの数
int count_nonzero_border(const ElevationGrid& grid) {
    int nonzero = 0;
    for (int px = 0; px < grid.width; ++px) {
        nonzero += grid_at(grid, px, 0) != 0.0f ? 1 : 0;
        nonzero += grid_at(grid, px, grid.height - 1) != 0.0f ? 1 : 0;
    }
    for (int py = 0; py < grid.height; ++py) {
        nonzero += grid_at(grid, 0, py) != 0.0f ? 1 : 0;
        nonzero += grid_at(grid, grid.width - 1, py) != 0.0f ? 1 : 0;
    }
    return nonzero;
}

void expect_same_box(const AnalysisBox& got, const AnalysisBox& expected) {
    EXPECT_EQ(got.bbox.south, expected.bbox.south);
    EXPECT_EQ(got.bbox.west, expected.bbox.west);
    EXPECT_EQ(got.bbox.north, expected.bbox.north);
    EXPECT_EQ(got.bbox.east, expected.bbox.east);
    EXPECT_EQ(got.x_min, expected.x_min);
    EXPECT_EQ(got.x_max, expected.x_max);
    EXPECT_EQ(got.y_min, expected.y_min);
    EXPECT_EQ(got.y_max, expected.y_max);
}

TargetPeak peak_at(int gx, int gy) { return TargetPeak{{}, {gx, gy}}; }

// LLD 6.4.4 の TR1 の 2 行
std::string tr1_message(const std::string& entries, const std::string& meshes) {
    return "ERROR: 読めない標高タイルがある: " + entries + "\n" +
           "対処: 挙げたファイルを消してから、それを取得範囲に含むメッシュ " + meshes +
           " のメッシュごとに venv/bin/python3 scripts/fetch_tiles.py --mesh <コード> を起動してタイルを取り直し、"
           "解析を起動し直す（消さずに取り直すと、提供元のタイルが変わっていなければ取り直さない。"
           "設定ファイルを指定して起動したときは、どちらにも同じ --config を付ける）\n";
}

// prefix で始まる行があるか
bool has_line_starting(const std::string& text, const std::string& prefix) {
    return text.starts_with(prefix) || text.find("\n" + prefix) != std::string::npos;
}

// ---- inotify（UT 021） ----

struct UniqueFd {
    int fd = -1;
    explicit UniqueFd(int descriptor) : fd(descriptor) {}
    UniqueFd(const UniqueFd&) = delete;
    UniqueFd& operator=(const UniqueFd&) = delete;
    ~UniqueFd() { reset(); }
    void reset() {
        if (fd >= 0) {
            close(fd);
            fd = -1;
        }
    }
};

struct FileEvent {
    std::string name;
    std::uint32_t mask = 0;
};

// 非ブロックの inotify の記述子から、読めるだけ読む。EAGAIN でない失敗は理由を返す
std::string read_events(int fd, std::vector<FileEvent>& events) {
    std::array<char, 4096> buffer{};
    while (true) {
        const ssize_t n = read(fd, buffer.data(), buffer.size());
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno == EAGAIN) {
                return {};
            }
            return "inotify の read の失敗: "s + std::strerror(errno);
        }
        if (n == 0) {
            return "inotify の read が 0 を返した";
        }
        std::size_t offset = 0;
        while (offset < static_cast<std::size_t>(n)) {
            inotify_event header{};
            std::memcpy(&header, buffer.data() + offset, sizeof header);
            const char* name = buffer.data() + offset + sizeof header;
            events.push_back({header.len > 0 ? std::string(name) : std::string(), header.mask});
            offset += sizeof header + header.len;
        }
    }
}

// name の事象を wanted の順に読むまで待つ
std::string wait_for_events(int fd, const std::string& name, const std::vector<std::uint32_t>& wanted,
                            std::chrono::steady_clock::time_point deadline) {
    std::size_t seen = 0;
    while (seen < wanted.size()) {
        const auto rest = std::chrono::duration_cast<std::chrono::milliseconds>(
            deadline - std::chrono::steady_clock::now());
        if (rest.count() <= 0) {
            return "inotify の事象を待つ期限を超えた（読めた順の数: " + std::to_string(seen) + "）";
        }
        pollfd watched{fd, POLLIN, 0};
        if (poll(&watched, 1, static_cast<int>(rest.count())) < 0 && errno != EINTR) {
            return "poll の失敗: "s + std::strerror(errno);
        }
        std::vector<FileEvent> events;
        const std::string failure = read_events(fd, events);
        if (!failure.empty()) {
            return failure;
        }
        for (const FileEvent& event : events) {
            if (seen < wanted.size() && event.name == name && (event.mask & wanted[seen]) != 0) {
                ++seen;
            }
        }
    }
    return {};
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
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(select_dem_rgb(a, b, c, d), a);
    }
    {
        SCOPED_TRACE("(b)");
        EXPECT_EQ(select_dem_rgb(n, b, c, d), b);
    }
    {
        SCOPED_TRACE("(c)");
        EXPECT_EQ(select_dem_rgb(n, n, c, d), c);
    }
    {
        SCOPED_TRACE("(d)");
        EXPECT_EQ(select_dem_rgb(n, n, n, d), d);
    }
    {
        SCOPED_TRACE("(e)");
        EXPECT_EQ(select_dem_rgb(n, n, n, n), cv::Vec3b(0, 0, 128));
    }
    {
        SCOPED_TRACE("(f)");
        EXPECT_EQ(select_dem_rgb(rgb(128, 0, 1), b, c, d), rgb(128, 0, 1));
    }
    {
        SCOPED_TRACE("(g)");
        EXPECT_EQ(select_dem_rgb(n, b, n, d), b);
    }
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
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(clamp_to_sea_level(8388608, -9999.0f), -9999.0f);
    }
    {
        SCOPED_TRACE("(b)");
        EXPECT_EQ(clamp_to_sea_level(15777316, -9999.0f), 0.0f);
    }
    {
        SCOPED_TRACE("(c)");
        EXPECT_EQ(clamp_to_sea_level(16777215, -0.01f), 0.0f);
    }
    {
        SCOPED_TRACE("(d)");
        EXPECT_EQ(clamp_to_sea_level(10000, 100.0f), 100.0f);
    }
    {
        SCOPED_TRACE("(e)");
        EXPECT_EQ(clamp_to_sea_level(0, 0.0f), 0.0f);
    }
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

// ---- build_tile_elevation ----

TEST(AnalyzeTerrainGrid, Ut011) {  // trace: UT-analyze_terrain_grid-011
    const TileXY tile{28700, 12980};
    const Meshes meshes{"5235"};
    const MeshBounds bbox = tile_range(meshes).bbox;
    {
        SCOPED_TRACE("(a)");
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        put_tile(tiles, "dem5a_png", 15, 28700, 12980, split_tile(color_100m, color_no_data));
        put_tile(tiles, "dem5b_png", 15, 28700, 12980, solid_tile(color_200m));
        const TileElevation got = build_tile_elevation(tile, meshes, bbox, tiles);
        EXPECT_EQ(count_differences(got.values, [](int i, int) { return i < 128 ? meters(10000) : meters(20000); }),
                  0);
        EXPECT_TRUE(got.unreadable.empty());
    }
    {
        SCOPED_TRACE("(b)");
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        const TileElevation got = build_tile_elevation(tile, meshes, bbox, tiles);
        EXPECT_EQ(count_differences(got.values, [](int, int) { return -9999.0f; }), 0);
    }
    {
        SCOPED_TRACE("(c)");
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        cv::Mat image = solid_tile(color_100m);
        image.at<cv::Vec3b>(0, 0) = rgb(255, 255, 255);
        put_tile(tiles, "dem5a_png", 15, 28700, 12980, image);
        const TileElevation got = build_tile_elevation(tile, meshes, bbox, tiles);
        EXPECT_EQ(count_differences(got.values,
                                    [](int i, int j) { return i == 0 && j == 0 ? 0.0f : meters(10000); }),
                  0);
    }
}

TEST(AnalyzeTerrainGrid, Ut012) {  // trace: UT-analyze_terrain_grid-012
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    cv::Mat image = solid_tile(color_100m);
    image(cv::Rect(128, 0, 128, 128)).setTo(cv::Scalar(color_200m[0], color_200m[1], color_200m[2]));
    image(cv::Rect(0, 128, 128, 128)).setTo(cv::Scalar(color_300m[0], color_300m[1], color_300m[2]));
    image(cv::Rect(128, 128, 128, 128)).setTo(cv::Scalar(color_400m[0], color_400m[1], color_400m[2]));
    image.at<cv::Vec3b>(7, 133) = color_500m;
    put_tile(tiles, "dem_png", 14, 14350, 6490, image);

    const Meshes meshes{"5235"};
    const MeshBounds bbox = tile_range(meshes).bbox;
    struct Position {
        TileXY tile;
        float elevation;
    };
    const std::vector<Position> positions{
        {{28700, 12980}, meters(10000)},
        {{28701, 12980}, meters(20000)},
        {{28700, 12981}, meters(30000)},
        {{28701, 12981}, meters(40000)},
    };
    for (const Position& position : positions) {
        SCOPED_TRACE(std::to_string(position.tile.x) + "/" + std::to_string(position.tile.y));
        const bool has_500m = position.tile == TileXY{28701, 12980};
        const TileElevation got = build_tile_elevation(position.tile, meshes, bbox, tiles);
        EXPECT_EQ(count_differences(got.values,
                                    [&](int i, int j) {
                                        const bool inside = i >= 10 && i <= 11 && j >= 14 && j <= 15;
                                        return has_500m && inside ? meters(50000) : position.elevation;
                                    }),
                  0);
    }
}

TEST(AnalyzeTerrainGrid, Ut013) {  // trace: UT-analyze_terrain_grid-013
    // タイルの位置の取得範囲は 2.4 の表 4
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    put_tile(tiles, "dem5a_png", 15, 28763, 13000, solid_tile(color_100m));
    put_tile(tiles, "dem5a_png", 15, 28700, 12942, solid_tile(color_100m));
    const Meshes two{"5235", "5336"};
    const Meshes one{"5235"};
    {
        SCOPED_TRACE("(a)");
        const TileElevation got = build_tile_elevation({28763, 13000}, two, tile_range(two).bbox, tiles);
        EXPECT_EQ(count_differences(got.values, [](int i, int) { return i <= 5 ? meters(10000) : -9999.0f; }), 0);
    }
    {
        SCOPED_TRACE("(b)");
        const TileElevation got = build_tile_elevation({28763, 13000}, one, tile_range(one).bbox, tiles);
        EXPECT_EQ(count_differences(got.values, [](int, int) { return meters(10000); }), 0);
    }
    {
        SCOPED_TRACE("(c)");
        const TileElevation got = build_tile_elevation({28700, 12942}, two, tile_range(two).bbox, tiles);
        EXPECT_EQ(count_differences(got.values, [](int, int j) { return j <= 55 ? -9999.0f : meters(10000); }), 0);
    }
}

TEST(AnalyzeTerrainGrid, Ut014) {  // trace: UT-analyze_terrain_grid-014
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    put_tile(tiles, "dem5a_png", 15, 28700, 12980, solid_tile(color_no_data));
    put_xml_tile(tiles, "dem5b_png", 15, 28700, 12980);
    put_tile(tiles, "dem5c_png", 15, 28700, 12980, solid_tile(color_300m));
    put_tile(tiles, "dem_png", 14, 14350, 6490, cv::Mat(256, 256, CV_8UC4, cv::Scalar(16, 39, 0, 255)));
    const Meshes meshes{"5235"};
    const MeshBounds bbox = tile_range(meshes).bbox;

    TileElevation got;
    const Captured captured = run_captured([&] { got = build_tile_elevation({28700, 12980}, meshes, bbox, tiles); });

    EXPECT_EQ(captured.exits, 0);
    EXPECT_EQ(count_differences(got.values, [](int, int) { return meters(30000); }), 0);
    ASSERT_EQ(got.unreadable.size(), 2u);
    EXPECT_EQ(got.unreadable[0].path, tiles + "/dem5b_png/15/28700/12980.png");
    EXPECT_EQ(got.unreadable[0].reason, "PNG の署名でない");
    EXPECT_EQ(got.unreadable[1].path, tiles + "/dem_png/14/14350/6490.png");
    EXPECT_EQ(got.unreadable[1].reason, "8 ビット・3 チャンネルでない");
    EXPECT_FALSE(has_line_starting(captured.err, "ERROR:")) << captured.err;
}

TEST(AnalyzeTerrainGrid, Ut015) {  // trace: UT-analyze_terrain_grid-015
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    put_tile(tiles, "dem5a_png", 15, 28763, 12942, solid_tile(color_100m));

    const TileElevation got =
        build_tile_elevation({28763, 12942}, {"5235"}, tile_range({"5235", "5336"}).bbox, tiles);

    EXPECT_EQ(count_differences(got.values,
                                [](int i, int j) {
                                    const Z15Pixel pixel{256 * 28763 + i, 256 * 12942 + j};
                                    return pixel_center_mesh(pixel) == "5235" ? meters(10000) : -9999.0f;
                                }),
              0);
    EXPECT_EQ(count_differences(got.values,
                                [](int i, int j) { return j >= 56 && i <= 5 ? meters(10000) : -9999.0f; }),
              0);
}

TEST(AnalyzeTerrainGrid, Ut016) {  // trace: UT-analyze_terrain_grid-016
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    const TileXY tile{28700, 12980};
    const Meshes meshes{"5235"};
    const MeshBounds bbox = tile_range(meshes).bbox;
    {
        SCOPED_TRACE("(a)");
        EXPECT_THROW(build_tile_elevation(tile, meshes, bbox, ""), std::invalid_argument);
    }
    {
        SCOPED_TRACE("(b)");
        EXPECT_THROW(build_tile_elevation(tile, meshes, bbox, tiles + "/"), std::invalid_argument);
    }
    {
        SCOPED_TRACE("(c)");
        EXPECT_THROW(build_tile_elevation(tile, {}, bbox, tiles), std::invalid_argument);
    }
}

// ---- build_grid_z15・build_grid_z14 ----

TEST(AnalyzeTerrainGrid, Ut017) {  // trace: UT-analyze_terrain_grid-017
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    put_tile(tiles, "dem5a_png", 15, 28672, 12942, solid_tile(color_100m));
    put_tile(tiles, "dem5a_png", 15, 28763, 13016, solid_tile(color_200m));

    const GridResult got = build_grid_z15({"5235"}, tiles);

    ASSERT_EQ(got.grid.width, 23554);
    ASSERT_EQ(got.grid.height, 19202);
    ASSERT_EQ(got.grid.values.size(), static_cast<std::size_t>(23554) * 19202);
    EXPECT_EQ(count_nonzero_border(got.grid), 0);
    EXPECT_EQ(grid_at(got.grid, 1, 1), meters(10000));
    EXPECT_EQ(grid_at(got.grid, 23552, 19200), meters(20000));
    EXPECT_EQ(grid_at(got.grid, 257, 1), -9999.0f);
    EXPECT_EQ(got.range.meshes, Meshes{"5235"});
    EXPECT_FALSE(got.range.z14);
    expect_same_box(got.range.box, tile_range({"5235"}));
    EXPECT_TRUE(got.range.picks.empty());
}

TEST(AnalyzeTerrainGrid, Ut018) {  // trace: UT-analyze_terrain_grid-018
    {
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        put_xml_tile(tiles, "dem5a_png", 15, 28672, 12942);
        put_xml_tile(tiles, "dem_png", 14, 14336, 6471);
        put_xml_tile(tiles, "dem5a_png", 15, 28700, 12980);
        const std::string expected = tr1_message(tiles + "/dem5a_png/15/28672/12942.png（PNG の署名でない）、" +
                                                     tiles + "/dem_png/14/14336/6471.png（PNG の署名でない）、" +
                                                     tiles + "/dem5a_png/15/28700/12980.png（PNG の署名でない）",
                                                 "5235");
        {
            SCOPED_TRACE("(a)");
            const Captured got = run_captured([&] { build_grid_z15({"5235"}, tiles); });
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 1);
            EXPECT_EQ(got.err, expected);
        }
        {
            SCOPED_TRACE("(b)");
            const Captured got = run_captured([&] { build_grid_z14({"5235"}, {}, tiles); });
            EXPECT_EQ(got.exits, 1);
            EXPECT_EQ(got.code, 1);
            EXPECT_EQ(got.err, expected);
        }
    }
    {
        SCOPED_TRACE("(c)");
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        put_xml_tile(tiles, "dem5a_png", 15, 28800, 12980);
        const Captured got = run_captured([&] { build_grid_z14({"5235", "5336"}, {}, tiles); });
        EXPECT_EQ(got.exits, 1);
        EXPECT_EQ(got.code, 1);
        EXPECT_EQ(got.err, tr1_message(tiles + "/dem5a_png/15/28800/12980.png（PNG の署名でない）", "5236"));
    }
}

TEST(AnalyzeTerrainGrid, Ut019) {  // trace: UT-analyze_terrain_grid-019
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    cv::Mat first = solid_tile(color_50m);
    first.at<cv::Vec3b>(20, 10) = color_100m;
    first.at<cv::Vec3b>(20, 11) = color_300m;
    first.at<cv::Vec3b>(21, 10) = color_300m;
    first.at<cv::Vec3b>(21, 11) = color_200m;
    put_tile(tiles, "dem5a_png", 15, 28700, 12980, first);
    cv::Mat second = solid_tile(color_70m);
    second.at<cv::Vec3b>(0, 0) = color_no_data;
    second.at<cv::Vec3b>(0, 1) = color_no_data;
    second.at<cv::Vec3b>(1, 0) = color_no_data;
    put_tile(tiles, "dem5a_png", 15, 28701, 12980, second);
    cv::Mat third = solid_tile(color_no_data);
    third.at<cv::Vec3b>(2, 2) = color_100m;
    put_tile(tiles, "dem5a_png", 15, 28702, 12980, third);
    put_tile(tiles, "dem5b_png", 15, 28702, 12980, solid_tile(color_300m));
    const std::vector<TargetPeak> peaks{peak_at(256 * 28700 + 10, 256 * 12980 + 21),
                                        peak_at(256 * 28702 + 2, 256 * 12980 + 2)};

    const GridResult got = build_grid_z14({"5235"}, peaks, tiles);

    ASSERT_EQ(got.grid.width, 11778);
    ASSERT_EQ(got.grid.height, 9602);
    ASSERT_EQ(got.grid.values.size(), static_cast<std::size_t>(11778) * 9602);
    EXPECT_EQ(grid_at(got.grid, 3590, 4875), meters(30000));
    EXPECT_EQ(grid_at(got.grid, 3585, 4865), meters(5000));
    EXPECT_EQ(grid_at(got.grid, 3713, 4865), meters(7000));
    EXPECT_EQ(grid_at(got.grid, 1, 1), -9999.0f);
    EXPECT_EQ(grid_at(got.grid, 3842, 4866), meters(30000));
    EXPECT_EQ(got.range.meshes, Meshes{"5235"});
    EXPECT_TRUE(got.range.z14);
    expect_same_box(got.range.box, tile_range({"5235"}));
    EXPECT_EQ(got.range.picks.size(), 2u);
    EXPECT_TRUE(got.range.picks == (Picks{{{3590, 4875}, {256 * 28700 + 11, 256 * 12980 + 20}},
                                          {{3842, 4866}, {256 * 28702 + 3, 256 * 12980 + 2}}}));
}

TEST(AnalyzeTerrainGrid, Ut020) {  // trace: UT-analyze_terrain_grid-020
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    {
        SCOPED_TRACE("(a)");
        const std::vector<TargetPeak> peaks{peak_at(256 * 28700 + 10, 256 * 12980 + 21),
                                            peak_at(256 * 28700 + 11, 256 * 12980 + 20)};
        const GridResult got = build_grid_z14({"5235"}, peaks, tiles);
        EXPECT_EQ(got.range.picks.size(), 1u);
        EXPECT_TRUE(got.range.picks == (Picks{{{3590, 4875}, {256 * 28700 + 10, 256 * 12980 + 20}}}));
    }
    {
        SCOPED_TRACE("(b)");
        const std::vector<TargetPeak> peaks{peak_at(256 * 28764, 256 * 12980)};
        EXPECT_THROW(build_grid_z14({"5235"}, peaks, tiles), std::invalid_argument);
    }
}

TEST(AnalyzeTerrainGrid, Ut021) {  // trace: UT-analyze_terrain_grid-021
    {
        SCOPED_TRACE("(a)");
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        put_tile(tiles, "dem5a_png", 15, 28672, 12942, solid_tile(color_100m));
        const UniqueFd notify(inotify_init1(IN_NONBLOCK | IN_CLOEXEC));
        ASSERT_GE(notify.fd, 0) << std::strerror(errno);
        ASSERT_GE(inotify_add_watch(notify.fd, (tiles + "/dem5a_png/15/28672").c_str(), IN_OPEN), 0)
            << std::strerror(errno);

        const ChildResult got = run_child(
            [&] {
                if (kill(getpid(), SIGTERM) != 0) {
                    std::_Exit(123);
                }
                build_grid_z15({"5235"}, tiles);
            },
            true);

        ASSERT_EQ(got.failure, "") << got.err;
        ASSERT_TRUE(WIFEXITED(got.status)) << got.status;
        EXPECT_EQ(WEXITSTATUS(got.status), 143);
        EXPECT_EQ(read_marks(got.out).exit_requests, Strings{"EXITREQUEST_CODE 143"});
        std::vector<FileEvent> events;
        ASSERT_EQ(read_events(notify.fd, events), "");
        for (const FileEvent& event : events) {
            EXPECT_FALSE(event.name == "12942.png" && (event.mask & IN_OPEN) != 0);
        }
    }
    {
        SCOPED_TRACE("(b)");
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        const std::string dir = tiles + "/dem5a_png/15/28763";
        fs::create_directories(dir);
        const std::string path = dir + "/13016.png";
        ASSERT_EQ(mkfifo(path.c_str(), 0600), 0);
        UniqueFd writer(open(path.c_str(), O_RDWR | O_CLOEXEC));
        ASSERT_GE(writer.fd, 0) << std::strerror(errno);
        const std::string signature = "\x89PNG\r\n\x1a\n";
        ASSERT_EQ(write(writer.fd, signature.data(), signature.size()), 8);
        const UniqueFd notify(inotify_init1(IN_NONBLOCK | IN_CLOEXEC));
        ASSERT_GE(notify.fd, 0) << std::strerror(errno);
        ASSERT_GE(inotify_add_watch(notify.fd, dir.c_str(), IN_OPEN | IN_CLOSE_NOWRITE), 0) << std::strerror(errno);

        // 親の処理が失敗を返すと、run_child が子のグループを止めて回収し、その後に writer が閉じる
        const ChildResult got = run_child(
            [&] { build_grid_z15({"5235"}, tiles); }, true, [&] { close(writer.fd); },
            [&](pid_t pid, std::chrono::steady_clock::time_point deadline) -> std::string {
                const std::string failure = wait_for_events(
                    notify.fd, "13016.png", {IN_OPEN, IN_CLOSE_NOWRITE, IN_OPEN}, deadline);
                if (!failure.empty()) {
                    return failure;
                }
                if (kill(pid, SIGTERM) != 0) {
                    return "kill の失敗: "s + std::strerror(errno);
                }
                writer.reset();
                return {};
            });

        ASSERT_EQ(got.failure, "") << got.err;
        ASSERT_TRUE(WIFEXITED(got.status)) << got.status;
        EXPECT_EQ(WEXITSTATUS(got.status), 143);
        EXPECT_EQ(read_marks(got.out).exit_requests, Strings{"EXITREQUEST_CODE 143"});
        EXPECT_FALSE(has_line_starting(got.err, "ERROR: 読めない標高タイルがある:")) << got.err;
    }
}

TEST(AnalyzeTerrainGrid, Ut022) {  // trace: UT-analyze_terrain_grid-022
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    {
        SCOPED_TRACE("build_grid_z15");
        {
            SCOPED_TRACE("(a)");
            EXPECT_THROW(build_grid_z15({"5235"}, ""), std::invalid_argument);
        }
        {
            SCOPED_TRACE("(b)");
            EXPECT_THROW(build_grid_z15({"5235"}, tiles + "/"), std::invalid_argument);
        }
        {
            SCOPED_TRACE("(c)");
            EXPECT_THROW(build_grid_z15({}, tiles), std::invalid_argument);
        }
    }
    {
        SCOPED_TRACE("build_grid_z14");
        {
            SCOPED_TRACE("(a)");
            EXPECT_THROW(build_grid_z14({"5235"}, {}, ""), std::invalid_argument);
        }
        {
            SCOPED_TRACE("(b)");
            EXPECT_THROW(build_grid_z14({"5235"}, {}, tiles + "/"), std::invalid_argument);
        }
        {
            SCOPED_TRACE("(c)");
            EXPECT_THROW(build_grid_z14({}, {}, tiles), std::invalid_argument);
        }
    }
}

TEST(AnalyzeTerrainGrid, Ut023) {  // trace: UT-analyze_terrain_grid-023
    const TileXY tile{28700, 12980};
    const Meshes meshes{"5235"};
    const MeshBounds bbox = tile_range(meshes).bbox;
    {
        SCOPED_TRACE("(a)");
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        fs::create_directories(tiles + "/dem5a_png/15/28700");
        put_tile(tiles, "dem5b_png", 15, 28700, 12980, split_tile(color_200m, color_no_data));
        put_tile(tiles, "dem5c_png", 15, 28700, 12980, solid_tile(color_300m));
        put_tile(tiles, "dem_png", 14, 14350, 6490, solid_tile(color_100m));
        const TileElevation got = build_tile_elevation(tile, meshes, bbox, tiles);
        EXPECT_EQ(count_differences(got.values, [](int i, int) { return i < 128 ? meters(20000) : meters(30000); }),
                  0);
        EXPECT_TRUE(got.unreadable.empty());
    }
    {
        SCOPED_TRACE("(b)");
        const TempDir tmp;
        const std::string tiles = make_tiles_dir(tmp);
        put_tile(tiles, "dem5c_png", 15, 28700, 12980, split_tile(color_300m, color_no_data));
        put_tile(tiles, "dem_png", 14, 14350, 6490, solid_tile(color_100m));
        const TileElevation got = build_tile_elevation(tile, meshes, bbox, tiles);
        EXPECT_EQ(count_differences(got.values, [](int i, int) { return i < 128 ? meters(30000) : meters(10000); }),
                  0);
        EXPECT_TRUE(got.unreadable.empty());
    }
}

TEST(AnalyzeTerrainGrid, Ut024) {  // trace: UT-analyze_terrain_grid-024
    // 列 28763 は 5235 と 5236 の両方の取得範囲に入る（2.4 のメッシュの取得範囲の決まり）
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    put_xml_tile(tiles, "dem5a_png", 15, 28763, 12980);

    const Captured got = run_captured([&] { build_grid_z14({"5235", "5236"}, {}, tiles); });

    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 1);
    EXPECT_EQ(got.err, tr1_message(tiles + "/dem5a_png/15/28763/12980.png（PNG の署名でない）", "5235、5236"));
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

TEST(AnalyzeTerrainGrid, Ut026) {  // trace: UT-analyze_terrain_grid-026
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);

    const Captured got = run_captured([&] {
        EXPECT_THROW(build_tile_elevation({0, 0}, {"5339"}, mesh_to_latlon("5339"), tiles), std::invalid_argument);
    });

    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainGrid, Ut027) {  // trace: UT-analyze_terrain_grid-027
    // 範囲は 2.4 の表 4 の 5235 のズーム 15 の行
    const TempDir tmp;
    const std::string tiles = make_tiles_dir(tmp);
    const std::vector<std::pair<std::string, Z15Pixel>> outside{
        {"(a)", {7340031, 3322880}},
        {"(b)", {7347200, 3313151}},
        {"(c)", {7347200, 3332352}},
    };
    for (const auto& [mark, pixel] : outside) {
        SCOPED_TRACE(mark);
        const std::vector<TargetPeak> peaks{peak_at(pixel.gx, pixel.gy)};
        const Captured got = run_captured(
            [&] { EXPECT_THROW(build_grid_z14({"5235"}, peaks, tiles), std::invalid_argument); });
        EXPECT_EQ(got.err, "");
    }
    {
        SCOPED_TRACE("(d)");
        const std::vector<TargetPeak> peaks{peak_at(7340032, 3313152), peak_at(7363583, 3313152),
                                            peak_at(7340032, 3332351), peak_at(7363583, 3332351)};
        GridResult result;
        const Captured got = run_captured(
            [&] { EXPECT_NO_THROW(result = build_grid_z14({"5235"}, peaks, tiles)); });
        EXPECT_EQ(got.exits, 0);
        EXPECT_EQ(got.err, "");
        EXPECT_EQ(result.range.picks.size(), 4u);
        EXPECT_TRUE(result.range.picks == (Picks{{{1, 1}, {7340032, 3313152}},
                                                 {{11776, 1}, {7363582, 3313152}},
                                                 {{1, 9600}, {7340032, 3332350}},
                                                 {{11776, 9600}, {7363582, 3332350}}}));
    }
}
