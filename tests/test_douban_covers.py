"""Run with python3 -m tests.run_stability tests.test_douban_covers."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.media.douban import DouBan
from app.media.doubanapi import DoubanWeb
from app.utils import RequestUtils
from app.utils.types import MediaType


class DoubanCoverTests(unittest.TestCase):
    def test_discovery_preserves_provider_urls(self):
        source = DouBan()
        url = "https://img9.doubanio.com/view/photo/s_ratio_poster/public/p42.jpg?sig=a%2Fb&v=2"
        for kind, method, fields in (
                (MediaType.MOVIE, 'movie_recommend', {'cover': {'url': url}}),
                (MediaType.MOVIE, 'movie_recommend', {'cover_url': url}),
                (MediaType.TV, 'tv_recommend', {'pic': {'normal': url}}),
                (MediaType.TV, 'tv_recommend', {'cover': url})):
            with self.subTest(fields=fields), patch.object(source.doubanapi, method, return_value={
                    'items': [dict(id='42', type='movie' if kind == MediaType.MOVIE else 'tv', **fields)]}):
                card, = source.get_douban_disover(kind, 'T', '')
                self.assertEqual(card['id'], 'DB:42')
                self.assertEqual(card['image'], url)

    def test_share_page_keeps_signed_url_even_in_redirect_body(self):
        url = 'https://qnmob3-sign.doubanio.com/view/photo/large/public/p42.jpg?sig=a%2Fb&size=300'
        body = ('<meta property="og:image" content="%s">' % url.replace('&', '&amp;')).encode()
        for status in (200, 302):
            reply = SimpleNamespace(status_code=status, content=body)
            with self.subTest(status=status), patch.object(RequestUtils, 'get_res', return_value=reply) as fetch:
                self.assertEqual(DoubanWeb().subject_preview(42), url)
                fetch.assert_called_once_with('https://m.douban.com/movie/subject/42/', allow_redirects=False)

    def test_missing_failed_or_unrelated_preview(self):
        for reply in (None, SimpleNamespace(status_code=418, content=b''),
                      SimpleNamespace(status_code=302, content=b'<html></html>'),
                      SimpleNamespace(status_code=200, content=b'<meta property="og:image" '
                                      b'content="https://img3.doubanio.com.example.org/view/photo/p42.jpg">')):
            with self.subTest(reply=reply), patch.object(RequestUtils, 'get_res', return_value=reply):
                self.assertIsNone(DoubanWeb().subject_preview(42))

    def test_cover_and_preview_serve_images_with_the_douban_referrer(self):
        from web.main import App

        url = 'https://qnmob3-sign.doubanio.com/view/photo/large/public/p42.jpg?sig=a%2Fb&v=1'
        generated = 'https://img9.doubanio.com/dae/screenshot/image/v2/html/example/profile/subjects_cover'
        jpeg = (Path(__file__).resolve().parents[1] / 'web/static/img/indexer.jpg').read_bytes()
        picture = SimpleNamespace(status_code=200, content=jpeg, headers={'Content-Type': 'image/jpeg'})
        client = App.test_client()
        with patch.object(DoubanWeb(), 'subject_preview', return_value=url) as resolve, \
                patch('app.utils.isolated_network.bounded_request', return_value=picture) as fetch:
            with patch.dict(App.config, LOGIN_DISABLED=False):
                for path in ('/douban/cover', '/douban/subject/42/preview'):
                    self.assertEqual(client.get(path).status_code, 302)
                resolve.assert_not_called()
                fetch.assert_not_called()
            with patch.dict(App.config, LOGIN_DISABLED=True):
                for original in (url, generated):
                    response = client.get('/douban/cover', query_string={'url': original})
                    self.assertEqual((response.status_code, response.data, response.mimetype),
                                     (200, picture.content, 'image/jpeg'))
                    self.assertTrue(response.cache_control.private)
                    self.assertEqual(fetch.call_args.args, (original,))
                    self.assertEqual(fetch.call_args.kwargs['headers']['referer'], 'https://movie.douban.com/')
                    self.assertFalse(fetch.call_args.kwargs['allow_redirects'])
                resolve.assert_not_called()
                response = client.get('/douban/subject/42/preview')
                self.assertEqual((response.status_code, response.data), (200, picture.content))
                resolve.assert_called_once_with(42)
                self.assertEqual(fetch.call_args.args, (url,))

    def test_preview_recovers_from_a_share_page_without_a_poster(self):
        from web.main import App

        url = 'https://img3.doubanio.com/view/photo/m_ratio_poster/public/p42.webp'
        client = App.test_client()
        with patch.dict(App.config, LOGIN_DISABLED=True), \
                patch.object(DoubanWeb(), 'subject_preview', return_value=None), \
                patch.object(DouBan(), 'get_douban_detail', return_value={'cover_url': url}) as detail, \
                patch('app.utils.isolated_network.bounded_request') as fetch:
            fetch.return_value = SimpleNamespace(status_code=200, content=b'poster', headers={'Content-Type': 'image/webp'})
            response = client.get('/douban/subject/42/preview')
            self.assertEqual((response.status_code, response.data, response.mimetype), (200, b'poster', 'image/webp'))
            self.assertEqual(fetch.call_args.args, (url,))
            detail.assert_called_once_with('42')
            detail.return_value = {}
            self.assertEqual(client.get('/douban/subject/42/preview').status_code, 404)
            detail.side_effect = ValueError('not JSON')
            self.assertEqual(client.get('/douban/subject/42/preview').status_code, 404)
            fetch.assert_called_once()

    def test_cover_rejects_unrelated_urls_and_failed_or_non_image_responses(self):
        from web.main import App

        client = App.test_client()
        url = 'https://img3.doubanio.com/view/photo/m_ratio_poster/public/p42.webp'
        with patch.dict(App.config, LOGIN_DISABLED=True), \
                patch('app.utils.isolated_network.bounded_request') as fetch:
            for invalid in ('', 'https://example.org/view/photo/p42.jpg',
                            'https://img3.doubanio.com.example.org/view/photo/p42.jpg',
                            'https://img3.doubanio.com/other/path'):
                self.assertEqual(client.get('/douban/cover', query_string={'url': invalid}).status_code, 404)
            fetch.assert_not_called()
            for status, mime in ((418, 'image/jpeg'), (302, 'image/webp'),
                                 (200, 'text/html'), (200, 'image/svg+xml')):
                fetch.return_value = SimpleNamespace(status_code=status, content=b'not a poster',
                                                     headers={'Content-Type': mime})
                response = client.get('/douban/cover', query_string={'url': url})
                self.assertEqual(response.status_code, 404)
                self.assertTrue(response.cache_control.no_store)
            fetch.side_effect = ValueError('response too large')
            self.assertEqual(client.get('/douban/cover', query_string={'url': url}).status_code, 404)
