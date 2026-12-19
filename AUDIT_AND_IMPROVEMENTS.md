# 🔍 Полный аудит кода, архитектуры и системных улучшений (Duo Game & Date Bot)
**Дата аудита:** 15 ноября 2026 г.  
**Исходная версия с багами (коммит):** [`bbb0e03`](https://github.com/rds0645010/duo-game-date/commit/bbb0e03) (`fix: Strip hashtags from description and prevent description duplication in music line`)  
**Версия с исправлением всех багов (коммит):** [`1176e6d`](https://github.com/rds0645010/duo-game-date/commit/1176e6d) (`fix(core): Module isolation, fallback resilience and inline cache unbinding fixes`)  
**Рабочая директория:** `C:\Users\tanki\.gemini\antigravity\scratch\telegram-game-date-bot`  
**Платформа хостинга:** Render Cloud (Free Tier: 512 МБ RAM, Shared vCPU, лимит Telegram Bot API 50 МБ)

---

## 📑 Содержание
1. [Архитектурная схема и взаимосвязи методов](#1-архитектурная-схема-и-взаимосвязи-методов)
2. [Модуль 1: TikTok (Аудит, баги и исправления)](#2-модуль-1-tiktok)
3. [Модуль 2: Instagram / Reels (Аудит, баги и исправления)](#3-модуль-2-instagram--reels)
4. [Модуль 3: YouTube Shorts / Видео (Аудит, баги и исправления)](#4-модуль-3-youtube-shorts--видео)
5. [Модуль 4: Музыка и метаданные треков (Аудит, баги и исправления)](#5-модуль-4-музыка-и-метаданные-треков)
6. [Критический сквозной баг в инлайн-доставке](#6-критический-сквозной-баг-в-инлайн-доставке)
7. [Сводная таблица багов и статус исправления](#7-сводная-таблица-багов-и-статус-исправления)
8. [Стратегические улучшения масштаба (Big Picture Roadmap)](#8-стратегические-улучшения-масштаба-big-picture-roadmap)

---

## 1. Архитектурная схема и взаимосвязи методов

```mermaid
flowchart TD
    User([Пользователь: ЛС / Инлайн / Группа]) --> Bot[bot.py: Dispatcher]
    
    subgraph Routing ["Диспетчеризация и роутинг"]
        Bot --> DP[detect_platform]
        DP --> DVideo[downloader.py: download_video]
        DP --> DInline[bot.py: inline_query_handler]
    end

    subgraph TikTok_Module ["Модуль 1: TikTok (tiktok_service.py)"]
        DVideo --> TT_DL[download_tiktok]
        DInline --> TT_Fast[parse_tiktok_tikwm / parse_tiktok]
        TT_DL --> TT_Parse[parse_tiktok]
        TT_Parse --> TT_Resolve[_resolve_tiktok_shortlink]
        TT_Parse --> TikWM[TikWM API: HD play / images]
        TT_Parse --> SSSTik[_parse_ssstik: fallback]
        TT_Parse --> Tikmate[_parse_tikmate: fallback]
        TT_DL --> TT_Stream[download_file_stream]
    end

    subgraph Instagram_Module ["Модуль 2: Instagram / Reels (instagram_service.py)"]
        DVideo --> IG_DL[download_instagram]
        DInline --> IG_Embed[parse_instagram_embed]
        IG_DL --> IG_Meta[_extract_instagram_metadata_sync]
        IG_DL --> IG_YTDLP[_download_ytdlp_sync]
        IG_DL --> IG_Fallback[_try_download_instagram_embed_media]
    end

    subgraph YouTube_Module ["Модуль 3: YouTube (youtube_service.py)"]
        DVideo --> YT_DL[download_youtube]
        YT_DL --> YT_YTDLP[_download_ytdlp_sync: visionos + WARP]
        YT_DL --> YT_Audio[Audio Fallback: M4A/MP3 при >50MB]
    end

    subgraph Music_Module ["Модуль 4: Музыка (music_service.py)"]
        DVideo --> MU_Spotify[fetch_spotify_metadata]
        MU_Spotify --> MU_Search[search_tracks: ytsearch]
        MU_Search --> MU_Score[score_track_entry: ранжирование]
        MU_Search --> MU_DL[download_track: MP3 + cover]
    end

    subgraph Telegram_Delivery ["Доставка и кэширование"]
        TT_DL --> Cache[(video_cache SQLite)]
        IG_DL --> Cache
        YT_DL --> Cache
        MU_DL --> Cache
        Cache --> Out[Отправка: answer_video / answer_photo / answer_audio / edit_message_media]
    end
```

---

## 2. Модуль 1: TikTok (`tiktok_service.py`)

### Изученные методы и их связи:
- `_resolve_tiktok_shortlink(url, proxy)`: Разворачивает короткие ссылки (`vm.tiktok.com`, `vt.tiktok.com`, `/t/`).
- `_parse_ssstik(url, proxy)`: Резервный парсер через SSSTik (видео без водяного знака, фото-карусели и музыка).
- `_parse_tikmate(url, proxy)`: Резервный парсер через Tikmate API.
- `parse_tiktok(url, proxy, warp_proxy_module)`: Главный парсер TikTok (стратегии Direct -> WARP -> Proxy; TikWM -> SSSTik -> Tikmate).
- `download_file_stream(url, output_path, ...)`: Потоковый скачиватель с чанком 1 МБ и прогресс-баром.
- `download_tiktok(clean_url, output_prefix, ...)`: Конвейер загрузки видео или параллельного скачивания слайдов карусели.

### Выявленные баги и исправления:
1. **Баг TT-1 (Отключение WARP-прокси при скачивании в ЛС):**  
   - *Файл:* [`downloader.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/downloader.py#L784-L792)  
   - *Проблема:* `download_video` вызывал `tiktok_service.download_tiktok(..., warp_proxy_module=None)`. Если IP Render блокировался TikWM, загрузка падала вместо переключения на Cloudflare WARP.  
   - *Исправление в коммите `1176e6d`:* Передан `warp_proxy_module=warp_proxy`.
2. **Баг TT-2 (Дублирующий резолвинг коротких ссылок с задержкой 5.5 сек):**  
   - *Файл:* [`tiktok_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/tiktok_service.py#L357-L425)  
   - *Проблема:* Резолвинг коротких ссылок уже выполнялся на строке 248. Повторный блок делал лишний HTTP-запрос с таймаутами 2.5с и 3с при сетевых сбоях.  
   - *Исправление в коммите `1176e6d`:* Удален избыточный блок повторного разрешения, сократив задержку до минимума.
3. **Баг TT-3 (Пропуск видео-парсинга через SSSTik в цикле стратегий):**  
   - *Файл:* [`tiktok_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/tiktok_service.py#L338)  
   - *Проблема:* `_parse_ssstik` вызывался только при `is_photo_post`. Если TikWM не отдавал видео, SSSTik с WARP-прокси не пробовался для видео.  
   - *Исправление в коммите `1176e6d`:* `_parse_ssstik` вызывается в цикле стратегий и для видео, и для фото.
4. **Баг TT-4 (HTTP 403 при скачивании через Tikmate CDN):**  
   - *Файл:* [`tiktok_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/tiktok_service.py#L450)  
   - *Проблема:* Ссылки от `tikmate.app` отдавали 403 Forbidden при отсутствии `Referer: https://tikmate.app/`.  
   - *Исправление в коммите `1176e6d`:* Добавлен автоматический выбор заголовка `Referer: https://tikmate.app/` при наличии `tikmate.app` в URL.
5. **Баг TT-5 (Падение Base64 URL-safe декодирования фото-слайдов):**  
   - *Файл:* [`tiktok_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/tiktok_service.py#L611)  
   - *Проблема:* Использовался `base64.b64decode`, который падал на символах `-` и `_`.  
   - *Исправление в коммите `1176e6d`:* Добавлена нормализация символов `.replace('-', '+').replace('_', '/')` перед декодированием.
6. **Баг TT-6 (Утечка HTML-тегов из описания SSSTik):**  
   - *Файл:* [`tiktok_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/tiktok_service.py#L125)  
   - *Проблема:* Извлечение из `<p class="maintext">` содержало сырые теги `<br>`, `<a href>`.  
   - *Исправление в коммите `1176e6d`:* Применен `re.sub(r'<[^>]+>', ' ', ...)` и нормализация пробелов.

---

## 3. Модуль 2: Instagram / Reels (`instagram_service.py`)

### Изученные методы и их связи:
- `patch_instagram_music_extraction()`: Перехват `InstagramIE._extract_product` в `yt-dlp` для извлечения `clips_metadata` и `audio_type_model`.
- `is_reel_url(url)` / `extract_shortcode(url)`: Классификаторы URL Instagram.
- `parse_instagram_embed(url)`: Быстрый парсер публичного embed (<1.2 сек) без сессии.
- `_extract_instagram_metadata_sync(url, proxy_url, cookie_file)`: Извлечение метаданных yt-dlp с impersonate chrome.
- `_download_from_instagram_meta(info, ...)`: Скачивание каруселей до 30 слайдов, фото или видео.
- `download_instagram(...)`: Главный конвейер Instagram (WARP / Direct / Impersonate / Embed).
- `_try_download_instagram_embed_media(...)`: Резервный скачиватель через страницу embed.

### Выявленные баги и исправления:
1. **Баг IG-1 (Падение `TypeError: 'NoneType' object is not callable`):**  
   - *Файл:* [`instagram_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/instagram_service.py#L725)  
   - *Проблема:* В вызове `if is_valid_mp4_func(dest_video):` не было проверки на `None`.  
   - *Исправление в коммите `1176e6d`:* Заменено на безопасный вызов `if (not is_valid_mp4_func or is_valid_mp4_func(dest_video)):`.
2. **Баг IG-2 (Потеря метаданных музыки при embed-фоллбэке):**  
   - *Файл:* [`instagram_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/instagram_service.py#L670-L736)  
   - *Проблема:* В `_try_download_instagram_embed_media` не извлекались поля `music_asset_info` и `original_sound_info`.  
   - *Исправление в коммите `1176e6d`:* Добавлено извлечение трека и автора из Embed HTML и передача в возвращаемый словарь.

---

## 4. Модуль 3: YouTube Shorts / Видео (`youtube_service.py`)

### Изученные методы и их связи:
- `extract_youtube_id(url)`: Извлечение 11-значного идентификатора ролика.
- `download_youtube(clean_url, output_prefix, ...)`: Автокаскад качества с visionos-клиентом и WARP-прокси.
- `_download_ytdlp_sync(...)`: Синхронная склейка видео и аудио потоков через FFmpeg.
- Аудио-фоллбэк: Автоматическая конвертация длинных роликов (>50 МБ) в подкаст (M4A/MP3).

### Выявленные баги и исправления:
1. **Баг YT-1 (Снижение качества вертикальных видео и Shorts до 360p по ссылкам `watch?v=`):**  
   - *Файл:* [`youtube_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/youtube_service.py#L44-L46)  
   - *Проблема:* Если вертикальный Shorts шерился через `watch?v=`, лимит высоты ставился 720. В вертикальном видео 720p высота составляет 1280, поэтому условие `height<=720` отбрасывало нормальное качество и бот качал 360p.  
   - *Исправление в коммите `1176e6d`:* Добавлена поддержка высоты 1280 в каскаде разрешений для всех ссылок YouTube.
2. **Баг YT-2 (Преждевременный выход из цикла при сетевых сбоях):**  
   - *Файл:* [`youtube_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/youtube_service.py#L145)  
   - *Проблема:* Условие `if not size_error: break` прерывало перебор стратегий, если первая стратегия упала из-за таймаута сокета.  
   - *Исправление в коммите `1176e6d`:* Цикл прерывается только при фатальных ошибках (видео удалено, аккаунт заблокирован или видео приватное).

---

## 5. Модуль 4: Музыка и метаданные треков (`music_service.py`)

### Изученные методы и их связи:
- `parse_artist_and_title(raw_title, uploader)`: Удаление мусорных тегов YouTube `[Official Video]`, `(4K)` и чистое разделение.
- `parse_spotify_html_meta(html_text)` / `fetch_spotify_metadata(...)`: Мультиуровневое извлечение тегов Spotify.
- `score_track_entry(entry, ...)`: Скоринг и фильтрация мемов/нарезок.
- `search_tracks(...)`: Поиск треков через ytsearch с прокси и direct-fallback.
- `download_track(...)`: Скачивание аудиопотока в MP3 с обложкой высокого разрешения.

### Выявленные баги и исправления:
1. **Баг MU-1 (Мертвый код двух `return` подряд):**  
   - *Файл:* [`music_service.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/music_service.py#L480-L481)  
   - *Проблема:* Строка 481 была недостижима из-за предшествующего `return` на строке 480.  
   - *Исправление в коммите `1176e6d`:* Удален дублирующий оператор `return`.
2. **Баг MU-2 (Утечка временных файлов при скачивании аудио из TikTok):**  
   - *Файл:* [`bot.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/bot.py#L3295-L3308)  
   - *Проблема:* Временный файл `tmp_audio = os.path.join(tempfile.gettempdir(), f"tt_music_{sid}.mp3")` не удалялся после отправки.  
   - *Исправление в коммите `1176e6d`:* Добавлено автоматическое удаление временного файла после успешной отправки в Telegram.

---

## 6. Критический сквозной баг в инлайн-доставке

- **Баг INL-1 (`UnboundLocalError` при отправке закэшированного медиа в инлайне):**  
  - *Файл:* [`bot.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/bot.py#L2763-L2965) (`execute_inline_delivery`)  
  - *Суть бага:* Переменные `res` и `is_audio` объявлялись только внутри ветки `if not file_id:`. Если медиа уже было в кэше, ветка пропускалась. При последующем обращении к `if res and isinstance(res, dict):` и `if is_audio:` Python выбрасывал фатальную ошибку:  
    `UnboundLocalError: local variable 'res' referenced before assignment`  
    Из-за этого закэшированные ролики не подменялись в чате у друзей.  
  - *Исправление в коммите `1176e6d`:* Переменные `res = None`, `is_audio`, `is_photo` инициализируются до входа в ветку загрузки, а также применен универсальный метод `drop_poisoned_media_cache(url, cached)`.

---

## 7. Сводная таблица багов и статус исправления

| ID | Модуль | Описание бага | Версия обнаружения | Статус в коммите `1176e6d` |
| :--- | :--- | :--- | :--- | :--- |
| `TT-1` | TikTok | `warp_proxy_module=None` при вызове `download_tiktok` | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `TT-2` | TikTok | Дублирующий резолвинг коротких ссылок с задержкой 5.5 сек | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `TT-3` | TikTok | Пропуск видео-парсера SSSTik в цикле стратегий прокси | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `TT-4` | TikTok | Отсутствие Referer `tikmate.app` при скачивании видеопотока | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `TT-5` | TikTok | Ошибка `base64.b64decode` на URL-safe символах `-` и `_` | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `TT-6` | TikTok | Утечка сырых HTML-тегов (`<br>`, `<a>`) из описания SSSTik | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `IG-1` | Instagram | `TypeError: 'NoneType' object is not callable` в embed-фоллбэке | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `IG-2` | Instagram | Потеря данных о музыке и звуке при скачивании через embed | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `YT-1` | YouTube | Снижение качества вертикальных видео/Shorts по ссылкам `watch?v=` | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `YT-2` | YouTube | Преждевременный выход из цикла перебора качеств | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `MU-1` | Music | Мертвый недостижимый код двух подряд операторов `return` | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `MU-2` | Music | Утечка временных файлов на диске при скачивании аудио TikTok | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |
| `INL-1`| Inline | `UnboundLocalError: res referenced before assignment` в кэше | `bbb0e03` | ✅ **ИСПРАВЛЕНО** |

---

## 7.1. Аудит Фаза 2: Безопасность, cookies, диск, SQLite и карусели (17 ноября 2026)

| ID | Область | Описание проблемы | Файл и место | Статус и коммит |
| :--- | :--- | :--- | :--- | :--- |
| `SEC-1` | Security | Хардкод Instagram `sessionid` в открытом публичном GitHub-репозитории | [`downloader.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/downloader.py) | ✅ **ИСПРАВЛЕНО** (`9193f42`) |
| `SEC-2` | Security | `is_bot_admin()` разрешала доступ всем при пустых `ADMIN_ID` / `ORGANIZER_CHAT_ID` | [`bot.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/bot.py#L3594-L3615) | ✅ **ИСПРАВЛЕНО** (`3dda2f1`) |
| `SEC-3` | Security | Публичный доступ к `/api/logs` и `/api/test_dl` в обход семафоров | [`bot.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/bot.py#L3974-L4010) | ✅ **ИСПРАВЛЕНО** (`3dda2f1`) |
| `COOK-1` | Instagram | Старый файл `instagram_cookies.txt` перебивал `/cookies` и `INSTAGRAM_SESSIONID` | [`downloader.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/downloader.py#L488-L505) | ✅ **ИСПРАВЛЕНО** (`3dda2f1`) |
| `DISK-1` | Stability | Временные файлы после ЛС-отправки и слайдшоу не чистились при работе 24/7 | [`bot.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/bot.py#L4102-L4160) | ✅ **ИСПРАВЛЕНО** (`3dda2f1`) |
| `DB-1` | Database / Cache | Отсутствовал `WAL`-режим SQLite; в `get_canonical_media_key` не нормализовались фото TikTok (`/photo/`) и треки Spotify | [`bot.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/bot.py#L116-L125), [`bot.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/bot.py#L550-L576) | ✅ **ИСПРАВЛЕНО** (`3ce5110`) |
| `SLIDE-1` | Carousel | CDN URL брался приоритетнее локального файла (403 при листании и поломка инлайн-слайдов), не кэшировался `file_id` видео-слайдов | [`bot.py`](file:///C:/Users/tanki/.gemini/antigravity/scratch/telegram-game-date-bot/bot.py#L3110-L3215) | ✅ **ИСПРАВЛЕНО** (`3ce5110`) |

> [!WARNING]
> **Обязательное действие после `9193f42`:** старый `sessionid` побывал в публичной истории Git — смените пароль / выйдите из сессии в Instagram (или создайте свежий технический аккаунт 18+) и задайте новый `INSTAGRAM_SESSIONID` + ваш `ADMIN_ID` и `DEBUG_API_KEY` в **Render Dashboard → Environment**.

---

## 8. Стратегические улучшения масштаба и архитектуры (Big Picture Roadmap)

### Архитектурная эволюция (для масштабирования и чистоты кода):
1. **Модульная декомпозиция `bot.py` (~4270 строк) через `aiogram.Router`:**
   - Вынести слой БД в `db.py` (асинхронный `aiosqlite` или пул + единый контекст-менеджер).
   - Разделить обработчики по роутерам: `routers/downloads.py`, `routers/inline.py`, `routers/slideshow.py`, `routers/music.py`, `routers/admin.py`, `routers/webapp_api.py`.
2. **Единый контракт загрузки и прогресса (`MediaResult` dataclass):**
   - Унифицировать ответ всех сервисов (`tiktok_service`, `instagram_service`, `youtube_service`, `music_service`), убрать дублирование проверок (`is_valid_mp4_file`, отправка альбомов в ЛС и инлайне).
3. **Защита HTTP-контракта и стабильность процесса:**
   - Глобальный `startup`/`shutdown` через `dp.startup` / `web.AppRunner` с отменой фоновых задач (`keep_alive_ping`, `storage_janitor`).
   - Проверка `initData` подписи Telegram WebApp (HMAC-SHA256 по `BOT_TOKEN`) на эндпоинтах `/api/check_user` и `/api/send_invite`.

### Продуктовые фичи (что добавить дальше):
1. **Интерактивный обратный эффект (Обратная связь от пользователей):**
   - Инлайн-кнопки оценки под роликом (`👍` / `👎`) или быстрый репорт битой ссылки (`🚨 Не скачалось`), отправляющий URL и последние ошибки админу.
2. **Smart Reverse Search & Cross-Platform Fallback:**
   - Если Reel/видео удалено или закрыто на одной платформе, кнопка «Найти зеркало в TikTok / Shorts» по заголовку или треку.
3. **Fast-Track для фото-каруселей (10+ слайдов):**
   - Отдавать первый слайд мгновенно, а остальные 9–29 догружать в Telegram `file_ids` асинхронно в фоне.
4. **Пакетная загрузка и умный кэш:**
   - Если в одном сообщении прислали 2–3 ссылки (или плейлист Spotify/альбом), запускать в очереди с общим статус-сообщением и кэшировать канонические ключи.
5. **Оптимизация под лимит Render 512 МБ RAM:**
   - Единый общий `aiohttp.ClientSession` вместо создания новой сессии на каждый запрос; `gc.collect()` после тяжелых операций FFmpeg и выделенный ограниченный воркер.


---

## Фаза 3 — Исправление багов от 23.11.2026 (Инлайн TikTok, Instagram Reels, утечка в ЛС)

1. **`INL-2` (TikTok в инлайн-режиме — 0-секундная заглушка / `!`):**
   - Убран прямой `InlineQueryResultVideo(video_url=...)` из `routers/inline.py` (серверы Telegram не могли скачать защищённый CDN-поток напрямую). Все некэшированные ссылки теперь идут через надёжную двухфазную подмену (`InlineQueryResultArticle` → скачивание с нужным `Referer`/прокси → `upload_media_to_telegram` → `edit_message_media`).
   - Добавлена проверка `is_valid_mp4_file` и `Content-Type` в `tiktok_service.py` с каскадным fallback на SSSTik, Tikmate и `yt-dlp`, а также `/stream/{token}` fallback и понятная кнопка `/start`, если `file_id` не получен.
2. **`IG-4` (Instagram Reels приходили картинкой / битым альбомом):**
   - В `instagram_service.py` строго запрещён фото-фоллбэк для Reels (`allow_photo=not is_reel`, убран фото-фоллбэк при ошибках `yt-dlp` на `/reel/`).
   - Исправлено декодирование экранированного JSON (`\"video_url\":\"https:\\\/\\\/...\"`) в embed-парсере, убран сбор аватарок (`t51.2885-19`, `s150x150`), добавлена проверка muxed-аудио и DASH-слияния в `downloader.py`, разворот `/share/...` ссылок и анонимный retry при протухших cookies.
   - `bot.py:save_cached_media` больше не кэширует `photo` для Reel URL.
3. **`PM-1` (Утечка медиа в ЛС при выключенном «Архив в ЛС»):**
   - `routers/slideshow.py:preupload_slideshow_file_ids` теперь запускается только при наличии `STORAGE_CHANNEL_ID` и всегда с `force_ephemeral=True`.
   - В `bot.py:upload_media_to_telegram` при выключенном архиве в ЛС первым используется `STORAGE_CHANNEL_ID`, а при его отсутствии сообщение в ЛС удаляется немедленно (`await _delete_message_reliably` с повтором при `RetryAfter`) ещё до возврата `file_id`.
   - Исправлен `DEFAULT 1` для `inline_caption` в `db.py`, чтобы переключение `save_inline_to_pm` не сбрасывало подписи.

---

## Фаза 4 — Исправление YouTube Shorts от 19.12.2026 (`YT-2`)

1. **`warp_proxy.py` (обновление `usque` до `5.0.0` и переход на HTTP/3 QUIC):**
   - HTTP/2 MASQUE-эндпоинт `162.159.198.2:443` перестал принимать подключения (`x509: different public key` / `400` / `Bad Gateway`), из-за чего WARP не поднимался и YouTube сразу бил в защиту от ботов.
   - Обновлён `usque` с `4.2.1` до `5.0.0` (с проверкой SHA256 и маркером версии `.usque_version`).
   - Включён режим `WARP_TRANSPORT=auto`: сначала **HTTP/3 (QUIC, без `--http2`)**, при недоступности UDP — быстрый откат на `--http2`.
2. **`youtube_service.py` (автообновление WARP внутри одной попытки + fallback на `YTDLP_COOKIES`):**
   - Исправлен баг «работает только со 2-го нажатия»: после `mark_unhealthy()` следующие качества в том же цикле больше не стучатся в мёртвый порт WARP — прокси пересоздаётся и тут же повторяет текущее качество, а если поднять не удалось, удаляется из `strategies`.
   - Добавлен fallback на `YTDLP_COOKIES` / `YOUTUBE_COOKIES` (`use_cookies=True, extractor_args=None`), если анонимные попытки не прошли.
3. **`requirements.txt`:** поднята минимальная версия `yt-dlp>=2026.12.12`.
