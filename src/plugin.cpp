#include "plugin_abi.h"

#include "base/basic_types.h"
#include "base/weak_ptr.h"
#include "scheme.h"
#include <rpl/rpl.h>
#include <crl/crl.h>
#include "ui/text/text.h"
#include "data/data_peer_id.h"
#include "mtproto/mtp_instance.h"

class UserData;
class PeerData;
struct TextWithEntities;
#include "main/main_session.h"
#include "settings/settings_builder.h"

#include <QtCore/QCryptographicHash>
#include <QtCore/QDateTime>
#include <QtCore/QDebug>
#include <QtCore/QDir>
#include <QtCore/QFile>
#include <QtCore/QFileInfo>
#include <QtCore/QJsonDocument>
#include <QtCore/QJsonObject>
#include <QtCore/QRandomGenerator>
#include <QtCore/QStandardPaths>
#include <QtCore/QTemporaryDir>

#include <Windows.h>
#include <propsys.h>
#include <propkey.h>
#include <shobjidl.h>
#include <wrl/client.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <functional>
#include <memory>
#include <thread>
#include <vector>

namespace Settings {
class PLEPlugins;
namespace AyuBuilder { class AyuSectionBuilder; }
}

namespace {

constexpr int kPartSize = 512 * 1024;
constexpr int kSmallFileLimit = 10 * 1024 * 1024;
constexpr DWORD kPollIntervalMs = 15000;
constexpr qint64 kBootstrapCooldownMs = 120000;
constexpr qint64 kMaxAudioSize = 100 * 1024 * 1024;
constexpr unsigned long kProcessWaitMs = 420000;
constexpr unsigned long kBootstrapWaitMs = 1200000;

AyuPlugin plugin{
    L"Сохранённая музыка (C++)",
    L"Автоматически сохраняет трек, играющий в Windows, в музыку профиля.",
    L"AyuSavedMusic.dll",
    {},
};
HMODULE module = nullptr;

// Истина, пока автоматическая цепочка занята (идёт скачивание или отправка).
std::atomic<bool> busy{ false };
std::atomic<bool> installing{ false };
QString lastTrack;
qint64 lastBootstrapAt = 0;

void notify(const QString &message, UINT icon = MB_ICONINFORMATION) {
    MessageBoxW(GetActiveWindow(), message.toStdWString().c_str(), L"Сохранённая музыка", MB_OK | icon);
}

QDir stateFolder() {
    const auto base = qEnvironmentVariable("LOCALAPPDATA");
    if (base.isEmpty()) return QDir();
    QDir dir(base);
    if (!dir.exists(QStringLiteral("AyuSavedMusic"))) {
        dir.mkpath(QStringLiteral("AyuSavedMusic"));
    }
    return QDir(dir.filePath(QStringLiteral("AyuSavedMusic")));
}

QString lastTrackPath(Main::Session *session) {
    const auto folder = stateFolder();
    if (folder.isEmpty() || !session) return {};
    return folder.filePath(QStringLiteral("last_track_%1.txt")
        .arg(qulonglong(session->userId().bare)));
}

QString readLastTrack(Main::Session *session) {
    const auto path = lastTrackPath(session);
    if (path.isEmpty()) return {};
    QFile file(path);
    if (!file.open(QIODevice::ReadOnly)) return {};
    return QString::fromUtf8(file.readAll()).trimmed();
}

void writeLastTrack(Main::Session *session, const QString &key) {
    const auto path = lastTrackPath(session);
    if (path.isEmpty()) return;
    QFile file(path);
    if (file.open(QIODevice::WriteOnly | QIODevice::Truncate)) {
        file.write(key.toUtf8());
    }
}

void logMessage(const QString &message, bool error = false) {
    const auto folder = stateFolder();
    if (!folder.isEmpty()) {
        QFile file(folder.filePath(QStringLiteral("background.log")));
        if (file.open(QIODevice::WriteOnly | QIODevice::Append)) {
            const auto line = QStringLiteral("%1 %2 [cpp] %3\n")
                .arg(QDateTime::currentDateTime().toString(QStringLiteral("yyyy-MM-dd HH:mm:ss")))
                .arg(error ? QStringLiteral("ERROR") : QStringLiteral("INFO"))
                .arg(message);
            file.write(line.toUtf8());
        }
    }
    qWarning().noquote() << "Сохранённая музыка:" << message;
}

// ---------------------------------------------------------------------------
// Настройки загрузки (config.json): браузер для куков и доп. параметры yt-dlp.
// ---------------------------------------------------------------------------

struct PluginConfig {
    QString browser = QStringLiteral("firefox");
    QString extraArgs;
};

PluginConfig pluginConfig;
rpl::variable<QString> browserLabel;
rpl::variable<QString> optionsLabel;

QString configPath() {
    return stateFolder().filePath(QStringLiteral("config.json"));
}

QJsonObject readConfigObject() {
    QFile file(configPath());
    if (!file.open(QIODevice::ReadOnly)) return {};
    return QJsonDocument::fromJson(file.readAll()).object();
}

QString browserDisplayName(const QString &value) {
    const auto normalized = value.trimmed().toLower();
    if (normalized == QStringLiteral("firefox")) return QStringLiteral("Firefox");
    if (normalized == QStringLiteral("chrome")) return QStringLiteral("Chrome");
    if (normalized == QStringLiteral("edge")) return QStringLiteral("Edge");
    if (normalized.isEmpty() || normalized == QStringLiteral("none")) {
        return QStringLiteral("Без куков");
    }
    return value.trimmed();
}

QString optionsDisplayName(const QString &value) {
    const auto simplified = value.simplified();
    return simplified.isEmpty() ? QStringLiteral("не заданы") : simplified;
}

PluginConfig loadPluginConfig() {
    const auto object = readConfigObject();
    PluginConfig result;
    auto browser = object.value(QStringLiteral("cookies_from_browser")).toString().trimmed();
    if (browser.isEmpty()) {
        browser = object.value(QStringLiteral("browser")).toString().trimmed();
    }
    if (!browser.isEmpty()) result.browser = browser.toLower();
    result.extraArgs = object.value(QStringLiteral("yt_dlp_extra_args")).toString().trimmed();
    return result;
}

bool savePluginConfig(const PluginConfig &config) {
    auto object = readConfigObject();
    object.remove(QStringLiteral("browser"));
    object.insert(QStringLiteral("cookies_from_browser"), config.browser);
    object.insert(QStringLiteral("yt_dlp_extra_args"), config.extraArgs);
    QFile file(configPath());
    if (!file.open(QIODevice::WriteOnly | QIODevice::Truncate)) return false;
    return file.write(QJsonDocument(object).toJson(QJsonDocument::Indented)) >= 0;
}

void refreshConfigLabels() {
    browserLabel = browserDisplayName(pluginConfig.browser);
    optionsLabel = optionsDisplayName(pluginConfig.extraArgs);
}

void reloadConfig() {
    pluginConfig = loadPluginConfig();
    refreshConfigLabels();
}

void cycleCookieBrowser() {
    static const QStringList order{
        QStringLiteral("firefox"),
        QStringLiteral("chrome"),
        QStringLiteral("edge"),
        QStringLiteral("none"),
    };
    const auto current = pluginConfig.browser.trimmed().toLower();
    const auto index = order.indexOf(current);
    pluginConfig.browser = order[(index + 1) % order.size()];
    if (!savePluginConfig(pluginConfig)) {
        notify(QStringLiteral("Не удалось сохранить настройки в config.json."), MB_ICONERROR);
    }
    refreshConfigLabels();
    logMessage(QStringLiteral("Браузер для куков: %1").arg(browserDisplayName(pluginConfig.browser)));
}

// Диалог ввода параметров yt-dlp. Собран на Win32, чтобы не зависеть от
// внутренних символов UI-библиотеки клиента (они различаются между сборками).
constexpr int kOptionsEditId = 1001;

struct OptionsDialogState {
    QString value;
    bool accepted = false;
};

void appendWord(std::vector<BYTE> &out, WORD value) {
    out.push_back(BYTE(value & 0xFF));
    out.push_back(BYTE((value >> 8) & 0xFF));
}

void appendDword(std::vector<BYTE> &out, DWORD value) {
    out.push_back(BYTE(value & 0xFF));
    out.push_back(BYTE((value >> 8) & 0xFF));
    out.push_back(BYTE((value >> 16) & 0xFF));
    out.push_back(BYTE((value >> 24) & 0xFF));
}

void appendWideString(std::vector<BYTE> &out, const wchar_t *text) {
    for (; *text; ++text) appendWord(out, WORD(*text));
    appendWord(out, 0);
}

void alignDword(std::vector<BYTE> &out) {
    while (out.size() % 4) out.push_back(0);
}

void appendDialogItem(std::vector<BYTE> &out, DWORD style, DWORD exStyle,
        WORD x, WORD y, WORD width, WORD height, WORD id, WORD classAtom,
        const wchar_t *text) {
    alignDword(out);
    appendDword(out, style);
    appendDword(out, exStyle);
    appendWord(out, x);
    appendWord(out, y);
    appendWord(out, width);
    appendWord(out, height);
    appendWord(out, id);
    appendWord(out, 0xFFFF);
    appendWord(out, classAtom);
    appendWideString(out, text);
    appendWord(out, 0);
}

std::vector<BYTE> makeOptionsDialogTemplate() {
    constexpr WORD kButtonClass = 0x0080;
    constexpr WORD kEditClass = 0x0081;
    constexpr WORD kStaticClass = 0x0082;
    std::vector<BYTE> out;
    appendDword(out, DS_MODALFRAME | DS_SETFONT | DS_CENTER | WS_POPUP | WS_CAPTION | WS_SYSMENU);
    appendDword(out, 0);
    appendWord(out, 5);
    appendWord(out, 0);
    appendWord(out, 0);
    appendWord(out, 280);
    appendWord(out, 104);
    appendWord(out, 0);
    appendWord(out, 0);
    appendWideString(out, L"Параметры yt-dlp");
    appendWord(out, 9);
    appendWideString(out, L"Segoe UI");
    alignDword(out);

    const auto staticStyle = DWORD(WS_CHILD | WS_VISIBLE);
    appendDialogItem(out, staticStyle, 0, 7, 6, 266, 9, 0xFFFF, kStaticClass,
        L"Дополнительные параметры yt-dlp (аргументы командной строки):");
    appendDialogItem(out,
        DWORD(WS_CHILD | WS_VISIBLE | WS_BORDER | WS_VSCROLL | WS_TABSTOP
            | ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN),
        0, 7, 16, 266, 52, kOptionsEditId, kEditClass, L"");
    appendDialogItem(out, staticStyle, 0, 7, 71, 266, 9, 0xFFFF, kStaticClass,
        L"Например: --proxy http://127.0.0.1:8080 или --cookies cookies.txt");
    appendDialogItem(out, DWORD(WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON),
        0, 160, 86, 55, 13, IDOK, kButtonClass, L"Сохранить");
    appendDialogItem(out, DWORD(WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON),
        0, 219, 86, 54, 13, IDCANCEL, kButtonClass, L"Отмена");
    alignDword(out);
    return out;
}

INT_PTR CALLBACK optionsDialogProc(HWND dialog, UINT message, WPARAM wParam, LPARAM lParam) {
    auto state = reinterpret_cast<OptionsDialogState*>(
        GetWindowLongPtrW(dialog, DWLP_USER));
    switch (message) {
    case WM_INITDIALOG:
        state = reinterpret_cast<OptionsDialogState*>(lParam);
        SetWindowLongPtrW(dialog, DWLP_USER, reinterpret_cast<LONG_PTR>(state));
        SetDlgItemTextW(dialog, kOptionsEditId, state->value.toStdWString().c_str());
        SendDlgItemMessageW(dialog, kOptionsEditId, EM_SETLIMITTEXT, 4096, 0);
        SetFocus(GetDlgItem(dialog, kOptionsEditId));
        return FALSE;
    case WM_COMMAND:
        if (LOWORD(wParam) == IDOK) {
            std::wstring buffer(4097, L'\0');
            const auto length = GetDlgItemTextW(
                dialog, kOptionsEditId, buffer.data(), int(buffer.size()));
            state->value = QString::fromWCharArray(buffer.data(), length > 0 ? int(length) : 0).trimmed();
            state->accepted = true;
            EndDialog(dialog, IDOK);
            return TRUE;
        }
        if (LOWORD(wParam) == IDCANCEL) {
            EndDialog(dialog, IDCANCEL);
            return TRUE;
        }
        break;
    case WM_CLOSE:
        EndDialog(dialog, IDCANCEL);
        return TRUE;
    }
    return FALSE;
}

void editYtdlpOptions() {
    OptionsDialogState state{ pluginConfig.extraArgs };
    auto dialogTemplate = makeOptionsDialogTemplate();
    const auto result = DialogBoxIndirectParamW(
        GetModuleHandleW(nullptr),
        reinterpret_cast<LPCDLGTEMPLATEW>(dialogTemplate.data()),
        GetActiveWindow(),
        optionsDialogProc,
        reinterpret_cast<LPARAM>(&state));
    if (result == IDOK && state.accepted) {
        pluginConfig.extraArgs = state.value;
        if (!savePluginConfig(pluginConfig)) {
            notify(QStringLiteral("Не удалось сохранить настройки в config.json."), MB_ICONERROR);
        }
        refreshConfigLabels();
        logMessage(QStringLiteral("Параметры yt-dlp сохранены."));
    }
}

QString quoteArgument(const QString &argument) {
    if (!argument.isEmpty() && !argument.contains(QLatin1Char(' '))
            && !argument.contains(QLatin1Char('\t'))
            && !argument.contains(QLatin1Char('"'))) {
        return argument;
    }
    QString result = QStringLiteral("\"");
    int backslashes = 0;
    for (const auto ch : argument) {
        if (ch == QLatin1Char('\\')) {
            ++backslashes;
        } else if (ch == QLatin1Char('"')) {
            result += QString(backslashes * 2 + 1, QLatin1Char('\\'));
            result += ch;
            backslashes = 0;
        } else {
            if (backslashes) {
                result += QString(backslashes, QLatin1Char('\\'));
                backslashes = 0;
            }
            result += ch;
        }
    }
    result += QString(backslashes * 2, QLatin1Char('\\'));
    result += QLatin1Char('"');
    return result;
}

bool startDetachedProcess(const QString &program, const QStringList &args, const QString &workDir) {
    auto commandLine = quoteArgument(program);
    for (const auto &arg : args) {
        commandLine += QLatin1Char(' ') + quoteArgument(arg);
    }
    auto mutableCommand = commandLine.toStdWString();
    const auto directory = workDir.toStdWString();
    STARTUPINFOW startup{};
    startup.cb = sizeof(startup);
    PROCESS_INFORMATION process{};
    const auto ok = CreateProcessW(
        nullptr,
        mutableCommand.data(),
        nullptr,
        nullptr,
        FALSE,
        DETACHED_PROCESS | CREATE_NO_WINDOW,
        nullptr,
        directory.empty() ? nullptr : directory.c_str(),
        &startup,
        &process);
    if (!ok) return false;
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return true;
}

struct ProcessResult {
    bool started = false;
    bool finished = false;
    int exitCode = -1;
    QByteArray output;
};

// Runs a child process synchronously, merging stdout/stderr. Uses Win32
// directly because the DLL's static Qt copy has no event loop of its own.
ProcessResult runProcess(const QString &program, const QStringList &args,
        const QString &workDir, DWORD timeoutMs) {
    ProcessResult result;
    SECURITY_ATTRIBUTES security{};
    security.nLength = sizeof(security);
    security.bInheritHandle = TRUE;
    HANDLE readEnd = nullptr;
    HANDLE writeEnd = nullptr;
    if (!CreatePipe(&readEnd, &writeEnd, &security, 0)) {
        return result;
    }
    SetHandleInformation(readEnd, HANDLE_FLAG_INHERIT, 0);
    const auto input = CreateFileW(L"NUL", GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE, &security, OPEN_EXISTING, 0, nullptr);

    auto commandLine = quoteArgument(program);
    for (const auto &arg : args) {
        commandLine += QLatin1Char(' ') + quoteArgument(arg);
    }
    auto mutableCommand = commandLine.toStdWString();
    const auto directory = workDir.toStdWString();
    STARTUPINFOW startup{};
    startup.cb = sizeof(startup);
    startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdInput = input;
    startup.hStdOutput = writeEnd;
    startup.hStdError = writeEnd;
    PROCESS_INFORMATION process{};
    const auto ok = CreateProcessW(
        nullptr,
        mutableCommand.data(),
        nullptr,
        nullptr,
        TRUE,
        CREATE_NO_WINDOW,
        nullptr,
        directory.empty() ? nullptr : directory.c_str(),
        &startup,
        &process);
    CloseHandle(writeEnd);
    if (input != INVALID_HANDLE_VALUE) CloseHandle(input);
    if (!ok) {
        CloseHandle(readEnd);
        return result;
    }
    result.started = true;

    QByteArray output;
    std::string data;
    char buffer[8192];
    const auto deadline = GetTickCount64() + timeoutMs;
    while (true) {
        DWORD available = 0;
        if (PeekNamedPipe(readEnd, nullptr, 0, nullptr, &available, nullptr) && available) {
            DWORD read = 0;
            const auto want = std::min<DWORD>(available, DWORD(sizeof(buffer)));
            if (ReadFile(readEnd, buffer, want, &read, nullptr) && read) {
                data.append(buffer, read);
            }
            continue;
        }
        if (WaitForSingleObject(process.hProcess, 20) == WAIT_OBJECT_0) {
            while (PeekNamedPipe(readEnd, nullptr, 0, nullptr, &available, nullptr) && available) {
                DWORD read = 0;
                const auto want = std::min<DWORD>(available, DWORD(sizeof(buffer)));
                if (ReadFile(readEnd, buffer, want, &read, nullptr) && read) {
                    data.append(buffer, read);
                } else {
                    break;
                }
            }
            result.finished = true;
            break;
        }
        if (GetTickCount64() >= deadline) {
            TerminateProcess(process.hProcess, 1);
            break;
        }
    }
    if (result.finished) {
        DWORD code = 0;
        if (GetExitCodeProcess(process.hProcess, &code)) {
            result.exitCode = int(code);
        }
    }
    result.output = QByteArray(data.data(), int(data.size()));
    CloseHandle(readEnd);
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return result;
}

// ---------------------------------------------------------------------------
// Helper layout and dependency bootstrap (yt-dlp, ytmusicapi, winrt, Node.js).
// ---------------------------------------------------------------------------

QDir workerFolder() {
    wchar_t path[32768] = {};
    const auto length = GetModuleFileNameW(module, path, DWORD(std::size(path)));
    if (!length || length >= std::size(path)) {
        return QDir();
    }
    return QDir(QFileInfo(QString::fromWCharArray(path)).absolutePath()
        + QStringLiteral("/_saved_music"));
}

QString workerPython() {
    return workerFolder().filePath(QStringLiteral(".venv/Scripts/pythonw.exe"));
}

QString workerScript() {
    return workerFolder().filePath(QStringLiteral("worker.py"));
}

QString bootstrapScript() {
    return workerFolder().filePath(QStringLiteral("bootstrap.py"));
}

bool helperReady() {
    return QFileInfo::exists(workerPython())
        && QFileInfo::exists(workerScript());
}

QStringList bootstrapCommand() {
    const auto script = bootstrapScript();
    if (!QFileInfo::exists(script)) return {};
    const auto py = QStandardPaths::findExecutable(QStringLiteral("py"));
    if (!py.isEmpty()) return { py, QStringLiteral("-3.11"), script };
    const auto python = QStandardPaths::findExecutable(QStringLiteral("python"));
    if (!python.isEmpty()) return { python, script };
    const auto python3 = QStandardPaths::findExecutable(QStringLiteral("python3"));
    if (!python3.isEmpty()) return { python3, script };
    return {};
}

void startBootstrap(bool upgrade, bool report) {
    if (installing.exchange(true)) {
        if (report) notify(QStringLiteral("Установка зависимостей уже выполняется."));
        return;
    }
    const auto folder = workerFolder();
    if (!QFileInfo::exists(bootstrapScript())) {
        installing = false;
        const auto text = QStringLiteral("Не найдена папка %1 с помощником _saved_music.")
            .arg(folder.absolutePath());
        if (report) notify(text, MB_ICONERROR); else logMessage(text, true);
        return;
    }
    const auto command = bootstrapCommand();
    if (command.isEmpty()) {
        installing = false;
        const auto text = QStringLiteral(
            "Не найден Python 3.10+ x64 (желательно 3.11). Установите его с python.org, "
            "чтобы плагин мог установить зависимости.");
        if (report) notify(text, MB_ICONERROR); else logMessage(text, true);
        return;
    }
    auto args = command.mid(1);
    if (upgrade) args.append(QStringLiteral("--upgrade"));
    if (!report) {
        lastBootstrapAt = QDateTime::currentMSecsSinceEpoch();
        if (!startDetachedProcess(command.front(), args, folder.absolutePath())) {
            installing = false;
            logMessage(QStringLiteral("Не удалось запустить установку зависимостей."), true);
        }
        return;
    }
    std::thread([command, args, folder] {
        const auto run = runProcess(command.front(), args, folder.absolutePath(), kBootstrapWaitMs);
        const auto output = QString::fromLocal8Bit(run.output).trimmed();
        installing = false;
        if (run.started && run.finished && run.exitCode == 0) {
            logMessage(QStringLiteral("Зависимости установлены (yt-dlp, Node.js, пакеты Python)."));
            plugin.memData.addToQueue([] {
                notify(QStringLiteral("Зависимости установлены: yt-dlp, ytmusicapi, Node.js и другие."));
            });
            return;
        }
        const auto lines = output.split(QLatin1Char('\n'), Qt::SkipEmptyParts);
        const auto detail = !run.started
            ? QStringLiteral("Не удалось запустить установщик зависимостей.")
            : !run.finished
                ? QStringLiteral("Установка зависимостей превысила лимит времени.")
                : lines.isEmpty()
                    ? QStringLiteral("Не удалось установить зависимости (код выхода %1).").arg(run.exitCode)
                    : lines.back().trimmed();
        logMessage(detail, true);
        plugin.memData.addToQueue([detail] { notify(detail, MB_ICONERROR); });
    }).detach();
}

void identifyTrack() {
    if (!helperReady()) {
        if (QFileInfo::exists(bootstrapScript())) {
            startBootstrap(false, false);
            notify(QStringLiteral(
                "Идёт установка зависимостей (yt-dlp, Node.js и пакеты Python). "
                "Повторите определение трека после завершения."));
        } else {
            notify(QStringLiteral("Скопируйте папку _saved_music рядом с плагином."),
                MB_ICONERROR);
        }
        return;
    }
    const auto folder = workerFolder();
    if (!startDetachedProcess(
            workerPython(),
            { workerScript(), QStringLiteral("identify") },
            folder.absolutePath())) {
        notify(QStringLiteral("Не удалось запустить помощника _saved_music."), MB_ICONERROR);
    }
}

// ---------------------------------------------------------------------------
// Audio metadata and upload to Saved Messages + account.saveMusic.
// ---------------------------------------------------------------------------

struct AudioInfo {
    QString name;
    QString title;
    QString artist;
    QString mime;
    int seconds = 0;
    QString key;
};

AudioInfo readAudioInfo(const QString &path) {
    const QFileInfo file(path);
    AudioInfo info{file.fileName(), file.completeBaseName(), {}, {}, 0, {}};
    const auto extension = file.suffix().toLower();
    if (extension == QStringLiteral("mp3")) info.mime = QStringLiteral("audio/mpeg");
    if (extension == QStringLiteral("m4a") || extension == QStringLiteral("mp4")) {
        info.mime = QStringLiteral("audio/mp4");
    }
    if (extension == QStringLiteral("flac")) info.mime = QStringLiteral("audio/flac");
    Microsoft::WRL::ComPtr<IPropertyStore> store;
    if (FAILED(SHGetPropertyStoreFromParsingName(path.toStdWString().c_str(), nullptr,
            GPS_DEFAULT, IID_PPV_ARGS(&store)))) {
        return info;
    }
    PROPVARIANT value{};
    if (SUCCEEDED(store->GetValue(PKEY_Media_Duration, &value)) && value.vt == VT_UI8
            && value.uhVal.QuadPart > 0) {
        info.seconds = int(std::clamp(value.uhVal.QuadPart / 10000000ULL, 1ULL, 2147483647ULL));
    }
    PropVariantClear(&value);
    if (SUCCEEDED(store->GetValue(PKEY_Title, &value)) && value.vt == VT_LPWSTR
            && value.pwszVal && *value.pwszVal) {
        info.title = QString::fromWCharArray(value.pwszVal);
    }
    PropVariantClear(&value);
    if (SUCCEEDED(store->GetValue(PKEY_Music_Artist, &value))
            && value.vt == (VT_VECTOR | VT_LPWSTR) && value.calpwstr.cElems
            && value.calpwstr.pElems[0]) {
        info.artist = QString::fromWCharArray(value.calpwstr.pElems[0]);
    }
    PropVariantClear(&value);
    return info;
}

AudioInfo audioInfoFromResult(const QString &path, const QJsonObject &result) {
    auto info = readAudioInfo(path);
    const auto title = result.value(QStringLiteral("title")).toString().trimmed();
    const auto artist = result.value(QStringLiteral("artist")).toString().trimmed();
    if (!title.isEmpty()) info.title = title;
    if (!artist.isEmpty()) info.artist = artist;
    const auto duration = result.value(QStringLiteral("duration")).toDouble();
    if (duration > 0) {
        info.seconds = std::max(1, int(std::lround(duration)));
    }
    info.key = result.value(QStringLiteral("key")).toString();
    return info;
}

class Upload final : public std::enable_shared_from_this<Upload> {
public:
    Upload(Main::Session *session, const QString &path, AudioInfo info,
            std::shared_ptr<QTemporaryDir> temporary, bool automatic,
            std::function<void(bool)> done)
    : _session(session)
    , _mtp(&session->mtp())
    , _temporary(std::move(temporary))
    , _file(path)
    , _info(std::move(info))
    , _automatic(automatic)
    , _done(std::move(done))
    , _fileId(QRandomGenerator::system()->generate64()) {
    }

