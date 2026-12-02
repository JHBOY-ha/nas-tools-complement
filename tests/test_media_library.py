# -*- coding: utf-8 -*-

import json
import os
import sys
import tempfile
import types
from unittest import TestCase
from unittest.mock import Mock, patch

if not os.environ.get("NASTOOL_CONFIG"):
    _ROOT_PATH = os.path.dirname(os.path.dirname(__file__))
    os.environ["NASTOOL_CONFIG"] = os.path.join(_ROOT_PATH, "config", "config.yaml")

if "undetected_chromedriver" not in sys.modules:
    uc_stub = types.ModuleType("undetected_chromedriver")
    uc_stub.find_chrome_executable = lambda: None
    uc_stub.ChromeOptions = object
    uc_stub.Chrome = object
    sys.modules["undetected_chromedriver"] = uc_stub

# 仅在真实包不可用时才装桩。原来的判据是 "webdriver_manager.chrome" 未加载，
# 但那时它也一定未加载，于是总是用普通模块对象遮蔽真实包——真实包被遮蔽后
# webdriver_manager.firefox 无法解析，任何导入 feapder 的模块（如 app.brushtask）
# 都会 ImportError。
try:
    import webdriver_manager.chrome  # noqa: F401
except Exception:
    webdriver_manager_stub = types.ModuleType("webdriver_manager")
    chrome_stub = types.ModuleType("webdriver_manager.chrome")

    class _ChromeDriverManager:
        def install(self):
            return ""

    chrome_stub.ChromeDriverManager = _ChromeDriverManager
    sys.modules["webdriver_manager"] = webdriver_manager_stub
    sys.modules["webdriver_manager.chrome"] = chrome_stub

if "parse" not in sys.modules:
    parse_stub = types.ModuleType("parse")
    parse_stub.parse = lambda *args, **kwargs: None
    sys.modules["parse"] = parse_stub

if "dateparser" not in sys.modules:
    dateparser_stub = types.ModuleType("dateparser")
    dateparser_stub.parse = lambda value: None
    sys.modules["dateparser"] = dateparser_stub

if "cn2an" not in sys.modules:
    cn2an_stub = types.ModuleType("cn2an")
    cn2an_stub.cn2an = lambda value, mode=None: int(value)
    sys.modules["cn2an"] = cn2an_stub

if "cacheout" not in sys.modules:
    cacheout_stub = types.ModuleType("cacheout")

    class _Cache:
        def __init__(self, *args, **kwargs):
            self._values = {}

        def get(self, key, default=None):
            return self._values.get(key, default)

        def set(self, key, value, *args, **kwargs):
            self._values[key] = value

        def delete(self, key):
            self._values.pop(key, None)

    class _CacheManager:
        def __init__(self, *args, **kwargs):
            pass

    cacheout_stub.Cache = _Cache
    cacheout_stub.LRUCache = _Cache
    cacheout_stub.CacheManager = _CacheManager
    sys.modules["cacheout"] = cacheout_stub

if "bencode" not in sys.modules:
    bencode_stub = types.ModuleType("bencode")
    bencode_stub.bdecode = lambda value: {}
    sys.modules["bencode"] = bencode_stub

if "pyvirtualdisplay" not in sys.modules:
    pyvirtualdisplay_stub = types.ModuleType("pyvirtualdisplay")

    class _Display:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return self

        def stop(self):
            return None

    pyvirtualdisplay_stub.Display = _Display
    sys.modules["pyvirtualdisplay"] = pyvirtualdisplay_stub

if "pyquery" not in sys.modules:
    pyquery_stub = types.ModuleType("pyquery")

    class _PyQuery:
        def __init__(self, *args, **kwargs):
            pass

    pyquery_stub.PyQuery = _PyQuery
    sys.modules["pyquery"] = pyquery_stub

if "zhconv" not in sys.modules:
    zhconv_stub = types.ModuleType("zhconv")
    zhconv_stub.convert = lambda value, locale=None: value
    sys.modules["zhconv"] = zhconv_stub

from app.library import MediaLibrary
from app.helper.subtitle_health import SubtitleHealth


