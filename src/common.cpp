// trace: LLD-analyze_terrain_common
#include "common.hpp"

#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstddef>
#include <cstring>
#include <limits>
#include <stdexcept>
#include <system_error>
#include <utility>

namespace {

struct State {
    bool started = false;
    int log_fd = -1;
    std::string log_path;
    std::string program;
    StartTime start;
    bool broken = false;  // ログファイルに書けなくなった
    bool has_exit_code = false;
    int exit_code = 0;
    bool signal_thrown = false;  // check_signal が一度投げた
    bool finished = false;       // _finish_log が始まった
};

State _state;

enum class KeyKind { none, path, integer };

// 値を判定しないキーは、節とキーの名前だけを持つ
struct ConfigKey {
    const char* section;
    const char* key;
    KeyKind kind = KeyKind::none;
    long long fallback = 0;  // 整数のキーのデフォルト
    long long minimum = 0;
    long long maximum = 0;
    const char* range = "";
};

constexpr long long _no_maximum = std::numeric_limits<long long>::max();

// 行と順は LLD 2.1.2 の _CONFIG_KEYS の表と同じ
constexpr std::array<ConfigKey, 12> _config_keys{{
    {"paths", "data_dir", KeyKind::path, 0, 0, 0, "絶対パス"},
    {"paths", "log_dir", KeyKind::path, 0, 0, 0, "絶対パス"},
    {"fetch", "max_parallel"},
    {"fetch", "interval_ms"},
    {"fetch", "user_agent_email"},
    {"analysis", "prominence_primary_m", KeyKind::integer, 130, 100, _no_maximum, "100 以上の整数（18 桁まで）"},
    {"analysis", "activation_zone_drop_m", KeyKind::integer, 25, 25, 25, "25"},
    {"analysis", "delete_zone_max_drop_m", KeyKind::integer, 250, 200, 300, "200 以上 300 以下の整数"},
    {"merge", "prominence_final_m", KeyKind::integer, 150, 150, 150, "150"},
    {"match", "sota_geojson_version"},
    {"match", "provisional_code_max_prefix"},
    {"match", "unmatched_summit_threshold"},
}};

bool _write_all(int fd, const std::string& s) {
    std::size_t done = 0;
    while (done < s.size()) {
        const ssize_t n = write(fd, s.data() + done, s.size() - done);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        done += static_cast<std::size_t>(n);
    }
    return true;
}

void _emit(const std::vector<std::string>& lines, int fd, bool ignore_screen_errors) {
    for (const std::string& given : lines) {
        std::size_t start = 0;
        while (true) {
            const std::size_t end = given.find('\n', start);
            const std::string line = given.substr(start, end == std::string::npos ? end : end - start);
            if (!_write_all(fd, line + "\n") && !ignore_screen_errors) {
                throw std::system_error(errno, std::generic_category(), fd == 1 ? "標準出力" : "標準エラー出力");
            }
            if (end == std::string::npos) {
                break;
            }
            start = end + 1;
        }
    }
}

std::string _join(const std::string& a, const std::string& b) {
    return a.ends_with('/') ? a + b : a + "/" + b;
}

std::string _abspath(const std::string& p) {
    std::string full = p;
    if (!p.starts_with('/')) {
        std::string cwd(256, '\0');
        while (getcwd(cwd.data(), cwd.size()) == nullptr) {
            if (errno != ERANGE) {
                throw std::system_error(errno, std::generic_category(), "getcwd");
            }
            cwd.resize(cwd.size() * 2);
        }
        cwd.resize(std::strlen(cwd.c_str()));
        full = _join(cwd, p);
    }
    const std::string head = full.starts_with("//") && !full.starts_with("///") ? "//" : "/";
    std::vector<std::string> parts;
    std::size_t start = 0;
    while (start <= full.size()) {
        const std::size_t end = std::min(full.find('/', start), full.size());
        const std::string part = full.substr(start, end - start);
        if (part == "..") {
            if (!parts.empty()) {
                parts.pop_back();
            }
        } else if (!part.empty() && part != ".") {
            parts.push_back(part);
        }
        start = end + 1;
    }
    std::string result = head;
    for (std::size_t i = 0; i < parts.size(); ++i) {
        if (i > 0) {
            result += '/';
        }
        result += parts[i];
    }
    return result;
}

// LLD 2.3 の「入力ファイルの開き方」
bool _read_file(const std::string& path, std::string& data, std::string& reason, bool& missing) {
    missing = false;
    reason.clear();
    data.clear();
    const int fd = open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) {
        const int err = errno;
        missing = err == ENOENT || err == ENOTDIR;
        reason = std::strerror(err);
        return false;
    }
    struct stat st{};
    if (fstat(fd, &st) != 0) {
        const int err = errno;
        close(fd);
        reason = std::strerror(err);
        return false;
    }
    if (S_ISDIR(st.st_mode)) {
        close(fd);
        reason = std::strerror(EISDIR);
        return false;
    }
    if (!S_ISREG(st.st_mode)) {
        close(fd);
        reason = "通常のファイルでない";
        return false;
    }
    std::array<char, 65536> buffer{};
    while (true) {
        const ssize_t n = read(fd, buffer.data(), buffer.size());
        if (n > 0) {
            data.append(buffer.data(), static_cast<std::size_t>(n));
        } else if (n == 0) {
            break;
        } else if (errno != EINTR) {
            const int err = errno;
            close(fd);
            reason = std::strerror(err);
            return false;
        }
    }
    close(fd);
    return true;
}

