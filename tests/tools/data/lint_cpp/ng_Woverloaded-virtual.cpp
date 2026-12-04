// lint-cpp の見本（-Woverloaded-virtual の警告だけで落ちる違反。CI の GCC がこの旗を知り、効くことを確かめる）。
struct A {
    virtual ~A() = default;
    virtual void f(int);
};

struct B : A {
    void f(double);
};
