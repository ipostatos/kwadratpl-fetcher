#!/usr/bin/env python3
# ===========================================================================
# Kwadrat PL — сборщик реальных объявлений из трёх источников:
#   • OLX.pl  — первая страница HTML-выдачи поиска (__PRERENDERED_STATE__;
#               API закрыт 403 с ~09.2026): квартиры, комнаты, посуточно
#   • Otodom  — парсинг встроенного __NEXT_DATA__ страницы выдачи (квартиры,
#               комнаты; посуточного у Otodom нет)
# Только stdlib. Запускается в GitHub Actions (fetcher-репо), POST-ит на
# бэкенд VPS. Локально: python3 tools/fetch-olx.py [/path.json]
#
# Схема элемента listings[] совпадает с ожиданиями webapp/js/core.js:
#   id "<src>-<id>", city (слаг), district|null, type long|short|room,
#   rooms|null, area|null, price, oldPrice|null, floor|null, pets|null,
#   parking|null, balcony|null, photo|null, url, title, descr,
#   source "OLX"|"Otodom", agency (true=агентство), ts (epoch ms)
#   extUrl|null — только OLX: ссылка на оригинал на Otodom (точная склейка дублей)
#   ownerId|ownerName|ownerSince — только OLX (landlord trust pack, см. webapp/js/price.js
#   landlordBadge); Otodom/Morizon на выдаче поиска личность продавца не отдают
#   tsApprox: true — у объявления нет реальной даты публикации, ts = время
#   прогона (бэкенд подставит first-seen)
# Верхний уровень: generated_at, source, count, listings, sources —
#   sources = {"olx"|"otodom"|"morizon": {"ok": строк до дедупа, "errors": упавших запросов}}
# Env: FETCH_CITIES=krakow,lodz — ограничить прогон городами (по умолчанию все)
# ===========================================================================
import gzip
import json
import os
import re
import socket
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    WARSAW = ZoneInfo("Europe/Warsaw")
except Exception:   # Windows без пакета tzdata — считаем CET/CEST сами
    WARSAW = None

API = "https://www.olx.pl/api/v1/offers/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# city_id OLX → слаг города в приложении (webapp/js/core.js CITIES)
CITIES = {
    "warszawa": 17871,
    "krakow": 8959,
    "wroclaw": 19701,
    "gdansk": 5659,
    "poznan": 13983,
    "lodz": 10609,
    "zakopane": 59535,
    "bialystok": 1079,
}
# категория OLX → тип аренды в приложении
# 15 mieszkania/wynajem, 1816 noclegi, 11 stancje i pokoje
CATEGORIES = {15: "long", 1816: "short", 11: "room"}
LIMIT = {"long": 40, "short": 10, "room": 25}

ROOMS = {"one": 1, "two": 2, "three": 3, "four": 4}
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


REQ_TIMEOUT = 20      # сек на операцию сокета
READ_CAP = 60         # сек на весь ответ: сервер может «капать» байтами бесконечно


class Blocked(Exception):
    """Площадка отказала нам (403/429). Это решение сайта, а не сбой сети:
    не повторяем и не обходим — источник молчит до следующего прогона."""

    def __init__(self, code, retry_after=None):
        self.code, self.retry_after = code, retry_after
        super().__init__("HTTP %d%s" % (
            code, " retry-after=%s" % retry_after if retry_after else ""))


def _urlopen(req, read, retries):
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQ_TIMEOUT) as r:
                return read(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                raise Blocked(e.code, e.headers.get("Retry-After")) from None
            if attempt == retries:
                raise
        except Exception:
            if attempt == retries:
                raise
        time.sleep(2 * (attempt + 1))


def fetch(url, retries=2, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json",
                                               **(headers or {})})
    return _urlopen(req, json.load, retries)


def _last_sunday(year, month):
    d = datetime(year, month + 1, 1) - timedelta(days=1)   # month < 12 здесь
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _attach_warsaw(dt):
    """Наивное польское локальное время -> aware. Без tzdata — правило ЕС:
    CEST (+2) с последнего воскресенья марта 02:00 до последнего воскресенья
    октября 03:00, иначе CET (+1)."""
    if WARSAW is not None:
        return dt.replace(tzinfo=WARSAW)
    start = _last_sunday(dt.year, 3).replace(hour=2)
    end = _last_sunday(dt.year, 10).replace(hour=3)
    off = 2 if start <= dt < end else 1
    return dt.replace(tzinfo=timezone(timedelta(hours=off)))


