#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сборщик публичных карточек организаций из Яндекс Карт.
Запуск рассчитан на GitHub Actions, не требует локального браузера.
Не обходит CAPTCHA и не пытается получать закрытые данные.
"""
from __future__ import annotations

import asyncio
import csv
import html
import json
import logging
import os
import random
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

CITY = os.getenv("CITY", "Москва").strip()
QUERY = os.getenv("QUERY", "стоматология").strip()
LIMIT = max(1, min(int(os.getenv("LIMIT", "30")), 200))
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

OUT_DIR = Path("output")
OUT_DIR.mkdir(exist_ok=True)
CSV_PATH = OUT_DIR / "leads.csv"
DB_PATH = Path("leads.db")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("yandex-leads")

MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Mobile Safari/537.36"
)
MAPS_URL = "https://yandex.ru/maps/"
CAPTCHA_MARKERS = (
    "подтвердите, что вы не робот",
    "я не робот",
    "captcha",
    "smartcaptcha",
    "робот",
    "проверка безопасности",
)
SOCIAL_HOSTS = (
    "vk.com", "m.vk.com", "instagram.com", "www.instagram.com",
    "wa.me", "api.whatsapp.com", "t.me", "telegram.me",
    "2gis.ru", "2gis.kz", "avito.ru", "www.avito.ru",
)
PHONE_RE = re.compile(r"(?<!\d)(?:\+?7|8)?[\s(.-]*\d{3}[\s).-]*\d{3}[\s.-]*\d{2}[\s.-]*\d{2}(?!\d)")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)

stats = {
    "network_payloads": 0,
    "network_orgs": 0,
    "dom_cards": 0,
    "collected": 0,
    "filtered_site": 0,
    "filtered_no_phone": 0,
    "duplicates": 0,
    "captcha": False,
    "errors": [],
    "osm_fallback": False,
}


def normalize_phone(raw: str) -> str:
    """Приводит российский номер к +7XXXXXXXXXX; неподходящие номера отбрасывает."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits[0] in ("7", "8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    else:
        return ""
    if len(digits) != 11 or digits[0] != "7":
        return ""
    return "+" + digits


def extract_phones(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, str):
        for match in PHONE_RE.findall(value):
            normalized = normalize_phone(match)
            if normalized and normalized not in found:
                found.append(normalized)
    elif isinstance(value, list):
        for item in value:
            found.extend(extract_phones(item))
    elif isinstance(value, dict):
        for key, item in value.items():
            if any(word in str(key).lower() for word in ("phone", "телефон", "number")):
                found.extend(extract_phones(item))
            elif isinstance(item, (dict, list)):
                found.extend(extract_phones(item))
    return list(dict.fromkeys(found))


def flatten_strings(value: Any, depth: int = 0) -> list[str]:
    if depth > 8:
        return []
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, list):
        for item in value:
            out.extend(flatten_strings(item, depth + 1))
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(flatten_strings(item, depth + 1))
    return out


