// lint-cpp の見本（-Wduplicated-cond の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
int f(int a) {
    if (a == 1) {
        return 1;
    } else if (a == 1) {
        return 2;
    }
    return 0;
}