    void start() {
        if (!_file.open(QIODevice::ReadOnly) || _file.size() <= 0
                || _file.size() > kMaxAudioSize) {
            fail(QStringLiteral("Выберите читаемый аудиофайл размером от 1 байта до 100 МиБ."));
            return;
        }
        _size = _file.size();
        _parts = int((_size + kPartSize - 1) / kPartSize);
        sendPart();
    }

    bool active() const {
        return !_finished && _session.get() && _mtp;
    }

private:
    template <class Result, class Request, class Done>
    void request(const Request &query, Done done) {
        if (!active()) return;
        const auto self = shared_from_this();
        _mtp->sendReq(query, MTP::ResponseHandler{
            [self, done](const MTP::Response &response) {
                if (!self->active()) return true;
                auto from = response.reply.constData();
                const auto end = from + response.reply.size();
                Result result;
                if (!result.read(from, end) || from != end) {
                    self->fail(QStringLiteral("Неожиданный ответ от Telegram."));
                } else {
                    done(*self, result);
                }
                return true;
            },
            [self](const MTP::Error &, const MTP::Response &) {
                if (self->active()) self->fail(QStringLiteral("Telegram отклонил запрос."));
                return true;
            },
        });
    }

    void sendPart() {
        const auto size = std::min<qint64>(kPartSize, _size - qint64(_part) * kPartSize);
        const auto bytes = _file.read(size);
        if (bytes.size() != size || _file.size() != _size) {
            fail(QStringLiteral("Аудиофайл изменился или не читается."));
            return;
        }
        const auto done = [](Upload &upload, const MTPBool &result) {
            if (result.type() != mtpc_boolTrue) {
                upload.fail(QStringLiteral("Telegram не принял часть загружаемого файла."));
            } else if (++upload._part == upload._parts) {
                upload.uploadMedia();
            } else {
                upload.sendPart();
            }
        };
        if (_size > kSmallFileLimit) {
            request<MTPBool>(MTPupload_SaveBigFilePart(
                MTP_long(_fileId), MTP_int(_part), MTP_int(_parts), MTP_bytes(bytes)), done);
        } else {
            _checksum.addData(bytes);
            request<MTPBool>(MTPupload_SaveFilePart(
                MTP_long(_fileId), MTP_int(_part), MTP_bytes(bytes)), done);
        }
    }

