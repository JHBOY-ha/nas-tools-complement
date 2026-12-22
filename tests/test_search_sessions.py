"""Behavior regressions for isolated movie searches and durable Telegram actions."""
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import Mock, patch

from app.helper.search_sessions import SearchSessions, pack_media, unpack_media
from app.downloader import Downloader
from app.media.meta import MetaInfo
from app.subscribe import Subscribe
from app.utils.types import DownloaderType, IndexerType, MediaType, SearchType
from app.utils.llm_client import LLMClient
from app.utils.search_cancellation import search_cancellation, search_is_canceled
from app.utils.workload import TaskQueueFull
from web.backend.telegram_search import TelegramSearch, resource_key
from web.backend.telegram_search_view import render_search_message


TMDB_MOVIE_RESPONSE = {
    'id': 68726, 'media_type': 'movie', 'title': '环太平洋',
    'original_title': 'Pacific Rim', 'original_language': 'en',
    'release_date': '2013-07-11', 'genre_ids': [28, 878],
    'genres': [{'id': 878, 'name': 'Science Fiction'}],
    'external_ids': {'imdb_id': 'tt1663662'},
    'alternative_titles': {'titles': [{'iso_3166_1': 'US', 'title': 'Pacific Rim'}]},
}


def movie(title='沙丘', year='2021', tmdbid=438631):
    media = MetaInfo(title, use_llm=False)
    media.set_tmdb_info({'id': tmdbid, 'media_type': MediaType.MOVIE, 'title': title,
        'original_title': 'Dune', 'original_language': 'en', 'release_date': year + '-01-01',
        'genres': [], 'overview': '电影简介'})
    # Artwork is fixed in offline tests; presentation must not query Fanart.
    media.fanart_backdrop = 'https://example.invalid/backdrop.jpg'
    media.fanart_poster = 'https://example.invalid/poster.jpg'
    return media


def torrent(name='Dune.2021.1080p.WEB-DL', url='magnet:?xt=urn:btih:abc', site='Test'):
    media = movie()
    media.org_string = name
    media.enclosure, media.site = url, site
    media.resource_pix = '1080p'
    media.size, media.seeders = 1024 ** 3, 10
    return media


class SearchLLMCancellationTest(TestCase):
    def setUp(self):
        self.config = {'base_url': 'https://llm.invalid/v1', 'api_key': 'offline-key',
                       'model': 'offline', 'timeout': 20, 'max_retries': 2}

    def test_stopped_search_does_not_construct_or_call_llm_client(self):
        cancel = threading.Event()
        cancel.set()
        with patch('app.utils.llm_client.OpenAI') as sdk, search_cancellation(cancel, disable_llm_retries=True):
            self.assertIsNone(LLMClient(self.config).complete_json('system', 'user'))
        sdk.assert_not_called()

    def test_cancellable_request_disables_sdk_retries_without_changing_shared_client(self):
        sdk, request = Mock(), Mock()
        sdk.with_options.return_value = request
        reply = {'choices': [{'message': {'content': '{"ok": true}'}}]}
        request.chat.completions.create.return_value = reply
        sdk.chat.completions.create.return_value = reply
        cancel = threading.Event()
        with patch('app.utils.llm_client.OpenAI', return_value=sdk):
            client = LLMClient(self.config)
            with search_cancellation(cancel, disable_llm_retries=True):
                self.assertEqual(client.complete_json('system', 'user'), {'ok': True})
                cancel.set()
                self.assertEqual(client.complete_text('system', 'user'), '')
            self.assertEqual(client.complete_json('system', 'next user'), {'ok': True})
        sdk.with_options.assert_called_once_with(timeout=20, max_retries=0)
        request.chat.completions.create.assert_called_once()
        sdk.chat.completions.create.assert_called_once()

    def test_stop_while_preparing_request_prevents_sdk_send(self):
        cancel = threading.Event()
        sdk = Mock()
        def options(**kwargs):
            cancel.set()
            return sdk
        sdk.with_options.side_effect = options
        with patch('app.utils.llm_client.OpenAI', return_value=sdk), \
                search_cancellation(cancel, disable_llm_retries=True):
            self.assertEqual(LLMClient(self.config).complete_text('system', 'user'), '')
        sdk.chat.completions.create.assert_not_called()


