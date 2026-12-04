// lint-cpp の見本（-Wlogical-op の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
bool f(int a) {
    return a == 1 || a == 1;
}
