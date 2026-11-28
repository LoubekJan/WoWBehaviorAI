/* This file is part of the TrinityCore Project. See AUTHORS file for Copyright information.
 * Licensed under the GNU General Public License, version 2 or later. */
#include "tc_catch2.h"
#include "Agent/NpcAgentAppearance.h"
#include "Agent/NpcAgentProfile.h"
#include <chrono>
#include <filesystem>
#include <fstream>
#include <limits>

namespace
{
    std::string AppearanceJson(uint64 spawn = 901035, std::string const& gear = "[]")
    {
        return "{\"schema_version\":1,\"spawn_id\":" + std::to_string(spawn) +
            R"(,"map_id":725,"appearance":{"race":1,"gender":0,"class_id":1,"skin":2,"face":3,"hair_style":4,"hair_color":5,"facial_hair":6,"equipment":)" + gear + "}}";
    }
    std::string Replace(std::string text, std::string const& from, std::string const& to)
    { auto pos = text.find(from); REQUIRE(pos != std::string::npos); text.replace(pos, from.size(), to); return text; }
    struct AppearanceDirectory
    {
        AppearanceDirectory()
        {
            auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
            for (uint32 attempt = 0; attempt < 100; ++attempt)
            {
                Path = std::filesystem::temp_directory_path() / ("aiworld-appearance-test-" + std::to_string(stamp) + "-" + std::to_string(attempt));
                std::error_code error;
                if (std::filesystem::create_directory(Path, error)) { Created = true; return; }
            }
        }
        ~AppearanceDirectory()
        { if (Created) { std::error_code error; std::filesystem::remove_all(Path, error); } }
        void Write(std::string const& name, std::string const& body)
        { std::ofstream file(Path / name, std::ios::binary); file << body; REQUIRE(bool(file)); }
        std::filesystem::path Path;
        bool Created = false;
    };
}

TEST_CASE("NPC appearance sidecars preserve uint64 identity and exact humanoid fields", "[AIWorld][NpcAgent][Appearance]")
{
    NpcAgentAppearance appearance;
    REQUIRE(ParseNpcAgentAppearance(AppearanceJson(std::numeric_limits<uint64>::max(),
        R"([{"slot":"chest","item_id":38,"display_id":9891},{"slot":"main_hand","item_id":25,"display_id":1542}])"), appearance));
    CHECK(appearance.SpawnId == std::numeric_limits<uint64>::max());
    CHECK(appearance.MapId == 725);
    CHECK(appearance.Race == 1);
    CHECK(appearance.Gender == 0);
    CHECK(appearance.Class == 1);
    CHECK(appearance.Skin == 2);
    CHECK(appearance.Face == 3);
    CHECK(appearance.HairStyle == 4);
    CHECK(appearance.HairColor == 5);
    CHECK(appearance.FacialHair == 6);
    CHECK(appearance.Equipment[std::size_t(NpcAppearanceSlot::Chest)].ItemId == 38);
    CHECK(appearance.Equipment[std::size_t(NpcAppearanceSlot::Chest)].DisplayId == 9891);
    CHECK(appearance.Equipment[std::size_t(NpcAppearanceSlot::MainHand)].ItemId == 25);
    CHECK(appearance.Equipment[std::size_t(NpcAppearanceSlot::Head)].ItemId == 0);
    REQUIRE(ParseNpcAgentAppearance(AppearanceJson(), appearance));
    CHECK(appearance.Equipment[std::size_t(NpcAppearanceSlot::MainHand)].ItemId == 0);
}

TEST_CASE("NPC appearance sidecars reject coercion duplicate fields unknown fields and invalid bounds", "[AIWorld][NpcAgent][Appearance]")
{
    auto json = AppearanceJson();
    for (auto const& bad : {Replace(json, "901035", "0"), Replace(json, "901035", "18446744073709551616"),
        Replace(json, "901035", "\"901035\""), Replace(json, "901035", "1.5"), Replace(json, "901035", "01"),
        Replace(json, "901035", "-1"), Replace(json, "725", "4294967296"),
        Replace(json, "\"race\":1", "\"race\":9"), Replace(json, "\"gender\":0", "\"gender\":2"),
        Replace(json, "\"class_id\":1", "\"class_id\":6"), Replace(json, "\"face\":3", "\"face\":256"),
        Replace(json, "\"face\":3", "\"skin\":3"), Replace(json, "\"face\":3", "\"unknown\":3"),
        Replace(json, "\"schema_version\":1", "\"schema_version\":2"), json + "false", json.substr(0, json.size() - 1),
        std::string(NpcAgentAppearanceCatalog::MaxFileBytes + 1, ' ')})
    {
        NpcAgentAppearance appearance;
        appearance.SpawnId = 123;
        CHECK_FALSE(ParseNpcAgentAppearance(bad, appearance));
        CHECK(appearance.SpawnId == 0);
    }
    for (auto const& gear : {R"([{"slot":"chest","item_id":0,"display_id":1}])",
        R"([{"slot":"chest","item_id":1,"display_id":0}])", R"([{"slot":"invented","item_id":1,"display_id":1}])",
        R"([{"slot":"head","item_id":1,"display_id":1},{"slot":"head","item_id":2,"display_id":2}])",
        R"([{"slot":"head","item_id":1,"display_id":1,"hidden":0}])", R"([{"slot":"head","item_id":1}])",
        R"([{"slot":"head","item_id":1,"display_id":4294967296}])", R"([{"slot":"head","item_id":1,"display_id":1},])"})
    { NpcAgentAppearance appearance; CHECK_FALSE(ParseNpcAgentAppearance(AppearanceJson(901035, gear), appearance)); }
}