class SearchSessionFixture(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store_type = SearchSessions.__closure__[0].cell_contents
        self.store = self.store_type(self.directory.name)


class SearchSessionsTest(SearchSessionFixture):
    def test_snapshot_round_trip_preserves_movie_and_resource_identity(self):
        media = torrent()
        record, _ = self.store.create(1, -10, '沙丘')
        with self.store.edit(record['id']) as current:
            current.update(state='results', selected=pack_media(media),
                           results={'r1': pack_media(media)})
        loaded = self.store_type(self.directory.name).get(record['id'])
        restored = unpack_media(loaded['results']['r1'])
        self.assertEqual((restored.tmdb_id, restored.type, restored.enclosure),
                         (438631, MediaType.MOVIE, media.enclosure))
        self.assertEqual(restored.tmdb_info['media_type'], MediaType.MOVIE)
        self.assertEqual(restored.get_title_string(), media.get_title_string())
        self.assertEqual(os.stat(os.path.join(self.directory.name, record['id'] + '.json')).st_mode & 0o777, 0o600)

    def test_sdk_metadata_round_trip_keeps_nested_values_and_snapshot_identity(self):
        from app.media.tmdbv3api.as_obj import AsObj
        info = AsObj(**TMDB_MOVIE_RESPONSE)
        info['media_type'] = MediaType.MOVIE
        media = MetaInfo('环太平洋', use_llm=False)
        media.set_tmdb_info(info)
        record, _ = self.store.create(1, 1, '环太平洋')
        snapshot = pack_media(media)
        with self.store.edit(record['id']) as current:
            current.update(state='candidates', candidates=[snapshot])
        self.assertIsInstance(snapshot['tmdb_info'], dict)
        self.assertEqual(snapshot['tmdb_info']['genres'], [{'id': 878, 'name': 'Science Fiction'}])
        self.assertEqual(snapshot['tmdb_info']['alternative_titles']['titles'][0]['title'], 'Pacific Rim')
        info.genres[0].name = 'later mutation'
        self.assertEqual(snapshot['tmdb_info']['genres'][0]['name'], 'Science Fiction')
        reloaded = self.store_type(self.directory.name).get(record['id'])
        self.assertEqual(reloaded['candidates'][0], snapshot)
        restored = unpack_media(reloaded['candidates'][0])
        self.assertEqual((restored.tmdb_id, restored.type, restored.imdb_id),
                         (68726, MediaType.MOVIE, 'tt1663662'))
        before = self.store.get(record['id'])['updated_at']
        with self.store.edit(record['id']):
            pass
        self.assertEqual(self.store.get(record['id'])['updated_at'], before)

    def test_concurrent_searches_and_redelivery_remain_isolated(self):
        first, created = self.store.create(1, -10, '沙丘', request_id=15)
        again, created_again = self.store.create(1, -10, '沙丘', request_id=15)
        second, _ = self.store.create(1, -10, '星际穿越', request_id=16)
        other, _ = self.store.create(2, -10, '沙丘', request_id=17)
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first['id'], again['id'])
        self.assertEqual(len({first['id'], second['id'], other['id']}), 3)
        with self.assertRaises(ValueError):
            self.store.owned(first['id'], 2, -10)
        with self.assertRaises(ValueError):
            self.store.owned(first['id'], 1, -11)
        with self.assertRaises(ValueError):
            self.store.owned(first['id'], 1, -10, epoch=99)
        with self.assertRaises(ValueError):
            self.store.owned(first['id'], 1, -10, channel='web')

    def test_restart_preserves_results_but_does_not_replay_mutations(self):
        record, _ = self.store.create(1, 1, '沙丘')
        with self.store.edit(record['id']) as current:
            current.update(state='searching', results={'r1': pack_media(torrent())},
                           downloads={'r1': {'state': 'submitting', 'tag': 'nts-test'}})
        loaded = self.store_type(self.directory.name).get(record['id'])
        self.assertEqual(loaded['state'], 'interrupted')
        self.assertEqual(loaded['downloads']['r1']['state'], 'unknown')
        self.assertIn('r1', loaded['results'])

    def test_failed_persistence_does_not_publish_claim(self):
        record, _ = self.store.create(1, 1, '沙丘')
        with patch.object(self.store, '_save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError), self.store.edit(record['id']) as current:
                current['downloads']['r1'] = {'state': 'submitting'}
        self.assertEqual(self.store.get(record['id'])['downloads'], {})

    def test_unchanged_edit_preserves_persisted_snapshot(self):
        record, _ = self.store.create(1, 1, '沙丘')
        path = os.path.join(self.directory.name, record['id'] + '.json')
        with open(path, 'rb') as stream:
            before = stream.read()
        with self.store.edit(record['id']):
            pass
        with open(path, 'rb') as stream:
            self.assertEqual(stream.read(), before)
        self.assertEqual(self.store.get(record['id'])['updated_at'], record['updated_at'])

    def test_media_snapshot_does_not_share_mutable_recognition_data(self):
        media = movie()
        media.note['source'] = {'title': '沙丘'}
        snapshot = pack_media(media)
        media.tmdb_info['title'] = '后续识别的片名'
        media.note['source']['title'] = '后续备注'
        self.assertEqual(snapshot['tmdb_info']['title'], '沙丘')
        self.assertEqual(snapshot['note']['source']['title'], '沙丘')


    def test_pending_download_query_is_scoped_ordered_and_returns_detached_data(self):
        ids = []
        for channel, state, checked, tag in (
                ('web', 'accepted', 0, None), ('telegram', 'accepted', 20, 'new'),
                ('telegram', 'unknown', 5, 'old'), ('telegram', 'organized', 0, 'done')):
            record, _ = self.store.create(1, 1, '沙丘', channel=channel)
            with self.store.edit(record['id']) as current:
                current['downloads']['r1'] = {'state': state, 'checked_at': checked, 'tag': tag}
            ids.append(record['id'])
        self.assertEqual(self.store.pending_download_sessions('telegram', limit=1), [ids[2]])
        receipt = self.store.find_download('old')
        receipt['state'] = 'changed by caller'
        self.assertEqual(self.store.get(ids[2])['downloads']['r1']['state'], 'unknown')

    def test_expired_download_receipts_leave_search_quota_but_survive_restart(self):
        for index in range(100):
            record, _ = self.store.create('alice', 'alice', 'Show', channel='web')
            with self.store.edit(record['id']) as current:
                current.update(state='results', expires_at=time.time() - 1,
                               results={'0': pack_media(torrent())},
                               downloads={'0': {'state': 'accepted', 'tag': f'task-{index}', 'message': '已提交'}})
        self.store.create(1, 1, 'New search', channel='telegram')
        restored = self.store_type(self.directory.name)
        old = restored.owned(record['id'], 'alice', 'alice')
        self.assertTrue(old['archived'])
        self.assertEqual(old['results'], {})
        self.assertEqual(restored.find_download('task-99')['state'], 'accepted')
        self.assertIn(record['id'], restored.pending_download_sessions('web', limit=100))

    def test_upgrade_shares_confirmed_receipt_with_older_inflight_copy(self):
        ids = []
        for state in ('submitting', 'accepted'):
            item, _ = self.store.create(1, 1, '沙丘')
            with self.store.edit(item['id']) as record:
                record['downloads']['r1'] = dict(tag='nts-old', state=state, message=state)
            ids.append(item['id'])
        restored = self.store_type(self.directory.name)
        for sid in ids:
            self.assertEqual(restored.get(sid)['downloads']['r1']['state'], 'accepted')



class TelegramSearchTest(SearchSessionFixture):
    def setUp(self):
        super().setUp()
        service_type = TelegramSearch.__closure__[0].cell_contents
        self.helper = Mock()
        self.service = service_type(self.store, self.helper)
        self.client = Mock()
        self.client.search_message.return_value = 101
        self.service.client = lambda: self.client
        self.record, _ = self.store.create(1, 1, '沙丘 2021')
        self.sid = self.record['id']

    def ready(self, items=None):
        items = items or [torrent()]
        with self.store.edit(self.sid) as record:
            record.update(state='results', view='results', selected=pack_media(movie()),
                          results={resource_key(item): pack_media(item) for item in items})
        return resource_key(items[0])

    def test_numeric_movie_title_starts_a_search_without_a_reply_target(self):
        self.service.receive('1917', 1, 1, request_id=1917)
        record = self.store.find_message(1, 1, 101)
        self.assertEqual(record['query'], '1917')
        self.assertNotEqual(record['id'], self.sid)
        self.assertEqual(record['state'], 'identifying')
        self.helper.start_thread.assert_called_once()

    def test_douban_subject_resolves_before_library_lookup(self):
        from app.media.douban import DouBan
        candidate_data = {'type_name': MediaType.MOVIE.value, 'target': {
            'title': '沙丘', 'year': '2021', 'id': '12345'}}
        douban_type = DouBan.__closure__[0].cell_contents
        douban = douban_type.__new__(douban_type)
        douban.doubanapi = Mock()
        douban.doubanapi.search.return_value = {'items': [candidate_data]}
        candidate = douban.search_douban_medias('沙丘')[0]
        with self.store.edit(self.sid) as record:
            record.update(state='queued', selected=pack_media(candidate), view='results')
        with patch('web.backend.telegram_search.Media') as resolver, patch('web.backend.telegram_search.Downloader') as dl:
            resolver.return_value.get_media_info.return_value = None
            with self.assertRaisesRegex(ValueError, 'TMDB'):
                self.service.search(self.sid, 0)
            dl.assert_not_called()
            resolver.return_value.get_media_info.return_value = movie()
            dl.return_value.check_exists_medias.return_value = (True, {}, [])
            self.service.search(self.sid, 0)
            resolved = dl.return_value.check_exists_medias.call_args.kwargs['meta_info']
            self.assertEqual((resolved.douban_id, resolved.tmdb_id, resolved.tmdb_info['id']),
                             ('12345', 438631, 438631))
            resolver.return_value.get_media_info.assert_called_with(title='沙丘 (2021)', mtype=MediaType.MOVIE, strict=True)

    def test_identify_persists_real_sdk_candidates_with_and_without_year(self):
        from app.media import Media
        from app.media.tmdbv3api import Search
        # SDK construction initializes process-wide defaults; restore them when
        # this isolated provider test ends.
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        provider = Media.__new__(Media)
        provider.tmdb = True
        provider.search = Search()
        # Only the SDK request boundary is replaced. Media lookup, candidate
        # parsing, SDK AsObj construction and session persistence remain real.
        def response(action, *args, **kwargs):
            return {'results': [] if action == '/search/tv' else [TMDB_MOVIE_RESPONSE]}
        with patch('web.backend.web_utils.Media', return_value=provider), \
                patch.object(provider.search, '_call', side_effect=response):
            for query in ('环太平洋', '环太平洋 2013'):
                with self.subTest(query=query):
                    record, _ = self.store.create(1, 1, query)
                    self.service.identify(record['id'], 0)
                    saved = self.store.get(record['id'])
                    self.assertEqual(saved['state'], 'queued')
                    self.assertEqual(saved['selected']['tmdb_id'], 68726)
                    self.assertEqual(saved['selected']['tmdb_info']['media_type'], MediaType.MOVIE)
                    self.assertIsInstance(saved['selected']['tmdb_info']['genres'][0], dict)
                    reloaded = self.store_type(self.directory.name).get(record['id'])
                    self.assertEqual(reloaded['selected'], saved['selected'])

    def test_text_search_uses_one_shot_sites_and_download_profile_across_candidate_pages(self):
        self.store.preferences(1, value={'quality': '', 'max_gb': 0, 'sites': ['Default'], 'setting': 2})
        record, _ = self.store.create(1, 1, '沙丘 2021 Tracker 快速盘')
        with patch('web.backend.search_torrents.Sites') as sites, \
                patch('web.backend.telegram_search.Indexer') as indexer, \
                patch('web.backend.search_torrents.Downloader') as downloader, \
                patch('web.backend.telegram_search.WebUtils.search_media_infos') as lookup:
            sites.return_value.get_sites.return_value = [{'name': 'Tracker'}]
            indexer.return_value.get_search_sources.return_value = {'a' * 16: 'Tracker'}
            downloader.return_value.get_download_setting.return_value = {'7': {'name': '快速盘', 'id': 7}}
            lookup.return_value = [movie(), movie(year='1984', tmdbid=841)]
            self.service.identify(record['id'], 0)
            saved = self.store.get(record['id'])
            lookup.assert_called_once_with('沙丘 2021', page=1)
            self.assertEqual((saved['preferences']['sites'], saved['preferences']['setting']), (['Tracker'], 7))
            self.assertEqual(saved['preferences']['site_ids'], ['a' * 16])
            self.assertEqual(saved['candidates'][0]['rss_sites'], ['Tracker'])
            self.assertEqual(self.store.preferences(1)['sites'], ['Default'])
            with self.store.edit(record['id']) as current:
                current['state'] = 'identifying'
                current['preferences']['sites'] = ['New']
            self.service.identify(record['id'], 0, page=2)
            lookup.assert_called_with('沙丘 2021', page=2)
            self.assertEqual(self.store.get(record['id'])['preferences']['sites'], ['New'])
            indexer.return_value.get_search_sources.assert_called_once()

    def test_old_candidate_button_cannot_select_from_new_search(self):
        with self.store.edit(self.sid) as record:
            record.update(state='candidates', candidates=[pack_media(movie(year='1984', tmdbid=841)), pack_media(movie())])
        newer, _ = self.store.create(1, 1, '别的电影')
        self.service.action(self.sid, 0, 'pick', 1, 1, 1)
        self.assertEqual(self.store.get(self.sid)['selected']['tmdb_id'], 438631)
        self.assertIsNone(self.store.get(newer['id'])['selected'])
        self.assertEqual(self.store.get(self.sid)['epoch'], 1)
        self.service.action(self.sid, 0, 'pick', 0, 1, 1)
        self.assertEqual(self.helper.start_thread.call_count, 1)

    def test_pages_filters_and_details_keep_stable_resource_ids(self):
        items = [torrent(f'Dune.resource.{n}', f'https://example.test/{n}') for n in range(8)]
        rid = self.ready(items)
        record = self.store.get(self.sid)
        text, buttons = render_search_message(record)
        self.assertIn('第 1 页', text)
        self.assertTrue(any(rid in button.get('callback_data', '') for row in buttons for button in row))
        self.service.action(self.sid, 0, 'page', 1, 1, 1)
        self.assertIn('第 2 页', render_search_message(self.store.get(self.sid))[0])
        self.service.action(self.sid, 0, 'detail', rid, 1, 1)
        self.assertIn('Dune.resource.0', render_search_message(self.store.get(self.sid))[0])
        for row in buttons:
            for button in row:
                self.assertLessEqual(len(button['callback_data'].encode()), 64)

    def test_web_releases_keep_distinct_ids_and_never_offer_download(self):
        items = [torrent(name, url=None, site='网页站') for name in ('沙丘.4K', '沙丘.2160p', '沙丘.1080p')]
        for item, pix in zip(items, ('4K', '2160p', '1080p')):
            item.page_url = 'https://example.org/movie/1'
            item.resource_pix = pix
        rid = self.ready(items)
        with self.store.edit(self.sid) as record:
            record['preferences']['quality'] = '2160p'
            record['report'] = {'blocked': {'name': '另一站', 'state': 'failed', 'reason': '站点返回 HTTP 403'}}
        record = self.store_type(self.directory.name).get(self.sid)
        text, rows = render_search_message(record)
        self.assertIn('有效资源 2 / 已收集 3', text)
        self.assertIn('另一站：站点返回 HTTP 403', text)
        self.assertNotIn('沙丘.1080p', text)
        self.assertNotIn(':download:', str(rows))
        self.service.action(self.sid, 0, 'detail', rid, 1, 1)
        text, rows = render_search_message(self.store.get(self.sid))
        self.assertIn('仅提供站点详情', text)
        self.assertIn({'text': '站点详情', 'url': items[0].page_url}, [b for row in rows for b in row])
        self.assertNotIn(':download:', str(rows))
        with patch('web.backend.telegram_search.Downloader') as downloader:
            self.service.action(self.sid, 0, 'download', rid, 1, 1)
            self.service.action(self.sid, 0, 'source', (rid, 0), 1, 1)
            self.helper.start_thread.assert_not_called()
            self.assertEqual(self.service.download(self.sid, 0, rid), 'not_submitted')
            downloader.assert_not_called()
        self.assertEqual(self.store.get(self.sid)['downloads'], {})

    def test_late_download_remains_available_after_full_web_page(self):
        from copy import copy
        self.ready()
        with self.store.edit(self.sid) as record:
            record.update(state='queued', results={})
        web = torrent(url=None, site='网页站')
        web.page_url = 'https://example.org/movie/1'
        releases = []
        for n in range(500):
            release = copy(web)
            release.org_string = f'沙丘.2160p.{n}'
            releases.append(release)
        pt = torrent(site='PT')

        def search(*args, search_context, **kwargs):
            search_context['on_progress'](releases, {})
            self.service.action(self.sid, 0, 'detail', resource_key(releases[-1]), 1, 1)
            search_context['on_progress']([pt], {})
            search_context['results'] = releases + [pt]

        with patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Searcher') as searcher, \
                patch('web.backend.telegram_search.Config') as config, \
                patch.object(self.service, 'download', return_value='accepted') as download:
            config.return_value.get_config.return_value = {'search_auto': True}
            downloader.return_value.check_exists_medias.return_value = (False, {}, [])
            downloader.return_value.get_download_list.side_effect = lambda items: items
            searcher.return_value.search_one_media.side_effect = search
            self.service.search(self.sid, 0)
        record = self.store.get(self.sid)
        self.assertEqual(len(record['results']), 500)
        self.assertIn(resource_key(pt), record['results'])
        self.assertIn('有效资源 500', render_search_message(record)[0])
        download.assert_called_once_with(self.sid, 0, resource_key(pt), automatic=True, no_exists={})

    def test_subscription_never_widens_web_only_site_selection(self):
        self.ready()
        with self.store.edit(self.sid) as record:
            record['preferences']['sites'] = ['网页站']
        with patch('web.backend.telegram_search.Indexer') as indexer, \
                patch('web.backend.telegram_search.Subscribe') as subscriptions:
            indexer.return_value.get_indexer_names.return_value = ['PT']
            self.service.subscribe(self.sid)
            subscriptions.assert_not_called()
            self.assertIn('不支持订阅搜索', self.store.get(self.sid)['message'])
            with self.store.edit(self.sid) as record:
                record['preferences']['sites'] = ['网页站', 'PT']
            add = subscriptions.return_value.add_rss_subscribe
            add.return_value = (0, '', None)
            self.service.subscribe(self.sid)
            self.assertEqual(add.call_args.kwargs['search_sites'], ['PT'])

    def test_site_buttons_survive_reordering_and_ignore_reserved_display_text(self):
        self.ready()
        first, second = 'a' * 16, 'b' * 16
        with patch('web.backend.telegram_search.Indexer') as indexer:
            sources = indexer.return_value.get_search_sources
            sources.return_value = {first: '全部站点', second: 'PT'}
            self.service.action(self.sid, 0, 'sites', None, 1, 1)
            _, rows = render_search_message(self.store.get(self.sid))
            all_button, actual_site = rows[0][0], rows[1][0]
            self.assertNotEqual(all_button['callback_data'], actual_site['callback_data'])
            self.assertNotEqual(all_button['text'], actual_site['text'])
            self.assertLessEqual(len(actual_site['callback_data'].encode()), 64)
            sources.return_value = {second: 'PT', first: '已改名'}
            self.service.action(self.sid, 0, 'sites', None, 1, 1)
            for button, expected in ((actual_site, [first]), (all_button, [])):
                self.service.callback({'id': button['text'], 'from': {'id': 1}, 'message': {'chat': {'id': 1}},
                                       'data': button['callback_data']})
                worker, args = self.helper.start_thread.call_args.args
                worker(*args)
                self.assertEqual(self.store.get(self.sid)['preferences']['site_ids'], expected)
                if expected:
                    self.assertEqual(self.store.get(self.sid)['preferences']['sites'], ['已改名'])

    def test_preference_never_follows_another_source_with_same_name(self):
        self.ready()
        with self.store.edit(self.sid) as record:
            record.update(state='queued', results={})
            record['preferences'].update(sites=['同名'], site_ids=['1' * 16])
        with patch('web.backend.telegram_search.Indexer') as indexer, \
                patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Subscribe') as subscribe:
            indexer.return_value.get_search_sources.return_value = {'2' * 16: '同名'}
            self.service.search(self.sid, 0)
            downloader.assert_not_called()
            saved = self.store.get(self.sid)
            self.assertEqual(saved['view'], 'preferences')
            self.assertIn('停用', saved['message'])
            self.service.subscribe(self.sid)
            subscribe.assert_not_called()

    def test_merged_result_uses_selected_id_for_details_and_submission(self):
        item = torrent(site='同名')
        item.search_source_id = '1' * 16
        item.page_url = 'https://first.example.org/details'
        rid = self.ready([item])
        alternate = {'site': '同名', 'search_source_id': '2' * 16,
                     'enclosure': item.enclosure + '&dn=second', 'page_url': 'https://second.example.org/details'}
        with self.store.edit(self.sid) as record:
            record['preferences'].update(sites=['同名'], site_ids=['2' * 16])
            record['results'][rid]['sources'] = [
                dict(site=item.site, search_source_id=item.search_source_id, enclosure=item.enclosure,
                     page_url=item.page_url), alternate]
        self.service.action(self.sid, 0, 'detail', rid, 1, 1)
        _, rows = render_search_message(self.store.get(self.sid))
        self.assertIn(alternate['page_url'], str(rows))
        self.assertNotIn(item.page_url, str(rows))
        self.assertNotIn(f':source:{rid}_0', str(rows))
        with patch('web.backend.telegram_search.Downloader') as dl:
            self.service.action(self.sid, 0, 'source', (rid, 0), 1, 1)
            self.helper.start_thread.assert_not_called()
            self.assertEqual(self.service.download(self.sid, 0, rid, source_index=0), 'not_submitted')
            dl.assert_not_called()
            dl.return_value.get_search_task_status.return_value = {}
            dl.return_value.check_exists_medias.return_value = (False, {}, [])
            dl.return_value.download.return_value = (True, '')
            self.service.download(self.sid, 0, rid)
            self.assertEqual(dl.return_value.download.call_args.args[0].enclosure, alternate['enclosure'])

    def test_filtering_all_pt_results_preserves_no_result_subscription(self):
        for include_web in (False, True):
            with self.subTest(include_web=include_web):
                self.ready()
                with self.store.edit(self.sid) as record:
                    record.update(state='queued', results={})
                    record['preferences']['quality'] = '2160p'
                items = [torrent(site='PT')]
                if include_web:
                    web = torrent(site='网页站', url=None)
                    web.resource_pix = '2160p'
                    items.append(web)

                def search(*args, search_context, **kwargs):
                    search_context['results'] = items
                    search_context['on_progress'](items, {})

                with patch('web.backend.telegram_search.Downloader') as downloader, \
                        patch('web.backend.telegram_search.Searcher') as searcher, \
                        patch('web.backend.telegram_search.Config') as config, \
                        patch.object(self.service, 'subscribe') as subscribe:
                    downloader.return_value.check_exists_medias.return_value = (False, {}, [])
                    searcher.return_value.search_one_media.side_effect = search
                    config.return_value.get_config.return_value = {'search_auto': True, 'search_no_result_rss': True}
                    self.service.search(self.sid, 0)
                    downloader.return_value.batch_download.assert_not_called()
                    subscribe.assert_called_once_with(self.sid)

    def test_first_readonly_alias_keeps_second_alias_for_pt_only(self):
        selected = movie()
        selected.tmdb_info['alternative_titles'] = {'titles': [
            {'iso_3166_1': 'US', 'title': 'Dune Alpha'}, {'iso_3166_1': 'US', 'title': 'Dune Beta'}]}
        with self.store.edit(self.sid) as record:
            record.update(state='queued', view='results', selected=pack_media(selected))
        report = {'pt': {'name': 'PT', 'state': 'empty'},
                  'web': {'name': '网页站', 'state': 'done', 'detail_only': True}}

        def initial(*args, search_context, **kwargs):
            search_context.update(results=[], report=report)

        def fallback(alias, filters, *args, search_context):
            rows = [torrent(site='网页站', url=None)] if alias == 'Dune Alpha' else [torrent(site='PT')]
            search_context['on_progress'](rows, report)
            return rows

        with patch('web.backend.telegram_search.Searcher') as searcher, \
                patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Config') as config:
            searcher.return_value.search_one_media.side_effect = initial
            searcher.return_value.search_medias.side_effect = fallback
            downloader.return_value.check_exists_medias.return_value = (False, {}, [])
            config.return_value.get_config.return_value = {'search_auto': False}
            self.service.search(self.sid, 0)
            calls = searcher.return_value.search_medias.call_args_list
            self.assertEqual([call.args[0] for call in calls], ['Dune Alpha', 'Dune Beta'])
            self.assertEqual(calls[-1].args[1]['site'], ['PT'])
        self.assertCountEqual([item['site'] for item in self.store.get(self.sid)['results'].values()],
                              ['网页站', 'PT'])

    def test_expired_message_offers_new_search_and_never_downloads(self):
        rid = self.ready()
        with self.store.edit(self.sid) as record:
            record['expires_at'] = time.time() - 1
        self.service.action(self.sid, 0, 'download', rid, 1, 1)
        self.helper.start_thread.assert_not_called()
        self.assertIn('搜索已过期', self.client.search_message.call_args.args[1])

    def test_cancel_late_results_cannot_start_auto_download(self):
        self.ready()
        with self.store.edit(self.sid) as record:
            record.update(state='queued', results={})
        downloader = Mock()
        downloader.check_exists_medias.return_value = (False, {}, [])
        def search(*args, **kwargs):
            self.service.action(self.sid, 0, 'cancel', None, 1, 1)
            kwargs['search_context']['on_progress']([torrent()], {'a': {'state': 'done'}})
        with patch('web.backend.telegram_search.Downloader', return_value=downloader), \
                patch('web.backend.telegram_search.Searcher') as searcher:
            searcher.return_value.search_one_media.side_effect = search
            self.service.search(self.sid, 0)
        self.assertEqual(self.store.get(self.sid)['state'], 'canceled')
        self.assertEqual(self.store.get(self.sid)['results'], {})
        downloader.download.assert_not_called()
        downloader.get_download_list.assert_not_called()

    def test_failed_and_expired_searches_offer_stop_without_queue_capacity(self):
        for state, expired in (('searching', False), ('failed', False), ('interrupted', False),
                               ('searching', True), ('failed', True)):
            with self.subTest(state=state, expired=expired):
                with self.store.edit(self.sid) as record:
                    record.update(state=state, expires_at=time.time() + (-1 if expired else 60))
                event, other_event = threading.Event(), threading.Event()
                self.service.cancel_events[(self.sid, 0)] = event
                self.service.cancel_events[('another-session', 0)] = other_event
                _, rows = render_search_message(self.store.get(self.sid))
                button = next(button for row in rows for button in row if button['text'] == '停止搜索')
                self.helper.start_thread.side_effect = TaskQueueFull('busy')
                self.service.callback({'id': f'{state}-{expired}', 'from': {'id': 1},
                    'message': {'chat': {'id': 1}}, 'data': button['callback_data']})
                self.assertTrue(event.is_set())
                self.assertFalse(other_event.is_set())
                self.assertEqual(self.store.get(self.sid)['state'], 'canceled')
                self.helper.start_thread.assert_not_called()

    def test_stop_before_worker_start_skips_all_provider_work(self):
        self.ready()
        self.service.action(self.sid, 0, 'cancel', None, 1, 1)
        with patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Media') as media, \
                patch('web.backend.telegram_search.WebUtils.search_media_infos') as identify:
            self.service.search(self.sid, 0)
            self.service.identify(self.sid, 0)
        downloader.assert_not_called()
        media.assert_not_called()
        identify.assert_not_called()
        self.assertFalse(self.service.cancel_events)

    def test_stop_during_library_check_skips_search_and_preserves_canceled_state(self):
        self.ready()
        with self.store.edit(self.sid) as record:
            record['state'] = 'queued'
        def check(**kwargs):
            self.service.action(self.sid, 0, 'cancel', None, 1, 1)
            self.assertTrue(search_is_canceled())
            return False, {}, []
        with patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Searcher') as searcher:
            downloader.return_value.check_exists_medias.side_effect = check
            self.service.search(self.sid, 0)
        searcher.assert_not_called()
        self.assertEqual(self.store.get(self.sid)['state'], 'canceled')
        self.assertFalse(search_is_canceled())

    def test_search_exception_signals_workers_before_failure_is_published(self):
        self.ready()
        with self.store.edit(self.sid) as record:
            record.update(state='queued', results={})
        events = []
        def fail(*args, **kwargs):
            events.append(kwargs['search_context']['cancel_event'])
            raise RuntimeError('offline search failure')
        with patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Searcher') as searcher, \
                patch.object(self.service, 'subscribe') as subscribe:
            downloader.return_value.check_exists_medias.return_value = (False, {}, [])
            searcher.return_value.search_one_media.side_effect = fail
            self.service.run_job(self.sid, self.service.search, (self.sid, 0), {})
        self.assertTrue(events[0].is_set())
        self.assertFalse(self.service.cancel_events)
        self.assertEqual(self.store.get(self.sid)['state'], 'failed')
        searcher.return_value.search_medias.assert_not_called()
        downloader.return_value.get_download_list.assert_not_called()
        subscribe.assert_not_called()
        self.assertIn('操作失败', self.client.search_message.call_args.args[1])
        self.assertTrue(any(button['text'] == '停止搜索'
                            for row in self.client.search_message.call_args.args[2] for button in row))

    def test_stopped_job_failure_does_not_replace_stop_confirmation(self):
        def fail():
            self.service.action(self.sid, 0, 'cancel', None, 1, 1)
            raise RuntimeError('late provider failure')
        self.service.run_job(self.sid, fail, (), {})
        record = self.store.get(self.sid)
        self.assertEqual(record['state'], 'canceled')
        self.assertIn('搜索已停止', record['message'])

    def test_stop_during_alias_lookup_skips_fallback_and_automatic_actions(self):
        self.ready()
        with self.store.edit(self.sid) as record:
            record.update(state='queued', results={})
        def aliases(*args, **kwargs):
            self.service.action(self.sid, 0, 'cancel', None, 1, 1)
            return {'alternative_titles': {'titles': [{'iso_3166_1': 'US', 'title': 'Dune: Part One'}]}}
        with patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Searcher') as searcher, \
                patch('web.backend.telegram_search.Subscribe') as subscribe:
            downloader.return_value.check_exists_medias.return_value = (False, {}, [])
            searcher.return_value.media.movie.details.side_effect = aliases
            self.service.search(self.sid, 0)
            self.service.subscribe(self.sid)
        searcher.return_value.search_medias.assert_not_called()
        downloader.return_value.get_download_list.assert_not_called()
        subscribe.assert_not_called()

    def test_failure_in_another_job_stops_the_same_sessions_active_search(self):
        event = threading.Event()
        self.service.cancel_events[(self.sid, 0)] = event
        def fail():
            raise RuntimeError('offline status failure')
        self.service.run_job(self.sid, fail, (), {})
        self.assertTrue(event.is_set())
        self.assertEqual(self.store.get(self.sid)['state'], 'failed')

    def test_stop_during_download_checks_prevents_unsubmitted_automatic_download(self):
        rid = self.ready()
        def check(**kwargs):
            self.service.action(self.sid, 0, 'cancel', None, 1, 1)
            return False, {}, []
        with patch('web.backend.telegram_search.Downloader') as downloader:
            downloader.return_value.get_search_task_status.return_value = {}
            downloader.return_value.check_exists_medias.side_effect = check
            self.service.download(self.sid, 0, rid, automatic=True)
        downloader.return_value.batch_download.assert_not_called()
        downloader.return_value.download.assert_not_called()
        self.assertEqual(self.store.get(self.sid)['downloads'][rid]['state'], 'not_submitted')

    def test_stop_during_subscription_lookup_prevents_database_write(self):
        for media_type in (MediaType.MOVIE, MediaType.TV):
            with self.subTest(media_type=media_type):
                self.ready()
                selected = movie()
                selected.type = media_type
                selected.begin_season = 1 if media_type == MediaType.TV else None
                with self.store.edit(self.sid) as record:
                    record['selected'] = pack_media(selected)
                provider = Subscribe.__new__(Subscribe)
                provider.dbhelper, provider.media = Mock(), Mock()
                def stop():
                    self.service.action(self.sid, 0, 'cancel', None, 1, 1)
                def lookup(**kwargs):
                    if media_type == MediaType.MOVIE:
                        stop()
                    return selected
                def episodes(**kwargs):
                    stop()
                    return 10
                provider.media.get_tmdb_season_episodes_num.side_effect = episodes
                with patch('web.backend.telegram_search.Subscribe', return_value=provider), \
                        patch('app.subscribe.WebUtils.get_mediainfo_from_id', side_effect=lookup):
                    self.service.subscribe(self.sid)
                provider.dbhelper.insert_rss_movie.assert_not_called()
                provider.dbhelper.insert_rss_tv.assert_not_called()
                record = self.store.get(self.sid)
                self.assertEqual(record['state'], 'canceled')
                self.assertIsNone(record['subscription'])
                self.assertIn('搜索已停止', record['message'])

    def make_submission_downloader(self):
        # Keep the real single/batch download implementations. Substitute only
        # configuration, external queries, persistence and downloader transport.
        downloader_type = Downloader.__closure__[0].cell_contents
        downloader = downloader_type.__new__(downloader_type)
        downloader.sites, downloader.dbhelper, downloader.message = Mock(), Mock(), Mock()
        downloader.get_search_task_status = Mock(return_value={})
        downloader.check_exists_medias = Mock(return_value=(False, {}, []))
        downloader.get_download_setting = Mock(return_value={})
        downloader.get_default_download_setting = Mock(return_value=1)
        downloader._Downloader__get_client_type = Mock(return_value=DownloaderType.Aria2)
        client = Mock()
        client.add_torrent.return_value = True
        downloader._Downloader__get_client = Mock(return_value=client)
        downloader._Downloader__get_download_dir_info = Mock(return_value={'path': '/tmp/offline'})
        return downloader, client

    def test_stop_during_torrent_fetch_prevents_manual_and_automatic_submission(self):
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                rid = self.ready([torrent(url='https://example.invalid/offline.torrent')])
                downloader, client = self.make_submission_downloader()
                def fetch(**kwargs):
                    self.service.action(self.sid, 0, 'cancel', None, 1, 1)
                    client.add_torrent.assert_not_called()
                    return '', b'offline-torrent', '', [], ''
                with patch('web.backend.telegram_search.Downloader', return_value=downloader), \
                        patch('app.downloader.downloader.Torrent') as transport:
                    transport.return_value.get_torrent_info.side_effect = fetch
                    self.service.download(self.sid, 0, rid, automatic=automatic)
                client.add_torrent.assert_not_called()
                downloader.dbhelper.insert_download_history.assert_not_called()
                downloader.message.send_download_fail_message.assert_not_called()
                record = self.store.get(self.sid)
                self.assertEqual(record['state'], 'canceled')
                self.assertEqual(record['downloads'][rid]['state'], 'not_submitted')

    def test_stop_after_downloader_submission_preserves_confirmed_receipt(self):
        rid = self.ready()
        downloader, client = self.make_submission_downloader()
        def submitted(*args, **kwargs):
            self.service.action(self.sid, 0, 'cancel', None, 1, 1)
            return True
        client.add_torrent.side_effect = submitted
        with patch('web.backend.telegram_search.Downloader', return_value=downloader):
            self.service.download(self.sid, 0, rid, automatic=True)
        client.add_torrent.assert_called_once()
        record = self.store.get(self.sid)
        self.assertEqual(record['state'], 'canceled')
        self.assertEqual(record['downloads'][rid]['state'], 'accepted')

    def test_completed_subscription_does_not_overwrite_later_stop_confirmation(self):
        self.ready()
        provider = Subscribe.__new__(Subscribe)
        provider.dbhelper = Mock()
        def written(**kwargs):
            self.service.action(self.sid, 0, 'cancel', None, 1, 1)
            return 0
        provider.dbhelper.insert_rss_movie.side_effect = written
        with patch('web.backend.telegram_search.Subscribe', return_value=provider), \
                patch('app.subscribe.WebUtils.get_mediainfo_from_id', return_value=movie()):
            self.service.subscribe(self.sid)
        record = self.store.get(self.sid)
        self.assertEqual(record['subscription'], 'accepted')
        self.assertEqual(record['state'], 'canceled')
        self.assertIn('搜索已停止', record['message'])

    def test_double_click_and_another_session_submit_only_once(self):
        rid = self.ready()
        started, release = threading.Event(), threading.Event()
        downloader = Mock()
        downloader.get_search_task_status.return_value = {}
        downloader.check_exists_medias.return_value = (False, {}, [])
        def submit(*args, **kwargs):
            started.set()
            release.wait(3)
            return True, ''
        downloader.download.side_effect = submit
        with patch('web.backend.telegram_search.Downloader', return_value=downloader), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.service.download, self.sid, 0, rid)
            try:
                self.assertTrue(started.wait(2))
                second = pool.submit(self.service.download, self.sid, 0, rid)
                second.result(2)
            finally:
                release.set()
            first.result(2)
            another, _ = self.store.create(1, 1, '沙丘 again')
            with self.store.edit(another['id']) as record:
                record.update(state='results', results={rid: pack_media(torrent())})
            self.service.download(another['id'], 0, rid)
        self.assertEqual(downloader.download.call_count, 1)
        self.assertEqual(self.store.get(self.sid)['downloads'][rid]['state'], 'accepted')

        from web.backend.telegram_search import _parse_callback
        _, rows = render_search_message(self.store.get(self.sid))
        status = next(button for row in rows for button in row if button['text'] == '1 查看状态')
        self.assertEqual(_parse_callback(status['callback_data']), (self.sid, 0, 'status', None))

    def test_concurrent_sessions_share_failure_retry_and_persisted_result(self):
        rid = self.ready()
        other, _ = self.store.create(1, 1, '沙丘 again')
        with self.store.edit(other['id']) as record:
            record.update(state='results', results={rid: pack_media(torrent())})
        started, release = threading.Event(), threading.Event()
        def busy(*args):
            started.set()
            self.assertTrue(release.wait(3))
            return {'lookup_failed': True}
        with patch('web.backend.telegram_search.Downloader') as factory, ThreadPoolExecutor(1) as pool:
            downloader = factory.return_value
            downloader.get_search_task_status.side_effect = busy
            first = pool.submit(self.service.download, self.sid, 0, rid)
            try:
                self.assertTrue(started.wait(2))
                self.service.download(other['id'], 0, rid)
                self.assertEqual(self.store.get(other['id'])['downloads'][rid]['state'], 'submitting')
            finally:
                release.set()
            first.result(2)
            for sid in (self.sid, other['id']):
                self.assertEqual(self.store.get(sid)['downloads'][rid]['state'], 'not_submitted')
            downloader.get_search_task_status.side_effect = None
            downloader.get_search_task_status.return_value = {}
            downloader.check_exists_medias.return_value = (False, {}, [])
            downloader.download.return_value = (True, '')
            self.service.download(other['id'], 0, rid)
            self.service.download(self.sid, 0, rid)
            downloader.download.assert_called_once()
            restored = self.store_type(self.directory.name)
            for sid in (self.sid, other['id']):
                self.assertEqual(restored.get(sid)['downloads'][rid]['state'], 'accepted')

    def test_uncertain_submission_is_not_retried_after_restart(self):
        rid = self.ready()
        downloader, client = self.make_submission_downloader()
        client.add_torrent.side_effect = TimeoutError('timeout')
        with patch('web.backend.telegram_search.Downloader', return_value=downloader):
            self.service.download(self.sid, 0, rid)
            self.service.store = self.store_type(self.directory.name)
            self.service.download(self.sid, 0, rid)
        client.add_torrent.assert_called_once()
        self.assertEqual(self.service.store.get(self.sid)['downloads'][rid]['state'], 'unknown')

    def test_preferences_persist_per_user_and_do_not_mutate_other_search(self):
        self.ready()
        other, _ = self.store.create(2, 2, '其他')
        self.service.action(self.sid, 0, 'quality', None, 1, 1)
        self.service.action(self.sid, 0, 'save', None, 1, 1)
        new, _ = self.store.create(1, 1, '下一部')
        self.assertEqual(new['preferences']['quality'], '1080p')
        self.assertEqual(self.store.get(other['id'])['preferences']['quality'], '')

    def test_callback_owner_checked_before_dispatch(self):
        self.service.callback({'id': 'query', 'from': {'id': 2},
            'message': {'chat': {'id': 1}}, 'data': f'nts:{self.sid}:0:cancel:0'})
        self.helper.start_thread.assert_not_called()
        self.assertEqual(self.store.get(self.sid)['state'], 'identifying')

    def test_queue_rejection_is_visible_and_can_be_restarted(self):
        self.helper.start_thread.side_effect = TaskQueueFull('busy')
        self.service.enqueue(self.sid, self.service.identify, self.sid, 0)
        self.assertEqual(self.store.get(self.sid)['state'], 'interrupted')
        self.assertIn('任务队列繁忙', self.client.search_message.call_args.args[1])

    def test_callback_redelivery_is_admitted_only_once(self):
        query = {'id': 'same-query', 'from': {'id': 1}, 'message': {'chat': {'id': 1}},
                 'data': f'nts:{self.sid}:0:quality:0'}
        self.service.callback(query)
        self.service.callback(query)
        self.assertEqual(self.helper.start_thread.call_count, 1)

    def test_complete_search_collects_results_without_touching_web_table(self):
        from app.searcher import Searcher
        self.ready()
        with self.store.edit(self.sid) as record:
            record.update(state='queued', results={})
        searcher = Searcher.__new__(Searcher)
        searcher.media, searcher.progress, searcher.dbhelper = Mock(), Mock(), Mock()
        searcher.indexer = Mock()
        item = torrent()
        alternate = torrent(url='magnet:?xt=urn:btih:abc&tr=https://tracker.invalid', site='Other')
        extracted = [torrent(url='[//a/@href|||]') for _ in range(2)]
        for index, result in enumerate(extracted):
            result.page_url = f'https://example.test/release/{index}'
        def index_search(**kwargs):
            kwargs['search_context']['on_progress']([item], {'test': {'name': 'Test', 'state': 'done', 'valid': 1}})
            kwargs['search_context']['on_progress']([alternate], {'other': {'name': 'Other', 'state': 'done', 'valid': 1}})
            kwargs['search_context']['on_progress'](extracted, {})
            return [item, alternate] + extracted
        searcher.indexer.search_by_keyword.side_effect = index_search
        downloader = Mock()
        downloader.check_exists_medias.return_value = (False, {}, [])
        with patch('web.backend.telegram_search.Downloader', return_value=downloader), \
                patch('web.backend.telegram_search.Searcher', return_value=searcher), \
                patch('web.backend.telegram_search.Config') as config, patch('app.searcher.Config') as search_config:
            config.return_value.get_config.return_value = {'search_auto': False}
            search_config.return_value.get_config.return_value = {}
            self.service.search(self.sid, 0)
        record = self.store.get(self.sid)
        self.assertEqual(record['state'], 'results')
        self.assertEqual(len(record['results']), 3)
        self.assertEqual(len(record['results'][resource_key(item)]['sources']), 2)
        searcher.dbhelper.delete_all_search_torrents.assert_not_called()
        searcher.dbhelper.insert_search_results.assert_not_called()
        downloader.download.assert_not_called()
        downloader.get_search_task_status.return_value = {}
        downloader.download.return_value = (True, '')
        with patch('web.backend.telegram_search.Downloader', return_value=downloader):
            self.service.callback({'id': 'source-choice', 'from': {'id': 1},
                'message': {'chat': {'id': 1}}, 'data': f'nts:{self.sid}:0:source:{resource_key(item)}_1'})
            # Execute the queued callback and download through their real entry
            # points; only the queue and downloader are substituted.
            worker, arguments = self.helper.start_thread.call_args.args
            worker(*arguments)
            worker, arguments = self.helper.start_thread.call_args.args
            worker(*arguments)
        self.assertEqual(downloader.download.call_args.args[0].site, 'Other')

    def test_alias_fallback_uses_selected_identity_and_stops_after_success(self):
        self.ready()
        with self.store.edit(self.sid) as record:
            record.update(state='queued', results={})
        downloader, searcher = Mock(), Mock()
        downloader.check_exists_medias.return_value = (False, {}, [])
        searcher.media.movie.details.return_value = {'alternative_titles': {'titles': [
            {'iso_3166_1': 'US', 'title': 'Dune'},
            {'iso_3166_1': 'US', 'title': 'Dune: Part One'},
            {'iso_3166_1': 'GB', 'title': 'Another title'}]}}
        def fallback(*args, **kwargs):
            item = torrent()
            kwargs['search_context']['on_progress']([item], {})
            return [item]
        searcher.search_medias.side_effect = fallback
        with patch('web.backend.telegram_search.Downloader', return_value=downloader), \
                patch('web.backend.telegram_search.Searcher', return_value=searcher), \
                patch('web.backend.telegram_search.Config') as config:
            config.return_value.get_config.return_value = {'search_auto': False}
            self.service.search(self.sid, 0)
        searcher.media.movie.details.assert_called_once_with(438631, append_to_response='alternative_titles', language='en-US')
        searcher.search_medias.assert_called_once()
        self.assertEqual(searcher.search_medias.call_args.args[0], 'Dune: Part One')
        self.assertEqual(len(self.store.get(self.sid)['results']), 1)

    def test_alias_query_keeps_requested_season_episode_and_sites(self):
        from tests.recognition_fixture import FakeTmdb
        from app.searcher import Searcher
        fixture = FakeTmdb(self)
        fixture.tv(42, 'Show', seasons={1: 12, 2: 12})
        series = fixture.media.get_media_info('Show.S02E03.mkv')
        series.tmdb_info['alternative_titles'] = {'results': [{'iso_3166_1': 'US', 'title': 'Other Title'}]}
        series.search_sites = ['Selected']
        with self.store.edit(self.sid) as record:
            record.update(selected=pack_media(series), state='queued')
        searcher = Searcher.__new__(Searcher)
        searcher.media = fixture.media
        searcher.indexer = Mock()
        searcher.indexer.search_by_keyword.return_value = []
        with patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Searcher', return_value=searcher), \
                patch('app.searcher.Config') as config:
            config.return_value.get_config.return_value = {}
            downloader.return_value.check_exists_medias.return_value = (False, {}, [])
            self.service.search(self.sid, 0)
        calls = searcher.indexer.search_by_keyword.call_args_list
        self.assertEqual(calls[-1].kwargs['key_word'], 'Other Title')
        self.assertEqual(calls[-1].kwargs['filter_args'], calls[0].kwargs['filter_args'])
        self.assertEqual(calls[-1].kwargs['filter_args']['season'], [2])
        self.assertEqual(calls[-1].kwargs['filter_args']['episode'], [3])
        self.assertEqual(calls[-1].kwargs['filter_args']['site'], ['Selected'])

    def test_auto_subscribe_uses_remaining_episode_coverage_after_download(self):
        from tests.recognition_fixture import FakeTmdb
        fixture = FakeTmdb(self)
        fixture.tv(42, 'Show', seasons={1: 2})
        series = fixture.media.get_media_info('Show S01')
        release = fixture.media.get_media_info('Show.S01E01.mkv')
        release.set_torrent_info(site='Example', enclosure='magnet:?xt=urn:btih:abc', size=1024, seeders=2)
        for owner, (resource, missing, status, should_subscribe) in enumerate((
                (release, [1, 2], {}, True),
                (release, [1], {}, False),
                (series, [1, 2], {'task_id': 'old', 'state': 'downloading'}, False),
                (release, [1, 2], {'task_id': 'old', 'state': 'downloading'}, True))):
            with self.subTest(missing=missing, resource=resource.org_string, status=status):
                sid = self.store.create(owner, owner, 'Show')[0]['id']
                with self.store.edit(sid) as record:
                    record.update(selected=pack_media(series), state='queued')
                remaining = {42: [{'season': 1, 'episodes': missing.copy(), 'total_episodes': 2}]}
                downloader = object.__new__(type(Downloader()))
                downloader._download_order = 'seeder'
                downloader.check_exists_medias = Mock(return_value=(False, remaining, []))
                downloader.get_search_task_status = Mock(return_value=status)
                downloader.message = Mock()
                downloader.download = Mock(return_value=(True, ''))
                def search(*args, search_context, **kwargs):
                    search_context['on_progress']([resource], {})
                    search_context['results'] = [resource]
                with patch('web.backend.telegram_search.Downloader', return_value=downloader), \
                        patch('web.backend.telegram_search.Searcher') as searcher, \
                        patch('web.backend.telegram_search.Config') as config, \
                        patch.object(self.service, 'subscribe') as subscribe:
                    config.return_value.get_config.return_value = {'search_auto': True, 'search_no_result_rss': True}
                    searcher.return_value.search_one_media.side_effect = search
                    self.service.search(sid, 0)
                self.assertEqual(downloader.download.called, not status)
                self.assertEqual(subscribe.called, should_subscribe)

    def test_existing_season_task_only_covers_selected_video_files(self):
        from types import SimpleNamespace
        from tests.recognition_fixture import FakeTmdb
        fixture = FakeTmdb(self)
        fixture.tv(42, 'Show', seasons={1: 2})
        series = fixture.media.get_media_info('Show S01')
        series.set_torrent_info(site='Example', enclosure='magnet:?xt=urn:btih:abc', size=1024, seeders=2)
        for kind in (DownloaderType.QB, DownloaderType.TR):
            for prior, selected_count in ((False, 1), (True, 2), (True, None)):
                with self.subTest(kind=kind, prior=prior, selected_count=selected_count):
                    owner = f'{kind.name}-{selected_count}'
                    sid = self.store.create(owner, owner, 'Show')[0]['id']
                    with self.store.edit(sid) as record:
                        record.update(selected=pack_media(series), state='queued')
                        if prior:
                            record['downloads'][resource_key(series)] = dict(state='accepted', tag='old-tag',
                                setting=7, site='Example', message='已提交下载')
                    downloader = object.__new__(type(Downloader()))
                    downloader.media = fixture.media
                    downloader._download_order = 'seeder'
                    downloader.sites = Mock()
                    downloader.sites.get_site_download_setting.return_value = 7
                    downloader.get_download_setting = Mock(return_value={'downloader': kind.name})
                    downloader.check_exists_medias = Mock(return_value=(False,
                        {42: [{'season': 1, 'episodes': [], 'total_episodes': 2}]}, []))
                    client = Mock()
                    downloader._Downloader__get_client = Mock(return_value=client)
                    downloader.download = Mock()
                    task = SimpleNamespace(hash='hash', id=8, percentDone=1.0, progress=1.0, tags='', labels=[])
                    client.get_torrents.return_value = ([task], False)
                    files = [('Show.S01E01.mkv', True), ('Show.S01E02.mkv', selected_count == 2),
                             ('Show.S01E02.zh.srt', True)]
                    if selected_count is None:
                        client.get_files.return_value = []
                    elif kind == DownloaderType.QB:
                        client.get_files.return_value = [dict(name=name, priority=int(on)) for name, on in files]
                    else:
                        client.get_files.return_value = [SimpleNamespace(name=name, selected=on) for name, on in files]
                    def search(*args, search_context, **kwargs):
                        search_context['on_progress']([series], {})
                        search_context['results'] = [series]
                    with patch('web.backend.telegram_search.Downloader', return_value=downloader), \
                            patch('web.backend.telegram_search.Searcher') as searcher, \
                            patch('web.backend.telegram_search.Config') as config, \
                            patch.object(self.service, 'subscribe') as subscribe:
                        config.return_value.get_config.return_value = {'search_auto': True, 'search_no_result_rss': True}
                        searcher.return_value.search_one_media.side_effect = search
                        self.service.search(sid, 0)
                    downloader.download.assert_not_called()
                    client.get_files.assert_called_once()
                    self.assertEqual(subscribe.called, selected_count == 1)
                    if selected_count is None:
                        self.assertIn('暂缓自动订阅', self.store.get(sid)['message'])

    def test_automatic_download_uses_existing_batch_rules_and_task_tag(self):
        rid = self.ready()
        downloader = Mock()
        downloader.get_search_task_status.return_value = {}
        downloader.check_exists_medias.return_value = (False, {}, [])
        downloader.batch_download.return_value = ([torrent()], {})
        with patch('web.backend.telegram_search.Downloader', return_value=downloader):
            self.service.download(self.sid, 0, rid, automatic=True, no_exists={})
        downloader.batch_download.assert_called_once()
        self.assertTrue(downloader.batch_download.call_args.kwargs['task_tag'].startswith('nts-'))
        self.assertEqual(downloader.batch_download.call_args.kwargs['need_tvs'], {})
        downloader.download.assert_not_called()

    def test_retry_after_fetch_failure_stops_after_uncertain_submission(self):
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                rid = self.ready([torrent(url=f'https://example.invalid/{automatic}.torrent')])
                downloader, client = self.make_submission_downloader()
                client.add_torrent.return_value = False
                with patch('web.backend.telegram_search.Downloader', return_value=downloader), \
                        patch('app.downloader.downloader.Torrent') as transport:
                    transport.return_value.get_torrent_info.side_effect = [
                        (None, None, '', [], '未下载到种子数据'), ('', b'torrent', '', [], '')]
                    self.service.download(self.sid, 0, rid, automatic=automatic)
                    self.assertEqual(self.store.get(self.sid)['downloads'][rid]['state'], 'not_submitted')
                    client.add_torrent.assert_not_called()
                    self.service.download(self.sid, 0, rid, automatic=automatic)
                    self.assertEqual(self.store.get(self.sid)['downloads'][rid]['state'], 'unknown')
                    self.service.download(self.sid, 0, rid, automatic=automatic)
                    client.add_torrent.assert_called_once()

    def test_transmission_tag_lookup_reports_unrounded_progress(self):
        from transmission_rpc import Torrent
        downloader = Downloader()
        client = Mock()
        with patch.object(downloader, 'get_download_setting', return_value={'downloader': 'TR'}), \
                patch.object(downloader, '_Downloader__get_client', return_value=client):
            for progress, state in ((0.99999, 'downloading'), (1.0, 'complete')):
                task = Torrent(None, dict(id=7, percentDone=progress, labels=['nts-test']))
                client.get_torrents.return_value = ([task], False)
                result = downloader.get_search_task_status('nts-test', setting=1)
                self.assertEqual((result['task_id'], result['progress'], result['state']), ('7', progress, state))

    def test_downloader_lookup_failure_never_triggers_submission(self):
        rid = self.ready()
        downloader = Mock()
        downloader.get_search_task_status.return_value = {'lookup_failed': True}
        with patch('web.backend.telegram_search.Downloader', return_value=downloader):
            self.service.download(self.sid, 0, rid)
        downloader.download.assert_not_called()
        self.assertEqual(self.store.get(self.sid)['downloads'][rid]['state'], 'not_submitted')

    def test_confirmed_submission_is_not_downgraded_by_status_query_failure(self):
        rid = self.ready()
        downloader = Mock()
        downloader.get_search_task_status.side_effect = [{}, RuntimeError('status unavailable')]
        downloader.check_exists_medias.return_value = (False, {}, [])
        downloader.download.return_value = (True, '')
        with patch('web.backend.telegram_search.Downloader', return_value=downloader):
            self.service.download(self.sid, 0, rid)
            self.assertEqual(self.store.get(self.sid)['downloads'][rid]['state'], 'accepted')
            with self.assertRaises(RuntimeError):
                self.service.refresh_downloads(self.sid)
        self.assertEqual(self.store.get(self.sid)['downloads'][rid]['state'], 'accepted')
        downloader.download.assert_called_once()

    def test_background_status_only_publishes_lifecycle_changes(self):
        rid = self.ready()
        with self.store.edit(self.sid) as record:
            record['downloads'][rid] = {'state': 'downloading', 'message': '下载中',
                                        'setting': None, 'site': 'Test', 'tag': 'nts-test'}
        with patch('web.backend.telegram_search.Downloader') as downloader:
            downloader.return_value.get_search_task_status.return_value = {
                'task_id': 'abc', 'state': 'downloading', 'message': '下载中 30%'}
            self.service.refresh_downloads(self.sid, background=True)
            self.client.search_message.assert_not_called()
            downloader.return_value.get_search_task_status.return_value = {
                'task_id': 'abc', 'state': 'complete', 'message': '下载完成'}
            self.service.refresh_downloads(self.sid, background=True)
            self.client.search_message.assert_called_once()
        self.assertEqual(self.store.get(self.sid)['downloads'][rid]['state'], 'complete')


