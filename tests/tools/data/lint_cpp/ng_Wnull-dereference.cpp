// lint-cpp の見本（-Wnull-dereference の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
int f() {
    int* p = nullptr;
    return *p;
}
