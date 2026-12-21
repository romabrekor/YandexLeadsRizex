import argparse
import csv
import os
import re
import time
from urllib.parse import quote, urljoin, urlparse

import requests
from playwright.sync_api import sync_playwright


PHONE = re.compile(
    r"(?<!\d)(?:\+?7|8)[\s().-]*(?:\d[\s().-]*){10}(?!\d)"
)

SOCIAL = (
    "vk.com",
    "instagram.com",
    "wa.me",
    "t.me",
    "telegram.me",
    "youtube.com",
    "ok.ru",
    "facebook.com",
)

ORG_URL = re.compile(
    r"^/maps/org/[^/]+/\d+/?$"
)

FIELDS = [
    "name",
    "phone",
    "address",
    "rating",
    "reviews",
    "card_url",
    "city",
    "niche",
    "website",
    "description",
    "status",
]


def log(message):
    print(message, flush=True)


def phone_norm(value):
    digits = re.sub(r"\D", "", value or "")

    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]

    if len(digits) == 10:
        digits = "7" + digits

    if len(digits) == 11 and digits[0] == "7":
        return "+" + digits

    return ""


def real_site(url):
    if not url:
        return False

    host = urlparse(url).netloc.lower()
    host = host.split(":")[0]

    if not host:
        return False

    if any(x in host for x in SOCIAL):
        return False

    if "yandex." in host:
        return False

    return True


def canonical_org_url(href):
    if not href:
        return ""

    full = urljoin("https://yandex.ru", href)
    parsed = urlparse(full)

    if not ORG_URL.fullmatch(parsed.path):
        return ""

    return "https://yandex.ru" + parsed.path


def get_cards(page, limit):
    out = {}

    links = page.locator('a[href*="/maps/org/"]')
    count = links.count()

    log(f"Ссылок /maps/org/: {count}")

    for i in range(count):
        try:
            a = links.nth(i)

            href = canonical_org_url(
                a.get_attribute("href") or ""
            )

            if not href or href in out:
                continue

            name = (
                a.inner_text(timeout=1500) or ""
            ).strip().split("\n")[0].strip()

            if not name:
                name = a.get_attribute("aria-label") or ""

            if not name:
                continue

            snippet = a.evaluate("""
                e => {
                    let n = e;

                    for (
                        let i = 0;
                        i < 7 && n;
                        i++, n = n.parentElement
                    ) {
                        let t = (n.innerText || '').trim();

                        if (t.length > 30 && t.length < 3000) {
                            return t;
                        }
                    }

                    return e.innerText || '';
                }
            """)

            out[href] = {
                "name": name[:180],
                "card_url": href,
                "description": snippet[:1200],
            }

            if len(out) >= limit:
                break

        except Exception as e:
            log(f"Ошибка сбора карточки: {e}")

    return list(out.values())


def detail(context, item, city, niche):
    p = context.new_page()

    x = {
        "name": item["name"],
        "phone": "",
        "address": "",
        "rating": "",
        "reviews": "",
        "website": "",
        "card_url": item["card_url"],
        "city": city,
        "niche": niche,
        "description": item["description"],
        "status": "",
    }

    try:
        p.goto(
            item["card_url"],
            wait_until="domcontentloaded",
            timeout=30000,
        )

        p.wait_for_timeout(1800)

        body = p.locator("body").inner_text(timeout=7000)

        # Телефон из текста страницы
        for match in PHONE.finditer(body):
            phone = phone_norm(match.group())

            if phone:
                x["phone"] = phone
                break

        # Телефон из tel-ссылок
        if not x["phone"]:
            tel_links = p.locator('a[href^="tel:"]')

            for i in range(min(tel_links.count(), 20)):
                try:
                    href = tel_links.nth(i).get_attribute("href") or ""
                    phone = phone_norm(href)

                    if phone:
                        x["phone"] = phone
                        break

                except Exception:
                    pass

        lines = [
            z.strip()
            for z in body.splitlines()
            if z.strip()
        ]

        for z in lines:
            if (
                not x["address"]
                and any(
                    k in z.lower()
                    for k in (
                        "улица",
                        "проспект",
                        "переулок",
                        "шоссе",
                        "площадь",
                        "набережная",
                        "бульвар",
                    )
                )
                and len(z) < 200
            ):
                x["address"] = z

            if (
                not x["rating"]
                and re.fullmatch(r"[0-5][,.][0-9]", z)
            ):
                x["rating"] = z.replace(",", ".")

            if (
                not x["reviews"]
                and re.search(r"\d+\s+(отзыв|оцен)", z.lower())
            ):
                x["reviews"] = z

        # Поиск внешнего сайта
        links = p.locator('a[href^="http"]')

        for i in range(min(links.count(), 150)):
            try:
                url = links.nth(i).get_attribute("href") or ""

                if real_site(url):
                    x["website"] = url
                    break

            except Exception:
                pass

        if not x["phone"]:
            x["status"] = "Нет телефона"
        elif x["website"]:
            x["status"] = "Есть сайт"
        else:
            x["status"] = "Подходит"

        log(
            f"ДЕТАЛИ: {x['name']} | "
            f"Телефон: {x['phone'] or 'НЕТ'} | "
            f"Сайт: {x['website'] or 'НЕТ'} | "
            f"Статус: {x['status']}"
        )

    except Exception as e:
        x["status"] = "Ошибка карточки"
        log(f"Ошибка {item['name']}: {e}")

    finally:
        p.close()

    return x


