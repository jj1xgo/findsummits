// lint-cpp の見本（-Wformat-nonliteral の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
#include <cstdio>

void f(char* b, const char* fmt) {
    std::snprintf(b, 8, fmt, 1);
}
