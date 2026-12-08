#include "common.hpp"
#include "convert.hpp"
#include "grid.hpp"
#include "scan.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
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
#include <limits>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace {

namespace fs = std::filesystem;
using Order = std::vector<std::int64_t>;
using Components = std::vector<Component>;

// ---- 同じプロセス（UT 6.2 の準備） ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_scan_XXXXXX").string();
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

// start_log を呼ばず、記述子 2 を付け替えて対象の関数を呼ぶ
template <class Call>
auto same_process(const Call& call) {
    const TempDir capture;
    std::fflush(nullptr);
    const RedirectStderr err(capture.sub("stderr"));
    return call();
}

// ---- 小さいグリッド（UT 6.6 の準備） ----

struct Pixel {
    int px;
    int py;
    float value;
};

ElevationGrid small_grid(int width, int height, const std::vector<Pixel>& pixels) {
    ElevationGrid grid;
    grid.width = width;
    grid.height = height;
    grid.values.assign(static_cast<std::size_t>(static_cast<std::int64_t>(width) * height), 0.0f);
    for (const Pixel& p : pixels) {
        grid.values[static_cast<std::size_t>(static_cast<std::int64_t>(p.py) * width + p.px)] = p.value;
    }
    return grid;
}

// UT 01 の (a) のグリッド
ElevationGrid grid_001a() {
    return small_grid(6, 4,
                      {{1, 1, 100.0f},
                       {2, 1, 200.0f},
                       {3, 1, 100.0f},
                       {1, 2, -9999.0f},
                       {2, 2, 200.0f},
                       {3, 2, 50.0f},
                       {4, 2, 100.0f}});
}

// UT 01 の (a) のグリッドの 1 画素を書き換えたもの
ElevationGrid grid_001a_with(int px, int py, float value) {
    ElevationGrid grid = grid_001a();
    grid.values[static_cast<std::size_t>(static_cast<std::int64_t>(py) * grid.width + px)] = value;
    return grid;
}

// ---- 成分の書き方と比べ方（UT 6.6 の前置き） ----

Component component(std::int64_t peak_pixel, float peak_elevation, std::uint32_t parent, KeyCol key_col,
                    std::int64_t col_pixel, float col_elevation, bool resolved, bool border) {
    Component c;
    c.peak_pixel = peak_pixel;
    c.peak_elevation = peak_elevation;
    c.parent = parent;
    c.key_col = key_col;
    c.col_pixel = col_pixel;
    c.col_elevation = col_elevation;
    c.key_col_resolved = resolved;
    c.border = border;
    return c;
}

Component undecided(std::int64_t peak_pixel, float peak_elevation, std::uint32_t parent, bool border = false) {
    return component(peak_pixel, peak_elevation, parent, KeyCol::Undecided, -1, 0.0f, false, border);
}

Component merged(std::int64_t peak_pixel, float peak_elevation, std::uint32_t parent, std::int64_t col_pixel,
                 float col_elevation, bool resolved) {
    return component(peak_pixel, peak_elevation, parent, KeyCol::Pixel, col_pixel, col_elevation, resolved, false);
}

// 海面確定の後の Sea(-1/0) res=true。ほかの項目は走査の後の値のまま
Component sea(Component scanned) {
    scanned.key_col = KeyCol::Sea;
    scanned.col_pixel = -1;
    scanned.col_elevation = 0.0f;
    scanned.key_col_resolved = true;
    return scanned;
}

// border は根（parent が自分）だけを比べる
void expect_components(const Components& got, const Components& want) {
    ASSERT_EQ(got.size(), want.size());
    for (std::size_t i = 0; i < want.size(); ++i) {
        SCOPED_TRACE("[" + std::to_string(i) + "]");
        EXPECT_EQ(got[i].peak_pixel, want[i].peak_pixel);
        EXPECT_EQ(got[i].peak_elevation, want[i].peak_elevation);
        EXPECT_EQ(got[i].parent, want[i].parent);
        EXPECT_EQ(got[i].key_col, want[i].key_col);
        EXPECT_EQ(got[i].col_pixel, want[i].col_pixel);
        EXPECT_EQ(got[i].col_elevation, want[i].col_elevation);
        EXPECT_EQ(got[i].key_col_resolved, want[i].key_col_resolved);
        if (want[i].parent == i) {
            EXPECT_EQ(got[i].border, want[i].border);
        }
    }
}

struct Scanned {
    Order order;
    Components scanned;  // 走査の後
    Components after;    // 海面確定の後
};

// make_scan_order、scan_peaks_and_cols、apply_sea_level_rule の順に呼ぶ（UT 04 の順）
Scanned run_scan(const ElevationGrid& grid) {
    return same_process([&] {
        Scanned got;
        got.order = make_scan_order(grid);
        got.scanned = scan_peaks_and_cols(grid, got.order);
        got.after = apply_sea_level_rule(got.scanned);
        return got;
    });
}

