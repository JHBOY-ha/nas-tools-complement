"""Safety boundaries for second opinions on ordinary, unresolved series."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.media.media import Media
from app.media.meta import extended_review as ext
from app.media.meta.llm_parser import LLMMetaParser
from app.media.meta.release_guard import Unconfirmed
from app.utils.types import MediaType


class ExtendedReviewTest(unittest.TestCase):
    def setUp(self):
        self.source = ext.parse('[Studio] Ocean Road S02E03 [WEB-DL 1080p]')
        self.catalog = dict(
            date='2020-05-01',
            anime=True,
            native='Ocean Road',
            local='Ocean Road',
            external=['tvdb_id'],
            language='ja',
            seasons=[[1, 'Season 1', '2020-05-01', 20]],
            runs={1: [[1, 8, '2020-05-01', '2020-07-01'], [9, 20, '2024-01-01', '2024-04-01']]},
        )

    def test_profile_never_includes_the_file_path_or_episode(self):
        self.assertEqual(
            ext.profile(self.source), ext.profile(ext.parse('[Studio] Ocean Road S02E07 [WEB-DL 1080p]'))
        )
        for bad in [
            '[Studio] Ocean Road S02E03 magnet:?xt=1',
            'Ocean Road - 02 [passkey=abc]',
            'Ocean Road OVA - 02',
            'Ocean Road S00E01',
            'Ocean Road (2018) (2020) - 02',
        ]:
            with self.subTest(bad=bad):
                self.assertIsNone(ext.parse(bad))

    def test_conflicting_markers_cannot_be_discarded(self):
        with self.assertRaises(Unconfirmed):
            ext.parse('Ocean Road S02E02 [01]')
        self.assertIsNone(ext.parse('Ocean Road 第三季 S02E04'))
        with self.assertRaises(Unconfirmed):
            ext.parse('Ocean Road S01-S03 [01]')

    def test_no_episode_no_recovery(self):
        self.assertIsNone(ext.parse('[Studio] Ocean Road S02 [1080p HEVC]'))

    def test_explicit_absolute_label_must_agree(self):
        source = ext.parse('[Studio] Ocean Road 第二季 [03 - 总第11]')
        self.assertEqual(ext.resolve_range(source, self.catalog, 1, 9), (11, 11))
        self.assertIsNone(ext.resolve_range(replace(source, total=12), self.catalog, 1, 9))

    def test_never_invent_offsets_or_choose_between_two_valid_numberings(self):
        self.assertIsNone(ext.resolve_range(self.source, self.catalog, 1, 8))
        self.assertIsNone(ext.resolve_range(replace(self.source, begin=10, end=11), self.catalog, 1, 9))
        self.assertEqual(
            ext.resolve_range(replace(self.source, begin=14, end=16), self.catalog, 1, 9), (14, 16)
        )
        self.assertIsNone(ext.resolve_range(replace(self.source, year='2011'), self.catalog, 1, 9))

    def test_undated_tail_is_not_an_episode_boundary(self):
        detail = dict(
            season_number=1,
            episodes=[
                dict(id=n, show_id=2, season_number=1, episode_number=n, air_date=day)
                for n, day in enumerate(['2020-01-01', '2021-01-01', None], 1)
            ],
        )
        self.assertEqual(len(ext.windows(detail, 2, 1, 3)), 2)
        self.assertEqual(ext.runs(detail, 2, 1, 3), [])
        detail['episodes'][-1]['show_id'] = 3
        self.assertFalse(ext.windows(detail, 2, 1, 3))

    def test_only_registered_chapters_allow_different_season(self):
        self.assertIsNone(ext.resolve_range(self.source, self.catalog, 1, 1))
        self.assertFalse(ext.chapter_match(replace(self.source, title='Ocean Road Season 3'), 'Season 3'))
        self.assertTrue(
            ext.chapter_match(replace(self.source, title='Ocean Road Polar Wind'), 'Polar Wind Arc')
        )

    def test_unlinked_remake_still_blocks_ambiguous_choice(self):
        options = {
            1: (['Ocean Road'], self.catalog),
            2: (['Ocean Road'], dict(self.catalog, date='2024-01-01', external=[])),
        }
        self.assertFalse(ext.identity_supported(self.source, options, 1, {}, lambda x: x, 1, False))
        self.assertTrue(
            ext.identity_supported(replace(self.source, year='2020'), options, 1, {}, lambda x: x, 1, False)
        )

    def test_no_automatic_cross_adaptation_without_evidence(self):
        options = {
            1: (['Ocean Road'], self.catalog),
            2: (['Ocean Road'], dict(self.catalog, date='2024-01-01', anime=False)),
        }
        self.assertFalse(ext.identity_supported(self.source, options, 2, {}, lambda x: x, 1, False))

    def test_bad_provider_or_generated_id_cannot_win(self):
        summary = dict(id=42, name='Ocean Road', genre_ids=[16])
        full = dict(id=42, media_type=MediaType.TV, seasons=[])
        with patch.object(ext, 'retrieve', return_value=({}, {42: (summary, ['Ocean Road'])})):
            for number in (True, 99, '42', None):
                with patch.object(ext, 'ask', return_value=dict(id=number, season=1, start=1)):
                    self.assertIsNone(
                        ext.proposal(Mock(), self.source, lambda _: [], Mock(return_value=full))
                    )
            self.assertIsNone(ext.proposal(Mock(), self.source, lambda _: [], Mock(return_value=None)))

    def test_does_not_override_confirmed_manual_or_protected_outcomes(self):
        media = Media()
        with patch.object(LLMMetaParser(), 'can_review_candidates', return_value=True), patch.object(
            ext, 'second_opinion'
        ) as retry:
            for reason, general, use_llm in [
                (None, True, True),
                ('作品身份与原下载任务冲突', True, True),
                ('多部作品名称精确匹配', False, True),
                ('多部作品名称精确匹配', True, False),
            ]:
                first = SimpleNamespace(skip_reason=reason)
                with patch.object(media, '_recognize_primary', return_value=first):
                    result = media._recognize_guarded({}, {'general_only': general}, use_llm=use_llm)
                    self.assertIs(result, first)
            retry.assert_not_called()