// 先頭の BOM を 1 つだけ除き、残りが UTF-8 の形だけなら text に入れる（LLD 6.12.3 の表）
bool _decode_utf8_sig(const std::string& bytes, std::string& text) {
    const std::size_t begin = bytes.starts_with("\xEF\xBB\xBF") ? 3 : 0;
    std::size_t i = begin;
    while (i < bytes.size()) {
        const auto lead = static_cast<unsigned char>(bytes[i]);
        std::size_t more = 0;
        unsigned char low = 0x80;  // 2 バイト目の下限と上限
        unsigned char high = 0xBF;
        if (lead <= 0x7F) {
            more = 0;
        } else if (lead >= 0xC2 && lead <= 0xDF) {
            more = 1;
        } else if (lead >= 0xE0 && lead <= 0xEF) {
            more = 2;
            if (lead == 0xE0) {
                low = 0xA0;
            } else if (lead == 0xED) {
                high = 0x9F;
            }
        } else if (lead >= 0xF0 && lead <= 0xF4) {
            more = 3;
            if (lead == 0xF0) {
                low = 0x90;
            } else if (lead == 0xF4) {
                high = 0x8F;
            }
        } else {
            return false;
        }
        if (bytes.size() - i <= more) {
            return false;
        }
        for (std::size_t k = 1; k <= more; ++k) {
            const auto next = static_cast<unsigned char>(bytes[i + k]);
            if (next < (k == 1 ? low : 0x80) || next > (k == 1 ? high : 0xBF)) {
                return false;
            }
        }
        i += more + 1;
    }
    text = bytes.substr(begin);
    return true;
}

// 前後から chars の字を除く
std::string _trim(const std::string& s, const char* chars) {
    const std::size_t first = s.find_first_not_of(chars);
    if (first == std::string::npos) {
        return "";
    }
    return s.substr(first, s.find_last_not_of(chars) - first + 1);
}

// '\n' で分ける（Python の str.split('\n') と同じ並び）
std::vector<std::string> _split_lines(const std::string& text) {
    std::vector<std::string> lines;
    std::size_t start = 0;
    for (std::size_t end = text.find('\n'); end != std::string::npos; end = text.find('\n', start)) {
        lines.push_back(text.substr(start, end - start));
        start = end + 1;
    }
    lines.push_back(text.substr(start));
    return lines;
}

using IniEntries = std::vector<std::pair<std::string, std::string>>;
using IniSections = std::vector<std::pair<std::string, IniEntries>>;

struct IniError {
    std::string code;
    std::string reason;
};

