"""Run with python3 -m tests.run_recognition tests.test_web_sources (temporary database)."""
import json
import os
import socket
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from flask_login import UserMixin
from requests import Response

from app.indexer import Indexer
from app.indexer.client._web_source import SourceError, WebSource, source_home
from app.sites import Sites
from app.utils.types import MediaType
from config import Config


def html(body, status=200):
    response = Response()
    response.status_code = status
    response.headers['Content-Type'] = 'text/html'
    response._content = body.encode()
    return response


BT_SEARCH = '''
<div class="module-item"><div class="module-item-caption">1984</div>
<a class="module-item-title" href="/detail/old">沙丘</a></div>
<div class="module-item"><div class="module-item-caption">2021</div>
<a class="module-item-title" href="/detail/new">沙丘</a></div>'''
BT_DETAIL = '''
<div class="module-row-info"><a class="module-row-text" href="/tdown/42">
<h4>沙丘.Dune.2021.2160p.WEB-DL.H265<span>[17.22GB]</span></h4></a></div>'''
MINI_SEARCH = '''
<a class="title-card" href="/tv/1"><h3 class="card-name">沙丘</h3>2021</a>
<a class="title-card" href="/movie/42"><h3 class="card-name">沙丘</h3>2021</a>'''
MINI_DETAIL = '''
<li class="row-wrap"><a class="name" href="/torrent/42">Dune.2021.1080p.BluRay.x265</a>
<span class="cell-size">10 GB</span><span class="cell-seeds">做种 6</span></li>'''