def first_text(obj: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for nested in ("text", "name", "value", "formatted"):
                v = value.get(nested)
                if isinstance(v, str) and v.strip():
                    return v.strip()
    return ""


def website_values(obj: dict) -> list[str]:
    values: list[str] = []
    for key, value in obj.items():
        low = str(key).lower()
        if any(s in low for s in ("website", "web_site", "url", "сайт")):
            if isinstance(value, str):
                values.append(value)
            elif isinstance(value, list):
                values.extend(str(x) for x in value if isinstance(x, str))
            elif isinstance(value, dict):
                values.extend(flatten_strings(value))
        elif isinstance(value, (dict, list)):
            values.extend(website_values(value))
    return [v.strip() for v in values if v and v.strip()]


def is_normal_website(values: list[str]) -> bool:
    """Сайт считается нормальным, если среди контактов есть не-социальный домен."""
    for raw in values:
        candidate = raw.strip()
        if not candidate:
            continue
        if not re.match(r"^https?://", candidate, re.I):
            candidate = "https://" + candidate
        host = (urlparse(candidate).hostname or "").lower()
        if not host:
            continue
        host = host.removeprefix("www.")
        if any(host == social or host.endswith("." + social) for social in SOCIAL_HOSTS):
            continue
        # Невалидные текстовые значения не считаем сайтом.
        if "." in host and " " not in host:
            return True
    return False


def find_org_dicts(payload: Any) -> list[dict]:
    """Эвристически находит объекты организаций в разных версиях JSON-ответов."""
    found: list[dict] = []
    seen_ids: set[str] = set()

    def walk(node: Any, depth: int = 0):
        if depth > 14:
            return
        if isinstance(node, dict):
            name = first_text(node, ("name", "title", "org_name", "short_name"))
            keys = {str(k).lower() for k in node}
            has_contactish = any(
                any(w in k for w in ("phone", "contact", "address", "website", "url"))
                for k in keys
            )
            if name and has_contactish:
                ident = str(node.get("id") or node.get("uri") or f"{name}:{len(found)}")
                if ident not in seen_ids:
                    seen_ids.add(ident)
                    found.append(node)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(payload)
    return found


def parse_org_object(obj: dict) -> dict | None:
    name = first_text(obj, ("name", "title", "org_name", "short_name"))
    if not name:
        return None

    phones = extract_phones(obj)
    # Дополнительно проверяем строки, вложенные в телефонные поля.
    if not phones:
        for key, value in obj.items():
            if "phone" in str(key).lower() or "телефон" in str(key).lower():
                phones.extend(extract_phones(value))
    phones = list(dict.fromkeys(phones))

    address = first_text(obj, ("address_name", "address", "full_address", "formatted_address"))
    if not address:
        for key, value in obj.items():
            if "address" in str(key).lower() and isinstance(value, dict):
                address = first_text(value, ("formatted", "text", "name"))
                if address:
                    break

    rating = first_text(obj, ("rating", "rating_value", "score"))
    reviews = first_text(obj, ("review_count", "reviews_count", "reviewsCount", "count_reviews"))
    card_url = first_text(obj, ("url", "card_url", "permalink", "link"))
    if card_url and card_url.startswith("/"):
        card_url = urljoin(MAPS_URL, card_url)
    if card_url and "yandex" not in urlparse(card_url).netloc:
        card_url = ""

    websites = website_values(obj)
    # Не принимаем общие URL карточки/карт за сайт компании.
    websites = [
        u for u in websites
        if not any(x in u.lower() for x in ("yandex.ru/maps", "yandex.com/maps"))
    ]

    return {
        "name": name,
        "phones": phones,
        "address": address,
        "rating": rating,
        "reviews": reviews,
        "websites": websites,
        "card_url": card_url,
    }


def init_db() -> sqlite3.Connection:
    """Создаёт новую базу с нуля, не пытаясь мигрировать старую схему."""
    if DB_PATH.exists():
        DB_PATH.unlink()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE organizations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT NOT NULL UNIQUE,
            address TEXT,
            rating TEXT,
            reviews TEXT,
            card_url TEXT,
            city TEXT,
            niche TEXT,
            source TEXT,
            created_at INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE run_info (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT, niche TEXT, requested_limit INTEGER,
            collected INTEGER, exported INTEGER, created_at INTEGER
        )
    """)
    conn.commit()
    return conn


async def inspect_response(response, network_payloads: list[Any]):
    try:
        url = response.url.lower()
        if not any(word in url for word in ("search", "maps/api", "organizations", "org", "suggest")):
            return
        if response.status >= 400:
            return
        content_type = response.headers.get("content-type", "").lower()
        if "json" not in content_type and not any(x in url for x in ("search", "organizations")):
            return
        body = await response.text()
        if len(body) > 15_000_000:
            return
        try:
            payload = json.loads(body)
        except Exception:
            return
        network_payloads.append(payload)
        stats["network_payloads"] += 1
    except Exception as exc:
        stats["errors"].append(f"response: {type(exc).__name__}")


async def detect_captcha(page) -> bool:
    try:
        title = (await page.title()).lower()
        body = (await page.locator("body").inner_text(timeout=3000)).lower()
        sample = title + " " + body[:12000]
        return any(marker in sample for marker in CAPTCHA_MARKERS)
    except Exception:
        return False


async def collect_dom_cards(page) -> list[dict]:
    selectors = [
        '[class*="search-snippet-view"]',
        '[class*="business-card-view"]',
        '[class*="orgpage"]',
        '[data-testid*="serp"]',
    ]
    cards = []
    for selector in selectors:
        try:
            loc = page.locator(selector)
            count = min(await loc.count(), 300)
            if count:
                for i in range(count):
                    card = loc.nth(i)
                    try:
                        text = (await card.inner_text(timeout=1200)).strip()
                        if len(text) < 3:
                            continue
                        links = await card.locator("a").evaluate_all(
                            "(els) => els.map(a => ({href:a.href, text:(a.innerText||'').trim()}))"
                        )
                        hrefs = [x.get("href", "") for x in links if x.get("href")]
                        name = ""
                        for item in links:
                            if item.get("text") and len(item["text"]) < 180:
                                name = item["text"]
                                break
                        if not name:
                            name = text.splitlines()[0][:180]
                        phones = extract_phones(text)
                        address = ""
                        lines = [x.strip() for x in text.splitlines() if x.strip()]
                        for line in lines[1:]:
                            if any(w in line.lower() for w in ("улица", "проспект", "шоссе", "переулок", "дом", "ул.", "пр-т")):
                                address = line[:300]
                                break
                        rating_match = re.search(r"(?<!\d)([0-5][.,]\d)\s*(?:\(|$)", text)
                        review_match = re.search(r"(\d[\d\s]*)\s*(?:отзыв|оцен)", text, re.I)
                        website_links = [
                            h for h in hrefs
                            if not any(x in h.lower() for x in ("yandex.ru/maps", "yandex.com/maps"))
                        ]
                        card_url = next((h for h in hrefs if "yandex." in urlparse(h).netloc), "")
                        cards.append({
                            "name": name,
                            "phones": phones,
                            "address": address,
                            "rating": rating_match.group(1) if rating_match else "",
                            "reviews": re.sub(r"\s+", "", review_match.group(1)) if review_match else "",
                            "websites": website_links,
                            "card_url": card_url,
                        })
                    except Exception:
                        continue
                if cards:
                    break
        except Exception:
            continue
    stats["dom_cards"] += len(cards)
    return cards


async def search_yandex() -> tuple[list[dict], bool]:
    payloads: list[Any] = []
    records: list[dict] = []
    captcha = False
    search_text = f"{QUERY} {CITY}".strip()
    url = MAPS_URL + "?text=" + quote(search_text)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"
        ])
        context = await browser.new_context(
            user_agent=MOBILE_UA,
            viewport={"width": 390, "height": 844},
            device_scale_factor=1,
            is_mobile=True,
            has_touch=True,
            locale="ru-RU",
            timezone_id="Europe/Moscow",
        )
        page = await context.new_page()
        page.on("response", lambda response: asyncio.create_task(inspect_response(response, payloads)))

        try:
            log.info("Открываю Яндекс Карты: %s", search_text)
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(random.randint(2500, 4000))
            captcha = await detect_captcha(page)
            if captcha:
                log.warning("Обнаружена CAPTCHA/проверка безопасности. Сбор прекращён.")
                stats["captcha"] = True
                await browser.close()
                return [], True

            # Несколько циклов прокрутки: интерфейс может подгружать карточки постепенно.
            for step in range(12):
                if await detect_captcha(page):
                    captcha = True
                    stats["captcha"] = True
                    log.warning("Обнаружена CAPTCHA во время прокрутки.")
                    break
                await page.mouse.wheel(0, random.randint(550, 850))
                await page.wait_for_timeout(random.randint(2000, 4000))
                # Иногда карточки находятся во внутреннем скролл-контейнере.
                try:
                    await page.locator("body").evaluate(
                        "(el) => { const nodes=[...document.querySelectorAll('*')]; "
                        "const n=nodes.find(x=>x.scrollHeight>x.clientHeight+250 && "
                        "getComputedStyle(x).overflowY!=='visible'); if(n) n.scrollTop=n.scrollHeight; }"
                    )
                except Exception:
                    pass
                await page.wait_for_timeout(random.randint(1000, 1800))
                dom = await collect_dom_cards(page)
                records.extend(dom)
                network_count = sum(len(find_org_dicts(x)) for x in payloads)
                if len(records) >= LIMIT or network_count >= LIMIT:
                    # Ещё одна короткая пауза, чтобы завершились сетевые ответы.
                    await page.wait_for_timeout(1200)
                    break

            # Финальная проверка после возможной капчи/паузы.
            captcha = captcha or await detect_captcha(page)
            if captcha:
                stats["captcha"] = True

            for payload in payloads:
                for obj in find_org_dicts(payload):
                    parsed = parse_org_object(obj)
                    if parsed:
                        records.append(parsed)
                        stats["network_orgs"] += 1

            records.extend(await collect_dom_cards(page))
        except PlaywrightTimeoutError as exc:
            stats["errors"].append(f"timeout: {str(exc)[:180]}")
            log.warning("Таймаут загрузки Яндекс Карт; использую уже полученные данные.")
        except Exception as exc:
            stats["errors"].append(f"yandex: {type(exc).__name__}: {str(exc)[:180]}")
            log.exception("Ошибка при работе с Яндекс Картами.")
        finally:
            await browser.close()

    return records, captcha


def clean_record(record: dict) -> dict | None:
    name = re.sub(r"\s+", " ", str(record.get("name") or "")).strip()
    phones = record.get("phones") or []
    if isinstance(phones, str):
        phones = extract_phones(phones)
    normalized = []
    for p in phones:
        np = normalize_phone(str(p))
        if np and np not in normalized:
            normalized.append(np)
    if not name:
        return None
    return {
        "name": name[:250],
        "phones": normalized,
        "address": re.sub(r"\s+", " ", str(record.get("address") or "")).strip()[:500],
        "rating": str(record.get("rating") or "")[:30],
        "reviews": str(record.get("reviews") or "")[:30],
        "websites": record.get("websites") or [],
        "card_url": str(record.get("card_url") or "").strip(),
    }


def osm_fallback() -> list[dict]:
    """Упрощённый резервный поиск; запускается только если Яндекс не извлёк карточек."""
    log.warning("Яндекс не вернул ни одной организации. Запускаю резервный OSM/Overpass.")
    stats["osm_fallback"] = True
    headers = {"User-Agent": "YandexLeadFinder/1.0 (GitHub Actions; contact: none)"}
    try:
        geo = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": CITY, "format": "json", "limit": 1, "accept-language": "ru", "countrycodes": "ru"},
            headers=headers, timeout=25,
        )
        geo.raise_for_status()
        places = geo.json()
        if not places:
            log.warning("OSM: город не найден.")
            return []
        place = places[0]
        if place.get("osm_type") == "relation":
            area_decl = f"area(id:{3600000000 + int(place['osm_id'])})->.searchArea;"
            area_filter = "(area.searchArea)"
        else:
            lat, lon = float(place["lat"]), float(place["lon"])
            area_decl = ""
            area_filter = f"({lat-0.08},{lon-0.12},{lat+0.08},{lon+0.12})"

        niche = QUERY.lower()
        category = None
        if any(x in niche for x in ("стомат", "зуб")):
            category = '["amenity"="dentist"]'
        elif "сантех" in niche:
            category = '["craft"="plumber"]'
        elif any(x in niche for x in ("автосервис", "сто", "ремонт авто")):
            category = '["shop"="car_repair"]'
        elif "шиномонтаж" in niche:
            category = '["shop"="tyres"]'
        elif any(x in niche for x in ("парикмах", "барбер", "салон красот")):
            category = '["shop"="hairdresser"]'
        elif any(x in niche for x in ("кафе",)):
            category = '["amenity"="cafe"]'
        elif "ресторан" in niche:
            category = '["amenity"="restaurant"]'
        else:
            words = re.findall(r"[а-яёa-z]{4,}", niche)
            if not words:
                return []
            pattern = "|".join(re.escape(w[:6]) for w in words[:4])
            category = f'["name"~"{pattern}",i]'

        query = (
            '[out:json][timeout:45];' + area_decl +
            f'(nwr{category}["phone"]{area_filter};'
            f'nwr{category}["contact:phone"]{area_filter};);'
            "out center tags 250;"
        )
        overpass = requests.post(
            "https://overpass-api.de/api/interpreter",
            data={"data": query}, headers=headers, timeout=75,
        )
        overpass.raise_for_status()
        elements = overpass.json().get("elements", [])
        out = []
        for item in elements:
            tags = item.get("tags") or {}
            name = tags.get("name")
            if not name:
                continue
            phone_values = tags.get("phone") or tags.get("contact:phone") or ""
            phones = extract_phones(phone_values)
            website = tags.get("website") or tags.get("contact:website") or ""
            street = " ".join(x for x in (tags.get("addr:street"), tags.get("addr:housenumber")) if x)
            out.append({
                "name": name,
                "phones": phones,
                "address": ", ".join(x for x in (CITY, street) if x),
                "rating": "",
                "reviews": "",
                "websites": [website] if website else [],
                "card_url": f"https://www.openstreetmap.org/{item.get('type')}/{item.get('id')}",
            })
        log.info("OSM вернул %d объектов до фильтрации.", len(out))
        return out
    except Exception as exc:
        stats["errors"].append(f"osm: {type(exc).__name__}: {str(exc)[:180]}")
        log.warning("Резервный OSM-поиск не удался: %s", exc)
        return []


def filter_and_store(records: list[dict], conn: sqlite3.Connection) -> list[dict]:
    accepted: list[dict] = []
    seen_phones: set[str] = set()
    for raw in records:
        item = clean_record(raw)
        if not item:
            continue
        if not item["phones"]:
            stats["filtered_no_phone"] += 1
            continue
        if is_normal_website(item["websites"]):
            stats["filtered_site"] += 1
            continue
        for phone in item["phones"]:
            if phone in seen_phones:
                stats["duplicates"] += 1
                continue
            seen_phones.add(phone)
            lead = {
                "name": item["name"],
                "phone": phone,
                "address": item["address"],
                "rating": item["rating"],
                "reviews": item["reviews"],
                "card_url": item["card_url"],
                "city": CITY,
                "niche": QUERY,
                "source": "OSM fallback" if stats["osm_fallback"] else "Yandex Maps",
            }
            try:
                conn.execute(
                    """INSERT INTO organizations
                    (name,phone,address,rating,reviews,card_url,city,niche,source,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        lead["name"], lead["phone"], lead["address"], lead["rating"],
                        lead["reviews"], lead["card_url"], CITY, QUERY, lead["source"], int(time.time()),
                    ),
                )
                accepted.append(lead)
            except sqlite3.IntegrityError:
                stats["duplicates"] += 1
            if len(accepted) >= LIMIT:
                break
        if len(accepted) >= LIMIT:
            break
    conn.commit()
    return accepted