def parse_ts(value, now_ms=None):
    """ISO-дата/время -> epoch ms (None, если не разобрать). Строка со своим
    смещением (Z, +02:00) берётся как есть; наивная — польское локальное время
    (Europe/Warsaw), а не UTC. Результат не позже now: даты «из будущего» на
    витрине ломают сортировку «сначала новые»."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if not value:
        return None
    s = str(value).strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = _attach_warsaw(dt)
    return min(int(dt.timestamp() * 1000), now_ms)


def param(offer, key):
    for p in offer.get("params") or []:
        if p.get("key") == key:
            return p.get("value") or {}
    return None


def to_int(v):
    try:
        return int(round(float(str(v).replace(",", ".").replace(" ", ""))))
    except (TypeError, ValueError):
        return None


def parse_floor(offer):
    v = param(offer, "floor_select")
    if not v:
        return None
    # floor_11 у OLX = «выше 10-го», floor_17 = чердак (poddasze), floor_-1 =
    # подвал: точного номера в них нет, честнее «неизвестно», чем 11 или 17
    m = re.fullmatch(r"floor_(\d+)", str(v.get("key", "")))
    if not m or int(m.group(1)) > 10:
        return None
    return int(m.group(1))


def parse_parking(offer):
    v = param(offer, "parking")
    if not v:
        return None
    keys = v.get("key")
    keys = keys if isinstance(keys, list) else [keys]
    # "identyfikator" = пропуск в платную зону на улице, это не парковочное место
    real = [k for k in keys if k and k not in ("brak", "identyfikator")]
    return bool(real) if keys else None


def parse_pets(offer):
    v = param(offer, "pets")
    if not v:
        return None
    key = str(v.get("key", "")).lower()
    return True if key == "tak" else False if key == "nie" else None


def parse_balcony(text):
    t = text.lower()
    if "bez balkonu" in t:
        return False
    if "balkon" in t or "loggi" in t or "taras" in t:
        return True
    return None


def clean_text(html_text, limit=240):
    s = TAG_RE.sub(" ", html_text or "")
    s = WS_RE.sub(" ", s).strip()
    return s[:limit].rsplit(" ", 1)[0] + "…" if len(s) > limit else s


def parse_owner(offer):
    # OLX отдаёт реальную личность продавца прямо в выдаче поиска (в отличие
    # от Otodom/Morizon, где на странице выдачи такого нет) — используем для
    # landlord trust pack: повторные объявления того же ownerId + возраст
    # аккаунта (ownerSince) как мягкий сигнал доверия.
    user = offer.get("user") or {}
    oid = user.get("id")
    name = WS_RE.sub(" ", str(user.get("name") or "")).strip()[:60] or None
    since = None
    created = user.get("created")
    if created:
        try:
            since = datetime.fromisoformat(created).year
        except (TypeError, ValueError):
            since = None
    return (oid, name, since)


def normalize(offer, city_slug, rent_type):
    price_v = param(offer, "price") or {}
    price = to_int(price_v.get("value"))
    if not price or price <= 0:
        return None
    old = to_int(price_v.get("previous_value"))
    rooms_v = param(offer, "rooms")
    area_v = param(offer, "m")
    photos = offer.get("photos") or []
    photo = None
    if photos and photos[0].get("link"):
        photo = photos[0]["link"].replace("{width}x{height}", "640x480")
        # HTML-выдача отдаёт готовый размер (.../image;s=4000x2252) — ужимаем
        photo = re.sub(r";s=\d+x\d+", "", photo)
        if "/image" in photo and ";s=" not in photo:
            photo += ";s=640x480"
    created = offer.get("created_time") or offer.get("last_refresh_time")
    ts = parse_ts(created) or int(time.time() * 1000)
    # авторы объявлений — посторонние люди: срезаем HTML и из заголовка тоже
    title = WS_RE.sub(" ", TAG_RE.sub(" ", offer.get("title") or "")).strip()
    descr = clean_text(offer.get("description"))
    district = (offer.get("location") or {}).get("district") or {}
    owner_id, owner_name, owner_since = parse_owner(offer)
    # координаты из offer.map: OLX рандомизирует точку в радиусе для приватности
    # (show_detailed=False) — честно помечаем "approx"; точную отдаёт как "point"
    geo = offer.get("map") or {}
    has_geo = isinstance(geo.get("lat"), (int, float)) and isinstance(geo.get("lon"), (int, float))
    return {
        "id": "olx-%s" % offer["id"],
        "lat": round(geo["lat"], 5) if has_geo else None,
        "lon": round(geo["lon"], 5) if has_geo else None,
        "geoPrec": ("point" if geo.get("show_detailed") else "approx") if has_geo else None,
        "url": offer.get("url"),
        # ссылка на оригинал, если OLX показывает копию объявления с Otodom:
        # по ней dedup склеивает пару точно, без угадывания по цене и площади
        "extUrl": offer.get("external_url") or None,
        "title": title,
        "descr": descr,
        "city": city_slug,
        "district": district.get("name"),
        "type": rent_type,
        "rooms": ROOMS.get(str((rooms_v or {}).get("key", ""))),
        "area": to_int((area_v or {}).get("key")),
        "price": price,
        "oldPrice": old if old and old > price else None,
        "floor": parse_floor(offer),
        "pets": parse_pets(offer),
        "parking": parse_parking(offer),
        "balcony": parse_balcony(title + " " + (offer.get("description") or "")),
        "photo": photo,
        "source": "OLX",
        "agency": bool(offer.get("business")),
        "ownerId": owner_id,
        "ownerName": owner_name,
        "ownerSince": owner_since,
        "ts": ts,
    }


# ── Otodom: парсинг __NEXT_DATA__ страницы выдачи ──────────────────────────
# ── OLX: публичная HTML-выдача поиска ───────────────────────────────────────
# API /api/v1/offers/ с ~09.2026 отвечает 403 всем. Страница поиска для людей
# открыта (robots.txt разрешает /nieruchomosci/): берём ОДНУ первую страницу на
# город и тип за прогон, честный UA, стоп на первом 403/429 (Blocked).
# Без прокси и подмены отпечатков — если OLX закроет и HTML, источник молчит.
OLX_HTML = "https://www.olx.pl/%s/%s/?search%%5Border%%5D=created_at%%3Adesc"
OLX_HTML_PATH = {"long": "nieruchomosci/mieszkania/wynajem",
                 "short": "nieruchomosci/noclegi",
                 "room": "nieruchomosci/stancje-pokoje"}
OLX_CAT_ID = {v: k for k, v in CATEGORIES.items()}


def olx_state(html):
    """window.__PRERENDERED_STATE__= "<JSON в строковом литерале>"; -> dict.
    raw_decode снимает внешнюю строку (\\" и \u003C внутри), второй loads — объект."""
    i = html.find("window.__PRERENDERED_STATE__")
    j = html.find('"', i) if i >= 0 else -1
    if j < 0:
        raise ValueError("olx: __PRERENDERED_STATE__ not found")
    inner, _ = json.JSONDecoder().raw_decode(html, j)
    state = json.loads(inner) if isinstance(inner, str) else inner
    if not isinstance(state, dict):
        raise ValueError("olx: state is not an object")
    return state


def olx_ad_to_offer(ad):
    """Карточка из state -> форма /api/v1/offers/, чтобы работал normalize()."""
    if not isinstance(ad, dict) or not ad.get("id"):
        return None
    price = ad.get("price") or {}
    reg = price.get("regularPrice") or {}
    # «за darmo» и «zamiana»: число в цене условное, оно портит медиану рынка
    # и антискам — такую цену не берём (normalize отбросит объявление)
    value = None if price.get("free") or price.get("exchange") else reg.get("value")
    params = [{"key": "price", "value": {"value": value, "previous_value": None}}]
    for p in ad.get("params") or []:
        if isinstance(p, dict) and p.get("key") and p.get("key") != "price":
            nv = p.get("normalizedValue")
            params.append({"key": p["key"], "value": {"key": nv if nv is not None else p.get("value")}})
    photos = [{"link": x} if isinstance(x, str) else {"link": (x or {}).get("link")}
              for x in ad.get("photos") or []]
    loc = ad.get("location") or {}
    return {
        "id": ad["id"],
        "url": ad.get("url"),
        "title": ad.get("title"),
        "description": ad.get("description"),
        "created_time": ad.get("createdTime") or ad.get("lastRefreshTime"),
        "business": ad.get("isBusiness"),
        "params": params,
        "photos": [x for x in photos if x.get("link")],
        "location": {"district": {"name": loc.get("districtName")}},
        "map": ad.get("map") or {},
        "user": ad.get("user") or {},
        "external_url": ad.get("externalUrl"),
    }


def fetch_olx_html(city_slug, rent_type):
    html = fetch_html(OLX_HTML % (OLX_HTML_PATH[rent_type], city_slug))
    lst = (olx_state(html).get("listing") or {}).get("listing") or {}
    if lst.get("categoryId") not in (None, OLX_CAT_ID[rent_type]):
        raise ValueError("olx: categoryId %s != %s" % (lst.get("categoryId"), OLX_CAT_ID[rent_type]))
    city_id = CITIES[city_slug]
    out, seen = [], set()
    for ad in lst.get("ads") or []:
        # промо (isPromoted) — не свежие и повторяются тройками; чужой город не берём
        if not isinstance(ad, dict) or ad.get("isPromoted") or ad.get("id") in seen:
            continue
        cid = (ad.get("location") or {}).get("cityId")
        if cid is not None and cid != city_id:
            continue
        offer = olx_ad_to_offer(ad)
        if offer:
            seen.add(ad["id"])
            out.append(offer)
    return out


OTODOM = "https://www.otodom.pl/pl/wyniki/wynajem/%s/%s?limit=36&by=LATEST&direction=DESC&viewType=listing"
# слаг города приложения → путь локации Otodom (voivodeship/city/city/city)
OTODOM_CITY = {
    "warszawa": "mazowieckie/warszawa/warszawa/warszawa",
    "krakow": "malopolskie/krakow/krakow/krakow",
    "wroclaw": "dolnoslaskie/wroclaw/wroclaw/wroclaw",
    "gdansk": "pomorskie/gdansk/gdansk/gdansk",
    "poznan": "wielkopolskie/poznan/poznan/poznan",
    "lodz": "lodzkie/lodz/lodz/lodz",
    "zakopane": "malopolskie/tatrzanski/zakopane/zakopane",
    "bialystok": "podlaskie/bialystok/bialystok/bialystok",
}
OTODOM_CAT = {"long": "mieszkanie", "room": "pokoj"}   # посуточного у Otodom нет
OTODOM_ROOMS = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 4,
                "SIX": 4, "SEVEN": 4, "EIGHT": 4, "NINE": 4, "TEN": 4, "MORE": 4}