def save_csv(filename, rows):
    with open(
        filename,
        "w",
        newline="",
        encoding="utf-8-sig",
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=FIELDS,
            extrasaction="ignore",
        )

        writer.writeheader()
        writer.writerows(rows)

    log(f"Сохранён {filename}: {len(rows)} строк")


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--city",
        default=os.getenv("CITY", "Москва"),
    )

    parser.add_argument(
        "--query",
        default=os.getenv("QUERY", "сантехника"),
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=int(os.getenv("LIMIT", "30")),
    )

    args = parser.parse_args()

    limit = max(1, min(args.limit, 100))

    cards = []
    all_rows = []
    captcha = False

    log("=== НАЧАЛО ПАРСИНГА ===")
    log(f"Город: {args.city}")
    log(f"Ниша: {args.query}")
    log(f"Лимит: {limit}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox"],
        )

        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Linux; Android 13; Mobile) "
                "AppleWebKit/537.36 Chrome/120.0.0.0 "
                "Mobile Safari/537.36"
            ),
            viewport={"width": 390, "height": 844},
            locale="ru-RU",
        )

        page = context.new_page()

        try:
            url = (
                "https://yandex.ru/maps/?text="
                + quote(args.query + " " + args.city)
            )

            log("Открываю Яндекс Карты...")

            page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=45000,
            )

            page.wait_for_timeout(4500)

            log(f"URL: {page.url}")
            log(f"Заголовок: {page.title()}")

            previous_count = 0
            unchanged = 0

            for attempt in range(12):
                body = (
                    page.locator("body").inner_text(timeout=5000)
                    or ""
                ).lower()

                if (
                    "подтвердите, что запросы отправляли вы" in body
                    or ("робот" in body and "провер" in body)
                ):
                    captcha = True
                    log("ОБНАРУЖЕНА CAPTCHA")
                    break

                cards = get_cards(page, limit)

                count = len(cards)

                log(
                    f"Прокрутка {attempt + 1}/12: "
                    f"{count}/{limit}"
                )

                if count >= limit:
                    break

                if count == previous_count:
                    unchanged += 1
                else:
                    unchanged = 0

                if unchanged >= 3:
                    log("Новые карточки больше не появляются")
                    break

                previous_count = count

                page.mouse.wheel(0, 1300)
                page.wait_for_timeout(2000)

            cards = get_cards(page, limit)

            log(f"=== НАЙДЕНО КАРТОЧЕК: {len(cards)} ===")

            for i, item in enumerate(cards, 1):
                log(f"Проверка {i}/{len(cards)}: {item['name']}")

                result = detail(
                    context,
                    item,
                    args.city,
                    args.query,
                )

                all_rows.append(result)

                time.sleep(0.5)

        finally:
            context.close()
            browser.close()

    # Удаляем дубликаты по телефону.
    unique = {}
    for row in all_rows:
        key = row["phone"] or row["card_url"]
        unique[key] = row

    all_rows = list(unique.values())

    # Все найденные организации, включая неподходящие.
    save_csv("leads_all.csv", all_rows)

    # Только компании с телефоном и без сайта.
    qualified = [
        row
        for row in all_rows
        if row["phone"] and not row["website"]
    ]

    save_csv("leads.csv", qualified)

    log("=== ИТОГ ===")
    log(f"Найдено карточек: {len(cards)}")
    log(f"Обработано организаций: {len(all_rows)}")
    log(f"С телефонами: {sum(bool(x['phone']) for x in all_rows)}")
    log(f"С сайтами: {sum(bool(x['website']) for x in all_rows)}")
    log(f"Подходящих лидов: {len(qualified)}")

    if captcha:
        log("ВНИМАНИЕ: Яндекс показал CAPTCHA")

    endpoint = os.getenv("BOT_INGEST_URL", "").rstrip("/")
    secret = os.getenv("INGEST_SECRET", "")

    if endpoint and secret and qualified:
        response = requests.post(
            endpoint + "/ingest",
            headers={"X-Ingest-Secret": secret},
            json={"leads": qualified},
            timeout=90,
        )

        response.raise_for_status()
        log(f"Ответ бота: {response.json()}")

    elif not endpoint or not secret:
        log("Нет настроек BOT_INGEST_URL/INGEST_SECRET")

    log("=== ПАРСИНГ ЗАВЕРШЁН ===")


if __name__ == "__main__":
    main()
