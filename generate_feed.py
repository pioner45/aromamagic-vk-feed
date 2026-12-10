#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RSS aromaMAGIC: очередь, стабильные идентификаторы, безопасная миграция.
Python 3.12, стандартная библиотека. Запуск из корня репозитория.
RELEASE_PER_DAY=2; 0 = пауза. INCLUDE_PRODUCTS=0; 1 = разрешить товары.
--dry-run: только проверка, без записи файлов; --limit N: показать N записей
в тестовом режиме (не влияет на состояние или рабочую ленту).
"""
import argparse
import copy
import json
import mimetypes
import os
import re
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, urljoin, parse_qsl, urlencode

SITE = 'https://aromamagic.online'
SITEMAP_URL = SITE + '/sitemap.xml'
STATE_FILE = Path('state.json')
OUTPUT_FILE = Path('rss.xml')
MSK = timezone(timedelta(hours=3))
MEDIA = 'http://search.yahoo.com/mrss/'
ET.register_namespace('media', MEDIA)
INCLUDE_PATTERNS = [r'/products/.+/?$', r'/blog/.+/?$', r'/journal/.+/?$',
                    r'/nachalstvo-ne-vybirayut/?$', r'/svecha-konstruktor/?$',
                    r'/candle-care\.html$']
EXCLUDE_PATTERNS = [r'^/$', r'/catalog/?$', r'/about\.html$',
                    r'/custom-gifts\.html$', r'/aromamelts\.html$', r'/podbor-podarka/?$']
MONTHS = dict(zip('января февраля марта апреля мая июня июля августа сентября октября ноября декабря'.split(), range(1,13)))


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={'User-Agent':'aromamagic-rss-bot/2.0'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read().decode('utf-8', 'replace')


def canonical(url):
    p = urlsplit(url)
    if p.scheme not in ('http','https') or p.netloc.lower() != 'aromamagic.online':
        return None
    path = p.path or '/'
    if not path.endswith('/') and not path.rsplit('/',1)[-1].count('.'):
        path += '/'
    return SITE + path


def tracked(url):
    p = urlsplit(url)
    query = dict(parse_qsl(p.query, keep_blank_values=True))
    query.update(utm_source='vk', utm_medium='social', utm_campaign='organic_rss')
    return urlunsplit(p._replace(query=urlencode(query)))


def product(url):
    return urlsplit(url).path.startswith('/products/')


class Metadata(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.headings = {'title': [], 'h1': []}
        self.active = None
        self.feed(source)
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'meta':
            key = (a.get('property') or a.get('name') or '').lower()
            if key and a.get('content'):
                self.meta.setdefault(key, a['content'].strip())
        if tag in self.headings and not self.headings[tag]:
            self.active = tag
    def handle_endtag(self, tag):
        if tag == self.active:
            self.active = None
    def handle_data(self, data):
        if self.active:
            self.headings[self.active].append(data)
    def heading(self, tag):
        return ' '.join(' '.join(self.headings[tag]).split())


def page_date(source):
    m = re.search(r'(\d{1,2})\s+(' + '|'.join(MONTHS) + r')\s+(\d{4})', source)
    if m:
        try:
            return datetime(int(m[3]), MONTHS[m[2]], int(m[1]), 12, tzinfo=MSK)
        except ValueError:
            pass
    return None


def read_state():
    if not STATE_FILE.exists():
        return {}
    state = json.loads(STATE_FILE.read_text(encoding='utf-8'))
    if not isinstance(state, dict) or not isinstance(state.get('#released', {}), dict):
        raise ValueError('Некорректный state.json: остановка без сброса истории')
    return state


def read_old_feed():
    if not OUTPUT_FILE.exists():
        return {}
    root = ET.parse(OUTPUT_FILE).getroot()
    result = {}
    for item in root.findall('./channel/item'):
        url = canonical(item.findtext('link') or '')
        if url:
            result[url] = item
    return result


def crawl_sitemap(url, seen=None):
    seen = set() if seen is None else seen
    if url in seen:
        return []
    seen.add(url)
    root = ET.fromstring(fetch(url))
    tag = root.tag.split('}')[-1]
    locations = [(x.text or '').strip() for x in root.findall('.//{*}loc')]
    if tag == 'sitemapindex':
        return [u for loc in locations if canonical(loc) for u in crawl_sitemap(loc, seen)]
    if tag != 'urlset':
        raise ValueError('Неизвестный формат sitemap')
    return locations


def get_page(url):
    try:
        source = fetch(url)
        meta = Metadata(source)
        m = meta.meta
        disabled = m.get('vk:publish','').lower() in ('0','false','no')
        title = m.get('vk:title') or meta.heading('h1') or m.get('og:title') or meta.heading('title')
        desc = m.get('vk:description') or m.get('og:description') or m.get('description','')
        image = m.get('vk:image') or m.get('og:image') or m.get('og:image:url') or m.get('twitter:image','')
        if image:
            image = urljoin(url, image)
            if urlsplit(image).scheme not in ('http','https'):
                image = ''
        if not title:
            raise ValueError('пустой заголовок')
        try:
            priority = int(m.get('vk:priority','0'))
        except ValueError:
            priority = 0
        return dict(url=url,title=title,desc=desc,image=image,date=page_date(source),disabled=disabled,priority=priority)
    except Exception as exc:
        print(f'Не удалось обработать {url}: {exc}', file=sys.stderr)
        return None


def make_item(page, identity, old=None):
    node = ET.Element('item')
    ET.SubElement(node,'title').text = page['title']
    ET.SubElement(node,'link').text = identity['link']
    ET.SubElement(node,'guid',isPermaLink=identity['permalink']).text = identity['guid']
    ET.SubElement(node,'description').text = page['desc']
    image = page['image']
    if not image and old is not None:
        enclosure = old.find('enclosure')
        media = old.find(f'{{{MEDIA}}}content')
        image = (enclosure.get('url','') if enclosure is not None else '') or (media.get('url','') if media is not None else '')
    if image:
        mime = mimetypes.guess_type(urlsplit(image).path)[0] or 'image/jpeg'
        ET.SubElement(node,f'{{{MEDIA}}}content',url=image,medium='image',type=mime)
        # RSS enclosure требует фактический размер; если HEAD недоступен,
        # оставляем media:content и OG на целевой странице, не выдумываем длину.
        try:
            req = urllib.request.Request(image,method='HEAD',headers={'User-Agent':'aromamagic-rss-bot/2.0'})
            with urllib.request.urlopen(req,timeout=8) as resp:
                size = int(resp.headers.get('Content-Length','0'))
                content_type = resp.headers.get('Content-Type','').split(';')[0]
                if content_type.startswith('image/') and size > 0:
                    ET.SubElement(node,'enclosure',url=image,type=content_type,length=str(size))
        except Exception:
            pass
    else:
        print(f'Нет изображения: {page["url"]} — добавьте og:image или vk:image',file=sys.stderr)
    ET.SubElement(node,'pubDate').text = identity['date']
    return node


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as tmp:
        tmp.write(data)
        name = tmp.name
    os.replace(name,path)


def build(now, state, old, pages, rate, include_products):
    released = state.setdefault('#released', {})
    identities = state.setdefault('#rss_identity', {})
    # Запоминаем GUID ВСЕХ ранее доступных элементов. VK мог уже их увидеть.
    legacy = state.setdefault('#legacy_guid', {})
    for url, node in old.items():
        guid = node.find('guid')
        if guid is not None and guid.text:
            legacy.setdefault(url, {'guid':guid.text,'permalink':guid.get('isPermaLink','true')})
    for url, stamp in released.items():
        if url in identities:
            continue
        node = old.get(url)
        prior = legacy.get(url,{'guid':url+'?via=rss','permalink':'true'})
        identities[url] = dict(prior, link=(node.findtext('link') if node is not None else url+'?via=rss'),
                               date=(node.findtext('pubDate') if node is not None else format_datetime(datetime.fromisoformat(stamp))))
    for url, page in pages.items():
        state.setdefault(url, (page['date'] or now).isoformat())
    # Не накапливаем квоту за пропущенные дни. Не больше одной записи за запуск.
    last = max((datetime.fromisoformat(s) for s in released.values()), default=None)
    candidates = [p for u,p in pages.items() if u not in released and not p['disabled'] and (include_products or not product(u))]
    candidates.sort(key=lambda p:(not product(p['url']),p['priority'],datetime.fromisoformat(state[p['url']])),reverse=True)
    if rate > 0 and candidates and (last is None or now-last >= timedelta(days=1/rate)):
        page = candidates[0]
        url = page['url']
        released[url] = now.isoformat()
        identities[url] = dict(legacy.get(url,{'guid':url,'permalink':'true'}),link=tracked(url),date=format_datetime(now))
        print(f'Релиз: {page["title"]}')
    nodes = []
    for url in released:
        page = pages.get(url)
        if page and page['disabled']:
            continue
        if page:
            nodes.append(make_item(page,identities[url],old.get(url)))
        elif url in old:
            # Сбой получения страницы не должен удалять уже опубликованный материал.
            nodes.append(copy.deepcopy(old[url]))
        else:
            raise RuntimeError(f'Нет данных для ранее выпущенной записи {url}; остановка без записи')
    nodes.sort(key=lambda node:parsedate_to_datetime(node.findtext('pubDate')),reverse=True)
    return nodes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run',action='store_true')
    parser.add_argument('--limit',type=int,default=None)
    args = parser.parse_args()
    if args.limit is not None and (not args.dry_run or args.limit < 0):
        parser.error('--limit допустим только с --dry-run и неотрицательным числом')
    rate = int(os.getenv('RELEASE_PER_DAY','2'))
    if rate < 0:
        parser.error('RELEASE_PER_DAY не может быть отрицательным')
    include_products = os.getenv('INCLUDE_PRODUCTS','0') == '1'
    now = datetime.now(MSK)
    state, old = read_state(), read_old_feed()
    if old and '#released' not in state:
        raise RuntimeError('Есть старая RSS, но нет истории #released. Необходимо восстановить state.json.')
    urls = list(dict.fromkeys(u for raw in crawl_sitemap(SITEMAP_URL) if (u:=canonical(raw))
                             and any(re.search(p,urlsplit(u).path) for p in INCLUDE_PATTERNS)
                             and not any(re.search(p,urlsplit(u).path) for p in EXCLUDE_PATTERNS)))
    if not urls:
        raise RuntimeError('Нет подходящих страниц в sitemap; прежняя лента сохранена')
    with ThreadPoolExecutor(max_workers=4) as pool:
        pages = {p['url']:p for p in pool.map(get_page,urls) if p is not None}
    if not pages:
        raise RuntimeError('Ни одна страница не получена; прежняя лента сохранена')
    nodes = build(now,state,old,pages,rate,include_products)
    root = ET.Element('rss',version='2.0')
    ch = ET.SubElement(root,'channel')
    for tag,value in [('title','AromaMAGIC — свечи и аромамелтсы ручной работы'),('link',SITE+'/'),
                      ('description','Статьи журнала и новости AromaMAGIC'),('language','ru'),('lastBuildDate',format_datetime(now))]:
        ET.SubElement(ch,tag).text=value
    ch.extend(nodes if args.limit is None else nodes[:args.limit])
    ET.indent(root,space='  ')
    data = ET.tostring(root,encoding='utf-8',xml_declaration=True)+b'\n'
    ET.fromstring(data)
    if args.dry_run:
        print(data.decode())
    else:
        atomic_write(OUTPUT_FILE,data)
        atomic_write(STATE_FILE,(json.dumps(state,ensure_ascii=False,indent=2,sort_keys=True)+'\n').encode())
    print(f'Готово: {len(nodes)} выпущенных элементов; найдено {len(pages)} страниц.')

if __name__ == '__main__':
    main()