Order order_of(const ElevationGrid& grid) {
    return same_process([&] { return make_scan_order(grid); });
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

// 子は start_log を呼んでから step を行い、ExitRequest を捕まえたら UT 6.12 の「ExitRequest の印」を書く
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

// 親が一時のディレクトリに子の設定ファイルを置き、子を起こして待つ
ChildResult run_child(const std::function<void()>& step) {
    const TempDir tmp;
    const std::string config_path = tmp.sub("c.ini");
    {
        std::ofstream config(config_path, std::ios::binary);
        config << "[paths]\ndata_dir = " << tmp.sub("data") << "\nlog_dir = " << tmp.sub("logs") << "\n";
        if (!config.flush()) {
            throw std::runtime_error("config");
        }
    }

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
        result.failure += std::string("。グループへの SIGKILL の失敗: ") + std::strerror(errno);
        kill(pid, SIGKILL);
    }
    if (!reap_until(pid, result.status, std::chrono::steady_clock::now() + reap_limit)) {
        result.failure += "。回収できない: pid " + std::to_string(pid);
    }
    return result;
}

// 子の標準出力の EXITREQUEST_CODE の行（\n のバイトでだけ行に分ける）
std::vector<std::string> exit_request_lines(const std::string& out) {
    std::vector<std::string> lines;
    std::size_t start = 0;
    for (std::size_t end = out.find('\n'); end != std::string::npos; end = out.find('\n', start)) {
        const std::string line = out.substr(start, end - start);
        start = end + 1;
        if (line.starts_with("EXITREQUEST_CODE ")) {
            lines.push_back(line);
        }
    }
    return lines;
}

// ---- 行まで通すケースの準備（UT 6.6 の前置き） ----

using Rows = std::vector<PeakColRow>;

GridRange grid_range(const std::string& mesh, bool z14, int x_min, int x_max, int y_min, int y_max) {
    GridRange range;
    range.meshes = {mesh};
    range.z14 = z14;
    range.box.x_min = x_min;
    range.box.x_max = x_max;
    range.box.y_min = y_min;
    range.box.y_max = y_max;
    return range;
}

// 「1 タイルのグリッド」の range
GridRange one_tile_range(bool z14) { return grid_range("5338", z14, 29036, 29036, 12925, 12925); }

// UT 12 の range と成分
GridRange range_012() { return grid_range("5235", false, 28700, 28701, 12980, 12980); }

Components components_012() {
    return {component(515, 500.0f, 0, KeyCol::Sea, -1, 0.0f, true, false),
            merged(10290, 300.0f, 0, 51907, 120.5f, true), merged(2575, 250.0f, 0, 131840, 90.0f, false),
            undecided(1030, 200.0f, 3, true)};
}

// UT 16 の range（UT 22 も使う）
GridRange range_016() { return grid_range("5235", false, 28700, 28956, 12980, 13236); }

// 画素 x0〜x1 × y0〜y1 を value にする（後から書いた画素が勝つ）
void fill(std::vector<Pixel>& pixels, int x0, int x1, int y0, int y1, float value) {
    for (int py = y0; py <= y1; ++py) {
        for (int px = x0; px <= x1; ++px) {
            pixels.push_back({px, py, value});
        }
    }
}

void add(std::vector<Pixel>& pixels, const std::vector<Pixel>& more) {
    pixels.insert(pixels.end(), more.begin(), more.end());
}

std::vector<Pixel> pixels_017() {
    std::vector<Pixel> pixels;
    fill(pixels, 9, 13, 9, 11, 100.0f);
    add(pixels, {{10, 10, 500.0f}, {11, 10, 500.0f}, {12, 10, 500.0f}});
    return pixels;
}

std::vector<Pixel> pixels_019() {
    std::vector<Pixel> pixels;
    fill(pixels, 7, 9, 7, 9, 100.0f);
    fill(pixels, 19, 21, 7, 9, 100.0f);
    add(pixels, {{8, 8, 300.0f}, {20, 8, 300.0f}});
    return pixels;
}

std::vector<Pixel> pixels_021() {
    std::vector<Pixel> pixels;
    // まず (8〜12, 8〜12) の外周の 16 画素を NODATA にする（内側は後で書く）
    fill(pixels, 8, 12, 8, 12, -9999.0f);
    fill(pixels, 9, 11, 9, 11, 100.0f);
    fill(pixels, 13, 15, 9, 11, 100.0f);
    add(pixels, {{10, 10, 400.0f}, {14, 10, 600.0f}});
    return pixels;
}

struct ToRows {
    Order order;
    Components components;  // build_col_list に渡した成分
    Rows rows;
};