TEST_CASE("NPC appearance inventory slots keep clothing and weapon semantics separate", "[AIWorld][NpcAgent][Appearance]")
{
    CHECK(NpcAppearanceSlotAccepts(NpcAppearanceSlot::Chest, 5));
    CHECK(NpcAppearanceSlotAccepts(NpcAppearanceSlot::Chest, 20));
    CHECK(NpcAppearanceSlotAccepts(NpcAppearanceSlot::MainHand, 17));
    CHECK(NpcAppearanceSlotAccepts(NpcAppearanceSlot::OffHand, 14));
    CHECK(NpcAppearanceSlotAccepts(NpcAppearanceSlot::Ranged, 26));
    CHECK_FALSE(NpcAppearanceSlotAccepts(NpcAppearanceSlot::Chest, 13));
    CHECK_FALSE(NpcAppearanceSlotAccepts(NpcAppearanceSlot::OffHand, 17));
    CHECK_FALSE(NpcAppearanceSlotAccepts(NpcAppearanceSlot::Head, 0));
    CHECK_FALSE(NpcAppearanceSlotAccepts(NpcAppearanceSlot::Count, 1));
}

TEST_CASE("Optional appearance directories are atomic and bound to authored filenames", "[AIWorld][NpcAgent][Appearance]")
{
    AppearanceDirectory directory;
    REQUIRE(directory.Created);
    NpcAgentAppearanceCatalog catalog;
    CHECK(catalog.Load((directory.Path / "missing").string()));
    CHECK(catalog.Size() == 0);
    CHECK(catalog.Load(directory.Path.string()));
    directory.Write(".gitkeep", "");
    directory.Write("901035.json", AppearanceJson());
    directory.Write("901036.json", AppearanceJson(901036));
    REQUIRE(catalog.Load(directory.Path.string()));
    REQUIRE(catalog.Size() == 2);
    REQUIRE(catalog.Get(901035));
    CHECK(catalog.Get(901035)->SpawnId == 901035);
    CHECK_FALSE(catalog.Get(42));
    directory.Write("901036.json", AppearanceJson(901035));
    CHECK_FALSE(catalog.Load(directory.Path.string()));
    CHECK(catalog.Size() == 0);
    directory.Write("901036.json", AppearanceJson(901036));
    directory.Write("901037.json", std::string(NpcAgentAppearanceCatalog::MaxFileBytes + 1, ' '));
    CHECK_FALSE(catalog.Load(directory.Path.string()));
    CHECK(catalog.Size() == 0);
}

TEST_CASE("Runtime appearance imports retain healthy looks and both cards when one look is malformed", "[AIWorld][NpcAgent][Appearance][Import]")
{
    AppearanceDirectory directory;
    REQUIRE(directory.Created);
    REQUIRE(std::filesystem::create_directory(directory.Path / "profiles"));
    REQUIRE(std::filesystem::create_directory(directory.Path / "looks"));
    for (uint64 id : {901035ull, 901036ull})
        directory.Write("profiles/" + std::to_string(id) + ".json", "{\"agent_id\":" + std::to_string(id)
            + ",\"spawn_id\":" + std::to_string(id) + R"(,"map_id":725,"name":"N","backstory":"B","personality":"P"})");
    NpcAgentProfileCatalog profiles;
    CHECK(profiles.LoadRuntime((directory.Path / "profiles").string()).empty());
    REQUIRE(profiles.Size() == 2);
    directory.Write("looks/901035.json", AppearanceJson());
    directory.Write("looks/901036.json", "{broken}");
    directory.Write("looks/901014.json", AppearanceJson(901014));
    directory.Write("looks/901035 (1).json", AppearanceJson());
    NpcAgentAppearanceCatalog looks;
    auto issues = looks.LoadRuntime((directory.Path / "looks").string(), [&](NpcAgentAppearance const& appearance) -> char const*
    { return profiles.Get(AgentId{appearance.SpawnId}) ? nullptr : "appearance has no eligible LLM profile"; });
    REQUIRE(looks.Size() == 1);
    CHECK(looks.Get(901035));
    CHECK_FALSE(looks.Get(901036));
    CHECK_FALSE(looks.Get(901014));
    CHECK(profiles.Size() == 2);
    CHECK(profiles.Get(AgentId{901036}));
    CHECK(issues.size() == 3);
}