# tags[] выдачи Otodom (подсветка карточки: BALCONY, PARKING_SPOT, TERRACE,
# GARDEN, BASEMENT...). Это НЕ полный список удобств: отсутствие тега != «нет»,
# поэтому из тегов ставим только True, иначе None. Про животных тега нет.
OTODOM_PARKING_TAGS = {"PARKING_SPOT", "GARAGE"}
OTODOM_MIN_TS = 946684800000   # 2000-01-01 UTC: всё раньше — заглушка, не дата
OTODOM_BALCONY_TAGS = {"BALCONY", "TERRACE", "LOGGIA"}
NEXT_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def fetch_html(url, retries=2):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html", "Accept-Language": "pl,en",
        "Accept-Encoding": "gzip"})   # выдача OLX ~4.5 МБ, сжатая в разы меньше
    return _urlopen(req, _read_text, retries)


def _read_text(r):
    # читаем кусками с потолком на весь ответ: timeout сокета действует на
    # каждую операцию, и медленная отдача 4.5 МБ могла висеть десять минут
    t0, parts = time.monotonic(), []
    while True:
        chunk = r.read(65536)
        if not chunk:
            break
        parts.append(chunk)
        if time.monotonic() - t0 > READ_CAP:
            raise TimeoutError("response slower than %ds" % READ_CAP)
    raw = b"".join(parts)
    if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", "ignore")


def otodom_district(item):
    for loc in (((item.get("location") or {}).get("reverseGeocoding") or {}).get("locations") or []):
        if loc.get("locationLevel") == "district":
            return loc.get("name")
    return None


def otodom_rooms(item):
    """Число комнат: сейчас Otodom отдаёт roomsNumber: "TWO" (10.2026), раньше
    было rooms: "TWO"; на всякий случай понимаем и число / "3". 5+ -> 4
    (в приложении «4+»). У объявлений-комнат (pokoj) бывает пусто — None."""
    v = item.get("roomsNumber")
    if v is None:
        v = item.get("rooms")
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) or str(v).strip().isdigit():
        n = int(v)
        return min(n, 4) if n > 0 else None
    return OTODOM_ROOMS.get(str(v).strip().upper())


def otodom_tags(item):
    return {str(t.get("value") or "").upper() for t in item.get("tags") or []
            if isinstance(t, dict)}