// 「行まで通す」
ToRows run_to_rows(const ElevationGrid& grid, const GridRange& range) {
    return same_process([&] {
        ToRows got;
        got.order = make_scan_order(grid);
        got.components = apply_sea_level_rule(scan_peaks_and_cols(grid, got.order));
        got.rows = build_col_list(got.components, grid.width, grid.height, range);
        return got;
    });
}

Rows rows_of(const Components& components, int width, int height, const GridRange& range) {
    return same_process([&] { return build_col_list(components, width, height, range); });
}

// ---- 行の書き方と比べ方（UT 6.6 の前置き） ----

// tile_to_latlon の引数と、UT が書いた緯度・経度
struct Coord {
    double x;
    double y;
    int z;
    double lat;
    double lon;
};

struct WantRow {
    PeakColRow row;          // col_lat・col_lon は has_coord が偽の行だけが使う（0.0）
    bool has_coord = false;
    Coord coord{};
};

WantRow want_row(int px, int py, float e, float col_elevation, float prominence, bool resolved, int margin) {
    WantRow want;
    want.row.peak = {px, py};
    want.row.peak_elevation = e;
    want.row.col_elevation = col_elevation;
    want.row.prominence = prominence;
    want.row.key_col_resolved = resolved;
    want.row.col_margin_px = margin;
    return want;
}

// 「海面 (px, py) e」
WantRow sea_row(int px, int py, float e) { return want_row(px, py, e, 0.0f, e, true, -1); }

// 「未確定 (px, py) e」
WantRow open_row(int px, int py, float e) { return want_row(px, py, e, 0.0f, 0.0f, false, 1); }

// 「コル (px, py) e → c / p / m」
WantRow col_row(int px, int py, float e, float c, float p, int m, const Coord& coord) {
    WantRow want = want_row(px, py, e, c, p, true, m);
    want.has_coord = true;
    want.coord = coord;
    return want;
}

// 経度の比べ方は lon_tolerance が 0 なら ==（UT 16 だけが差 1e-12 以下）
void expect_rows(const Rows& got, const std::vector<WantRow>& want, double lon_tolerance = 0.0) {
    ASSERT_EQ(got.size(), want.size());
    for (std::size_t i = 0; i < want.size(); ++i) {
        SCOPED_TRACE("行 [" + std::to_string(i) + "]");
        const PeakColRow& w = want[i].row;
        EXPECT_EQ(got[i].peak.px, w.peak.px);
        EXPECT_EQ(got[i].peak.py, w.peak.py);
        EXPECT_EQ(got[i].peak_elevation, w.peak_elevation);
        EXPECT_EQ(got[i].col_elevation, w.col_elevation);
        EXPECT_EQ(got[i].prominence, w.prominence);
        EXPECT_EQ(got[i].key_col_resolved, w.key_col_resolved);
        EXPECT_EQ(got[i].col_margin_px, w.col_margin_px);
        if (!want[i].has_coord) {
            EXPECT_EQ(got[i].col_lat, 0.0);
            EXPECT_EQ(got[i].col_lon, 0.0);
            continue;
        }
        const Coord& c = want[i].coord;
        const LatLon call = tile_to_latlon(c.x, c.y, c.z);  // 2.4 の tile_to_latlon
        EXPECT_EQ(got[i].col_lat, call.lat);
        EXPECT_EQ(got[i].col_lon, call.lon);
        EXPECT_NEAR(got[i].col_lat, c.lat, 1e-12);
        if (lon_tolerance == 0.0) {
            EXPECT_EQ(got[i].col_lon, c.lon);
        } else {
            EXPECT_NEAR(got[i].col_lon, c.lon, lon_tolerance);
        }
    }
}

// 「2 回」: 成分の全部の項目（根でない成分の border を含む）と行の全部の欄が 1 回目と等しい
void expect_same_run(const ToRows& first, const ToRows& second) {
    SCOPED_TRACE("2 回目");
    ASSERT_EQ(second.components.size(), first.components.size());
    for (std::size_t i = 0; i < first.components.size(); ++i) {
        SCOPED_TRACE("成分 [" + std::to_string(i) + "]");
        const Component& a = first.components[i];
        const Component& b = second.components[i];
        EXPECT_EQ(b.peak_pixel, a.peak_pixel);
        EXPECT_EQ(b.col_pixel, a.col_pixel);
        EXPECT_EQ(b.parent, a.parent);
        EXPECT_EQ(b.peak_elevation, a.peak_elevation);
        EXPECT_EQ(b.col_elevation, a.col_elevation);
        EXPECT_EQ(b.key_col, a.key_col);
        EXPECT_EQ(b.border, a.border);
        EXPECT_EQ(b.key_col_resolved, a.key_col_resolved);
    }
    ASSERT_EQ(second.rows.size(), first.rows.size());
    for (std::size_t i = 0; i < first.rows.size(); ++i) {
        SCOPED_TRACE("行 [" + std::to_string(i) + "]");
        const PeakColRow& a = first.rows[i];
        const PeakColRow& b = second.rows[i];
        EXPECT_EQ(b.peak.px, a.peak.px);
        EXPECT_EQ(b.peak.py, a.peak.py);
        EXPECT_EQ(b.peak_elevation, a.peak_elevation);
        EXPECT_EQ(b.col_lat, a.col_lat);
        EXPECT_EQ(b.col_lon, a.col_lon);
        EXPECT_EQ(b.col_elevation, a.col_elevation);
        EXPECT_EQ(b.prominence, a.prominence);
        EXPECT_EQ(b.key_col_resolved, a.key_col_resolved);
        EXPECT_EQ(b.col_margin_px, a.col_margin_px);
    }
}

}  // namespace

