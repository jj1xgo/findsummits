// lint-cpp の見本（gtest のマクロの展開から警告が出ないことを確かめる）。
#include <cstdint>
#include <string>
#include <vector>

#include <gtest/gtest.h>

namespace {

std::vector<std::int64_t> _order() {
    return {3, 1, 2};
}

}  // namespace

TEST(LintCppSample, Values) {
    const std::vector<std::int64_t> order = _order();
    EXPECT_EQ(order.size(), 3u);
    EXPECT_EQ(order[0], 3);
    ASSERT_TRUE(!order.empty());
    EXPECT_EQ(std::string("a") + "b", "ab");
    EXPECT_DOUBLE_EQ(0.5, 1.0 / 2.0);
}