    void uploadMedia() {
        _file.close();
        const auto name = MTP_string(_info.name);
        const auto file = (_size > kSmallFileLimit)
            ? MTP_inputFileBig(MTP_long(_fileId), MTP_int(_parts), name)
            : MTP_inputFile(MTP_long(_fileId), MTP_int(_parts), name,
                MTP_string(QString::fromLatin1(_checksum.result().toHex())));
        const auto flags = MTPDdocumentAttributeAudio::Flag::f_title
            | MTPDdocumentAttributeAudio::Flag::f_performer;
        const auto attributes = MTP_vector<MTPDocumentAttribute>(QVector<MTPDocumentAttribute>{
            MTP_documentAttributeFilename(name),
            MTP_documentAttributeAudio(MTP_flags(flags), MTP_int(_info.seconds),
                MTP_string(_info.title), MTP_string(_info.artist), MTPbytes()),
        });
        const auto media = MTP_inputMediaUploadedDocument(MTP_flags(0), file, MTPInputFile(),
            MTP_string(_info.mime), attributes, MTPVector<MTPInputDocument>(),
            MTPInputPhoto(), MTPint(), MTPint());
        request<MTPMessageMedia>(MTPmessages_UploadMedia(
            MTP_flags(0), MTPstring(), MTP_inputPeerSelf(), media),
            [](Upload &upload, const MTPMessageMedia &result) {
                if (result.type() == mtpc_messageMediaDocument) {
                    const auto document = result.c_messageMediaDocument().vdocument();
                    if (document && document->type() == mtpc_document) {
                        const auto &data = document->c_document();
                        upload.sendToSelf(MTP_inputDocument(
                            data.vid(), data.vaccess_hash(), data.vfile_reference()));
                        return;
                    }
                }
                upload.fail(QStringLiteral("Telegram не вернул аудиодокумент."));
            });
    }