// LLD 2.1.3 の設定ファイルの書式の 1〜7
bool _parse_ini(const std::string& data, IniSections& sections, IniError& error) {
    sections.clear();
    auto fail = [&](const char* code, std::string reason) {
        sections.clear();
        error = {code, std::move(reason)};
        return false;
    };
    std::string text;
    if (!_decode_utf8_sig(data, text)) {
        return fail("CF2", "UTF-8 として読めない");
    }
    if (text.find('\0') != std::string::npos) {
        return fail("CF3", "NUL の文字がある");
    }
    const std::vector<std::string> lines = _split_lines(text);
    for (std::size_t i = 0; i < lines.size(); ++i) {
        std::string raw = lines[i];
        if (raw.ends_with('\r')) {
            raw.pop_back();
        }
        const std::string line = _trim(raw, " \t");
        if (line.empty() || line.front() == '#' || line.front() == ';') {
            continue;
        }
        const std::string line_no = std::to_string(i + 1);
        if (line.front() == '[') {
            const std::string name = line.size() >= 2 ? line.substr(1, line.size() - 2) : "";
            if (line.back() != ']' || name.empty() || name.find_first_of("[]") != std::string::npos) {
                return fail("CF3", line_no + " 行目が節の見出しの形でない: " + line);
            }
            if (std::any_of(sections.begin(), sections.end(), [&](const auto& s) { return s.first == name; })) {
                return fail("CF3", line_no + " 行目で節 [" + name + "] が 2 回目");
            }
            sections.emplace_back(name, IniEntries{});
            continue;
        }
        if (sections.empty()) {
            return fail("CF3", line_no + " 行目のキーが節の見出しより前にある: " + line);
        }
        const std::size_t equals = line.find('=');
        if (equals == std::string::npos) {
            return fail("CF3", line_no + " 行目に = が無い: " + line);
        }
        const std::string key = _trim(line.substr(0, equals), " \t");
        if (key.empty()) {
            return fail("CF3", line_no + " 行目のキーの名前が空: " + line);
        }
        auto& [section, entries] = sections.back();
        if (std::any_of(entries.begin(), entries.end(), [&](const auto& e) { return e.first == key; })) {
            return fail("CF3", line_no + " 行目でキー " + key + " が [" + section + "] に 2 回目");
        }
        entries.emplace_back(key, _trim(line.substr(equals + 1), " \t"));
    }
    return true;
}

// ファイルのその節に書いたキーの値。書いていなければ nullptr
const std::string* _find_value(const IniSections& sections, const ConfigKey& key) {
    for (const auto& [section, entries] : sections) {
        if (section != key.section) {
            continue;
        }
        for (const auto& [name, value] : entries) {
            if (name == key.key) {
                return &value;
            }
        }
    }
    return nullptr;
}

// ASCII の数字だけで、先頭の 0 を除いて 18 桁までなら number に入れる
bool _parse_integer(const std::string& value, long long& number) {
    if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos) {
        return false;
    }
    const std::size_t first = std::min(value.find_first_not_of('0'), value.size());
    if (value.size() - first > 18) {
        return false;
    }
    number = 0;
    for (std::size_t i = first; i < value.size(); ++i) {
        number = number * 10 + (value[i] - '0');
    }
    return true;
}

bool _is_valid(const ConfigKey& key, const std::string& value) {
    if (key.kind == KeyKind::path) {
        return value.starts_with('/');
    }
    long long number = 0;
    return _parse_integer(value, number) && number >= key.minimum && number <= key.maximum;
}

// CF6 の {value}: 制御文字を \x と 16 進 2 桁の小文字にする
std::string _visible(const std::string& value) {
    constexpr const char* digits = "0123456789abcdef";
    std::string result;
    for (const char c : value) {
        const auto byte = static_cast<unsigned char>(c);
        if (byte <= 0x1F || byte == 0x7F) {
            result += "\\x";
            result += digits[byte >> 4];
            result += digits[byte & 0x0F];
        } else {
            result += c;
        }
    }
    return result;
}

struct Message {
    std::string what;
    std::string action;
};

