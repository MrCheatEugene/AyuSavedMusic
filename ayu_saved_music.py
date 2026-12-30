"""Сохранённая музыка (Python-вариант плагина).

Следит за тем, что играет в Windows, находит трек в YouTube Music, скачивает
его через yt-dlp и добавляет в музыку профиля через Telethon
(``account.saveMusic``). Зависимости (yt-dlp, ytmusicapi, winrt, tinytag,
yt-dlp-ejs, Telethon и Node.js) устанавливаются автоматически при первом
запуске.
"""

from pathlib import Path
import ctypes
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STATE = Path(os.environ["LOCALAPPDATA"]) / "AyuSavedMusic"
CONFIG_FILE = STATE / "config.json"

BROWSERS = (
    ("firefox", "Firefox"),
    ("chrome", "Chrome"),
    ("edge", "Edge"),
    ("none", "Без куков"),
)

_context = None
_worker = None
_auto_worker = None
_auto_directory = None
_auto_account = None
_last_track = ""
_bootstrap_at = 0.0
_hinted = set()

internalSetup = None
doReturnIsOnline = None
doFilterHistoryItem = None
doExcludeDeleted = None
handleHIConstruct = None
doPreProcessMessage = None
doDrawPopup = None
handleRpEvent = None
handleMTPRequest = None
proxyMTPRequest = None
handleMTPResponse = None
proxyMTPResponse = None


def plugin_info():
    return {
        "name": "Сохранённая музыка (Python)",
        "description": "Автоматически сохраняет трек, играющий в Windows, в музыку профиля.",
        "moduleName": "ayu_saved_music.py",
    }


def memData(context):
    global _context
    _context = context


def message(text, error=False):
    ctypes.windll.user32.MessageBoxW(None, str(text), "Сохранённая музыка", 0x10 if error else 0x40)