    void sendToSelf(const MTPInputDocument &document) {
        const auto media = MTP_inputMediaDocument(
            MTP_flags(0), document, MTPInputPhoto(), MTPint(), MTPint(), MTPstring());
        request<MTPUpdates>(MTPmessages_SendMedia(
            MTP_flags(0), MTP_inputPeerSelf(), MTPInputReplyTo(), media,
            MTPstring(), MTP_long(QRandomGenerator::system()->generate64()),
            MTPReplyMarkup(), MTPVector<MTPMessageEntity>(), MTPint(), MTPint(),
            MTPInputPeer(), MTPInputQuickReplyShortcut(), MTPlong(), MTPlong(),
            MTPSuggestedPost()),
            [document](Upload &upload, const MTPUpdates &) {
                upload._sent = true;
                upload.saveToProfile(document);
            });
    }

    void saveToProfile(const MTPInputDocument &document) {
        request<MTPBool>(MTPaccount_SaveMusic(MTP_flags(0), document, MTPInputDocument()),
            [](Upload &upload, const MTPBool &result) {
                if (result.type() != mtpc_boolTrue) {
                    upload.fail(QStringLiteral("Telegram не подтвердил обновление профиля."));
                    return;
                }
                upload._finished = true;
                if (!upload._automatic) {
                    notify(QStringLiteral("Отправлено в «Избранное» и добавлено в профиль."));
                } else {
                    logMessage(QStringLiteral("Сохранено в профиль: «%1» — «%2».")
                        .arg(upload._info.title, upload._info.artist));
                }
                if (upload._done) upload._done(true);
            });
    }