// 2.1.3 の load_config の 5〜7 の誤りを順に並べる
std::vector<Message> _check_config(const IniSections& sections, const std::string& path,
                                   const std::set<std::string>& keys, const std::set<std::string>& required) {
    std::vector<Message> errors;
    for (const auto& [section, entries] : sections) {
        std::string known;  // その節に置けるキー
        for (const ConfigKey& row : _config_keys) {
            if (section == row.section) {
                known += (known.empty() ? "" : "・") + std::string(row.key);
            }
        }
        if (known.empty()) {
            errors.push_back({"設定ファイルに知らない節がある: [" + section + "]（" + path + "）",
                              "節の名前を確かめる。使える節は paths・fetch・analysis・merge・match"});
            continue;
        }
        for (const auto& entry : entries) {
            const std::string& name = entry.first;
            if (std::none_of(_config_keys.begin(), _config_keys.end(), [&](const ConfigKey& row) {
                    return section == row.section && name == row.key;
                })) {
                errors.push_back({"設定ファイルに知らないキーがある: [" + section + "] " + name + "（" + path + "）",
                                  "キーの名前と節を確かめる。[" + section + "] に置けるキーは " + known});
            }
        }
    }
    for (const ConfigKey& row : _config_keys) {
        const std::string* value = _find_value(sections, row);
        if (keys.count(row.key) != 0 && value != nullptr && !_is_valid(row, *value)) {
            errors.push_back({"設定値が許容範囲の外にある: [" + std::string(row.section) + "] " + row.key + " = " +
                                  _visible(*value) + "（" + path + "）",
                              "次の範囲にする: " + std::string(row.range)});
        }
    }
    for (const ConfigKey& row : _config_keys) {
        if (required.count(row.key) != 0 && _find_value(sections, row) == nullptr) {
            errors.push_back({"必須の設定が無い: [" + std::string(row.section) + "] " + row.key + "（" + path + "）",
                              "[" + std::string(row.section) + "] に " + row.key + " を書く（" + row.range + "）"});
        }
    }
    return errors;
}

[[noreturn]] void _stop(const std::string& what, const std::string& action, int code) {
    log_error(what, action);
    throw ExitRequest(code);
}

bool _is_mesh_code(const std::string& s) {
    return s.size() == 4 && s.find_first_not_of("0123456789") == std::string::npos;
}

bool _parse_mesh_lines(const std::string& text, std::set<std::string>& meshes, long long& error_line_no,
                       std::string& error_line) {
    long long line_no = 0;
    for (const std::string& raw : _split_lines(text)) {
        ++line_no;
        const std::string line = _trim(raw, " \t\r");
        if (line.empty() || line.front() == '#') {
            continue;
        }
        if (!_is_mesh_code(line)) {
            error_line_no = line_no;
            error_line = line;
            return false;
        }
        meshes.insert(line);
    }
    return true;
}

}  // namespace

ExitRequest::ExitRequest(int exit_code) : code(exit_code) {
    if (_state.started) {
        _state.has_exit_code = true;
        _state.exit_code = exit_code;
    }
}

StartTime StartTime::now() {
    return StartTime{std::chrono::system_clock::now(), std::chrono::steady_clock::now()};
}

Config load_config(const std::string& config_path, const std::vector<std::string>& keys,
                   const std::vector<std::string>& required) {
    const std::set<std::string> wanted(keys.begin(), keys.end());
    const std::set<std::string> needed(required.begin(), required.end());
    if (wanted.count("data_dir") == 0 || wanted.count("log_dir") == 0 || needed.count("data_dir") == 0) {
        throw std::invalid_argument("keys には data_dir と log_dir、required には data_dir が要る");
    }
    for (const std::string& name : wanted) {
        if (std::none_of(_config_keys.begin(), _config_keys.end(), [&](const ConfigKey& row) {
                return row.kind != KeyKind::none && name == row.key;
            })) {
            throw std::invalid_argument("keys に CMP4 が読まないキーがある: " + name);
        }
    }
    if (!std::includes(wanted.begin(), wanted.end(), needed.begin(), needed.end())) {
        throw std::invalid_argument("required に keys に無い名前がある");
    }

    Config config;
    config.path = _abspath(config_path);
    std::string data;
    std::string reason;
    bool missing = false;
    const std::string unreadable_action = "ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる";
    if (!_read_file(config.path, data, reason, missing)) {
        if (missing) {
            _stop("設定ファイルが無い: " + config.path, "--config に渡したパスを確かめる", EXIT_USAGE);
        }
        _stop("設定ファイルを読めない: " + config.path + ": " + reason, unreadable_action, EXIT_USAGE);
    }
    IniSections sections;
    IniError error;
    if (!_parse_ini(data, sections, error)) {
        if (error.code == "CF2") {
            _stop("設定ファイルを読めない: " + config.path + ": " + error.reason, unreadable_action, EXIT_USAGE);
        }
        _stop("設定ファイルを INI として読めない: " + config.path + ": " + error.reason,
              "params/config.ini.example と見比べて、節の見出しとキーの書き方を直す", EXIT_USAGE);
    }
    const std::vector<Message> errors = _check_config(sections, config.path, wanted, needed);
    if (!errors.empty()) {
        for (const Message& message : errors) {
            log_error(message.what, message.action);
        }
        throw ExitRequest(EXIT_USAGE);
    }
    // 表の順では data_dir が log_dir より先なので、log_dir のデフォルトは data_dir の値から作れる
    for (const ConfigKey& row : _config_keys) {
        if (wanted.count(row.key) == 0) {
            continue;
        }
        const std::string* written = _find_value(sections, row);
        ConfigValue value{true, row.kind == KeyKind::integer, 0, "", written != nullptr};
        if (value.is_integer) {
            value.integer = row.fallback;
            if (written != nullptr) {
                _parse_integer(*written, value.integer);
            }
        } else if (written != nullptr) {
            value.text = *written;
        } else {
            value.text = _join(config.values.at("data_dir").text, "logs");
        }
        config.values.emplace(row.key, std::move(value));
    }
    return config;
}

