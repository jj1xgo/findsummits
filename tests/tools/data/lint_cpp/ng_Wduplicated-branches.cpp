// lint-cpp の見本（-Wduplicated-branches の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
int f(int a, int b) {
    if (a > 0) {
        return b + 1;
    } else {
        return b + 1;
    }
}