    void fail(const QString &message) {
        if (_finished) return;
        _finished = true;
        const auto detail = (_sent ? QStringLiteral("Аудио отправлено в «Избранное». ") : QString()) + message;
        if (_automatic) {
            logMessage(detail, true);
        } else {
            notify(detail, MB_ICONERROR);
        }
        if (_done) _done(false);
    }

    base::weak_ptr<Main::Session> _session;
    MTP::Instance *_mtp = nullptr;
    std::shared_ptr<QTemporaryDir> _temporary;
    QFile _file;
    AudioInfo _info;
    bool _automatic;
    std::function<void(bool)> _done;
    QCryptographicHash _checksum{QCryptographicHash::Md5};
    quint64 _fileId;
    qint64 _size = 0;
    int _parts = 0;
    int _part = 0;
    bool _sent = false;
    bool _finished = false;
};

std::weak_ptr<Upload> pending;

bool startUpload(base::weak_ptr<Main::Session> session, const QString &path, AudioInfo info,
        std::shared_ptr<QTemporaryDir> temporary, bool automatic,
        std::function<void(bool)> done) {
    if (path.isEmpty() || !session.get()) return false;
    if (const auto current = pending.lock(); current && current->active()) {
        if (!automatic) notify(QStringLiteral("Загрузка или отправка уже выполняется."));
        return false;
    }
    if (info.mime.isEmpty() || info.seconds <= 0) {
        const auto error = QStringLiteral("Не удалось прочитать длительность этого аудиофайла.");
        if (automatic) {
            logMessage(error, true);
        } else {
            notify(error, MB_ICONERROR);
        }
        return false;
    }
    const auto upload = std::make_shared<Upload>(
        session.get(), path, std::move(info), std::move(temporary), automatic, std::move(done));
    pending = upload;
    upload->start();
    return true;
}

// ---------------------------------------------------------------------------
// Current track pipeline: Windows now-playing -> YouTube Music search ->
// yt-dlp download -> Saved Messages upload -> account.saveMusic.
// ---------------------------------------------------------------------------

QJsonObject readTrackResult(const QString &directory) {
    QFile file(QDir(directory).filePath(QStringLiteral("track.json")));
    if (!file.open(QIODevice::ReadOnly)) return {};
    return QJsonDocument::fromJson(file.readAll()).object();
}

void reportFailure(const QString &text, bool automatic, bool report) {
    if (automatic || !report) {
        logMessage(text, true);
    } else {
        notify(text, MB_ICONERROR);
    }
}

void handleResolveFinished(base::weak_ptr<Main::Session> session,
        std::shared_ptr<QTemporaryDir> temporary, bool automatic,
        int code, const QString &output, bool report) {
    const auto directory = temporary->path();
    const auto result = readTrackResult(directory);
    const auto resultStatus = result.value(QStringLiteral("status")).toString();
    if (resultStatus == QStringLiteral("ok")) {
        const auto file = result.value(QStringLiteral("file")).toString();
        const auto path = QDir(directory).filePath(file);
        if (!file.isEmpty() && QFileInfo::exists(path)) {
            const auto started = startUpload(session, path, audioInfoFromResult(path, result),
                temporary, automatic,
                [session, key = result.value(QStringLiteral("key")).toString()](bool ok) {
                    busy = false;
                    if (ok && !key.isEmpty()) {
                        lastTrack = key;
                        if (auto current = session.get()) {
                            writeLastTrack(current, key);
                        }
                    }
                });
            if (started) return;
            busy = false;
            return;
        }
        busy = false;
        reportFailure(QStringLiteral("Помощник загрузки не вернул аудиофайл."), automatic, report);
        return;
    }
    busy = false;
    if (resultStatus == QStringLiteral("not_found")) {
        const auto title = result.value(QStringLiteral("title")).toString();
        const auto artist = result.value(QStringLiteral("artist")).toString();
        if (automatic) {
            const auto key = result.value(QStringLiteral("key")).toString();
            if (!key.isEmpty()) {
                lastTrack = key;
                if (auto current = session.get()) writeLastTrack(current, key);
            }
            logMessage(QStringLiteral("В YouTube Music нет совпадений для «%1» — «%2».").arg(title, artist));
        } else if (report) {
            notify(QStringLiteral("В YouTube Music нет совпадений для: %1 — %2").arg(title, artist));
        }
        return;
    }
    if (resultStatus == QStringLiteral("idle")) {
        if (!automatic && report) notify(QStringLiteral("Сейчас ничего не играет."));
        return;
    }
    if (resultStatus == QStringLiteral("changed")) {
        if (!automatic && report) {
            notify(QStringLiteral("Трек сменился до сохранения."));
        }
        return;
    }
    if (resultStatus == QStringLiteral("same")) {
        if (!automatic && report) notify(QStringLiteral("Этот трек уже сохранён."));
        return;
    }
    auto detail = result.value(QStringLiteral("message")).toString();
    if (detail.isEmpty()) {
        const auto lines = output.split(QLatin1Char('\n'), Qt::SkipEmptyParts);
        detail = lines.isEmpty()
            ? QStringLiteral("Помощник загрузки завершился с ошибкой (код выхода %1).").arg(code)
            : lines.back().trimmed();
    }
    reportFailure(detail, automatic, report);
}

void resolveCurrentTrack(base::weak_ptr<Main::Session> session, bool automatic, bool report) {
    if (!session.get()) return;
    const auto force = !automatic;
    if (busy.load()) {
        if (!automatic && report) notify(QStringLiteral("Загрузка или отправка уже выполняется."));
        return;
    }
    const auto folder = workerFolder();
    if (!helperReady()) {
        if (automatic) {
            const auto now = QDateTime::currentMSecsSinceEpoch();
            if (QFileInfo::exists(bootstrapScript()) && now - lastBootstrapAt > kBootstrapCooldownMs
                    && !installing.load()) {
                startBootstrap(false, false);
            }
        } else if (QFileInfo::exists(bootstrapScript())) {
            startBootstrap(false, false);
            if (report) {
                notify(QStringLiteral(
                    "Идёт установка зависимостей (yt-dlp, Node.js и пакеты Python). "
                    "Повторите попытку после завершения."));
            }
        } else if (report) {
            notify(QStringLiteral("Скопируйте папку _saved_music рядом с плагином."),
                MB_ICONERROR);
        }
        return;
    }
    auto temporary = std::make_shared<QTemporaryDir>();
    if (!temporary->isValid()) {
        reportFailure(QStringLiteral("Не удалось создать временную папку для скачивания."), automatic, report);
        return;
    }
    busy = true;
    QStringList args{
        workerScript(),
        QStringLiteral("resolve"),
        QStringLiteral("--output-dir"),
        temporary->path(),
    };
    if (force) {
        args.append(QStringLiteral("--force"));
    } else if (!lastTrack.isEmpty()) {
        args.append(QStringLiteral("--previous=") + lastTrack);
    }
    const auto python = workerPython();
    const auto workDir = folder.absolutePath();
    std::thread([session, temporary, automatic, report, python, args, workDir] {
        const auto run = runProcess(python, args, workDir, kProcessWaitMs);
        if (!run.started) {
            busy = false;
            plugin.memData.addToQueue([automatic, report] {
                reportFailure(QStringLiteral("Не удалось запустить помощника _saved_music."),
                    automatic, report);
            });
            return;
        }
        if (!run.finished) {
            busy = false;
            plugin.memData.addToQueue([automatic, report] {
                reportFailure(QStringLiteral("Помощник загрузки превысил лимит времени."), automatic, report);
            });
            return;
        }
        const auto output = QString::fromLocal8Bit(run.output).trimmed();
        const auto code = run.exitCode;
        plugin.memData.addToQueue([session, temporary, automatic, report, code, output] {
            handleResolveFinished(session, temporary, automatic, code, output, report);
        });
    }).detach();
}

} // namespace

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) module = instance;
    return TRUE;
}

