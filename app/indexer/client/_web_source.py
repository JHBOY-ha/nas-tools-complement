"""只读网页来源：请求公开 HTML，返回现有资源筛选器可处理的记录。"""
import ipaddress
import json
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

import log
from app.media.meta import MetaInfo
from app.utils import StringUtils
from app.utils.isolated_network import NetworkDeadline, bounded_request, resolve_addresses
from app.utils.search_cancellation import search_is_canceled
from app.utils.types import MediaType
from config import Config


# 这些站点通过脚本提交或重写表单，首页的 action 不能代表实际的搜索路径。
SEARCH_PATHS = {
    'btbtla.com': '/search/{}',
    'miniyingshi.com': '/search?q={}',
    'sidhub.cc': '/s/{}/',
}
_CARDS = ('a.module-item-title[href], a.title-card[href], article a[href], h2 a[href], h3 a[href], '
          '.search-result a[href], a[itemprop=url][href], .movie-title a[href]')
_ROWS = '.module-row-info, li.row-wrap, tr, .torrent-item, .resource-item, .release-item'
_EMPTY = re.compile(r'暂无资源|未找到|没有找到|找到\s*0\s*部|\b0\s*部|暂无结果|no results', re.I)
_SIZE = re.compile(r'\b\d+(?:\.\d+)?\s*[KMGT]i?B\b', re.I)
_QUALITY = re.compile(r'2160p|1080[pi]|720p|480p|\b4K\b|BluRay|WEB-DL|REMUX', re.I)
_BENCHMARK_RANGES = (ipaddress.ip_network('198.18.0.0/15'), ipaddress.ip_network('2001:2::/48'))


class SourceError(ValueError):
    """可直接展示给用户的错误，不包含响应内容、请求参数或凭据。"""

    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


def _structured_items(doc):
    """部分前端渲染站点也会随 HTML 返回可直接读取的结构化数据，不执行页面脚本。"""
    for script in doc.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or '')
        except (ValueError, RecursionError):
            # 单独的无效 JSON-LD 标签不应影响普通 HTML 搜索。
            continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict):
                continue
            yield item
            if isinstance(item.get('@graph'), list):
                yield from (entry for entry in item['@graph'] if isinstance(entry, dict))


def source_home(address):
    address = (address or '').strip()
    try:
        url = urlsplit(address if '://' in address else 'https://' + address)
        host = url.hostname or ''
        if (url.scheme not in ('http', 'https') or url.username is not None or
                url.port not in (None, 443 if url.scheme == 'https' else 80) or
                not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}', host)):
            raise ValueError
    except ValueError:
        raise SourceError('请填写公开网站首页地址，例如 https://www.example.com/') from None
    if host in ('btbtla.com', 'miniyingshi.com'):
        host = 'www.' + host
    if host.removeprefix('www.') in SEARCH_PATHS:
        return 'https://' + host + '/'
    return url.scheme + '://' + host + '/'


def _local_link(home, href, base=None):
    if not href or href.startswith('#') or '\\' in href:
        return None
    try:
        link = urljoin(base or home, href)
        # 只跟随同源网页，不把外站广告或重定向目标交给 NAS 访问。
        if link.startswith(home):
            return link
    except ValueError:
        return None
    return None