TEST(AnalyzeTerrainScan, Ut001) {  // trace: UT-analyze_terrain_scan-001
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(order_of(grid_001a()), (Order{8, 14, 7, 9, 16, 15}));
    }
    {
        SCOPED_TRACE("(b)");
        EXPECT_EQ(order_of(small_grid(6, 4, {{1, 1, -9999.0f}})), Order{});
    }
}

TEST(AnalyzeTerrainScan, Ut002) {  // trace: UT-analyze_terrain_scan-002
    const ElevationGrid grid = small_grid(
        7, 3, {{1, 1, 6553609 / 100.0f}, {2, 1, 6553610 / 100.0f}, {4, 1, 100.0f}, {5, 1, 100.004f}});
    EXPECT_EQ(order_of(grid), (Order{9, 8, 11, 12}));
}

TEST(AnalyzeTerrainScan, Ut003) {  // trace: UT-analyze_terrain_scan-003
    const auto expect_invalid = [](const char* mark, const ElevationGrid& grid) {
        SCOPED_TRACE(mark);
        EXPECT_THROW(order_of(grid), std::invalid_argument);
    };
    expect_invalid("(a)", small_grid(2, 4, {}));
    expect_invalid("(b)", small_grid(4, 2, {}));
    ElevationGrid short_values = small_grid(4, 4, {});
    short_values.values.resize(15);
    expect_invalid("(c)", short_values);
    expect_invalid("(d)", grid_001a_with(0, 1, 5.0f));
    expect_invalid("(e)", grid_001a_with(1, 1, -1.0f));
    expect_invalid("(f)", grid_001a_with(1, 1, std::numeric_limits<float>::quiet_NaN()));
    expect_invalid("(g)", grid_001a_with(1, 1, 83886.08f));
    expect_invalid("(h)", grid_001a_with(1, 1, std::numeric_limits<float>::infinity()));

    const auto expect_accepted = [](const char* mark, const ElevationGrid& grid) {
        SCOPED_TRACE(mark);
        EXPECT_NO_THROW(order_of(grid));
    };
    expect_accepted("(i)", grid_001a_with(1, 1, 8388607 / 100.0f));
    expect_accepted("(j)", grid_001a_with(1, 1, -9999.0f));
    expect_accepted("(k)", grid_001a_with(1, 1, 0.0f));
}

TEST(AnalyzeTerrainScan, Ut004) {  // trace: UT-analyze_terrain_scan-004
    std::vector<Pixel> pixels;
    for (int py = 2; py <= 4; ++py) {
        for (int px = 2; px <= 4; ++px) {
            pixels.push_back({px, py, (px == 3 && py == 3) ? 300.0f : 100.0f});
        }
    }
    const Scanned got = run_scan(small_grid(7, 7, pixels));
    EXPECT_EQ(got.order, (Order{24, 16, 17, 18, 23, 25, 30, 31, 32}));
    const Component c0 = undecided(24, 300.0f, 0);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0)});
    }
}

TEST(AnalyzeTerrainScan, Ut005) {  // trace: UT-analyze_terrain_scan-005
    const Scanned got = run_scan(small_grid(
        9, 5, {{2, 2, 300.0f}, {3, 2, 200.0f}, {4, 2, 150.0f}, {5, 2, 250.0f}, {6, 2, 100.0f}}));
    EXPECT_EQ(got.order, (Order{20, 23, 21, 22, 24}));
    const Component c0 = undecided(20, 300.0f, 0);
    const Component c1 = merged(23, 250.0f, 0, 22, 150.0f, true);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0, c1});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0), c1});
    }
}

TEST(AnalyzeTerrainScan, Ut006) {  // trace: UT-analyze_terrain_scan-006
    const Scanned got = run_scan(small_grid(16, 16, {{10, 10, 500.0f}, {12, 10, 500.0f}, {11, 11, 500.0f}}));
    EXPECT_EQ(got.order, (Order{170, 172, 187}));
    const Component c0 = undecided(170, 500.0f, 0);
    const Component c1 = merged(172, 500.0f, 0, 187, 500.0f, true);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0, c1});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0), c1});
    }
}