class WebSourceTest(TestCase):
    def setUp(self):
        self.addresses = patch('app.indexer.client._web_source.resolve_addresses',
                               return_value=[(2, 1, 6, '', ('1.1.1.1', 443))])
        self.dns = self.addresses.start()
        self.addCleanup(self.addresses.stop)
        transport = patch('app.indexer.client._web_source.bounded_request')
        self.http = transport.start()
        self.addCleanup(transport.stop)

    def test_worker_preserves_hostname_and_restores_resolver_on_failure(self):
        from app.utils.isolated_worker import _http_response
        from requests import Timeout

        def fail_request(method, url, **options):
            self.assertEqual(method, 'POST')
            self.assertEqual(url, 'https://search.example.org/find')
            self.assertEqual(options['data'], {'q': '沙丘'})
            self.assertTrue(options['verify'])
            socket.getaddrinfo('search.example.org', 443)
            raise Timeout()

        with patch('socket.getaddrinfo', return_value=[]) as resolver, patch('requests.Session') as client:
            session = client.return_value.__enter__.return_value
            session.request.side_effect = fail_request
            with self.assertRaises(Timeout), _http_response({
                    'url': 'https://search.example.org/find', 'method': 'POST',
                    'data': {'q': '沙丘'}, 'resolved_ips': ['1.1.1.1']}):
                self.fail('unexpected response')
            resolver.assert_called_once_with('1.1.1.1', 443)
            self.assertIs(socket.getaddrinfo, resolver)
            self.assertFalse(session.trust_env)

    def test_search_cards_are_scoped_by_year_and_media_type(self):
        for host, search, detail, path, size, seeds in (
                ('btbtla.com', BT_SEARCH, BT_DETAIL, '/detail/new', 18489834209, 0),
                ('www.miniyingshi.com', MINI_SEARCH, MINI_DETAIL, '/movie/42', 10737418240, 6)):
            with self.subTest(host=host):
                self.http.side_effect = [html(search), html(detail)]
                source = WebSource(host)
                result = source.search('沙丘', {'year': '2021', 'type': MediaType.MOVIE})
                self.assertEqual(len(result), 1)
                self.assertEqual((result[0]['size'], result[0]['seeders']), (size, seeds))
                self.assertIsNone(result[0]['enclosure'])
                self.assertEqual(self.http.call_args.args[0], source.home.rstrip('/') + path)
                self.assertFalse(self.http.call_args.kwargs.get('cookies'))

    def test_generic_get_form_and_same_origin_details(self):
        self.http.side_effect = [
            html('<form action="https://elsewhere.test/"><input name=q></form>'
                 '<form action="/find"><input type=hidden name=cat value=tv><input name=q></form>'),
            html('<article><a href="//elsewhere.test/show">A &amp; B</a></article>'
                 '<article><a href="/show">A &amp; B</a></article>'),
            html('<table><tr><td><a href="/entry">A.B.S02E03.1080p.WEB-DL</a></td><td>2 GiB</td></tr></table>')]
        result = WebSource('example.org').search('A & B', {})
        self.assertEqual(result[0]['page_url'], 'https://example.org/entry')
        self.assertEqual([call.args[0] for call in self.http.call_args_list], [
            'https://example.org/', 'https://example.org/find?cat=tv&q=A+%26+B', 'https://example.org/show'])

    def test_tv_title_punctuation_and_later_season_year(self):
        self.http.side_effect = [
            html('<a class="title-card" href="/tv/first"><h3>沙丘：预言 第 1 季</h3>2024</a>'
                 '<a class="title-card" href="/tv/second"><h3>沙丘：预言 第 2 季</h3>2026</a>'),
            html('<li class="row-wrap"><a class="name" href="/entry">沙丘：预言.S02E01.1080p</a>2 GB</li>')]
        result = WebSource('miniyingshi.com').search('沙丘 预言', {
            'type': MediaType.TV, 'year': '2024', 'season': [2]})
        self.assertEqual(self.http.call_args.args[0], 'https://www.miniyingshi.com/tv/second')
        self.assertIn('S02E01', result[0]['title'])

    def test_recommendations_do_not_hide_matching_cards_or_direct_hits(self):
        self.http.side_effect = [
            html('<table><tr><td><a href="/ad">Other.2021.1080p</a></td><td>1 GB</td></tr>'
                 '<tr><td><a href="/hit">沙丘.2021.720p</a></td><td>2 GB</td></tr></table>' + BT_SEARCH),
            html(BT_DETAIL)]
        result = WebSource('btbtla.com').search('沙丘', {'year': '2021'})
        self.assertEqual(len(result), 2)
        self.assertTrue(all('沙丘' in row['title'] for row in result))
        self.assertTrue(any('2160p' in row['title'] for row in result))

    def test_direct_rows_match_release_title_and_keep_bilingual_versions(self):
        direct = ''.join(f'<tr><td><a href="/r/{i}">{title}.2021.1080p.WEB-DL</a></td><td>2 GB</td></tr>'
                         for i, title in enumerate(['沙丘行星', '沙丘2', '沙丘[国英双语].Dune', '沙丘虫暴']))
        self.http.side_effect = [html(f'<table>{direct}</table>' + BT_SEARCH), html(BT_DETAIL)]
        rows = WebSource('btbtla.com').search('沙丘', {'year': '2021'})
        self.assertEqual([row['title'] for row in rows],
                         ['沙丘[国英双语].Dune.2021.1080p.WEB-DL', '沙丘.Dune.2021.2160p.WEB-DL.H265'])

    def test_exact_title_excludes_similarly_named_movies_from_same_year(self):
        self.http.side_effect = [
            html(BT_SEARCH + '<a class="module-item-title" href="/other">沙丘行星</a>'),
            html(BT_DETAIL)]
        self.assertEqual(len(WebSource('btbtla.com').search('沙丘', {'year': '2021'})), 1)
        self.assertEqual(self.http.call_count, 2)

    def test_numeric_title_and_year(self):
        self.http.side_effect = [
            html('<a class="title-card" href="/wrong"><h3>1917</h3>2017</a>'
                 '<a class="title-card" href="/right"><h3>1917</h3>2019</a>'),
            html(MINI_DETAIL.replace('Dune.2021', '1917.2019'))]
        rows = WebSource('miniyingshi.com').search('1917', {'year': '2019'})
        self.assertIn('1917.2019', rows[0]['title'])
        self.assertEqual(self.http.call_args.args[0], 'https://www.miniyingshi.com/right')

    def test_failed_detail_keeps_hits_in_either_order(self):
        for good in (0, 1):
            with self.subTest(good=good):
                pages = [html('blocked', 403)]
                pages.insert(good, html(BT_DETAIL))
                self.http.side_effect = [html(BT_SEARCH), *pages]
                source = WebSource('btbtla.com')
                self.assertEqual(len(source.search('沙丘', {})), 1)
                self.assertIn('403', source.warnings[0])

    def test_post_form_and_bounded_same_origin_pagination(self):
        self.http.side_effect = [
            html('<form method="post" action="/submit"><input name="q"></form>'
                 '<form action="/find" method="post"><input placeholder="搜索影视" name="title"></form>'),
            html('<nav><a rel="next" href="/p2">下一页</a></nav>'),
            html('<main>' + BT_DETAIL + '<a rel="next" href="/p3">下一页</a></main>'),
            html(BT_DETAIL + '<a rel="next" href="/p4">下一页</a>')]
        source = WebSource('post.example.org')
        self.assertEqual(len(source.search('沙丘', {})), 1)
        self.assertEqual([call.args[0] for call in self.http.call_args_list],
                         [source.home + path for path in ('', 'find', 'p2', 'p3')])
        self.assertEqual(self.http.call_args_list[1].kwargs['method'], 'POST')
        self.assertEqual(self.http.call_args_list[1].kwargs['data'], {'title': '沙丘'})
        self.assertEqual(self.http.call_args.kwargs['resolved_ips'], ['1.1.1.1'])
        self.assertFalse(source.rule_path.exists())

    def test_state_free_get_form_is_rediscovered_after_site_change(self):
        home = 'https://cache.example.org/'
        self.http.side_effect = [
            html('<form action="/old"><input name="q"></form>'), html(BT_DETAIL),
            html('', 404), html('<form action="/new"><input name="keywords"></form>'), html(BT_DETAIL),
            html(BT_DETAIL)]
        for _ in range(3):
            self.assertEqual(len(WebSource(home).search('沙丘', {})), 1)
        self.assertEqual([call.args[0].split('?')[0] for call in self.http.call_args_list],
                         [home + path for path in ('', 'old', 'old', '', 'new', 'new')])
        self.assertNotIn('沙丘', WebSource(home).rule_path.read_text())

    def test_structured_search_without_rendering_scripts(self):
        self.http.side_effect = [
            html('<script type="application/ld+json">{"@type":"WebSite", "potentialAction":'
                 '{"@type":"SearchAction","target":"/lookup?text={search_term_string}"}}</script>'),
            html('<script type="application/ld+json">{"@type":"ItemList","itemListElement":'
                 '[{"item":{"name":"沙丘","url":"/work","datePublished":"2021-10-22"}}]}</script>'),
            html(BT_DETAIL)]
        result = WebSource('ld.example.org').search('沙丘', {'year': '2021'})
        self.assertEqual(result[0]['page_url'], 'https://ld.example.org/work')
        self.assertEqual(self.http.call_args_list[1].args[0], 'https://ld.example.org/lookup?text=%E6%B2%99%E4%B8%98')

    def test_rejects_bad_addresses_and_distinguishes_access_errors(self):
        for address in ('', 'file:///tmp/file', 'http://user@site.test', 'https://site.test:8080', '127.0.0.1'):
            with self.assertRaises(SourceError):
                source_home(address)
        self.dns.return_value = [(2, 1, 6, '', ('192.168.1.2', 443))]
        with self.assertRaisesRegex(SourceError, '公网'):
            WebSource('example.org').search('沙丘', {})
        self.http.assert_not_called()
        self.dns.return_value = [(2, 1, 6, '', ('1.1.1.1', 443))]
        self.http.return_value = html('blocked', 403)
        with self.assertRaisesRegex(SourceError, '403'):
            WebSource('sidhub.cc').search('沙丘', {})


