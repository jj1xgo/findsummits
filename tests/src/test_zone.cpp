#include "common.hpp"
#include "convert.hpp"
#include "csv.hpp"
#include "grid.hpp"
#include "scan.hpp"
#include "zone.hpp"

#include <gtest/gtest.h>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cmath>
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
#include <limits>
#include <random>
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>
#include <utility>
#include <vector>

namespace {

namespace fs = std::filesystem;
using Pixels = std::vector<std::int64_t>;
using Marks = std::vector<std::uint64_t>;
using Meshes = std::set<std::string>;

// ---- 同じプロセス（UT 6.8 の準備）の出力を捕まえる部分 ----

struct TempDir {
    std::string path;
    TempDir() {
        std::string name = (fs::canonical(fs::temp_directory_path()) / "test_zone_XXXXXX").string();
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

std::string read_bytes(const std::string& path) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        throw std::runtime_error("read_bytes: " + path);
    }
    return std::string(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
}

struct Output {
    std::string out;
    std::string err;
};

// 呼び出しの間の標準出力と標準エラー出力を捕まえる。付け替えの間は EXPECT を置かない
Output capture_output(const std::function<void()>& call) {
    const TempDir capture;
    std::fflush(nullptr);
    {
        const Redirect out(1, capture.sub("stdout"));
        const Redirect err(2, capture.sub("stderr"));
        call();
        std::fflush(nullptr);
    }
    return {read_bytes(capture.sub("stdout")), read_bytes(capture.sub("stderr"))};
}

// std::invalid_argument を投げれば真（ほかの例外はそのまま出る）
bool throws_invalid_argument(const std::function<void()>& call) {
    try {
        call();
    } catch (const std::invalid_argument&) {
        return true;
    }
    return false;
}

// ---- 基本の範囲、広い bbox、小さいグリッド（UT 6.8 の準備） ----

constexpr int width = 514;
constexpr int height = 258;
constexpr long long activation_drop_m = 25;
constexpr long long delete_drop_m = 250;

GridRange base_range() {
    GridRange range;
    range.meshes = {"5235"};
    range.z14 = false;
    range.box.bbox = mesh_to_latlon("5235");
    range.box.x_min = 28671;
    range.box.x_max = 28672;
    range.box.y_min = 12979;
    range.box.y_max = 12979;
    return range;
}

GridRange wide_range() {
    GridRange range = base_range();
    range.box.bbox = MeshBounds{34.666666666666664, 134.0, 35.333333333333336, 136.0};
    return range;
}

constexpr std::int64_t number(int px, int py) {
    return static_cast<std::int64_t>(py) * width + px;
}

struct Pixel {
    int px;
    int py;
    float value;
};

void put(ElevationGrid& grid, int px, int py, float value) {
    grid.values[static_cast<std::size_t>(static_cast<std::int64_t>(py) * grid.width + px)] = value;
}

// 「小さいグリッド」の形で、大きさを替えたもの
ElevationGrid grid_of(int w, int h, const std::vector<Pixel>& pixels) {
    ElevationGrid grid;
    grid.width = w;
    grid.height = h;
    grid.values.assign(static_cast<std::size_t>(w) * static_cast<std::size_t>(h), 0.0f);
    for (const Pixel& p : pixels) {
        put(grid, p.px, p.py, p.value);
    }
    return grid;
}

ElevationGrid small_grid(const std::vector<Pixel>& pixels) {
    return grid_of(width, height, pixels);
}

Marks new_marks() {
    return Marks(static_cast<std::size_t>((static_cast<std::int64_t>(width) * height + 63) / 64), 0);
}

PeakCsvRow peak_row(int px, int py, float peak_elevation) {
    PeakCsvRow row;
    row.row.peak = GridXY{px, py};
    row.row.peak_elevation = peak_elevation;
    row.lat_text = "34.99952318";
    row.lon_text = "135.00184536";
    return row;
}

PeakCsvRow resolved_row(int px, int py, float peak_elevation, float col_elevation) {
    PeakCsvRow row = peak_row(px, py, peak_elevation);
    row.row.col_elevation = col_elevation;
    row.row.key_col_resolved = true;
    return row;
}

// ---- 期待の形の書き方: 塗った画素は番号を昇順に並べた集合で比べる ----

Pixels sorted(Pixels pixels) {
    std::sort(pixels.begin(), pixels.end());
    return pixels;
}

void expect_painted(const ZoneFill& got, const Pixels& expected, std::int64_t peak) {
    EXPECT_EQ(sorted(got.pixels), sorted(expected));
    ASSERT_FALSE(got.pixels.empty());
    EXPECT_EQ(got.pixels.front(), peak);
}

void expect_threshold(const ZoneThreshold& got, std::int64_t key, bool exclusive) {
    EXPECT_EQ(got.key, key);
    EXPECT_EQ(got.exclusive, exclusive);
}

// ---- UT 01・05・06 の準備 ----

ElevationGrid grid_001() {
    return small_grid({{300, 100, 1000.0f},
                       {301, 100, 975.0f},
                       {302, 100, 974.99f},
                       {299, 101, 980.0f},
                       {298, 102, 990.0f},
                       {297, 103, 990.0f},
                       {299, 99, -9999.0f},
                       {295, 105, 990.0f}});
}

ZoneFill call_001(const ElevationGrid& grid, const GridRange& range, Marks& marks) {
    return fill_zone(peak_row(300, 100, 1000.0f), ZoneKind::Activation, grid, range, activation_drop_m,
                     delete_drop_m, marks);
}

void expect_001(const ZoneFill& got) {
    expect_painted(got,
                   {number(300, 100), number(301, 100), number(299, 101), number(298, 102), number(297, 103)},
                   number(300, 100));
    expect_threshold(got.threshold, 97500, false);
}

// ---- 期待の形の書き方: 環は角 (cx, cy) の並びで書き、各角を文字列にして比べる（基本の範囲） ----

using Cells = std::vector<std::pair<int, int>>;                 // 画素か角の (x, y) の並び
using Ring = std::vector<std::pair<std::string, std::string>>;  // (緯度, 経度)
using Polygon = std::vector<Ring>;                              // 先頭が外周、続きが穴

Ring text_ring(const std::vector<ZoneVertex>& vertices) {
    Ring ring;
    for (const ZoneVertex& v : vertices) {
        ring.emplace_back(v.lat_text, v.lon_text);
    }
    return ring;
}

std::vector<Polygon> text_shape(const std::vector<ZonePolygon>& polygons) {
    std::vector<Polygon> shape;
    for (const ZonePolygon& polygon : polygons) {
        Polygon rings{text_ring(polygon.outer)};
        for (const auto& hole : polygon.holes) {
            rings.push_back(text_ring(hole));
        }
        shape.push_back(rings);
    }
    return shape;
}

Ring corner_ring(const Cells& corners) {
    Ring ring;
    for (const auto& [cx, cy] : corners) {
        const LatLon c = tile_to_latlon(7339775 + cx, 3322623 + cy, 23);
        ring.emplace_back(format_coord(c.lat), format_coord(c.lon));
    }
    return ring;
}

std::vector<Polygon> expected_shape(const std::vector<std::vector<Cells>>& polygons) {
    std::vector<Polygon> shape;
    for (const auto& polygon : polygons) {
        Polygon rings;
        for (const Cells& corners : polygon) {
            rings.push_back(corner_ring(corners));
        }
        shape.push_back(rings);
    }
    return shape;
}

std::vector<ZonePolygon> outline_of(const Cells& pixels) {
    Pixels numbers;
    for (const auto& [px, py] : pixels) {
        numbers.push_back(number(px, py));
    }
    return trace_outline(numbers, base_range());
}

// ---- UT 18 の期待の性質 ----

using Walk = std::vector<std::pair<long long, long long>>;  // 閉じる頂点を含む角の並び

// 頂点の文字列を、UT 18 の (2) の式でグリッドの角 (cx, cy) に戻す
Walk corners_of(const std::vector<ZoneVertex>& ring) {
    const double pi = std::acos(-1.0);
    const double scale = 8388608.0;  // 2^23
    Walk walk;
    for (const ZoneVertex& vertex : ring) {
        const double r = std::stod(vertex.lat_text) * pi / 180.0;
        const long long gx = std::llround((std::stod(vertex.lon_text) + 180.0) / 360.0 * scale);
        const long long gy = std::llround((1.0 - std::log(std::tan(r) + 1.0 / std::cos(r)) / pi) / 2.0 * scale);
        walk.emplace_back(gx - 7339775, gy - 3322623);
    }
    return walk;
}

// LLD 6.8.3 の trace_outline の 7 の A
long long area_of(const Walk& ring) {
    long long a = 0;
    for (std::size_t i = 0; i + 1 < ring.size(); ++i) {
        a += ring[i + 1].first * ring[i].second - ring[i].first * ring[i + 1].second;
    }
    return a;
}

// 画素 (px, py) の中心から東への半直線と、縦の辺の交わりの数が奇数なら内側
bool encloses(const Walk& ring, int px, int py) {
    bool inside = false;
    for (std::size_t i = 0; i + 1 < ring.size(); ++i) {
        const auto& [x0, y0] = ring[i];
        const auto& [x1, y1] = ring[i + 1];
        if (x0 == x1 && x0 > px && std::min(y0, y1) <= py && py < std::max(y0, y1)) {
            inside = !inside;
        }
    }
    return inside;
}

// ---- 「同じプロセス」の write_zone_geojson（UT 6.9 の準備の読み替え） ----

// 一時のディレクトリと、その下に作った csv_dir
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

struct ZoneInput {
    std::vector<PeakCsvRow> rows;
    std::vector<RowZones> zones;
    std::string analysis_id = "3-5235";
};

void write_input(const ZoneInput& input, const std::string& csv_dir) {
    write_zone_geojson(input.rows, input.zones, input.analysis_id, csv_dir);
}

struct Written {
    int exits = 0;    // ExitRequest を捕まえた回数
    int code = -1;    // ExitRequest の code
    int invalid = 0;  // std::invalid_argument を捕まえた回数
    std::string err;
};

Written write_captured(const ZoneInput& input, const std::string& csv_dir) {
    Written result;
    result.err = capture_output([&] {
                     try {
                         write_input(input, csv_dir);
                     } catch (const ExitRequest& e) {
                         ++result.exits;
                         result.code = e.code;
                     } catch (const std::invalid_argument&) {
                         ++result.invalid;
                     }
                 }).err;
    return result;
}

// ZW1（LLD 6.8.4 の文面の写し）
std::string zw1(const std::string& csv_dir, const std::string& reason) {
    return "ERROR: per-mesh ピーク候補 GeoJSON を書けない: " + csv_dir + "/3-5235.geojson: " + reason +
           "\n対処: " + csv_dir +
           " の空きと権限を確かめてから、止まったコマンドを同じ引数で起動し直す"
           "（それより前のメッシュの出力は残っていて、起動し直すと書き直す）\n";
}

// ---- UT 20 の入力 ----

PeakCsvRow geojson_row(const char* lat, const char* lon, bool resolved, double col_lat, double col_lon) {
    PeakCsvRow row;
    row.lat_text = lat;
    row.lon_text = lon;
    row.row.key_col_resolved = resolved;
    row.row.col_lat = col_lat;
    row.row.col_lon = col_lon;
    return row;
}

ZoneInput input_020() {
    const std::vector<ZoneVertex> a = {
        {"35.1", "135.1"}, {"35.0", "135.1"}, {"35.0", "135.2"}, {"35.1", "135.2"}, {"35.1", "135.1"}};
    const std::vector<ZoneVertex> b = {
        {"35.3", "135.3"}, {"35.2", "135.3"}, {"35.2", "135.4"}, {"35.3", "135.4"}, {"35.3", "135.3"}};
    const std::vector<ZoneVertex> h = {
        {"35.08", "135.12"}, {"35.08", "135.18"}, {"35.02", "135.18"}, {"35.02", "135.12"}, {"35.08", "135.12"}};
    ZoneInput input;
    input.rows = {geojson_row("34.99999777", "135.00002146", true, 35.01234567891, 135.1),
                  geojson_row("36.00465613", "139.99880075", false, 0.0, 0.0),
                  geojson_row("34.99999777", "135.00006437", true, 0.0, 0.0)};
    input.zones = {{{{a, {h}}}, true, {{a, {}}}, true},
                   {{{b, {}}, {a, {}}}, false, {{b, {}}}, true},
                   {{{b, {}}}, true, {{a, {}}}, false}};
    return input;
}

// ---- 子のプロセスの待ちと回収（UT 1.2 の「待ちの上限」） ----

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

// pid が正の子について、パイプを EOF まで読んで回収する。fds は読む側（使わない所は -1）
void wait_child(pid_t pid, std::array<pollfd, 2> fds, const std::array<std::string*, 2>& sinks,
                std::chrono::steady_clock::time_point deadline, ChildResult& result) {
    bool timed_out = false;
    while (fds[0].fd >= 0 || fds[1].fd >= 0) {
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
            }
        }
    }
    for (const pollfd& p : fds) {
        if (p.fd >= 0) {
            close(p.fd);
        }
    }
    if (result.failure.empty() && !timed_out && reap_until(pid, result.status, deadline)) {
        return;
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
}

// ---- 子のプロセス（書けない）（UT 6.9 の準備の読み替え） ----

[[noreturn]] void unwritable_child(rlim_t limit_bytes, const std::array<int, 2>& err_pipe, const ZoneInput& input,
                                   const std::string& csv_dir) {
    setpgid(0, 0);
    if (dup2(err_pipe[1], 2) < 0) {
        std::_Exit(125);
    }
    close(err_pipe[0]);
    close(err_pipe[1]);
    rlimit limit{};
    if (getrlimit(RLIMIT_FSIZE, &limit) != 0) {
        std::_Exit(124);
    }
    limit.rlim_cur = limit_bytes;
    if (setrlimit(RLIMIT_FSIZE, &limit) != 0) {
        std::_Exit(123);
    }
    try {
        write_input(input, csv_dir);
    } catch (const ExitRequest& e) {
        std::_Exit(e.code);
    } catch (...) {
        std::_Exit(99);
    }
    std::_Exit(EXIT_OK);
}

ChildResult write_in_child(rlim_t limit_bytes, const ZoneInput& input, const std::string& csv_dir) {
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
        unwritable_child(limit_bytes, err_pipe, input, csv_dir);
    }
    close(err_pipe[1]);
    // pid が正でなければ kill を呼ばない（0 や -1 は自分のグループや全プロセスを指す）
    if (pid <= 0) {
        close(err_pipe[0]);
        result.failure = "fork";
        return result;
    }
    setpgid(pid, pid);
    wait_child(pid, {{{err_pipe[0], POLLIN, 0}, {-1, POLLIN, 0}}}, {&result.err, &result.err}, deadline, result);
    return result;
}

