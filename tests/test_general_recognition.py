"""No work-specific rules or network access required."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.media.meta import context_review as review
from app.media.meta import general_recognition as general
from app.media.meta import release_guard as guard
from app.media.meta.ordinal import OrdinalResolver
from app.media.meta.special_resolver import SpecialResolver
from app.utils.types import MediaType
from config import Config


class GeneralRecognitionTest(unittest.TestCase):
    def setUp(self):
        settings = {'recognition_guard': {'enabled': True, 'general_only': True, 'rules': [{}]},
                    'special_episode_mappings': [{}], 'name_aliases': {'Cloud Port': 'Bad Alias'}}
        self.enterContext(patch.dict(Config().get_config(), {'media': settings}))
        self.show = dict(id=123, name='Cloud Port', media_type=MediaType.TV, first_air_date='2021-01-01',
                         genres=[{'id': 16}], external_ids={'tvdb_id': 91},
                         seasons=[dict(season_number=1, name='Season 1', episode_count=5)])
        self.detail = dict(season_number=1, episodes=[
            dict(id=n, show_id=123, episode_number=n, season_number=1, air_date=day)
            for n, day in enumerate(['2021-01-01', '2021-01-08', '2023-09-01',
                                     '2023-09-08', '2023-09-15'], 1)])

    def test_ignores_builtins_and_configuration(self):
        self.assertTrue(guard.general_only())
        self.assertEqual(OrdinalResolver(Mock()).aliases, {})
        self.assertFalse(SpecialResolver(Mock()).configured_target({}, {}))

    def test_full_title_beats_series_stem(self):
        titles = [{'id': 1, 'name': 'Lighthouse'}, {'id': 2, 'name': 'Lighthouse Deep Ocean'}]
        self.assertEqual(general.prefer_full('[Group] Lighthouse Deep Ocean S01E02', 'Lighthouse',
                                            titles, lambda d: [d['name']]), 2)

    def test_identical_full_titles_stay_ambiguous(self):
        titles = [{'id': n, 'name': 'Lighthouse☆'} for n in (1, 2)]
        self.assertIsNone(general.prefer_full('Lighthouse☆ S01E02', 'Lighthouse', titles,
                                             lambda d: [d['name']]))

    def test_relative_season_requires_longer_provider_chapter(self):
        chapters = dict(seasons=[dict(season_number=2, name='Act II'),
                                 dict(season_number=3, name='Act II -Second Season-')])
        self.assertEqual(general.named_target('[Publisher] Cloud Port Act II S2 - 03',
                                              self.show, [], chapters)[0], 3)

    def test_multiple_chapters_cannot_be_combined(self):
        chapters = dict(seasons=[dict(season_number=2, name='Ocean Shore'),
                                 dict(season_number=3, name='Northern Mountain')])
        with self.assertRaises(guard.Unconfirmed):
            general.named_target('Cloud Port Ocean Shore Northern Mountain - 02', self.show, [], chapters)

    def test_chapter_cannot_override_an_explicit_season(self):
        self.show['seasons'].append(dict(season_number=2, name='Northern Mountain'))
        meta = SimpleNamespace(get_episode_list=lambda: [2], begin_season=1, end_season=None, note={})
        with self.assertRaises(guard.Unconfirmed):
            general.refine(meta, self.show, 'Cloud Port Northern Mountain S01E02', [], None)

    def test_resolution_is_not_a_release_year(self):
        general.check_movie('[Group] Cloud Port [BD 1920x1080]', {'release_date': '2019-06-20'}, [])
        with self.assertRaises(guard.Unconfirmed):
            general.check_movie('Cloud Port (2005)', {'release_date': '2019-06-20'}, [])

    def test_unconfirmed_subchapter(self):
        self.assertTrue(general.nested_chapter('Cloud Port Winter-hen Final Battle S01E01',
                                               ['Cloud Port Winter-hen']))
        self.assertFalse(general.nested_chapter('Cloud Port Winter-hen S01E01', ['Cloud Port Winter-hen']))

    def test_malformed_or_cross_show_episode_list(self):
        self.assertEqual(review.runs(self.detail, 123, 1, 6), [])
        self.detail['episodes'][2]['show_id'] = 124
        self.assertEqual(review.runs(self.detail, 123, 1, 5), [])

    def pick(self, ep, **override):
        meta = SimpleNamespace(get_episode_list=lambda: [ep], begin_season=2, end_season=None,
                               note={}, year=None)
        decision = dict(id=123, season=1, start=3, basis='merged')
        decision.update(override)
        with patch.object(review.LLMClient, 'complete_text', return_value=json.dumps(decision)):
            item = review.review(meta, '[Group] Cloud Port S02E%02d' % ep, [self.show],
                                 lambda *_: self.detail, lambda d: [d['name']])
        return item, meta

    def test_model_cannot_choose_unknown_id_or_arbitrary_offset(self):
        self.assertIsNone(self.pick(1, id=234)[0])
        self.assertIsNone(self.pick(1, start=2)[0])
        self.assertIsNone(self.pick(1, start=True)[0])

    def test_only_offset_when_unambiguous(self):
        item, meta = self.pick(2)
        self.assertIs(item, self.show)
        self.assertEqual((meta.begin_season, meta.begin_episode), (1, 4))
        self.assertIsNone(self.pick(3)[0])
        self.assertEqual(self.pick(5)[1].begin_episode, 5)
        self.assertIsNone(self.pick(6)[0])

    def test_missing_dates_block_offsets(self):
        self.detail['episodes'][1]['air_date'] = None
        self.assertIsNone(self.pick(1)[0])

    def test_nested_title_must_not_point_to_another_episode(self):
        self.show['seasons'][0]['name'] = 'Winter Sky'
        entries = [{'episode_number': 1, 'name': 'Horizon'}, {'episode_number': 8, 'name': 'Night Hunt'}]
        release = '[Group] Winter Sky: Night Hunt - 01'
        with self.assertRaises(guard.Unconfirmed):
            general.check_chapter_episode(release, self.show, 1, entries, [1])
        general.check_chapter_episode(release, self.show, 1, entries, [8])
