// lint-cpp の見本（-Wold-style-cast の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
int f(double d) {
    return (int)d;
}
