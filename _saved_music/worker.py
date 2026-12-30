"""Вспомогательный процесс плагина «Сохранённая музыка».

Режимы:
  identify      GUI: показать, что играет, и совпадения в YouTube Music.
  metadata      Напечатать текущую медиасессию Windows в JSON.
  settings      GUI: настройки загрузки (браузер для куков, параметры yt-dlp).
  bootstrap     Установить yt-dlp / ytmusicapi / winrt / tinytag / yt-dlp-ejs и Node.js.
  resolve       Определить текущий трек, найти его в YouTube Music, скачать.
  auto-save     resolve + отправка в «Избранное» + account.saveMusic (Telethon).
  login         Авторизовать сессию Telethon для auto-save.
"""

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AyuSavedMusic"
CONFIG = STATE / "telegram.json"
SETTINGS = STATE / "config.json"
REQUIREMENTS = HERE / "requirements.txt"
LOG_FILE = STATE / "background.log"
AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".flac": "audio/flac",
}
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Варианты браузера для --cookies-from-browser: (значение в config.json, подпись в UI).
BROWSERS = (
    ("firefox", "Firefox"),
    ("chrome", "Chrome"),
    ("edge", "Edge"),
    ("none", "Без куков"),
)
DEFAULT_BROWSER = "firefox"

# Node.js нужен yt-dlp для решения JavaScript-задач YouTube.
NODE_VERSION = "v22.22.3"
NODE_ARCHIVE = "node-{0}-win-x64.zip".format(NODE_VERSION)
NODE_BASE = "https://nodejs.org/dist/{0}".format(NODE_VERSION)

REQUIRED_IMPORTS = {
    "yt_dlp": "yt-dlp",
    "ytmusicapi": "ytmusicapi",
    "winrt.windows.media.control": "winrt-Windows.Media.Control",
    "tinytag": "tinytag",
    "yt_dlp_ejs": "yt-dlp-ejs",
}


class NoPlayingTrack(RuntimeError):
    pass


def log_background(message, error=False):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as file:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            file.write("{0} {1} {2}\n".format(
                stamp, "ERROR" if error else "INFO", message))
    except OSError:
        pass
    if error:
        try:
            print(message, file=sys.stderr)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Настройки плагина (config.json)
# ---------------------------------------------------------------------------

def plugin_settings():
    try:
        data = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_plugin_settings(data):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def cookie_browser():
    override = os.environ.get("AYU_SAVED_MUSIC_BROWSER")
    value = override
    if value is None:
        data = plugin_settings()
        value = data.get("cookies_from_browser", data.get("browser"))
    if value is None:
        value = DEFAULT_BROWSER
    value = str(value).strip().lower()
    if value in ("", "none", "off", "false", "no"):
        return None
    return value


def split_extra_args(value):
    """Разбирает строку с дополнительными аргументами yt-dlp (как в командной строке)."""
    args = []
    current = []
    quote = None
    for char in value:
        if quote is not None:
            if char == quote:
                quote = None
            else:
                current.append(char)
        elif char in ("\"", "'"):
            quote = char
        elif char.isspace():
            if current:
                args.append("".join(current))
                current = []
        else:
            current.append(char)
    if current:
        args.append("".join(current))
    return args


def extra_ytdlp_args():
    override = os.environ.get("AYU_SAVED_MUSIC_YTDLP_ARGS")
    if override is not None:
        value = override
    else:
        value = plugin_settings().get("yt_dlp_extra_args", "")
    return split_extra_args(str(value or ""))


# ---------------------------------------------------------------------------
# Управление зависимостями: yt-dlp (и остальные пакеты) + Node.js
# ---------------------------------------------------------------------------

def missing_imports():
    missing = []
    for name, package in REQUIRED_IMPORTS.items():
        try:
            found = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            missing.append(package)
    return missing