class WebSource:
    def __init__(self, address, proxy=False, ua=None):
        self.home = source_home(address)
        self.host = urlsplit(self.home).hostname
        self.proxy = Config().get_proxies() if proxy else None
        self.ua = ua or Config().get_ua()
        self.deadline = NetworkDeadline(30)
        self.warnings = []
        self.stage = '连接'
        self.rule_path = Path(Config().get_temp_path()) / 'web-search' / (StringUtils.md5_hash(self.home) + '.json')

    def _read(self, url, *, data=None):
        if search_is_canceled():
            raise SourceError('搜索已取消')
        try:
            addresses = resolve_addresses(self.host, 443 if self.home.startswith('https:') else 80,
                                          deadline=self.deadline)
            if not addresses:
                raise SourceError('无法解析站点地址')
            for addr in addresses:
                ip = ipaddress.ip_address(addr[4][0])
                if ip.is_global and not ip.is_multicast:
                    continue
                # 与字幕服务相同，只对已知域名允许代理的 Fake-IP，不放开内网地址。
                if self.host.removeprefix('www.') in SEARCH_PATHS and any(ip in net for net in _BENCHMARK_RANGES):
                    continue
                raise SourceError('网页搜索仅支持公网地址')
            response = bounded_request(url, headers={'User-Agent': self.ua}, proxies=self.proxy,
                                       method='POST' if data else 'GET', data=data,
                                       resolved_ips=[addr[4][0] for addr in addresses],
                                       deadline=self.deadline, timeout=(4, 8), max_bytes=4 * 1024 * 1024)
        except requests.Timeout:
            raise SourceError('站点搜索超时') from None
        except requests.RequestException:
            raise SourceError('无法连接站点') from None
        except SourceError:
            raise
        except ValueError:
            raise SourceError('站点响应过大或格式无效') from None
        if response.status_code != 200:
            raise SourceError(f'站点返回 HTTP {response.status_code}', status=response.status_code)
        if 'html' not in response.headers.get('Content-Type', '').lower():
            raise SourceError('站点未返回 HTML 网页')
        doc = BeautifulSoup(response.content, 'lxml', from_encoding='utf-8')
        if doc.title and re.search(r'Just a moment|安全验证|人机验证', doc.title.get_text(), re.I):
            raise SourceError('站点要求人工验证')
        return doc

    def check_connection(self):
        self._read(self.home)

    def _discover(self, doc):
        # 只接受明确的搜索表单。同页可能还有登录、注册或评论表单。
        choices = []
        for form in doc.select('form'):
            method = form.get('method', 'get').lower()
            if method not in ('get', 'post') or form.select_one('input[type=password], input[type=file]'):
                continue
            action = _local_link(self.home, form.get('action') or self.home)
            if not action:
                continue
            for field in form.select('input[name]:not([disabled])'):
                kind = field.get('type', 'text').lower()
                if kind not in ('text', 'search'):
                    continue
                name = field['name']
                label = ' '.join(field.get(k, '') for k in ('placeholder', 'aria-label', 'title'))
                explicit = kind == 'search' or form.get('role') == 'search' or re.search('搜索|搜片|search', label, re.I)
                if not explicit and name.lower() not in ('q', 'keyword', 'keywords', 'search', 'wd', 's', 'query'):
                    continue
                if method == 'post' and not (explicit or re.search('search|find', urlsplit(action).path, re.I)):
                    continue
                hidden = {i['name']: i.get('value', '') for i in form.select('input[type=hidden][name]')
                          if i['name'] != name}
                choices.append((bool(explicit), (method, action, name, hidden)))
        if choices:
            return max(choices, key=lambda choice: choice[0])[1]
        for item in _structured_items(doc):
            action = item.get('potentialAction')
            if not isinstance(action, dict) or action.get('@type') != 'SearchAction':
                continue
            target = action.get('target')
            if isinstance(target, dict):
                target = target.get('urlTemplate')
            if not isinstance(target, str):
                continue
            target = _local_link(self.home, target)
            if not target:
                continue
            params = dict(parse_qsl(urlsplit(target).query))
            for field, value in params.items():
                if value == '{search_term_string}':
                    return 'get', target.split('?')[0], field, {k: v for k, v in params.items() if k != field}
        raise SourceError('未识别到公开搜索表单，页面可能依赖脚本或登录')

    def _cached_form(self):
        try:
            if time.time() - self.rule_path.stat().st_mtime > 86400:
                return None
            rule = json.loads(self.rule_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            log.warn('【网页搜索】无法读取表单缓存，将重新识别')
            return None
        if not isinstance(rule, dict) or not all(isinstance(rule.get(k), str) for k in ('path', 'field')):
            return None
        action = _local_link(self.home, rule['path'])
        if action and rule['field']:
            return 'get', action, rule['field'], {}

    def _remember_form(self, form):
        method, action, field, hidden = form
        # 仅保存已验证的无状态 GET 路径和字段名，不缓存查询词、隐藏字段或会话凭据。
        if method != 'get' or hidden or urlsplit(action).query:
            return
        try:
            self.rule_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile('w', dir=self.rule_path.parent, delete=False) as handle:
                json.dump({'path': urlsplit(action).path, 'field': field}, handle)
            os.replace(handle.name, self.rule_path)
        except OSError:
            log.warn('【网页搜索】无法保存表单缓存，本次搜索结果仍可使用')

    def _submit(self, keyword, form):
        self.stage = '搜索'
        if not form:
            path = SEARCH_PATHS[self.host.removeprefix('www.')]
            url = urljoin(self.home, path.format(quote(keyword, safe='')))
        else:
            method, url, field, params = form
            values = dict(params)
            values[field] = keyword
            if method == 'post':
                return url, self._read(url, data=values)
            url = url.split('#')[0].split('?')[0] + '?' + urlencode(values)
        return url, self._read(url)

    def search(self, keyword, filters, *, probe=False):
        query = StringUtils.handler_special_chars(keyword).casefold()
        if not query:
            raise SourceError('请输入有效片名')
        homepage = self._read(self.home) if probe else None
        form = None
        cached = None
        if self.host.removeprefix('www.') not in SEARCH_PATHS:
            if not probe:
                cached = self._cached_form()
            if not cached:
                homepage = homepage or self._read(self.home)
                self.stage = '搜索'
                form = self._discover(homepage)
        if cached:
            try:
                url, doc = self._submit(keyword, cached)
            except SourceError as error:
                # 仅在路径失效时重新发现；超时、拒绝访问或取消均不重复请求。
                if error.status not in (404, 410):
                    raise
            else:
                if (doc.select_one(_CARDS + ', ' + _ROWS + ', script[type="application/ld+json"]')
                        or _EMPTY.search(doc.get_text(' ', strip=True))):
                    return self._collect(query, filters, url, doc)
            form = self._discover(self._read(self.home))
        url, doc = self._submit(keyword, form)
        results = self._collect(query, filters, url, doc)
        if form and results:
            self._remember_form(form)
        return results

    def _collect(self, query, filters, url, doc):
        candidates = {}
        results = []
        seen = set()
        visited = set()
        recognized = False
        # 分页和详情页各有上限，共用一次搜索的时限。不同页上的同一资源只保留一次。
        for _ in range(3):
            visited.add(url)
            more = doc.select_one('a[rel~=next][href], .pagination a.next[href], a.next-page[href]')
            next_url = _local_link(self.home, more['href'], url) if more else None
            scope = doc.select_one('.search-results, #search-results') or doc.select_one('main') or doc
            for extra in scope.select('aside, nav, footer, .recommend, .related, .hot-list, .advertisement'):
                extra.decompose()
            for href, name, metadata in self._listings(scope, doc):
                recognized = True
                detail = _local_link(self.home, href, url)
                if not detail:
                    continue
                rank = self._candidate_rank(name, metadata, query, filters, detail)
                if rank is not None:
                    candidates[detail] = rank
            results.extend(self._resources(scope, url, seen, query))
            recognized = recognized or bool(_EMPTY.search(scope.get_text(' ', strip=True)))
            if not next_url or next_url in visited or len(visited) >= 3:
                break
            try:
                doc = self._read(next_url)
                url = next_url
            except SourceError as error:
                if not (results or candidates) or search_is_canceled():
                    raise
                self.warnings.append(f'部分分页未读取（{error}）')
                break
        if not candidates and not results and not recognized:
            raise SourceError('未能识别搜索结果页')
        self.stage = '解析'
        failed = []
        # 在统一的分辨率、年份和媒体匹配之前，不能因第一条候选有资源而提前结束。
        # 存在同名卡片时排除仅部分重合的作品（如《沙丘行星》），同名的不同版本均可入选。
        exact = [url for url, rank in candidates.items() if not rank[0]]
        for detail in sorted(exact or candidates, key=candidates.get)[:3]:
            try:
                page = self._read(detail)
            except SourceError as error:
                if search_is_canceled():
                    raise
                failed.append(str(error))
                continue
            for extra in page.select('aside, footer, .recommend, .related, .hot-list'):
                extra.decompose()
            rows = self._resources(page, detail, seen)
            if not rows and not _EMPTY.search(page.get_text(' ', strip=True)):
                failed.append('未识别到资源列表')
            results.extend(rows)
        if failed:
            if not results:
                raise SourceError(failed[0])
            self.warnings.append(f'{len(failed)} 个详情页未能读取（{failed[0]}）')
        return results

    @staticmethod
    def _listings(scope, doc):
        links = scope.select(_CARDS)
        for link in links:
            label = link.select_one('.card-name, h2, h3') or link
            name = label.get_text(' ', strip=True) or link.get('title', '')
            if not name:
                continue
            card = link.find_parent(class_='module-item') or link.find_parent('article') or link
            caption = card.select_one('.module-item-caption, .year, [itemprop=datePublished], time')
            if caption:
                metadata = caption.get('datetime') or caption.get('content') or caption.get_text(' ', strip=True)
            else:
                # 片名本身可能是 1917、2012 等数字，不能把它当上映年份。
                metadata = card.get_text(' ', strip=True).replace(name, '', 1)
            yield link['href'], name, metadata
        if links:
            return
        for item in _structured_items(doc):
            entries = item.get('itemListElement')
            if item.get('@type') != 'ItemList' or not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                work = entry.get('item', entry)
                if not isinstance(work, dict) or not isinstance(work.get('url'), str):
                    continue
                if isinstance(work.get('name'), str):
                    yield work['url'], work['name'], str(work.get('datePublished', ''))

    @staticmethod
    def _candidate_rank(name, metadata, query, filters, detail):
        year = re.search(r'\b(?:19|20)\d{2}\b', metadata)
        season = re.search(r'第\s*(\d+)\s*季$', name)
        seasons = filters.get('season') or []
        if isinstance(seasons, int):
            seasons = [seasons]
        if season and seasons and int(season[1]) not in seasons:
            return
        if not season and filters.get('year') and year and year[0] != str(filters['year']):
            return
        path = urlsplit(detail).path
        if (filters.get('type') == MediaType.MOVIE and path.startswith('/tv/')) or (
                filters.get('type') == MediaType.TV and path.startswith('/movie/')):
            return
        title = StringUtils.handler_special_chars(name[:season.start()] if season else name).casefold()
        if query in title:
            return title != query, not year

    def _resources(self, doc, url, seen, query=None):
        results = []
        for row in doc.select(_ROWS):
            link = row.select_one('a.module-row-text, a.name, a[href]')
            if not link:
                continue
            name = (link.select_one('h4') or link).get_text(' ', strip=True)
            size = _SIZE.search(row.get_text(' ', strip=True))
            if not size or not _QUALITY.search(name):
                continue
            name = re.sub(r'\s*\[\d+(?:\.\d+)?\s*[KMGT]i?B\].*$', '', name, flags=re.I)
            if query:
                # 直接列出的发布名没有影片卡片背书。只比较片名，不让续集、年份或
                # 推荐区的相似标题冒充目标作品；已匹配详情页仍可包含外语发布名。
                if query not in StringUtils.handler_special_chars(name).casefold():
                    continue
                release = MetaInfo(re.sub(r'(?<=\S)\[[^\]]*\]', ' ', name), use_llm=False)
                titles = (release.get_name(), release.cn_name, release.en_name)
                if not any(StringUtils.handler_special_chars(title).casefold() == query
                           for title in titles if title):
                    continue
            detail = _local_link(self.home, link.get('href'), url) or url
            if (name, detail) in seen:
                continue
            seen.add((name, detail))
            if '/tdown/' in detail or urlsplit(detail).path.endswith('.torrent'):
                detail = url
            seeds = row.select_one('.cell-seeds, .seeders')
            count = re.search(r'\d+', seeds.get_text(strip=True)) if seeds else None
            results.append({'title': name, 'size': StringUtils.num_filesize(size[0]),
                            'seeders': int(count[0]) if count else 0, 'peers': 0,
                            'page_url': detail, 'enclosure': None})
        return results