def write_csv(rows: list[dict]) -> None:
    fields = [
        "Название", "Телефон", "Адрес", "Рейтинг", "Отзывы",
        "Ссылка на карточку", "Город", "Ниша",
    ]
    with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(fields)
        for row in rows:
            writer.writerow([
                row["name"], row["phone"], row["address"], row["rating"],
                row["reviews"], row["card_url"], row["city"], row["niche"],
            ])
    log.info("CSV сохранён: %s (%d строк).", CSV_PATH, len(rows))


def telegram_send(rows: list[dict]) -> bool:
    if not BOT_TOKEN or not CHAT_ID:
        log.warning("Telegram не настроен: отсутствует TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID.")
        return False
    api = f"https://api.telegram.org/bot{BOT_TOKEN}"
    count = len(rows)
    message = (
        f"Найдено {count} компаний без нормального сайта.\n"
        f"Город: {CITY}\nНиша: {QUERY}\n"
        f"Источник: {'OSM (резерв)' if stats['osm_fallback'] else 'Яндекс Карты'}"
    )
    try:
        response = requests.post(
            api + "/sendMessage",
            data={"chat_id": CHAT_ID, "text": message},
            timeout=25,
        )
        response.raise_for_status()
        with CSV_PATH.open("rb") as file:
            upload = requests.post(
                api + "/sendDocument",
                data={"chat_id": CHAT_ID, "caption": f"Лиды: {CITY} — {QUERY}"},
                files={"document": ("leads.csv", file, "text/csv")},
                timeout=60,
            )
        upload.raise_for_status()
        data = upload.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("description", "Telegram API вернул ok=false"))
        log.info("CSV отправлен в Telegram.")
        return True
    except Exception as exc:
        log.error("Не удалось отправить файл в Telegram: %s", exc)
        return False