def has_import(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def ensure_python_packages(upgrade=False):
    missing = missing_imports()
    if not missing and not upgrade:
        return
    if not REQUIREMENTS.is_file():
        raise RuntimeError("Не найден файл {0}".format(REQUIREMENTS))
    command = [
        sys.executable, "-m", "pip", "install",
        "--disable-pip-version-check", "--no-input",
    ]
    if upgrade:
        command.append("--upgrade")
    command += ["-r", str(REQUIREMENTS)]
    log_background("Установка зависимостей Python: {0}".format(
        ", ".join(missing) if missing else "обновление"))
    result = subprocess.run(
        command, capture_output=True, encoding="utf-8", errors="replace",
        timeout=900, creationflags=CREATE_NO_WINDOW,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    if result.returncode:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        raise RuntimeError(
            "pip install завершился с ошибкой: " + (" | ".join(lines[-5:]) or "неизвестная ошибка"))
    still_missing = missing_imports()
    if still_missing:
        raise RuntimeError(
            "После установки всё ещё не хватает пакетов: " + ", ".join(still_missing))
    log_background("Зависимости Python готовы.")


def find_node():
    override = os.environ.get("AYU_SAVED_MUSIC_NODE")
    if override and Path(override).is_file():
        return Path(override)
    for name in ("node", "node.exe"):
        found = shutil.which(name)
        if found and Path(found).is_file():
            return Path(found)
    candidates = [STATE / "node" / "node.exe"]
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        candidates.append(Path(program_files) / "nodejs" / "node.exe")
    candidates.append(Path("C:/Program Files/nodejs/node.exe"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _urlopen_binary(url, destination, timeout):
    request = urllib.request.Request(
        url, headers={"User-Agent": "AyuSavedMusic/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        with open(destination, "wb") as file:
            shutil.copyfileobj(response, file)


def ensure_node():
    node = find_node()
    if node:
        return node
    target = STATE / "node"
    target.mkdir(parents=True, exist_ok=True)
    log_background("Node.js не найден. Скачивание {0}...".format(NODE_VERSION))
    checksum_file = target / "SHASUMS256.txt"
    archive = target / (NODE_ARCHIVE + ".part")
    try:
        _urlopen_binary(NODE_BASE + "/SHASUMS256.txt", checksum_file, timeout=60)
        expected = None
        for line in checksum_file.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == NODE_ARCHIVE:
                expected = parts[0].lower()
        if not expected:
            raise RuntimeError("Не найдена контрольная сумма Node.js.")
        _urlopen_binary(NODE_BASE + "/" + NODE_ARCHIVE, archive, timeout=180)
        digest = hashlib.sha256()
        with open(archive, "rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest().lower() != expected:
            raise RuntimeError("Контрольная сумма архива Node.js не совпала.")
        extract_root = STATE / "node-extract"
        if extract_root.exists():
            shutil.rmtree(extract_root, ignore_errors=True)
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(extract_root)
        inner = next(extract_root.glob("node-*-win-x64"), None)
        if inner is None:
            raise RuntimeError("Неожиданная структура архива Node.js.")
        for item in inner.iterdir():
            destination = target / item.name
            if destination.exists():
                if destination.is_dir():
                    shutil.rmtree(destination, ignore_errors=True)
                else:
                    destination.unlink()
            shutil.move(str(item), str(destination))
        shutil.rmtree(extract_root, ignore_errors=True)
        node = target / "node.exe"
        if not node.is_file():
            raise RuntimeError("Не удалось распаковать Node.js.")
        log_background("Node.js установлен в {0}".format(target))
        return node
    finally:
        if archive.exists():
            archive.unlink()


def js_runtime_args():
    node = ensure_node()
    args = ["--js-runtimes", "node:{0}".format(node.parent)]
    if not has_import("yt_dlp_ejs"):
        args += ["--remote-components", "ejs:github"]
    return args


def bootstrap(upgrade=False):
    ensure_python_packages(upgrade=upgrade)
    node = ensure_node()
    log_background("Установка зависимостей завершена. Node.js: {0}; Python: {1}".format(
        node, sys.executable))


# ---------------------------------------------------------------------------
# «Что сейчас играет» через Windows SMTC (WinRT)
# ---------------------------------------------------------------------------

async def now_playing():
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as Manager,
    )
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
    )

    manager = await Manager.request_async()
    current = manager.get_current_session()
    sessions = manager.get_sessions()
    try:
        if current and current.get_playback_info().playback_status == Status.PLAYING:
            sessions = [current]
    except OSError:
        pass

    tracks = []
    for session in sessions:
        if session is None:
            continue
        try:
            if session.get_playback_info().playback_status != Status.PLAYING:
                continue
            props = await session.try_get_media_properties_async()
            if props and props.title.strip():
                tracks.append((props.title.strip(), (props.artist or "").strip()))
        except OSError:
            continue
    if len(tracks) != 1:
        raise NoPlayingTrack("Включите один трек, который отображается в медиаэлементах Windows.")
    return tracks[0]


def playing_track():
    # Отладочный хук: AYU_SAVED_MUSIC_TRACK="Название|Исполнитель" обходит WinRT.
    override = os.environ.get("AYU_SAVED_MUSIC_TRACK")
    if override is not None:
        title, _, artist = override.partition("|")
        return (title.strip(), artist.strip()) if title.strip() else None
    try:
        return asyncio.run(asyncio.wait_for(now_playing(), timeout=10))
    except NoPlayingTrack:
        return None


def track_key(track):
    return hashlib.sha256(
        json.dumps(list(track), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# Поиск в YouTube Music
# ---------------------------------------------------------------------------

def normalized(value):
    return " ".join(re.findall(
        r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def search_track(title, artist):
    from ytmusicapi import YTMusic

    clean_title, suffix_count = re.subn(
        r"\s*[\[(](?:official (?:music )?video|official audio|lyrics? video)[\])]\s*$",
        "", title, flags=re.IGNORECASE,
    )
    title_key = normalized(clean_title)
    artist_key = normalized(artist)
    title_parts = re.split(r"\s+[-–—]\s+", clean_title, maxsplit=1)
    already_credited = len(title_parts) == 2 and (
        artist_key.removesuffix("vevo").strip() == normalized(title_parts[0])
    )
    query = clean_title if already_credited else " ".join(
        filter(None, (artist, clean_title)))
    client = YTMusic()
    categories = ("videos", "songs") if suffix_count else ("songs", "videos")
    candidates = {}
    for category in categories:
        for result in client.search(query, filter=category, limit=10):
            video_id = result.get("videoId") or ""
            name = result.get("title") or ""
            artists = [
                entry["name"] for entry in result.get("artists") or []
                if entry.get("name")
            ]
            if not (VIDEO_ID.fullmatch(video_id) and name):
                continue
            credits = [*artists, " ".join(artists)]
            title_matches = title_key == normalized(name)
            artist_matches = artist_key in {
                normalized(value) for value in credits if value}
            combined_matches = title_key in {
                normalized("{0} {1}".format(credit, name))
                for credit in credits if credit
            }
            rank = 2 if (title_matches and artist_matches) or combined_matches else int(title_matches)
            if normalized(title) == normalized(name) and artist_matches:
                rank = 3
            if rank and (video_id not in candidates or rank > candidates[video_id][0]):
                candidates[video_id] = (rank, name, ", ".join(artists), video_id)
    return sorted(candidates.values(), key=lambda item: -item[0])[:5]


# ---------------------------------------------------------------------------
# Скачивание через yt-dlp
# ---------------------------------------------------------------------------

def _run_ytdlp(url, output_dir, browser):
    command = [
        sys.executable, "-m", "yt_dlp",
        "--ignore-config", "--no-cache-dir", "--no-playlist",
        "--format", "bestaudio[ext=m4a]/bestaudio[ext=mp4]",
        "--windows-filenames", "--max-filesize", "100M", "--socket-timeout", "15",
    ]
    command += js_runtime_args()
    if browser:
        command += ["--cookies-from-browser", browser]
    extra = extra_ytdlp_args()
    if extra:
        command += extra
    command += [
        "--paths", str(output_dir),
        "--output", "%(title).100B [%(id)s].%(ext)s",
        "--print-json", "--", url,
    ]
    return subprocess.run(
        command, capture_output=True, encoding="utf-8", errors="replace",
        timeout=300, creationflags=CREATE_NO_WINDOW,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def _parse_ytdlp_info(stdout):
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return {}


def _clean_artist(value):
    value = (value or "").strip()
    for suffix in (" - Topic", " - Official", " - Vevo", "VEVO"):
        if value.endswith(suffix):
            value = value[:-len(suffix)].strip()
    return value


def download_track(video_id, output_dir, log=True):
    if not VIDEO_ID.fullmatch(video_id):
        raise RuntimeError("Некорректный ID видео YouTube: {0}".format(video_id))
    url = "https://www.youtube.com/watch?v={0}".format(video_id)
    browser = cookie_browser()
    extra = extra_ytdlp_args()
    if log:
        log_background("Скачивание {0} через yt-dlp (куки: {1}{2}).".format(
            video_id, browser or "нет",
            ", доп. параметров: {0}".format(len(extra)) if extra else ""))
    result = _run_ytdlp(url, output_dir, browser)
    if result.returncode and browser:
        # Куки браузера могут быть недоступны (браузер закрыт, профиль перемещён,
        # хранилище ключей заблокировано) или YouTube их отклоняет — пробуем без них.
        if log:
            lines = (result.stderr or result.stdout or "").strip().splitlines()
            log_background("yt-dlp с куками {0} не сработал ({1}); повтор без куков.".format(
                browser, lines[-1] if lines else "неизвестная ошибка"))
        result = _run_ytdlp(url, output_dir, None)
    if result.returncode:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        raise RuntimeError(
            "yt-dlp завершился с ошибкой: " + (" | ".join(lines[-3:]) or "неизвестная ошибка"))
    files = [
        path for path in output_dir.iterdir()
        if path.is_file() and path.suffix.lower() in AUDIO_TYPES
    ]
    if len(files) != 1:
        raise RuntimeError("yt-dlp не создал ровно один аудиофайл.")
    audio = files[0]
    if not 0 < audio.stat().st_size <= 100 * 1024 * 1024:
        raise RuntimeError("Скачанный файл вне допустимого размера (до 100 МиБ).")
    info = _parse_ytdlp_info(result.stdout)
    title = (info.get("track") or info.get("title") or "").strip()
    artist = (info.get("artist") or info.get("creator")
              or ", ".join(info.get("artists") or [])
              or _clean_artist(info.get("uploader") or info.get("channel"))).strip()
    if not artist:
        artist = _clean_artist(info.get("uploader") or info.get("channel"))
    duration = info.get("duration")
    if not duration:
        from tinytag import TinyTag
        duration = TinyTag.get(str(audio)).duration
    return audio, {
        "title": title,
        "artist": artist,
        "duration": float(duration or 0),
    }


# ---------------------------------------------------------------------------
# Обработка текущего трека: определить -> найти -> скачать
# ---------------------------------------------------------------------------

def write_result(output_dir, result):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "track.json").write_text(
        json.dumps(result, ensure_ascii=False), encoding="utf-8")


def resolve(output_dir, previous="", force=False):
    output_dir = Path(output_dir)
    track = playing_track()
    if not track:
        write_result(output_dir, {"status": "idle"})
        return None
    title, artist = track
    key = track_key(track)
    if not force and key == previous:
        write_result(output_dir, {
            "status": "same", "key": key, "title": title, "artist": artist,
        })
        return None

    log_background("Сейчас играет: {0} — {1}".format(title, artist))
    matches = search_track(title, artist)
    if not matches:
        log_background("В YouTube Music нет совпадений для: {0} — {1}".format(title, artist))
        write_result(output_dir, {
            "status": "not_found", "key": key, "title": title, "artist": artist,
        })
        return {"status": "not_found", "key": key, "title": title, "artist": artist}

    rank, match_title, match_credit, video_id = matches[0]
    log_background("Совпадение: {0} — {1} [{2}]".format(match_title, match_credit, video_id))
    audio, info = download_track(video_id, output_dir)
    if playing_track() != track:
        log_background("Трек сменился во время скачивания; {0} отбрасывается.".format(video_id))
        audio.unlink(missing_ok=True)
        result = {"status": "changed", "key": key, "title": title, "artist": artist}
        write_result(output_dir, result)
        return result

    result = {
        "status": "ok",
        "key": key,
        "title": info["title"] or match_title or title,
        "artist": info["artist"] or match_credit or artist,
        "detected_title": title,
        "detected_artist": artist,
        "video_id": video_id,
        "file": audio.name,
        "duration": info["duration"],
    }
    write_result(output_dir, result)
    log_background("Скачано: {0} — {1} ({2:.1f} с)".format(
        result["title"], result["artist"], result["duration"]))
    return result


# ---------------------------------------------------------------------------
# Отправка в Telegram (сессия Telethon, для Python-варианта плагина)
# ---------------------------------------------------------------------------

def telegram_config():
    if not CONFIG.is_file():
        return None
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        return int(config["api_id"]), str(config["api_hash"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def telegram_ready(account):
    return telegram_config() is not None and (STATE / "{0}.session".format(account)).is_file()


def telegram_client(account):
    from telethon import TelegramClient

    config = telegram_config()
    if config is None:
        raise RuntimeError(
            "Укажите api_id и api_hash в {0} и выполните login --account {1}.".format(
                CONFIG, account))
    return TelegramClient(
        str(STATE / str(account)), config[0], config[1],
        flood_sleep_threshold=0, request_retries=0,
    )


async def verify_account(client, account):
    me = await client.get_me()
    if not me or me.id != account:
        raise RuntimeError(
            "Авторизуйте аккаунт Telegram с ID {0}.".format(account))


async def login(account):
    client = telegram_client(account)
    try:
        await client.start()
        await verify_account(client, account)
        print("Авторизация Telegram для аккаунта {0} подтверждена.".format(account))
    finally:
        await client.disconnect()


async def save_audio(path, account, title=None, artist=None, duration=None):
    from telethon import functions, types, utils
    from tinytag import TinyTag

    mime = AUDIO_TYPES.get(path.suffix.lower())
    if not mime or path.stat().st_size == 0:
        raise RuntimeError("Нужен непустой аудиофайл MP3, M4A или FLAC.")
    tags = TinyTag.get(str(path))
    seconds = duration or tags.duration
    if not seconds:
        raise RuntimeError("Не удалось прочитать длительность аудио.")
    client = telegram_client(account)
    await client.connect()
    try:
        await verify_account(client, account)
        message = await client.send_file(
            types.InputPeerSelf(), str(path), mime_type=mime,
            supports_streaming=True,
            attributes=[
                types.DocumentAttributeFilename(path.name),
                types.DocumentAttributeAudio(
                    duration=max(1, round(seconds)),
                    title=title or tags.title or path.stem,
                    performer=artist or tags.artist or "",
                ),
            ],
        )
        try:
            if not message or not message.document:
                raise RuntimeError("Telegram не вернул аудиодокумент.")
            result = await client(functions.account.SaveMusicRequest(
                id=utils.get_input_document(message.document)
            ))
            if result is not True:
                raise RuntimeError("Telegram не подтвердил обновление профиля.")
        except Exception as error:
            raise RuntimeError(
                "Аудио отправлено в «Избранное». Не удалось добавить в профиль: {0}".format(error)
            ) from error
        return message.id
    finally:
        await client.disconnect()


def auto_save(account, output_dir, previous="", force=False):
    output_dir = Path(output_dir)
    try:
        result = resolve(output_dir, previous, force)
    except Exception as error:
        log_background("Не удалось обработать трек: {0}".format(error), error=True)
        return 1
    if not result or result.get("status") != "ok":
        return 0
    path = output_dir / result["file"]
    try:
        asyncio.run(asyncio.wait_for(
            save_audio(path, account, result["title"], result["artist"], result.get("duration")),
            timeout=240,
        ))
    except Exception as error:
        log_background("Не удалось отправить {0} — {1}: {2}".format(
            result["title"], result["artist"], error), error=True)
        return 1
    result["status"] = "saved"
    write_result(output_dir, result)
    log_background("Сохранено в профиль: {0} — {1} [{2}]".format(
        result["title"], result["artist"], result["video_id"]))
    return 0


# ---------------------------------------------------------------------------
# GUI через tkinter
# ---------------------------------------------------------------------------

def identify_gui():
    from tkinter import Tk, messagebox

    root = Tk()
    root.withdraw()
    try:
        ensure_python_packages()
        title, artist = asyncio.run(now_playing())
        results = search_track(title, artist)
        rows = [
            "{0} — {1} [{2}]".format(name, credit, video_id)
            for _, name, credit, video_id in results
        ]
        messagebox.showinfo("YouTube Music", "\n".join(
            ["{0} — {1}".format(title, artist).strip(" —"), "", *(rows or ["Ничего не найдено."])]
        ), parent=root)
    except Exception as error:
        messagebox.showerror("Сохранённая музыка", str(error), parent=root)
        return 1
    finally:
        root.destroy()
    return 0


def settings_gui():
    from tkinter import Tk, END, Text
    from tkinter import ttk, messagebox

    current = plugin_settings()
    browser_value = str(current.get("cookies_from_browser",
                                    current.get("browser", DEFAULT_BROWSER)) or "").strip().lower()
    values = [value for value, _ in BROWSERS]
    labels = [label for _, label in BROWSERS]

    root = Tk()
    root.title("Сохранённая музыка — настройки загрузки")
    root.resizable(False, False)
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass

    frame = ttk.Frame(root, padding=12)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Браузер для куков:").pack(anchor="w")
    combo = ttk.Combobox(frame, values=labels, state="readonly", width=44)
    combo.current(values.index(browser_value) if browser_value in values else 0)
    combo.pack(anchor="w", pady=(2, 10))
    ttk.Label(frame, text="Дополнительные параметры yt-dlp:").pack(anchor="w")
    text = Text(frame, height=5, width=60, wrap="word")
    text.insert("1.0", str(current.get("yt_dlp_extra_args", "") or ""))
    text.pack(anchor="w", pady=(2, 4))
    ttk.Label(
        frame,
        text="Например: --proxy http://127.0.0.1:8080 или --cookies cookies.txt",
        foreground="#777777",
    ).pack(anchor="w", pady=(0, 10))

    buttons = ttk.Frame(frame)
    buttons.pack(anchor="e")

    def save():
        data = plugin_settings()
        data.pop("browser", None)
        data["cookies_from_browser"] = values[combo.current()]
        data["yt_dlp_extra_args"] = text.get("1.0", END).strip()
        try:
            save_plugin_settings(data)
        except OSError as error:
            messagebox.showerror("Сохранённая музыка", str(error), parent=root)
            return
        log_background("Настройки сохранены: браузер={0}, доп. параметров yt-dlp={1}".format(
            values[combo.current()], len(extra_ytdlp_args())))
        root.destroy()

    ttk.Button(buttons, text="Сохранить", command=save).pack(side="left", padx=(0, 6))
    ttk.Button(buttons, text="Отмена", command=root.destroy).pack(side="left")
    root.mainloop()
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "mode",
        choices=["identify", "metadata", "settings", "login", "bootstrap", "resolve", "auto-save"],
    )
    parser.add_argument("--account", type=int)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--previous", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--upgrade", action="store_true")
    args = parser.parse_args()

    if args.mode in {"resolve", "auto-save"} and args.output_dir is None:
        parser.error("--output-dir is required")
    if args.mode in {"login", "auto-save"} and (args.account is None or args.account <= 0):
        parser.error("--account must be the positive Telegram user ID")

    if args.mode == "identify":
        return identify_gui()
    if args.mode == "settings":
        return settings_gui()

    try:
        if args.mode == "bootstrap":
            bootstrap(upgrade=args.upgrade)
            return 0
        if args.mode == "login":
            asyncio.run(login(args.account))
            return 0

        if args.mode == "metadata":
            ensure_python_packages()
            print(json.dumps(asyncio.run(now_playing())))
            return 0

        if args.mode == "resolve":
            ensure_python_packages()
            try:
                resolve(args.output_dir, args.previous, force=args.force)
            except Exception as error:
                result = {"status": "error", "message": str(error)}
                try:
                    write_result(args.output_dir, result)
                except OSError:
                    pass
                log_background("Не удалось обработать трек: {0}".format(error), error=True)
                return 1
            return 0

        # auto-save
        ensure_python_packages()
        return auto_save(args.account, args.output_dir, args.previous, force=args.force)
    except Exception as error:
        log_background("{0}: {1}".format(type(error).__name__, error), error=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
