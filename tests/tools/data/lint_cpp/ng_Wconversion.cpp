// lint-cpp の見本（-Wconversion の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
int f(long v) {
    int x = v;
    return x;
}