async def main():
    if not CITY or not QUERY:
        raise SystemExit("CITY и QUERY не должны быть пустыми.")
    log.info("Старт: город=%s; ниша=%s; лимит=%d", CITY, QUERY, LIMIT)
    conn = init_db()
    try:
        raw_records, captcha = await search_yandex()
        stats["collected"] = len(raw_records)
        log.info("Яндекс: извлечено объектов до фильтрации: %d", len(raw_records))

        # OSM включается только если Яндекс вообще не извлёк ни одной организации.
        if not raw_records:
            raw_records = osm_fallback()

        rows = filter_and_store(raw_records, conn)
        stats["exported"] = len(rows)
        conn.execute(
            "INSERT INTO run_info(city,niche,requested_limit,collected,exported,created_at) VALUES(?,?,?,?,?,?)",
            (CITY, QUERY, LIMIT, stats["collected"], len(rows), int(time.time())),
        )
        conn.commit()
        write_csv(rows)
        telegram_ok = telegram_send(rows)

        log.info("========== ИТОГ ==========")
        log.info("Собрано из источника: %d", stats["collected"])
        log.info("Отфильтровано без телефона: %d", stats["filtered_no_phone"])
        log.info("Отфильтровано с нормальным сайтом: %d", stats["filtered_site"])
        log.info("Дубликатов телефонов: %d", stats["duplicates"])
        log.info("Итоговых компаний: %d", len(rows))
        log.info("CAPTCHA: %s", "ДА" if (captcha or stats["captcha"]) else "нет")
        log.info("OSM fallback: %s", "ДА" if stats["osm_fallback"] else "нет")
        log.info("Telegram: %s", "отправлено" if telegram_ok else "не отправлено")
        if stats["errors"]:
            log.warning("Ошибки/предупреждения: %s", " | ".join(stats["errors"]))
        if captcha:
            log.warning("Часть выдачи могла остаться несобранной из-за CAPTCHA.")
        if not rows:
            log.warning("Подходящих организаций не найдено. CSV содержит только заголовки.")
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.warning("Остановлено пользователем.")
        sys.exit(130)
