"""Online HD wallpaper fetcher (Wallhaven public API) for WonderScreen."""

from __future__ import annotations

import html as html_lib
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps

from media_engine import MediaLibrary

USER_AGENT = "WonderScreen/1.0"
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

# key -> (Russian title, search query, categories bitmask: general/anime/people)
CATEGORIES: dict[str, tuple[str, str, str]] = {
    "cyberpunk": ("Киберпанк", "cyberpunk neon", "110"),
    "space": ("Космос", "space nebula dark", "100"),
    "anime": ("Аниме", "anime scenery night", "010"),
    "nature": ("Природа", "dark mountains night", "100"),
    "abstract": ("Абстракция", "abstract dark neon", "100"),
    "cars": ("Тачки", "supercar night neon", "100"),
}


def list_categories() -> list[dict]:
    return [{"id": k, "name": v[0]} for k, v in CATEGORIES.items()]


def _http_get_json(url: str, timeout: int = 12) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_bytes(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_pack(
    category: str,
    count: int,
    library: MediaLibrary,
    width: int,
    height: int,
    job_cb: Callable[[int, str], None] | None = None,
    auto_daily: bool = False,
) -> list[str]:
    title, query, cat_mask = CATEGORIES.get(category, CATEGORIES["cyberpunk"])
    if job_cb:
        job_cb(8, f"Поиск обоев: {title}...")

    existing_wh = {
        it.get("wallhaven_id")
        for it in library.list_items()
        if it.get("wallhaven_id")
    }

    base_params = {
        "q": query,
        "categories": cat_mask,
        "purity": "100",
        "ratios": "21x9,16x9",
        "atleast": "1920x1080",
        "sorting": "toplist",
        "topRange": "1y",
    }
    data = _http_get_json(f"https://wallhaven.cc/api/v1/search?{urllib.parse.urlencode(base_params)}")
    candidates = [item for item in data.get("data", []) if item.get("id") not in existing_wh]

    if not candidates:
        rand_params = {
            "q": query,
            "categories": cat_mask,
            "purity": "100",
            "ratios": "21x9,16x9",
            "atleast": "1920x1080",
            "sorting": "random",
        }
        data2 = _http_get_json(f"https://wallhaven.cc/api/v1/search?{urllib.parse.urlencode(rand_params)}")
        candidates = [item for item in data2.get("data", []) if item.get("id") not in existing_wh]

    if not candidates:
        return []

    picked = candidates[: max(1, count)]
    created_ids: list[str] = []

    for idx, item in enumerate(picked):
        wh_id = item.get("id", uuid.uuid4().hex[:6])
        if wh_id in existing_wh:
            continue
        img_url = item.get("path")
        if not img_url:
            continue

        pct = 15 + int((idx / max(len(picked), 1)) * 75)
        if job_cb:
            job_cb(pct, f"Скачивание {idx + 1}/{len(picked)} ({title})...")

        ext = Path(urllib.parse.urlparse(img_url).path).suffix.lower() or ".jpg"
        try:
            raw_bytes = _download_bytes(img_url)
            item_id = f"wh_{wh_id}_{uuid.uuid4().hex[:4]}"
            item_dir = library.lib_dir / item_id
            frames_dir = item_dir / "frames"
            frames_dir.mkdir(parents=True, exist_ok=True)

            with Image.open(io.BytesIO(raw_bytes)) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                fitted = ImageOps.fit(im, (width, height), Image.Resampling.LANCZOS)
                fitted.save(frames_dir / "00001.jpg", format="JPEG", quality=92, subsampling=2)
                thumb = ImageOps.fit(fitted, (400, int(400 * height / max(width, 1))), Image.Resampling.LANCZOS)
                thumb.save(item_dir / "thumb.jpg", format="JPEG", quality=85)

            meta = {
                "id": item_id,
                "name": f"{title} #{wh_id}",
                "filename": f"wallhaven-{wh_id}{ext}",
                "kind": "image",
                "source": "wallhaven",
                "wallhaven_id": wh_id,
                "category": category,
                "width": width,
                "height": height,
                "fps": 1,
                "frame_count": 1,
                "created_at": time.time(),
            }
            if auto_daily:
                meta["auto_daily"] = True
            (item_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            existing_wh.add(wh_id)
            created_ids.append(item_id)
        except Exception:
            continue

    return created_ids


def prune_auto_fetched(library: MediaLibrary, max_auto: int = 40, keep_id: str | None = None) -> None:
    auto_items = [it for it in library.list_items() if it.get("source") == "wallhaven"]
    if len(auto_items) <= max_auto:
        return
    for old in auto_items[max_auto:]:
        if old.get("id") != keep_id:
            library.delete_item(old["id"])


def prune_daily_auto(
    library: MediaLibrary,
    max_auto_videos: int = 30,
    max_auto_photos: int = 60,
    keep_ids: set[str] | None = None,
) -> int:
    keep = keep_ids or set()
    auto_items = [it for it in library.list_items() if it.get("auto_daily") is True]
    videos = [
        it for it in auto_items
        if it.get("kind") in ("video", "gif") or (it.get("frame_count", 0) or 0) > 1
    ]
    photos = [it for it in auto_items if it not in videos]
    removed = 0
    for old in videos[max_auto_videos:]:
        if old.get("id") not in keep and library.delete_item(old["id"]):
            removed += 1
    for old in photos[max_auto_photos:]:
        if old.get("id") not in keep and library.delete_item(old["id"]):
            removed += 1
    return removed


RU_TO_EN: dict[str, str] = {
    "киберпанк": "cyberpunk",
    "аниме": "anime",
    "космос": "space",
    "галактика": "galaxy",
    "вселенная": "universe",
    "планета": "planet",
    "черная": "black",
    "чёрная": "black",
    "дыра": "hole",
    "туманность": "nebula",
    "звезды": "stars",
    "звёзды": "stars",
    "луна": "moon",
    "солнце": "sun",
    "тачки": "car vehicle supercar",
    "тачка": "car vehicle supercar",
    "машина": "car vehicle",
    "машины": "cars vehicle",
    "авто": "car vehicle",
    "автомобиль": "car vehicle",
    "гонки": "racing",
    "дрифт": "drift",
    "порше": "porsche",
    "бмв": "bmw",
    "мерседес": "mercedes",
    "феррари": "ferrari",
    "ламборгини": "lamborghini",
    "супра": "supra",
    "ниссан": "nissan",
    "мотоцикл": "motorcycle",
    "байк": "motorcycle",
    "самурай": "samurai",
    "самураи": "samurai",
    "ниндзя": "ninja",
    "катана": "katana",
    "япония": "japan",
    "токио": "tokyo",
    "сакура": "sakura",
    "неон": "neon",
    "неоновый": "neon",
    "дождь": "rain",
    "гроза": "storm lightning",
    "молния": "lightning",
    "снег": "snow",
    "зима": "winter",
    "осень": "autumn",
    "весна": "spring",
    "лето": "summer",
    "город": "city",
    "ночь": "night",
    "ночной": "night",
    "закат": "sunset",
    "рассвет": "sunrise",
    "горы": "mountains",
    "гора": "mountain",
    "лес": "forest",
    "природа": "nature",
    "океан": "ocean",
    "море": "sea",
    "волны": "waves",
    "вода": "water",
    "водопад": "waterfall",
    "огонь": "fire",
    "пламя": "flame fire",
    "лава": "lava",
    "девушка": "girl",
    "девушки": "girls",
    "парень": "boy",
    "волк": "wolf",
    "дракон": "dragon",
    "кот": "cat",
    "кошка": "cat",
    "котик": "cat",
    "тигр": "tiger",
    "лев": "lion",
    "медведь": "bear",
    "лиса": "fox",
    "ворона": "crow",
    "змея": "snake",
    "рыба": "fish",
    "медуза": "jellyfish",
    "бабочка": "butterfly",
    "животные": "animal",
    "череп": "skull",
    "скелет": "skeleton",
    "хоррор": "horror",
    "ужасы": "horror",
    "страшный": "dark horror",
    "темный": "dark",
    "тёмный": "dark",
    "темные": "dark",
    "тёмные": "dark",
    "черный": "black dark",
    "чёрный": "black dark",
    "рыцарь": "knight",
    "воин": "warrior",
    "ангел": "angel",
    "демон": "demon",
    "магия": "magic",
    "ведьма": "witch",
    "робот": "robot",
    "меха": "mecha",
    "фэнтези": "fantasy",
    "абстракция": "abstract",
    "минимализм": "minimalist",
    "минимал": "minimalist",
    "красный": "red",
    "синий": "blue",
    "голубой": "cyan blue",
    "фиолетовый": "purple",
    "розовый": "pink",
    "зеленый": "green",
    "зелёный": "green",
    "желтый": "yellow",
    "золотой": "gold",
    "пиксель": "pixel art",
    "пиксели": "pixel art",
    "ретро": "retro",
    "синтвейв": "synthwave",
    "лоуфай": "lofi",
    "часы": "clock",
    "игры": "gaming",
    "игра": "game",
    "кино": "movie",
    "фильм": "movie",
    "пейзаж": "landscape",
    "пейзажи": "landscape",
    "наруто": "naruto",
    "берсерк": "berserk",
    "бэтмен": "batman",
    "джокер": "joker",
    "матрица": "matrix",
    "ведьмак": "witcher",
    "евангелион": "evangelion",
    "геншин": "genshin",
    "хонкай": "honkai",
    "валорант": "valorant",
    "дота": "dota",
    "кс": "counter strike",
    "гта": "gta",
    "сталкер": "stalker",
    "майнкрафт": "minecraft",
    "человек": "spider",
    "паук": "spiderman",
    "звездные": "star",
    "войны": "wars",
}


def translate_query(query: str) -> str:
    raw = query.strip()
    if not raw or not re.search(r"[а-яА-ЯёЁ]", raw):
        return raw
    tokens = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9_-]+", raw.lower())
    out: list[str] = []
    for tok in tokens:
        if not re.search(r"[а-яА-ЯёЁ]", tok):
            out.append(tok)
            continue
        mapped = RU_TO_EN.get(tok)
        if not mapped:
            for k, v in RU_TO_EN.items():
                if len(k) >= 4 and (tok.startswith(k[:4]) or k.startswith(tok[:4])):
                    mapped = v
                    break
        out.append(mapped or tok)
    return " ".join(dict.fromkeys(" ".join(out).split()))


_CATALOG_CATS = {
    "all": "111",
    "gen_anime": "110",
    "general": "100",
    "anime": "010",
}

_CATALOG_SORTS = {"toplist", "favorites", "views", "date_added", "random"}


def search_catalog(
    query: str = "",
    category: str = "gen_anime",
    sort: str = "toplist",
    wide_only: bool = True,
    page: int = 1,
) -> dict:
    cat_mask = _CATALOG_CATS.get(category, "110")
    sorting = sort if sort in _CATALOG_SORTS else "toplist"
    params_dict: dict[str, str | int] = {
        "categories": cat_mask,
        "purity": "100",
        "sorting": sorting,
        "atleast": "1920x1080",
        "page": max(1, int(page)),
    }
    if sorting == "toplist":
        params_dict["topRange"] = "1y"
    if wide_only:
        params_dict["ratios"] = "21x9,16x9"
    if query.strip():
        params_dict["q"] = translate_query(query)

    qs = urllib.parse.urlencode(params_dict)
    raw = _http_get_json(f"https://wallhaven.cc/api/v1/search?{qs}", timeout=12)
    meta = raw.get("meta") or {}
    items = []
    for it in raw.get("data") or []:
        thumbs = it.get("thumbs") or {}
        items.append(
            {
                "id": it.get("id", ""),
                "thumb": thumbs.get("large") or thumbs.get("original") or "",
                "full_url": it.get("path") or "",
                "resolution": it.get("resolution") or "",
                "file_size": it.get("file_size") or 0,
                "category": it.get("category") or "",
            }
        )
    return {
        "items": items,
        "page": meta.get("current_page", page),
        "last_page": meta.get("last_page", page),
        "total": meta.get("total", len(items)),
    }


def _http_get_text(url: str, timeout: int = 12, referer: str | None = None) -> str:
    headers = {"User-Agent": BROWSER_UA}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


MOEWALLS_CATEGORIES: dict[str, tuple[str, str]] = {
    "latest": ("Новые", "https://moewalls.com/"),
    "ultrawide": ("21:9 Широкие", "https://moewalls.com/resolution/3440x1440/"),
    "4k": ("4K UHD", "https://moewalls.com/resolution/3840x2160/"),
    "anime": ("Аниме", "https://moewalls.com/category/anime/"),
    "games": ("Игры", "https://moewalls.com/category/games/"),
    "sci-fi": ("Sci-Fi", "https://moewalls.com/category/sci-fi/"),
    "vehicle": ("Тачки", "https://moewalls.com/category/vehicle/"),
    "abstract": ("Абстракция", "https://moewalls.com/category/abstract/"),
    "fantasy": ("Фэнтези", "https://moewalls.com/category/fantasy/"),
    "landscape": ("Пейзажи", "https://moewalls.com/category/landscape/"),
    "pixel-art": ("Пиксель-арт", "https://moewalls.com/category/pixel-art/"),
    "movies": ("Кино", "https://moewalls.com/category/movies/"),
    "animal": ("Животные", "https://moewalls.com/category/animal/"),
}

_PREVIEW_URL_CACHE: dict[str, str] = {}
_INDEX_CACHE: tuple[float, dict] | None = None


def search_live_catalog(query: str = "", category: str = "latest", page: int = 1) -> dict:
    page = max(1, int(page))
    q = translate_query(query)
    if q:
        q_enc = urllib.parse.quote_plus(q)
        url = f"https://moewalls.com/?s={q_enc}" if page == 1 else f"https://moewalls.com/page/{page}/?s={q_enc}"
    else:
        base = MOEWALLS_CATEGORIES.get(category, MOEWALLS_CATEGORIES["latest"])[1]
        url = base if page == 1 else f"{base}page/{page}/"

    try:
        raw_html = _http_get_text(url, timeout=12)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"items": [], "page": page, "last_page": max(1, page - 1), "total": 0}
        raise

    items = []
    seen_slugs: set[str] = set()
    for art in re.findall(r"<article\b[^>]*>[\s\S]*?</article>", raw_html):
        m_href = re.search(r'href="(https://moewalls\.com/[^"]+)"', art)
        if not m_href:
            continue
        page_url = m_href.group(1)
        slug = urllib.parse.urlparse(page_url).path.strip("/").split("/")[-1]
        if not slug or slug in seen_slugs:
            continue

        m_title = re.search(r'title="([^"]+)"', art)
        raw_title = html_lib.unescape(m_title.group(1)) if m_title else slug.replace("-", " ").title()
        title = re.sub(r"\s*Live Wallpaper\s*$", "", raw_title, flags=re.I).strip() or raw_title

        m_thumb = re.search(r'src="(https://moewalls\.com/wp-content/uploads/[^"]+)"', art)
        if not m_thumb:
            m_thumb = re.search(r'data-src="(https://moewalls\.com/wp-content/uploads/[^"]+)"', art)
        thumb = m_thumb.group(1) if m_thumb else ""
        if not thumb:
            continue

        m_res = re.search(r"resolutions-(\d+x\d+)", art)
        m_cat = re.search(r"\bcategory-([a-z0-9-]+)", art)
        seen_slugs.add(slug)
        items.append(
            {
                "slug": slug,
                "title": title,
                "page_url": page_url,
                "thumb": thumb,
                "resolution": m_res.group(1) if m_res else "1920x1080",
                "category": m_cat.group(1) if m_cat else "live",
            }
        )

    page_nums = [int(x) for x in re.findall(r"/page/(\d+)/", raw_html)]
    last_page = max([page] + page_nums) if items else max(1, page)
    total = len(items) if last_page == 1 else last_page * 16
    return {
        "items": items,
        "page": page,
        "last_page": last_page,
        "total": total,
    }


