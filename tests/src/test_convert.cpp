#include "convert.hpp"

#include <gtest/gtest.h>

#include <limits>
#include <set>
#include <stdexcept>
#include <string>
#include <vector>

TEST(AnalyzeTerrainConvert, Ut001) {  // trace: UT-analyze_terrain_convert-001
    struct Row {
        const char* mesh;
        double south, west, north, east;
    };
    // 2.4 の表 1
    const std::vector<Row> rows = {
        {"3036", 20.0, 136.0, 20.666666666666668, 137.0},
        {"3622", 24.0, 122.0, 24.666666666666668, 123.0},
        {"4934", 32.666666666666664, 134.0, 33.333333333333336, 135.0},
        {"5235", 34.666666666666664, 135.0, 35.333333333333336, 136.0},
        {"5339", 35.333333333333336, 139.0, 36.0, 140.0},
        {"6848", 45.333333333333336, 148.0, 46.0, 149.0},
    };
    ASSERT_EQ(rows.size(), 6U);
    for (const Row& row : rows) {
        SCOPED_TRACE(row.mesh);
        const MeshBounds bounds = mesh_to_latlon(row.mesh);
        EXPECT_EQ(bounds.south, row.south);
        EXPECT_EQ(bounds.west, row.west);
        EXPECT_EQ(bounds.north, row.north);
        EXPECT_EQ(bounds.east, row.east);
    }
}

TEST(AnalyzeTerrainConvert, Ut002) {  // trace: UT-analyze_terrain_convert-002
    struct Input {
        const char* label;
        std::string mesh;
    };
    const std::vector<Input> inputs = {
        {"(a)", "533"},
        {"(b)", "53390"},
        {"(c)", "53a9"},
        {"(d)", ""},
        {"(e)", "\xEF\xBC\x95\xEF\xBC\x93\xEF\xBC\x93\xEF\xBC\x99"},
        {"(f)", "-339"},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.label);
        const std::string expected = "mesh_to_latlon の引数が 4 桁の数字でない: " + input.mesh;
        try {
            mesh_to_latlon(input.mesh);
            ADD_FAILURE() << "例外が出ない";
        } catch (const std::invalid_argument& error) {
            EXPECT_EQ(std::string(error.what()), expected);
        }
    }
}

TEST(AnalyzeTerrainConvert, Ut003) {  // trace: UT-analyze_terrain_convert-003
    struct Row {
        double lat, lon;
        const char* code;
    };
    // 2.4 の表 5
    const std::vector<Row> rows = {
        {35.5, 139.5, "5339"},
        {35.333333333333336, 139.0, "5339"},
        {34.666666666666664, 135.0, "5235"},
        {36.0, 140.0, "5440"},
        {35.33333334, 139.5, "5339"},
        {35.33333333, 139.5, "5239"},
        {35.5, 138.99999999, "5338"},
        {20.0, 122.0, "3022"},
        {21.33333320, 136.49999857, "3136"},
        {21.33337317, 136.49999857, "3236"},
        {26.50001531, 127.00000048, "3927"},
        {26.50001531, 126.99995756, "3926"},
        {35.99999999, 139.5, "5339"},
        {36.0, 139.5, "5439"},
        {35.5, 140.0, "5340"},
    };
    ASSERT_EQ(rows.size(), 15U);
    for (const Row& row : rows) {
        SCOPED_TRACE(testing::Message() << "lat=" << row.lat << " lon=" << row.lon << " code=" << row.code);
        const std::string code = latlon_to_mesh(row.lat, row.lon);
        EXPECT_EQ(code.size(), 4U);
        EXPECT_EQ(code, row.code);
    }
}