def normalize_otodom(item, city_slug, rent_type):
    if not item.get("id"):
        return None
    price = (item.get("totalPrice") or {}).get("value")
    price = to_int(price)
    if not price or price <= 0:
        return None
    # Промо-плитки выдачи («hpr»): href "hpr/[lang]/ad/...", id вида
    # 9<id>00067 и dateCreated-заглушка "1999-02-29 00:00:01". Ссылку чиним
    # до канонической, дату считаем неизвестной (см. otodom_ordered в main).
    href = (item.get("href") or "").lstrip("/")
    if href.startswith("hpr/"):
        href = href[4:]
    url = "https://www.otodom.pl/" + href.replace("[lang]", "pl").lstrip("/")
    imgs = item.get("images") or []
    photo = imgs[0].get("large") or imgs[0].get("medium") if imgs else None
    # dateCreated сейчас "2026-10-02T17:18:19Z" (UTC с явным Z), раньше бывал
    # наивным локальным временем — parse_ts различает оба и режет будущее
    created = item.get("dateCreated") or item.get("createdAtFirst")
    ts = parse_ts(created)
    if ts is not None and ts < OTODOM_MIN_TS:   # заглушки вида 1999-...
        ts = None
    ts_approx = ts is None
    if ts_approx:
        ts = int(time.time() * 1000)
    title = WS_RE.sub(" ", TAG_RE.sub(" ", item.get("title") or "")).strip()
    tags = otodom_tags(item)
    # Otodom отдаёт улицу прямо в выдаче (location.address.street) — бэкенд
    # геокодит её в координаты с точностью street/address (geo_enrich.py)
    street = ((item.get("location") or {}).get("address") or {}).get("street") or {}
    street_name = (street.get("name") or "").strip() or None
    if street_name and (street.get("number") or "").strip():
        street_name += " " + street["number"].strip()
    row = {
        "id": "otodom-%s" % item["id"],
        "street": street_name,
        "url": url,
        "title": title,
        "descr": WS_RE.sub(" ", TAG_RE.sub(" ", item.get("shortDescription") or "")).strip(),
        "city": city_slug,
        "district": otodom_district(item),
        "type": rent_type,
        "rooms": otodom_rooms(item),
        "area": to_int(item.get("areaInSquareMeters")),
        "price": price,
        "oldPrice": None,
        "floor": None,
        "pets": None,
        "parking": True if tags & OTODOM_PARKING_TAGS else None,
        "balcony": (True if tags & OTODOM_BALCONY_TAGS else
                    parse_balcony(title + " " + (item.get("shortDescription") or ""))),
        "photo": photo,
        "source": "Otodom",
        "agency": item.get("isPrivateOwner") is False,
        "ts": ts,
    }
    if ts_approx:
        row["tsApprox"] = True
    return row


def otodom_ordered(items):
    """Обычные карточки раньше промо-плиток hpr: промо часто дублирует
    объявление той же выдачи, и при дедупе по url побеждает карточка с
    настоящими id и датой."""
    return sorted(items, key=lambda i: str(i.get("href") or "").lstrip("/").startswith("hpr/"))


def fetch_otodom(city_slug, rent_type):
    url = OTODOM % (OTODOM_CAT[rent_type], OTODOM_CITY[city_slug])
    html = fetch_html(url)
    m = NEXT_RE.search(html)
    if not m:
        raise ValueError("no __NEXT_DATA__")
    data = json.loads(m.group(1))
    items = (((data.get("props") or {}).get("pageProps") or {})
             .get("data") or {}).get("searchAds") or {}
    return items.get("items") or []