TEST(AnalyzeTerrainScan, Ut007) {  // trace: UT-analyze_terrain_scan-007
    const Scanned got =
        run_scan(small_grid(11, 11, {{5, 4, 300.0f}, {6, 6, 300.0f}, {4, 6, 200.0f}, {5, 5, 50.0f}}));
    EXPECT_EQ(got.order, (Order{49, 72, 70, 60}));
    expect_components(got.scanned, {undecided(49, 300.0f, 0), merged(72, 300.0f, 0, 60, 50.0f, true),
                                    merged(70, 200.0f, 0, 60, 50.0f, true)});
}

TEST(AnalyzeTerrainScan, Ut008) {  // trace: UT-analyze_terrain_scan-008
    struct Case {
        const char* mark;
        std::vector<Pixel> pixels;
        Order order;
        Component c0;
        Component c1;
    };
    const std::vector<Case> cases = {
        {"(a)", {{3, 2, 300.0f}, {5, 2, 200.0f}, {4, 1, 100.0f}}, {21, 23, 13},
         undecided(21, 300.0f, 0, true), merged(23, 200.0f, 0, 13, 100.0f, true)},
        {"(b)", {{3, 3, 300.0f}, {5, 1, 200.0f}, {4, 2, 100.0f}}, {30, 14, 22},
         undecided(30, 300.0f, 0, true), merged(14, 200.0f, 0, 22, 100.0f, false)},
        {"(c)", {{5, 1, 300.0f}, {3, 3, 200.0f}, {4, 2, 100.0f}}, {14, 30, 22},
         undecided(14, 300.0f, 0, true), merged(30, 200.0f, 0, 22, 100.0f, true)},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.mark);
        const Scanned got = run_scan(small_grid(9, 7, c.pixels));
        EXPECT_EQ(got.order, c.order);
        {
            SCOPED_TRACE("走査の後");
            expect_components(got.scanned, {c.c0, c.c1});
        }
        {
            SCOPED_TRACE("海面確定の後");
            // [0] は Undecided(-1/0) res=false のまま。ほかの項目は走査の後の値
            expect_components(got.after, {c.c0, c.c1});
        }
    }
}

TEST(AnalyzeTerrainScan, Ut009) {  // trace: UT-analyze_terrain_scan-009
    const Scanned got = run_scan(small_grid(
        11, 7,
        {{2, 3, 100.0f}, {3, 3, 200.0f}, {5, 3, 150.0f}, {6, 3, -9999.0f}, {7, 3, 120.0f}, {8, 3, 80.0f}}));
    EXPECT_EQ(got.order, (Order{36, 38, 40, 35, 41}));
    const Component c0 = undecided(36, 200.0f, 0);
    const Component c1 = undecided(38, 150.0f, 1);
    const Component c2 = undecided(40, 120.0f, 2);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0, c1, c2});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0), sea(c1), sea(c2)});
    }
}

TEST(AnalyzeTerrainScan, Ut010) {  // trace: UT-analyze_terrain_scan-010
    const ElevationGrid grid = grid_001a();
    const auto scan = [](const ElevationGrid& g, const Order& order) {
        return same_process([&] { return scan_peaks_and_cols(g, order); });
    };
    struct Case {
        const char* mark;
        ElevationGrid grid;
        Order order;
    };
    const std::vector<Case> cases = {
        {"(a)", grid, {14, 8, 7, 9, 16, 15}},
        {"(b)", grid, {8, 14, 7, 9, 16}},
        {"(c)", grid, {8, 14, 7, 9, 16, 16}},
        {"(d)", grid, {8, 14, 7, 9, 16, 13}},
        {"(e)", grid, {8, 14, 7, 9, 16, 24}},
        {"(f)", grid, {-1, 14, 7, 9, 16, 15}},
        {"(g)", grid, {8, 14, 7, 9, 15, 16}},
        {"(h)", grid_001a_with(0, 1, 5.0f), {8, 14, 7, 9, 16, 15}},
        {"(i)", grid, {8, 14, 7, 9, 16, 10}},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.mark);
        EXPECT_THROW(scan(c.grid, c.order), std::invalid_argument);
    }
    EXPECT_NO_THROW(scan(grid, {8, 14, 7, 9, 16, 15}));
}

TEST(AnalyzeTerrainScan, Ut011) {  // trace: UT-analyze_terrain_scan-011
    const auto apply = [](const Components& components) {
        return same_process([&] { return apply_sea_level_rule(components); });
    };
    {
        SCOPED_TRACE("(a)");
        EXPECT_THROW(apply({undecided(0, 0.0f, 0), merged(0, 0.0f, 5, 5, 10.0f, true)}), std::invalid_argument);
    }
    {
        SCOPED_TRACE("(b)");
        EXPECT_THROW(apply({undecided(0, 0.0f, 0), undecided(0, 0.0f, 0)}), std::invalid_argument);
    }
    {
        SCOPED_TRACE("(c)");
        EXPECT_THROW(apply({merged(0, 0.0f, 0, 5, 10.0f, true)}), std::invalid_argument);
    }
    {
        SCOPED_TRACE("(d)");
        EXPECT_TRUE(apply({}).empty());
    }
}