@skipUnless(os.environ.get('NASTOOL_OFFLINE_TESTS') == '1', 'requires isolated runner database')
class SiteSearchFlowTest(TestCase):
    def setUp(self):
        import web.main as main
        self.client = main.App.test_client()
        user = UserMixin()
        user.id, user.username, user.pris = '1', 'alice', '站点管理,资源搜索,下载管理'
        with self.client.session_transaction() as session:
            session['_user_id'] = user.id
        self.addCleanup(Indexer().init_config)
        for boundary in (patch.object(main.LoginManager, '_user_callback', return_value=user),
                         patch('web.action.BrushTask'), patch('web.action.MediaServer'),
                         patch('app.indexer.client.builtin.ChromeHelper'),
                         patch.dict(Config().get_config(), pt={'search_indexer': 'builtin',
                                                              'indexer_sites': ['existing']})):
            boundary.start()
            self.addCleanup(boundary.stop)
        Indexer().init_config()

    def action(self, command, **data):
        response = self.client.post('/do', data={'cmd': command, 'data': json.dumps(data)})
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def add(self, domain):
        result = self.action('update_site', site_signurl=domain, site_pri='1',
                             site_include='', site_note={'web_search': True})
        self.assertTrue(result['code'] is True or result['code'] == 0, result)
        site = Sites().get_sites(siteurl='https://' + domain)
        self.addCleanup(self.action, 'del_site', id=site['id'])
        return site

    def test_site_names_are_unambiguous_before_a_public_indexer_is_enabled(self):
        for name in ('Nyaa', ' nYaA ', '全部站点'):
            with self.subTest(name=name):
                result = self.action('update_site', site_name=name, site_signurl='other.example.org',
                                     site_pri='1', site_include='', site_note={'web_search': True})
                self.assertEqual(result['code'], 400)
        self.assertFalse(Sites().get_sites(siteurl='https://other.example.org'))

    def test_search_preserves_checkin_path_and_does_not_send_login_fields(self):
        url = 'https://signin.example.org/member/checkin.php?mode=daily'
        params = dict(site_name='旧站', site_signurl=url, site_cookie='fixture=1', site_include='Q',
                      site_pri='1', site_note={})
        self.assertIs(self.action('update_site', **params)['code'], True)
        site = Sites().get_sites(siteurl=url)
        self.addCleanup(self.action, 'del_site', id=site['id'])
        saved = self.action('get_site', id=site['id'])['site']
        self.assertFalse(saved['legacy_search'])
        params.update(site_id=site['id'], site_pri='2', site_note={'web_search': True})
        self.assertIs(self.action('update_site', **params)['code'], True)
        site = Sites().get_sites(siteid=site['id'])
        self.assertTrue(site['signin_enable'])
        self.assertEqual(site['signurl'], url)
        self.assertEqual(site['search_url'], 'https://signin.example.org/')
        index, = Indexer().get_indexers(web=True)
        self.assertEqual(index.domain, site['search_url'])
        self.assertIsNone(index.cookie)

    def test_disabled_telegram_source_does_not_start_an_unrestricted_search(self):
        from app.helper.search_sessions import SearchSessions
        from web.backend.telegram_search import TelegramSearch
        site = self.add('www.btbtla.com')
        self.action('update_site', site_id=site['id'], site_name='网页站', site_signurl=site['signurl'],
                    site_pri='1', site_include='', site_note={'web_search': False})
        store = SearchSessions()
        bot = TelegramSearch.__closure__[0].cell_contents(store, Mock())
        bot.client = Mock()
        bot.client.return_value.search_message.return_value = 42
        with patch.dict(Config().get_config()['pt'], indexer_sites=['nyaa'], search_auto=True), \
                patch('web.backend.telegram_search.WebUtils.search_media_infos') as lookup, \
                patch.object(Indexer().get_client(), 'search') as search, \
                patch('web.backend.telegram_search.Downloader') as downloader:
            for target in ('网页站', 'btbtla.com', 'www.btbtla.com', 'removed.example.org'):
                with self.subTest(target=target):
                    sid = store.create('tg-1', 'tg-1', '沙丘 2021 ' + target)[0]['id']
                    bot.identify(sid, 0)
                    record = store.get(sid)
                    self.assertEqual(record['state'], 'failed')
                    self.assertIn(target, record['message'])
            lookup.assert_not_called()
            search.assert_not_called()
            downloader.assert_not_called()
            bot.helper.start_thread.assert_not_called()

    def test_advanced_search_binds_the_selected_source_across_rename_and_disable(self):
        site = self.add('www.btbtla.com')
        self.add('miniyingshi.com')
        options = self.action('get_indexers', web=True)['indexers']
        source_id = next(i['source_id'] for i in options if i['name'] == site['name'])
        params = dict(site_id=site['id'], site_name='改名后', site_signurl=site['signurl'],
                      site_pri='1', site_include='')
        query = dict(search_word='沙丘 2021', unident=True,
                     filters={'site': [site['name']], 'source_id': source_id})
        self.action('update_site', **params, site_note={'web_search': True})
        with patch('app.indexer.client._web_source.resolve_addresses',
                   return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                patch('app.indexer.client._web_source.bounded_request',
                      side_effect=[html(BT_SEARCH), html(BT_DETAIL)]) as http:
            self.assertEqual(self.action('search', **query)['code'], 0)
            self.assertEqual(http.call_args.args[0], 'https://www.btbtla.com/detail/new')
            self.action('update_site', **params, site_note={'web_search': False})
            result = self.action('search', **query)
            self.assertEqual(result['code'], 1)
            self.assertIn('停用', result['msg'])
            self.assertEqual(http.call_count, 2)

    def test_existing_name_collision_keeps_web_filters_and_queries_independent(self):
        from app.helper import DbHelper
        from tests.test_search_sessions import torrent

        # 模拟升级前已写入的重名记录，绕开新版保存校验。
        self.assertTrue(DbHelper().insert_config_site(
            name='Nyaa', site_pri='1', rssurl='', signurl='https://existing.example.org/',
            cookie='', note=json.dumps({'web_search': True, 'search_mode': 'web'}), rss_uses=''))
        Sites().init_config()
        old = Sites().get_sites(siteurl='https://existing.example.org')
        self.addCleanup(self.action, 'del_site', id=old['id'])

        def provider(order, site, *args, **kwargs):
            item = torrent(site=site.name, url=None)
            item.set_torrent_info(page_url=site.domain, upload_volume_factor=1.0, download_volume_factor=1.0)
            return [item]

        with patch.dict(Config().get_config()['pt'], indexer_sites=['nyaa']), \
                patch.object(Indexer().get_client(), 'search', side_effect=provider) as lookup:
            self.assertEqual(len(Indexer().get_indexer_hash_dict()), 2)
            query = dict(search_word='沙丘', unident=True)
            blocked = self.action('search', **query, filters={'site': ['Nyaa']})
            self.assertEqual(blocked['code'], 1)
            lookup.assert_not_called()
            options = self.action('get_indexers', web=True)['indexers']
            chosen = next(i for i in options if i['id'] == 'nyaa')
            self.assertEqual(self.action('search', **query, filters={'source_id': chosen['source_id']})['code'], 0)
            self.assertEqual([call.args[1].id for call in lookup.call_args_list], ['nyaa'])
            self.assertEqual(self.action('search', **query)['code'], 0)
            page = BeautifulSoup(self.client.get('/search').get_data(as_text=True), 'html.parser')
            labels = {row['data-site'] for row in page.select('.search_results_torrent')}
            self.assertEqual(len(labels), 2)
            self.assertEqual(labels, {el['value'] for el in page.select('input[name=filter_site]')})

    def test_add_search_show_partial_failure_and_disable(self):
        bt = self.add('www.btbtla.com')
        self.assertEqual(bt['name'], 'btbtla.com')
        self.assertFalse(bt['rss_enable'] or bt['brush_enable'] or bt['signin_enable'])
        self.assertEqual(self.action('update_site', site_signurl='btbtla.com', site_note={'web_search': True})['code'], 400)
        self.add('sidhub.cc')
        self.assertEqual(Indexer().get_indexers(), [])
        self.assertEqual(len(Indexer().get_indexer_hash_dict()), 2)
        self.assertEqual(self.action('get_indexers')['indexers'], [])
        self.assertCountEqual([item['name'] for item in self.action('get_indexers', web=True)['indexers']],
                              ['btbtla.com', 'sidhub.cc'])

        def fetch(url, **kwargs):
            if url.startswith('https://sidhub.cc/'):
                return html('blocked', 403)
            if '/search/' in url:
                return html(BT_SEARCH)
            return html(BT_DETAIL)
        with patch('app.indexer.client._web_source.resolve_addresses',
                   return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                patch('app.indexer.client._web_source.bounded_request', side_effect=fetch):
            result = self.action('search', search_word='沙丘 2021', unident=True)
        self.assertEqual(result['code'], 0, result)
        page = BeautifulSoup(self.client.get('/search').get_data(as_text=True), 'html.parser')
        self.assertIn('sidhub.cc：站点返回 HTTP 403', page.get_text())
        card = page.select_one('#media_cards .search_results_torrent')
        self.assertEqual(card['data-site'], 'btbtla.com')
        self.assertIn('2160p', card.get_text())
        self.assertIn('查看详情', card.get_text())
        self.assertNotIn('show_download_modal', str(card))
        self.assertEqual(self.action('download', id=result['search_id'] + ':0')['retcode'], -1)
        self.action('update_site', site_id=bt['id'], site_name=bt['name'], site_signurl=bt['signurl'],
                    site_pri='1', site_include='', site_note={'web_search': False})
        self.assertEqual([x['name'] for x in Indexer().get_indexer_hash_dict().values()], ['sidhub.cc'])

    def test_single_source_filter_and_legacy_settings(self):
        self.add('www.miniyingshi.com')
        self.add('www.btbtla.com')
        with patch('app.indexer.client._web_source.resolve_addresses',
                   return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                patch('app.indexer.client._web_source.bounded_request',
                      side_effect=[html(MINI_SEARCH), html('暂无资源'), html(MINI_DETAIL)]) as http:
            result = self.action('search', search_word='沙丘 2021', unident=True,
                                 filters={'site': ['miniyingshi.com']})
        self.assertEqual(result['code'], 0)
        # 快速搜索没有类型约束，同站同年的电影和剧集都应核验。
        self.assertEqual([call.args[0] for call in http.call_args_list[1:]],
                         ['https://www.miniyingshi.com/tv/1', 'https://www.miniyingshi.com/movie/42'])
        self.assertTrue(all(call.args[0].startswith('https://www.miniyingshi.com/') for call in http.call_args_list))
        self.assertEqual(self.action('get_indexers')['indexers'], [])
        self.assertTrue(self.action('update_site', site_name='旧站', site_signurl='https://legacy.test/',
                                    site_cookie='legacy=1', site_include='QT', site_note={}, site_pri='2')['code'])
        legacy = Sites().get_sites(siteurl='https://legacy.test/')
        self.addCleanup(self.action, 'del_site', id=legacy['id'])
        self.assertEqual(legacy['uses'], ['Q', 'T'])
        self.assertIsNone(legacy['web_search'])
        self.assertEqual(len(self.action('get_indexers', web=True)['indexers']), 2)

    def test_normal_search_uses_movie_year_without_user_typing_it(self):
        from tests.recognition_fixture import FakeTmdb
        catalog = FakeTmdb(self)
        self.add('www.btbtla.com')
        catalog.movie(438631, '沙丘', original='Dune', year='2021')
        with patch('app.media.meta._base.Fanart') as artwork, \
                patch('app.searcher.Media', return_value=catalog.media), \
                patch.object(Indexer().get_client(), 'media', catalog.media), \
                patch('app.indexer.client._web_source.resolve_addresses',
                      return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                patch('app.indexer.client._web_source.bounded_request',
                      side_effect=[html(BT_SEARCH), html(BT_DETAIL)]) as http:
            artwork.return_value.get_backdrop.return_value = ''
            artwork.return_value.get_poster.return_value = ''
            result = self.action('search', search_word='沙丘')
            self.assertEqual(http.call_args.args[0], 'https://www.btbtla.com/detail/new')
            self.assertEqual(result['code'], 0, result)
            page = BeautifulSoup(self.client.get('/search').get_data(as_text=True), 'html.parser')
            self.assertIn('沙丘 (2021)', page.select_one('#media_cards').get_text())

    def test_telegram_search_uses_configured_sites_and_keeps_web_results_read_only(self):
        from app.helper.search_sessions import SearchSessions
        from tests.recognition_fixture import FakeTmdb
        from web.backend.telegram_search import TelegramSearch
        from web.backend.telegram_search_view import render_search_message

        catalog = FakeTmdb(self)
        catalog.movie(438631, '沙丘', original='Dune', year='2021')
        bt = self.add('www.btbtla.com')
        self.add('www.miniyingshi.com')
        store = SearchSessions()
        service = TelegramSearch.__closure__[0].cell_contents(store, Mock())
        client = Mock()
        client.search_message.return_value = 101
        service.client = lambda: client
        sid = store.create('tg-owner', 'tg-chat', '沙丘 2021 btbtla.com')[0]['id']
        with patch('app.media.meta._base.Fanart') as artwork, \
                patch('app.searcher.Media', return_value=catalog.media), \
                patch.object(Indexer().get_client(), 'media', catalog.media), \
                patch('web.backend.telegram_search.WebUtils.search_media_infos') as lookup, \
                patch('web.backend.telegram_search.Downloader') as downloader, \
                patch('web.backend.telegram_search.Subscribe') as subscriptions, \
                patch('app.indexer.client._web_source.resolve_addresses',
                      return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                patch('app.indexer.client._web_source.bounded_request',
                      side_effect=[html(BT_SEARCH), html(BT_DETAIL)]) as http, \
                patch.dict(Config().get_config('pt'), search_auto=True, search_no_result_rss=True):
            artwork.return_value.get_backdrop.return_value = ''
            artwork.return_value.get_poster.return_value = ''
            downloader.return_value.check_exists_medias.return_value = (False, {}, [])
            lookup.return_value = [catalog.media.get_media_info('沙丘 2021')]
            service.identify(sid, 0)
            lookup.assert_called_once_with('沙丘 2021', page=1)
            self.assertEqual(store.get(sid)['preferences']['sites'], ['btbtla.com'])
            worker, args = service.helper.start_thread.call_args.args
            worker(*args)
            result = store.get(sid)
            self.assertEqual(result['state'], 'results', result['message'])
            self.assertEqual(len(result['results']), 1)
            self.assertEqual(http.call_count, 2)
            self.assertEqual(http.call_args.args[0], 'https://www.btbtla.com/detail/new')
            text, buttons = render_search_message(result)
            self.assertIn('btbtla.com', text)
            self.assertIn('仅查看详情', str(buttons))
            downloader.return_value.get_download_list.assert_not_called()
            downloader.return_value.batch_download.assert_not_called()
            subscriptions.assert_not_called()
            service.action(sid, 1, 'sites', None, 'tg-owner', 'tg-chat')
            self.assertCountEqual(store.get(sid)['site_options'], ['全部站点', 'btbtla.com', 'miniyingshi.com'])
            self.action('update_site', site_id=bt['id'], site_name=bt['name'], site_signurl=bt['signurl'],
                        site_pri='1', site_include='', site_note={'web_search': False})
            service.action(sid, 1, 'sites', None, 'tg-owner', 'tg-chat')
            self.assertEqual(store.get(sid)['site_options'], ['全部站点', 'miniyingshi.com'])
            self.assertEqual(Indexer().get_indexer_names(), [])

    def test_cookie_sync_preserves_web_mode_and_does_not_forward_credentials(self):
        from app.helper import DbHelper
        site = self.add('www.btbtla.com')
        DbHelper().update_site_cookie_ua(tid=site['id'], cookie='fixture=1')
        Sites().init_config()
        self.assertEqual(Sites().get_sites(siteid=site['id'])['search_mode'], 'web')
        self.assertEqual(self.action('get_indexers', web=True)['indexers'][0]['name'], 'btbtla.com')
        self.assertEqual(self.action('get_indexers')['indexers'], [])
        with patch('app.indexer.client._web_source.resolve_addresses',
                   return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                patch('app.indexer.client._web_source.bounded_request',
                      side_effect=[html('首页'), html(BT_SEARCH), html(BT_DETAIL), html('', 403)]) as http:
            report = self.action('test_site', id=site['id'], keyword='沙丘')
        self.assertEqual(report['count'], 1)
        self.assertIn('403', report['msg'])
        for call in http.call_args_list:
            self.assertNotIn('fixture=1', str(call))
        with self.client.session_transaction() as session:
            self.assertNotIn('search_id', session)

    def test_explicit_builtin_public_site_is_selected_once(self):
        site = self.add('www.nyaa.si')
        self.assertEqual(site['search_mode'], 'builtin')
        for selection in (['existing'], []):
            with patch.dict(Config().get_config()['pt'], indexer_sites=selection):
                entries = [i for i in Indexer().get_indexers(web=True) if 'nyaa.si' in i.domain]
                self.assertEqual([i.id for i in entries], ['nyaa'])
                self.assertNotEqual(entries[0].parser, 'WebSource')
                self.assertEqual(entries[0].name, site['name'])
        self.action('update_site', site_id=site['id'], site_name=site['name'], site_signurl=site['signurl'],
                    site_pri='1', site_include='', site_note={'web_search': False})
        with patch.dict(Config().get_config()['pt'], indexer_sites=['nyaa']):
            self.assertEqual(Indexer().get_indexers(web=True), [])
            self.assertEqual([i.id for i in Indexer().get_indexers()], ['nyaa'])

    def test_4k_filter_runs_after_all_candidate_details(self):
        self.add('www.btbtla.com')
        with patch('app.indexer.client._web_source.resolve_addresses',
                   return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                patch('app.indexer.client._web_source.bounded_request', side_effect=[
                    html(BT_SEARCH.replace('1984', '2021')), html(BT_DETAIL.replace('2160p', '720p')),
                    html(BT_DETAIL)]) as http:
            result = self.action('search', search_word='沙丘 2021', unident=True, filters={'pix': '4k'})
        self.assertEqual(result['code'], 0)
        self.assertEqual(http.call_count, 3)
        page = BeautifulSoup(self.client.get('/search').get_data(as_text=True), 'html.parser')
        card = page.select_one('#media_cards')
        self.assertIn('2160p', card.get_text())
        self.assertNotIn('720p', card.get_text())

    def test_probe_identifies_each_stage_and_no_hits(self):
        site = self.add('www.miniyingshi.com')
        for pages, stage in (([html('', 403)], '连接'),
                             ([html('home'), html('', 403)], '搜索'),
                             ([html('home'), html(MINI_SEARCH), html('', 403), html('', 403)], '解析'),
                             ([html('home'), html('暂无结果')], None)):
            with self.subTest(stage=stage), patch('app.indexer.client._web_source.resolve_addresses',
                    return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                    patch('app.indexer.client._web_source.bounded_request', side_effect=pages):
                report = self.action('test_site', id=site['id'], keyword='沙丘')
                self.assertEqual(report.get('stage'), stage)
                if not stage:
                    self.assertEqual(report['count'], 0)