# ── Morizon: парсинг ld+json Product.offers страницы выдачи ─────────────────
# Вторая экосистема польского рынка (группа Ringier), преимущественно
# агентские объявления. Города — те же слаги, что у нас.
MORIZON = "https://www.morizon.pl/do-wynajecia/%s/%s/"
MORIZON_CAT = {"long": "mieszkania", "room": "pokoje"}   # посуточного нет
MZN_ID_RE = re.compile(r"mzn(\d+)")
MZN_AREA_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*m²")
NUXT_RE = re.compile(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', re.S)
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def morizon_dates(html):
    """{mzn-id: (addedAt, refreshedAt)} из __NUXT_DATA__ страницы выдачи.
    В ld+json дат нет; Nuxt-payload (формат devalue: плоский массив, поля
    объектов — индексы в нём) несёт по каждому объявлению addedAt
    ("2026-09-23", только день) и refreshedAt ("2026-10-02 15:38:26")."""
    m = NUXT_RE.search(html or "")
    if not m:
        return {}
    try:
        arr = json.loads(m.group(1))
    except ValueError:
        return {}
    if not isinstance(arr, list):
        return {}

    def deref(ref):
        if isinstance(ref, int) and not isinstance(ref, bool) and 0 <= ref < len(arr):
            v = arr[ref]
            return v if isinstance(v, str) else None
        return None

    out = {}
    for node in arr:
        if not (isinstance(node, dict) and "addedAt" in node and "url" in node):
            continue
        url = deref(node.get("url"))
        mid = MZN_ID_RE.search(url) if url else None
        if mid:
            out[mid.group(1)] = (deref(node.get("addedAt")), deref(node.get("refreshedAt")))
    return out


def morizon_ts(added, refreshed, now_ms=None):
    """(ts, approx). addedAt — реальная дата публикации, но только день.
    Если обновление было в тот же день, берём его время (оно >= времени
    публикации и ближе к правде, чем полночь); иначе полночь дня по Варшаве.
    Нет даты — (now, True): бэкенд подставит first-seen."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    added = (added or "").strip()
    refreshed = (refreshed or "").strip()
    if added and DATE_ONLY_RE.match(added) and refreshed.startswith(added):
        ts = parse_ts(refreshed, now_ms)
        if ts:
            return ts, False
    ts = parse_ts(added, now_ms) if added else None
    if ts:
        return ts, False
    return now_ms, True


def normalize_morizon(offer, city_slug, rent_type):
    url = offer.get("url") or ""
    mid = MZN_ID_RE.search(url)
    price = to_int(offer.get("price"))
    if not mid or not price or price <= 0:
        return None
    name = WS_RE.sub(" ", offer.get("name") or "").strip()
    am = MZN_AREA_RE.search(name)
    area = to_int(am.group(1).replace(",", ".")) if am else None
    # район: текст после "m²", первый фрагмент до запятой
    district = None
    if am:
        tail = name[am.end():].strip(" ,")
        if tail:
            district = tail.split(",")[0].strip() or None
    # ld+json itemOffered.numberOfRooms (Accommodation) — есть у квартир;
    # 5+ -> 4, как у остальных источников
    acc = offer.get("itemOffered") if isinstance(offer.get("itemOffered"), dict) else {}
    n_rooms = to_int(acc.get("numberOfRooms"))
    # у комнат (pokoje) это комнатность всей квартиры — не путаем с типом
    # «комната», как и у Otodom (там у pokoj число комнат пусто)
    if rent_type != "room" and n_rooms and n_rooms > 0:
        rooms = min(n_rooms, 4)
    else:
        rooms = 1 if name.lower().startswith("kawalerka") else None
    photo = offer.get("image") if str(offer.get("image", "")).startswith("https") else None
    ts, ts_approx = morizon_ts(offer.get("_addedAt"), offer.get("_refreshedAt"))
    row = {
        "id": "morizon-%s" % mid.group(1),
        "url": url,
        "title": name,
        "descr": "",
        "city": city_slug,
        "district": district,
        "type": rent_type,
        "rooms": rooms,
        "area": area,
        "price": price,
        "oldPrice": None,
        "floor": None,
        "pets": None,
        "parking": None,
        "balcony": parse_balcony(name),
        "photo": photo,
        "source": "Morizon",
        "agency": None,            # на выдаче Morizon тип продавца не размечен
        "ts": ts,
    }
    if ts_approx:
        row["tsApprox"] = True
    return row


def fetch_morizon(city_slug, rent_type):
    url = MORIZON % (MORIZON_CAT[rent_type], city_slug)
    html = fetch_html(url)
    offers, seen_urls = [], set()
    for m in re.finditer(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            b = json.loads(m.group(1))
        except Exception:
            continue
        # JSON-LD бывает тремя формами: один объект, массив объектов, {"@graph": [...]};
        # "@type" — строка или список (["Product", "Thing"]). Morizon уже менял форму.
        roots = b if isinstance(b, list) else [b]
        nodes = []
        for r in roots:
            if isinstance(r, dict):
                nodes.append(r)
                if isinstance(r.get("@graph"), list):
                    nodes.extend(r["@graph"])
        for node in nodes:
            if not isinstance(node, dict):
                continue
            t = node.get("@type")
            if t != "Product" and not (isinstance(t, list) and "Product" in t):
                continue
            aggregate = node.get("offers")
            items = aggregate.get("offers") if isinstance(aggregate, dict) else None
            if isinstance(items, list):
                for item in items:
                    u = item.get("url") if isinstance(item, dict) else None
                    if u and u not in seen_urls:   # один лот в двух Product-узлах
                        seen_urls.add(u)
                        offers.append(item)
        if offers:
            break
    dates = morizon_dates(html)
    for o in offers:
        mid = MZN_ID_RE.search(o.get("url") or "")
        if mid and mid.group(1) in dates:
            o["_addedAt"], o["_refreshedAt"] = dates[mid.group(1)]
    return offers


# ── дедупликация между площадками: одна квартира на нескольких порталах ─────
# Приоритет представителя: источник (OLX/Otodom богаче полями), затем фото,
# затем свежесть. Так кросс-портальный дубль схлопывается в лучшую карточку.
SOURCE_RANK = {"OLX": 3, "Otodom": 2, "Morizon": 1}


AREA_TOL = 2.0   # м²: 47.5 на Otodom и 48 на OLX — почти наверняка та же квартира


def _rep_score(l):
    return (SOURCE_RANK.get(l.get("source"), 0), bool(l.get("photo")), l.get("ts", 0))


def _fold(s):
    # ascii-фолд для сравнения названий: łódź -> lodz, śródmieście -> srodmiescie
    s = str(s).strip().lower().replace("ł", "l")
    return "".join(c for c in unicodedata.normalize("NFKD", s)
                   if not unicodedata.combining(c))


def _norm_district(d, city=None):
    """Нормализованный район для сравнения; None = неизвестен.
    Morizon иногда кладёт в район сам ГОРОД («Łódź») — это не информация."""
    if not d:
        return None
    x = _fold(d)
    if city and x == _fold(city):
        return None
    return x


# Улица из заголовка — доп. улика для пограничных случаев, когда один портал
# и тот же дом относит к разным районам (у OLX/Otodom/Morizon это расходится
# на границах районов). "ul./al./pl. Name" — 1-3 слова с заглавной буквы;
# заголовки на русском/украинском такого не дают (None), это ожидаемо.
STREET_RE = re.compile(
    r"\b(?:ul\.?|al\.?|pl\.?)\s+"
    r"([A-ZŁŚŻŹĆŃÓĄĘ][\wąćęłńóśźż\-]*"
    r"(?:\s+[A-ZŁŚŻŹĆŃÓĄĘ][\wąćęłńóśźż\-]*){0,2})"
)


def _extract_street(title):
    m = STREET_RE.search(title or "")
    return _fold(m.group(1)) if m else None


def _same_flat(a, b):
    """Совместимы ли две записи (город/тип/цена уже совпали по корзине):
    площадь в допуске, а вторичные сигналы — комнаты, район, улица — не
    расходятся. Неизвестное значение (None) не дисквалифицирует: Morizon не
    всегда даёт комнаты, район у части объявлений пуст. Районы-префиксы
    («Piasta» и «Piasta II» — разная детализация у порталов) считаем
    совместимыми. Точное совпадение улицы из заголовка перекрывает несовпадение
    района — на границе районов порталы называют его по-разному, а адрес
    не врёт. При НЕточной площади (47.5 vs 48) совпадение цены может быть
    случайным — сливаем только с подтверждающей уликой: комнаты, район, улица."""
    diff = abs(a["area"] - b["area"])
    if diff > AREA_TOL:
        return False
    ra, rb = a.get("rooms"), b.get("rooms")
    if ra is not None and rb is not None and ra != rb:
        return False
    da = _norm_district(a.get("district"), a.get("city"))
    db = _norm_district(b.get("district"), b.get("city"))
    district_compat = bool(da and db and (da == db or da.startswith(db) or db.startswith(da)))
    sa, sb = _extract_street(a.get("title")), _extract_street(b.get("title"))
    street_compat = bool(sa and sb and sa == sb)
    if da and db and not district_compat and not street_compat:
        return False
    if diff > 0.01:   # площадь не совпала точно — нужна улика
        return (ra is not None and ra == rb) or district_compat or street_compat
    return True


def _offer_key(url):
    """Ключ объявления Otodom для точной склейки: последний сегмент пути
    (slug-ID…) без query/якоря. None — не ссылка на объявление Otodom."""
    if not url or "otodom.pl" not in url or "/oferta/" not in url:
        return None
    tail = url.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return tail.lower() or None


def dedup_exact(listings):
    """OLX-копия с externalUrl на объявление Otodom, которое тоже есть в ленте,
    — одна квартира: оставляем лучшего представителя по _rep_score."""
    by_key = {}
    for l in listings:
        if l.get("source") == "Otodom":
            k = _offer_key(l.get("url"))
            if k:
                by_key.setdefault(k, l)
    drop = set()
    for l in listings:
        if l.get("source") != "OLX":
            continue
        twin = by_key.get(_offer_key(l.get("extUrl")))
        if twin is None or id(twin) in drop:
            continue
        loser = min((l, twin), key=_rep_score)
        drop.add(id(loser))
    return [l for l in listings if id(l) not in drop]


PRIVATE_MAX = 2   # у «частника» больше 2 живых объявлений — уже не частник


def mark_private(listings):
    """OLX ставит «фирма» только по типу аккаунта (isBusiness). Риелтор с
    обычного аккаунта выглядит частником — у такого продавца несколько разных
    квартир сразу. agency=False («частник») оставляем, только если у ownerId
    не больше PRIVATE_MAX объявлений; иначе None — тип продавца неизвестен."""
    count = {}
    for l in listings:
        if l.get("ownerId"):
            count[l["ownerId"]] = count.get(l["ownerId"], 0) + 1
    for l in listings:
        if l.get("agency") is False and count.get(l.get("ownerId"), 0) > PRIVATE_MAX:
            l["agency"] = None
    return listings


def dedup(listings):
    listings = dedup_exact(listings)
    # Корзина: (город, тип, цена) — точные (цена на порталах совпадает у того
    # же лота). Внутри корзины кластеры по площади ±AREA_TOL, слияние
    # отменяется, если расходятся комнаты или район (false merge дороже
    # false split: пользователь «не видит всё»).
    buckets, singles = {}, []
    for l in listings:
        if l.get("price") is None or l.get("area") is None:
            singles.append(l)               # без цены/площади не дедупим
        else:
            buckets.setdefault((l.get("city"), l.get("type"), l.get("price")), []).append(l)

    out = list(singles)
    for grp in buckets.values():
        if len(grp) == 1:
            out.append(grp[0])
            continue
        # кластеризация от якоря (первый по площади): кандидат сравнивается
        # с ЯКОРЕМ кластера, не с последним членом — исключает транзитивную
        # склейку цепочки 46→48→50
        clusters = []
        for l in sorted(grp, key=lambda x: x["area"]):
            for c in clusters:
                if _same_flat(c[0], l):
                    c.append(l)
                    break
            else:
                clusters.append([l])
        for c in clusters:
            by_src = {}
            for l in c:
                by_src.setdefault(l.get("source"), []).append(l)
            if len(by_src) == 1:
                # все из одного источника — id разные => это РАЗНЫЕ квартиры,
                # случайно совпавшие ценой+площадью; оставляем все
                out.extend(c)
            else:
                # кросс-портальный дубль. Число реальных квартир ≈ макс. записей
                # от одного источника; оставляем столько лучших представителей
                n = max(len(v) for v in by_src.values())
                c.sort(key=_rep_score, reverse=True)
                out.extend(c[:n])
    return out


def selected_cities(env=None):
    """FETCH_CITIES=krakow,lodz -> только эти города; пусто -> все."""
    raw = (os.environ.get("FETCH_CITIES", "") if env is None else env).strip()
    if not raw:
        return list(CITIES)
    want = [c.strip().lower() for c in raw.split(",") if c.strip()]
    unknown = [c for c in want if c not in CITIES]
    if unknown:
        print("WARN FETCH_CITIES: unknown %s (known: %s)" % (",".join(unknown), ",".join(CITIES)))
    return [c for c in want if c in CITIES]


SOURCES = ("olx", "otodom", "morizon")
SOURCE_NAME = {"olx": "OLX", "otodom": "Otodom", "morizon": "Morizon"}
MERGE_TTL_H = 6   # объявления «чужого» источника держим, пока его фетчер жив


def selected_sources(env=None):
    """FETCH_SOURCES=olx,morizon -> только эти источники; пусто -> все.
    Фетчер разделён: OLX+Morizon идут с VPS, Otodom (режет VPS) — с GitHub."""
    raw = (os.environ.get("FETCH_SOURCES", "") if env is None else env).strip()
    if not raw:
        return list(SOURCES)
    want = [x.strip().lower() for x in raw.split(",") if x.strip()]
    unknown = [x for x in want if x not in SOURCES]
    if unknown:
        print("WARN FETCH_SOURCES: unknown %s (known: %s)" % (",".join(unknown), ",".join(SOURCES)))
    return [x for x in SOURCES if x in want]


def load_merge_base(ref):
    """Текущая лента (путь или http(s)-URL). Ошибка = исключение: без базы
    отправлять нельзя — частичный фетчер стёр бы чужие источники."""
    if ref.startswith(("http://", "https://")):
        token = os.environ.get("MERGE_TOKEN", "")   # /api/listings/export по ingest-токену
        return fetch(ref, headers={"X-Ingest-Token": token} if token else None)
    with open(ref, encoding="utf-8") as f:
        return json.load(f)


def part_key(src, city, rent_type):
    return "%s/%s/%s" % (src, city, rent_type)


def merge_foreign(base, own, stats, now=None, done=None, expected=None):
    """Строки источников, которые этот фетчер НЕ собирал, берём из базы, если
    их фетчер отчитывался не позже MERGE_TTL_H назад. Свой источник, не давший
    в этом прогоне ни строки (сайт тормозит/лёг), тоже держим из базы до того же
    срока — иначе один медленный прогон выкидывал сотни объявлений.

    Удержание по частям: done = собранные в этом прогоне части «источник/город/
    тип», expected = все части, которые прогон должен был собрать. Свой источник
    с ok>0, но не дошедший до части (потолок времени, 5xx, бан посреди прогона),
    держит её строки из базы, пока сама часть свежее MERGE_TTL_H (02.12: Morizon
    по дедлайну 360 с потерял недособранные города, 309 -> 156).

    Возвращает (строки, fetched_at, fetched_parts). fetched_at[src] = когда
    источник последний раз дал строки; fetched_parts[часть] = когда часть
    последний раз собрана."""
    now = datetime.now(timezone.utc) if now is None else now
    fetched = dict(base.get("fetched_at") or {})
    for src in SOURCES:   # старый файл без fetched_at: считаем свежим на момент генерации
        fetched.setdefault(src, base.get("generated_at"))
    parts = {k: v for k, v in (base.get("fetched_parts") or {}).items()
             if isinstance(k, str) and v}
    done = set(done or ())
    expected = set(expected or ())
    base_rows = [l for l in base.get("listings") or [] if isinstance(l, dict)]

    def is_fresh(stamp):
        try:
            at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            return (now - at).total_seconds() < MERGE_TTL_H * 3600
        except (TypeError, ValueError):
            return False

    def src_parts(src):
        return [k for k in parts if k.startswith(src + "/")]

    keep, carried = [], {}
    stamp = now.isoformat(timespec="seconds")
    for src in SOURCES:
        name = SOURCE_NAME[src]
        if src in own and stats[src]["ok"] > 0:
            # источник жив: собранные части — свежие, остальные ожидаемые
            # держим из базы по их собственному штампу
            mine = {k for k in expected if k.startswith(src + "/")}
            for k in src_parts(src):
                if k not in mine:
                    parts.pop(k, None)   # город/тип больше не собираем
            held = []
            for k in sorted(mine):
                if k in done:
                    parts[k] = stamp
                    continue
                at = parts.get(k) or fetched.get(src)   # старая база без частей
                if not is_fresh(at):
                    parts.pop(k, None)
                    print("WARN merge: %s stale (fetched_at=%s) -> dropped" % (k, at))
                    continue
                _, city, rent_type = k.split("/", 2)
                rows = [l for l in base_rows if l.get("source") == name
                        and l.get("city") == city and l.get("type") == rent_type]
                held.extend(rows)
                parts[k] = at
            if held:
                keep.extend(held)
                carried[src] = held
            continue
        if not is_fresh(fetched.get(src)):
            print("WARN merge: %s stale (fetched_at=%s) -> dropped" % (src, fetched.get(src)))
            fetched.pop(src, None)
            for k in src_parts(src):
                parts.pop(k, None)
            continue
        rows = [l for l in base_rows if l.get("source") == name]
        keep.extend(rows)
        carried[src] = rows
        if src not in own and isinstance((base.get("sources") or {}).get(src), dict):
            stats[src] = dict(base["sources"][src])   # здоровье чужого источника как было
    for src in own:
        if stats[src]["ok"] > 0:
            fetched[src] = stamp
    print("merge: kept %s from base" % {k: len(v) for k, v in carried.items()})
    return keep, {k: v for k, v in fetched.items() if v}, parts


def new_source_stats():
    return {"olx": {"ok": 0, "errors": 0},
            "otodom": {"ok": 0, "errors": 0},
            "morizon": {"ok": 0, "errors": 0}}


def source_summary_lines(stats):
    """По строке на источник. ok = объявлений до дедупа, errors = упавших
    запросов. ok=0 при errors>0 — источник лёг; ok=0 без ошибок — разметка
    поменялась (парсер тихо ничего не нашёл)."""
    lines = []
    for name, st in stats.items():
        if st["ok"] > 0:
            state = "OK" if not st["errors"] else "PARTIAL"
        else:
            state = "DOWN" if st["errors"] else "EMPTY"
        lines.append("SOURCE %-8s %-7s ok=%d errors=%d" % (name, state, st["ok"], st["errors"]))
    return lines


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(root, "webapp", "data", "listings.json")

    listings, seen = [], set()
    stats = new_source_stats()
    cities = selected_cities()
    srcs = selected_sources()
    merge_ref = os.environ.get("MERGE_FROM", "").strip()
    base = None
    if merge_ref:
        try:
            base = load_merge_base(merge_ref)
        except Exception as e:
            print("FATAL: MERGE_FROM %s unreadable (%s), not posting" % (merge_ref, e))
            sys.exit(1)
    elif len(srcs) < len(SOURCES):
        print("WARN: partial FETCH_SOURCES without MERGE_FROM — other sources will be absent")
    # Площадка ответила 403/429 → источник молчит до следующего прогона:
    # не добиваем остальными городами (OLX с ~09.2026 режет всех, 24 запроса
    # x3 ретрая каждые 5 минут — это уже долбёжка). Обход не делаем.
    blocked = set()
    # общий потолок прогона (FETCH_DEADLINE_S, 0 = нет): по истечении источники
    # останавливаются, собранное уходит — systemd не убивает прогон целиком
    budget = float(os.environ.get("FETCH_DEADLINE_S", "0") or 0)
    deadline = time.monotonic() + budget if budget > 0 else None

    def over(src):
        if src in blocked:
            return True
        if deadline is not None and time.monotonic() > deadline:
            blocked.add(src)
            print("STOP %s: run deadline %ds reached -> rest skipped" % (src, budget))
            return True
        return False

    timeouts = {}
    # части «источник/город/тип»: какие прогон должен собрать и какие собрал —
    # недособранные merge_foreign держит из базы
    cats = {"olx": list(CATEGORIES.values()), "otodom": list(OTODOM_CAT),
            "morizon": list(MORIZON_CAT)}
    expected = {part_key(s_, c, t) for s_ in srcs for c in cities for t in cats[s_]}
    done = set()

    def soft_fail(src, city_slug, rent_type, e):
        """Ошибка запроса. Два таймаута или 5xx подряд — сайт тормозит или
        лежит: источник молчит до следующего прогона, не долбим его по всем
        городам (02.12 Morizon: 503 на 16 страниц x 3 попытки)."""
        print("WARN %s %s/%s: %s" % (src, city_slug, rent_type, e))
        stats[src]["errors"] += 1
        slow = (isinstance(e, (TimeoutError, socket.timeout)) or "timed out" in str(e)
                or (isinstance(e, urllib.error.HTTPError) and e.code >= 500))
        timeouts[src] = timeouts.get(src, 0) + 1 if slow else 0
        if timeouts[src] >= 2:
            blocked.add(src)
            print("STOP %s: %d timeouts/5xx in a row -> source paused until next run" % (
                src, timeouts[src]))

    def stop(src, city_slug, rent_type, e):
        blocked.add(src)
        stats[src]["errors"] += 1
        print("STOP %s: %s on %s/%s -> source paused until next run" % (
            src, e, city_slug, rent_type))

    # ── OLX ──
    for city_slug in (cities if "olx" in srcs else []):
        for rent_type in CATEGORIES.values():
            if over("olx"):
                break
            try:
                data = {"data": fetch_olx_html(city_slug, rent_type)}
            except Blocked as e:
                stop("olx", city_slug, rent_type, e)
                break
            except Exception as e:
                soft_fail("olx", city_slug, rent_type, e)
                continue
            timeouts["olx"] = 0
            done.add(part_key("olx", city_slug, rent_type))
            got = 0
            for offer in data.get("data") or []:
                if not offer.get("id") or offer["id"] in seen:
                    continue  # без id или дубль — иначе KeyError валил бы прогон
                seen.add(offer["id"])
                row = normalize(offer, city_slug, rent_type)
                if row:
                    listings.append(row)
                    got += 1
            stats["olx"]["ok"] += got
            print("olx %s %s: %d" % (city_slug, rent_type, got))
            time.sleep(float(os.environ.get("OLX_PAUSE", "2")))   # страница большая — не частим

    # ── Otodom (квартиры и комнаты) ──
    for city_slug in (cities if "otodom" in srcs else []):
        for rent_type in OTODOM_CAT:
            if over("otodom"):
                break
            try:
                items = fetch_otodom(city_slug, rent_type)
            except Blocked as e:
                stop("otodom", city_slug, rent_type, e)
                break
            except Exception as e:
                soft_fail("otodom", city_slug, rent_type, e)
                continue
            timeouts["otodom"] = 0
            done.add(part_key("otodom", city_slug, rent_type))
            got = 0
            for item in otodom_ordered(items):
                row = normalize_otodom(item, city_slug, rent_type)
                # промо-плитка hpr = то же объявление под другим id: ловим по url
                if row and row["id"] not in seen and row["url"] not in seen:
                    seen.add(row["id"])
                    seen.add(row["url"])
                    listings.append(row)
                    got += 1
            stats["otodom"]["ok"] += got
            print("otodom %s %s: %d" % (city_slug, rent_type, got))
            time.sleep(float(os.environ.get("OTODOM_PAUSE", "0.5")))

    # ── Morizon (квартиры и комнаты) ──
    for city_slug in (cities if "morizon" in srcs else []):
        for rent_type in MORIZON_CAT:
            if over("morizon"):
                break
            try:
                offers = fetch_morizon(city_slug, rent_type)
            except Blocked as e:
                stop("morizon", city_slug, rent_type, e)
                break
            except Exception as e:
                soft_fail("morizon", city_slug, rent_type, e)
                continue
            timeouts["morizon"] = 0
            done.add(part_key("morizon", city_slug, rent_type))
            got = 0
            for offer in offers:
                row = normalize_morizon(offer, city_slug, rent_type)
                if row and row["id"] not in seen:
                    seen.add(row["id"])
                    listings.append(row)
                    got += 1
            stats["morizon"]["ok"] += got
            print("morizon %s %s: %d" % (city_slug, rent_type, got))
            time.sleep(float(os.environ.get("MORIZON_PAUSE", "0.5")))

    own_count = len(listings)
    fetched_at, fetched_parts = {}, {}
    if base is not None:
        foreign, fetched_at, fetched_parts = merge_foreign(
            base, srcs, stats, done=done, expected=expected)
        ids = {l["id"] for l in listings}
        listings.extend(l for l in foreign if l.get("id") not in ids)
    if not own_count:   # свои источники все пустые — чужое не переотправляем
        listings = []
    if not listings:
        for line in source_summary_lines(stats):
            print(line)
        print("FATAL: 0 listings, keeping previous file")
        sys.exit(1)

    # вклад источников ДО дедупа
    def by_src(rows):
        d = {}
        for l in rows:
            d[l.get("source")] = d.get(l.get("source"), 0) + 1
        return d
    before = len(listings)
    raw = by_src(listings)
    listings = mark_private(dedup(listings))
    kept = by_src(listings)
    print("dedup: %d -> %d (-%d cross-portal duplicates)" % (
        before, len(listings), before - len(listings)))
    print("  by source raw:", raw, "| kept:", kept)

    listings.sort(key=lambda l: l["ts"], reverse=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "OLX + Otodom + Morizon",
        "count": len(listings),
        "listings": listings,
        "sources": stats,
    }
    if fetched_at:
        payload["fetched_at"] = fetched_at
    if fetched_parts:
        payload["fetched_parts"] = fetched_parts
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, out_path)  # атомарно: Caddy не отдаст недописанный файл
    src = {}
    for l in listings:
        src[l.get("source")] = src.get(l.get("source"), 0) + 1
    print("OK: %d listings %s -> %s" % (len(listings), src, out_path))
    # один упавший источник не роняет прогон (exit 0), но виден здесь и в
    # payload["sources"] — бэкенд алертит на ok=0
    for line in source_summary_lines(stats):
        print(line)


if __name__ == "__main__":
    main()