TEST(AnalyzeTerrainScan, Ut012) {  // trace: UT-analyze_terrain_scan-012
    // 2.4 の tile_to_latlon
    expect_rows(rows_of(components_012(), 514, 258, range_012()),
                {sea_row(1, 1, 500.0f),
                 col_row(10, 20, 300.0f, 120.5f, 179.5f, 6,
                         {7347706.5, 3322979.5, 23, 34.99050558441977, 135.3293538093567}),
                 open_row(5, 5, 250.0f), open_row(2, 2, 200.0f)});
}

TEST(AnalyzeTerrainScan, Ut013) {  // trace: UT-analyze_terrain_scan-013
    GridRange range = range_012();
    range.z14 = true;
    const Components components = {merged(1035, 400.0f, 0, 2644, 150.25f, true),
                                   component(259, 300.0f, 1, KeyCol::Sea, -1, 0.0f, true, false)};
    // 2.4 の tile_to_latlon
    expect_rows(rows_of(components, 258, 130, range),
                {col_row(3, 4, 400.0f, 150.25f, 249.75f, 10,
                         {3673663.5, 1661449.5, 22, 34.99333577626061, 135.31306743621826}),
                 sea_row(1, 1, 300.0f)});
}

TEST(AnalyzeTerrainScan, Ut014) {  // trace: UT-analyze_terrain_scan-014
    const auto expect_invalid = [](const char* mark, const Components& components, int width, int height,
                                   const GridRange& range) {
        SCOPED_TRACE(mark);
        EXPECT_THROW(rows_of(components, width, height, range), std::invalid_argument);
    };
    const GridRange range = range_012();
    expect_invalid("(a)", components_012(), 513, 258, range);
    expect_invalid("(b)", components_012(), 514, 257, range);
    GridRange z14 = range;
    z14.z14 = true;
    expect_invalid("(c)", components_012(), 514, 258, z14);
    Components d = components_012();
    d[0].peak_pixel = 132612;
    expect_invalid("(d)", d, 514, 258, range);
    Components e = components_012();
    e[1].col_pixel = -1;
    expect_invalid("(e)", e, 514, 258, range);
    Components f = components_012();
    f[3].key_col_resolved = true;
    expect_invalid("(f)", f, 514, 258, range);
    Components g = components_012();
    g[3].border = false;
    expect_invalid("(g)", g, 514, 258, range);
}

TEST(AnalyzeTerrainScan, Ut015) {  // trace: UT-analyze_terrain_scan-015
    const ElevationGrid grid = grid_001a();
    const Order order = {8, 14, 7, 9, 16, 15};  // UT 01 の (a) の走査の順
    const Components components = components_012();
    const GridRange range = range_012();
    struct Case {
        const char* mark;
        std::function<void()> call;
    };
    const std::vector<Case> cases = {
        {"(a)", [&] { make_scan_order(grid); }},
        {"(b)", [&] { scan_peaks_and_cols(grid, order); }},
        {"(c)", [] { apply_sea_level_rule({undecided(0, 100.0f, 0)}); }},
        {"(d)", [&] { build_col_list(components, 514, 258, range); }},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.mark);
        const ChildResult got = run_child([&] {
            if (kill(getpid(), SIGTERM) != 0) {
                std::_Exit(123);
            }
            c.call();
        });
        ASSERT_EQ(got.failure, "") << got.err;
        ASSERT_TRUE(WIFEXITED(got.status)) << got.status;
        EXPECT_EQ(WEXITSTATUS(got.status), 143);
        EXPECT_EQ(exit_request_lines(got.out), std::vector<std::string>{"EXITREQUEST_CODE 143"});
    }
}

TEST(AnalyzeTerrainScan, Ut016) {  // trace: UT-analyze_terrain_scan-016
    const GridRange range = range_016();
    Components components = {merged(4311875586, 300.0f, 0, 4311941381, 120.5f, true)};
    {
        SCOPED_TRACE("(a)");
        // 2.4 の tile_to_latlon。経度も差 1e-12 以下で比べる
        expect_rows(rows_of(components, 65794, 65794, range),
                    {col_row(2, 65536, 300.0f, 120.5f, 179.5f, 3,
                             {7347202.5, 3388416.5, 23, 32.657857671573154, 135.3077244758606})},
                    1e-12);
    }
    {
        SCOPED_TRACE("(b)");
        components[0].peak_pixel = 4328850436;
        EXPECT_THROW(rows_of(components, 65794, 65794, range), std::invalid_argument);
    }
}

