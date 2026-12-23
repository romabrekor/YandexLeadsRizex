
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
    "max.ru",
    "vk.me",
    "viber.com",
)

ORG_URL = re.compile(r"^/maps/org/[^/]+/\d+/?$")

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

    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]

    if not host:
        return False

    if any(x in host for x in SOCIAL):
        return False

    if "yandex." in host:
        return False

    if host.startswith("localhost"):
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


def get_cards(page):
    out = {}

    links = page.locator('a[href*="/maps/org/"]')

    try:
        count = links.count()
    except Exception:
        return []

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

        except Exception as e:
            log(f"Ошибка сбора карточки: {e}")

    return list(out.values())


def scroll_results(page):
    """Прокручивает найденный контейнер со списком организаций."""
    try:
        info = page.evaluate("""() => {
            const selector = 'a[href*="/maps/org/"]';
            const links = [...document.querySelectorAll(selector)];
            const parents = new Set();

            // Ищем прокручиваемые контейнеры среди родителей карточек.
            for (const link of links) {
                let node = link.parentElement;
                let depth = 0;

                while (node && node !== document.body && depth < 12) {
                    const maxScroll = node.scrollHeight - node.clientHeight;
                    if (node.clientHeight > 120 && maxScroll > 80) {
                        parents.add(node);
                    }
                    node = node.parentElement;
                    depth += 1;
                }
            }

            const candidates = [...parents].map(node => ({
                node,
                count: node.querySelectorAll(selector).length,
                maxScroll: node.scrollHeight - node.clientHeight,
                clientHeight: node.clientHeight
            })).filter(x => x.count > 0 && x.maxScroll > 80);

            // Приоритет у контейнера, в котором находится больше карточек.
            candidates.sort((a, b) =>
                (b.count - a.count) || (b.maxScroll - a.maxScroll)
            );

            if (candidates.length) {
                const target = candidates[0];
                const node = target.node;
                const oldTop = node.scrollTop;
                const step = Math.max(500, Math.round(node.clientHeight * 0.8));
                node.scrollTop = Math.min(
                    node.scrollHeight,
                    oldTop + step
                );
                node.dispatchEvent(new Event('scroll', { bubbles: true }));

                const rect = node.getBoundingClientRect();
                return {
                    type: 'results-container',
                    cards: target.count,
                    oldTop,
                    newTop: node.scrollTop,
                    maxScroll: target.maxScroll,
                    x: Math.max(5, Math.min(window.innerWidth - 5, rect.left + rect.width / 2)),
                    y: Math.max(5, Math.min(window.innerHeight - 5, rect.top + rect.height / 2))
                };
            }

            // Резервный вариант: прокручиваем около последней видимой карточки.
            if (links.length) {
                const rect = links[links.length - 1].getBoundingClientRect();
                return {
                    type: 'last-card-fallback',
                    cards: links.length,
                    x: Math.max(5, Math.min(window.innerWidth - 5, rect.left + rect.width / 2)),
                    y: Math.max(5, Math.min(window.innerHeight - 5, rect.top + rect.height / 2))
                };
            }

            window.scrollBy(0, Math.max(600, window.innerHeight * 0.8));
            return { type: 'page-fallback' };
        }""")

        if info and info.get("x") is not None and info.get("y") is not None:
            page.mouse.move(info["x"], info["y"])
            page.mouse.wheel(0, 900)
        elif not info or info.get("type") == "page-fallback":
            page.mouse.move(1100, 800)
            page.mouse.wheel(0, 900)

        log(f"Прокрутка списка: {info}")
        return info

    except Exception as e:
        log(f"Ошибка прокрутки списка: {e}")
        try:
            page.mouse.move(1100, 800)
            page.mouse.wheel(0, 900)
        except Exception:
            pass
        return None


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
                    href = (
                        tel_links.nth(i).get_attribute("href") or ""
                    )

                    phone = phone_norm(href)

                    if phone:
                        x["phone"] = phone
                        break

                except Exception:
                    pass

        # Адрес, рейтинг и отзывы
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
                and re.search(
                    r"\d+\s+(отзыв|оцен)",
                    z.lower()
                )
            ):
                x["reviews"] = z

        # Поиск внешнего сайта
        links = p.locator('a[href^="http"]')

        for i in range(min(links.count(), 150)):
            try:
                url = (
                    links.nth(i).get_attribute("href") or ""
                )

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
        default=int(os.getenv("LIMIT", "50")),
    )

    args = parser.parse_args()

    target = max(1, min(args.limit, 200))

    all_rows = []
    qualified = []

    seen_urls = set()
    seen_phones = set()

    captcha = False
    unchanged = 0

    max_scrolls = 120
    max_unchanged = 12

    log("=== НАЧАЛО ПАРСИНГА ===")
    log(f"Город: {args.city}")
    log(f"Ниша: {args.query}")
    log(f"Цель: {target} организаций без сайта")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox"],
        )

        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1440, "height": 1000},
            device_scale_factor=1,
            is_mobile=False,
            has_touch=False,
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

            try:
                page.wait_for_selector(
                    'a[href*="/maps/org/"]',
                    timeout=20000,
                )
            except Exception:
                log("Карточки организаций не появились за 20 секунд")

            page.wait_for_timeout(2500)

            log(f"URL: {page.url}")
            log(f"Заголовок: {page.title()}")

            for attempt in range(max_scrolls):

                if len(qualified) >= target:
                    log("Цель достигнута!")
                    break

                body = (
                    page.locator("body").inner_text(timeout=5000)
                    or ""
                ).lower()

                if (
                    "подтвердите, что запросы отправляли вы"
                    in body
                    or ("робот" in body and "провер" in body)
                ):
                    captcha = True
                    log("ОБНАРУЖЕНА CAPTCHA")
                    break

                cards = get_cards(page)

                new_cards = [
                    item
                    for item in cards
                    if item["card_url"] not in seen_urls
                ]

                log(
                    f"Прокрутка {attempt + 1}/{max_scrolls}: "
                    f"новых карточек: {len(new_cards)}, "
                    f"лидов: {len(qualified)}/{target}"
                )

                if new_cards:
                    unchanged = 0

                    for item in new_cards:

                        if len(qualified) >= target:
                            break

                        seen_urls.add(item["card_url"])

                        result = detail(
                            context,
                            item,
                            args.city,
                            args.query,
                        )

                        all_rows.append(result)

                        if (
                            result["phone"]
                            and not result["website"]
                        ):
                            if result["phone"] not in seen_phones:
                                seen_phones.add(result["phone"])
                                qualified.append(result)

                                log(
                                    f"ПОДХОДИТ: "
                                    f"{len(qualified)}/{target}"
                                )

                        # Промежуточное сохранение
                        save_csv("leads_all.csv", all_rows)
                        save_csv("leads.csv", qualified)

                        time.sleep(0.5)

                else:
                    unchanged += 1

                if unchanged >= max_unchanged:
                    log(
                        "Новые карточки не появляются. "
                        "Завершаю поиск."
                    )
                    break

                scroll_results(page)
                page.wait_for_timeout(3000)

            # Последний сбор карточек после прокрутки
            if len(qualified) < target:
                log("Выполняю финальный сбор карточек...")

                cards = get_cards(page)

                new_cards = [
                    item
                    for item in cards
                    if item["card_url"] not in seen_urls
                ]

                for item in new_cards:

                    if len(qualified) >= target:
                        break

                    seen_urls.add(item["card_url"])

                    result = detail(
                        context,
                        item,
                        args.city,
                        args.query,
                    )

                    all_rows.append(result)

                    if (
                        result["phone"]
                        and not result["website"]
                        and result["phone"] not in seen_phones
                    ):
                        seen_phones.add(result["phone"])
                        qualified.append(result)

                    save_csv("leads_all.csv", all_rows)
                    save_csv("leads.csv", qualified)

        finally:
            context.close()
            browser.close()

    save_csv("leads_all.csv", all_rows)
    save_csv("leads.csv", qualified)

    log("=== ИТОГ ===")
    log(f"Обработано карточек: {len(all_rows)}")
    log(f"Собрано лидов без сайта: {len(qualified)}")
    log(f"Цель: {target}")

    if captcha:
        log("ВНИМАНИЕ: Яндекс показал CAPTCHA")

    if len(qualified) < target:
        log(
            "Не удалось набрать заданное количество. "
            "Возможно, в выдаче закончились карточки."
        )

    endpoint = os.getenv(
        "BOT_INGEST_URL",
        ""
    ).rstrip("/")

    secret = os.getenv("INGEST_SECRET", "")

    if endpoint and secret and qualified:
        response = requests.post(
            endpoint + "/ingest",
            headers={
                "X-Ingest-Secret": secret
            },
            json={
                "leads": qualified
            },
            timeout=90,
        )

        response.raise_for_status()

        log(f"Ответ бота: {response.json()}")

    elif not endpoint or not secret:
        log("Нет настроек BOT_INGEST_URL/INGEST_SECRET")

    log("=== ПАРСИНГ ЗАВЕРШЁН ===")


if __name__ == "__main__":
    main()