// ---- 子のプロセス（UT 6.12 の準備と ExitRequest の印） ----

void write_or_exit(int fd, const std::string& s) {
    std::size_t done = 0;
    while (done < s.size()) {
        const ssize_t n = write(fd, s.data() + done, s.size() - done);
        if (n >= 0) {
            done += static_cast<std::size_t>(n);
        } else if (errno != EINTR) {
            std::exit(EXIT_ERROR);
        }
    }
}

[[noreturn]] void logged_child(const std::string& config_path, const std::function<void()>& step,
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
ChildResult run_logged_child(const std::function<void()>& step) {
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
        logged_child(config_path, step, out_pipe, err_pipe);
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
    wait_child(pid, {{{out_pipe[0], POLLIN, 0}, {err_pipe[0], POLLIN, 0}}}, {&result.out, &result.err}, deadline,
               result);
    return result;
}

// 標準出力の行のうち、EXITREQUEST_CODE と空白 1 つで始まるもの
std::vector<std::string> exit_marks(const std::string& out) {
    std::vector<std::string> marks;
    for (std::size_t begin = 0; begin < out.size();) {
        const std::size_t end = std::min(out.find('\n', begin), out.size());
        const std::string line = out.substr(begin, end - begin);
        if (line.rfind("EXITREQUEST_CODE ", 0) == 0) {
            marks.push_back(line);
        }
        begin = end + 1;
    }
    return marks;
}

// ---- 1 タイルの範囲、角の範囲（UT 6.8 の準備） ----

constexpr int tile_size = 258;  // 1 タイルの範囲の W と H

GridRange tile_one_range() {
    GridRange range;
    range.meshes = {"5338", "5339"};
    range.z14 = false;
    range.box.bbox = MeshBounds{35.333333333333336, 138.0, 36.0, 140.0};
    range.box.x_min = 29036;
    range.box.x_max = 29036;
    range.box.y_min = 12925;
    range.box.y_max = 12925;
    return range;
}

GridRange corner_range() {
    GridRange range = base_range();
    range.box.y_min = 12942;
    range.box.y_max = 12942;
    return range;
}

// ---- 画素の集合と値の置き方 ----

using CellSet = std::set<std::pair<int, int>>;  // 画素 (px, py)

CellSet rect(int x0, int x1, int y0, int y1) {
    CellSet cells;
    for (int py = y0; py <= y1; ++py) {
        for (int px = x0; px <= x1; ++px) {
            cells.emplace(px, py);
        }
    }
    return cells;
}

CellSet join(CellSet cells, const CellSet& added) {
    cells.insert(added.begin(), added.end());
    return cells;
}

CellSet drop(CellSet cells, const CellSet& removed) {
    for (const auto& cell : removed) {
        cells.erase(cell);
    }
    return cells;
}

void paint(ElevationGrid& grid, const CellSet& cells, float value) {
    for (const auto& [px, py] : cells) {
        put(grid, px, py, value);
    }
}

// ---- ゾーンまで通す（UT 6.8 の前置き） ----

struct Zone {
    ZoneThreshold threshold;
    bool complete = false;
    std::vector<ZonePolygon> polygons;
};

struct Scene {
    GridRange range;
    ElevationGrid grid;
    Meshes japan = {"5338", "5339"};
    Meshes excluded{};
    long long activation_drop = activation_drop_m;
    long long delete_drop = delete_drop_m;
};

using Edge = std::pair<std::pair<int, int>, std::pair<int, int>>;  // 角 (cx, cy) の小さい方が先

Edge unit_edge(std::pair<int, int> a, std::pair<int, int> b) {
    return a < b ? Edge(a, b) : Edge(b, a);
}

// (3) と (4): 外周を含むすべての画素の中心の内外、頂点の文字列、1 画素の長さに割った辺の全体
void expect_outline(const std::vector<ZonePolygon>& polygons, const Scene& scene, const CellSet& cells) {
    const double pi = std::acos(-1.0);
    const double scale = 8388608.0;  // 2^23
    const long long origin_gx = 256LL * scene.range.box.x_min - 1;
    const long long origin_gy = 256LL * scene.range.box.y_min - 1;
    std::vector<Edge> edges;
    std::vector<std::vector<Walk>> shape;  // 先頭が外周、続きが穴
    for (const ZonePolygon& polygon : polygons) {
        std::vector<std::vector<ZoneVertex>> rings{polygon.outer};
        rings.insert(rings.end(), polygon.holes.begin(), polygon.holes.end());
        std::vector<Walk> walks;
        for (const std::vector<ZoneVertex>& ring : rings) {
            Walk walk;
            for (const ZoneVertex& vertex : ring) {
                // UT 18 の (2) の式で角に戻す
                const double r = std::stod(vertex.lat_text) * pi / 180.0;
                const long long gx = std::llround((std::stod(vertex.lon_text) + 180.0) / 360.0 * scale);
                const long long gy =
                    std::llround((1.0 - std::log(std::tan(r) + 1.0 / std::cos(r)) / pi) / 2.0 * scale);
                // 2.4 の tile_to_latlon
                const LatLon c = tile_to_latlon(static_cast<double>(gx), static_cast<double>(gy), 23);
                EXPECT_EQ(vertex.lat_text, format_coord(c.lat));
                EXPECT_EQ(vertex.lon_text, format_coord(c.lon));
                walk.emplace_back(gx - origin_gx, gy - origin_gy);
            }
            for (std::size_t i = 0; i + 1 < walk.size(); ++i) {
                std::pair<int, int> from(static_cast<int>(walk[i].first), static_cast<int>(walk[i].second));
                const std::pair<int, int> to(static_cast<int>(walk[i + 1].first),
                                             static_cast<int>(walk[i + 1].second));
                ASSERT_TRUE(from.first == to.first || from.second == to.second);
                while (from != to) {
                    const std::pair<int, int> next(
                        from.first + (to.first > from.first) - (to.first < from.first),
                        from.second + (to.second > from.second) - (to.second < from.second));
                    edges.push_back(unit_edge(from, next));
                    from = next;
                }
            }
            walks.push_back(walk);
        }
        shape.push_back(walks);
    }

    std::vector<Edge> boundary;
    for (const auto& [px, py] : cells) {
        if (cells.count({px, py - 1}) == 0) {
            boundary.push_back(unit_edge({px, py}, {px + 1, py}));
        }
        if (cells.count({px, py + 1}) == 0) {
            boundary.push_back(unit_edge({px, py + 1}, {px + 1, py + 1}));
        }
        if (cells.count({px - 1, py}) == 0) {
            boundary.push_back(unit_edge({px, py}, {px, py + 1}));
        }
        if (cells.count({px + 1, py}) == 0) {
            boundary.push_back(unit_edge({px + 1, py}, {px + 1, py + 1}));
        }
    }
    std::sort(edges.begin(), edges.end());
    std::sort(boundary.begin(), boundary.end());
    EXPECT_EQ(edges, boundary);

    CellSet inside;
    for (int py = 0; py < scene.grid.height; ++py) {
        for (int px = 0; px < scene.grid.width; ++px) {
            const bool in = std::any_of(shape.begin(), shape.end(), [&](const std::vector<Walk>& walks) {
                return encloses(walks.front(), px, py) &&
                       std::none_of(std::next(walks.begin()), walks.end(),
                                    [&](const Walk& hole) { return encloses(hole, px, py); });
            });
            if (in) {
                inside.emplace(px, py);
            }
        }
    }
    EXPECT_EQ(inside, cells);
}

// 1 つの行と 1 つの種類を通して、(1)〜(4) を照らす
Zone zone_through(const PeakCsvRow& row, ZoneKind kind, const Scene& scene, const CellSet& cells, bool complete) {
    SCOPED_TRACE(kind == ZoneKind::Activation ? "アクティベーションゾーン" : "delete判定ゾーン");
    const std::int64_t w = scene.grid.width;
    Marks marks(static_cast<std::size_t>((w * scene.grid.height + 63) / 64), 0);
    const ZoneFill fill = fill_zone(row, kind, scene.grid, scene.range, scene.activation_drop, scene.delete_drop,
                                    marks);
    Pixels expected;
    for (const auto& [px, py] : cells) {
        expected.push_back(py * w + px);
    }
    expect_painted(fill, expected, row.row.peak.py * w + row.row.peak.px);

    Zone zone;
    zone.threshold = fill.threshold;
    zone.complete = judge_area_complete(fill.pixels, fill.threshold, scene.grid, scene.range, scene.japan,
                                        scene.excluded);
    EXPECT_EQ(zone.complete, complete);
    zone.polygons = trace_outline(fill.pixels, scene.range);
    expect_outline(zone.polygons, scene, cells);
    return zone;
}

// ---- 行まで通す（UT 6.8 の前置き）と、行の比べ方（UT 6.6 の「行の書き方」） ----

struct ThroughRows {
    std::vector<PeakColRow> before;  // フィルタの前
    std::vector<PeakCsvRow> after;   // フィルタの後
};

ThroughRows rows_through(const Scene& scene) {
    const std::vector<std::int64_t> order = make_scan_order(scene.grid);
    const std::vector<Component> components = apply_sea_level_rule(scan_peaks_and_cols(scene.grid, order));
    ThroughRows rows;
    rows.before = build_col_list(components, scene.grid.width, scene.grid.height, scene.range);
    rows.after = filter_peak_rows(rows.before, scene.range, "3-5338", 130, {});
    return rows;
}

struct WantRow {
    PeakColRow row;  // col_lat・col_lon は、has_coord が偽なら 0.0 を期待する
    bool has_coord = false;
    double x = 0.0;  // tile_to_latlon の引数
    double y = 0.0;
    double lat = 0.0;  // UT が書いた緯度と経度
    double lon = 0.0;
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

void expect_row(const PeakColRow& got, const WantRow& want) {
    const PeakColRow& w = want.row;
    EXPECT_EQ(got.peak.px, w.peak.px);
    EXPECT_EQ(got.peak.py, w.peak.py);
    EXPECT_EQ(got.peak_elevation, w.peak_elevation);
    EXPECT_EQ(got.col_elevation, w.col_elevation);
    EXPECT_EQ(got.prominence, w.prominence);
    EXPECT_EQ(got.key_col_resolved, w.key_col_resolved);
    EXPECT_EQ(got.col_margin_px, w.col_margin_px);
    if (!want.has_coord) {
        EXPECT_EQ(got.col_lat, 0.0);
        EXPECT_EQ(got.col_lon, 0.0);
        return;
    }
    const LatLon call = tile_to_latlon(want.x, want.y, 23);  // 2.4 の tile_to_latlon
    EXPECT_EQ(got.col_lat, call.lat);
    EXPECT_EQ(got.col_lon, call.lon);
    EXPECT_NEAR(got.col_lat, want.lat, 1e-12);
    EXPECT_EQ(got.col_lon, want.lon);
}

// フィルタの前の行の全部の欄と、フィルタの後の行（前の行の先頭から kept 個）の row の全部の欄
void expect_rows(const ThroughRows& got, const std::vector<WantRow>& want, std::size_t kept) {
    ASSERT_EQ(got.before.size(), want.size());
    for (std::size_t i = 0; i < want.size(); ++i) {
        SCOPED_TRACE("フィルタの前の行 [" + std::to_string(i) + "]");
        expect_row(got.before[i], want[i]);
    }
    ASSERT_EQ(got.after.size(), kept);
    for (std::size_t i = 0; i < kept; ++i) {
        SCOPED_TRACE("フィルタの後の行 [" + std::to_string(i) + "]");
        const PeakColRow& a = got.after[i].row;
        const PeakColRow& b = got.before[i];
        EXPECT_EQ(a.peak.px, b.peak.px);
        EXPECT_EQ(a.peak.py, b.peak.py);
        EXPECT_EQ(a.peak_elevation, b.peak_elevation);
        EXPECT_EQ(a.col_lat, b.col_lat);
        EXPECT_EQ(a.col_lon, b.col_lon);
        EXPECT_EQ(a.col_elevation, b.col_elevation);
        EXPECT_EQ(a.prominence, b.prominence);
        EXPECT_EQ(a.key_col_resolved, b.key_col_resolved);
        EXPECT_EQ(a.col_margin_px, b.col_margin_px);
    }
}

// ---- UT 20 の期待（13 行）と UT 31 の期待（(a)〜(e)、各 5 行） ----

const std::string expected_020 =
    R"geo({"type":"FeatureCollection","features":[
{"type":"Feature","properties":{"peak_lat":34.99999777,"peak_lon":135.00002146,"feature_type":"delete_zone","area_complete":true,"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false},"geometry":{"type":"Polygon","coordinates":[[[135.1,35.1],[135.1,35.0],[135.2,35.0],[135.2,35.1],[135.1,35.1]],[[135.12,35.08],[135.18,35.08],[135.18,35.02],[135.12,35.02],[135.12,35.08]]]}},
{"type":"Feature","properties":{"peak_lat":36.00465613,"peak_lon":139.99880075,"feature_type":"delete_zone","area_complete":false,"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false},"geometry":{"type":"MultiPolygon","coordinates":[[[[135.3,35.3],[135.3,35.2],[135.4,35.2],[135.4,35.3],[135.3,35.3]]],[[[135.1,35.1],[135.1,35.0],[135.2,35.0],[135.2,35.1],[135.1,35.1]]]]}},
{"type":"Feature","properties":{"peak_lat":34.99999777,"peak_lon":135.00006437,"feature_type":"delete_zone","area_complete":true,"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false},"geometry":{"type":"Polygon","coordinates":[[[135.3,35.3],[135.3,35.2],[135.4,35.2],[135.4,35.3],[135.3,35.3]]]}},
{"type":"Feature","properties":{"peak_lat":34.99999777,"peak_lon":135.00002146,"feature_type":"activation_zone","area_complete":true,"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3},"geometry":{"type":"Polygon","coordinates":[[[135.1,35.1],[135.1,35.0],[135.2,35.0],[135.2,35.1],[135.1,35.1]]]}},
{"type":"Feature","properties":{"peak_lat":36.00465613,"peak_lon":139.99880075,"feature_type":"activation_zone","area_complete":true,"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3},"geometry":{"type":"Polygon","coordinates":[[[135.3,35.3],[135.3,35.2],[135.4,35.2],[135.4,35.3],[135.3,35.3]]]}},
{"type":"Feature","properties":{"peak_lat":34.99999777,"peak_lon":135.00006437,"feature_type":"activation_zone","area_complete":false,"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3},"geometry":{"type":"Polygon","coordinates":[[[135.1,35.1],[135.1,35.0],[135.2,35.0],[135.2,35.1],[135.1,35.1]]]}},
{"type":"Feature","properties":{"peak_lat":34.99999777,"peak_lon":135.00002146,"feature_type":"peak_col_link","_color":"#616161","_weight":2,"_opacity":1},"geometry":{"type":"LineString","coordinates":[[135.00002146,34.99999777],[135.10000000,35.01234568]]}},
{"type":"Feature","properties":{"peak_lat":34.99999777,"peak_lon":135.00002146,"feature_type":"key_col","_markerType":"CircleMarker","_radius":5,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#1565c0","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[135.10000000,35.01234568]}},
{"type":"Feature","properties":{"peak_lat":34.99999777,"peak_lon":135.00002146,"feature_type":"peak","_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#d32f2f","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[135.00002146,34.99999777]}},
{"type":"Feature","properties":{"peak_lat":36.00465613,"peak_lon":139.99880075,"feature_type":"peak","_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#d32f2f","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[139.99880075,36.00465613]}},
{"type":"Feature","properties":{"peak_lat":34.99999777,"peak_lon":135.00006437,"feature_type":"peak","_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#d32f2f","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[135.00006437,34.99999777]}}
]}
)geo";

const std::array<std::string, 5> expected_031 = {
    // (a)
    R"geo({"type":"FeatureCollection","features":[
{"type":"Feature","properties":{"peak_lat":35.48717906,"peak_lon":138.99943113,"feature_type":"delete_zone","area_complete":true,"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false},"geometry":{"type":"Polygon","coordinates":[[[138.99940968,35.48719653],[138.99940968,35.48702181],[138.99962425,35.48702181],[138.99962425,35.48719653],[138.99940968,35.48719653]],[[138.99949551,35.48712664],[138.99953842,35.48712664],[138.99953842,35.48709170],[138.99949551,35.48709170],[138.99949551,35.48712664]]]}},
{"type":"Feature","properties":{"peak_lat":35.48717906,"peak_lon":138.99943113,"feature_type":"activation_zone","area_complete":true,"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3},"geometry":{"type":"Polygon","coordinates":[[[138.99940968,35.48719653],[138.99940968,35.48702181],[138.99962425,35.48702181],[138.99962425,35.48719653],[138.99940968,35.48719653]],[[138.99949551,35.48712664],[138.99953842,35.48712664],[138.99953842,35.48709170],[138.99949551,35.48709170],[138.99949551,35.48712664]]]}},
{"type":"Feature","properties":{"peak_lat":35.48717906,"peak_lon":138.99943113,"feature_type":"peak","_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#d32f2f","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[138.99943113,35.48717906]}}
]}
)geo",
    // (b)
    R"geo({"type":"FeatureCollection","features":[
{"type":"Feature","properties":{"peak_lat":35.48717906,"peak_lon":138.99943113,"feature_type":"delete_zone","area_complete":true,"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false},"geometry":{"type":"MultiPolygon","coordinates":[[[[138.99940968,35.48719653],[138.99940968,35.48716159],[138.99945259,35.48716159],[138.99945259,35.48719653],[138.99940968,35.48719653]]],[[[138.99945259,35.48716159],[138.99945259,35.48712664],[138.99949551,35.48712664],[138.99949551,35.48716159],[138.99945259,35.48716159]]]]}},
{"type":"Feature","properties":{"peak_lat":35.48717906,"peak_lon":138.99943113,"feature_type":"activation_zone","area_complete":true,"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3},"geometry":{"type":"MultiPolygon","coordinates":[[[[138.99940968,35.48719653],[138.99940968,35.48716159],[138.99945259,35.48716159],[138.99945259,35.48719653],[138.99940968,35.48719653]]],[[[138.99945259,35.48716159],[138.99945259,35.48712664],[138.99949551,35.48712664],[138.99949551,35.48716159],[138.99945259,35.48716159]]]]}},
{"type":"Feature","properties":{"peak_lat":35.48717906,"peak_lon":138.99943113,"feature_type":"peak","_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#d32f2f","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[138.99943113,35.48717906]}}
]}
)geo",
    // (c)
    R"geo({"type":"FeatureCollection","features":[
{"type":"Feature","properties":{"peak_lat":35.48714412,"peak_lon":138.99947405,"feature_type":"delete_zone","area_complete":true,"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false},"geometry":{"type":"Polygon","coordinates":[[[138.99945259,35.48716159],[138.99945259,35.48705676],[138.99953842,35.48705676],[138.99953842,35.48709170],[138.99958134,35.48709170],[138.99958134,35.48716159],[138.99945259,35.48716159]],[[138.99949551,35.48712664],[138.99953842,35.48712664],[138.99953842,35.48709170],[138.99949551,35.48709170],[138.99949551,35.48712664]]]}},
{"type":"Feature","properties":{"peak_lat":35.48714412,"peak_lon":138.99947405,"feature_type":"activation_zone","area_complete":true,"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3},"geometry":{"type":"Polygon","coordinates":[[[138.99945259,35.48716159],[138.99945259,35.48705676],[138.99953842,35.48705676],[138.99953842,35.48709170],[138.99958134,35.48709170],[138.99958134,35.48716159],[138.99945259,35.48716159]],[[138.99949551,35.48712664],[138.99953842,35.48712664],[138.99953842,35.48709170],[138.99949551,35.48709170],[138.99949551,35.48712664]]]}},
{"type":"Feature","properties":{"peak_lat":35.48714412,"peak_lon":138.99947405,"feature_type":"peak","_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#d32f2f","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[138.99947405,35.48714412]}}
]}
)geo",
    // (d)
    R"geo({"type":"FeatureCollection","features":[
{"type":"Feature","properties":{"peak_lat":35.48714412,"peak_lon":138.99947405,"feature_type":"delete_zone","area_complete":true,"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false},"geometry":{"type":"MultiPolygon","coordinates":[[[[138.99945259,35.48716159],[138.99945259,35.48709170],[138.99949551,35.48709170],[138.99949551,35.48712664],[138.99953842,35.48712664],[138.99953842,35.48716159],[138.99945259,35.48716159]]],[[[138.99953842,35.48712664],[138.99953842,35.48709170],[138.99949551,35.48709170],[138.99949551,35.48705676],[138.99958134,35.48705676],[138.99958134,35.48712664],[138.99953842,35.48712664]]]]}},
{"type":"Feature","properties":{"peak_lat":35.48714412,"peak_lon":138.99947405,"feature_type":"activation_zone","area_complete":true,"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3},"geometry":{"type":"MultiPolygon","coordinates":[[[[138.99945259,35.48716159],[138.99945259,35.48709170],[138.99949551,35.48709170],[138.99949551,35.48712664],[138.99953842,35.48712664],[138.99953842,35.48716159],[138.99945259,35.48716159]]],[[[138.99953842,35.48712664],[138.99953842,35.48709170],[138.99949551,35.48709170],[138.99949551,35.48705676],[138.99958134,35.48705676],[138.99958134,35.48712664],[138.99953842,35.48712664]]]]}},
{"type":"Feature","properties":{"peak_lat":35.48714412,"peak_lon":138.99947405,"feature_type":"peak","_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#d32f2f","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[138.99947405,35.48714412]}}
]}
)geo",
    // (e)
    R"geo({"type":"FeatureCollection","features":[
{"type":"Feature","properties":{"peak_lat":35.48724895,"peak_lon":138.99934530,"feature_type":"delete_zone","area_complete":true,"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false},"geometry":{"type":"MultiPolygon","coordinates":[[[[138.99932384,35.48726642],[138.99932384,35.48702181],[138.99962425,35.48702181],[138.99962425,35.48726642],[138.99932384,35.48726642]],[[138.99940968,35.48719653],[138.99953842,35.48719653],[138.99953842,35.48712664],[138.99949551,35.48712664],[138.99949551,35.48709170],[138.99940968,35.48709170],[138.99940968,35.48719653]]],[[[138.99945259,35.48716159],[138.99945259,35.48712664],[138.99949551,35.48712664],[138.99949551,35.48716159],[138.99945259,35.48716159]]]]}},
{"type":"Feature","properties":{"peak_lat":35.48724895,"peak_lon":138.99934530,"feature_type":"activation_zone","area_complete":true,"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3},"geometry":{"type":"MultiPolygon","coordinates":[[[[138.99932384,35.48726642],[138.99932384,35.48702181],[138.99962425,35.48702181],[138.99962425,35.48726642],[138.99932384,35.48726642]],[[138.99940968,35.48719653],[138.99953842,35.48719653],[138.99953842,35.48712664],[138.99949551,35.48712664],[138.99949551,35.48709170],[138.99940968,35.48709170],[138.99940968,35.48719653]]],[[[138.99945259,35.48716159],[138.99945259,35.48712664],[138.99949551,35.48712664],[138.99949551,35.48716159],[138.99945259,35.48716159]]]]}},
{"type":"Feature","properties":{"peak_lat":35.48724895,"peak_lon":138.99934530,"feature_type":"peak","_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,"_fillColor":"#d32f2f","_fillOpacity":1},"geometry":{"type":"Point","coordinates":[138.99934530,35.48724895]}}
]}
)geo",
};

}  // namespace

TEST(AnalyzeTerrainZone, Ut001) {  // trace: UT-analyze_terrain_zone-001
    const ElevationGrid grid = grid_001();
    Marks marks = new_marks();
    const ZoneFill got = call_001(grid, base_range(), marks);
    expect_001(got);
    EXPECT_EQ(marks, new_marks());
}

TEST(AnalyzeTerrainZone, Ut002) {  // trace: UT-analyze_terrain_zone-002
    const ElevationGrid grid =
        small_grid({{257, 50, 500.0f}, {258, 50, 500.0f}, {256, 50, 500.0f}, {255, 50, 500.0f}});
    Marks marks = new_marks();
    const ZoneFill got = fill_zone(peak_row(258, 50, 500.0f), ZoneKind::Activation, grid, base_range(),
                                   activation_drop_m, delete_drop_m, marks);
    expect_painted(got, {number(258, 50), number(257, 50)}, number(258, 50));
}

TEST(AnalyzeTerrainZone, Ut003) {  // trace: UT-analyze_terrain_zone-003
    struct Input {
        const char* mark;
        float peak;
        bool resolved;
        float col;
        std::vector<Pixel> neighbors;
        std::int64_t key;
        bool exclusive;
        Pixels painted;
    };
    const std::vector<Pixel> pixels_b = {{301, 100, 750.0f}, {299, 100, 749.99f}};
    const Pixels painted_b = {number(300, 100), number(301, 100)};
    const std::vector<Input> inputs = {
        {"(a)", 1000.0f, true, 800.0f, {{301, 100, 800.0f}, {299, 100, 800.01f}}, 80000, true,
         {number(300, 100), number(299, 100)}},
        {"(b)", 1000.0f, true, 700.0f, pixels_b, 75000, false, painted_b},
        {"(c)", 1000.0f, false, 0.0f, pixels_b, 75000, false, painted_b},
        {"(d)", 1000.0f, true, 750.0f, {{301, 100, 750.0f}, {299, 100, 750.01f}}, 75000, true,
         {number(300, 100), number(299, 100)}},
        {"(e)", 200.0f, true, 0.0f, {{301, 100, 0.01f}}, 0, true, {number(300, 100), number(301, 100)}},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        ElevationGrid grid = small_grid(input.neighbors);
        put(grid, 300, 100, input.peak);
        PeakCsvRow row = resolved_row(300, 100, input.peak, input.col);
        row.row.key_col_resolved = input.resolved;
        Marks marks = new_marks();
        const ZoneFill got = fill_zone(row, ZoneKind::Delete, grid, base_range(), activation_drop_m,
                                       delete_drop_m, marks);
        expect_threshold(got.threshold, input.key, input.exclusive);
        expect_painted(got, input.painted, number(300, 100));
    }
}

TEST(AnalyzeTerrainZone, Ut004) {  // trace: UT-analyze_terrain_zone-004
    const ElevationGrid grid = small_grid({{300, 100, 500.0f}, {301, 100, 500.0f}});
    Marks marks = new_marks();
    const ZoneFill got = fill_zone(resolved_row(300, 100, 500.0f, 500.0f), ZoneKind::Delete, grid, base_range(),
                                   activation_drop_m, delete_drop_m, marks);
    expect_threshold(got.threshold, 50000, true);
    expect_painted(got, {number(300, 100)}, number(300, 100));
}

TEST(AnalyzeTerrainZone, Ut005) {  // trace: UT-analyze_terrain_zone-005
    const ElevationGrid grid = grid_001();
    const GridRange range = base_range();
    Marks marks = new_marks();
    {
        SCOPED_TRACE("1 回目");
        expect_001(call_001(grid, range, marks));
    }
    {
        SCOPED_TRACE("2 回目");
        expect_001(call_001(grid, range, marks));
    }
    EXPECT_EQ(marks, new_marks());
}

TEST(AnalyzeTerrainZone, Ut006) {  // trace: UT-analyze_terrain_zone-006
    struct Input {
        const char* mark;
        std::function<void(PeakCsvRow&, ElevationGrid&, GridRange&, Marks&)> change;
    };
    const std::vector<Input> inputs = {
        {"(a)", [](PeakCsvRow&, ElevationGrid&, GridRange& range, Marks&) { range.z14 = true; }},
        {"(b)", [](PeakCsvRow&, ElevationGrid& grid, GridRange&, Marks&) { grid.width = 513; }},
        {"(c)", [](PeakCsvRow&, ElevationGrid& grid, GridRange&, Marks&) { grid.values.pop_back(); }},
        {"(d)", [](PeakCsvRow&, ElevationGrid&, GridRange&, Marks& marks) { marks.pop_back(); }},
        {"(e)",
         [](PeakCsvRow& row, ElevationGrid& grid, GridRange&, Marks&) {
             row.row.peak = GridXY{513, 100};
             put(grid, 513, 100, 1000.0f);
         }},
        {"(f)",
         [](PeakCsvRow& row, ElevationGrid& grid, GridRange&, Marks&) {
             put(grid, 300, 100, 0.0f);
             row.row.peak_elevation = 0.0f;
         }},
        {"(g)", [](PeakCsvRow& row, ElevationGrid&, GridRange&, Marks&) { row.row.peak_elevation = 999.0f; }},
        {"(h)",
         [](PeakCsvRow& row, ElevationGrid& grid, GridRange&, Marks&) {
             row.row.peak = GridXY{100, 100};
             put(grid, 100, 100, 1000.0f);
         }},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        PeakCsvRow row = peak_row(300, 100, 1000.0f);
        ElevationGrid grid = grid_001();
        GridRange range = base_range();
        Marks marks = new_marks();
        input.change(row, grid, range, marks);
        bool thrown = false;
        const Output got = capture_output([&] {
            thrown = throws_invalid_argument([&] {
                fill_zone(row, ZoneKind::Activation, grid, range, activation_drop_m, delete_drop_m, marks);
            });
        });
        EXPECT_TRUE(thrown);
        EXPECT_EQ(got.err, "");
    }
}

TEST(AnalyzeTerrainZone, Ut007) {  // trace: UT-analyze_terrain_zone-007
    const ElevationGrid grid = small_grid({{300, 100, 1000.0f}});
    EXPECT_TRUE(judge_area_complete({number(300, 100)}, {97500, false}, grid, base_range(), {"5234", "5235"}, {}));
}

TEST(AnalyzeTerrainZone, Ut008) {  // trace: UT-analyze_terrain_zone-008
    const ElevationGrid grid = small_grid({{512, 100, 1000.0f}});
    EXPECT_FALSE(judge_area_complete({number(512, 100)}, {97500, false}, grid, base_range(), {"5234", "5235"}, {}));
}

TEST(AnalyzeTerrainZone, Ut009) {  // trace: UT-analyze_terrain_zone-009
    struct Input {
        const char* mark;
        float value;
        ZoneThreshold threshold;
        Meshes japan;
        Meshes excluded;
        bool complete;
    };
    const Meshes japan = {"5234", "5235"};
    const std::vector<Input> inputs = {
        {"(a)", 600.0f, {50000, false}, japan, {}, false},
        {"(b)", 400.0f, {50000, false}, japan, {}, true},
        {"(c)", 0.0f, {50000, false}, japan, {}, true},
        {"(d)", -9999.0f, {50000, false}, japan, {}, true},
        {"(e)", 600.0f, {50000, false}, {"5235"}, {}, true},
        {"(f)", 600.0f, {50000, false}, japan, {"5234"}, true},
        {"(g)", 600.0f, {60000, true}, japan, {}, true},
        {"(h)", 600.01f, {60000, true}, japan, {}, false},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const ElevationGrid grid = small_grid(
            {{257, 100, 1000.0f}, {256, 99, input.value}, {256, 100, input.value}, {256, 101, input.value}});
        EXPECT_EQ(judge_area_complete({number(257, 100)}, input.threshold, grid, base_range(), input.japan,
                                      input.excluded),
                  input.complete);
    }
}

TEST(AnalyzeTerrainZone, Ut010) {  // trace: UT-analyze_terrain_zone-010
    struct Input {
        const char* mark;
        float middle;  // (256,100) の値
        Meshes japan;
        Meshes excluded;
        bool complete;
    };
    const Meshes japan = {"5234", "5235"};
    const std::vector<Input> inputs = {
        {"(a)", -9999.0f, japan, {}, false},
        {"(b)", -9999.0f, {"5235"}, {}, true},
        {"(c)", -9999.0f, japan, {"5234"}, true},
        {"(d)", 400.0f, japan, {}, false},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const ElevationGrid grid = small_grid(
            {{257, 100, 1000.0f}, {256, 99, -9999.0f}, {256, 100, input.middle}, {256, 101, -9999.0f}});
        EXPECT_EQ(judge_area_complete({number(257, 100)}, {50000, false}, grid, wide_range(), input.japan,
                                      input.excluded),
                  input.complete);
    }
}

TEST(AnalyzeTerrainZone, Ut011) {  // trace: UT-analyze_terrain_zone-011
    struct Input {
        const char* mark;
        std::function<void(Pixels&, ElevationGrid&, GridRange&)> change;
    };
    const std::vector<Input> inputs = {
        {"(a)", [](Pixels&, ElevationGrid&, GridRange& range) { range.z14 = true; }},
        {"(b)", [](Pixels&, ElevationGrid& grid, GridRange&) { grid.height = 257; }},
        {"(c)", [](Pixels& pixels, ElevationGrid&, GridRange&) { pixels.clear(); }},
        {"(d)",
         [](Pixels& pixels, ElevationGrid&, GridRange&) {
             pixels = {static_cast<std::int64_t>(width) * height};
         }},
        {"(e)", [](Pixels& pixels, ElevationGrid&, GridRange&) { pixels = {number(100, 100)}; }},
        {"(f)",
         [](Pixels& pixels, ElevationGrid&, GridRange&) { pixels = {number(300, 100), number(513, 100)}; }},
        {"(g)", [](Pixels&, ElevationGrid& grid, GridRange&) { grid.values.pop_back(); }},
        {"(h)", [](Pixels& pixels, ElevationGrid&, GridRange&) { pixels = {number(300, 100), -1}; }},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        Pixels pixels = {number(300, 100)};
        ElevationGrid grid = small_grid({{300, 100, 1000.0f}});
        GridRange range = base_range();
        input.change(pixels, grid, range);
        EXPECT_TRUE(throws_invalid_argument(
            [&] { judge_area_complete(pixels, {97500, false}, grid, range, {"5234", "5235"}, {}); }));
    }
}

TEST(AnalyzeTerrainZone, Ut012) {  // trace: UT-analyze_terrain_zone-012
    // 2.4 の tile_to_latlon
    {
        SCOPED_TRACE("(a)");
        EXPECT_EQ(text_shape(outline_of({{300, 100}})),
                  expected_shape({{{{300, 100}, {300, 101}, {301, 101}, {301, 100}, {300, 100}}}}));
    }
    {
        SCOPED_TRACE("(b)");
        const std::vector<ZonePolygon> got = outline_of({{300, 100}, {301, 100}, {302, 100}, {300, 101}});
        ASSERT_FALSE(got.empty());
        EXPECT_EQ(text_ring(got.front().outer),
                  corner_ring(
                      {{300, 100}, {300, 102}, {301, 102}, {301, 101}, {303, 101}, {303, 100}, {300, 100}}));
    }
}

TEST(AnalyzeTerrainZone, Ut013) {  // trace: UT-analyze_terrain_zone-013
    // 2.4 の tile_to_latlon
    const std::vector<ZonePolygon> got = outline_of(
        {{300, 100}, {301, 100}, {302, 100}, {300, 101}, {302, 101}, {300, 102}, {301, 102}, {302, 102}});
    EXPECT_EQ(text_shape(got), expected_shape({{{{300, 100}, {300, 103}, {303, 103}, {303, 100}, {300, 100}},
                                                {{301, 101}, {302, 101}, {302, 102}, {301, 102}, {301, 101}}}}));
}

TEST(AnalyzeTerrainZone, Ut014) {  // trace: UT-analyze_terrain_zone-014
    // 2.4 の tile_to_latlon
    EXPECT_EQ(text_shape(outline_of({{300, 100}, {301, 101}})),
              expected_shape({{{{300, 100}, {300, 101}, {301, 101}, {301, 100}, {300, 100}}},
                              {{{301, 101}, {301, 102}, {302, 102}, {302, 101}, {301, 101}}}}));
}

TEST(AnalyzeTerrainZone, Ut015) {  // trace: UT-analyze_terrain_zone-015
    // 2.4 の tile_to_latlon
    {
        SCOPED_TRACE("(a)");
        const std::vector<ZonePolygon> got = outline_of(
            {{300, 100}, {301, 100}, {302, 100}, {300, 101}, {302, 101}, {300, 102}, {301, 102}});
        EXPECT_EQ(text_shape(got),
                  expected_shape(
                      {{{{300, 100}, {300, 103}, {302, 103}, {302, 102}, {303, 102}, {303, 100}, {300, 100}},
                        {{301, 101}, {302, 101}, {302, 102}, {301, 102}, {301, 101}}}}));
    }
    {
        SCOPED_TRACE("(b)");
        const std::vector<ZonePolygon> got = outline_of({{257, 86}});
        ASSERT_FALSE(got.empty());
        const Ring outer = text_ring(got.front().outer);
        ASSERT_GE(outer.size(), 3u);
        EXPECT_EQ(outer[0], Ring::value_type("35.00001534", "135.00000000"));
        EXPECT_EQ(outer[2], Ring::value_type("34.99998019", "135.00004292"));
    }
}

TEST(AnalyzeTerrainZone, Ut016) {  // trace: UT-analyze_terrain_zone-016
    // 2.4 の tile_to_latlon
    Cells pixels;
    for (const auto& [first, last] : {std::pair(0, 6), std::pair(2, 4)}) {  // 枠と島
        for (int dy = first; dy <= last; ++dy) {
            for (int dx = first; dx <= last; ++dx) {
                if (dx == first || dx == last || dy == first || dy == last) {
                    pixels.emplace_back(300 + dx, 100 + dy);
                }
            }
        }
    }
    ASSERT_EQ(pixels.size(), 24u + 8u);
    EXPECT_EQ(text_shape(outline_of(pixels)),
              expected_shape({{{{300, 100}, {300, 107}, {307, 107}, {307, 100}, {300, 100}},
                               {{301, 101}, {306, 101}, {306, 106}, {301, 106}, {301, 101}}},
                              {{{302, 102}, {302, 105}, {305, 105}, {305, 102}, {302, 102}},
                               {{303, 103}, {304, 103}, {304, 104}, {303, 104}, {303, 103}}}}));
}

TEST(AnalyzeTerrainZone, Ut017) {  // trace: UT-analyze_terrain_zone-017
    // 2.4 の tile_to_latlon
    {
        SCOPED_TRACE("(a)");
        const std::vector<Polygon> got = text_shape(outline_of({{310, 100}, {305, 100}, {300, 101}}));
        ASSERT_EQ(got.size(), 3u);
        const Ring starts = corner_ring({{305, 100}, {310, 100}, {300, 101}});
        for (std::size_t i = 0; i < got.size(); ++i) {
            ASSERT_FALSE(got[i].front().empty());
            EXPECT_EQ(got[i].front().front(), starts[i]);
        }
    }
    {
        SCOPED_TRACE("(b)");
        Cells pixels;
        for (int py = 100; py <= 103; ++py) {
            for (int px = 300; px <= 304; ++px) {
                if (!(px == 303 && py == 101) && !(px == 301 && py == 102)) {
                    pixels.emplace_back(px, py);
                }
            }
        }
        ASSERT_EQ(pixels.size(), 18u);
        EXPECT_EQ(text_shape(outline_of(pixels)),
                  expected_shape({{{{300, 100}, {300, 104}, {305, 104}, {305, 100}, {300, 100}},
                                   {{303, 101}, {304, 101}, {304, 102}, {303, 102}, {303, 101}},
                                   {{301, 102}, {302, 102}, {302, 103}, {301, 103}, {301, 102}}}}));
    }
}

TEST(AnalyzeTerrainZone, Ut018) {  // trace: UT-analyze_terrain_zone-018
    std::mt19937 random(20261030);
    std::uniform_int_distribution<int> side(4, 14);
    std::uniform_real_distribution<double> density(0.35, 0.75);
    int cases = 0;
    while (cases < 500 && !HasFailure()) {
        const int n = side(random);
        std::bernoulli_distribution is_land(density(random));
        std::set<std::pair<int, int>> land;
        for (int py = 101; py < 100 + n - 1; ++py) {
            for (int px = 301; px < 300 + n - 1; ++px) {
                if (is_land(random)) {
                    land.emplace(px, py);
                }
            }
        }
        if (land.empty()) {
            continue;
        }
        SCOPED_TRACE("件 " + std::to_string(cases));
        ++cases;

        // 1 画素を選んで 8 近傍でつながる陸地を集める
        std::uniform_int_distribution<int> pick(0, static_cast<int>(land.size()) - 1);
        Cells collected{*std::next(land.begin(), pick(random))};
        std::set<std::pair<int, int>> painted{collected.front()};
        for (std::size_t i = 0; i < collected.size(); ++i) {
            const auto [px, py] = collected[i];
            for (int dy = -1; dy <= 1; ++dy) {
                for (int dx = -1; dx <= 1; ++dx) {
                    const std::pair<int, int> q(px + dx, py + dy);
                    if (land.count(q) != 0 && painted.insert(q).second) {
                        collected.push_back(q);
                    }
                }
            }
        }

        std::vector<std::vector<Walk>> polygons;  // 先頭が外周、続きが穴
        long long total = 0;
        for (const ZonePolygon& polygon : outline_of(collected)) {
            std::vector<std::vector<ZoneVertex>> rings{polygon.outer};
            rings.insert(rings.end(), polygon.holes.begin(), polygon.holes.end());
            std::vector<Walk> walks;
            for (const std::vector<ZoneVertex>& ring : rings) {
                // (1) 最初と最後が同じで、それ以外に同じ頂点が無い
                const Ring text = text_ring(ring);
                ASSERT_GE(text.size(), 2u);
                EXPECT_EQ(text.front(), text.back());
                const std::set<Ring::value_type> distinct(text.begin(), std::prev(text.end()));
                EXPECT_EQ(distinct.size(), text.size() - 1);
                // (2) 外周の A が正、穴が負
                const Walk walk = corners_of(ring);
                const long long a = area_of(walk);
                if (walks.empty()) {
                    EXPECT_GT(a, 0);
                } else {
                    EXPECT_LT(a, 0);
                }
                total += a;
                walks.push_back(walk);
            }
            polygons.push_back(walks);
        }
        // (3) A の和が画素の数の 2 倍
        EXPECT_EQ(total, 2 * static_cast<long long>(collected.size()));
        // (4) 窓のすべての画素の中心の内外
        for (int py = 100; py < 100 + n; ++py) {
            for (int px = 300; px < 300 + n; ++px) {
                const bool inside = std::any_of(polygons.begin(), polygons.end(), [&](const auto& walks) {
                    return encloses(walks.front(), px, py) &&
                           std::none_of(std::next(walks.begin()), walks.end(),
                                        [&](const Walk& hole) { return encloses(hole, px, py); });
                });
                EXPECT_EQ(inside, painted.count({px, py}) != 0) << "(" << px << "," << py << ")";
            }
        }
    }
}

TEST(AnalyzeTerrainZone, Ut019) {  // trace: UT-analyze_terrain_zone-019
    struct Input {
        const char* mark;
        std::function<void(Pixels&, GridRange&)> change;
    };
    const std::vector<Input> inputs = {
        {"(a)", [](Pixels&, GridRange& range) { range.z14 = true; }},
        {"(b)", [](Pixels& pixels, GridRange&) { pixels.clear(); }},
        {"(c)", [](Pixels& pixels, GridRange&) { pixels = {static_cast<std::int64_t>(width) * height}; }},
        {"(d)", [](Pixels& pixels, GridRange&) { pixels = {-1}; }},
        {"(e)", [](Pixels& pixels, GridRange&) { pixels = {number(300, 100), number(300, 100)}; }},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        Pixels pixels = {number(300, 100)};
        GridRange range = base_range();
        input.change(pixels, range);
        EXPECT_TRUE(throws_invalid_argument([&] { trace_outline(pixels, range); }));
    }
}

TEST(AnalyzeTerrainZone, Ut020) {  // trace: UT-analyze_terrain_zone-020
    const CsvDir dir;
    const Written got = write_captured(input_020(), dir.csv_dir);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("3-5235.geojson")), expected_020);
    EXPECT_FALSE(fs::exists(dir.sub("3-5235.geojson.tmp")));
    EXPECT_EQ(got.err, "");
}

TEST(AnalyzeTerrainZone, Ut021) {  // trace: UT-analyze_terrain_zone-021
    const CsvDir dir;
    const Written got = write_captured(ZoneInput{}, dir.csv_dir);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("3-5235.geojson")), "{\"type\":\"FeatureCollection\",\"features\":[\n]}\n");
}

TEST(AnalyzeTerrainZone, Ut022) {  // trace: UT-analyze_terrain_zone-022
    const CsvDir dir;
    write_file(dir.sub("3-5235.geojson"), "old");
    write_file(dir.sub("3-5235.geojson.tmp"), std::string(1000, 'x'));
    const Written got = write_captured(input_020(), dir.csv_dir);
    EXPECT_EQ(got.exits, 0);
    EXPECT_EQ(got.invalid, 0);
    EXPECT_EQ(read_bytes(dir.sub("3-5235.geojson")), expected_020);
    EXPECT_FALSE(fs::exists(dir.sub("3-5235.geojson.tmp")));
}

TEST(AnalyzeTerrainZone, Ut023) {  // trace: UT-analyze_terrain_zone-023
    const TempDir tmp;
    const std::string csv_dir = tmp.sub("missing");
    const Written got = write_captured(ZoneInput{}, csv_dir);
    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 1);
    EXPECT_EQ(got.err, zw1(csv_dir, "No such file or directory"));
}

TEST(AnalyzeTerrainZone, Ut024) {  // trace: UT-analyze_terrain_zone-024
    const CsvDir dir;
    fs::create_directory(dir.sub("3-5235.geojson"));
    const Written got = write_captured(input_020(), dir.csv_dir);
    EXPECT_EQ(got.exits, 1);
    EXPECT_EQ(got.code, 1);
    EXPECT_EQ(got.err, zw1(dir.csv_dir, "Is a directory"));
    EXPECT_FALSE(fs::exists(dir.sub("3-5235.geojson.tmp")));
    EXPECT_TRUE(fs::is_directory(dir.sub("3-5235.geojson")));
}

TEST(AnalyzeTerrainZone, Ut025) {  // trace: UT-analyze_terrain_zone-025
    for (const auto& [mark, limit] : {std::pair("(a)", rlim_t{0}), std::pair("(b)", rlim_t{5})}) {
        SCOPED_TRACE(mark);
        const CsvDir dir;
        write_file(dir.sub("3-5235.geojson"), "old");
        const ChildResult got = write_in_child(limit, input_020(), dir.csv_dir);
        ASSERT_EQ(got.failure, "");
        ASSERT_TRUE(WIFEXITED(got.status));
        EXPECT_EQ(WEXITSTATUS(got.status), 1);
        EXPECT_EQ(got.err, zw1(dir.csv_dir, "File too large"));
        EXPECT_EQ(read_bytes(dir.sub("3-5235.geojson")), "old");
        EXPECT_FALSE(fs::exists(dir.sub("3-5235.geojson.tmp")));
    }
}

TEST(AnalyzeTerrainZone, Ut026) {  // trace: UT-analyze_terrain_zone-026
    struct Input {
        const char* mark;
        std::function<void(ZoneInput&, std::string&)> change;
        bool no_file;  // csv_dir の下にファイルができないことを見る
    };
    const std::vector<Input> inputs = {
        {"(a)", [](ZoneInput&, std::string& dir) { dir.clear(); }, false},
        {"(b)", [](ZoneInput&, std::string& dir) { dir += "/"; }, false},
        {"(c)", [](ZoneInput& in, std::string&) { in.analysis_id = "4-5439-NW"; }, true},
        {"(d)", [](ZoneInput& in, std::string&) { in.analysis_id = "3-523"; }, true},
        {"(e)", [](ZoneInput& in, std::string&) { in.zones.pop_back(); }, true},
        {"(f)", [](ZoneInput& in, std::string&) { in.rows[0].lat_text.clear(); }, true},
        {"(g)",
         [](ZoneInput& in, std::string&) { in.rows[0].row.col_lon = std::numeric_limits<double>::quiet_NaN(); },
         true},
        {"(h)", [](ZoneInput& in, std::string&) { in.zones[1].activation_zone.clear(); }, true},
        {"(i)",
         [](ZoneInput& in, std::string&) {
             in.zones[0].delete_zone[0].outer = {{"35.1", "135.1"}, {"35.0", "135.1"}, {"35.1", "135.1"}};
         },
         true},
        {"(j)", [](ZoneInput& in, std::string&) { in.zones[0].delete_zone[0].outer.back().lat_text = "35.2"; },
         true},
        {"(k)", [](ZoneInput& in, std::string&) { in.rows[0].row.col_lat = 180.5; }, true},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const CsvDir dir;
        ZoneInput in = input_020();
        std::string csv_dir = dir.csv_dir;
        input.change(in, csv_dir);
        const Written got = write_captured(in, csv_dir);
        EXPECT_EQ(got.invalid, 1);
        EXPECT_EQ(got.err, "");
        if (input.no_file) {
            EXPECT_TRUE(fs::is_empty(dir.csv_dir));
        }
    }
}

TEST(AnalyzeTerrainZone, Ut027) {  // trace: UT-analyze_terrain_zone-027
    const ElevationGrid grid = grid_001();
    const ElevationGrid grid_007 = small_grid({{300, 100, 1000.0f}});
    const CsvDir dir;
    struct Input {
        const char* mark;
        std::function<void()> call;
    };
    const std::vector<Input> inputs = {
        {"(a)",
         [&] {
             Marks marks = new_marks();
             call_001(grid, base_range(), marks);
         }},
        {"(b)",
         [&] {
             judge_area_complete({number(300, 100)}, {97500, false}, grid_007, base_range(), {"5234", "5235"}, {});
         }},
        {"(c)", [] { outline_of({{300, 100}}); }},
        {"(d)", [&] { write_input(input_020(), dir.csv_dir); }},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const ChildResult got = run_logged_child([&input] {
            kill(getpid(), SIGTERM);
            input.call();
        });
        ASSERT_EQ(got.failure, "");
        EXPECT_EQ(exit_marks(got.out), std::vector<std::string>{"EXITREQUEST_CODE 143"});
        ASSERT_TRUE(WIFEXITED(got.status));
        EXPECT_EQ(WEXITSTATUS(got.status), 143);
    }
    EXPECT_FALSE(fs::exists(dir.sub("3-5235.geojson")));
    EXPECT_FALSE(fs::exists(dir.sub("3-5235.geojson.tmp")));
}

TEST(AnalyzeTerrainZone, Ut028) {  // trace: UT-analyze_terrain_zone-028
    Scene scene{tile_one_range(), grid_of(tile_size, tile_size, {})};
    scene.activation_drop = 30;
    scene.delete_drop = 200;
    paint(scene.grid, rect(96, 104, 96, 104), 900.0f);
    for (const Pixel& p : std::vector<Pixel>{{100, 100, 1000.0f},
                                             {101, 100, 970.0f},
                                             {102, 100, 969.99f},
                                             {101, 101, 972.0f},
                                             {99, 99, 990.0f},
                                             {98, 98, 980.0f},
                                             {102, 102, 600.0f}}) {
        put(scene.grid, p.px, p.py, p.value);
    }
    paint(scene.grid, rect(105, 105, 96, 104), 850.0f);
    put(scene.grid, 106, 100, 850.01f);
    put(scene.grid, 95, 100, 850.01f);
    paint(scene.grid, rect(96, 104, 105, 105), 800.0f);
    put(scene.grid, 100, 106, 799.99f);
    put(scene.grid, 100, 95, 799.99f);

    const CellSet activation = {{100, 100}, {101, 100}, {101, 101}, {99, 99}, {98, 98}};
    const CellSet delete_a = join(drop(rect(96, 104, 96, 104), {{102, 102}}), {{95, 100}});
    const CellSet delete_d = join(join(delete_a, rect(105, 105, 96, 104)), {{106, 100}});
    const CellSet delete_b = join(delete_d, rect(96, 104, 105, 105));
    ASSERT_EQ(delete_a.size(), 81u);
    ASSERT_EQ(delete_b.size(), 100u);
    ASSERT_EQ(delete_d.size(), 91u);

    struct Input {
        const char* mark;
        bool resolved;
        float col;
        CellSet delete_cells;
    };
    const std::vector<Input> inputs = {{"(a)", true, 850.0f, delete_a},
                                       {"(b)", true, 700.0f, delete_b},
                                       {"(c)", false, 0.0f, delete_b},
                                       {"(d)", true, 800.0f, delete_d}};
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        PeakCsvRow row = resolved_row(100, 100, 1000.0f, input.col);
        row.row.key_col_resolved = input.resolved;
        zone_through(row, ZoneKind::Activation, scene, activation, true);
        zone_through(row, ZoneKind::Delete, scene, input.delete_cells, true);
    }
}

TEST(AnalyzeTerrainZone, Ut029) {  // trace: UT-analyze_terrain_zone-029
    {
        SCOPED_TRACE("(a)");
        Scene scene{tile_one_range(), grid_of(tile_size, tile_size, {})};
        paint(scene.grid, rect(10, 14, 10, 14), 150.0f);
        paint(scene.grid, rect(11, 13, 11, 13), 180.0f);
        put(scene.grid, 12, 12, 200.0f);
        const ThroughRows rows = rows_through(scene);
        expect_rows(rows, {sea_row(12, 12, 200.0f)}, 1);
        ASSERT_EQ(rows.after.size(), 1u);
        zone_through(rows.after[0], ZoneKind::Delete, scene, rect(10, 14, 10, 14), true);
        zone_through(rows.after[0], ZoneKind::Activation, scene, rect(11, 13, 11, 13), true);
    }
    {
        SCOPED_TRACE("(b)");
        Scene scene{tile_one_range(), grid_of(tile_size, tile_size, {})};
        paint(scene.grid, rect(11, 13, 1, 3), 180.0f);
        put(scene.grid, 12, 2, 200.0f);
        const ThroughRows rows = rows_through(scene);
        expect_rows(rows, {open_row(12, 2, 200.0f)}, 1);
        ASSERT_EQ(rows.after.size(), 1u);
        const Zone zone = zone_through(rows.after[0], ZoneKind::Delete, scene, rect(11, 13, 1, 3), false);
        expect_threshold(zone.threshold, -5000, false);
        zone_through(rows.after[0], ZoneKind::Activation, scene, rect(11, 13, 1, 3), false);
    }
}

TEST(AnalyzeTerrainZone, Ut030) {  // trace: UT-analyze_terrain_zone-030
    Scene scene{tile_one_range(), grid_of(tile_size, tile_size, {})};
    paint(scene.grid, rect(9, 19, 10, 12), 300.0f);
    paint(scene.grid, rect(9, 12, 10, 12), 400.0f);
    put(scene.grid, 10, 11, 500.0f);
    put(scene.grid, 13, 11, 350.0f);
    paint(scene.grid, rect(14, 19, 10, 12), 600.0f);
    paint(scene.grid, rect(15, 17, 10, 12), 700.0f);
    put(scene.grid, 16, 11, 800.0f);

    WantRow p = want_row(10, 11, 500.0f, 350.0f, 150.0f, true, 11);
    p.has_coord = true;
    p.x = 7433228.5;
    p.y = 3308810.5;
    p.lat = 35.48714411648639;
    p.lon = 138.99955987930298;
    const ThroughRows rows = rows_through(scene);
    expect_rows(rows, {sea_row(16, 11, 800.0f), p}, 2);
    ASSERT_EQ(rows.after.size(), 2u);
    {
        SCOPED_TRACE("H");
        zone_through(rows.after[0], ZoneKind::Delete, scene, rect(14, 19, 10, 12), true);
        zone_through(rows.after[0], ZoneKind::Activation, scene, {{16, 11}}, true);
    }
    {
        SCOPED_TRACE("P");
        zone_through(rows.after[1], ZoneKind::Delete, scene, rect(9, 12, 10, 12), true);
        zone_through(rows.after[1], ZoneKind::Activation, scene, {{10, 11}}, true);
    }
}

TEST(AnalyzeTerrainZone, Ut031) {  // trace: UT-analyze_terrain_zone-031
    struct Input {
        const char* mark;
        std::pair<int, int> peak;
        CellSet shape;
        std::size_t shape_size;
    };
    const std::vector<Input> inputs = {
        {"(a)", {10, 10}, drop(rect(10, 14, 10, 14), {{12, 12}}), 24},
        {"(b)", {10, 10}, {{10, 10}, {11, 11}}, 2},
        {"(c)", {11, 11}, drop(rect(11, 13, 11, 13), {{12, 12}, {13, 13}}), 7},
        {"(d)", {11, 11}, {{11, 11}, {12, 11}, {11, 12}, {13, 12}, {13, 13}, {12, 13}}, 6},
        {"(e)",
         {8, 8},
         drop(rect(8, 14, 8, 14), {{10, 10}, {11, 10}, {12, 10}, {10, 11}, {12, 11}, {10, 12}, {11, 12}}),
         42},
    };
    for (std::size_t i = 0; i < inputs.size(); ++i) {
        const Input& input = inputs[i];
        SCOPED_TRACE(input.mark);
        ASSERT_EQ(input.shape.size(), input.shape_size);
        Scene scene{tile_one_range(), grid_of(tile_size, tile_size, {})};
        paint(scene.grid, input.shape, 1000.0f);
        const auto [px, py] = input.peak;
        put(scene.grid, px, py, 1010.0f);

        std::vector<WantRow> want = {sea_row(px, py, 1010.0f)};
        if (i == 4) {
            WantRow island = want_row(11, 11, 1000.0f, 1000.0f, 0.0f, true, 12);
            island.has_coord = true;
            island.x = 7433227.5;
            island.y = 3308811.5;
            island.lat = 35.48710917284022;
            island.lon = 138.99951696395874;
            want.push_back(island);
        }
        const ThroughRows rows = rows_through(scene);
        expect_rows(rows, want, 1);
        ASSERT_EQ(rows.after.size(), 1u);
        const Zone activation = zone_through(rows.after[0], ZoneKind::Activation, scene, input.shape, true);
        const Zone deletion = zone_through(rows.after[0], ZoneKind::Delete, scene, input.shape, true);

        const CsvDir dir;
        write_zone_geojson(rows.after,
                           {{deletion.polygons, deletion.complete, activation.polygons, activation.complete}},
                           "3-5338", dir.csv_dir);
        EXPECT_EQ(read_bytes(dir.sub("3-5338.geojson")), expected_031[i]);
    }
}

TEST(AnalyzeTerrainZone, Ut032) {  // trace: UT-analyze_terrain_zone-032
    const Meshes japan = {"5134", "5234", "5235"};
    GridRange narrow = base_range();  // (a) の範囲
    narrow.box.x_min = 28672;
    GridRange south = base_range();  // (b)・(j)・(k) の範囲
    south.meshes = {"5134", "5235"};
    south.box.bbox = MeshBounds{34.0, 134.0, 35.333333333333336, 136.0};
    const auto west = [](float value) {  // (254〜256, 99〜101) の値
        ElevationGrid grid = small_grid({{257, 100, 1000.0f}});
        paint(grid, rect(254, 256, 99, 101), value);
        return grid;
    };
    const auto column = [](float peak, float value) {  // (256,99)〜(256,101) の値
        ElevationGrid grid = small_grid({{257, 100, peak}});
        paint(grid, rect(256, 256, 99, 101), value);
        return grid;
    };

    struct Input {
        const char* mark;
        Scene scene;
        std::pair<int, int> peak;
        float elevation;
        bool activation;
        bool deletion;
    };
    const std::vector<Input> inputs = {
        {"(a)", {narrow, grid_of(tile_size, tile_size, {{1, 100, 1000.0f}}), japan}, {1, 100}, 1000.0f, false,
         false},
        {"(b)", {south, column(1000.0f, -9999.0f), japan}, {257, 100}, 1000.0f, false, false},
        {"(c)", {base_range(), west(980.0f), japan}, {257, 100}, 1000.0f, false, false},
        {"(d)", {base_range(), west(600.0f), japan}, {257, 100}, 1000.0f, true, true},
        {"(e)", {base_range(), west(980.0f), {"5235"}}, {257, 100}, 1000.0f, true, true},
        {"(f)", {base_range(), west(980.0f), japan, {"5234"}}, {257, 100}, 1000.0f, true, true},
        {"(g)", {base_range(), west(750.0f), japan}, {257, 100}, 1000.0f, true, false},
        {"(h)", {base_range(), small_grid({{257, 100, 200.0f}}), japan}, {257, 100}, 200.0f, true, true},
        {"(i)", {base_range(), column(200.0f, 0.01f), japan}, {257, 100}, 200.0f, true, false},
        {"(j)", {south, west(400.0f), japan}, {257, 100}, 1000.0f, false, false},
        {"(k)", {south, west(980.0f), japan}, {257, 100}, 1000.0f, false, false},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const PeakCsvRow row = peak_row(input.peak.first, input.peak.second, input.elevation);
        zone_through(row, ZoneKind::Activation, input.scene, {input.peak}, input.activation);
        zone_through(row, ZoneKind::Delete, input.scene, {input.peak}, input.deletion);
    }
}

TEST(AnalyzeTerrainZone, Ut033) {  // trace: UT-analyze_terrain_zone-033
    const Meshes japan = {"5234", "5235", "5334", "5335"};
    const CellSet north = rect(257, 263, 50, 56);
    const CellSet west = rect(250, 256, 57, 63);
    const CellSet north_west = rect(250, 256, 50, 56);
    const CellSet block = rect(257, 259, 57, 59);
    const auto grid_with = [&block](const std::vector<CellSet>& added) {
        ElevationGrid grid = small_grid({});
        paint(grid, block, 980.0f);
        put(grid, 257, 57, 1000.0f);
        for (const CellSet& cells : added) {
            paint(grid, cells, 980.0f);
        }
        return grid;
    };
    const auto one_mesh = [](const char* mesh) {
        GridRange range = corner_range();
        range.meshes = {mesh};
        range.box.bbox = mesh_to_latlon(mesh);
        return range;
    };
    GridRange two_meshes = corner_range();  // (k) の範囲
    two_meshes.meshes = {"5235", "5335"};
    two_meshes.box.bbox = MeshBounds{34.666666666666664, 135.0, 36.0, 136.0};

    struct Input {
        const char* mark;
        Scene scene;
        std::pair<int, int> peak;
        CellSet painted;
        bool complete;
    };
    std::vector<Input> inputs = {
        {"(a)", {corner_range(), grid_with({north}), japan}, {257, 57}, block, false},
        {"(b)", {corner_range(), grid_with({west}), japan}, {257, 57}, block, false},
        {"(c)", {corner_range(), grid_with({north_west}), japan}, {257, 57}, block, false},
        {"(d)", {corner_range(), grid_with({}), japan}, {257, 57}, block, true},
        {"(e)", {corner_range(), grid_with({north, west, north_west}), {"5235"}}, {257, 57}, block, true},
        {"(f)", {corner_range(), grid_with({north}), japan, {"5335"}}, {257, 57}, block, true},
        {"(g)", {corner_range(), grid_with({west}), japan, {"5335"}}, {257, 57}, block, false},
        {"(h)", {corner_range(), grid_with({north_west}), japan, {"5334"}}, {257, 57}, block, true},
        {"(i)", {corner_range(), grid_with({west}), japan, {"5234"}}, {257, 57}, block, true},
        {"(j)", {corner_range(), grid_with({north}), japan, {"5234", "5334"}}, {257, 57}, block, false},
        {"(k)", {two_meshes, grid_with({north}), japan}, {257, 57}, join(block, north), true},
    };
    ASSERT_EQ(inputs.back().painted.size(), 58u);

    // (l)〜(u): 1 つのメッシュと、ピークと、ほかの 1 画素（(t)・(u) は無し）
    struct Single {
        const char* mark;
        const char* mesh;
        std::pair<int, int> peak;
        std::vector<Pixel> other;
    };
    const std::vector<Single> singles = {
        {"(l)", "5235", {300, 57}, {{300, 56, 980.0f}}},  {"(m)", "5235", {257, 100}, {{256, 100, 980.0f}}},
        {"(n)", "5335", {300, 56}, {{300, 57, 980.0f}}},  {"(o)", "5234", {256, 100}, {{257, 100, 980.0f}}},
        {"(p)", "5235", {257, 57}, {{256, 56, 980.0f}}},  {"(q)", "5234", {256, 57}, {{257, 56, 980.0f}}},
        {"(r)", "5335", {257, 56}, {{256, 57, 980.0f}}},  {"(s)", "5334", {256, 56}, {{257, 57, 980.0f}}},
        {"(t)", "5235", {300, 256}, {}},                  {"(u)", "5235", {512, 100}, {}},
    };
    for (const Single& single : singles) {
        ElevationGrid grid = small_grid(single.other);
        put(grid, single.peak.first, single.peak.second, 1000.0f);
        inputs.push_back({single.mark, {one_mesh(single.mesh), grid, japan}, single.peak, {single.peak}, false});
    }

    for (const Input& input : inputs) {
        SCOPED_TRACE(input.mark);
        const PeakCsvRow row = peak_row(input.peak.first, input.peak.second, 1000.0f);
        zone_through(row, ZoneKind::Activation, input.scene, input.painted, input.complete);
        zone_through(row, ZoneKind::Delete, input.scene, input.painted, input.complete);
    }
}

TEST(AnalyzeTerrainZone, Ut034) {  // trace: UT-analyze_terrain_zone-034
    Scene scene{corner_range(), small_grid({{257, 57, 1000.0f}, {256, 56, 980.0f}}),
                {"5234", "5235", "5334", "5335"}};
    scene.range.meshes = {"5234", "5235", "5335"};
    scene.range.box.bbox = MeshBounds{34.666666666666664, 134.0, 36.0, 136.0};
    const PeakCsvRow row = peak_row(257, 57, 1000.0f);
    zone_through(row, ZoneKind::Activation, scene, {{257, 57}}, false);
    zone_through(row, ZoneKind::Delete, scene, {{257, 57}}, false);
}