class WebSearchIsolationTest(SearchSessionFixture):
    def test_old_web_page_keeps_its_resources_and_other_users_cannot_read_it(self):
        from types import SimpleNamespace
        from flask import Flask, session
        from app.helper import DbHelper
        from web.action import WebAction
        app = Flask(__name__)
        app.secret_key = 'offline-test'
        first, _ = self.store.create('alice', 'alice', '沙丘', channel='web')
        second, _ = self.store.create('alice', 'alice', '新搜索', channel='web')
        with self.store.edit(first['id']) as record:
            record.update(state='results', results={'0': pack_media(torrent())})
        action = WebAction.__new__(WebAction)
        action.dbhelper = DbHelper()
        with app.test_request_context('/search?search_id=' + first['id']), \
                patch('app.helper.search_sessions.SearchSessions', return_value=self.store), \
                patch('web.action.current_user', SimpleNamespace(username='alice')):
            session['search_id'] = second['id']
            result = action.get_search_result()
            self.assertEqual(result['total'], 1)
            self.assertNotIn(':', next(iter(result['result'].values()))['key'])
        with app.test_request_context('/search?search_id=' + first['id']), \
                patch('app.helper.search_sessions.SearchSessions', return_value=self.store), \
                patch('web.action.current_user', SimpleNamespace(username='bob')):
            self.assertEqual(action.get_search_result()['total'], 0)

    def test_web_search_persists_isolated_snapshot_without_deleting_legacy_results(self):
        from web.backend import search_torrents
        from copy import copy
        item = torrent()
        items = []
        for index in range(501):
            release = copy(item)
            release.seeders = 501 - index
            release.site_order = int(index == 499)
            release.res_order = int(index == 500)
            items.append(release)
        record, _ = self.store.create('alice', 'alice', '沙丘', channel='web')
        with patch('app.helper.search_sessions.SearchSessions', return_value=self.store), \
                patch.object(search_torrents, 'Searcher') as searcher, \
                patch.object(search_torrents, 'DbHelper') as db, \
                patch.object(search_torrents, 'ProgressHelper'):
            searcher.return_value.search_medias.return_value = items
            code, _ = search_torrents.search_medias_for_web('沙丘', ident_flag=False, search_id=record['id'])
        self.assertEqual(code, 0)
        results = self.store.get(record['id'])['results']
        self.assertEqual(len(results), 500)
        self.assertEqual([results[str(i)]['seeders'] for i in (0, 1, 2, 499)], [1, 2, 501, 4])
        db.return_value.delete_all_search_torrents.assert_not_called()
        db.return_value.insert_search_results.assert_not_called()

    def test_repeated_web_download_uses_original_snapshot_once(self):
        from types import SimpleNamespace
        from flask import Flask
        from web.action import WebAction
        app = Flask(__name__)
        record, _ = self.store.create('alice', 'alice', '沙丘', channel='web')
        with self.store.edit(record['id']) as current:
            current.update(state='results', results={'0': pack_media(torrent())})
        action = WebAction.__new__(WebAction)
        with app.test_request_context('/do'), \
                patch('app.helper.search_sessions.SearchSessions', return_value=self.store), \
                patch('web.action.current_user', SimpleNamespace(username='alice')), \
                patch('web.action.Downloader') as downloader, patch('web.action.Message'), \
                patch('web.action.Media') as media:
            downloader.return_value.download.return_value = (True, '')
            for _ in range(2):
                self.assertEqual(action._WebAction__download({'id': record['id'] + ':0'})['retcode'], 0)
            downloader.return_value.download.assert_called_once()
            self.assertEqual(downloader.return_value.download.call_args.args[0].tmdb_id, 438631)
            media.assert_not_called()


