"""Regression tests for opt-in verified automatic recognition. No live providers."""
import copy
import inspect
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.media.media import Media
from app.media.meta import release_guard as guard
from app.media.meta.llm_parser import LLMMetaParser
from app.utils.llm_client import LLMClient
from app.utils.types import MediaType, RmtMode
from config import Config


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.rule = dict(match=r"Example Act II S0?2", type="anime", tmdb_id=22,
                         year=2013, source_season=2, season=4, first=1, last=25)
        self.settings = dict(enabled=True, rules=[self.rule])
        self.enterContext(patch.dict(Config().get_config(), {"media": {"recognition_guard": self.settings}}))
        self.parser = LLMMetaParser()
        self.enterContext(patch.dict(self.parser.__dict__, {"_enabled": True, "_mode": "balanced",
                                                            "_parse_cache": {}}))
        self.client = Mock()
        self.enterContext(patch.object(self.parser, "_LLMMetaParser__get_client", return_value=self.client))
        self.media = Media()
        self.enterContext(patch.object(self.media, "tmdb", True))
        self.cache = self.enterContext(patch.object(self.media, "meta", Mock()))
        self.lookup = self.enterContext(patch.object(self.media, "_Media__search_media_info", return_value=None))
        self.info = dict(id=22, name="Example", original_name="Example", first_air_date="2013-10-06",
                         media_type=MediaType.TV, genre_ids=[16], seasons=[dict(season_number=n, episode_count=25)
                                                                         for n in range(1, 5)])
        self.detail = dict(season_number=4, episodes=[dict(episode_number=i, season_number=4, show_id=22)
                                                     for i in range(1, 26)])
        self.fetch = self.enterContext(patch.object(self.media, "get_tmdb_info",
                                                     side_effect=lambda *a, **k: copy.deepcopy(self.info)))
        self.season = self.enterContext(patch.object(self.media, "get_tmdb_tv_season_detail",
                                                      side_effect=lambda *a, **k: copy.deepcopy(self.detail)))
        self.temp = self.enterContext(tempfile.TemporaryDirectory())

    def file(self, name, context=None, **kwargs):
        path = Path(self.temp, name)
        path.touch()
        return self.media.get_media_info_on_files([str(path)], download_context=context, **kwargs)[str(path)]

    def assert_pending(self, item):
        self.assertTrue(item.skip_reason)
        self.assertFalse(item.tmdb_info)
        self.assertFalse(item.tmdb_id)

    def test_release_rule_precedes_model_and_does_not_poison_cache(self):
        for enabled in [False, True]:
            with self.subTest(enabled=enabled):
                self.parser._enabled = enabled
                result = self.media.get_media_info("[Team] Example Act II S2 - 25 [WebRip]")
                self.assertEqual((22, MediaType.ANIME, [4], [25]),
                                 (result.tmdb_id, result.type, result.get_season_list(), result.get_episode_list()))
                self.assertEqual("release_rule", result.note["recognition_path"])
        self.lookup.assert_not_called()
        self.client.complete_text.assert_not_called()
        self.assertEqual([], self.cache.mock_calls)

    def test_ordinal_is_not_assumed_to_be_provider_season(self):
        result = self.file("[Team] Example Act II S2 - 12 [1080p].mkv",
                           dict(tmdb_info=self.info, numbering="tmdb", seasons=[4], episodes=[12]))
        self.assertEqual([4], result.get_season_list())
        self.assertEqual([12], result.get_episode_list())

    def test_reject_wrong_download_despite_valid_target(self):
        for edit in ({"seasons": [3]}, {"episodes": [14]}, {"tmdb_info": dict(self.info, id=99)},
                     {"tmdb_info": dict(self.info, media_type=MediaType.MOVIE)}, {"special_target": {"episode": 3}},
                     {"episodes": [True]}, {"numbering": "unspecified"}):
            with self.subTest(edit=edit):
                ctx = dict(tmdb_info=self.info, numbering="tmdb", seasons=[4], episodes=[13])
                ctx.update(edit)
                self.assert_pending(self.file("Example Act II S2 - 13.mkv", ctx))

    def test_release_numbering_is_not_formal_numbering(self):
        ctx = dict(tmdb_info=self.info, numbering="release", seasons=[2], episodes=[13])
        self.assertEqual([4], self.file("Example Act II S2 - 13.mkv", ctx).get_season_list())
        ctx.pop("numbering")
        self.assert_pending(self.file("Example Act II S2 - 13.mkv", ctx))

    def test_legacy_may_only_pass_with_compatible_numbering(self):
        self.rule.update(match="Example", source_season=4)
        ctx = dict(tmdb_info=self.info, seasons=[4], episodes=[8])
        self.assertEqual([8], self.file("Example S04E08.mkv", ctx).get_episode_list())
        ctx["episodes"] = [3]
        self.assert_pending(self.file("Example S04E08.mkv", ctx))

    def test_no_inheritance_of_pack_number(self):
        ctx = dict(tmdb_info=self.info, numbering="tmdb", seasons=[4], episodes=[2])
        self.assert_pending(self.file("[Group] Example Act II S2.mkv", ctx))
        self.client.complete_text.assert_not_called()

    def test_approved_range_preserves_all_members(self):
        self.rule.update(match="Example", source_season=4, first=28, last=52, offset=-27)
        info = self.media.get_media_info("Example [43-49Fin][1080p]")
        self.assertEqual(list(range(16, 23)), info.get_episode_list())
        self.detail["episodes"].pop(18)
        self.assert_pending(self.media.get_media_info("Example [43-49Fin][1080p]"))

    def test_title_year_genre_and_type_are_verified(self):
        for delta in ({"first_air_date": "2025-04-02"}, {"genre_ids": []},
                      {"media_type": MediaType.MOVIE}, {"id": 23}, {"seasons": []}):
            with self.subTest(delta=delta), patch.dict(self.info, delta):
                self.assert_pending(self.media.get_media_info("Example Act II S2 - 07"))
        self.assert_pending(self.media.get_media_info("Example Act II S2 - 07", mtype=MediaType.MOVIE))

    def test_reject_ambiguous_or_inconsistent_provider_records(self):
        for delta in ({"show_id": 99}, {"season_number": 3}, {"episode_number": 1},
                      {"episode_number": True}, {"episode_number": None}):
            with self.subTest(delta=delta), patch.dict(self.detail["episodes"][5], delta):
                self.assert_pending(self.media.get_media_info("Example Act II S2 - 06"))
        self.detail["season_number"] = 2
        self.assert_pending(self.media.get_media_info("Example Act II S2 - 06"))

    def test_invalid_rules_stop_instead_of_falling_through(self):
        for delta in ({"match": "["}, {"match": ".*"}, {"match": ["oops"]}, {"tmdb_id": True},
                      {"first": 26}, {"season": 0}, {"last": "25"}, {"year": None}, {"sorce_season": 2}):
            with self.subTest(delta=delta), patch.dict(self.rule, delta):
                self.assert_pending(self.media.get_media_info("Example Act II S2 - 07"))
        self.settings["rules"].append(copy.deepcopy(self.rule))
        self.assert_pending(self.media.get_media_info("Example Act II S2 - 07"))
        self.client.complete_text.assert_not_called()

    def test_too_long_or_out_of_range_does_not_publish(self):
        self.assert_pending(self.media.get_media_info("Example Act II S2 - 26"))
        self.assert_pending(self.media.get_media_info("Example Act II S2 - 01" + "x" * 4010))
        self.fetch.assert_not_called()

    def test_no_special_or_fractional_override(self):
        self.parser._enabled = False
        with patch.object(self.media, "_recognize_guarded", side_effect=AssertionError("ordinary path")) as resolver:
            for name in ("Example Act II S2 - 13.5.mkv", "Example Act II S2 OVA 01.mkv"):
                meta = self.file(name, tmdb_info=self.info)
                self.assertTrue(meta.skip_reason or meta.note.get("special_episode")
                                or meta.note.get("fractional_episode"))
            resolver.assert_not_called()

    def test_explicit_manual_target_takes_precedence(self):
        self.parser._enabled = False
        explicit = dict(self.info, id=99)
        meta = self.file("Example Act II S2 - 13.mkv", tmdb_info=explicit, season=2)
        self.assertEqual((99, [2]), (meta.tmdb_id, meta.get_season_list()))
        self.fetch.assert_not_called()

    def test_strong_title_cannot_be_ignored_for_convenient_existing_season(self):
        self.settings["rules"] = []
        self.lookup.return_value = dict(self.info, name="Unrelated", original_name="Unrelated")
        self.assert_pending(self.media.get_media_info("Example S04E03"))
        self.client.complete_text.assert_not_called()

    def test_rules_need_no_model_in_hybrid_mode(self):
        self.settings["rules"] = []
        self.lookup.return_value = self.info
        meta = self.media.get_media_info("Example S04E02")
        self.assertEqual("rules", meta.note["recognition_path"])
        self.client.complete_text.assert_not_called()

    def test_model_fallback_is_checked_against_the_same_source(self):
        self.settings["rules"] = []
        self.lookup.side_effect = [None, self.info]
        result = dict(type=MediaType.TV, en_name="Example", begin_season=4, begin_episode=12)
        with patch.object(self.parser, "parse", return_value=result) as call:
            meta = self.media.get_media_info("Example S04E11")
            self.assertFalse(meta.skip_reason)
            self.assertEqual([11], meta.get_episode_list())
            call.assert_called_once()

    def test_rule_does_not_resolve_unlabelled_episodes(self):
        self.settings["rules"] = []
        self.parser._enabled = False
        self.assert_pending(self.media.get_media_info("Unknown S02E02"))
        self.client.complete_text.assert_not_called()

    def test_revision_note_is_not_a_single_episode(self):
        self.settings["rules"] = []
        self.lookup.return_value = self.info
        self.assert_pending(self.media.get_media_info("Example S04 [WebRip]（修正第七集字幕）"))

    def test_movie_year_and_explicit_number_conflicts(self):
        self.settings["rules"] = [dict(match="Story", type="movie", year=2002, tmdb_id=23)]
        self.info.update(id=23, title="Story", media_type=MediaType.MOVIE, release_date="2002-01-01")
        result = self.file("Story.2002.1080p.mkv")
        self.assertEqual(23, result.tmdb_id)
        for name in ("Story.2001.1080p.mkv", "Story.S01E03.mkv", "Story [04].mkv"):
            self.assert_pending(self.file(name))

    def test_status_does_not_include_provider_exception(self):
        self.fetch.side_effect = RuntimeError("private-provider-message")
        item = self.media.get_media_info("Example Act II S2 - 12")
        self.assert_pending(item)
        self.assertNotIn("private-provider-message", item.skip_reason)


    def test_named_season_overrides_only_default_when_unambiguous(self):
        self.settings["rules"] = []
        self.info["seasons"][-1]["name"] = "Winter Tournament"
        self.lookup.return_value = self.info
        ok = self.media.get_media_info("Example Winter Tournament - 03 [1080p]")
        self.assertEqual((22, [4], [3]), (ok.tmdb_id, ok.get_season_list(), ok.get_episode_list()))
        self.info["seasons"][-2]["name"] = "Winter Tournament"
        self.assert_pending(self.media.get_media_info("Example Winter Tournament - 03 [1080p]"))

    def test_year_after_episode_title_must_match_episode(self):
        self.settings["rules"] = []
        self.lookup.return_value = self.info
        self.detail["episodes"][2]["air_date"] = "2026-04-01"
        ok = self.media.get_media_info("Example.S04E03.Airport.2026.1080p.mkv")
        self.assertEqual([3], ok.get_episode_list())
        self.assertEqual("2026", ok.note.get("episode_air_year"))
        self.assert_pending(self.media.get_media_info("Example.S04E03.Airport.2025.1080p.mkv"))

    def test_season_suffix_is_not_following_episode(self):
        self.assertEqual((3, 2, 2), guard.numbering("Example 3rd Season - 02 [WebRip]"))
        self.assertEqual((3, 2, 2), guard.numbering("Example.S03E02.1080p.mkv"))

    def test_mixed_special_pack_cannot_shrink_to_last_episode(self):
        self.assert_pending(self.media.get_media_info("Example Act II S2 [13-25+SP 精校合集]"))
        self.assertEqual((None, 13, 24), guard.numbering("Example [13-24 精校合集]"))

    def test_whole_pack_does_not_supply_a_missing_file_number(self):
        self.rule["allow_pack"] = True
        title = "Example Act II S2 [BDRip]"
        self.assertEqual([4], self.media.get_media_info(title).get_season_list())
        self.assert_pending(self.file(title + ".mkv"))

    def test_cross_work_year_mismatch_does_not_leave_partial_output(self):
        self.settings["rules"] = []
        self.parser._enabled = False
        with patch.dict(self.info, first_air_date=None):
            self.lookup.return_value = self.info
            self.assert_pending(self.media.get_media_info("Example.S04E05"))

    def test_qb_partial_download_uses_formal_numbers_and_skips_nonmedia(self):
        from app.downloader import Downloader
        from app.utils.types import DownloaderType
        loader = object.__new__(inspect.getclosurevars(Downloader).nonlocals["cls"])
        loader.media = self.media
        self.parser._enabled = False
        self.rule.update(first=28, last=52, offset=-27)
        pack = self.media.get_media_info("Example Act II S2 [28-52 合集]")
        client = Mock()
        client.get_files.return_value = [
            {"index": 0, "name": "Pack/Example Act II S2 - 43.MKV"},
            {"index": 1, "name": "Pack/Example Act II S2 - 44.mkv"},
            {"index": 2, "name": "Pack/Example Act II S2 - 43.ass"},
        ]
        with patch.object(loader, "_Downloader__get_client", return_value=client):
            self.assertEqual([16], loader.set_files_status("task", [16], DownloaderType.QB, media_info=pack))
            client.set_files.assert_called_once_with(torrent_hash="task", file_ids=[1], priority=0)
            client.reset_mock()
            self.assertEqual([], loader.set_files_status("task", [16, 18], DownloaderType.QB, media_info=pack))
            client.set_files.assert_not_called()
        self.client.complete_text.assert_not_called()

    def test_transmission_partial_selection_does_not_write_priorities(self):
        from types import SimpleNamespace
        from app.downloader import Downloader
        from app.utils.types import DownloaderType
        loader = object.__new__(inspect.getclosurevars(Downloader).nonlocals["cls"])
        loader.media = self.media
        pack = self.media.get_media_info("Example Act II S2 [01-03 合集]")
        client = Mock()
        client.get_files.return_value = [SimpleNamespace(name="Example Act II S2 - 01.mkv")]
        with patch.object(loader, "_Downloader__get_client", return_value=client):
            self.assertEqual([], loader.set_files_status("task", [1, 2], DownloaderType.TR, media_info=pack))
        client.set_files.assert_not_called()

    def test_read_only_lookup_cannot_trigger_model(self):
        with patch.object(self.parser, "parse") as parse:
            self.assert_pending(self.media.get_media_info("Unknown S01E02", use_llm=False))
            parse.assert_not_called()

    def test_indexer_filters_on_verified_season(self):
        import datetime
        from types import SimpleNamespace
        from app.indexer.client._base import _IIndexClient
        from app.filter import Filter
        self.parser._enabled = False
        client = SimpleNamespace(media=self.media, filter=Mock(), progress=Mock(),
                                 _reverse_title_sites=[], index_type="Offline")
        client.filter.check_torrent_filter.return_value = True, 0, ""
        client.filter.is_torrent_match_sey.side_effect = Filter().is_torrent_match_sey
        result = _IIndexClient.filter_search_results(
            client, [{"title": "Example Act II S2 - 12 [1080p]", "enclosure": "offline"}],
            0, SimpleNamespace(id="offline", name="Offline", public=False),
            {"season": 4, "episode": 12}, None, datetime.datetime.now())
        self.assertEqual(1, len(result))
        self.assertEqual([4], result[0].get_season_list())


