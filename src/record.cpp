// trace: LLD-analyze_terrain_record
#include "record.hpp"

#include "common.hpp"

#include <cerrno>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <stdexcept>
#include <string>
#include <unistd.h>

namespace {

// 全部書くか、EINTR のほかの失敗まで繰り返す。失敗したら false を返し、errno を残す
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

}  // namespace

void write_meshset(const std::set<std::string>& meshes, const std::string& analysis_id,
                   const std::string& csv_dir) {
    if (csv_dir.empty() || csv_dir.back() == '/') {
        throw std::invalid_argument("write_meshset: csv_dir が空か / で終わる: " + csv_dir);
    }
    const char* const digits = "0123456789";
    // 通常は 3-<4 桁>、広域は <4・5・6>-<4 桁>-<コーナー>
    const bool normal = analysis_id.size() == 6 && analysis_id.compare(0, 2, "3-") == 0 &&
                        analysis_id.find_first_not_of(digits, 2) == std::string::npos;
    bool wide = false;
    if (analysis_id.size() == 9) {
        const char n = analysis_id[0];
        const std::string corner = analysis_id.substr(7);
        wide = (n == '4' || n == '5' || n == '6') && analysis_id[1] == '-' &&
               analysis_id.substr(2, 4).find_first_not_of(digits) == std::string::npos && analysis_id[6] == '-' &&
               (corner == "NW" || corner == "NE" || corner == "SW" || corner == "SE");
    }
    if (!normal && !wide) {
        throw std::invalid_argument("write_meshset: analysis_id が解析識別子の形でない: " + analysis_id);
    }
    if (meshes.empty()) {
        throw std::invalid_argument("write_meshset: meshes が空");
    }
    std::string body;
    for (const std::string& code : meshes) {
        if (code.size() != 4 || code.find_first_not_of(digits) != std::string::npos) {
            throw std::invalid_argument("write_meshset: meshes のコードが 4 桁の数字でない: " + code);
        }
        body += code + "\n";
    }

    const std::string path = csv_dir + "/" + analysis_id + ".meshset";
    const std::string tmp = path + ".tmp";
    // 一時ファイルを消してから MW1 を出して止まる。err は失敗した呼び出しの errno
    const auto stop = [&](int err) {
        unlink(tmp.c_str());
        const std::string rerun =
            normal ? std::string("止まったコマンドを同じ引数で起動し直す（それより前のメッシュの出力は残っていて、"
                                 "起動し直すと書き直す）")
                   : "scripts/run_pipeline.sh --phase 3 --n " + analysis_id.substr(0, 1) +
                         " を起動し直す（設定ファイルを指定して起動したときは、同じ --config を付ける）";
        log_error(".meshset を書けない: " + path + ": " + std::strerror(err),
                  csv_dir + " の空きと権限を確かめてから、" + rerun);
        throw ExitRequest(EXIT_ERROR);
    };

    const int fd = open(tmp.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (fd < 0) {
        stop(errno);
    }
    if (!_write_all(fd, body) || fsync(fd) != 0) {
        const int err = errno;
        close(fd);
        stop(err);
    }
    if (close(fd) != 0) {
        stop(errno);
    }
    if (std::rename(tmp.c_str(), path.c_str()) != 0) {
        stop(errno);
    }
}