def notify_background(text):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(STATE / "background.log", "a", encoding="utf-8") as file:
            file.write("{0} INFO [plugin] {1}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), text))
    except OSError:
        pass


def helper_folder():
    return Path(__file__).resolve().with_name("_saved_music")


def venv_python():
    return helper_folder() / ".venv" / "Scripts" / "pythonw.exe"


def state_file(account, suffix):
    return STATE / "{0}.{1}".format(account, suffix)


# ---------------------------------------------------------------------------
# Настройки загрузки: config.json (браузер для куков и доп. параметры yt-dlp)
# ---------------------------------------------------------------------------

def read_config():
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_config(data):
    STATE.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def current_browser_value():
    data = read_config()
    value = str(data.get("cookies_from_browser", data.get("browser", "firefox")) or "").strip().lower()
    return value if value else "firefox"


def set_browser(index):
    data = read_config()
    data.pop("browser", None)
    data["cookies_from_browser"] = BROWSERS[index][0]
    try:
        write_config(data)
    except OSError as error:
        message("Не удалось сохранить настройки: {0}".format(error), True)


def python_launcher():
    for candidate in ("py", "python", "python3"):
        found = shutil.which(candidate)
        if found:
            return [found] + (["-3.11"] if candidate == "py" else [])
    return None


def ensure_helper(show_message=False):
    """Возвращает путь к pythonw, когда окружение готово; иначе запускает установку."""
    global _bootstrap_at
    python = venv_python()
    folder = helper_folder()
    if python.is_file() and (folder / "worker.py").is_file():
        return python
    script = folder / "bootstrap.py"
    if not script.is_file():
        if show_message:
            message("Не найдена папка {0}. Скопируйте _saved_music рядом с ayu_saved_music.py.".format(folder), True)
        return None
    now = time.time()
    if now - _bootstrap_at > 120:
        _bootstrap_at = now
        launcher = python_launcher()
        if launcher:
            try:
                subprocess.Popen([*launcher, str(script)], cwd=str(folder), creationflags=CREATE_NO_WINDOW)
                notify_background("Установка зависимостей Python и Node.js для yt-dlp...")
            except OSError as error:
                notify_background("Не удалось запустить установку зависимостей: {0}".format(error))
    if show_message:
        message("Установка зависимостей (yt-dlp, Node.js...). Это может занять пару минут; повторите попытку позже.")
    return None


def load_state(account):
    path = state_file(account, "last_track")
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def store_state(account, key):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        state_file(account, "last_track").write_text(key, encoding="utf-8")
    except OSError:
        pass


def find_result_file(directory):
    try:
        data = json.loads((Path(directory) / "track.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def launch_identify():
    if _worker is not None and _worker.poll() is None:
        return
    python = ensure_helper(show_message=True)
    if python is None:
        return
    folder = helper_folder()
    try:
        args = [str(python), str(folder / "worker.py"), "identify"]
        subprocess.Popen(args, cwd=str(folder))
    except OSError as error:
        message(str(error), True)


def open_settings_dialog():
    python = ensure_helper(show_message=True)
    if python is None:
        return
    folder = helper_folder()
    try:
        subprocess.Popen([
            str(python), str(folder / "worker.py"), "settings",
        ], cwd=str(folder))
    except OSError as error:
        message(str(error), True)


def internalLoop():
    _context.with_context(check_background)
    time.sleep(15)


def check_background(context):
    global _auto_worker, _auto_directory, _auto_account, _last_track
    if _auto_worker is not None:
        if _auto_worker.poll() is None:
            return
        result = find_result_file(_auto_directory.name)
        code = _auto_worker.returncode
        dir_name = _auto_directory
        _auto_directory = _auto_worker = None
        if code == 0 and result and result.get("key") and result.get("status") in ("saved", "not_found", "same"):
            _last_track = result["key"]
            if _auto_account:
                store_state(_auto_account, _last_track)
        dir_name.cleanup()

    # Если рядом установлен C++-плагин, он делает ту же цепочку через MTP-сессию
    # клиента; не дублируем автоматическое сохранение.
    if Path(__file__).resolve().with_name("AyuSavedMusic.dll").is_file():
        return

    session = context.active_session
    if not session or (_worker is not None and _worker.poll() is None):
        return
    account = session.user_id
    if not account:
        return
    if account != _auto_account:
        _auto_account, _last_track = account, load_state(account)

    if not (STATE / "telegram.json").is_file() or not state_file(account, "session").is_file():
        if account not in _hinted:
            _hinted.add(account)
            notify_background(
                "Авторизация Telegram для аккаунта {0} не настроена. Создайте {1} с api_id/api_hash "
                "и один раз выполните worker.py login --account {0}.".format(account, STATE / "telegram.json"))
        return

    python = ensure_helper()
    if python is None:
        return
    folder = helper_folder()
    directory = tempfile.TemporaryDirectory(prefix="AyuSavedMusic-auto-")
    try:
        _auto_worker = subprocess.Popen([
            str(python), str(folder / "worker.py"), "auto-save",
            "--account", str(account),
            "--output-dir", directory.name,
            "--previous={0}".format(_last_track),
        ], cwd=str(folder), creationflags=CREATE_NO_WINDOW)
    except OSError:
        directory.cleanup()
        return
    _auto_directory = directory


def _watch_manual(process, directory):
    try:
        code = process.wait(timeout=360)
        result = find_result_file(directory.name) or {}
        status = result.get("status")
        if code == 0 and status == "saved":
            message("Сохранено в профиль: {0} — {1}".format(result.get("title", ""), result.get("artist", "")))
        elif status == "not_found":
            message("В YouTube Music нет совпадений для: {0} — {1}".format(result.get("title", ""), result.get("artist", "")))
        elif status == "idle":
            message("Сейчас ничего не играет.")
        elif status == "changed":
            message("Трек сменился до сохранения.")
        elif status == "same":
            message("Этот трек уже сохранён.")
        else:
            detail = result.get("message") or "Помощник завершился с кодом {0}. Смотрите background.log.".format(code)
            message("Не удалось сохранить текущий трек: {0}".format(detail), True)
    except Exception as error:
        message("Не удалось сохранить текущий трек: {0}".format(error), True)
    finally:
        directory.cleanup()


def save_for_current_account():
    global _worker
    if _worker is not None and _worker.poll() is None:
        message("Загрузка или отправка уже выполняется.")
        return

    def on_main(context):
        global _worker
        session = context.active_session
        if not session or not session.user_id:
            message("Сначала войдите в AyuGram.", True)
            return
        account = session.user_id
        python = ensure_helper(show_message=True)
        if python is None:
            return
        if not (STATE / "telegram.json").is_file() or not state_file(account, "session").is_file():
            message(
                "Нет авторизации Telegram для аккаунта {0}.\n"
                "Создайте {1} с api_id и api_hash, затем один раз выполните:\n"
                "{2} {3} login --account {0}".format(
                    account, STATE / "telegram.json", python, helper_folder() / "worker.py"), True)
            return
        folder = helper_folder()
        directory = tempfile.TemporaryDirectory(prefix="AyuSavedMusic-manual-")
        try:
            _worker = subprocess.Popen([
                str(python), str(folder / "worker.py"), "auto-save",
                "--account", str(account),
                "--output-dir", directory.name, "--force",
            ], cwd=str(folder), creationflags=CREATE_NO_WINDOW)
        except OSError as error:
            directory.cleanup()
            message(str(error), True)
            return
        threading.Thread(target=_watch_manual, args=(_worker, directory), daemon=True).start()

    _context.with_context(on_main)


def install_dependencies():
    def run():
        folder = helper_folder()
        script = folder / "bootstrap.py"
        launcher = python_launcher()
        if not script.is_file() or not launcher:
            message("Не найдены Python 3.10+ x64 или папка _saved_music.", True)
            return
        result = subprocess.run(
            [*launcher, str(script), "--upgrade"], capture_output=True, text=True,
            errors="replace", timeout=1300, cwd=str(folder), creationflags=CREATE_NO_WINDOW)
        if result.returncode:
            detail = (result.stdout or result.stderr or "").strip().splitlines()
            message("Не удалось установить зависимости: {0}".format(detail[-1] if detail else "смотрите bootstrap.log"), True)
        else:
            message("Зависимости установлены.")
    threading.Thread(target=run, daemon=True).start()


def doDrawGUI(builder, ayu, _plugin):
    builder.add_heading("Сохранённая музыка")
    builder.add_note(
        "Плагин сам определяет трек, который играет в Windows, ищет его в YouTube Music, "
        "скачивает через yt-dlp и добавляет в музыку профиля.")
    builder.add_button("Определить текущий трек в YouTube Music", launch_identify)
    builder.add_button("Сохранить текущий трек в профиль", save_for_current_account)

    builder.add_heading("Загрузка")
    values = [value for value, _ in BROWSERS]
    labels = [label for _, label in BROWSERS]
    browser = current_browser_value()
    initial = values.index(browser) if browser in values else 0
    ayu.add_choice("Браузер для куков", labels, initial, set_browser)
    builder.add_button("Дополнительные параметры yt-dlp…", open_settings_dialog)
    builder.add_button("Установить/обновить зависимости (yt-dlp, Node.js)", install_dependencies)
