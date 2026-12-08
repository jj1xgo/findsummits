// trace: LLD-analyze_terrain_launch
#include "launch.hpp"

#include "common.hpp"

namespace {

// 名前 1 つ分の受け取り
struct Option {
    bool given = false;
    std::string value;
};

// LLD 2.2 の引用の決まり（6.12.3 の同じ名前の内部の関数と同じ決まり。バイトで判定する）
std::string _quote_arg(const std::string& a) {
    constexpr const char* plain =
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+=:,./-";
    if (!a.empty() && a.find_first_not_of(plain) == std::string::npos) {
        return a;
    }
    std::string result = "'";
    for (const char c : a) {
        if (c == '\'') {
            result += "'\"'\"'";
        } else {
            result += c;
        }
    }
    return result + "'";
}

// start_log の前なので、標準エラー出力だけに出る
[[noreturn]] void _stop(const std::string& what, const std::string& action) {
    log_error(what, action);
    throw ExitRequest(EXIT_USAGE);
}

[[noreturn]] void _stop_missing(const std::string& option) {  // LA4
    _stop(option + " が無い",
          "--config・--mode・--japan-mesh-list は必ず渡し、--mode wide ではさらに --n・--unresolved を渡す");
}

[[noreturn]] void _stop_mode_mismatch(const std::string& option, const std::string& mode) {  // LA8
    _stop(option + " は --mode " + mode + " と一緒に使えない",
          "--n と --unresolved は --mode wide だけ、--mesh は --mode normal だけで使う");
}

void _check_absolute(const std::string& option, const std::string& value) {  // LA6
    if (!value.starts_with('/')) {
        _stop(option + " のパスが絶対パスでない: " + _quote_arg(value), option + " に絶対パスを渡す");
    }
}

}  // namespace

Args parse_args(const std::vector<std::string>& args) {
    Option config;
    Option mode;
    Option japan_mesh_list;
    Option n;
    Option unresolved;
    Option mesh;

    // 1. 名前と値を読む
    for (auto it = args.begin(); it != args.end(); ++it) {
        const std::string& name = *it;
        Option* option = name == "--config"            ? &config
                         : name == "--mode"            ? &mode
                         : name == "--japan-mesh-list" ? &japan_mesh_list
                         : name == "--n"               ? &n
                         : name == "--unresolved"      ? &unresolved
                         : name == "--mesh"            ? &mesh
                                                       : nullptr;
        if (option == nullptr) {  // LA1
            _stop("analyze_terrain の知らない引数: " + _quote_arg(name),
                  "analyze_terrain は run_pipeline が起動する内部の起動口。使える名前は "
                  "--config・--mode・--japan-mesh-list・--n・--unresolved・--mesh で、値は次の引数で渡す");
        }
        if (option->given) {  // LA3
            _stop(name + " を 2 回渡した", name + " は 1 回だけ渡す");
        }
        if (++it == args.end()) {  // LA2
            _stop(name + " の値が無い", name + " の後に値を渡す");
        }
        option->given = true;
        option->value = *it;
    }

    // 2. 必須の名前
    if (!config.given) {
        _stop_missing("--config");
    }
    if (!mode.given) {
        _stop_missing("--mode");
    }
    if (!japan_mesh_list.given) {
        _stop_missing("--japan-mesh-list");
    }

    // 3. --mode の値
    const bool wide = mode.value == "wide";
    if (!wide && mode.value != "normal") {  // LA5
        _stop("--mode の値が違う: " + _quote_arg(mode.value), "--mode には normal か wide を渡す");
    }

    // 4. モードの組み合わせ
    if (!wide) {
        if (n.given) {
            _stop_mode_mismatch("--n", mode.value);
        }
        if (unresolved.given) {
            _stop_mode_mismatch("--unresolved", mode.value);
        }
    } else {
        if (mesh.given) {
            _stop_mode_mismatch("--mesh", mode.value);
        }
        if (!n.given) {
            _stop_missing("--n");
        }
        if (!unresolved.given) {
            _stop_missing("--unresolved");
        }
    }

    // 5. --n の値
    if (wide && n.value != "4" && n.value != "5" && n.value != "6") {  // LA7
        _stop("--n の値が違う: " + _quote_arg(n.value), "--n には 4・5・6 のどれかを渡す");
    }

    // 6. 絶対パス
    _check_absolute("--config", config.value);
    _check_absolute("--japan-mesh-list", japan_mesh_list.value);
    if (wide) {
        _check_absolute("--unresolved", unresolved.value);
    }

    Args result;
    result.config_path = config.value;
    result.wide = wide;
    result.japan_mesh_list = japan_mesh_list.value;
    if (wide) {
        result.n = n.value.front() - '0';
        result.unresolved = unresolved.value;
    }

    // 7. --mesh（ファイルを読むので、引数の形の誤りより後）
    if (mesh.given) {
        result.has_mesh = true;
        result.mesh_value = mesh.value;
        result.mesh_codes = read_mesh_arg(mesh.value);
    }
    return result;
}