TEST(AnalyzeTerrainConvert, Ut004) {  // trace: UT-analyze_terrain_convert-004
    struct Input {
        const char* label;
        double lat, lon;
        const char* code;
    };
    const double nan = std::numeric_limits<double>::quiet_NaN();
    const double inf = std::numeric_limits<double>::infinity();
    const std::vector<Input> inputs = {
        {"(a)", -10.0, 139.0, ""},
        {"(b)", 35.0, 99.5, ""},
        {"(c)", 35.0, 200.0, ""},
        {"(d)", 66.7, 139.0, ""},
        {"(e)", 0.5, 100.0, "0000"},
        {"(f)", nan, 139.0, ""},
        {"(g)", 35.0, inf, ""},
        {"(h)", 66.5, 199.5, "9999"},
    };
    for (const Input& input : inputs) {
        SCOPED_TRACE(input.label);
        EXPECT_EQ(latlon_to_mesh(input.lat, input.lon), input.code);
    }
}

TEST(AnalyzeTerrainConvert, Ut005) {  // trace: UT-analyze_terrain_convert-005
    struct Row {
        double lat, lon;
        int z, x, y;
    };
    // 2.4 の表 2
    const std::vector<Row> rows = {
        {20.0, 136.0, 14, 14381, 7262},
        {20.666666666666668, 137.0, 14, 14427, 7230},
        {20.0, 136.0, 15, 28763, 14525},
        {20.666666666666668, 137.0, 15, 28854, 14460},
        {24.0, 122.0, 15, 27488, 14132},
        {24.666666666666668, 123.0, 14, 13789, 7033},
        {32.666666666666664, 134.0, 15, 28580, 13235},
        {33.333333333333336, 135.0, 14, 14336, 6581},
        {33.333333333333336, 135.0, 15, 28672, 13162},
        {34.666666666666664, 135.0, 15, 28672, 13016},
        {35.333333333333336, 139.0, 15, 29036, 12942},
        {36.0, 140.0, 15, 29127, 12867},
        {45.333333333333336, 148.0, 14, 14927, 5872},
        {46.0, 149.0, 15, 29946, 11657},
        {0.0, -180.0, 0, 0, 0},
        {0.0, 0.0, 1, 1, 1},
    };
    ASSERT_EQ(rows.size(), 16U);
    for (const Row& row : rows) {
        SCOPED_TRACE(testing::Message() << "lat=" << row.lat << " lon=" << row.lon << " z=" << row.z);
        const TileXY tile = latlon_to_tile(row.lat, row.lon, row.z);
        EXPECT_EQ(tile.x, row.x);
        EXPECT_EQ(tile.y, row.y);
    }
}

TEST(AnalyzeTerrainConvert, Ut006) {  // trace: UT-analyze_terrain_convert-006
    struct Row {
        double x, y;
        int z;
        double lat, lon;
    };
    // 2.4 の表 3
    const std::vector<Row> rows = {
        {0, 0, 0, 85.05112877980659, -180.0},
        {1, 1, 0, -85.05112877980659, 180.0},
        {1, 1, 1, 0.0, 0.0},
        {14381, 7262, 14, 20.014645445341362, 135.98876953125},
        {29127, 12867, 15, 36.00467348670187, 139.998779296875},
        {29128, 12868, 15, 35.99578538642033, 140.009765625},
        {28672, 13162, 15, 33.33970700424027, 135.0},
        {29946, 11657, 15, 46.004593255744815, 148.99658203125},
        {29127.5, 12867.5, 15, 36.000229561780024, 140.0042724609375},
    };
    ASSERT_EQ(rows.size(), 9U);
    for (const Row& row : rows) {
        SCOPED_TRACE(testing::Message() << "x=" << row.x << " y=" << row.y << " z=" << row.z);
        const LatLon corner = tile_to_latlon(row.x, row.y, row.z);
        EXPECT_EQ(corner.lon, row.lon);
        EXPECT_NEAR(corner.lat, row.lat, 1e-12);
    }
}