TEST_CASE("Runtime look validation isolates native data or map failures without removing a valid card", "[AIWorld][NpcAgent][Appearance][Import]")
{
    AppearanceDirectory directory;
    REQUIRE(directory.Created);
    directory.Write("901035.json", AppearanceJson());
    directory.Write("901036.json", Replace(AppearanceJson(901036), "\"face\":3", "\"face\":255"));
    directory.Write("901037.json", Replace(AppearanceJson(901037), "\"map_id\":725", "\"map_id\":0"));
    NpcAgentAppearanceCatalog looks;
    auto issues = looks.LoadRuntime(directory.Path.string(), [](NpcAgentAppearance const& appearance) -> char const*
    {
        if (appearance.MapId != 725) return "appearance profile identity or map mismatch";
        return appearance.Face == 255 ? "appearance is invalid for native client data" : nullptr;
    });
    REQUIRE(looks.Size() == 1);
    CHECK(looks.Get(901035));
    CHECK_FALSE(looks.Get(901036));
    CHECK_FALSE(looks.Get(901037));
    REQUIRE(issues.size() == 2);
    CHECK(issues[0].Identity == 901036);
    CHECK(issues[1].Identity == 901037);
    CHECK(looks.LoadRuntime((directory.Path / "absent").string()).empty());
    CHECK(looks.Size() == 0);
}

TEST_CASE("Authored appearance binding needs scoped native ownership without an LLM profile", "[AIWorld][NpcAgent][Appearance][Binding]")
{
    NpcAgentAppearance appearance;
    REQUIRE(ParseNpcAgentAppearance(AppearanceJson(902000), appearance));
    // No profile catalog or LLM enablement participates in this boundary.
    NpcAgentAppearanceBinding binding{902000, 725, 902000, true, true, true, true};
    CHECK_FALSE(NpcAgentAppearanceBindingFailure(appearance, &binding));
    CHECK(NpcAgentAppearanceBindingFailure(appearance, nullptr));
    for (auto member : {&NpcAgentAppearanceBinding::Controlled, &NpcAgentAppearanceBinding::InMembership,
        &NpcAgentAppearanceBinding::Participating, &NpcAgentAppearanceBinding::NativeSpawnMatches})
    {
        auto invalid = binding;
        invalid.*member = false;
        CHECK(NpcAgentAppearanceBindingFailure(appearance, &invalid));
    }
    auto invalid = binding;
    invalid.AgentId = 902001;
    CHECK(NpcAgentAppearanceBindingFailure(appearance, &invalid));
    invalid = binding; invalid.SpawnId = 902001;
    CHECK(NpcAgentAppearanceBindingFailure(appearance, &invalid));
    invalid = binding; invalid.MapId = 0;
    CHECK(NpcAgentAppearanceBindingFailure(appearance, &invalid));
}

TEST_CASE("Visual catalog covers all forty five living residents without consuming LLM slots", "[AIWorld][NpcAgent][Appearance][Import]")
{
    AppearanceDirectory directory;
    REQUIRE(directory.Created);
    for (uint64 spawn = 902000; spawn < 902045; ++spawn)
        directory.Write(std::to_string(spawn) + ".json", AppearanceJson(spawn));
    NpcAgentAppearanceCatalog looks;
    auto issues = looks.LoadRuntime(directory.Path.string(), [](NpcAgentAppearance const& appearance)
    {
        NpcAgentAppearanceBinding binding{appearance.SpawnId, 725, appearance.SpawnId, true, true, true, true};
        return NpcAgentAppearanceBindingFailure(appearance, &binding);
    });
    CHECK(issues.empty());
    CHECK(looks.Size() == 45);
    CHECK(looks.Get(902044));
}