TEST(AnalyzeTerrainScan, Ut017) {  // trace: UT-analyze_terrain_scan-017
    const ElevationGrid grid = small_grid(258, 258, pixels_017());
    const ToRows got = run_to_rows(grid, one_tile_range(false));
    EXPECT_EQ(got.components.size(), 1u);
    expect_rows(got.rows, {sea_row(10, 10, 500.0f)});
    expect_same_run(got, run_to_rows(grid, one_tile_range(false)));
}

TEST(AnalyzeTerrainScan, Ut018) {  // trace: UT-analyze_terrain_scan-018
    std::vector<Pixel> pixels;
    fill(pixels, 9, 13, 9, 12, 100.0f);
    add(pixels, {{10, 10, 500.0f}, {12, 10, 500.0f}, {11, 11, 500.0f}});
    struct Case {
        const char* mark;
        int size;
        bool z14;
        Coord coord;  // 2.4 の tile_to_latlon
    };
    const std::vector<Case> cases = {
        {"(a)", 258, false, {7433226.5, 3308810.5, 23, 35.48714411648639, 138.9994740486145}},
        {"(b)", 130, true, {3716618.5, 1654410.5, 22, 35.48677720744386, 138.999924659729}},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.mark);
        const ElevationGrid grid = small_grid(c.size, c.size, pixels);
        const ToRows got = run_to_rows(grid, one_tile_range(c.z14));
        EXPECT_EQ(got.components.size(), 2u);
        expect_rows(got.rows, {sea_row(10, 10, 500.0f), col_row(12, 10, 500.0f, 500.0f, 0.0f, 11, c.coord)});
        expect_same_run(got, run_to_rows(grid, one_tile_range(c.z14)));
    }
}

TEST(AnalyzeTerrainScan, Ut019) {  // trace: UT-analyze_terrain_scan-019
    const ToRows got = run_to_rows(small_grid(258, 258, pixels_019()), one_tile_range(false));
    EXPECT_EQ(got.components.size(), 2u);
    expect_rows(got.rows, {sea_row(8, 8, 300.0f), sea_row(20, 8, 300.0f)});
}

TEST(AnalyzeTerrainScan, Ut020) {  // trace: UT-analyze_terrain_scan-020
    const ToRows got = run_to_rows(small_grid(258, 258,
                                              {{10, 1, 200.0f},
                                               {20, 2, 200.0f},
                                               {1, 15, 200.0f},
                                               {15, 15, 200.0f},
                                               {256, 15, 200.0f},
                                               {15, 256, 200.0f},
                                               {14, 15, -9999.0f}}),
                                   one_tile_range(false));
    EXPECT_EQ(got.components.size(), 6u);
    expect_rows(got.rows, {open_row(10, 1, 200.0f), sea_row(20, 2, 200.0f), open_row(1, 15, 200.0f),
                           sea_row(15, 15, 200.0f), open_row(256, 15, 200.0f), open_row(15, 256, 200.0f)});
}

TEST(AnalyzeTerrainScan, Ut021) {  // trace: UT-analyze_terrain_scan-021
    const ToRows got = run_to_rows(small_grid(258, 258, pixels_021()), one_tile_range(false));
    EXPECT_EQ(got.components.size(), 2u);
    expect_rows(got.rows, {sea_row(14, 10, 600.0f), sea_row(10, 10, 400.0f)});
}

TEST(AnalyzeTerrainScan, Ut022) {  // trace: UT-analyze_terrain_scan-022
    const char* large = std::getenv("FINDSUMMITS_LARGE_TESTS");
    if (large == nullptr || std::string(large) != "1") {
        GTEST_SKIP() << "約 32GiB のメモリを使う。FINDSUMMITS_LARGE_TESTS=1 のときだけ動かす";
    }
    const ToRows got =
        run_to_rows(small_grid(65794, 65794, {{10, 300, 300.0f}, {10, 65500, 300.0f}}), range_016());
    EXPECT_EQ(got.order, (Order{19738210, 4309507010}));
    expect_rows(got.rows, {sea_row(10, 300, 300.0f), sea_row(10, 65500, 300.0f)});
}

TEST(AnalyzeTerrainScan, Ut023) {  // trace: UT-analyze_terrain_scan-023
    std::vector<Pixel> pixels;
    fill(pixels, 8, 12, 8, 12, 100.0f);
    add(pixels, {{9, 9, 300.0f}, {11, 9, 300.0f}, {10, 11, 200.0f}, {10, 10, 150.0f}});
    struct Case {
        const char* mark;
        int size;
        bool z14;
        Coord coord;  // 2.4 の tile_to_latlon
    };
    const std::vector<Case> cases = {
        {"(a)", 258, false, {7433225.5, 3308809.5, 23, 35.487179060117356, 138.99943113327026}},
        {"(b)", 130, true, {3716617.5, 1654409.5, 22, 35.48684709500968, 138.99983882904053}},
    };
    for (const Case& c : cases) {
        SCOPED_TRACE(c.mark);
        const ToRows got = run_to_rows(small_grid(c.size, c.size, pixels), one_tile_range(c.z14));
        EXPECT_EQ(got.components.size(), 3u);
        expect_rows(got.rows, {sea_row(9, 9, 300.0f), col_row(11, 9, 300.0f, 150.0f, 150.0f, 10, c.coord),
                               col_row(10, 11, 200.0f, 150.0f, 50.0f, 10, c.coord)});
    }
}

