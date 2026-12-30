#pragma once

#include <cstddef>
#include <cstdint>
#include <functional>

// Layout from M:/ayu/tdesktop/Telegram/SourceFiles/AyuPlugin.h.
// GUI and history headers are intentionally unnecessary for these two exports.
using ExAddToQueue = void (*)(const std::function<void()> &);

struct MemData {
    std::uintptr_t applicationAddr;
    std::uintptr_t activeUserPtr;
    std::uintptr_t activeSessionPtr;
    ExAddToQueue addToQueue;
};

struct AyuPlugin {
    wchar_t name[128];
    wchar_t description[255];
    wchar_t moduleName[128];
    MemData memData;
};

static_assert(sizeof(void*) == 8 && sizeof(wchar_t) == 2);
static_assert(offsetof(AyuPlugin, memData) == 1024);
static_assert(sizeof(AyuPlugin) == 1056);

#define PLUGIN_EXPORT extern "C" __declspec(dllexport)