def resolve_moewalls_video(page_url: str) -> str:
    if page_url in _PREVIEW_URL_CACHE:
        return _PREVIEW_URL_CACHE[page_url]
    raw_html = _http_get_text(page_url, timeout=12, referer="https://moewalls.com/")
    m_src = re.search(r'<source[^>]+src="([^"]+\.(?:webm|mp4)[^"]*)"', raw_html, re.I)
    if not m_src:
        raise RuntimeError("Не удалось найти видео на странице MoeWalls")
    vurl = html_lib.unescape(m_src.group(1)).strip()
    if vurl.startswith("/"):
        vurl = "https://moewalls.com" + vurl
    if len(_PREVIEW_URL_CACHE) > 500:
        _PREVIEW_URL_CACHE.clear()
    _PREVIEW_URL_CACHE[page_url] = vurl
    return vurl


def load_catalog_index(base_dir: Path) -> dict:
    global _INDEX_CACHE
    path = base_dir / "catalog_index.json"
    if not path.exists():
        return {"updated_date": "", "updated_ts": 0, "items": []}
    try:
        mtime = path.stat().st_mtime
        if _INDEX_CACHE and _INDEX_CACHE[0] == mtime:
            return _INDEX_CACHE[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return {"updated_date": "", "updated_ts": 0, "items": []}
        _INDEX_CACHE = (mtime, data)
        return data
    except Exception:
        return {"updated_date": "", "updated_ts": 0, "items": []}


def save_catalog_index(base_dir: Path, data: dict) -> None:
    global _INDEX_CACHE
    path = base_dir / "catalog_index.json"
    tmp = base_dir / "catalog_index.json.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    _INDEX_CACHE = (path.stat().st_mtime, data)


def sync_catalog_index(base_dir: Path, categories: list[str] | None = None) -> dict:
    existing = load_catalog_index(base_dir)
    by_key: dict[str, dict] = {it["key"]: it for it in existing.get("items", []) if it.get("key")}
    today = time.strftime("%Y-%m-%d")
    now_ts = time.time()
    added_new = 0

    cats_to_crawl = categories or list(MOEWALLS_CATEGORIES.keys())
    for cat in cats_to_crawl:
        try:
            res = search_live_catalog(category=cat, page=1)
            for idx, it in enumerate(res.get("items", [])):
                key = f"live:{it['slug']}"
                prev = by_key.get(key)
                if prev is None:
                    added_new += 1
                    by_key[key] = {
                        "key": key,
                        "kind": "video",
                        "source": "moewalls",
                        "slug": it["slug"],
                        "title": it["title"],
                        "page_url": it["page_url"],
                        "thumb": it["thumb"],
                        "resolution": it["resolution"],
                        "category": cat if cat in ("ultrawide", "4k") else it.get("category", cat),
                        "added_date": today,
                        "added_ts": now_ts - idx * 0.01,
                    }
                else:
                    prev["thumb"] = it["thumb"]
                    prev["resolution"] = it["resolution"]
            time.sleep(0.25)
        except Exception:
            continue

    for sort_mode in ("date_added", "toplist"):
        try:
            wh = search_catalog(query="", category="gen_anime", sort=sort_mode, wide_only=True, page=1)
            for idx, it in enumerate(wh.get("items", [])):
                key = f"photo:{it['id']}"
                if key not in by_key:
                    added_new += 1
                    by_key[key] = {
                        "key": key,
                        "kind": "photo",
                        "source": "wallhaven",
                        "wallhaven_id": it["id"],
                        "title": f"Wallhaven #{it['id']}",
                        "full_url": it["full_url"],
                        "thumb": it["thumb"],
                        "resolution": it["resolution"],
                        "file_size": it.get("file_size", 0),
                        "category": it.get("category", "general"),
                        "added_date": today,
                        "added_ts": now_ts - 0.5 - idx * 0.01,
                    }
            time.sleep(0.25)
        except Exception:
            continue

    all_items = sorted(by_key.values(), key=lambda x: x.get("added_ts", 0), reverse=True)[:5000]
    live_cnt = sum(1 for x in all_items if x.get("kind") == "video")
    photo_cnt = len(all_items) - live_cnt
    payload = {
        "updated_date": today,
        "updated_ts": now_ts,
        "total": len(all_items),
        "live_count": live_cnt,
        "photo_count": photo_cnt,
        "items": all_items,
    }
    save_catalog_index(base_dir, payload)
    return {
        "total": len(all_items),
        "added_new": added_new,
        "live_count": live_cnt,
        "photo_count": photo_cnt,
        "updated_date": today,
    }


def search_catalog_index(
    base_dir: Path,
    query: str = "",
    kind: str = "all",
    category: str = "",
    page: int = 1,
    page_size: int = 24,
) -> dict:
    data = load_catalog_index(base_dir)
    all_items = data.get("items", [])
    q_raw = query.strip().lower()
    word_groups: list[list[str]] = []
    for tok in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9_-]+", q_raw):
        syns = [tok]
        tr = translate_query(tok).lower()
        for t in tr.split():
            if t and t not in syns:
                syns.append(t)
        word_groups.append(syns)

    filtered = []
    for it in all_items:
        if kind == "video" and it.get("kind") != "video":
            continue
        if kind == "photo" and it.get("kind") != "photo":
            continue
        if category and it.get("category") != category:
            continue
        if word_groups:
            hay = " ".join(
                str(it.get(k, "")) for k in ("title", "category", "slug", "resolution", "wallhaven_id")
            ).lower()
            if not all(any(s in hay for s in grp) for grp in word_groups):
                continue
        filtered.append(it)

    page = max(1, int(page))
    last_page = max(1, (len(filtered) + page_size - 1) // page_size)
    start = (page - 1) * page_size
    page_items = filtered[start : start + page_size]
    live_cnt = sum(1 for x in all_items if x.get("kind") == "video")
    photo_cnt = len(all_items) - live_cnt
    return {
        "items": page_items,
        "page": page,
        "last_page": last_page,
        "total": len(filtered),
        "index_total": len(all_items),
        "live_count": live_cnt,
        "photo_count": photo_cnt,
        "updated_date": data.get("updated_date", ""),
    }


def download_url_to_tmp(
    url: str,
    dest: Path,
    progress_cb: Callable[[int, int, int], None] | None = None,
    timeout: int = 30,
    referer: str | None = None,
) -> str:
    headers = {"User-Agent": BROWSER_UA}
    if referer:
        headers["Referer"] = referer
    elif "moewalls.com" in url:
        headers["Referer"] = "https://moewalls.com/"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length") or "0")
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        downloaded = 0
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if progress_cb:
                    pct = min(100, int(downloaded * 100 / total)) if total > 0 else 50
                    progress_cb(pct, downloaded, total)
    return ctype