TEST(AnalyzeTerrainConvert, Ut007) {  // trace: UT-analyze_terrain_convert-007
    struct Row {
        double lat, lon;
        int gx, gy;
    };
    // 2.4 の表 6
    const std::vector<Row> rows = {
        {85.05112693, -179.99997854, 0, 0},
        {36.00465613, 139.99880075, 7456512, 3293952},
        {34.99999777, 134.99997854, 7340031, 3322709},
        {34.99999777, 135.00002146, 7340032, 3322709},
        {35.0, 135.0, 7340032, 3322709},
        {26.50001531, 127.00000048, 7153618, 3553537},
        {26.50001531, 126.99995756, 7153617, 3553537},
        {21.33333320, 136.49999857, 7374984, 3685300},
        {21.33337317, 136.49999857, 7374984, 3685299},
        {46.00457835, 148.99660349, 7666176, 2984192},
        {0.0, -180.0, 0, 4194304},
    };
    ASSERT_EQ(rows.size(), 11U);
    for (const Row& row : rows) {
        SCOPED_TRACE(testing::Message() << "gx=" << row.gx << " gy=" << row.gy);
        const Z15Pixel pixel = latlon_to_z15_pixel(row.lat, row.lon);
        EXPECT_EQ(pixel.gx, row.gx);
        EXPECT_EQ(pixel.gy, row.gy);
    }
}

TEST(AnalyzeTerrainConvert, Ut008) {  // trace: UT-analyze_terrain_convert-008
    struct Row {
        int gx, gy;
        double lat, lon;
    };
    // 2.4 の表 7
    const std::vector<Row> rows = {
        {0, 0, 85.05112692872285, -179.99997854232788},
        {7456512, 3293952, 36.004656128107385, 139.99880075454712},
        {7340031, 3322709, 34.99999776698518, 134.99997854232788},
        {7340032, 3322709, 34.99999776698518, 135.00002145767212},
        {7153617, 3553537, 26.50001530614219, 126.99995756149292},
        {7153618, 3553537, 26.50001530614219, 127.00000047683716},
        {7374984, 3685299, 21.333373174657144, 136.49999856948853},
        {7374984, 3685300, 21.333333199888905, 136.49999856948853},
        {7666176, 2984192, 46.004578351228716, 148.99660348892212},
    };
    ASSERT_EQ(rows.size(), 9U);
    for (const Row& row : rows) {
        SCOPED_TRACE(testing::Message() << "gx=" << row.gx << " gy=" << row.gy);
        const LatLon center = z15_pixel_center_latlon(Z15Pixel{row.gx, row.gy});
        EXPECT_EQ(center.lon, row.lon);
        EXPECT_NEAR(center.lat, row.lat, 1e-12);
    }
}

TEST(AnalyzeTerrainConvert, Ut009) {  // trace: UT-analyze_terrain_convert-009
    EXPECT_TRUE((Z15Pixel{1, 2} == Z15Pixel{1, 2}));
    EXPECT_FALSE((Z15Pixel{2, 0} < Z15Pixel{1, 3}));
    EXPECT_TRUE((Z15Pixel{1, 2} < Z15Pixel{1, 3}));
    EXPECT_TRUE((TileXY{5, 1} < TileXY{5, 2}));
    EXPECT_FALSE((TileXY{2, 0} < TileXY{1, 3}));

    std::set<Z15Pixel> pixels;
    pixels.insert(Z15Pixel{1, 2});
    pixels.insert(Z15Pixel{1, 2});
    EXPECT_EQ(pixels.size(), 1U);

    EXPECT_FALSE((Z15Pixel{1, 2} == Z15Pixel{3, 2}));
    EXPECT_FALSE((Z15Pixel{1, 2} == Z15Pixel{1, 4}));
    EXPECT_TRUE((TileXY{5, 1} == TileXY{5, 1}));
    EXPECT_FALSE((TileXY{5, 1} == TileXY{6, 1}));
    EXPECT_FALSE((TileXY{5, 1} == TileXY{5, 2}));

    std::set<TileXY> tiles;
    tiles.insert(TileXY{5, 1});
    tiles.insert(TileXY{5, 1});
    EXPECT_EQ(tiles.size(), 1U);
}
