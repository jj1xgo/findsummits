// lint-cpp の見本（-Wdouble-promotion の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
double f(float x) {
    return x * 2.0;
}