TEST_CASE("Valid visual overrides win per spawn while bad native or target overrides preserve the base", "[AIWorld][NpcAgent][Appearance][Import]")
{
    AppearanceDirectory directory;
    REQUIRE(directory.Created);
    REQUIRE(std::filesystem::create_directory(directory.Path / "base"));
    REQUIRE(std::filesystem::create_directory(directory.Path / "overrides"));
    for (uint64 spawn = 902000; spawn < 902004; ++spawn)
        directory.Write("base/" + std::to_string(spawn) + ".json", AppearanceJson(spawn));
    directory.Write("overrides/902000.json", Replace(AppearanceJson(902000), "\"face\":3", "\"face\":4"));
    directory.Write("overrides/902001.json", "{malformed}");
    directory.Write("overrides/902002.json", Replace(AppearanceJson(902002), "\"face\":3", "\"face\":255"));
    directory.Write("overrides/902003.json", Replace(AppearanceJson(902003), "\"map_id\":725", "\"map_id\":0"));
    directory.Write("overrides/999999.json", AppearanceJson(999999));
    NpcAgentAppearanceCatalog looks;
    auto validator = [](NpcAgentAppearance const& appearance) -> char const*
    {
        if (appearance.SpawnId < 902000 || appearance.SpawnId >= 902045) return "agent not registered";
        NpcAgentAppearanceBinding binding{appearance.SpawnId, 725, appearance.SpawnId, true, true, true, true};
        if (auto const* failure = NpcAgentAppearanceBindingFailure(appearance, &binding)) return failure;
        return appearance.Face == 255 ? "invalid native appearance" : nullptr;
    };
    auto issues = looks.LoadRuntime((directory.Path / "base").string(), validator, (directory.Path / "overrides").string());
    REQUIRE(looks.Size() == 4);
    CHECK(issues.size() == 4);
    CHECK(looks.Get(902000)->Face == 4);
    for (uint64 spawn = 902001; spawn < 902004; ++spawn)
        CHECK(looks.Get(spawn)->Face == 3);
    CHECK_FALSE(looks.Get(999999));
}

TEST_CASE("Visual overrides can replace a full bounded catalog but cannot grow past its capacity", "[AIWorld][NpcAgent][Appearance][Import]")
{
    AppearanceDirectory directory;
    REQUIRE(directory.Created);
    REQUIRE(std::filesystem::create_directory(directory.Path / "base"));
    REQUIRE(std::filesystem::create_directory(directory.Path / "overrides"));
    for (uint64 index = 0; index < NpcAgentAppearanceCatalog::MaxAppearances; ++index)
        directory.Write("base/" + std::to_string(902000 + index) + ".json", AppearanceJson(902000 + index));
    directory.Write("overrides/902000.json", Replace(AppearanceJson(902000), "\"face\":3", "\"face\":4"));
    directory.Write("overrides/999999.json", AppearanceJson(999999));
    NpcAgentAppearanceCatalog looks;
    auto issues = looks.LoadRuntime((directory.Path / "base").string(), {}, (directory.Path / "overrides").string());
    CHECK(looks.Size() == NpcAgentAppearanceCatalog::MaxAppearances);
    CHECK(looks.Get(902000)->Face == 4);
    CHECK_FALSE(looks.Get(999999));
    REQUIRE(issues.size() == 1);
    CHECK(issues.front().Identity == 999999);
}

TEST_CASE("Actual native visual fields detect same GUID respawn resets and emptied weapon slots", "[AIWorld][NpcAgent][Appearance][Lifecycle]")
{
    NpcAgentAppearance appearance;
    REQUIRE(ParseNpcAgentAppearance(AppearanceJson(902000,
        R"([{"slot":"main_hand","item_id":25,"display_id":1542}])"), appearance));
    NpcAgentAppearanceVisualState current{1, 0, 49, 49, true, {25, 0, 0}};
    CHECK(NpcAgentAppearanceMatches(appearance, 49, current));
    auto reset = current;
    reset.DisplayId = 123;
    CHECK_FALSE(NpcAgentAppearanceMatches(appearance, 49, reset));
    reset = current; reset.NativeDisplayId = 123;
    CHECK_FALSE(NpcAgentAppearanceMatches(appearance, 49, reset));
    reset = current; reset.MirrorImage = false;
    CHECK_FALSE(NpcAgentAppearanceMatches(appearance, 49, reset));
    reset = current; reset.Weapons[0] = 0;
    CHECK_FALSE(NpcAgentAppearanceMatches(appearance, 49, reset));
    reset = current; reset.Weapons[1] = 25;
    CHECK_FALSE(NpcAgentAppearanceMatches(appearance, 49, reset));
    reset = current; reset.Gender = 1;
    CHECK_FALSE(NpcAgentAppearanceMatches(appearance, 49, reset));
    reset = current; reset.Race = 2;
    CHECK_FALSE(NpcAgentAppearanceMatches(appearance, 49, reset));
    CHECK_FALSE(NpcAgentAppearanceMatches(appearance, 0, current));
}