class WebSearchPageTest(SearchSessionFixture):
    def setUp(self):
        super().setUp()
        from flask_login import UserMixin
        from app.helper import DbHelper
        import web.main as main

        self.client = main.App.test_client()
        self.user = UserMixin()
        self.user.id, self.user.username, self.user.pris = '1', 'alice', '资源搜索'
        self.indexer = Mock()
        self.indexer.get_client_type.return_value = IndexerType.BUILTIN
        self.indexer.get_indexer_hash_dict.return_value = {'public': {'name': '公开站点'}}
        for boundary in (patch.object(main.LoginManager, '_user_callback', return_value=self.user),
                         patch.object(main, 'Indexer', return_value=self.indexer),
                         patch.object(DbHelper, 'get_search_results', return_value=[]),
                         patch('app.helper.search_sessions.SearchSessions', return_value=self.store)):
            boundary.start()
            self.addCleanup(boundary.stop)

    def page(self, **query):
        from bs4 import BeautifulSoup
        with self.client.session_transaction() as session:
            session['_user_id'] = self.user.id
        response = self.client.post('/search', query_string=query)
        self.assertEqual(response.status_code, 200)
        # 搜索页是没有 charset 声明的 HTML 片段，直接传字节会让解析器猜错中文编码。
        return BeautifulSoup(response.get_data(as_text=True), 'html.parser')

    def test_first_visit_and_owned_search_feedback(self):
        import json
        page = self.page()
        self.assertIn('在 1 个站点中查找资源', page.get_text())
        self.assertEqual(page.select_one('input[name=keyword]')['value'], '')
        query = 'A & B <2025>'
        with patch('web.backend.search_torrents.Searcher') as searcher:
            searcher.return_value.media.get_media_info.return_value = None
            searcher.return_value.search_medias.return_value = []
            result = self.client.post('/do', data={
                'cmd': 'search', 'data': json.dumps({'search_word': query})
            }).get_json()
        self.assertEqual(result['code'], 1)
        page = self.page()
        self.assertIn(result['msg'], page.get_text())
        self.assertEqual(page.select_one('input[name=keyword]')['value'], query)
        self.user.username = 'bob'
        page = self.page(search_id=result['search_id'])
        self.assertNotIn(query, page.get_text())
        self.assertEqual(page.select_one('input[name=keyword]')['value'], '')

    def test_setup_actions_follow_indexer_and_permissions(self):
        self.indexer.get_indexer_hash_dict.return_value = {}
        for uid, permissions, indexer_type, destinations in (
                ('0', '', IndexerType.BUILTIN, ['?next=indexer', '?next=site']),
                ('0', '', IndexerType.PROWLARR, ['?next=indexer']),
                ('1', '资源搜索,站点管理', IndexerType.BUILTIN, ['?next=site']),
                ('1', '资源搜索,站点管理', IndexerType.JACKETT, []),
                ('1', '资源搜索,系统设置', IndexerType.BUILTIN, [])):
            with self.subTest(uid=uid, permissions=permissions, indexer=indexer_type):
                self.user.id, self.user.pris = uid, permissions
                self.indexer.get_client_type.return_value = indexer_type
                page = self.page()
                self.assertIn('暂无可搜索的站点', page.get_text())
                self.assertIsNone(page.select_one('form[role=search]'))
                self.assertEqual([a['href'] for a in page.select('.empty a')], destinations)
                if not destinations:
                    self.assertIn('联系管理员', page.get_text())

    def test_saved_resources_remain_visible_with_no_current_sites(self):
        self.indexer.get_indexer_hash_dict.return_value = {}
        search, _ = self.store.create('alice', 'alice', '沙丘', channel='web')
        item = torrent()
        item.upload_volume_factor = item.download_volume_factor = 1.0
        with self.store.edit(search['id']) as record:
            record.update(state='results', results={'0': pack_media(item)})
        with patch('web.action.MediaServer') as server:
            server.return_value.check_item_exists.return_value = False
            page = self.page(search_id=search['id'])
        self.assertIn('Dune.2021.1080p.WEB-DL', page.select_one('#media_cards').get_text())
        self.assertNotIn('暂无可搜索的站点', page.get_text())


