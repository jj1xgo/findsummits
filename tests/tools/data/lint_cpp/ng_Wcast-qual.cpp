// lint-cpp の見本（-Wcast-qual の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
char* f(const char* p) {
    return (char*)p;
}
