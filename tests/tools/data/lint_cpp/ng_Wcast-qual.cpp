// lint-cpp の見本（-Wcast-qual の警告で落ちる違反。const を外せる C++ のキャストは C 形式だけなので -Wold-style-cast も出る。CI の GCC がこの旗を知り、効くことを確かめる）。
char* f(const char* p) {
    return (char*)p;
}