TEST(AnalyzeTerrainScan, Ut024) {  // trace: UT-analyze_terrain_scan-024
    const ToRows got = run_to_rows(small_grid(258, 258, {{9, 2, 300.0f}, {11, 2, 200.0f}, {10, 1, 150.0f}}),
                                   one_tile_range(false));
    EXPECT_EQ(got.components.size(), 2u);
    // 2.4 の tile_to_latlon
    expect_rows(got.rows, {open_row(9, 2, 300.0f),
                           col_row(11, 2, 200.0f, 150.0f, 50.0f, 1,
                                   {7433225.5, 3308800.5, 23, 35.487493552112355, 138.99943113327026})});
}

TEST(AnalyzeTerrainScan, Ut025) {  // trace: UT-analyze_terrain_scan-025
    const ToRows got = run_to_rows(small_grid(258, 258, {{9, 3, 300.0f}, {11, 1, 200.0f}, {10, 2, 150.0f}}),
                                   one_tile_range(false));
    EXPECT_EQ(got.components.size(), 2u);
    expect_rows(got.rows, {open_row(9, 3, 300.0f), open_row(11, 1, 200.0f)});
}

TEST(AnalyzeTerrainScan, Ut026) {  // trace: UT-analyze_terrain_scan-026
    const ToRows got = run_to_rows(
        small_grid(258, 258, {{252, 11, 300.0f}, {254, 13, 200.0f}, {253, 12, 150.0f}}), one_tile_range(false));
    EXPECT_EQ(got.components.size(), 2u);
    // 2.4 の tile_to_latlon
    expect_rows(got.rows, {sea_row(252, 11, 300.0f),
                           col_row(254, 13, 200.0f, 150.0f, 50.0f, 4,
                                   {7433468.5, 3308811.5, 23, 35.48710917284022, 139.00985956192017})});
}

TEST(AnalyzeTerrainScan, Ut027) {  // trace: UT-analyze_terrain_scan-027
    std::vector<Pixel> a = pixels_017();
    add(a, {{14, 10, 50.0f}, {15, 10, 300.0f}});
    std::vector<Pixel> b = pixels_019();
    fill(b, 10, 18, 8, 8, 50.0f);
    std::vector<Pixel> c = pixels_021();
    add(c, {{16, 10, 50.0f}, {17, 10, 300.0f}});
    struct Case {
        const char* mark;
        std::vector<Pixel> pixels;
        std::size_t components;
        std::vector<WantRow> rows;
    };
    // コルの座標は 2.4 の tile_to_latlon
    const std::vector<Case> cases = {
        {"(a)", a, 2,
         {sea_row(10, 10, 500.0f),
          col_row(15, 10, 300.0f, 50.0f, 250.0f, 10,
                  {7433229.5, 3308809.5, 23, 35.487179060117356, 138.99960279464722})}},
        {"(b)", b, 2,
         {sea_row(8, 8, 300.0f),
          col_row(20, 8, 300.0f, 50.0f, 250.0f, 8,
                  {7433233.5, 3308807.5, 23, 35.48724894733371, 138.99977445602417})}},
        {"(c)", c, 3,
         {sea_row(14, 10, 600.0f), sea_row(10, 10, 400.0f),
          col_row(17, 10, 300.0f, 50.0f, 250.0f, 10,
                  {7433231.5, 3308809.5, 23, 35.487179060117356, 138.9996886253357})}},
    };
    for (const Case& k : cases) {
        SCOPED_TRACE(k.mark);
        const ToRows got = run_to_rows(small_grid(258, 258, k.pixels), one_tile_range(false));
        EXPECT_EQ(got.components.size(), k.components);
        expect_rows(got.rows, k.rows);
    }
}

TEST(AnalyzeTerrainScan, Ut028) {  // trace: UT-analyze_terrain_scan-028
    const Scanned got = run_scan(small_grid(9, 7, {{3, 3, 300.0f}, {4, 3, 200.0f}, {5, 3, 100.0f}}));
    EXPECT_EQ(got.order, (Order{30, 31, 32}));
    const Component c0 = undecided(30, 300.0f, 0);
    {
        SCOPED_TRACE("走査の後");
        expect_components(got.scanned, {c0});
    }
    {
        SCOPED_TRACE("海面確定の後");
        expect_components(got.after, {sea(c0)});
    }
}