PLUGIN_EXPORT AyuPlugin *pluginInfo() {
    return &plugin;
}

PLUGIN_EXPORT void internalSetup() {
    const auto session = base::weak_ptr<Main::Session>(
        reinterpret_cast<Main::Session*>(plugin.memData.activeSessionPtr));
    if (!session.get() || !plugin.memData.addToQueue) return;
    plugin.memData.addToQueue([session] {
        lastTrack = readLastTrack(session.get());
        reloadConfig();
        if (QFileInfo::exists(bootstrapScript()) && !helperReady()) {
            startBootstrap(false, false);
        }
        // В DLL своя статическая копия Qt, поэтому таймеры и сигналы QProcess
        // клиента недоступны. Опрашиваем из обычного потока ОС и передаём работу
        // в главный поток клиента через очередь движка плагинов.
        std::thread([session] {
            while (session.get()) {
                Sleep(kPollIntervalMs);
                if (!session.get()) break;
                plugin.memData.addToQueue([session] {
                    resolveCurrentTrack(session, true, false);
                });
            }
        }).detach();
    });
}

PLUGIN_EXPORT void doDrawGUI(Settings::Builder::SectionBuilder &builder,
        Settings::AyuBuilder::AyuSectionBuilder &, Settings::PLEPlugins *) {
    reloadConfig();
    builder.addSubsectionTitle(rpl::single(QStringLiteral("Сохранённая музыка")));
    builder.addDividerText(rpl::single(QStringLiteral(
        "Плагин сам определяет трек, который играет в Windows, ищет его в YouTube Music, "
        "скачивает через yt-dlp и добавляет в музыку профиля.")));
    builder.addButton({
        .title = rpl::single(QStringLiteral("Определить текущий трек в YouTube Music")),
        .onClick = identifyTrack,
    });
    builder.addButton({
        .title = rpl::single(QStringLiteral("Сохранить текущий трек в профиль")),
        .onClick = [session = base::weak_ptr<Main::Session>(builder.session().get())] {
            resolveCurrentTrack(session, false, true);
        },
    });
    builder.addSubsectionTitle(rpl::single(QStringLiteral("Загрузка")));
    builder.addButton({
        .title = rpl::single(QStringLiteral("Браузер для куков (нажмите, чтобы переключить)")),
        .label = browserLabel.value(),
        .onClick = cycleCookieBrowser,
    });
    builder.addButton({
        .title = rpl::single(QStringLiteral("Параметры yt-dlp…")),
        .label = optionsLabel.value(),
        .onClick = editYtdlpOptions,
    });
    builder.addButton({
        .title = rpl::single(QStringLiteral("Установить/обновить зависимости (yt-dlp, Node.js)")),
        .onClick = [] {
            startBootstrap(true, true);
        },
    });
}
