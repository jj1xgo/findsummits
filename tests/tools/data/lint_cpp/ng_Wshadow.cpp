// lint-cpp の見本（-Wshadow の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
int f(int x) {
    int r = 0;
    {
        int x = 1;
        r = x;
    }
    return r + x;
}