class ReleaseSyntaxTest(unittest.TestCase):
    def test_mixed_and_discrete_ranges_are_rejected(self):
        for text in ("Title S01E03 S02E04", "Title S01E03 [04]", "Title S01E03E05",
                     "Title S02 [03] [04]", "Title S02 S03 [07]"):
            with self.subTest(text=text), self.assertRaises(guard.Unconfirmed):
                guard.numbering(text)

    def test_keeps_versions_and_absolute_numbers(self):
        for title, outcome in (("Show - 1199 [HD]", (None, 1199, 1199)),
                               ("Example [01-13Fin]", (None, 1, 13)),
                               ("Example [08v2]", (None, 8, 8)),
                               ("Title S03E05-E07", (3, 5, 7)),
                               ("Title S02 - 03 [1080P]", (2, 3, 3))):
            with self.subTest(title=title):
                self.assertEqual(outcome, guard.numbering(title))

    def test_payment_failure_backoff_expires_and_does_not_block_manual_test(self):
        client = LLMClient({"base_url": "https://example.invalid", "model": "model", "api_key": "dummy"})
        charge = RuntimeError("insufficient balance")
        charge.status_code = 402
        with patch.object(client, "is_ready", return_value=True), \
                patch.object(client, "_LLMClient__complete_openai", side_effect=[charge, "ok"]) as generate, \
                patch("app.utils.llm_client.time.monotonic", return_value=10) as now, \
                patch("app.utils.llm_client.log.error"):
            self.assertEqual("", client.complete_text("sys", "text"))
            now.return_value = 909
            self.assertEqual("", client.complete_text("sys", "other"))
            self.assertEqual(1, generate.call_count)
            now.return_value = 910
            self.assertEqual("ok", client.complete_text("sys", "retry"))
            client._payment_retry_at = 2000
            with patch.object(client, "_LLMClient__request_openai",
                              return_value={"choices": [{"message": {"content": "ok"}}]}):
                self.assertTrue(client.get_status())
                self.assertEqual(0, client._payment_retry_at)