TEST_CASE("Native acceptance receipt roundtrips exact humanoid fields and all fourteen equipment slots", "[AIWorld][NpcAgent][Appearance][Receipt]")
{
    NpcAgentAppearanceCatalog catalog;
    CHECK(BuildNpcAgentAppearanceReceipt(catalog) == "{\"schema_version\":1,\"appearances\":[]}\n");
    AppearanceDirectory directory;
    REQUIRE(directory.Created);
    std::array<std::string_view, 14> slots{"head", "shoulder", "shirt", "chest", "waist", "legs", "feet",
        "wrist", "hands", "back", "tabard", "main_hand", "off_hand", "ranged"};
    std::string gear = "[";
    for (std::size_t index = 0; index < slots.size(); ++index)
    {
        if (index) gear += ',';
        gear += "{\"slot\":\"" + std::string(slots[index]) + "\",\"item_id\":" + std::to_string(100 + index)
            + ",\"display_id\":" + std::to_string(500 + index) + '}';
    }
    gear += ']';
    auto source = Replace(Replace(AppearanceJson(std::numeric_limits<uint64>::max(), gear),
        "\"race\":1", "\"race\":11"), "\"gender\":0", "\"gender\":1");
    directory.Write(std::to_string(std::numeric_limits<uint64>::max()) + ".json", source);
    REQUIRE(catalog.LoadRuntime(directory.Path.string()).empty());
    auto receipt = BuildNpcAgentAppearanceReceipt(catalog);
    std::string prefix = "{\"schema_version\":1,\"appearances\":[", suffix = "]}\n";
    REQUIRE(receipt.substr(0, prefix.size()) == prefix);
    REQUIRE(receipt.substr(receipt.size() - suffix.size()) == suffix);
    NpcAgentAppearance parsed;
    REQUIRE(ParseNpcAgentAppearance(receipt.substr(prefix.size(), receipt.size() - prefix.size() - suffix.size()), parsed));
    CHECK(parsed.SpawnId == std::numeric_limits<uint64>::max());
    CHECK(parsed.MapId == 725);
    CHECK(parsed.Race == 11);
    CHECK(parsed.Gender == 1);
    CHECK(parsed.Class == 1);
    CHECK(parsed.Skin == 2);
    CHECK(parsed.Face == 3);
    CHECK(parsed.HairStyle == 4);
    CHECK(parsed.HairColor == 5);
    CHECK(parsed.FacialHair == 6);
    for (std::size_t index = 0; index < slots.size(); ++index)
    {
        CHECK(parsed.Equipment[index].ItemId == 100 + index);
        CHECK(parsed.Equipment[index].DisplayId == 500 + index);
    }
    CHECK(receipt.find("backstory") == std::string::npos);
    CHECK(receipt.find("personality") == std::string::npos);
}

TEST_CASE("Acceptance receipt omits native-rejected overrides and absent equipment", "[AIWorld][NpcAgent][Appearance][Receipt]")
{
    AppearanceDirectory directory;
    REQUIRE(directory.Created);
    REQUIRE(std::filesystem::create_directory(directory.Path / "base"));
    REQUIRE(std::filesystem::create_directory(directory.Path / "overrides"));
    directory.Write("base/902000.json", AppearanceJson(902000));
    directory.Write("overrides/902000.json", Replace(AppearanceJson(902000), "\"face\":3", "\"face\":255"));
    directory.Write("overrides/902001.json", AppearanceJson(902001));
    NpcAgentAppearanceCatalog catalog;
    auto issues = catalog.LoadRuntime((directory.Path / "base").string(), [](NpcAgentAppearance const& appearance) -> char const*
    {
        if (appearance.SpawnId != 902000) return "agent is not registered";
        return appearance.Face == 255 ? "invalid native appearance" : nullptr;
    }, (directory.Path / "overrides").string());
    REQUIRE(issues.size() == 2);
    REQUIRE(catalog.Size() == 1);
    auto receipt = BuildNpcAgentAppearanceReceipt(catalog);
    CHECK(receipt.find("902001") == std::string::npos);
    CHECK(receipt.find("255") == std::string::npos);
    CHECK(receipt.find("\"equipment\":[]") != std::string::npos);
    CHECK(receipt.find(AppearanceJson(902000)) != std::string::npos);
}
