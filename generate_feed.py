#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Генератор RSS-ленты для группы ВКонтакте из сайта aromamagic.online.

Как это работает:
1. Скрипт читает sitemap.xml сайта.
2. Отбирает страницы по шаблонам INCLUDE (статьи, товары, спецпроекты).
3. С каждой страницы берёт og:title, og:description, og:image и дату.
4. Готовит свежий rss.xml.

Даты управляются файлом state.json:
- страницы, уже попадавшие в ленту, сохраняют свою дату;
- новые страницы получают текущее время.
State.json коммитится вместе с rss.xml, поэтому между запусками ничего не дублируется.

Запуск:  python3 generate_feed.py [--limit N]
"""

import argparse
import html as html_mod
import json
import re
import sys
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

SITE = "https://aromamagic.online"
SITEMAP_URL = SITE + "/sitemap.xml"
STATE_FILE = "state.json"
OUTPUT_FILE = "rss.xml"

FEED_TITLE = "AromaMAGIC — свечи и аромамелтсы ручной работы"
FEED_LINK = SITE + "/"
FEED_DESCRIPTION = "Новинки каталога и статьи журнала AromaMAGIC"

# Какие страницы попадают в ленту.
INCLUDE_PATTERNS = [
    r"/products/.+/$",            # карточки товаров
    r"/blog/.+/$",                # статьи блога
    r"/journal/.+/$",             # статьи журнала
    r"/nachalstvo-ne-vybirayut/", # спецпроект ко Дню домашних животных
    r"/svecha-konstruktor/",      # свеча-конструктор
    r"/candle-care\.html$",       # уход за свечами
]
# Служебные и навигационные страницы, которые в ленту не нужны.
EXCLUDE_PATTERNS = [
    r"^" + re.escape(SITE) + r"/?$",
    r"/catalog/$",
    r"/about\.html$",
    r"/custom-gifts\.html$",
    r"/aromamelts\.html$",
    r"/podbor-podarka$",
]

MSK = timezone(timedelta(hours=3))

def fetch(url, timeout=60, retries=4):
    """Загрузка URL с повторами: облачные сети иногда не проходят с первого раза."""
    err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "aromamagic-rss-bot/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as e:
            err = e
            print("  попытка %d/%d не удалась (%s), жду..." % (attempt, retries, e), flush=True)
            time.sleep(5 * attempt)
    raise RuntimeError("Не удалось скачать %s: %s" % (url, err))

def meta_value(page_html, name):
    m = re.search(
        r'<meta[^>]+(?:property|name)=["\']' + re.escape(name) + r'["\'][^>]*content=["\']([^"\']*)["\']',
        page_html) or re.search(
        r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']' + re.escape(name) + r'["\']',
        page_html)
    return html_mod.unescape(m.group(1)).strip() if m else ""

def title_of(page_html):
    """og:title, а если его нет — обычный тег <title> страницы."""
    t = meta_value(page_html, "og:title")
    if t:
        return t
    m = re.search(r"<title>(.*?)</title>", page_html, re.S)
    return re.sub(r"\s+", " ", html_mod.unescape(m.group(1))).strip() if m else ""

MONTHS = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
          "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}

def page_date(page_html):
    m = re.search(r"(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+(\d{4})", page_html)
    if not m:
        return None
    try:
        return datetime(int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)), 12, 0, tzinfo=MSK)
    except (KeyError, ValueError):
        return None

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)

def xml_escape(s):
    return html_mod.escape(s or "", quote=False)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="оставить только N самых свежих элементов (для теста)")
    args = parser.parse_args()

    now = datetime.now(MSK)
    state = load_state()

    sitemap = fetch(SITEMAP_URL)
    urls = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", sitemap)
    urls = [u for u in urls if u.startswith(SITE)]
    included = []
    for u in urls:
        if any(re.search(p, u) for p in EXCLUDE_PATTERNS):
            continue
        if any(re.search(p, u) for p in INCLUDE_PATTERNS):
            included.append(u)

    if not included:
        print("Нет ни одной подходящей страницы — проверьте INCLUDE_PATTERNS.", file=sys.stderr)
        sys.exit(1)

    def process(u):
        try:
            page = fetch(u)
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"Пропуск {u}: {e}", file=sys.stderr)
            return None
        title = title_of(page) or "Без названия"
        desc = meta_value(page, "og:description") or meta_value(page, "description")
        image = meta_value(page, "og:image")
        known = state.get(u)
        pub = None
        if known:
            pub = datetime.fromisoformat(known)
        else:
            pub = page_date(page) or now
            state[u] = pub.isoformat()
        return {"url": u, "title": title, "desc": desc, "image": image, "pub": pub}

    with ThreadPoolExecutor(max_workers=4) as pool:
        items = [i for i in pool.map(process, included) if i]

    items.sort(key=lambda i: i["pub"], reverse=True)

    # Разносим даты по минутам, чтобы записи не выходили одной секундой.
    for idx, item in enumerate(items):
        if idx:
            item["pub"] = item["pub"] - timedelta(minutes=idx)

    if args.limit:
        items = items[:args.limit]

    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<rss version="2.0">',
             "  <channel>",
             f"    <title>{xml_escape(FEED_TITLE)}</title>",
             f"    <link>{FEED_LINK}</link>",
             f"    <description>{xml_escape(FEED_DESCRIPTION)}</description>",
             "    <language>ru</language>",
             f"    <lastBuildDate>{format_datetime(now)}</lastBuildDate>"]
    for it in items:
        desc_text = it["desc"] or ""
        desc_text += f"\n\nПодробнее: {it['url']}"
        lines.append("    <item>")
        lines.append(f"      <title>{xml_escape(it['title'])}</title>")
        lines.append(f"      <link>{it['url']}</link>")
        lines.append(f'      <guid isPermaLink="true">{it["url"]}</guid>')
        lines.append(f"      <description>{xml_escape(desc_text)}</description>")
        if it["image"]:
            lines.append(f'      <enclosure url="{it["image"]}" type="image/webp" />')
        lines.append(f"      <pubDate>{format_datetime(it['pub'])}</pubDate>")
        lines.append("    </item>")
    lines += ["  </channel>", "</rss>", ""]
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    save_state(state)
    print(f"Готово: {len(items)} элементов в ленте.")

if __name__ == "__main__":
    main()
