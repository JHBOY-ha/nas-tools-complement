"""Telegram search sessions: stable buttons, bounded jobs and durable submissions."""
import copy
import hashlib
import re
import threading
import time
import traceback
from contextlib import contextmanager
from typing import Union
from urllib.parse import parse_qs, urlparse

import log
from app.downloader import Downloader
from app.helper import ThreadHelper
from app.helper.search_sessions import ACTIVE_SEARCH_STATES, PENDING_DOWNLOAD_STATES, SearchSessions, pack_media, unpack_media
from app.indexer import Indexer, SiteSelectionError
from app.media import Media
from app.message import Message
from app.searcher import Searcher, download_fallback_sites, media_search_filters
from app.subscribe import Subscribe
from app.utils.commons import singleton
from app.utils.search_cancellation import SearchCancelled, search_cancellation
from app.utils.types import MediaType, SearchType
from app.utils.workload import TaskQueueFull
from config import Config
from web.backend.search_torrents import parse_message_search_options
from web.backend.web_utils import WebUtils
from web.backend.telegram_search_view import PAGE_SIZE, render_search_message, selected_source, visible_results


def resource_key(media):
    # Only equal torrent identities are coalesced. A matching release title is
    # insufficient evidence that two downloads contain the same files.
    url = media.enclosure or ''
    hashes = parse_qs(urlparse(url).query).get('xt', []) if url.startswith('magnet:') else []
    identity = next((value.lower() for value in hashes if value.lower().startswith('urn:btih:')), url)
    if not url:
        # 同一影片详情页可能列出几十个版本，空下载地址或页面地址都不能单独标识资源。
        identity = repr(('detail', getattr(media, 'search_source_id', None) or media.site,
                         media.page_url, media.org_string, media.size))
    elif url.startswith(('[', '#')):
        # Extraction rules are shared by a site's releases, not torrent IDs.
        identity = repr((media.site, media.page_url, url, media.org_string if not media.page_url else None))
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


SearchArgument = Union[int, str, tuple[str, int], None]


def _parse_callback(data: object) -> tuple[str, int, str, SearchArgument]:
    """Decode the wire protocol once; workers receive typed action arguments."""
    if not isinstance(data, str):
        raise ValueError('无效的搜索按钮，请重新搜索')
    try:
        prefix, sid, version, action, raw = data.split(':', 4)
        epoch = int(version)
        if prefix != 'nts' or not re.fullmatch(r'[0-9a-f]{16}', sid) or epoch < 0:
            raise ValueError
        if action == 'site' and (raw == 'all' or re.fullmatch(r'i[0-9a-f]{16}', raw)):
            argument = raw
        elif action in {'pick', 'page', 'site', 'setting'}:
            argument = int(raw)
            if argument < 0:
                raise ValueError
        elif action in {'detail', 'download', 'source'}:
            if action == 'source':
                rid, index = raw.rsplit('_', 1)
                argument = (rid, int(index))
                if argument[1] < 0:
                    raise ValueError
            else:
                rid, argument = raw, raw
            if not re.fullmatch(r'[0-9a-f]{16}', rid):
                raise ValueError
        elif action in {'cancel', 'restart', 'change', 'more', 'results', 'candidates',
                        'preferences', 'quality', 'size', 'save', 'sites', 'settings', 'status', 'subscribe'}:
            if raw != '0':
                raise ValueError
            argument = None
        else:
            raise ValueError
    except ValueError:
        raise ValueError('无效的搜索按钮，请重新搜索') from None
    return sid, epoch, action, argument