class MonitorGuardTest(unittest.TestCase):
    def test_tagged_complete_task_only_binds_exact_member(self):
        from app.downloader import Downloader, DownloadNotReady
        loader = object.__new__(inspect.getclosurevars(Downloader).nonlocals["cls"])
        client = Mock()
        with tempfile.TemporaryDirectory() as root, patch.object(
                loader, "_Downloader__get_client", return_value=client), patch(
                "app.downloader.downloader.Config") as cfg:
            cfg.return_value.get_config.side_effect = lambda key: {"qbhost": "offline"} if key == "qbittorrent" else {}
            task = dict(hash="test", save_path=root, tags="NASTOOL_CTX_fixture", progress=1)
            client.get_torrents.return_value = [task], False
            client.get_files.return_value = [{"name": "First.mkv"}, {"name": "Other.mkv"}]
            client.get_replace_path.return_value = root
            paths = [os.path.join(root, name) for name in ("First.mkv", "Second.mkv")]
            loader._get_download_context = Mock(return_value={"tmdb_info": {"id": 1}})
            items = loader.check_monitored_files_complete(paths, resolve_contexts=True)
            self.assertEqual(list(items), paths[:1])
            self.assertFalse(items[paths[0]]["allow_episode_fallback"])
            client.get_torrents.return_value = [task, dict(task, hash="other")], False
            with self.assertRaises(ValueError):
                loader.check_monitored_files_complete(paths, resolve_contexts=True)
            task["progress"] = 0.35
            with self.assertRaises(DownloadNotReady):
                loader.check_monitored_files_complete(paths, resolve_contexts=True)


    def test_monitor_skips_small_regular_clips_keeps_special_and_missing(self):
        from app.filetransfer import FileTransfer
        transfer = FileTransfer.__new__(FileTransfer)
        transfer._guard_monitor_size = True
        transfer._min_filesize = 32
        with tempfile.TemporaryDirectory() as root:
            clips = [os.path.join(root, p) for p in ("ad.mkv", "Title OVA 02.mkv", "ok.mkv", "gone.mkv")]
            for p, size in zip(clips, (1, 2, 32)):
                Path(p).write_bytes(b"x" * size)
            self.assertEqual(clips[1:], transfer.filter_monitor_files(clips))
            transfer._guard_monitor_size = False
            self.assertEqual(clips, transfer.filter_monitor_files(clips))

    def test_mixed_failure_does_not_enrol_ignored_files_or_keep_claims(self):
        from app.sync import Sync
        sync = object.__new__(inspect.getclosurevars(Sync).nonlocals["cls"])
        sync._need_sync_paths = {"/test": {"files": ["a", "b"], "target": "/dest", "syncmod": RmtMode.LINK}}
        sync._synced_files = ["a", "b"]
        sync.filetransfer = Mock(_guard_monitor_size=True)
        sync.filetransfer.filter_monitor_files.return_value = ["b"]
        sync.filetransfer.transfer_media.return_value = False, "unmatched"
        sync.dbhelper = Mock()
        sync.dbhelper.is_transfer_in_blacklist.return_value = False
        with patch("app.sync.PathUtils.get_disc_dir", return_value=None):
            sync.transfer_mon_files()
        self.assertEqual(["b"], sync._synced_files)
        sync.dbhelper.insert_transfer_unknown.assert_called_once_with("b", "/dest", RmtMode.LINK)