void log_info(const std::string& message) {
    _emit({message}, 1, false);
}

void log_warning(const std::string& what, const std::string& action) {
    _emit({"WARNING: " + what, "対処: " + action}, 2, false);
}

void log_error(const std::string& what, const std::string& action) {
    _emit({"ERROR: " + what, "対処: " + action}, 2, false);
}

std::set<std::string> read_mesh_arg(const std::string& value) {
    const std::string pass_action =
        "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す";
    const std::string line_action = "1 行に 4 桁のメッシュコードを 1 つずつ書く。空行と # で始まる行は読まない";
    const std::string unreadable_action = "ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる";
    if (value.empty()) {
        _stop("--mesh の値が空", pass_action, EXIT_USAGE);
    }
    if (_is_mesh_code(value)) {
        return {value};
    }
    const std::string path = _abspath(value);
    std::string data;
    std::string reason;
    bool missing = false;
    if (!_read_file(path, data, reason, missing)) {
        if (missing) {
            _stop("--mesh のファイルが無い: " + path, pass_action, EXIT_USAGE);
        }
        _stop("--mesh のファイルを読めない: " + path + ": " + reason, unreadable_action, EXIT_USAGE);
    }
    std::string text;
    if (!_decode_utf8_sig(data, text)) {
        _stop("--mesh のファイルを読めない: " + path + ": UTF-8 として読めない", unreadable_action, EXIT_USAGE);
    }
    std::set<std::string> meshes;
    long long line_no = 0;
    std::string line;
    if (!_parse_mesh_lines(text, meshes, line_no, line)) {
        _stop("--mesh のファイルの " + std::to_string(line_no) + " 行目が 4 桁の数字でない: " + path + ": " + line,
              line_action, EXIT_USAGE);
    }
    if (meshes.empty()) {
        _stop("--mesh のファイルにメッシュコードが 1 つも無い: " + path, line_action, EXIT_USAGE);
    }
    return meshes;
}

std::set<std::string> read_mesh_list_file(const std::string& path, const std::string& guidance) {
    // 開くのは渡されたパスのまま。絶対パスはメッセージにだけ使う
    std::string data;
    std::string reason;
    bool missing = false;
    auto stop = [&](const std::string& what) {
        const std::string action =
            guidance.empty() ? "ファイル " + _abspath(path) + " があり、読み取れることを確かめる" : guidance;
        _stop(what, action, EXIT_ERROR);
    };
    if (!_read_file(path, data, reason, missing)) {
        if (missing) {
            stop("メッシュコードのリストが無い: " + _abspath(path));
        }
        stop("メッシュコードのリストを読めない: " + _abspath(path) + ": " + reason);
    }
    std::string text;
    if (!_decode_utf8_sig(data, text)) {
        stop("メッシュコードのリストを読めない: " + _abspath(path) + ": UTF-8 として読めない");
    }
    std::set<std::string> meshes;
    long long line_no = 0;
    std::string line;
    if (!_parse_mesh_lines(text, meshes, line_no, line)) {
        stop("メッシュコードのリストの " + std::to_string(line_no) + " 行目が 4 桁の数字でない: " + _abspath(path) +
             ": " + line);
    }
    return meshes;
}