@singleton
class TelegramSearch:
    def __init__(self, store=None, helper=None):
        self.store = store or SearchSessions()
        self.helper = helper or ThreadHelper()
        self.cancel_events = {}
        self.publish_locks = {}
        self.lock = threading.RLock()

    def client(self):
        active = Message().get_interactive_client(SearchType.TG)
        if not active:
            raise ValueError('Telegram 交互已关闭')
        return active['client']

    def receive(self, text, owner, chat, user_name=None, request_id=None, reply_to=None):
        # Numeric film titles such as 1917 remain searchable. Longer numeric
        # choices belong to a candidate message only when explicitly replying.
        if text.isdigit() and (reply_to is not None or int(text) < 10):
            record = self.store.find_message(owner, chat, reply_to) if reply_to is not None else None
            if not record or record['state'] != 'candidates':
                self.client().search_message(chat, '请点击候选按钮，或回复对应候选消息的序号。', [])
                return
            self.action(record['id'], record['epoch'], 'pick', int(text) - 1, owner, chat)
            return
        query = re.sub(r'^(搜索|下载)[:：\s]*', '', text).strip()
        if not query or len(query) > 256:
            self.client().search_message(chat, '请输入片名和可选年份，例如：沙丘 2021', [])
            return
        record, created = self.store.create(owner, chat, query, request_id=request_id)
        if not created:
            self.publish(record['id'])
            return
        with self.store.edit(record['id']) as current:
            current['user_name'] = user_name
        self.enqueue(record['id'], self.identify, record['id'], 0)
        self.publish(record['id'])

    def enqueue(self, sid, function, *args, **kwargs):
        try:
            self.helper.start_thread(self.run_job, (sid, function, args, kwargs), pool='background')
        except TaskQueueFull:
            self.stop_search(sid, self.store.get(sid)['epoch'])
            with self.store.edit(sid) as record:
                if record['state'] == 'canceled':
                    return
                record['message'] = '任务队列繁忙，请稍后重试'
                if record['state'] in ACTIVE_SEARCH_STATES:
                    record['state'] = 'interrupted'
            self.publish(sid)

    def run_job(self, sid, function, args, kwargs):
        try:
            function(*args, **kwargs)
        except Exception as error:
            # Do not reflect token-bearing provider URLs or torrent credentials.
            frames = traceback.extract_tb(error.__traceback__)
            location = ' → '.join(f'{frame.name}:{frame.lineno}' for frame in frames)
            log.error(f'【Telegram Search】{function.__name__}: {type(error).__name__} ({location})')
            self.stop_search(sid, self.store.get(sid)['epoch'])
            with self.store.edit(sid) as record:
                if record['state'] == 'canceled':
                    return
                record['message'] = '操作失败，请查看日志或稍后重试'
                if record['state'] in ACTIVE_SEARCH_STATES:
                    record['state'] = 'failed'
            self.publish(sid)

    def stop_search(self, sid, epoch):
        with self.lock:
            event = self.cancel_events.get((sid, epoch))
            if event:
                event.set()

    def check_submission(self, sid, epoch):
        # Manual actions can run after the search worker has gone, so consult
        # the durable session as well as any in-memory cancellation handle.
        with self.lock:
            cancel = self.cancel_events.get((sid, epoch))
        record = self.store.get(sid)
        if ((cancel and cancel.is_set()) or record['epoch'] != epoch
                or record['state'] in ('canceled', 'failed', 'interrupted')):
            raise SearchCancelled('搜索已停止')

    @contextmanager
    def search_scope(self, sid, epoch):
        # Register before any provider work, including candidate identification
        # and library checks. An early stop must not be lost at worker startup.
        cancel = threading.Event()
        with self.lock:
            self.cancel_events[(sid, epoch)] = cancel
        try:
            record = self.store.get(sid)
            if record['epoch'] != epoch or record['state'] not in ACTIVE_SEARCH_STATES:
                cancel.set()
            with search_cancellation(cancel, disable_llm_retries=True):
                yield cancel
        except SiteSelectionError as error:
            with self.store.edit(sid) as current:
                if cancel.is_set() or current['epoch'] != epoch or current['state'] not in ACTIVE_SEARCH_STATES:
                    return
                if current['selected']:
                    current.update(state='results', view='preferences', message=str(error))
                else:
                    current.update(state='failed', message=str(error))
            self.publish(sid)
        finally:
            # Always signal before dropping the handle: site workers may still
            # be returning from I/O after a timeout or a publication exception.
            cancel.set()
            with self.lock:
                self.cancel_events.pop((sid, epoch), None)

    def identify(self, sid, epoch, page=1):
        with self.search_scope(sid, epoch) as cancel:
            if not cancel.is_set():
                self._identify(sid, epoch, page, cancel)

    def _identify(self, sid, epoch, page, cancel):
        record = self.store.get(sid)
        self.publish(sid)
        if cancel.is_set():
            return
        if 'lookup_query' in record:
            title, rss_sites = record['lookup_query'], record['rss_sites']
        else:
            sources = Indexer().get_search_sources()
            title, rss_sites, sites, setting = parse_message_search_options(
                record['query'], include_web=True, sources=sources)
            with self.store.edit(sid) as current:
                if cancel.is_set() or current['epoch'] != epoch or current['state'] != 'identifying':
                    return
                # Text options override saved defaults for this session only. Store the
                # cleaned title once so later candidate pages use the same query.
                current.update(lookup_query=title, rss_sites=rss_sites)
                if sites:
                    current['preferences']['sites'] = sites
                    current['preferences']['site_ids'] = [key for key, name in sources.items() if name in sites]
                if setting is not None:
                    current['preferences']['setting'] = setting
        candidates = WebUtils.search_media_infos(title, page=page) if title and not cancel.is_set() else []
        with self.store.edit(sid) as current:
            if cancel.is_set() or current['epoch'] != epoch or current['state'] != 'identifying':
                return
            known = {(value.get('type'), value.get('tmdb_id'), value.get('douban_id'), value.get('title'), value.get('year'))
                     for value in current['candidates']}
            incoming = []
            for media in candidates:
                key = (media.type, media.tmdb_id, media.douban_id, media.title, media.year)
                if key not in known:
                    known.add(key)
                    media.rss_sites = rss_sites
                    incoming.append(pack_media(media))
            incoming = incoming[:max(0, 100 - len(current['candidates']))]
            current['candidates'].extend(incoming)
            current.update(state='candidates', candidate_page=page,
                           more_candidates=bool(incoming) and len(current['candidates']) < 100, view='candidates',
                           page=(len(current['candidates']) - len(incoming)) // PAGE_SIZE,
                           message='请选择电影' if current['candidates'] else '没有找到电影，请修改片名或年份')
        if page == 1 and len(candidates) == 1:
            self.action(sid, epoch, 'pick', 0, record['owner'], record['chat'])
        else:
            self.publish(sid)

    def callback(self, query):
        owner = query['from']['id']
        chat = query.get('message', {}).get('chat', {}).get('id')
        try:
            sid, epoch, action, argument = _parse_callback(query.get('data'))
            self.store.owned(sid, owner, chat, epoch, channel='telegram')
            with self.store.edit(sid) as record:
                seen = record.setdefault('callbacks', [])
                duplicate = query['id'] in seen
                if not duplicate:
                    record['callbacks'] = (seen + [query['id']])[-64:]
            if duplicate:
                self.client().answer_search_callback(query['id'], '此操作已接收')
                return
            # Cancellation must remain available even when background searches
            # occupy every worker. Other callbacks use short interactive jobs.
            if action == 'cancel':
                self.action(sid, epoch, action, argument, owner, chat)
            else:
                try:
                    self.helper.start_thread(self.action, (sid, epoch, action, argument, owner, chat),
                                             pool='interactive')
                except TaskQueueFull:
                    with self.store.edit(sid) as record:
                        record['callbacks'].remove(query['id'])
                    raise
            self.client().answer_search_callback(query['id'])
        except (ValueError, TaskQueueFull) as error:
            self.client().answer_search_callback(query['id'], str(error)[:180])

    def action(self, sid: str, epoch: int, action: str, argument: SearchArgument, owner, chat):
        try:
            # Recheck ownership/version after queueing: the session can advance
            # while a callback waits, even though its wire data is already valid.
            record = self.store.owned(sid, owner, chat, epoch, channel='telegram')
            if time.time() > record['expires_at'] and action not in ('cancel', 'restart', 'status'):
                self.publish(sid)
                return
            if action == 'cancel':
                # Signal first even if saving or publishing the confirmation
                # fails; stopping token-consuming work must not depend on UI I/O.
                self.stop_search(sid, epoch)
                with self.store.edit(sid) as current:
                    current.update(state='canceled', message='搜索已停止；已发出的请求返回后退出，已提交的下载不受影响')
            elif action == 'pick':
                index = argument
                if record['state'] != 'candidates' or not 0 <= index < len(record['candidates']):
                    raise ValueError('请使用当前候选按钮')
                with self.store.edit(sid) as current:
                    if current['epoch'] != epoch or current['state'] != 'candidates':
                        return
                    current.update(selected=current['candidates'][index], state='queued',
                                   epoch=epoch + 1, view='results', page=0, message='已选定电影，正在准备搜索')
                self.enqueue(sid, self.search, sid, epoch + 1)
            elif action in ('restart', 'change'):
                if record['state'] in ACTIVE_SEARCH_STATES:
                    raise ValueError('请先取消当前搜索')
                # A new session keeps old result buttons and download receipts
                # bound to the old resource instead of recycling its IDs.
                new, _ = self.store.create(owner, chat, record['query'])
                with self.store.edit(new['id']) as current:
                    current['user_name'] = record['user_name']
                    current['preferences'] = record['preferences']
                    if action == 'restart' and record['selected']:
                        current.update(selected=record['selected'], state='queued', view='results')
                self.enqueue(new['id'], self.search if action == 'restart' and record['selected'] else self.identify,
                             new['id'], 0)
                return
            elif action == 'more':
                if record['state'] != 'candidates' or not record['more_candidates']:
                    return
                with self.store.edit(sid) as current:
                    if current['state'] != 'candidates':
                        return
                    current['state'] = 'identifying'
                self.enqueue(sid, self.identify, sid, epoch, record['candidate_page'] + 1)
            elif action in ('page', 'results', 'candidates', 'preferences'):
                with self.store.edit(sid) as current:
                    if action == 'page':
                        current['page'] = argument
                    else:
                        current.update(view=action, page=0)
            elif action in ('quality', 'size', 'save', 'site', 'setting'):
                with self.store.edit(sid) as current:
                    prefs = current['preferences']
                    if action == 'quality':
                        choices = ['', '1080p', '2160p']
                        prefs['quality'] = choices[(choices.index(prefs['quality']) + 1) % len(choices)]
                    elif action == 'size':
                        choices = [0, 10, 30, 60]
                        prefs['max_gb'] = choices[(choices.index(prefs['max_gb']) + 1) % len(choices)]
                    elif action == 'site':
                        names = current.get('site_options', [])
                        keys = current.get('site_option_ids', [])
                        if isinstance(argument, str):
                            if argument not in keys:
                                raise ValueError('站点列表已更新，请重新选择')
                            index = keys.index(argument)
                        else:
                            # 旧消息的第 0 项才是“全部”，不根据站点显示名推断范围。
                            if keys:
                                raise ValueError('站点列表已更新，请使用最新按钮')
                            index = argument
                        name = names[index]
                        prefs['sites'] = [name] if index else []
                        prefs['site_ids'] = [keys[index][1:]] if keys and index else []
                    elif action == 'setting':
                        options = current.get('setting_options', [])
                        prefs['setting'] = options[argument]['id']
                    current.update(page=0, view='preferences')
                    if action == 'save':
                        current['message'] = '偏好已保存，下次搜索自动使用'
                if action == 'save':
                    self.store.preferences(owner, value=self.store.get(sid)['preferences'])
            elif action in ('sites', 'settings'):
                if action == 'sites':
                    sources = Indexer().get_search_sources()
                    names = ['全部站点', *sources.values()]
                    keys = ['all', *('i' + key for key in sources)]
                    with self.store.edit(sid) as current:
                        current.update(site_options=names, site_option_ids=keys, view='sites', page=0)
                else:
                    options = [{'id': None, 'name': '站点/系统默认'}] + [
                        {'id': key, 'name': value.get('name') or str(key)}
                        for key, value in Downloader().get_download_setting().items()]
                    with self.store.edit(sid) as current:
                        current.update(setting_options=options, view='settings', page=0)
            elif action == 'detail':
                if argument not in record['results']:
                    raise ValueError('资源已失效')
                with self.store.edit(sid) as current:
                    current.update(view='detail', detail=argument)
            elif action in ('download', 'source'):
                source_index = None
                if action == 'source':
                    argument, source_index = argument
                if argument not in record['results'] or record['state'] in ('canceled', 'failed', 'interrupted'):
                    raise ValueError('请重新搜索后下载')
                item = record['results'][argument]
                source = selected_source(item, record['preferences'], source_index)
                if not source:
                    raise ValueError('站点来源已失效，请重新选择')
                if not source.get('enclosure'):
                    raise ValueError('该资源仅提供站点详情，无法直接下载')
                self.enqueue(sid, self.download, sid, epoch, argument, source_index=source_index)
            elif action == 'status':
                self.enqueue(sid, self.refresh_downloads, sid)
            elif action == 'subscribe':
                if not record['selected'] or record['state'] in ACTIVE_SEARCH_STATES:
                    raise ValueError('请先完成电影搜索')
                self.enqueue(sid, self.subscribe, sid)
            else:
                raise ValueError('不支持的操作')
            self.publish(sid)
        except ValueError as error:
            self.client().search_message(chat, str(error), [])
        except IndexError:
            self.client().search_message(chat, '所选项目已变化，请刷新后重试', [])

    def search(self, sid, epoch):
        with self.search_scope(sid, epoch) as cancel:
            if not cancel.is_set():
                self._search(sid, epoch, cancel)

    def _search(self, sid, epoch, cancel):
        record = self.store.get(sid)
        media = unpack_media(record['selected'])
        prefs = record['preferences']
        site_ids = prefs.get('site_ids') or []
        if prefs['sites']:
            sources = Indexer().get_search_sources()
            if not site_ids:
                # 只存名称的旧偏好必须逐项唯一匹配，避免扩展到同名站点。
                for name in prefs['sites']:
                    matches = [key for key, value in sources.items() if value == name]
                    if len(matches) != 1:
                        raise SiteSelectionError(f'站点 {name} 不可用或重名，请重新选择站点')
                    site_ids.append(matches[0])
            if any(key not in sources for key in site_ids):
                raise SiteSelectionError('偏好中的站点已停用或移除，请重新选择站点')
            prefs.update(sites=[sources[key] for key in site_ids], site_ids=site_ids)
        if not media.tmdb_info or not str(media.tmdb_id).isdigit():
            # Douban puts a DB: subject ID in tmdb_id. Resolve the selected
            # title/year/type, retaining the candidate's requested season/episode.
            resolved = Media().get_media_info(title=media.get_title_string(), mtype=media.type, strict=True)
            if not resolved or resolved.skip_reason or not resolved.tmdb_info:
                raise ValueError('无法匹配 TMDB 作品')
            media.set_tmdb_info(resolved.tmdb_info)
            if not str(media.tmdb_id).isdigit() or not media.tmdb_info:
                raise ValueError('无法匹配 TMDB 作品')
        if cancel.is_set():
            return
        downloader = Downloader()
        exists, no_exists, messages = downloader.check_exists_medias(meta_info=media)
        with self.store.edit(sid) as current:
            if cancel.is_set() or current['epoch'] != epoch or current['state'] != 'queued':
                return
            current['selected'] = pack_media(media)
            current['preferences'].update(sites=prefs['sites'], site_ids=site_ids)
            current.update(state='exists' if exists else 'searching',
                           message='媒体库中已有这部作品' if exists else '正在搜索资源…')
        self.publish(sid)
        if exists or cancel.is_set():
            return
        last_update = 0.0
        collected = {}
        detail_ids = []
        def progress(results, report, flush=False):
            nonlocal last_update
            current = self.store.get(sid)
            if cancel.is_set() or current['epoch'] != epoch or current['state'] != 'searching':
                cancel.set()
                return
            for item in results:
                rid = resource_key(item)
                # 网页先返回大量只读条目时，为稍后到达的可下载结果留出空间。
                if rid not in collected and len(collected) >= 500 and item.enclosure and detail_ids:
                    del collected[detail_ids.pop()]
                if rid not in collected and len(collected) < 500:
                    collected[rid] = pack_media(item)
                    collected[rid]['sources'] = []
                    if not item.enclosure:
                        detail_ids.append(rid)
                if rid in collected and item.enclosure:
                    source = {key: getattr(item, key) for key in ('site', 'enclosure', 'page_url',
                              'site_order', 'seeders', 'upload_volume_factor', 'download_volume_factor')}
                    source['search_source_id'] = getattr(item, 'search_source_id', None)
                    sources = collected[rid]['sources']
                    key = (source['search_source_id'] or source['site'], source['enclosure'])
                    if len(sources) < 10 and not any(
                            (value['search_source_id'] or value['site'], value['enclosure']) == key for value in sources):
                        sources.append(source)
            # Persist and edit in batches, not once for every site completion.
            if not flush and time.monotonic() - last_update < 2:
                return
            with self.store.edit(sid) as current:
                if cancel.is_set() or current['epoch'] != epoch or current['state'] != 'searching':
                    cancel.set()
                    return
                current.update(report={key: dict(value) for key, value in report.items()}, results=copy.deepcopy(collected),
                               message='正在搜索资源…')
            last_update = time.monotonic()
            self.publish(sid)
        context = {'cancel_event': cancel, 'on_progress': progress, 'include_web': True, 'site_ids': site_ids}
        searcher = Searcher()
        sites = record['preferences']['sites'] or media.search_sites
        searcher.search_one_media(media, SearchType.TG, no_exists, sites=sites,
                                  search_context=context, search_only=True)
        # Keep the same dispatch context so a web hit doesn't suppress PT
        # fallback or repeat an already submitted query.
        fallback_sites = download_fallback_sites(context.get('results'), context)
        if (not context.get('results') or fallback_sites) and not cancel.is_set():
            aliases = (media.tmdb_info or {}).get('alternative_titles') or {}
            provider = searcher.media.movie if media.type == MediaType.MOVIE else searcher.media.tv
            if not aliases and provider:
                try:
                    details = provider.details(media.tmdb_id, append_to_response='alternative_titles', language='en-US')
                    aliases = details.get('alternative_titles') or {}
                except Exception as error:
                    log.warn(f'【Telegram Search】别名查询失败：{type(error).__name__}')
            titles = aliases.get('titles') or aliases.get('results') or []
            known = {name.casefold() for name in (media.title, media.cn_name, media.original_title,
                                                 context.get('english_word')) if name}
            names = []
            for value in titles:
                alias = value.get('title')
                if alias and value.get('iso_3166_1') in ('US', 'GB', 'CN') and alias.casefold() not in known:
                    known.add(alias.casefold())
                    names.append(alias)
            alias_filters = media_search_filters(media, fallback_sites or sites)
            for alias in names[:2]:
                if cancel.is_set():
                    break
                found = searcher.search_medias(alias, alias_filters, media, SearchType.TG,
                                              search_context=context)
                if cancel.is_set():
                    break
                if found:
                    # 别名命中的网页已通过 progress 保留，其余别名仅需补查可下载站点。
                    remaining_sites = download_fallback_sites(found, context)
                    if not remaining_sites:
                        break
                    alias_filters = media_search_filters(media, remaining_sites)
        progress([], context.get('report', {}), flush=True)
        with self.store.edit(sid) as current:
            if cancel.is_set() or current['state'] != 'searching':
                return
            current.update(state='results', message='搜索完成' if current['results'] else '没有找到有效资源')
        self.publish(sid)
        if cancel.is_set():
            return
        settings = Config().get_config('pt')
        results = self.store.get(sid)
        # 只有网页来源时不启动下载或订阅。混合检索中，网页命中不代表 PT 已补齐。
        has_download = any(item.get('enclosure') for item in results['results'].values())
        download_sites = [site for site in results['report'].values() if not site.get('detail_only')]
        if not has_download and not download_sites and (results['report'] or results['results']):
            return
        incomplete = not has_download
        if settings.get('search_auto', True) and has_download:
            # 在下载器按作品择优前排除详情页，防止高优先级网页条目挤掉可下载版本。
            items = [unpack_media(value) for _, value in visible_results(results) if value.get('enclosure')]
            # batch_download removes accepted episode coverage from this same missing list.
            accepted = False
            pending = []
            for item in downloader.get_download_list(items) if items else []:
                if cancel.is_set():
                    return
                outcome = self.download(sid, epoch, resource_key(item), automatic=True, no_exists=no_exists)
                if outcome == 'accepted':
                    accepted = True
                elif outcome != 'not_submitted':
                    pending.append(item)
            incomplete = not accepted or bool(no_exists)
            if pending and settings.get('search_no_result_rss') and not cancel.is_set():
                incomplete = self._check_pending_coverage(sid, media, no_exists, pending, downloader, cancel)
        if incomplete and settings.get('search_no_result_rss') and not cancel.is_set():
            self.subscribe(sid)

    def _check_pending_coverage(self, sid, media, remaining, pending, downloader, cancel):
        # These receipts predate this batch or have an uncertain outcome. A pack
        # can have just one video selected, even after the downloader reports 100%.
        missing = {(entry['season'] if entry['season'] is not None else 1, episode)
                   for entry in remaining.get(media.tmdb_id, [])
                   for episode in (entry['episodes'] or range(1, entry['total_episodes'] + 1))}
        receipts = self.store.get(sid)['downloads']
        possible = set()
        for item in pending:
            if not missing or cancel.is_set():
                return False
            receipt = receipts.get(resource_key(item))
            seasons, episodes = set(item.get_season_list()), set(item.get_episode_list())
            scope = {(s, e) for s, e in missing if s in seasons and (not episodes or e in episodes)}
            if not scope:
                continue
            if receipt and receipt['state'] == 'exists':
                missing.difference_update(scope)
                continue
            coverage = None
            if receipt and receipt['state'] != 'submitting':
                try:
                    status = downloader.get_search_task_status(receipt['tag'], receipt['setting'], receipt['site'],
                                                               coverage_media=item)
                    coverage = status.get('selected_episodes')
                except Exception as error:
                    # A failed read must leave the submitted download and its receipt intact.
                    log.warn(f'【Telegram Search】无法核实下载选集：{type(error).__name__}')
            if coverage is None:
                possible.update(scope)
            else:
                missing.difference_update(tuple(number) for number in coverage)
        if missing and not missing.difference(possible) and not cancel.is_set():
            with self.store.edit(sid) as record:
                if record['state'] == 'results':
                    record['message'] = '已有下载的选集暂时无法核实，已暂缓自动订阅，请核对下载器'
            self.publish(sid)
        return bool(missing.difference(possible))

    def download(self, sid, epoch, rid, automatic=False, no_exists=None, source_index=None):
        # The durable claim precedes downloader I/O. A timeout stays unknown;
        # neither a second click nor a restart is allowed to resubmit it.
        record = self.store.get(sid)
        if record['epoch'] != epoch or record['state'] in ('canceled', 'failed', 'interrupted'):
            return
        item = record['results'].get(rid)
        if not item:
            return 'not_submitted'
        source = selected_source(item, record['preferences'], source_index)
        if not source or not source.get('enclosure'):
            return 'not_submitted'
        media = unpack_media({**item, **source})
        setting = record['preferences']['setting'] or media.download_setting
        tag = 'nts-' + hashlib.sha256((record['owner'] + rid + str(setting)).encode()).hexdigest()[:24]
        operation = dict(tag=tag, state='submitting', message='正在提交下载', setting=setting,
                         site=media.site, task_id=None)
        if not self.store.claim_download(sid, epoch, rid, operation):
            self.publish(sid)
            # The prior receipt has no exact manifest of selected episodes.
            return
        media.user_name = record['user_name']
        self.publish(sid)
        downloader = Downloader()
        tag_lookup_complete = False
        attempted = False
        def before_submit():
            nonlocal attempted
            self.check_submission(sid, epoch)
            attempted = True
        try:
            status = downloader.get_search_task_status(operation['tag'], setting, media.site)
            tag_lookup_complete = not status.get('lookup_failed')
            if not tag_lookup_complete:
                operation.update(state='not_submitted', message='下载器查询失败，尚未提交；可稍后重试下载')
            elif status.get('task_id'):
                operation.update(status)
            else:
                exists, _, _ = downloader.check_exists_medias(meta_info=media)
                if exists:
                    operation.update(state='exists', message='媒体库中已存在，未重复下载')
                elif self.store.get(sid)['state'] in ('canceled', 'failed', 'interrupted'):
                    # A stop during downloader/library checks still precedes
                    # submission; preserve the receipt without starting a task.
                    operation.update(state='not_submitted', message='搜索已停止，尚未提交下载')
                else:
                    if automatic:
                        media.download_setting = setting
                        downloaded, _ = downloader.batch_download(SearchType.TG, [media],
                            need_tvs=no_exists, user_name=record['user_name'], task_tag=tag,
                            before_submit=before_submit)
                        result = bool(downloaded)
                    else:
                        result, _ = downloader.download(media, download_setting=setting, task_tag=tag,
                                                         before_submit=before_submit)
                    if result:
                        operation.update(state='accepted', message='已提交到下载器')
                    elif attempted:
                        operation.update(state='unknown', message='提交状态待确认，请查询下载器后处理')
                    else:
                        # Downloader errors can include private tracker URLs. Keep the retry hint safe for chat.
                        operation.update(state='not_submitted', message='尚未提交下载，请检查资源链接和下载设置后重试')
        except SearchCancelled:
            # A batch may already have submitted an earlier item. Keep that
            # receipt uncertain rather than allowing a duplicate submission.
            operation.update(state='unknown' if attempted else 'not_submitted',
                             message='搜索已停止；已尝试提交的下载请查询下载器' if attempted
                             else '搜索已停止，尚未提交下载')
        except Exception as error:
            log.error(f'【Telegram Search】下载{"提交" if attempted else "检查"}失败：{type(error).__name__}')
            operation.update(state='unknown' if attempted else 'not_submitted',
                             message='提交状态待确认，请查询下载器；不会自动重复提交' if attempted
                             else '下载前检查失败，尚未提交；可稍后重试下载')
        for related_sid in self.store.update_download(sid, rid, **operation):
            self.publish(related_sid)
        # A failed tag lookup leaves this click safely retryable, but cannot
        # establish that automatic RSS would not repeat an earlier download.
        return operation['state'] if tag_lookup_complete else 'unknown'

    def refresh_downloads(self, sid, background=False):
        record = self.store.get(sid)
        changed = set()
        operations = sorted(((rid, op) for rid, op in record['downloads'].items()
                             if op['state'] in PENDING_DOWNLOAD_STATES),
                            key=lambda item: item[1].get('checked_at', 0))
        for rid, operation in operations[:4 if background else 20]:
            status = Downloader().get_search_task_status(operation['tag'], operation['setting'], operation['site'])
            changes = status if status.get('task_id') else {}
            related = self.store.update_download(sid, rid, checked_at=time.time(), **changes)
            if changes and operation['state'] != changes['state']:
                changed.update(related)
        if not background:
            changed.add(sid)
        for related_sid in changed:
            self.publish(related_sid)

    def refresh_pending(self):
        """Use the existing scheduler budget; notify only task state changes."""
        if not Message().get_interactive_client(SearchType.TG):
            return
        for sid in self.store.pending_download_sessions('telegram', limit=5):
            self.refresh_downloads(sid, background=True)

    def subscribe(self, sid):
        record = self.store.get(sid)
        media = unpack_media(record['selected'])
        sites = record['preferences']['sites'] or media.search_sites
        if sites:
            # 订阅将空列表解释为“全部站点”，不能把仅选网页来源静默扩大为全站订阅。
            ids = record['preferences'].get('site_ids')
            if ids:
                allowed = Indexer().get_search_sources(web=False)
                sites = [allowed[key] for key in ids if key in allowed]
            else:
                allowed = set(Indexer().get_indexer_names())
                sites = [site for site in sites if site in allowed]
            if not sites:
                with self.store.edit(sid) as current:
                    if current['state'] == 'results':
                        current['message'] = '所选来源不支持订阅搜索，请在筛选与偏好中切换站点'
                self.publish(sid)
                return
        with self.store.edit(sid) as record:
            if record.get('subscription') or record['state'] in ('canceled', 'failed', 'interrupted'):
                return
            record['subscription'] = 'submitting'
        try:
            code, message, _ = Subscribe().add_rss_subscribe(
                mtype=media.type, name=media.title, year=media.year, season=media.begin_season,
                mediaid=media.tmdb_id, state='R', rss_sites=media.rss_sites,
                search_sites=sites,
                before_submit=lambda: self.check_submission(sid, record['epoch']))
        except SearchCancelled:
            with self.store.edit(sid) as current:
                current['subscription'] = None
            self.publish(sid)
            return
        with self.store.edit(sid) as current:
            current['subscription'] = 'accepted' if code == 0 else None
            if current['state'] not in ('canceled', 'failed', 'interrupted'):
                current['message'] = '已添加订阅' if code == 0 else '订阅失败：' + str(message)
        self.publish(sid)

    def publish(self, sid):
        with self.lock:
            if len(self.publish_locks) > 100:
                self.publish_locks = {key: gate for key, gate in self.publish_locks.items()
                                      if key in self.store or gate.locked()}
            gate = self.publish_locks.setdefault(sid, threading.Lock())
        with gate:
            record = self.store.get(sid)
            text, keyboard = render_search_message(record)
            try:
                message_id = self.client().search_message(record['chat'], text, keyboard, record['message_id'])
            except RuntimeError as error:
                log.warn(f'【Telegram Search】状态消息未送达：{error}')
                return
            if message_id != record['message_id']:
                with self.store.edit(sid) as current:
                    current['message_id'] = message_id