class WebSearchReviewTest(SearchSessionFixture):
    def setUp(self):
        super().setUp()
        from types import SimpleNamespace
        from flask import Flask
        from web.action import WebAction
        self.app = Flask(__name__)
        self.app.secret_key = 'offline-test'
        context = self.app.test_request_context('/do')
        context.push()
        self.addCleanup(context.pop)
        self.action = WebAction.__new__(WebAction)
        for replacement in (
                patch('app.helper.search_sessions.SearchSessions', return_value=self.store),
                patch('web.action.current_user', SimpleNamespace(username='alice'))):
            replacement.start()
            self.addCleanup(replacement.stop)

    def test_jwt_search_results_and_download_without_cookies_keep_owner(self):
        from types import SimpleNamespace
        import web.main as main
        user = SimpleNamespace(username='alice', is_authenticated=True,
                               get_id=lambda: '1', pris='资源搜索,下载管理')
        with patch('web.security._cached_token_user', return_value=user), \
                patch('web.backend.search_torrents.Searcher') as searcher, \
                patch('web.action.MediaServer') as server, \
                patch('web.action.Downloader') as downloader, patch('web.action.Message'), \
                main.App.test_client(use_cookies=False) as client:
            searcher.return_value.search_medias.return_value = [torrent()]
            server.return_value.check_item_exists.return_value = False
            downloader.return_value.download.return_value = (True, '')
            headers = {'Authorization': 'Bearer fixture'}
            response = client.post('/api/v1/search/keyword', headers=headers,
                                   data={'search_word': 'Dune', 'unident': '1'})
            self.assertEqual(response.status_code, 200)
            sid = response.get_json()['data']['search_id']
            response = client.post('/api/v1/search/result', headers=headers)
            self.assertEqual(response.get_json()['data']['total'], 1)
            response = client.post('/api/v1/search/result', headers=headers, json={'search_id': sid})
            self.assertEqual(response.get_json()['data']['total'], 1)
            response = client.post('/api/v1/download/search', headers=headers, data={'id': sid + ':0'})
            self.assertTrue(response.get_json()['success'])
            searcher.return_value.search_medias.return_value = []
            client.post('/api/v1/search/keyword', headers=headers, data={'search_word': 'Other', 'unident': '1'})
            self.assertEqual(client.post('/api/v1/search/result', headers=headers).get_json()['data']['total'], 0)
            self.assertEqual(client.post('/api/v1/search/result', headers=headers,
                                         data={'search_id': sid}).get_json()['data']['total'], 1)
            user.username = 'bob'
            response = client.post('/api/v1/search/result', headers=headers)
            self.assertEqual(response.get_json()['data']['total'], 0)
            response = client.post('/api/v1/search/result', headers=headers, data={'search_id': sid})
            self.assertEqual(response.get_json()['data']['total'], 0)
            response = client.post('/api/v1/download/search', headers=headers, data={'id': sid + ':0'})
            self.assertFalse(response.get_json()['success'])
            downloader.return_value.download.assert_called_once()

    def test_web_retry_stops_at_actual_client_submission(self):
        record, _ = self.store.create('alice', 'alice', 'Dune', channel='web')
        with self.store.edit(record['id']) as current:
            current.update(state='results', results={'0': pack_media(torrent(url='https://example.test/file'))})
        kind = Downloader.__closure__[0].cell_contents
        downloader = kind.__new__(kind)
        downloader.sites = Mock()
        downloader.sites.get_site_attr.return_value = {}
        with patch('web.action.Downloader', return_value=downloader), \
                patch('app.downloader.downloader.Torrent') as transport:
            transport.return_value.get_torrent_info.return_value = (None, None, '', [], '站点暂时不可用')
            for _ in range(2):
                self.assertEqual(self.action._WebAction__download({'id': record['id'] + ':0'})['retcode'], -1)
            self.assertEqual(transport.return_value.get_torrent_info.call_count, 2)
            self.assertEqual(self.store.get(record['id'])['downloads']['0']['state'], 'not_submitted')
            def uncertain(*args, before_submit, **kwargs):
                before_submit()
                raise TimeoutError('response lost')
            with patch.object(downloader, 'download', side_effect=uncertain) as submit:
                for _ in range(2):
                    self.action._WebAction__download({'id': record['id'] + ':0'})
                submit.assert_called_once()
            self.assertEqual(self.store.get(record['id'])['downloads']['0']['state'], 'unknown')

    def test_quick_and_fallback_downloads_resolve_release_and_keep_resource(self):
        from app.media.meta.special import download_block_reason
        from tests.recognition_fixture import FakeTmdb
        fx = FakeTmdb(self)
        fx.tv(42, 'Show', genres=(16,), seasons={0: 2, 1: 1})
        fx.episodes[(42, 0)][1].update(name='Bonus', overview='Season 1 OVA01; Episode 13.5')
        fx.movie(43, 'Dune', year='2021')
        resource = dict(site='Selected site', site_order=3, enclosure='https://example.test/selected.torrent',
                        res_order=4, filter_rule='selected-rule', size=1024 ** 3, seeders=12, peers=2,
                        description='Selected release description', page_url='https://example.test/details/1',
                        upload_volume_factor=2.0, download_volume_factor=0.0)
        with patch('web.backend.search_torrents.Searcher') as searcher, \
                patch('web.backend.search_torrents.ProgressHelper'), \
                patch('web.action.Media', return_value=fx.media), \
                patch.object(fx.media, 'get_media_info', wraps=fx.media.get_media_info) as recognize, \
                patch('web.action.Downloader') as downloader, patch('web.action.Message') as messages:
            searcher.return_value.media.get_media_info.return_value = None
            downloader.return_value.download.return_value = (True, '')
            for quick in (True, False):
                for title, tmdbid, season, episodes in (
                        ('Dune.2021.1080p', 43, None, []),
                        ('Show.S01E01.1080p', 42, 1, [1]),
                        ('Show.S00E02.1080p', 42, 0, [2]),
                        ('Show S01 [OVA01] [1080p]', 42, 0, [2]),
                        ('Show.S01E13.5.1080p', 42, 0, [2])):
                    with self.subTest(quick=quick, title=title):
                        item = MetaInfo(title, use_llm=False)
                        item.set_torrent_info(**resource)
                        searcher.return_value.search_medias.return_value = [item]
                        result = self.action._WebAction__search({'search_word': 'Show', 'unident': quick})
                        self.assertEqual(result['code'], 0)
                        sid = result['search_id']
                        snapshot = self.store.get(sid)['results']['0']
                        self.assertFalse(self.store.get(sid)['ident_flag'])
                        self.assertFalse(unpack_media(snapshot).tmdb_info)
                        recognize.reset_mock()
                        downloader.return_value.download.reset_mock()
                        messages.return_value.send_download_message.reset_mock()
                        for _ in range(2):
                            response = self.action._WebAction__download(
                                {'id': sid + ':0', 'dir': '/downloads/selected', 'setting': '7'})
                            self.assertEqual(response['retcode'], 0, response)
                        recognize.assert_called_once_with(title=title, subtitle=resource['description'])
                        downloader.return_value.download.assert_called_once()
                        call = downloader.return_value.download.call_args
                        resolved = call.args[0]
                        self.assertEqual(call.kwargs['download_dir'], '/downloads/selected')
                        self.assertEqual(call.kwargs['download_setting'], '7')
                        self.assertEqual(resolved.tmdb_id, tmdbid)
                        self.assertEqual((resolved.begin_season, resolved.get_episode_list()), (season, episodes))
                        self.assertIsNone(download_block_reason(resolved))
                        for field, value in resource.items():
                            self.assertEqual(getattr(resolved, field), value, field)
                        context = Downloader.__closure__[0].cell_contents._build_download_context(resolved)
                        self.assertEqual(context['tmdb_info']['id'], tmdbid)
                        self.assertEqual(context['episodes'], episodes)
                        self.assertEqual(context['source_title'], title)
                        self.assertEqual(self.store.get(sid)['results']['0'], snapshot)
                        messages.return_value.send_download_message.assert_called_once_with(SearchType.WEB, resolved)

    def test_unconfirmed_special_remains_rejected_by_real_downloader(self):
        from tests.recognition_fixture import FakeTmdb
        fx = FakeTmdb(self)
        fx.tv(42, 'Show', genres=(16,), seasons={0: 1, 1: 1})
        item = MetaInfo('Show.S00E99.1080p', use_llm=False)
        item.enclosure = 'https://example.test/unconfirmed.torrent'
        record, _ = self.store.create('alice', 'alice', 'Show', channel='web')
        with self.store.edit(record['id']) as current:
            current.update(state='results', results={'0': pack_media(item)})
        downloader_type = Downloader.__closure__[0].cell_contents
        downloader = downloader_type.__new__(downloader_type)
        # The real download guard must reject before touching any uninitialized
        # downloader clients or fetching the selected torrent.
        with patch('web.action.Media', return_value=fx.media), \
                patch('web.action.Downloader', return_value=downloader), \
                patch.object(downloader, 'download', wraps=downloader.download) as submit, \
                patch('web.action.Message') as messages:
            response = self.action._WebAction__download({'id': record['id'] + ':0'})
        resolved = submit.call_args.args[0]
        self.assertEqual(resolved.tmdb_id, 42)
        self.assertTrue(resolved.skip_reason)
        self.assertEqual(response, {'retcode': -1, 'retmsg': resolved.skip_reason})
        messages.assert_not_called()

    def test_recognition_failure_does_not_submit_or_leave_download_submitting(self):
        with patch('web.action.Media') as media, patch('web.action.Downloader') as downloader, \
                patch('web.action.Message') as messages:
            for error in (None, RuntimeError('recognition failed')):
                with self.subTest(error=error):
                    record, _ = self.store.create('alice', 'alice', 'Show', channel='web')
                    with self.store.edit(record['id']) as current:
                        current.update(state='results', results={'0': pack_media(MetaInfo('Show', use_llm=False))})
                    media.return_value.get_media_info.return_value = None
                    media.return_value.get_media_info.side_effect = error
                    for _ in range(2):
                        response = self.action._WebAction__download({'id': record['id'] + ':0'})
                        self.assertEqual(response['retcode'], -1)
                    self.assertEqual(self.store.get(record['id'])['downloads']['0']['state'], 'not_submitted')
            downloader.assert_not_called()
            messages.assert_not_called()

    def test_unsuccessful_searches_persist_terminal_state_and_reason(self):
        blocked = MetaInfo('Show [OVA]', use_llm=False)
        with patch('web.backend.search_torrents.Searcher') as searcher, \
                patch('web.backend.search_torrents.ProgressHelper'):
            searcher.return_value.search_medias.return_value = []
            for title, media, code in (('   ', None, -1), ('Show [OVA]', blocked, -1), ('Show', None, 1)):
                with self.subTest(title=title):
                    searcher.return_value.media.get_media_info.return_value = media
                    result = self.action._WebAction__search({'search_word': title})
                    self.assertEqual(result['code'], code)
                    record = self.store.get(result['search_id'])
                    self.assertEqual(record['state'], 'failed')
                    self.assertEqual(record['message'], result['msg'])
                    self.assertEqual(self.store_type(self.directory.name).get(record['id'])['state'], 'failed')

    def test_search_exceptions_are_terminal_and_still_propagate(self):
        from flask import session
        with patch('web.backend.search_torrents.Searcher') as searcher, \
                patch('web.backend.search_torrents.ProgressHelper'):
            for boundary in (searcher.return_value.media.get_media_info, searcher.return_value.search_medias):
                with self.subTest(boundary=boundary):
                    searcher.return_value.media.get_media_info.return_value = None
                    boundary.side_effect = RuntimeError('search failed')
                    with self.assertRaisesRegex(RuntimeError, 'search failed'):
                        self.action._WebAction__search({'search_word': 'Show'})
                    record = self.store.get(session['search_id'])
                    self.assertEqual(record['state'], 'failed')
                    self.assertEqual(self.store_type(self.directory.name).get(record['id'])['state'], 'failed')
                    boundary.side_effect = None

    def test_expired_web_failures_release_capacity_for_web_and_telegram(self):
        from flask import session
        with patch('web.backend.search_torrents.Searcher') as searcher, \
                patch('web.backend.search_torrents.ProgressHelper'):
            searcher.return_value.media.get_media_info.return_value = MetaInfo('Show [OVA]', use_llm=False)
            rejected = self.action._WebAction__search({'search_word': 'Show [OVA]'})['search_id']
            searcher.return_value.media.get_media_info.side_effect = RuntimeError('search failed')
            with self.assertRaises(RuntimeError):
                self.action._WebAction__search({'search_word': 'Show'})
            failed = session['search_id']
        for _ in range(98):
            self.store.create('other', 'other', 'active search')
        with self.assertRaises(TaskQueueFull):
            self.store.create('alice', 'alice', 'before expiry', channel='web')
        with patch('app.helper.search_sessions.time.time', return_value=time.time() + self.store.ttl + 1):
            for channel in ('web', 'telegram'):
                self.store.create('alice', 'alice', 'after expiry', channel=channel)
        self.assertIsNone(self.store.get(rejected))
        self.assertIsNone(self.store.get(failed))