class MediaLibraryTest(TestCase):
    class _AuditCategory:
        @staticmethod
        def get_movie_categorys():
            return ["国产电影", "外国电影", "动画电影"]

        @staticmethod
        def get_tv_categorys():
            return ["国产剧", "欧美剧"]

        @staticmethod
        def get_anime_categorys():
            return ["动漫"]

    def test_subtitle_audit_scans_selected_movie_subcategory_only(self):
        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()
        with patch("app.library.Config") as config_cls, \
                patch.object(SubtitleHealth, "audit_roots", return_value={"code": 0}) as audit_roots, \
                patch.object(MediaLibrary, "_MediaLibrary__save_subtitle_audit", return_value=[]):
            config_cls.return_value.get_config.return_value = {
                "media_server": "jellyfin",
                "movie_path": ["/media/movies"]
            }
            ret = library.audit_external_subtitles(
                "movie", "动画电影", mode="deep", deep_confirmed=True
            )

        audit_roots.assert_called_once()
        self.assertEqual(
            audit_roots.call_args.args[:2],
            ([os.path.join("/media/movies", "动画电影")], "jellyfin")
        )
        self.assertEqual(ret["subcategory"], "动画电影")
        self.assertEqual(ret["scope_name"], "电影 / 动画电影")

    def test_subtitle_audit_rejects_unknown_subcategory(self):
        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()
        with patch("app.library.Config") as config_cls, \
                patch.object(SubtitleHealth, "audit_roots") as audit_roots:
            config_cls.return_value.get_config.return_value = {
                "media_server": "jellyfin",
                "movie_path": ["/media/movies"]
            }
            ret = library.audit_external_subtitles("movie", "../other")

        self.assertEqual(ret["code"], -1)
        self.assertIn("小分类无效", ret["msg"])
        audit_roots.assert_not_called()

    def test_subtitle_audit_categories_follow_category_yaml(self):
        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()

        ret = library.get_external_subtitle_audit_categories()

        self.assertEqual(ret["categories"]["movie"], ["国产电影", "外国电影", "动画电影"])
        self.assertEqual(ret["categories"]["tv"], ["国产剧", "欧美剧"])

    def test_subcategory_audits_preserve_other_movie_subcategory_labels(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            domestic_root = os.path.join(tmpdir, "国产电影")
            foreign_root = os.path.join(tmpdir, "外国电影")
            os.makedirs(domestic_root)
            os.makedirs(foreign_root)
            domestic_movie = os.path.join(domestic_root, "Domestic.mkv")
            foreign_movie = os.path.join(foreign_root, "Foreign.mkv")
            library = MediaLibrary.__new__(MediaLibrary)
            library.category = self._AuditCategory()

            def audit_result(roots, server, **_kwargs):
                media_path = domestic_movie if roots[0] == domestic_root else foreign_movie
                key = os.path.normcase(os.path.normpath(media_path))
                return {
                    "code": 0,
                    "server": server,
                    "roots": roots,
                    "inaccessible_roots": [],
                    "summary": {"total": 1, "ok": 1, "warning": 0, "error": 0},
                    "issues": [],
                    "issues_truncated": 0,
                    "probe_available": True,
                    "media_statuses": {key: {"media_path": media_path, "status": "ok"}}
                }

            with patch("app.library.Config") as config_cls, \
                    patch.object(SubtitleHealth, "audit_roots", side_effect=audit_result):
                config_cls.return_value.get_config.return_value = {
                    "media_server": "jellyfin",
                    "movie_path": [tmpdir]
                }
                config_cls.return_value.get_config_path.return_value = tmpdir
                library.audit_external_subtitles(
                    "movie", "国产电影", mode="deep", deep_confirmed=True
                )
                library.audit_external_subtitles(
                    "movie", "外国电影", mode="deep", deep_confirmed=True
                )
                snapshot = library._MediaLibrary__latest_audit_snapshot("movie", "jellyfin")

            self.assertEqual(len(snapshot["media_statuses"]), 2)
            self.assertIn(os.path.normcase(os.path.normpath(domestic_movie)), snapshot["media_statuses"])
            self.assertIn(os.path.normcase(os.path.normpath(foreign_movie)), snapshot["media_statuses"])

    def test_partial_scan_error_preserves_statuses_below_failed_directory(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            blocked_dir = os.path.join(tmpdir, "blocked")
            healthy_dir = os.path.join(tmpdir, "healthy")
            os.makedirs(blocked_dir)
            os.makedirs(healthy_dir)
            blocked_movie = os.path.join(blocked_dir, "Blocked.mkv")
            healthy_movie = os.path.join(healthy_dir, "Healthy.mkv")
            blocked_key = os.path.normcase(os.path.normpath(blocked_movie))
            healthy_key = os.path.normcase(os.path.normpath(healthy_movie))

            def result(media_statuses, scan_errors=None, scan_error_paths=None):
                return {
                    "category": "movie",
                    "category_name": "电影",
                    "scope_name": "全部电影",
                    "server": "jellyfin",
                    "roots": [tmpdir],
                    "inaccessible_roots": [],
                    "scan_errors": scan_errors or [],
                    "scan_error_paths": scan_error_paths or [],
                    "summary": {"total": len(media_statuses), "ok": 0, "warning": 0, "error": 0},
                    "issues": [],
                    "issues_truncated": 0,
                    "probe_available": True,
                    "media_statuses": media_statuses
                }

            first = result({
                blocked_key: {"media_path": blocked_movie, "status": "warning"},
                healthy_key: {"media_path": healthy_movie, "status": "warning"}
            })
            second = result(
                {healthy_key: {"media_path": healthy_movie, "status": "ok"}},
                scan_errors=["permission denied"],
                scan_error_paths=[blocked_dir]
            )

            MediaLibrary._subtitle_audit_store_cache = None
            with patch("app.library.Config") as config_cls:
                config_cls.return_value.get_config_path.return_value = tmpdir
                MediaLibrary._MediaLibrary__save_subtitle_audit(first)
                history = MediaLibrary._MediaLibrary__save_subtitle_audit(second)
                snapshot = MediaLibrary._MediaLibrary__latest_audit_snapshot("movie", "jellyfin")
            MediaLibrary._subtitle_audit_store_cache = None

            self.assertEqual(snapshot["media_statuses"][blocked_key]["status"], "warning")
            self.assertEqual(snapshot["media_statuses"][healthy_key]["status"], "ok")
            self.assertEqual(history[0]["scan_errors"], ["permission denied"])

    def test_subtitle_audit_scans_only_selected_category(self):
        media_config = {
            "media_server": "jellyfin",
            "movie_path": ["/media/movies"],
            "tv_path": ["/media/tv"],
            "anime_path": ["/media/anime"]
        }
        audit_result = {
            "code": 0,
            "summary": {"total": 0, "ok": 0, "warning": 0, "error": 0}
        }
        library = MediaLibrary.__new__(MediaLibrary)
        with patch("app.library.Config") as config_cls, \
                patch.object(SubtitleHealth, "audit_roots", return_value=audit_result) as audit_roots, \
                patch.object(MediaLibrary, "_MediaLibrary__save_subtitle_audit", return_value=[]):
            config_cls.return_value.get_config.return_value = media_config
            ret = library.audit_external_subtitles("tv", mode="deep", deep_confirmed=True)

        audit_roots.assert_called_once()
        self.assertEqual(audit_roots.call_args.args[:2], (["/media/tv"], "jellyfin"))
        self.assertEqual(ret["category"], "tv")
        self.assertEqual(ret["category_name"], "电视剧")

    def test_subtitle_audit_requires_a_category(self):
        library = MediaLibrary.__new__(MediaLibrary)
        with patch("app.library.Config") as config_cls, \
                patch.object(SubtitleHealth, "audit_roots") as audit_roots:
            config_cls.return_value.get_config.return_value = {"media_server": "jellyfin"}
            ret = library.audit_external_subtitles("")

        self.assertEqual(ret["code"], -1)
        self.assertIn("请选择", ret["msg"])
        audit_roots.assert_not_called()

    def test_anime_subtitle_audit_falls_back_to_tv_path(self):
        library = MediaLibrary.__new__(MediaLibrary)
        with patch("app.library.Config") as config_cls, \
                patch.object(SubtitleHealth, "audit_roots", return_value={"code": 0}) as audit_roots, \
                patch.object(MediaLibrary, "_MediaLibrary__save_subtitle_audit", return_value=[]):
            config_cls.return_value.get_config.return_value = {
                "media_server": "emby",
                "tv_path": ["/media/tv"],
                "anime_path": []
            }
            ret = library.audit_external_subtitles("anime", mode="deep", deep_confirmed=True)

        audit_roots.assert_called_once()
        self.assertEqual(audit_roots.call_args.args[:2], (["/media/tv"], "emby"))
        self.assertEqual(ret["category"], "anime")

    def test_full_library_subtitle_audit_reports_server_recognition_states(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            defined = os.path.join(tmpdir, "Movie.chi.zh-cn.srt")
            undefined = os.path.join(tmpdir, "Movie.zh-CN.srt")
            orphan = os.path.join(tmpdir, "Other.zh-CN.srt")
            open(movie, "wb").close()
            for subtitle_file in [defined, undefined, orphan]:
                with open(subtitle_file, "wb") as file_obj:
                    file_obj.write(b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")

            original_validate = SubtitleHealth.__dict__["validate_subtitle"]
            try:
                SubtitleHealth.validate_subtitle = classmethod(
                    lambda cls, path: {
                        "valid": True,
                        "probe_available": True,
                        "message": "ffprobe 解析通过"
                    }
                )
                ret = SubtitleHealth.audit_roots([tmpdir], "jellyfin")
            finally:
                SubtitleHealth.validate_subtitle = original_validate

            self.assertEqual(ret["summary"], {"total": 3, "ok": 1, "warning": 1, "error": 1})
            issues = {os.path.basename(item["path"]): item for item in ret["issues"]}
            self.assertEqual(issues["Movie.zh-CN.srt"]["status"], "warning")
            self.assertIn("语言未定义", issues["Movie.zh-CN.srt"]["reason"])
            self.assertEqual(issues["Other.zh-CN.srt"]["status"], "error")
            self.assertIn("未找到", issues["Other.zh-CN.srt"]["reason"])
            media_status = ret["media_statuses"][os.path.normcase(os.path.normpath(movie))]
            self.assertEqual(media_status["status"], "warning")
            self.assertEqual(media_status["subtitle_count"], 2)

    def test_subtitle_audit_keeps_only_latest_three_records(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            library = MediaLibrary.__new__(MediaLibrary)
            counter = {"value": 0}

            def audit_result(*_, **__):
                counter["value"] += 1
                value = counter["value"]
                return {
                    "code": 0,
                    "server": "jellyfin",
                    "roots": [tmpdir],
                    "summary": {"total": value, "ok": value, "warning": 0, "error": 0},
                    "issues": [],
                    "issues_truncated": 0,
                    "probe_available": True,
                    "media_statuses": {}
                }

            with patch("app.library.Config") as config_cls, \
                    patch.object(SubtitleHealth, "audit_roots", side_effect=audit_result):
                config_cls.return_value.get_config.return_value = {
                    "media_server": "jellyfin",
                    "movie_path": [tmpdir]
                }
                config_cls.return_value.get_config_path.return_value = tmpdir
                for _ in range(4):
                    library.audit_external_subtitles(
                        "movie", mode="deep", deep_confirmed=True
                    )
                history = library.get_external_subtitle_audit_history()["history"]

            self.assertEqual(len(history), 3)
            self.assertEqual([item["summary"]["total"] for item in history], [4, 3, 2])
            self.assertTrue(os.path.isfile(os.path.join(tmpdir, "subtitle-audit-history.json")))

    def test_movie_card_receives_latest_external_subtitle_audit_label(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            open(movie, "wb").close()
            key = os.path.normcase(os.path.normpath(movie))
            item = {
                "media_type": "movie",
                "target_path": movie,
                "path": movie,
                "media_streams": [],
                "linked_episodes": []
            }
            snapshot = {
                "checked_at": "2026-07-13T20:00:00+08:00",
                "media_statuses": {
                    key: {
                        "status": "error", "reason": "Invalid data", "subtitle_count": 2,
                        "checked_at": "2026-07-12T19:00:00+08:00"
                    }
                }
            }

            MediaLibrary.__new__(MediaLibrary)._MediaLibrary__fill_subtitle_summary(
                item,
                allow_ffprobe=False,
                audit_snapshot=snapshot
            )

            self.assertEqual(item["subtitle_audit_status"], "error")
            self.assertEqual(item["subtitle_audit_label"], "外挂字幕无法识别")
            self.assertEqual(item["subtitle_audit_count"], 2)
            self.assertEqual(
                item["subtitle_audit_checked_at"],
                snapshot["media_statuses"][key]["checked_at"]
            )

    def test_single_movie_recheck_updates_latest_status_without_rewriting_history(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            open(movie, "wb").close()
            key = os.path.normcase(os.path.normpath(movie))
            history_file = os.path.join(tmpdir, "subtitle-audit-history.json")
            with open(history_file, "w", encoding="utf-8") as file_obj:
                json.dump({
                    "version": 1,
                    "latest": {
                        "movie": {
                            "checked_at": "2026-07-13T20:00:00+08:00",
                            "server": "jellyfin",
                            "media_statuses": {key: {"status": "warning", "subtitle_count": 1}}
                        }
                    },
                    "history": [{"scope_name": "全部电影", "summary": {"warning": 1}}]
                }, file_obj, ensure_ascii=False)

            MediaLibrary._subtitle_audit_store_cache = None
            aggregate = {
                "media_path": movie,
                "status": "ok",
                "reason": "文件名关联、语言标签和字幕内容均可识别",
                "subtitle_count": 2
            }
            with patch("app.library.Config") as config_cls, \
                    patch.object(SubtitleHealth, "inspect_media_subtitles", return_value=[{"status": "ok"}]), \
                    patch.object(SubtitleHealth, "aggregate_media_subtitles", return_value=aggregate):
                config_cls.return_value.get_config_path.return_value = tmpdir
                ret = MediaLibrary.update_external_subtitle_audit_status(movie, "jellyfin")

            MediaLibrary._subtitle_audit_store_cache = None
            with open(history_file, "r", encoding="utf-8") as file_obj:
                store = json.load(file_obj)
            self.assertEqual(ret["status"], "ok")
            self.assertEqual(store["latest"]["movie"]["media_statuses"][key]["subtitle_count"], 2)
            self.assertEqual(store["history"], [{"scope_name": "全部电影", "summary": {"warning": 1}}])

    def test_full_library_subtitle_audit_reports_ffprobe_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            subtitle = os.path.join(tmpdir, "Movie.chi.zh-cn.srt")
            open(movie, "wb").close()
            open(subtitle, "wb").close()

            original_validate = SubtitleHealth.__dict__["validate_subtitle"]
            try:
                SubtitleHealth.validate_subtitle = classmethod(
                    lambda cls, path: {
                        "valid": False,
                        "probe_available": True,
                        "message": "Invalid data found when processing input"
                    }
                )
                ret = SubtitleHealth.audit_roots([tmpdir], "jellyfin")
            finally:
                SubtitleHealth.validate_subtitle = original_validate

            self.assertEqual(ret["summary"]["error"], 1)
            self.assertIn("Invalid data", ret["issues"][0]["reason"])

    def test_jellyfin_two_letter_language_is_defined_but_region_only_tag_is_not(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            short_tag = os.path.join(tmpdir, "Movie.zh.srt")
            region_tag = os.path.join(tmpdir, "Movie.zh-CN.srt")
            open(movie, "wb").close()
            for subtitle_file in [short_tag, region_tag]:
                open(subtitle_file, "wb").close()

            old_validate = SubtitleHealth.__dict__["validate_subtitle"]
            try:
                SubtitleHealth.validate_subtitle = classmethod(
                    lambda cls, path: {"valid": True, "probe_available": True, "message": "ok"}
                )
                short_result = SubtitleHealth.inspect_external_subtitle(short_tag, movie, "jellyfin")
                region_result = SubtitleHealth.inspect_external_subtitle(region_tag, movie, "jellyfin")
            finally:
                SubtitleHealth.validate_subtitle = old_validate

            self.assertEqual(short_result["status"], "ok")
            self.assertEqual(region_result["status"], "warning")

    def test_media_name_search_filters_before_pagination(self):
        from unittest.mock import Mock
        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()
        library.media_server = Mock()
        library.media_server.get_type.return_value = types.SimpleNamespace(value="emby")
        library.mediadb = Mock()
        library.mediadb.list_items.return_value = [types.SimpleNamespace(ID=i, PATH=f"/m/{i}.mkv") for i in (1, 2, 3)]
        library.dbhelper = Mock()
        library.dbhelper.get_transfer_histories_with_dest.return_value = []
        items = {
            1: dict(id="1", title="其他电影", original_title="Other", year="2020"),
            2: dict(id="2", title="星际穿越", original_title="Interstellar", year="2014"),
            3: dict(id="3", title="星际迷航", original_title="Star Trek", year="2009")
        }
        def build(row, **kwargs):
            return dict(items[row.ID], media_type="movie", category="电影", subtitle_status="unknown")
        with patch.object(library, "_MediaLibrary__build_item", side_effect=build), \
                patch.object(library, "_MediaLibrary__latest_audit_snapshots", return_value={"movie": {}}):
            for keyword, expected in [("星际", 2), (" INTERSTELLAR ", 1), ("2014", 1), ("不存在", 0)]:
                result = library.list_items({"keyword": keyword, "page_size": 1})
                self.assertEqual(result["total"], expected)
                self.assertEqual(len(result["items"]), min(expected, 1))
            result = library.list_items({"keyword": "星际", "page_size": 1, "page": 2})
            self.assertEqual(result["items"][0]["id"], "3")

    def test_episode_numbers_fall_back_to_filename_and_season_directory(self):
        cases = [
            ({"season": "", "episode": "", "path": "/media/Season 4/Re：从零开始的异世界生活 - S04E17 - 第17集.mkv"}, (4, 17)),
            ({"path": "/media/Season 4/第17集.mkv"}, (4, 17)),
            ({"path": "/media/Season 0/Show.S00E02.mkv", "season": 0}, (0, 2)),
            ({"season_episode": "S04 E17"}, (4, 17)),
            ({"path": "/media/Show.S04E17.mkv", "season": 3, "episode": 2}, (3, 2)),
            ({"path": "/media/unknown.mkv"}, ("", ""))
        ]
        for record, expected in cases:
            with self.subTest(record=record):
                self.assertEqual(MediaLibrary.resolve_episode_numbers(record), expected)

    def test_get_episodes_returns_inferred_numbers_to_frontend(self):
        from unittest.mock import Mock
        library = MediaLibrary.__new__(MediaLibrary)
        library.media_server = Mock()
        library.media_server.get_type.return_value = types.SimpleNamespace(value="emby")
        library.mediadb = Mock()
        library.mediadb.list_items.return_value = [types.SimpleNamespace(ITEM_ID="show", PATH="/media/show", ITEM_TYPE="Series", LIBRARY="lib")]
        library.dbhelper = Mock()
        library.dbhelper.get_transfer_histories_with_dest.return_value = []
        episodes = [{"path": "/media/Season 4/Re：从零开始的异世界生活 - S04E17 - 第17集.mkv", "season": "", "episode": ""}]
        with patch.object(library, "classify_path", return_value=("anime", "")), \
                patch.object(library, "_MediaLibrary__find_transfer_matches", return_value=[]), \
                patch.object(library, "_MediaLibrary__series_history_items", return_value=episodes), \
                patch.object(library, "_MediaLibrary__status_store", return_value=types.SimpleNamespace(get=lambda *args: None)), \
                patch.object(library, "_MediaLibrary__get_server_episodes", return_value=[]):
            result = library.get_episodes({"item_id": "show"})
        self.assertEqual(result["code"], 0)
        item = result["items"][0]
        self.assertEqual((item["season"], item["episode"], item["season_episode"]), (4, 17, "S04E17"))

    def test_list_items_uses_media_server_enum_value_for_query(self):
        class _ServerType:
            value = "Jellyfin"

        class _MediaServer:
            def get_type(self):
                return _ServerType()

        class _MediaDb:
            queried_server = None

            def list_items(self, server_type=None):
                self.queried_server = server_type
                return []

        class _DbHelper:
            @staticmethod
            def get_transfer_histories_with_dest():
                return []

        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()
        library.mediadb = _MediaDb()
        library.dbhelper = _DbHelper()
        library.media_server = _MediaServer()

        ret = library.list_items({})

        self.assertEqual(ret["code"], 0)
        self.assertEqual(library.mediadb.queried_server, "Jellyfin")

    def test_get_episodes_uses_explicit_request_server_not_global_server(self):
        class _ServerType:
            value = "Jellyfin"

        class _MediaServer:
            requested = None

            @staticmethod
            def get_type():
                return _ServerType()

            def get_episodes_by_type(self, server_type, series_id):
                self.requested = (server_type, series_id)
                return [{
                    "id": "plex-episode", "series_id": series_id,
                    "season": 1, "episode": 1, "path": ""
                }]

            @staticmethod
            def get_episodes(_series_id):
                raise AssertionError("must not query the globally selected server")

        row = types.SimpleNamespace(
            ITEM_ID="plex-series", LIBRARY="plex-library", ITEM_TYPE="Series",
            TITLE="Show", YEAR="2024", TMDBID="123", PATH="/media/Show"
        )

        class _MediaDb:
            queried_server = None

            def list_items(self, server_type=None):
                self.queried_server = server_type
                return [row]

        library = MediaLibrary.__new__(MediaLibrary)
        library.mediadb = _MediaDb()
        library.dbhelper = types.SimpleNamespace(get_transfer_histories_with_dest=lambda: [])
        library.media_server = _MediaServer()
        library.category = self._AuditCategory()

        ret = library.get_episodes({"item_id": "plex-series", "server": "plex"})

        self.assertEqual(ret["code"], 0)
        self.assertEqual(library.mediadb.queried_server, "plex")
        self.assertEqual(library.media_server.requested, ("plex", "plex-series"))
        self.assertEqual(ret["items"][0]["server_item_id"], "plex-episode")

    def test_list_items_prefers_linked_transfer_history_but_keeps_synced_items(self):
        class _ServerType:
            value = "Jellyfin"

        class _MediaServer:
            def get_type(self):
                return _ServerType()

        class _Row:
            ITEM_ID = "item1"
            LIBRARY = "lib"
            ITEM_TYPE = "Movie"
            TITLE = "Movie"
            ORGIN_TITLE = ""
            YEAR = "2024"
            TMDBID = "100"
            IMDBID = ""
            PATH = "/server/raw/Movie.mkv"
            JSON = '{"MediaStreams": []}'

        class _MediaDb:
            @staticmethod
            def list_items(server_type=None):
                return [_Row()]

        class _DbHelper:
            def __init__(self, histories):
                self.histories = histories

            def get_transfer_histories_with_dest(self):
                return self.histories

        class _Category:
            @staticmethod
            def get_movie_categorys():
                return []

            @staticmethod
            def get_tv_categorys():
                return []

            @staticmethod
            def get_anime_categorys():
                return []

        library = MediaLibrary.__new__(MediaLibrary)
        library.mediadb = _MediaDb()
        library.media_server = _MediaServer()
        library.category = _Category()

        library.dbhelper = _DbHelper([])
        unlinked_ret = library.list_items({})
        self.assertEqual(unlinked_ret["total"], 1)
        self.assertFalse(unlinked_ret["items"][0]["linked"])
        self.assertEqual(unlinked_ret["items"][0]["path"], "/server/raw/Movie.mkv")
        self.assertEqual(unlinked_ret["items"][0]["target_path"], "")
        self.assertFalse(unlinked_ret["items"][0]["can_upload"])

        with tempfile.TemporaryDirectory() as tmpdir:
            target_dir = os.path.join(tmpdir, "外语电影", "Movie (2024)")
            target_file = os.path.join(target_dir, "Movie (2024).mkv")
            os.makedirs(target_dir)
            open(target_file, "wb").close()

            class _History:
                ID = 1
                MODE = "link"
                TYPE = "电影"
                CATEGORY = "外语电影"
                TMDBID = 100
                TITLE = "Movie"
                YEAR = "2024"
                SEASON_EPISODE = ""
                DEST_PATH = target_dir
                DEST_FILENAME = "Movie (2024).mkv"

            library.dbhelper = _DbHelper([_History()])
            ret = library.list_items({})

            self.assertEqual(ret["total"], 1)
            self.assertEqual(ret["items"][0]["target_path"], target_file)
            self.assertEqual(ret["items"][0]["category"], "外语电影")
            self.assertEqual(ret["items"][0]["poster_url"], "/library/image/item1")
            self.assertTrue(ret["items"][0]["can_upload"])

    def test_classify_path_uses_media_root_and_second_level_category(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie_root = os.path.join(tmpdir, "movie")
            tv_root = os.path.join(tmpdir, "tv")
            anime_root = os.path.join(tmpdir, "anime")
            os.makedirs(os.path.join(movie_root, "华语电影", "Movie"))
            os.makedirs(os.path.join(tv_root, "欧美剧", "Show"))
            os.makedirs(os.path.join(anime_root, "动漫", "Anime"))

            old_media_paths = MediaLibrary._MediaLibrary__media_paths
            old_category_names = MediaLibrary._MediaLibrary__category_names
            try:
                MediaLibrary._MediaLibrary__media_paths = staticmethod(
                    lambda media_type: {"movie": [movie_root], "tv": [tv_root], "anime": [anime_root]}[media_type]
                )
                MediaLibrary._MediaLibrary__category_names = lambda self, media_type: {
                    "movie": ["华语电影"],
                    "tv": ["欧美剧"],
                    "anime": ["动漫"]
                }[media_type]
                library = MediaLibrary.__new__(MediaLibrary)

                self.assertEqual(
                    library.classify_path(os.path.join(movie_root, "华语电影", "Movie", "Movie.mkv"), "Movie"),
                    ("movie", "华语电影")
                )
                self.assertEqual(
                    library.classify_path(os.path.join(tv_root, "欧美剧", "Show"), "Series"),
                    ("tv", "欧美剧")
                )
                self.assertEqual(
                    library.classify_path(os.path.join(anime_root, "动漫", "Anime"), "Series"),
                    ("anime", "动漫")
                )
            finally:
                MediaLibrary._MediaLibrary__media_paths = staticmethod(old_media_paths)
                MediaLibrary._MediaLibrary__category_names = old_category_names

    def test_external_chinese_subtitle_is_detected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            sub = os.path.join(tmpdir, "Movie.zh-CN.srt")
            open(movie, "wb").close()
            open(sub, "wb").close()

            status = MediaLibrary.detect_subtitle_status(movie, [])

            self.assertEqual(status["status"], "has_chinese_external")

    def test_internal_chinese_subtitle_stream_is_detected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            open(movie, "wb").close()
            streams = [{"Type": "Subtitle", "Language": "zh-CN", "DisplayTitle": "Chinese Simplified"}]

            status = MediaLibrary.detect_subtitle_status(movie, streams)

            self.assertEqual(status["status"], "has_chinese_internal")

    def test_non_chinese_internal_subtitle_is_missing_chinese(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            open(movie, "wb").close()
            streams = [{"Type": "Subtitle", "Language": "eng", "DisplayTitle": "English"}]

            status = MediaLibrary.detect_subtitle_status(movie, streams)

            self.assertEqual(status["status"], "missing_chinese")

    def test_ffprobe_fallback_is_used_when_media_streams_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            open(movie, "wb").close()
            old_ffprobe = MediaLibrary._MediaLibrary__ffprobe_subtitle_streams
            try:
                MediaLibrary._MediaLibrary__ffprobe_subtitle_streams = classmethod(lambda cls, media_file: (True, True))

                status = MediaLibrary.detect_subtitle_status(movie, [])

                self.assertEqual(status["status"], "has_chinese_internal")
            finally:
                MediaLibrary._MediaLibrary__ffprobe_subtitle_streams = old_ffprobe

    def test_subtitle_filter_does_not_ffprobe_all_items(self):
        class _ServerType:
            value = "Jellyfin"

        class _MediaServer:
            def get_type(self):
                return _ServerType()

        class _Category:
            @staticmethod
            def get_movie_categorys():
                return []

            @staticmethod
            def get_tv_categorys():
                return []

            @staticmethod
            def get_anime_categorys():
                return []

        class _Row:
            ITEM_ID = "item1"
            LIBRARY = "lib"
            ITEM_TYPE = "Movie"
            TITLE = "Movie"
            ORGIN_TITLE = ""
            YEAR = "2024"
            TMDBID = "100"
            IMDBID = ""
            PATH = "/server/raw/Movie.mkv"
            JSON = '{"MediaStreams": []}'

        class _MediaDb:
            @staticmethod
            def list_items(server_type=None):
                return [_Row()]

        class _DbHelper:
            def __init__(self, histories):
                self.histories = histories

            def get_transfer_histories_with_dest(self):
                return self.histories

        with tempfile.TemporaryDirectory() as tmpdir:
            target_file = os.path.join(tmpdir, "Movie (2024).mkv")
            open(target_file, "wb").close()

            class _History:
                ID = 1
                MODE = "link"
                TYPE = "电影"
                CATEGORY = ""
                TMDBID = 100
                TITLE = "Movie"
                YEAR = "2024"
                SEASON_EPISODE = ""
                DEST_PATH = tmpdir
                DEST_FILENAME = "Movie (2024).mkv"

            library = MediaLibrary.__new__(MediaLibrary)
            library.mediadb = _MediaDb()
            library.dbhelper = _DbHelper([_History()])
            library.media_server = _MediaServer()
            library.category = _Category()
            library.subtitle_status_store = Mock()
            library.subtitle_status_store.list_for_server.return_value = {
                os.path.normcase(os.path.abspath(target_file)): {
                    "media_path": os.path.normcase(os.path.abspath(target_file)),
                    "media_exists": True,
                    "has_external": False,
                    "has_chinese_external": False,
                    "source": "audit",
                    "checked_at": "2026-09-18T00:00:00+08:00"
                }
            }
            old_ffprobe = MediaLibrary._MediaLibrary__ffprobe_subtitle_streams
            try:
                MediaLibrary._MediaLibrary__ffprobe_subtitle_streams = classmethod(
                    lambda cls, media_file: (_ for _ in ()).throw(AssertionError("ffprobe should not run"))
                )

                ret = library.list_items({"subtitle": "missing"})

                self.assertEqual(ret["code"], 0)
                self.assertEqual(ret["total"], 1)
                self.assertEqual(ret["items"][0]["subtitle_status"], "missing_chinese")
            finally:
                MediaLibrary._MediaLibrary__ffprobe_subtitle_streams = old_ffprobe

    def test_list_items_sorts_by_internal_external_and_audit_status(self):
        class _ServerType:
            value = "Jellyfin"

        class _MediaServer:
            @staticmethod
            def get_type():
                return _ServerType()

        class _Category:
            @staticmethod
            def get_movie_categorys():
                return []

            @staticmethod
            def get_tv_categorys():
                return []

            @staticmethod
            def get_anime_categorys():
                return []

        with tempfile.TemporaryDirectory() as tmpdir:
            definitions = [
                ("1", "Internal", [{"Type": "Subtitle", "Language": "eng"}]),
                ("2", "External", []),
                ("3", "Broken", []),
                ("4", "Warning", []),
                ("5", "Passed", [])
            ]
            rows = []
            histories = []
            target_paths = {}
            for item_id, title, streams in definitions:
                target_file = os.path.join(tmpdir, "%s.mkv" % title)
                open(target_file, "wb").close()
                target_paths[title] = target_file
                rows.append(types.SimpleNamespace(
                    ITEM_ID=item_id,
                    LIBRARY="lib",
                    ITEM_TYPE="Movie",
                    TITLE=title,
                    ORGIN_TITLE="",
                    YEAR="2024",
                    TMDBID=item_id,
                    IMDBID="",
                    PATH="/server/%s.mkv" % title,
                    JSON=json.dumps({"MediaStreams": streams})
                ))
                histories.append(types.SimpleNamespace(
                    ID=int(item_id),
                    MODE="link",
                    TYPE="电影",
                    CATEGORY="",
                    TMDBID=item_id,
                    TITLE=title,
                    YEAR="2024",
                    SEASON_EPISODE="",
                    DEST_PATH=tmpdir,
                    DEST_FILENAME="%s.mkv" % title
                ))
            with open(os.path.join(tmpdir, "External.eng.srt"), "wb") as file_obj:
                file_obj.write(b"subtitle")

            class _MediaDb:
                @staticmethod
                def list_items(server_type=None):
                    return rows

            class _DbHelper:
                @staticmethod
                def get_transfer_histories_with_dest():
                    return histories

            audit_snapshot = {
                "server": "jellyfin",
                "media_statuses": {
                    os.path.normcase(os.path.normpath(target_paths["Broken"])): {
                        "status": "error"
                    },
                    os.path.normcase(os.path.normpath(target_paths["Warning"])): {
                        "status": "warning"
                    },
                    os.path.normcase(os.path.normpath(target_paths["Passed"])): {
                        "status": "ok"
                    }
                }
            }
            library = MediaLibrary.__new__(MediaLibrary)
            library.mediadb = _MediaDb()
            library.dbhelper = _DbHelper()
            library.media_server = _MediaServer()
            library.category = _Category()
            library.subtitle_status_store = Mock()
            library.subtitle_status_store.list_for_server.return_value = {
                os.path.normcase(os.path.abspath(target_paths["External"])): {
                    "media_path": os.path.normcase(os.path.abspath(target_paths["External"])),
                    "media_exists": True,
                    "has_external": True,
                    "has_chinese_external": False,
                    "source": "audit",
                    "checked_at": "2026-09-18T00:00:00+08:00"
                }
            }

            with patch.object(
                    MediaLibrary,
                    "_MediaLibrary__latest_audit_snapshots",
                    return_value={"movie": audit_snapshot, "tv": {}, "anime": {}}
            ), \
                    patch.object(MediaLibrary, "_MediaLibrary__ffprobe_subtitle_streams",
                                 side_effect=AssertionError("list sorting must not run ffprobe")):
                internal_desc = library.list_items({"sort_by": "internal", "sort_order": "desc"})
                internal_asc = library.list_items({"sort_by": "internal", "sort_order": "asc"})
                external_desc = library.list_items({"sort_by": "external", "sort_order": "desc"})
                audit_desc = library.list_items({"sort_by": "audit", "sort_order": "desc"})
                audit_asc = library.list_items({"sort_by": "audit", "sort_order": "asc"})

            self.assertEqual(internal_desc["items"][0]["title"], "Internal")
            self.assertEqual(internal_asc["items"][-1]["title"], "Internal")
            self.assertEqual(external_desc["items"][-1]["title"], "Internal")
            self.assertEqual(
                [item["title"] for item in audit_desc["items"]],
                ["Broken", "Warning", "External", "Internal", "Passed"]
            )
            self.assertEqual(
                [item["title"] for item in audit_asc["items"]],
                ["Passed", "External", "Internal", "Warning", "Broken"]
            )

    def test_external_subtitle_directory_cache_and_invalidation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            subtitle = os.path.join(tmpdir, "Movie.eng.srt")
            open(movie, "wb").close()
            open(subtitle, "wb").close()
            MediaLibrary.invalidate_subtitle_directory_cache()

            with patch("app.library.os.listdir", wraps=os.listdir) as listdir:
                self.assertTrue(MediaLibrary.has_external_subtitle(movie))
                self.assertTrue(MediaLibrary.has_external_subtitle(movie))
                self.assertEqual(listdir.call_count, 1)
                MediaLibrary.invalidate_subtitle_directory_cache(movie)
                self.assertTrue(MediaLibrary.has_external_subtitle(movie))
                self.assertEqual(listdir.call_count, 2)

    def test_default_library_page_does_not_run_ffprobe(self):
        class _ServerType:
            value = "Jellyfin"

        class _MediaServer:
            @staticmethod
            def get_type():
                return _ServerType()

        class _MediaDb:
            @staticmethod
            def list_items(server_type=None):
                return []

        class _DbHelper:
            @staticmethod
            def get_transfer_histories_with_dest():
                return []

        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()
        library.media_server = _MediaServer()
        library.mediadb = _MediaDb()
        library.dbhelper = _DbHelper()
        with patch.object(MediaLibrary, "_MediaLibrary__ffprobe_subtitle_streams",
                          side_effect=AssertionError("default page must not run ffprobe")):
            ret = library.list_items({})

        self.assertEqual(ret["code"], 0)

    def test_unknown_snapshot_is_not_treated_as_missing_or_ok(self):
        status = MediaLibrary._MediaLibrary__status_from_snapshot(
            None, [], streams_known=False
        )
        self.assertEqual(status["status"], "unknown")

    def test_series_summary_requires_every_episode_before_marking_complete(self):
        summarize = MediaLibrary._MediaLibrary__summary_series_status
        ext = {"status": "has_chinese_external"}
        internal = {"status": "has_chinese_internal"}
        unknown = {"status": "unknown"}
        missing = {"status": "missing_chinese"}
        self.assertEqual(summarize([ext, internal], 0)["status"], "has_chinese_external")
        self.assertEqual(summarize([internal, internal], 0)["status"], "has_chinese_internal")
        partial = summarize([ext, unknown, unknown], 0)
        self.assertEqual(partial["status"], "unknown")
        self.assertEqual(partial["label"], "已覆盖 1/3 集")
        self.assertEqual(summarize([unknown], 0)["label"], "未检测")
        self.assertEqual(summarize([], 0)["label"], "未检测")
        self.assertEqual(summarize([ext, missing], 1)["label"], "缺中文字幕 1 集")
        self.assertEqual(
            MediaLibrary._MediaLibrary__episode_coverage([ext, unknown, internal]), (3, 2)
        )

    def test_list_items_clamps_page_and_reports_library_total(self):
        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()
        library.media_server = Mock()
        library.media_server.get_type.return_value = types.SimpleNamespace(value="emby")
        library.mediadb = Mock()
        library.mediadb.list_items.return_value = [types.SimpleNamespace(ID=i, PATH=f"/m/{i}.mkv") for i in (1, 2, 3)]
        library.dbhelper = Mock()
        library.dbhelper.get_transfer_histories_with_dest.return_value = []
        statuses = {1: "unknown", 2: "has_chinese_external", 3: "unknown"}

        def build(row, **kwargs):
            return dict(id=str(row.ID), title=f"电影{row.ID}", original_title="", year="2024",
                        media_type="movie", category="电影", subtitle_status=statuses[row.ID],
                        media_streams=[], linked_episodes=[])

        def fill(item, snapshots, audit=None):
            item["subtitle_status"] = statuses[int(item["id"])]
            return item

        with patch.object(library, "_MediaLibrary__build_item", side_effect=build), \
                patch.object(library, "_MediaLibrary__fill_snapshot_subtitle_summary", side_effect=fill), \
                patch.object(library, "_MediaLibrary__status_snapshots_for_paths", return_value={}), \
                patch.object(library, "_MediaLibrary__latest_audit_snapshots", return_value={"movie": {}}):
            result = library.list_items({"page": 99, "page_size": 2})
            self.assertEqual(result["page"], 2)
            self.assertEqual([item["id"] for item in result["items"]], ["3"])
            self.assertEqual(result["library_total"], 3)
            unknown = library.list_items({"subtitle": "unknown", "page_size": 5})
            self.assertEqual([item["id"] for item in unknown["items"]], ["1", "3"])
            empty = library.list_items({"keyword": "不存在", "page": 5})
            self.assertEqual((empty["total"], empty["page"], empty["library_total"]), (0, 1, 3))

    def _filter_library(self, entries):
        """Library whose synced media carry (audio streams, status, audit, type[, category]) tuples."""
        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()
        library.media_server = Mock()
        library.media_server.get_type.return_value = types.SimpleNamespace(value="emby")
        library.mediadb = Mock()
        library.mediadb.list_items.return_value = [
            types.SimpleNamespace(ID=i, PATH=f"/m/{i}.mkv") for i in range(len(entries))]
        library.dbhelper = Mock()
        library.dbhelper.get_transfer_histories_with_dest.return_value = []

        def build(row, **kwargs):
            streams, _, _, media_type = entries[row.ID][:4]
            category = entries[row.ID][4] if len(entries[row.ID]) > 4 else "外语电影"
            return dict(id=str(row.ID), title=f"电影{row.ID}", original_title="", year="2024",
                        media_type=media_type, category=category, media_streams=[],
                        linked_episodes=[], target_path=row.PATH,
                        audio_language=MediaLibrary._MediaLibrary__audio_language(streams)
                        if media_type == "movie" else "")

        def fill(item, snapshots, audit=None):
            _, status, audit_status, _ = entries[int(item["id"])][:4]
            item["subtitle_status"] = status
            item["subtitle_audit_status"] = audit_status
            return item

        patches = [
            patch.object(library, "_MediaLibrary__build_item", side_effect=build),
            patch.object(library, "_MediaLibrary__fill_snapshot_subtitle_summary", side_effect=fill),
            patch.object(library, "_MediaLibrary__status_snapshots_for_paths", return_value={}),
            patch.object(library, "_MediaLibrary__latest_audit_snapshots",
                         return_value={"movie": {}, "tv": {}, "anime": {}}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return library

    def test_audio_language_uses_default_track_and_normalizes_codes(self):
        detect = MediaLibrary._MediaLibrary__audio_language
        audio = lambda language, default=False: {"Type": "Audio", "Language": language, "IsDefault": default}
        self.assertEqual(detect([audio("jpn"), audio("eng", True)]), "eng")
        self.assertEqual(detect([audio("ja"), audio("eng")]), "jpn")
        self.assertEqual(detect([audio("en-US")]), "eng")
        self.assertEqual(detect([audio("kor")]), "kor")
        self.assertEqual(detect([audio("fra")]), "fra")
        self.assertEqual(detect([audio("fre")]), "fra")
        self.assertEqual(detect([audio("fr-CA")]), "fra")
        self.assertEqual(detect([audio("rus")]), "rus")
        self.assertEqual(detect([audio("chi")]), "zho")
        self.assertEqual(detect([audio("zh-CN")]), "zho")
        self.assertEqual(detect([audio("cmn")]), "zho")
        self.assertEqual(detect([audio("spa")]), "other")
        self.assertEqual(detect([audio("ara")]), "other")
        self.assertEqual(detect([audio("und")]), "unknown")
        self.assertEqual(detect([audio("")]), "unknown")
        self.assertEqual(detect([{"Type": "Subtitle", "Language": "eng"}]), "unknown")
        self.assertEqual(detect([]), "unknown")
        self.assertEqual(detect(None), "unknown")

    def test_missing_english_movies_combine_type_status_and_audio_language(self):
        eng = [{"Type": "Audio", "Language": "eng", "IsDefault": True}]
        jpn = [{"Type": "Audio", "Language": "jpn", "IsDefault": True}]
        entries = [
            (eng, "missing_chinese", "", "movie"),
            (eng, "has_chinese_external", "ok", "movie"),
            (jpn, "missing_chinese", "", "movie"),
            (eng, "unknown", "", "movie"),
            ([], "missing_chinese", "", "movie"),
            ([], "missing_chinese", "", "tv"),
            (eng, "has_chinese_external", "warning", "movie"),
        ]
        library = self._filter_library(entries)
        result = library.list_items({"type": "movie", "subtitle": "missing", "audio_language": "eng"})
        self.assertEqual([item["id"] for item in result["items"]], ["0"])
        self.assertEqual(result["total"], 1)
        # A concrete language excludes series even without a type filter.
        any_type = library.list_items({"audio_language": "eng", "page_size": 20})
        self.assertEqual([item["id"] for item in any_type["items"]], ["0", "1", "3", "6"])
        self.assertEqual(library.list_items({"audio_language": "unknown", "page_size": 20})["total"], 1)
        self.assertEqual(library.list_items({"audio_language": "bogus", "page_size": 20})["total"], 7)
        problem = library.list_items({"subtitle": "problem", "page_size": 20})
        self.assertEqual([item["id"] for item in problem["items"]], ["6"])

    def test_permanent_member_languages_are_separate_filters(self):
        audio = lambda language: [{"Type": "Audio", "Language": language, "IsDefault": True}]
        entries = [(audio(code), "missing_chinese", "", "movie") for code in ("chi", "fra", "rus", "eng", "spa")]
        library = self._filter_library(entries)
        ids = lambda language: [
            item["id"] for item in library.list_items({"audio_language": language, "page_size": 20})["items"]]
        self.assertEqual(ids("zho"), ["0"])
        self.assertEqual(ids("fra"), ["1"])
        self.assertEqual(ids("rus"), ["2"])
        self.assertEqual(ids("eng"), ["3"])
        self.assertEqual(ids("other"), ["4"])

    def test_summary_counts_follow_other_filters_but_not_the_subtitle_filter(self):
        eng = [{"Type": "Audio", "Language": "eng", "IsDefault": True}]
        jpn = [{"Type": "Audio", "Language": "jpn", "IsDefault": True}]
        entries = [
            (eng, "missing_chinese", "", "movie"),
            (eng, "has_chinese_external", "ok", "movie"),
            (jpn, "missing_chinese", "", "movie"),
            (eng, "unknown", "", "movie"),
            (eng, "has_chinese_external", "error", "movie"),
            ([], "missing_chinese", "", "tv"),
        ]
        library = self._filter_library(entries)
        everything = library.summary_counts({"subtitle": "missing"})
        self.assertEqual(everything["counts"], {"all": 6, "missing": 3, "unknown": 1, "problem": 1, "ok": 2})
        english = library.summary_counts({"type": "movie", "audio_language": "eng"})
        self.assertEqual(english["counts"], {"all": 4, "missing": 1, "unknown": 1, "problem": 1, "ok": 2})
        library.media_server.get_type.return_value = None
        with patch("app.library.Config") as config:
            config.return_value.get_config.return_value = {"media_server": "bogus"}
            self.assertEqual(library.summary_counts({})["code"], -1)

    def test_category_chips_follow_yaml_order_and_count_the_current_status(self):
        entries = [
            ([], "missing_chinese", "", "movie", "动画电影"),
            ([], "has_chinese_external", "", "movie", "国产电影"),
            ([], "missing_chinese", "", "movie", "外国电影"),
            ([], "missing_chinese", "", "movie", "外国电影"),
            ([], "unknown", "", "movie", "旧分类"),
            ([], "missing_chinese", "", "tv", "欧美剧"),
            ([], "missing_chinese", "", "movie", ""),
        ]
        library = self._filter_library(entries)
        listed = library.list_items({"page_size": 20})
        # YAML order, names no longer configured last, and no empty chip.
        self.assertEqual(listed["categories"]["movie"], ["国产电影", "外国电影", "动画电影", "旧分类"])
        self.assertEqual(listed["categories"]["tv"], ["欧美剧"])
        self.assertEqual(listed["categories"]["anime"], [])
        missing = library.summary_counts({"subtitle": "missing", "category": "外国电影"})
        # Chips ignore their own filter but follow the status; tabs keep the category.
        self.assertEqual(missing["category_counts"], {"动画电影": 1, "外国电影": 2, "欧美剧": 1})
        self.assertEqual(missing["counts"], {"all": 2, "missing": 2, "unknown": 0, "problem": 0, "ok": 0})
        movies = library.summary_counts({"type": "movie", "subtitle": "bogus"})
        self.assertEqual(movies["category_counts"], {"动画电影": 1, "国产电影": 1, "外国电影": 2, "旧分类": 1})
        self.assertEqual(movies["counts"]["all"], 6)

    def test_library_list_paging_filtering_and_sorting_never_touch_nas(self):
        class _ServerType:
            value = "Jellyfin"

        class _MediaServer:
            @staticmethod
            def get_type():
                return _ServerType()

        row = types.SimpleNamespace(
            ITEM_ID="1", LIBRARY="lib", ITEM_TYPE="Movie", TITLE="Movie",
            ORGIN_TITLE="", YEAR="2024", TMDBID="1", IMDBID="",
            PATH="/nas/raw/Movie.mkv", JSON=json.dumps({"MediaStreams": []})
        )
        history = types.SimpleNamespace(
            ID=1, MODE="link", TYPE="电影", CATEGORY="", TMDBID="1",
            TITLE="Movie", YEAR="2024", SEASON_EPISODE="",
            DEST_PATH="/nas/library", DEST_FILENAME="Movie.mkv"
        )
        library = MediaLibrary.__new__(MediaLibrary)
        library.media_server = _MediaServer()
        library.mediadb = Mock()
        library.mediadb.list_items.return_value = [row]
        library.dbhelper = Mock()
        library.dbhelper.get_transfer_histories_with_dest.return_value = [history]
        library.category = Mock()
        library.category.get_movie_categorys.return_value = []
        library.category.get_tv_categorys.return_value = []
        library.category.get_anime_categorys.return_value = []
        snapshot_path = os.path.normcase(os.path.abspath("/nas/library/Movie.mkv"))
        library.subtitle_status_store = Mock()
        library.subtitle_status_store.list_for_server.return_value = {
            snapshot_path: {
                "media_path": snapshot_path, "media_exists": True,
                "has_external": False, "has_chinese_external": False,
                "source": "audit", "checked_at": "2026-09-18T00:00:00+08:00"
            }
        }
        with patch.object(
                MediaLibrary, "_MediaLibrary__latest_audit_snapshots",
                return_value={"movie": {}, "tv": {}, "anime": {}}
        ), patch("app.library.os.path.isfile", side_effect=AssertionError("NAS stat")), \
                patch("app.library.os.path.isdir", side_effect=AssertionError("NAS stat")), \
                patch("app.library.os.listdir", side_effect=AssertionError("NAS list")), \
                patch("app.library.os.scandir", side_effect=AssertionError("NAS scan")), \
                patch("app.library.subprocess.run", side_effect=AssertionError("ffprobe")):
            for payload in [
                {}, {"page": 2}, {"subtitle": "missing"},
                {"sort_by": "external", "sort_order": "desc"}
            ]:
                result = library.list_items(payload)
                self.assertEqual(result["code"], 0)

        item = library.list_items({})["items"][0]
        self.assertEqual(item["subtitle_status_source"], "audit")
        self.assertTrue(item["subtitle_status_checked_at"])

    def test_filename_fallback_cost_for_unlinked_movies_is_bounded_by_history_size(self):
        library = MediaLibrary.__new__(MediaLibrary)
        library.category = self._AuditCategory()
        library.media_server = Mock()
        library.media_server.get_type.return_value = types.SimpleNamespace(value='emby')
        library.mediadb, library.dbhelper = Mock(), Mock()
        library.dbhelper.transfer_history_revision = object()
        count = 100
        library.mediadb.list_items.return_value = [
            types.SimpleNamespace(ITEM_ID=str(i), ITEM_TYPE='Movie', LIBRARY='lib', TITLE=f'Film {i}',
                                  ORGIN_TITLE='', TMDBID=str(i), IMDBID='', YEAR='2024',
                                  PATH=f'/server/Film{i}.mkv', JSON='{}') for i in range(count)]
        reads = []
        class History(types.SimpleNamespace):
            @property
            def DEST_FILENAME(self):
                reads.append(self.ID)
                return f'Unrelated{self.ID}.mkv'
        library.dbhelper.get_transfer_histories_with_dest.return_value = [
            History(ID=i, TMDBID=count + i, TITLE=f'Other {i}', TYPE='电影') for i in range(count)]
        first = library.list_items({'page': 1, 'page_size': 18})
        self.assertEqual(first['total'], count)
        self.assertFalse(any(item['linked'] for item in first['items']))
        self.assertLessEqual(len(reads), count)
        reads.clear()
        second = library.list_items({'page': 2, 'page_size': 18})
        self.assertEqual(second['items'][0]['id'], '18')
        self.assertEqual(reads, [])
        library.dbhelper.get_transfer_histories_with_dest.assert_called_once()

    def test_default_page_targets_24_paths_but_subtitle_filter_targets_candidates(self):
        class _ServerType:
            value = "Jellyfin"

        rows = []
        histories = []
        for index in range(30):
            rows.append(types.SimpleNamespace(
                ITEM_ID=str(index), LIBRARY="lib", ITEM_TYPE="Movie",
                TITLE="Movie %02d" % index, ORGIN_TITLE="", YEAR="2024",
                TMDBID=str(index), IMDBID="", PATH="/server/%02d.mkv" % index,
                JSON=json.dumps({"MediaStreams": []})
            ))
            histories.append(types.SimpleNamespace(
                ID=index, MODE="link", TYPE="电影", CATEGORY="", TMDBID=str(index),
                TITLE="Movie %02d" % index, YEAR="2024", SEASON_EPISODE="",
                DEST_PATH="/nas/library", DEST_FILENAME="%02d.mkv" % index
            ))
        library = MediaLibrary.__new__(MediaLibrary)
        library.media_server = Mock()
        library.media_server.get_type.return_value = _ServerType()
        library.mediadb = Mock()
        library.mediadb.list_items.return_value = rows
        library.dbhelper = Mock()
        library.dbhelper.get_transfer_histories_with_dest.return_value = histories
        library.category = Mock()
        library.category.get_movie_categorys.return_value = []
        library.category.get_tv_categorys.return_value = []
        library.category.get_anime_categorys.return_value = []
        library.subtitle_status_store = Mock()
        library.subtitle_status_store.list_for_paths.return_value = {}
        empty_audit = {"movie": {}, "tv": {}, "anime": {}}

        with patch.object(
                MediaLibrary, "_MediaLibrary__latest_audit_snapshots",
                return_value=empty_audit
        ) as audit_query, patch("app.library.os.path.isfile",
                                side_effect=AssertionError("NAS stat")), \
                patch("app.library.subprocess.run", side_effect=AssertionError("ffprobe")):
            default_result = library.list_items({})
            default_status_paths = library.subtitle_status_store.list_for_paths.call_args.args[1]
            default_audit_paths = audit_query.call_args.args[1]
            library.subtitle_status_store.list_for_paths.reset_mock()
            audit_query.reset_mock()
            filtered_result = library.list_items({"subtitle": "missing"})
            filtered_status_paths = library.subtitle_status_store.list_for_paths.call_args.args[1]

        self.assertEqual(len(default_result["items"]), 24)
        self.assertEqual(len(default_status_paths), 24)
        self.assertEqual(len(default_audit_paths), 24)
        self.assertEqual(filtered_result["total"], 0)
        self.assertEqual(len(filtered_status_paths), 30)

    def test_local_poster_prefers_poster_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_dir = os.path.join(tmpdir, "Movie")
            os.makedirs(media_dir)
            poster = os.path.join(media_dir, "poster.jpg")
            open(poster, "wb").close()

            self.assertEqual(MediaLibrary._MediaLibrary__find_local_poster(media_dir), poster)

    def test_local_poster_fallback_uses_targeted_database_queries_and_caches_miss(self):
        class _ServerType:
            value = "Jellyfin"

        with tempfile.TemporaryDirectory() as tmpdir:
            row = types.SimpleNamespace(
                ITEM_ID="poster-item", LIBRARY="lib", ITEM_TYPE="Movie",
                TITLE="Movie", ORGIN_TITLE="", YEAR="2024", TMDBID="10",
                IMDBID="", PATH="/server/Movie.mkv", JSON="{}"
            )
            history = types.SimpleNamespace(
                ID=1, TYPE="电影", CATEGORY="", TMDBID="10", TITLE="Movie",
                YEAR="2024", DEST_PATH=tmpdir, DEST_FILENAME="Movie.mkv",
                SEASON_EPISODE=""
            )
            library = MediaLibrary.__new__(MediaLibrary)
            library.media_server = Mock()
            library.media_server.get_type.return_value = _ServerType()
            library.mediadb = Mock()
            library.mediadb.find_items.return_value = [row]
            library.dbhelper = Mock()
            library.dbhelper.get_transfer_histories_for_media.return_value = [history]
            library.category = Mock()
            library.category.get_movie_categorys.return_value = []
            MediaLibrary._poster_cache.clear()

            self.assertEqual(library.get_local_poster_file("poster-item"), "")
            self.assertEqual(library.get_local_poster_file("poster-item"), "")

            library.mediadb.find_items.assert_called_once()
            library.dbhelper.get_transfer_histories_for_media.assert_called_once()

    def test_targeted_status_refresh_passes_resource_guards_and_propagates_db_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_file = os.path.join(tmpdir, "Movie.mkv")
            subtitle_file = os.path.join(tmpdir, "Movie.zh-CN.srt")
            open(media_file, "wb").close()
            open(subtitle_file, "w").close()
            cancel_check = Mock(return_value=False)
            heavy_operation = Mock()
            inspected = [{"path": subtitle_file, "status": "ok"}]

            with patch.object(
                    SubtitleHealth, "inspect_media_subtitles", return_value=inspected
            ) as inspect, patch.object(
                    MediaLibrary, "_MediaLibrary__load_subtitle_audit_store",
                    return_value={"latest": {}, "history": []}
            ), patch.object(
                    MediaLibrary, "_MediaLibrary__write_subtitle_audit_store"
            ), patch(
                    "app.library.SubtitleMediaStatusStore.upsert_many",
                    side_effect=RuntimeError("sqlite locked")
            ):
                with self.assertRaisesRegex(RuntimeError, "sqlite locked"):
                    MediaLibrary.update_external_subtitle_audit_status(
                        media_file, "jellyfin",
                        cancel_check=cancel_check,
                        probe_timeout_seconds=7,
                        heavy_operation=heavy_operation
                    )

            self.assertEqual(inspect.call_args.kwargs["cancel_check"], cancel_check)
            self.assertEqual(inspect.call_args.kwargs["probe_timeout_seconds"], 7)
            self.assertEqual(inspect.call_args.kwargs["heavy_operation"], heavy_operation)


class SubtitleLowIoTest(TestCase):
    def test_external_subtitle_listing_is_streamed_and_bounded(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            open(movie, "wb").close()
            for index in range(6):
                open(os.path.join(tmpdir, "Movie.%02d.srt" % index), "wb").close()

            with patch(
                    "app.helper.subtitle_health.os.listdir",
                    side_effect=AssertionError("bounded listing must use streaming scandir")
            ):
                subtitles = SubtitleHealth.list_external_subtitles(
                    movie, max_results=2
                )
                canceled = SubtitleHealth.list_external_subtitles(
                    movie, max_results=2, cancel_check=lambda: True
                )

        self.assertEqual(len(subtitles), 2)
        self.assertEqual(canceled, [])

    def test_text_validation_never_starts_ffprobe(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            subtitle = os.path.join(tmpdir, "Movie.zh-CN.srt")
            with open(subtitle, "w", encoding="utf-8") as file_obj:
                file_obj.write("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
            with patch("app.helper.subtitle_health.shutil.which", return_value="ffprobe"), \
                    patch("app.helper.subtitle_health.subprocess.Popen",
                          side_effect=AssertionError("text validation must stay local")):
                result = SubtitleHealth.validate_subtitle(subtitle)
        self.assertTrue(result["valid"])
        self.assertEqual(result["message"], "本地字幕结构检查通过")

    def test_linked_audit_enumerates_shared_directory_once_without_walk(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_files = []
            for name in ["One", "Two"]:
                media_file = os.path.join(tmpdir, "%s.mkv" % name)
                subtitle = os.path.join(tmpdir, "%s.zh-CN.srt" % name)
                open(media_file, "wb").close()
                with open(subtitle, "w", encoding="utf-8") as file_obj:
                    file_obj.write("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
                media_files.append(media_file)
            real_scandir = os.scandir
            with patch("app.helper.subtitle_health.os.walk",
                       side_effect=AssertionError("linked audit must not walk")), \
                    patch("app.helper.subtitle_health.os.listdir",
                          side_effect=AssertionError("linked audit must stream scandir")), \
                    patch("app.helper.subtitle_health.os.scandir", wraps=real_scandir) as scandir, \
                    patch.object(SubtitleHealth, "_ffprobe_version", "test"):
                result = SubtitleHealth.audit_linked_media(media_files, "jellyfin")
        self.assertEqual(scandir.call_count, 1)
        self.assertEqual(result["summary"]["total"], 2)
        self.assertEqual(result["metrics"]["directories"], 1)
        self.assertEqual(len(result["media_snapshots"]), 2)
        self.assertTrue(all(
            snapshot["has_chinese_external"]
            for snapshot in result["media_snapshots"]
        ))

    def test_linked_audit_snapshots_media_without_external_subtitles(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_file = os.path.join(tmpdir, "Movie.mkv")
            open(media_file, "wb").close()

            result = SubtitleHealth.audit_linked_media([media_file], "jellyfin")

        self.assertEqual(result["summary"]["total"], 0)
        self.assertEqual(len(result["media_snapshots"]), 1)
        snapshot = result["media_snapshots"][0]
        self.assertTrue(snapshot["media_exists"])
        self.assertFalse(snapshot["has_external"])
        self.assertEqual(snapshot["status"], "external_checked")

    def test_partial_linked_audit_does_not_publish_false_chinese_negative(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_file = os.path.join(tmpdir, "Movie.mkv")
            english = os.path.join(tmpdir, "Movie.eng.srt")
            chinese = os.path.join(tmpdir, "Movie.zh-CN.srt")
            open(media_file, "wb").close()
            for subtitle in (english, chinese):
                with open(subtitle, "w", encoding="utf-8") as file_obj:
                    file_obj.write("1\n00:00:01,000 --> 00:00:02,000\nText\n")

            real_scandir = os.scandir

            class OrderedEntries:
                def __enter__(self):
                    entries = list(real_scandir(tmpdir))
                    return iter(sorted(entries, key=lambda entry: entry.name))

                def __exit__(self, *_args):
                    return False

            with patch("app.helper.subtitle_health.os.scandir",
                       return_value=OrderedEntries()), patch.object(
                           SubtitleHealth, "_ffprobe_version", "test"):
                result = SubtitleHealth.audit_linked_media(
                    [media_file], "jellyfin", subtitle_limit=1
                )

        self.assertTrue(result["partial"])
        self.assertEqual(result["stop_reason"], "subtitle_limit")
        self.assertEqual(result["media_snapshots"], [])
        status = MediaLibrary._MediaLibrary__status_from_snapshot(
            None, [], streams_known=True
        )
        self.assertEqual(status["status"], "unknown")

    def test_scan_errors_after_report_limit_do_not_publish_negative_snapshot(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            noisy_media = []
            for index in range(100):
                directory = os.path.join(tmpdir, "noisy-%03d" % index)
                os.makedirs(directory)
                media_file = os.path.join(directory, "Movie.mkv")
                open(media_file, "wb").close()
                noisy_media.append(media_file)

            healthy_directory = os.path.join(tmpdir, "healthy")
            os.makedirs(healthy_directory)
            healthy_media = os.path.join(healthy_directory, "Movie.mkv")
            open(healthy_media, "wb").close()

            class BrokenEntry:
                name = "Movie.zh-CN.srt"
                path = os.path.join(healthy_directory, name)

                @staticmethod
                def is_symlink():
                    return False

                @staticmethod
                def is_file(follow_symlinks=False):
                    raise OSError("permission denied")

            class BrokenDirectory:
                def __enter__(self):
                    return iter([BrokenEntry()])

                def __exit__(self, *_args):
                    return False

            def scandir(path):
                if os.path.normpath(path) == os.path.normpath(healthy_directory):
                    return BrokenDirectory()
                raise OSError("permission denied")

            with patch("app.helper.subtitle_health.os.scandir", side_effect=scandir):
                result = SubtitleHealth.audit_linked_media(
                    noisy_media + [healthy_media], "jellyfin"
                )

        self.assertEqual(len(result["scan_errors"]), 100)
        self.assertEqual(result["media_snapshots"], [])

    def test_linked_audit_keeps_explicit_media_symlink_lexical_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_file = os.path.join(tmpdir, "Movie.mkv")
            subtitle = os.path.join(tmpdir, "Movie.zh-CN.srt")
            open(media_file, "wb").close()
            with open(subtitle, "w", encoding="utf-8") as file_obj:
                file_obj.write("1\n00:00:01,000 --> 00:00:02,000\nHello\n")

            def is_link(path):
                return os.path.normcase(os.path.abspath(path)) \
                    == os.path.normcase(os.path.abspath(media_file))

            with patch(
                    "app.helper.subtitle_health.os.path.islink",
                    side_effect=is_link), patch.object(
                        SubtitleHealth, "_ffprobe_version", "test"):
                result = SubtitleHealth.audit_linked_media(
                    [media_file], "jellyfin"
                )

        self.assertEqual(result["summary"]["total"], 1)
        self.assertEqual(result["metrics"]["directories"], 1)

    def test_linked_audit_keeps_only_a_bounded_root_sample(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_files = []
            for index in range(SubtitleHealth._audit_root_sample_limit + 5):
                media_dir = os.path.join(tmpdir, "dir-%02d" % index)
                os.makedirs(media_dir)
                media_file = os.path.join(media_dir, "Movie.mkv")
                open(media_file, "wb").close()
                media_files.append(media_file)

            result = SubtitleHealth.audit_linked_media(media_files, "jellyfin")

        self.assertEqual(result["root_count"], len(media_files))
        self.assertEqual(
            len(result["root_sample"]),
            SubtitleHealth._audit_root_sample_limit
        )
        self.assertEqual(result["roots"], result["root_sample"])

    def test_deep_audit_prunes_nas_system_directories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            movie = os.path.join(tmpdir, "Movie.mkv")
            subtitle = os.path.join(tmpdir, "Movie.zh-CN.srt")
            system_dir = os.path.join(tmpdir, "@eaDir")
            os.makedirs(system_dir)
            open(movie, "wb").close()
            with open(subtitle, "w", encoding="utf-8") as file_obj:
                file_obj.write("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
            with open(os.path.join(system_dir, "Hidden.srt"), "w", encoding="utf-8") as file_obj:
                file_obj.write("invalid")
            with patch.object(SubtitleHealth, "_ffprobe_version", "test"):
                result = SubtitleHealth.audit_roots([tmpdir], "emby")
        self.assertEqual(result["summary"]["total"], 1)
        self.assertEqual(result["metrics"]["directories"], 1)
        self.assertEqual(result["roots"], [tmpdir])
        self.assertEqual(result["root_count"], 1)

    def test_audit_ui_prioritizes_all_incomplete_coverage_reasons(self):
        root_path = os.path.dirname(os.path.dirname(__file__))
        javascript_path = os.path.join(
            root_path, "web", "static", "js", "media-library.js"
        )
        with open(javascript_path, "r", encoding="utf-8") as file_obj:
            source = file_obj.read()

        self.assertIn("function library_subtitle_audit_incomplete_reason", source)
        self.assertIn('task.status === "partial"', source)
        self.assertIn("record.partial === true", source)
        self.assertIn("record.coverage_complete === false", source)
        for stop_reason in [
                "time_limit", "subtitle_limit", "candidate_limit",
                "directory_limit", "media_limit", "scan_error",
                "inaccessible", "canceled", "interrupted"]:
            self.assertIn("%s:" % stop_reason, source)
        self.assertIn("本次检测未完整覆盖全部目标", source)
        self.assertIn("已检测范围内未发现问题", source)

    def test_transfer_history_id_is_not_exposed_as_episode_server_id(self):
        history = types.SimpleNamespace(
            ID=999, DEST_PATH="/media/show", DEST_FILENAME="Show.S01E01.mkv",
            SEASON_EPISODE="S01E01", TITLE="Show"
        )
        server_episode = {
            "id": "episode-real", "series_id": "series-real",
            "season": 1, "episode": 1, "path": "/media/show/Show.S01E01.mkv"
        }
        library = MediaLibrary.__new__(MediaLibrary)
        items = library._MediaLibrary__series_history_items(
            [history], [server_episode], "series-real", "library-real"
        )
        self.assertEqual(items[0]["id"], "episode-real")
        self.assertEqual(items[0]["server_item_id"], "episode-real")
        self.assertEqual(items[0]["history_id"], 999)

    def test_refresh_context_rejects_spoofed_movie_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "Movie.mkv")
            open(target, "wb").close()
            row = types.SimpleNamespace(
                ITEM_ID="movie-real", LIBRARY="library-real", ITEM_TYPE="Movie",
                TITLE="Movie", YEAR="2024", TMDBID="123", PATH="/source/Movie.mkv"
            )
            history = types.SimpleNamespace(
                ID=1, TYPE="电影", TMDBID=123, TITLE="Movie", YEAR="2024",
                DEST_PATH=tmpdir, DEST_FILENAME="Movie.mkv"
            )
            library = MediaLibrary.__new__(MediaLibrary)
            library.mediadb = types.SimpleNamespace(list_items=lambda server_type=None: [row])
            library.dbhelper = types.SimpleNamespace(
                get_transfer_histories_with_dest=lambda: [history]
            )
            library.media_server = types.SimpleNamespace(get_episodes=lambda _item_id: [])
            result = library.validate_subtitle_refresh_context(
                target, "jellyfin", server_item_id="spoofed"
            )
        self.assertFalse(result["valid"])
        self.assertIn("不匹配", result["reason"])

    def test_emby_item_refresh_falls_back_only_to_parent(self):
        from app.mediaserver.client.emby import Emby

        client = Emby.__new__(Emby)
        with patch.object(
                Emby, "_Emby__refresh_emby_library_by_id", side_effect=[False, True]
        ) as refresh_item, patch.object(
                Emby, "refresh_root_library",
                side_effect=AssertionError("target refresh must not refresh root")
        ):
            result = client.refresh_subtitle_target(
                server_item_id="episode", parent_server_item_id="series"
            )
        self.assertEqual(result["status"], "refreshed")
        self.assertEqual(result["scope"], "parent")
        self.assertEqual(refresh_item.call_count, 2)

    def test_jellyfin_item_refresh_falls_back_only_to_parent(self):
        from app.mediaserver.client.jellyfin import Jellyfin

        client = Jellyfin.__new__(Jellyfin)
        with patch.object(
                Jellyfin, "_Jellyfin__refresh_jellyfin_item_by_id",
                side_effect=[False, True]
        ) as refresh_item, patch.object(
                Jellyfin, "refresh_root_library",
                side_effect=AssertionError("target refresh must not refresh root")
        ):
            result = client.refresh_subtitle_target(
                server_item_id="episode", parent_server_item_id="series"
            )
        self.assertEqual(result["status"], "refreshed")
        self.assertEqual(result["scope"], "parent")
        self.assertEqual(refresh_item.call_count, 2)

    def test_plex_refresh_uses_validated_section_parent_path(self):
        if "plexapi" not in sys.modules:
            plexapi_stub = types.ModuleType("plexapi")
            myplex_stub = types.ModuleType("plexapi.myplex")
            server_stub = types.ModuleType("plexapi.server")
            myplex_stub.MyPlexAccount = object
            server_stub.PlexServer = object
            sys.modules["plexapi"] = plexapi_stub
            sys.modules["plexapi.myplex"] = myplex_stub
            sys.modules["plexapi.server"] = server_stub
        from app.mediaserver.client.plex import Plex

        with tempfile.TemporaryDirectory() as tmpdir:
            media_dir = os.path.join(tmpdir, "Movie")
            os.makedirs(media_dir)
            media_file = os.path.join(media_dir, "Movie.mkv")
            open(media_file, "wb").close()
            updates = []
            section = types.SimpleNamespace(
                locations=[os.path.join(tmpdir, "incompatible"), tmpdir],
                update=lambda path=None: updates.append(path)
            )
            plex_library = types.SimpleNamespace(
                sectionByID=lambda section_id: section if section_id == "7" else None
            )
            client = Plex.__new__(Plex)
            client._plex = types.SimpleNamespace(library=plex_library)

            real_commonpath = os.path.commonpath
            calls = [0]

            def cross_volume_once(paths):
                calls[0] += 1
                if calls[0] == 1:
                    raise ValueError("Paths don't have the same drive")
                return real_commonpath(paths)

            with patch(
                    "app.mediaserver.client.plex.os.path.commonpath",
                    side_effect=cross_volume_once):
                result = client.refresh_subtitle_target(
                    library_id="7", media_path=media_file
                )

        self.assertEqual(result["status"], "refreshed")
        self.assertEqual(result["scope"], "path")
        self.assertEqual(updates, [media_dir])