class TelegramTransportTest(TestCase):
    def test_upgrade_webhook_and_polling_subscribe_to_callbacks(self):
        import json
        from urllib.parse import parse_qs, urlparse
        import app.message.client.telegram as transport
        bot = transport.Telegram.__new__(transport.Telegram)
        bot._telegram_token, bot._webhook_url, bot._enabled = 'offline', 'https://example.test/telegram', True
        old = Mock()
        old.json.return_value = {'ok': True, 'result': {'url': bot._webhook_url, 'allowed_updates': ['message']}}
        success = Mock()
        success.json.return_value = {'ok': True, 'result': []}
        with patch.object(transport, 'WEBHOOK_STATUS', False), patch.object(transport, 'RequestUtils') as request:
            request.return_value.get_res.side_effect = [old, success]
            bot._Telegram__set_bot_webhook()
            url = request.return_value.get_res.call_args.args[0]
            self.assertIn('/setWebhook?', url)
            self.assertEqual(json.loads(parse_qs(urlparse(url).query)['allowed_updates'][0]),
                             ['message', 'callback_query'])
            event = threading.Event()
            def poll(url):
                self.assertEqual(json.loads(parse_qs(urlparse(url).query)['allowed_updates'][0]),
                                 ['message', 'callback_query'])
                event.set()
                return success
            request.return_value.get_res.side_effect = poll
            bot._Telegram__start_telegram_message_proxy(event)

    def test_message_edit_is_plain_text_and_retains_returned_message_id(self):
        from app.message.client.telegram import Telegram
        client = Telegram.__new__(Telegram)
        client._telegram_token = 'offline-test'
        reply = Mock()
        reply.json.return_value = {'ok': True, 'result': {'message_id': 12}}
        with patch('app.message.client.telegram.requests.post', return_value=reply) as transport:
            result = client.search_message(-10, '<a>_Dune_', [[{'text': '下载', 'callback_data': 'nts:test'}]], 12)
        self.assertEqual(result, 12)
        self.assertTrue(transport.call_args.args[0].endswith('/editMessageText'))
        payload = transport.call_args.kwargs['json']
        self.assertNotIn('parse_mode', payload)
        self.assertEqual(payload['text'], '<a>_Dune_')
        self.assertEqual(payload['chat_id'], -10)

    def test_webhook_routes_authorized_callbacks_and_rejects_other_users(self):
        import web.main as main
        client = Mock()
        client.get_users.return_value = ['1']
        client.get_admin.return_value = ['1']
        with patch.object(main, 'Message') as messages, patch.object(main, 'SecurityHelper') as security, \
                patch('web.backend.telegram_search.TelegramSearch') as service:
            messages.return_value.get_interactive_client.return_value = {'client': client}
            security.return_value.check_telegram_ip.return_value = True
            for user in (1, 2):
                update = {'callback_query': {'id': str(user), 'from': {'id': user},
                    'message': {'chat': {'id': -10}}, 'data': 'nts:test'}}
                with main.App.test_request_context('/telegram', method='POST', json=update):
                    main.telegram()
            service.return_value.callback.assert_called_once()
            self.assertEqual(service.return_value.callback.call_args.args[0]['from']['id'], 1)
            client.answer_search_callback.assert_called_once()

    def test_numeric_title_leaves_legacy_subscription_mode(self):
        import web.main as main
        from web.backend.search_torrents import SEARCH_MEDIA_TYPE
        client = Mock()
        client.get_users.return_value = ['1']
        update = {'update_id': 1917, 'message': {'text': '1917',
                  'from': {'id': 1}, 'chat': {'id': 1}}}
        with patch.object(main, 'Message') as messages, patch.object(main, 'SecurityHelper') as security, \
                patch.object(main, 'WebAction') as legacy, \
                patch('web.backend.telegram_search.TelegramSearch') as service, \
                patch.dict(SEARCH_MEDIA_TYPE, {1: 'SUBSCRIBE'}), \
                main.App.test_request_context('/telegram', method='POST', json=update):
            messages.return_value.get_interactive_client.return_value = {'client': client}
            security.return_value.check_telegram_ip.return_value = True
            main.telegram()
            legacy.assert_not_called()
            service.return_value.receive.assert_called_once_with('1917', 1, 1, None, 1917, None)
            self.assertEqual(SEARCH_MEDIA_TYPE[1], 'SESSION_SEARCH')
