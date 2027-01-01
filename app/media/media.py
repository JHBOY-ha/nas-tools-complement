import copy
import difflib
import os
import random
import re
import threading
import traceback
from contextlib import contextmanager
from functools import lru_cache, wraps

import zhconv
from lxml import etree

import log
from app.llm_source import llm_log_message
from app.helper import MetaHelper
from app.media.meta._base import is_fansub_release_name
from app.media.meta.llm_parser import LLMMetaParser
from app.media.meta.metainfo import MetaInfo, prepare_title
from app.media.meta._base import MetaBase
from app.media.meta.fractional import episode_key, release_references
from app.media.meta.release_groups import ReleaseGroupsMatcher
from app.media.meta.special import normalized, requires_confirmation, download_block_reason
from app.media.meta.special_resolver import SpecialResolver, identity
from app.media.meta import general_recognition as general
from app.media.meta.release_guard import general_only
from app.media.meta.ordinal import OrdinalResolver, Evidence
from app.media.meta.recognition import CANDIDATE_DETAIL_LIMIT, NumberingResult, NumberingState, RecognitionPending
from app.media.meta.recognition import recognition_query_scope, query_tmdb
from app.media.meta.recognition_rules import DEFAULT_EPISODE_MAPPINGS, DEFAULT_NAME_ALIASES
from app.media.tmdbv3api import TMDb, Search, Movie, TV, Person, Find, TMDbException, Discover, Trending, Episode, Genre
from app.utils import PathUtils, EpisodeFormat, RequestUtils, StringUtils, cacheman
from app.utils.types import MediaType, MatchMode
from app.utils.security_utils import normalize_proxies
from config import Config, KEYWORD_BLACKLIST, KEYWORD_SEARCH_WEIGHT_3, KEYWORD_SEARCH_WEIGHT_2, KEYWORD_SEARCH_WEIGHT_1, \
    KEYWORD_STR_SIMILARITY_THRESHOLD, KEYWORD_DIFF_SCORE_THRESHOLD, TMDB_IMAGE_ORIGINAL_URL, DEFAULT_TMDB_PROXY, \
    TMDB_IMAGE_FACE_URL, TMDB_PEOPLE_PROFILE_URL, TMDB_IMAGE_W500_URL, ANIME_GENREIDS


def _shares_candidate_details(method):
    """Share provider queries and candidate details within one public recognition."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with recognition_query_scope(), self._recognition_details():
            return method(self, *args, **kwargs)
    return wrapper


class Media:
    # TheMovieDB
    tmdb = None
    search = None
    movie = None
    tv = None
    episode = None
    person = None
    find = None
    trending = None
    discover = None
    genre = None
    meta = None
    _rmt_match_mode = None
    _search_keyword = None
    _search_tmdbweb = None
    # Candidate details read per selection round, including exact-name checks.
    CANDIDATE_DETAIL_LIMIT = CANDIDATE_DETAIL_LIMIT
    # Detail reads shared by one title/file recognition; never shared across threads.
    _recognition_scope = threading.local()

    def __init__(self):
        self.init_config()

    def init_config(self):
        app = Config().get_config('app')
        laboratory = Config().get_config('laboratory')
        if app:
            if app.get('rmt_tmdbkey'):
                self.tmdb = TMDb()
                if laboratory.get('tmdb_proxy'):
                    self.tmdb.domain = DEFAULT_TMDB_PROXY
                else:
                    self.tmdb.domain = app.get("tmdb_domain")
                self.tmdb.cache = True
                self.tmdb.api_key = app.get('rmt_tmdbkey')
                self.tmdb.language = 'zh'
                self.tmdb.proxies = Config().get_proxies()
                self.tmdb.debug = True
                self.search = Search()
                self.movie = Movie()
                self.tv = TV()
                self.episode = Episode()
                self.find = Find()
                self.person = Person()
                self.trending = Trending()
                self.discover = Discover()
                self.genre = Genre()
                self.meta = MetaHelper()
            rmt_match_mode = app.get('rmt_match_mode', 'normal')
            if rmt_match_mode:
                rmt_match_mode = rmt_match_mode.upper()
            else:
                rmt_match_mode = "NORMAL"
            if rmt_match_mode == "STRICT":
                self._rmt_match_mode = MatchMode.STRICT
            else:
                self._rmt_match_mode = MatchMode.NORMAL
        laboratory = Config().get_config('laboratory')
        if laboratory:
            self._search_keyword = laboratory.get("search_keyword")
            self._search_tmdbweb = laboratory.get("search_tmdbweb")

    @staticmethod
    def __compare_tmdb_names(file_name, tmdb_names, fuzzy=True):
        """
        比较文件名是否匹配，忽略大小写和特殊字符
        :param file_name: 识别的文件名或者种子名
        :param tmdb_names: TMDB返回的译名
        :param fuzzy: 是否启用模糊匹配，默认True
        :return: True or False
        """
        if not file_name or not tmdb_names:
            return False
        if not isinstance(tmdb_names, list):
            tmdb_names = [tmdb_names]
        file_name = StringUtils.handler_special_chars(file_name).upper()
        for tmdb_name in tmdb_names:
            tmdb_name = StringUtils.handler_special_chars(tmdb_name).strip().upper()
            # 精确匹配
            if file_name == tmdb_name:
                return True
            # 模糊匹配：使用相似度比较，阈值0.8以上认为匹配
            if fuzzy and file_name and tmdb_name:
                # A single extra character can turn a short Chinese title into
                # a different work (海贼王 / 海贼王女). Require an actual alias.
                if StringUtils.is_chinese(file_name) and min(len(file_name), len(tmdb_name)) <= 4:
                    continue
                # 使用 difflib 计算相似度
                ratio = difflib.SequenceMatcher(None, file_name, tmdb_name).ratio()
                if ratio >= 0.8:
                    log.debug(f"【Meta】模糊匹配成功：{file_name} vs {tmdb_name}，相似度：{ratio:.2f}")
                    return True
        return False

    @staticmethod
    def __match_tmdb_name_score(file_name, tmdb_names):
        """
        比较名称并返回匹配分数，精确匹配返回 1.1，模糊匹配返回最高相似度（>=0.8）
        """
        if not file_name or not tmdb_names:
            return 0
        if not isinstance(tmdb_names, list):
            tmdb_names = [tmdb_names]
        file_name = StringUtils.handler_special_chars(file_name).upper()
        max_ratio = 0
        for tmdb_name in tmdb_names:
            if not tmdb_name:
                continue
            tmdb_name = StringUtils.handler_special_chars(tmdb_name).strip().upper()
            if not tmdb_name:
                continue
            if file_name == tmdb_name:
                return 1.1
            ratio = difflib.SequenceMatcher(None, file_name, tmdb_name).ratio()
            if ratio > max_ratio:
                max_ratio = ratio
        return max_ratio if max_ratio >= 0.8 else 0

    @contextmanager
    def _recognition_details(self):
        """Reuse candidate details within one recognition; nested scopes share it."""
        outer = getattr(Media._recognition_scope, "details", None)
        if outer is None:
            Media._recognition_scope.details = {}
        try:
            yield
        finally:
            if outer is None:
                Media._recognition_scope.details = None

    @staticmethod
    def __detail_key(mtype, tmdbid, chinese=True, append_to_response=None):
        kind = MediaType.MOVIE if mtype == MediaType.MOVIE else MediaType.TV
        return kind.name, str(tmdbid), bool(chinese), append_to_response

    def __detail_reused(self, mtype, tmdbid):
        """This work's details were already read in the current recognition (any options)."""
        memo = getattr(Media._recognition_scope, "details", None)
        work = self.__detail_key(mtype, tmdbid)[:2]
        return memo is not None and any(key[:2] == work for key in memo)

    def __candidate_detail(self, mtype, tmdbid, chinese=True, append_to_response=None):
        """get_tmdb_info, memoized (including failures) for the current recognition."""
        memo = getattr(Media._recognition_scope, "details", None)
        key = self.__detail_key(mtype, tmdbid, chinese, append_to_response)
        if memo is not None and key in memo:
            return copy.deepcopy(memo[key])
        info = self.get_tmdb_info(mtype=mtype, tmdbid=tmdbid, chinese=chinese,
                                  append_to_response=append_to_response)
        if memo is not None:
            memo[key] = copy.deepcopy(info)
        return info

    def __search_tmdb_allnames(self, mtype: MediaType, tmdb_id):
        """
        检索tmdb中所有的标题和译名，用于名称匹配
        :param mtype: 类型：电影、电视剧、动漫
        :param tmdb_id: TMDB的ID
        :return: 所有译名的清单
        """
        if not mtype or not tmdb_id:
            return {}, []
        info = self.get_tmdb_info(mtype=mtype, tmdbid=tmdb_id)
        return info, self.__candidate_all_names(info) if info else []

    def __search_tmdb(self, file_media_name,
                      search_type,
                      first_media_year=None,
                      media_year=None,
                      season_number=None,
                      language=None, anime_only=False, candidate_check=None):
        """
        检索tmdb中的媒体信息，匹配返回一条尽可能正确的信息
        :param file_media_name: 剑索的名称
        :param search_type: 类型：电影、电视剧、动漫
        :param first_media_year: 年份，如要是季集需要是首播年份(first_air_date)
        :param media_year: 当前季集年份
        :param season_number: 季集，整数
        :param language: 语言，默认是zh-CN
        :return: TMDB的INFO，同时会将search_type赋值到media_type中
        """
        if not self.search:
            return None
        if not file_media_name:
            return None
        if language:
            self.tmdb.language = language
        else:
            self.tmdb.language = 'zh-CN'
        # TMDB检索
        info = {}
        if search_type == MediaType.MOVIE:
            year_range = [first_media_year]
            if first_media_year:
                year_range.append(str(int(first_media_year) + 1))
                year_range.append(str(int(first_media_year) - 1))
            for year in year_range:
                log.debug(
                    f"【Meta】正在识别{search_type.value}：{file_media_name}, 年份={year} ...")
                info = self.__search_movie_by_name(file_media_name, year)
                if info:
                    info['media_type'] = MediaType.MOVIE
                    log.info("【Meta】%s 识别到 电影：TMDBID=%s, 名称=%s, 上映日期=%s" % (
                        file_media_name,
                        info.get('id'),
                        info.get('title'),
                        info.get('release_date')))
                    break
        else:
            # 有当前季和当前季集年份，使用精确匹配
            if media_year and season_number is not None:
                log.debug(
                    f"【Meta】正在识别{search_type.value}：{file_media_name}, 季集={season_number}, 季集年份={media_year} ...")
                info = self.__search_tv_by_season(file_media_name,
                                                  media_year,
                                                  season_number, anime_only=anime_only,
                                                  candidate_check=candidate_check)
            if not info:
                log.debug(
                    f"【Meta】正在识别{search_type.value}：{file_media_name}, 年份={StringUtils.xstr(first_media_year)} ...")
                info = self.__search_tv_by_name(file_media_name,
                                                first_media_year, anime_only=anime_only,
                                                candidate_check=candidate_check)
            if info:
                info['media_type'] = MediaType.TV
                log.info("【Meta】%s 识别到 电视剧：TMDBID=%s, 名称=%s, 首播日期=%s" % (
                    file_media_name,
                    info.get('id'),
                    info.get('name'),
                    info.get('first_air_date')))
        # 返回
        if info:
            return info
        else:
            log.info("【Meta】%s 以年份 %s 在TMDB中未找到%s信息!" % (
                file_media_name, StringUtils.xstr(first_media_year), search_type.value if search_type else ""))
            return info

    def __search_movie_by_name(self, file_media_name, first_media_year):
        """
        根据名称查询电影TMDB匹配
        :param file_media_name: 识别的文件名或种子名
        :param first_media_year: 电影上映日期
        :return: 匹配的媒体信息
        """
        try:
            if first_media_year:
                movies = query_tmdb(self.search, "movies", {"query": file_media_name, "year": first_media_year})
            else:
                movies = query_tmdb(self.search, "movies", {"query": file_media_name})
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{str(err)}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{str(e)}")
            return None
        log.debug(f"【Meta】API返回：{str(self.search.total_results)}")
        # 如果没有结果，尝试模糊搜索
        if len(movies) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关电影信息，尝试模糊搜索...")
            movies = self.__fuzzy_search_movie(file_media_name, first_media_year)
        if len(movies) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关电影信息!")
            return {}
        else:
            # 先检查全部候选的精确标题，避免较热门的近似片名抢占后面的正确作品。
            for movie in movies:
                if first_media_year and str(movie.get('release_date') or '')[:4] != str(first_media_year):
                    continue
                if any(self.__compare_tmdb_names(file_media_name, movie.get(key), fuzzy=False)
                       for key in ('title', 'original_title')):
                    return movie
            info = {}
            if first_media_year:
                for movie in movies:
                    if movie.get('release_date'):
                        if self.__compare_tmdb_names(file_media_name, movie.get('title')) \
                                and movie.get('release_date')[0:4] == str(first_media_year):
                            return movie
                        if self.__compare_tmdb_names(file_media_name, movie.get('original_title')) \
                                and movie.get('release_date')[0:4] == str(first_media_year):
                            return movie
            else:
                for movie in movies:
                    if self.__compare_tmdb_names(file_media_name, movie.get('title')) \
                            or self.__compare_tmdb_names(file_media_name, movie.get('original_title')):
                        return movie
            if not info:
                index = 0
                for movie in movies:
                    if first_media_year:
                        if not movie.get('release_date'):
                            continue
                        if movie.get('release_date')[0:4] != str(first_media_year):
                            continue
                        index += 1
                        info, names = self.__search_tmdb_allnames(MediaType.MOVIE, movie.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            return info
                    else:
                        index += 1
                        info, names = self.__search_tmdb_allnames(MediaType.MOVIE, movie.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            return info
                    if index > 5:
                        break
        return {}

    def __fuzzy_search_movie(self, file_media_name, first_media_year):
        """
        模糊搜索电影：当精确搜索无结果时，尝试用部分关键词搜索
        :param file_media_name: 识别的文件名或种子名
        :param first_media_year: 电影上映日期
        :return: 搜索结果列表
        """
        if not file_media_name:
            return []
        # 分割名称为单词
        words = file_media_name.split()
        if len(words) <= 1:
            return []
        # 尝试不同的搜索策略
        search_queries = []
        # 策略1：去掉最后一个单词（可能是拼错的）
        if len(words) >= 2:
            search_queries.append(' '.join(words[:-1]))
        # 策略2：去掉第一个单词后的第一个单词
        if len(words) >= 3:
            search_queries.append(words[0] + ' ' + ' '.join(words[2:]))
        # 策略3：只用第一个单词（通常是系列名）
        if len(words) >= 2:
            search_queries.append(words[0])

        for query in dict.fromkeys(search_queries):
            if not query or len(query) < 2:
                continue
            try:
                log.debug(f"【Meta】模糊搜索尝试：{query}")
                if first_media_year:
                    movies = query_tmdb(self.search, "movies", {"query": query, "year": first_media_year})
                else:
                    movies = query_tmdb(self.search, "movies", {"query": query})
                if movies and len(movies) > 0:
                    log.info(f"【Meta】模糊搜索 {query} 找到 {len(movies)} 个结果")
                    return movies
            except Exception as e:
                log.debug(f"【Meta】模糊搜索出错：{str(e)}")
                continue
        return []

    def __query_tv_candidates(self, name, year=None):
        """An empty result is a search miss; a failed/missing response is UNKNOWN."""
        params = {"query": name}
        if year:
            params["first_air_date_year"] = year
        try:
            candidates = query_tmdb(self.search, "tv_shows", params)
        except Exception as error:
            raise RecognitionPending("TMDB 剧集查询失败，保留待重试") from error
        if candidates is None:
            raise RecognitionPending("TMDB 剧集查询结果不可用，保留待重试")
        return candidates

    def __search_tv_by_name(self, file_media_name, first_media_year, anime_only=False, candidate_check=None):
        """
        根据名称查询电视剧TMDB匹配
        :param file_media_name: 识别的文件名或者种子名
        :param first_media_year: 电视剧的首播年份
        :return: 匹配的媒体信息
        """
        tvs = self.__query_tv_candidates(file_media_name, first_media_year)
        log.debug(f"【Meta】API返回：{str(self.search.total_results)}")
        # 如果没有结果，尝试模糊搜索（去掉可能拼错的单词，只用主要关键词搜索）
        if len(tvs) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关剧集信息，尝试模糊搜索...")
            tvs = self.__fuzzy_search_tv(file_media_name, first_media_year)
        return self.__select_tv_candidate(tvs, file_media_name, year=first_media_year,
                                          anime_only=anime_only, candidate_check=candidate_check)

    def __fuzzy_search_tv(self, file_media_name, first_media_year):
        """
        模糊搜索电视剧：当精确搜索无结果时，尝试用部分关键词搜索
        :param file_media_name: 识别的文件名或者种子名
        :param first_media_year: 电视剧的首播年份
        :return: 搜索结果列表
        """
        if not file_media_name:
            return []
        # 分割名称为单词
        words = file_media_name.split()
        if len(words) <= 1:
            return []
        # 尝试不同的搜索策略
        search_queries = []
        # 策略1：去掉最后一个单词（可能是拼错的）
        if len(words) >= 2:
            search_queries.append(' '.join(words[:-1]))
        # 策略2：去掉第一个单词后的第一个单词
        if len(words) >= 3:
            search_queries.append(words[0] + ' ' + ' '.join(words[2:]))
        # 策略3：只用第一个单词（通常是系列名）
        if len(words) >= 2:
            search_queries.append(words[0])

        for query in dict.fromkeys(search_queries):
            if not query or len(query) < 2:
                continue
            log.debug(f"【Meta】模糊搜索尝试：{query}")
            tvs = self.__query_tv_candidates(query, first_media_year)
            if tvs:
                log.info(f"【Meta】模糊搜索 {query} 找到 {len(tvs)} 个结果")
                return tvs
        return []

    def __search_tv_by_season(self, file_media_name, media_year, season_number, anime_only=False, candidate_check=None):
        """Use the same candidate ordering, interpreting the year as a season date."""
        candidates = self.__query_tv_candidates(file_media_name)
        return self.__select_tv_candidate(candidates, file_media_name, year=media_year,
                                          season_number=season_number, anime_only=anime_only,
                                          candidate_check=candidate_check)

    @staticmethod
    def __tv_year_matches(info, year, season_number=None):
        """Share explicit release-year evidence between name and direct-ID lookup."""
        if not year:
            return True
        first_year = str(info.get("first_air_date") or "")[:4]
        if first_year == str(year):
            return True
        if season_number is None:
            if not first_year:
                raise RecognitionPending("候选作品年份不可用，保留待确认")
            return False
        seasons = info.get("seasons")
        if not isinstance(seasons, list) or any(not hasattr(season, "get") for season in seasons):
            raise RecognitionPending("候选作品季列表不可用，保留待确认")
        selected = [season for season in seasons if season.get("season_number") == season_number]
        if not selected:
            raise RecognitionPending("候选作品缺少请求的季，无法核对季年份，保留待确认")
        if len(selected) != 1 or not selected[0].get("air_date"):
            raise RecognitionPending("候选作品的季年份不可用，保留待确认")
        return str(selected[0]["air_date"])[:4] == str(year)

    @staticmethod
    def __llm_year_matches(meta_info, info):
        season = meta_info.begin_season
        binding = (meta_info.note or {}).get("llm") or {}
        # An independently verified arc may map the release season elsewhere.
        # Its target season owns the year check; numbering is still validated
        # by _prepare_media_identity before this candidate can be admitted.
        if binding.get("season_verified") and str(binding.get("tmdb_id")) == str(info.get("id")):
            season = binding.get("tmdb_season", season)
        return Media.__tv_year_matches(info, meta_info.year, season)

    def __select_tv_candidate(self, candidates, name, year=None, season_number=None,
                              anime_only=False, candidate_check=None):
        """
        Select by name tier: exact (formal, original, alias, translation), then fuzzy.
        A tier accepts only a unique VALID work: several distinct exact matches need
        year/type/binding evidence, never "only one has the season" (C3). A
        name-matched UNKNOWN blocks; a failed detail without name evidence is ignored.
        Every candidate read shares one per-round limit; while any candidate stays
        unread, its aliases are unknown, so neither a match nor a miss is declared.
        """
        if anime_only:
            candidates = [candidate for candidate in candidates
                          if not self.__get_genre_ids(candidate)
                          or set(self.__get_genre_ids(candidate)).intersection(ANIME_GENREIDS)]
        budget = [self.CANDIDATE_DETAIL_LIMIT]
        # Read with the identity check's own options so its detail is reused.
        options = getattr(candidate_check, "detail_options", None) or {}

        def summary_match(candidate, fuzzy):
            return any(self.__compare_tmdb_names(name, candidate.get(key), fuzzy=fuzzy)
                       for key in ("name", "original_name"))

        def claim(candidate):
            """Spend one read on a work not yet read in this recognition."""
            if self.__detail_reused(MediaType.TV, candidate["id"]):
                return True
            if budget[0] <= 0:
                return False
            budget[0] -= 1
            return True

        def evaluate(candidate, info=None):
            """Return (Evidence, accepted info) for one name-matched candidate."""
            try:
                first_year = str(candidate.get("first_air_date") or "")[:4]
                needs_detail = (season_number is not None or (year and first_year != str(year))
                                or (anime_only and not self.__get_genre_ids(candidate)))
                if needs_detail and not info:
                    info = self.__candidate_detail(MediaType.TV, candidate["id"])
                    if not info:
                        return Evidence.UNKNOWN, None
                if not self.__tv_year_matches(info or candidate, year, season_number):
                    return Evidence.INVALID, None
                if anime_only and self.__lacks_anime_genre(info or candidate):
                    return Evidence.INVALID, None
                if not candidate_check:
                    return Evidence.VALID, info or candidate
                accepted = candidate_check(candidate)
                return (Evidence.VALID, accepted) if accepted else (Evidence.INVALID, None)
            except RecognitionPending as error:
                log.info("【Meta】候选 %s 证据不足：%s" % (candidate.get("id"), error))
                return Evidence.UNKNOWN, None

        def valid_of(group, blocked=False):
            """(score, info) of every VALID member; any UNKNOWN or unchecked named candidate blocks."""
            if blocked:
                raise RecognitionPending("存在详情不可用或未检查的近似名称候选，保留待确认")
            valid = []
            for candidate, info, score in group:
                state, accepted = evaluate(candidate, info)
                if state == Evidence.UNKNOWN:
                    # The result is pending whatever the rest show; stop reading.
                    raise RecognitionPending("存在证据不足的同名候选，不能排除，保留待确认")
                if state == Evidence.VALID:
                    valid.append((score, accepted))
            return valid

        exact, fuzzy = [], []
        unknown_named = unchecked = False
        # Name evidence is read first (stable, provider order within each group).
        ordered = sorted(candidates, key=lambda c: (not summary_match(c, False), not summary_match(c, True)))
        for candidate in ordered:
            formal = summary_match(candidate, False)
            named = formal or summary_match(candidate, True)
            if not claim(candidate):
                # An unread candidate is never INVALID: its aliases are unknown.
                unchecked = True
                unknown_named = unknown_named or named
                continue
            if formal:
                # Its name is already exact; the reserved read happens only if
                # the identity check needs the details.
                exact.append((candidate, None, 0))
                continue
            info = self.__candidate_detail(MediaType.TV, candidate["id"], **options)
            if not info:
                # Only an unavailable candidate with name evidence may be the work.
                unknown_named = unknown_named or named
                continue
            names = self.__candidate_all_names(info)
            if self.__compare_tmdb_names(name, names, fuzzy=False):
                exact.append((candidate, info, 0))
            elif self.__compare_tmdb_names(name, names):
                fuzzy.append((candidate, info, self.__match_tmdb_name_score(name, names)))
        limit_reason = "候选详情读取已达上限，仍有未检查的候选，无法确认唯一作品，保留待确认"
        release = getattr(candidate_check, "release", None)
        if release and not (unchecked or unknown_named) and len(ordered) > 1:
            details = [self.__candidate_detail(MediaType.TV, item["id"], **options) for item in ordered]
            if all(details):
                preferred = general.prefer_full(release, name, details, self.__candidate_all_names)
                if preferred:
                    chosen = next(d for d in details if d["id"] == preferred)
                    winner = valid_of([(chosen, chosen, 0)])
                    if not winner:
                        raise RecognitionPending("完整标题与候选身份冲突")
                    return winner[0][1]
        review = getattr(candidate_check, "review", None)
        if review is not None:
            review.clear()
            if exact and not (unknown_named or unchecked):
                review.extend(self.__candidate_detail(MediaType.TV, c["id"], **options) for c, _, _ in exact)
        valid = valid_of(exact, blocked=unknown_named)
        if len(valid) > 1:
            raise RecognitionPending("多部作品名称精确匹配，缺少年份、类型等区分证据，保留待确认")
        if unchecked:
            # An unread candidate may match by alias: neither a unique match nor
            # a miss is proven, and a miss would authorize name fallbacks.
            raise RecognitionPending(limit_reason)
        if valid:
            return valid[0][1]
        # Eligibility and ranking are different: an earlier fuzzy response must
        # not hide a later, closer title; equally close works stay unconfirmed.
        valid = valid_of(sorted(fuzzy, key=lambda item: item[2], reverse=True))
        if not valid:
            return {}
        best = [accepted for score, accepted in valid if score == valid[0][0]]
        if len(best) > 1:
            raise RecognitionPending("多部作品名称同样接近，缺少区分证据，保留待确认")
        return best[0]

    def __search_multi_tmdb(self, file_media_name):
        """
        根据名称同时查询电影和电视剧，不带年份
        :param file_media_name: 识别的文件名或种子名
        :return: 匹配的媒体信息
        """
        try:
            multis = query_tmdb(self.search, "multi", {"query": file_media_name})
            if multis is None:
                raise RecognitionPending("TMDB 综合检索结果不可用，保留待重试")
        except Exception as error:
            raise RecognitionPending("TMDB 综合检索失败，保留待重试") from error
        log.debug(f"【Meta】API返回：{str(self.search.total_results)}")
        if len(multis) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关媒体息!")
            return {}
        else:
            info = {}
            best_movie = None
            best_tv = None

            def __pick_best():
                """
                在电影和电视剧候选中选最优，分数接近时优先电影，避免被后续 TV 结果覆盖
                """
                if best_movie and best_tv:
                    if best_movie[0] + 0.02 >= best_tv[0]:
                        return best_movie[1]
                    return best_tv[1]
                if best_movie:
                    return best_movie[1]
                if best_tv:
                    return best_tv[1]
                return {}

            for multi in multis:
                if multi.get("media_type") == "movie":
                    score = max(
                        self.__match_tmdb_name_score(file_media_name, multi.get('title')),
                        self.__match_tmdb_name_score(file_media_name, multi.get('original_title'))
                    )
                    if score > 0 and (not best_movie or score > best_movie[0]):
                        best_movie = (score, multi)
            # Unknown-type lookups still send every TV candidate through the
            # same name selector. Load full TV details so aliases and
            # translations participate even when the multi-search summary only
            # contains the formal name. Keep the existing exact-movie tie preference.
            if not best_movie or best_movie[0] < 1:
                def load_tv(candidate):
                    info = self.__candidate_detail(MediaType.TV, candidate.get("id"))
                    if not info:
                        raise RecognitionPending("候选作品详情不可用，保留待重试")
                    return info

                tv = self.__select_tv_candidate(
                    [item for item in multis if item.get("media_type") == "tv"],
                    file_media_name, candidate_check=load_tv)
                if tv:
                    score = self.__match_tmdb_name_score(file_media_name, self.__candidate_all_names(tv))
                    if score > 0:
                        best_tv = (score, tv)

            info = __pick_best()
            if not info:
                best_movie = None
                best_tv = None
                for multi in multis[:5]:
                    if multi.get("media_type") == "movie":
                        movie_info, names = self.__search_tmdb_allnames(MediaType.MOVIE, multi.get("id"))
                        score = self.__match_tmdb_name_score(file_media_name, names)
                        if score > 0 and (not best_movie or score > best_movie[0]):
                            best_movie = (score, movie_info)
                info = __pick_best()
        # 返回
        if info:
            if info.get('media_type') in ['movie', MediaType.MOVIE]:
                info['media_type'] = MediaType.MOVIE
            elif info.get('media_type') in ['tv', MediaType.TV]:
                info['media_type'] = MediaType.TV
            else:
                info['media_type'] = MediaType.MOVIE if info.get('title') else MediaType.TV
            return info
        else:
            log.info("【Meta】%s 在TMDB中未找到媒体信息!" % file_media_name)
            return info

    def __search_tmdb_web(self, file_media_name, mtype: MediaType):
        """
        检索TMDB网站，直接抓取结果，结果只有一条时才返回
        :param file_media_name: 名称
        """
        # UA 纳入缓存键，保存新配置后可重试旧 UA 下缓存的失败结果。
        return self.__search_tmdb_web_cached(file_media_name, mtype, Config().get_tmdb_web_ua())

    @lru_cache(maxsize=128)
    def __search_tmdb_web_cached(self, file_media_name, mtype: MediaType, user_agent):
        if not file_media_name:
            return None
        if StringUtils.is_chinese(file_media_name):
            return {}
        log.info("【Meta】正在从TheDbMovie网站查询：%s ..." % file_media_name)
        # Requests encodes only the query value, preserving &/#/+ in titles.
        tmdb_url = "https://www.themoviedb.org/search"
        # Website fallback must honor the same global proxy and request timeout
        # as API recognition and the native website probe.
        try:
            proxies = normalize_proxies(Config().get_proxies())
        except ValueError as err:
            # Invalid explicit settings must not silently fall back to direct access.
            log.error(f"【Meta】TMDB 网页代理配置无效：{err}")
            return None
        # 与官网测试共用可选配置，留空时使用 Requests 默认 UA。
        res = RequestUtils(headers=user_agent, proxies=proxies, timeout=TMDb.REQUEST_TIMEOUT).get_res(
            url=tmdb_url, params={"query": file_media_name})
        if res and res.status_code == 200:
            html_text = res.text
            if not html_text:
                return None
            try:
                tmdb_links = []
                html = etree.HTML(html_text)
                links = html.xpath("//a[@data-id]/@href")
                for link in links:
                    if not link or (not link.startswith("/tv") and not link.startswith("/movie")):
                        continue
                    if link not in tmdb_links:
                        tmdb_links.append(link)
                if len(tmdb_links) == 1:
                    tmdbinfo = self.get_tmdb_info(
                        mtype=MediaType.TV if tmdb_links[0].startswith("/tv") else MediaType.MOVIE,
                        tmdbid=tmdb_links[0].split("/")[-1])
                    if tmdbinfo:
                        if mtype == MediaType.TV and tmdbinfo.get('media_type') != MediaType.TV:
                            return {}
                        if tmdbinfo.get('media_type') == MediaType.MOVIE:
                            log.info("【Meta】%s 从WEB识别到 电影：TMDBID=%s, 名称=%s, 上映日期=%s" % (
                                file_media_name,
                                tmdbinfo.get('id'),
                                tmdbinfo.get('title'),
                                tmdbinfo.get('release_date')))
                        else:
                            log.info("【Meta】%s 从WEB识别到 电视剧：TMDBID=%s, 名称=%s, 首播日期=%s" % (
                                file_media_name,
                                tmdbinfo.get('id'),
                                tmdbinfo.get('name'),
                                tmdbinfo.get('first_air_date')))
                    return tmdbinfo
                elif len(tmdb_links) > 1:
                    log.info("【Meta】%s TMDB网站返回数据过多：%s" % (file_media_name, len(tmdb_links)))
                else:
                    log.info("【Meta】%s TMDB网站未查询到媒体信息！" % file_media_name)
            except Exception as err:
                log.error("【Meta】TMDB网页解析失败：%s" % str(err))
                return None
        return None

    def get_tmdb_info(self, mtype: MediaType,
                      tmdbid,
                      language=None,
                      append_to_response=None,
                      chinese=True):
        """
        给定TMDB号，查询一条媒体信息
        :param mtype: 类型：电影、电视剧、动漫，为空时都查（此时用不上年份）
        :param tmdbid: TMDB的ID，有tmdbid时优先使用tmdbid，否则使用年份和标题
        :param language: 语种
        :param append_to_response: 附加信息
        :param chinese: 是否转换中文标题
        """
        if not self.tmdb:
            log.error("【Meta】TMDB API Key 未设置！")
            return None
        # 网页末段包含片名 slug；详情 API 只使用数值 ID，不能把片名拼入请求。
        slug = re.fullmatch(r"([0-9]+)-[^/\s?#]+", str(tmdbid).strip())
        if slug:
            tmdbid = slug.group(1)
        if language:
            self.tmdb.language = language
        else:
            self.tmdb.language = 'zh-CN'
        if mtype == MediaType.MOVIE:
            tmdb_info = self.__get_tmdb_movie_detail(tmdbid, append_to_response)
            if tmdb_info:
                tmdb_info['media_type'] = MediaType.MOVIE
        else:
            tmdb_info = self.__get_tmdb_tv_detail(tmdbid, append_to_response)
            if tmdb_info:
                tmdb_info['media_type'] = MediaType.TV
        if tmdb_info:
            # 转换genreid
            tmdb_info['genre_ids'] = self.__get_genre_ids_from_detail(tmdb_info.get('genres'))
            # 转换中文标题
            if chinese:
                tmdb_info = self.__update_tmdbinfo_cn_title(tmdb_info)

        return tmdb_info

    def __update_tmdbinfo_cn_title(self, tmdb_info):
        """
        更新TMDB信息中的中文名称
        """
        # 查找中文名
        org_title = tmdb_info.get("title") if tmdb_info.get("media_type") == MediaType.MOVIE else tmdb_info.get(
            "name")
        if not StringUtils.is_chinese(org_title) and self.tmdb.language == 'zh-CN':
            cn_title = self.__get_tmdb_chinese_title(tmdbinfo=tmdb_info)
            if cn_title and cn_title != org_title:
                if tmdb_info.get("media_type") == MediaType.MOVIE:
                    tmdb_info['title'] = cn_title
                else:
                    tmdb_info['name'] = cn_title
        return tmdb_info

    def get_tmdb_search_page(self, title, page=1):
        """Fetch a real multi-search page, retaining non-media entries for completeness checks."""
        if not self.tmdb or not title:
            raise ValueError("TMDB 未配置或作品名称为空")
        results = query_tmdb(self.search, "multi", {"query": title, "page": page})
        if results is None:
            raise ValueError("TMDB 作品查询失败")
        items = []
        for result in results:
            item = dict(result)
            if item.get("media_type") in ("movie", "tv"):
                item["media_type"] = MediaType.MOVIE if item["media_type"] == "movie" else MediaType.TV
            items.append(item)
        return items

    def get_tmdb_infos(self, title, year=None, mtype: MediaType = None, page=1):
        """
        查询名称中有关键字的所有的TMDB信息并返回
        """
        if not self.tmdb:
            log.error("【Meta】TMDB API Key 未设置！")
            return []
        if not title:
            return []
        if not mtype and not year:
            # Multi-search pagination must reach TMDB rather than slice its first page.
            return [item for item in self.get_tmdb_search_page(title, page)
                    if item.get("media_type") in (MediaType.MOVIE, MediaType.TV)]
        else:
            if not mtype:
                results = list(
                    set(self.__search_movie_tmdbinfos(title, year)).union(set(self.__search_tv_tmdbinfos(title, year))))
                # 组合结果的情况下要排序
                results = sorted(results,
                                 key=lambda x: x.get("release_date") or x.get("first_air_date") or "0000-00-00",
                                 reverse=True)
            elif mtype == MediaType.MOVIE:
                results = self.__search_movie_tmdbinfos(title, year)
            else:
                results = self.__search_tv_tmdbinfos(title, year)
        return results[(page - 1) * 20:page * 20]

    def __search_multi_tmdbinfos(self, title):
        """
        同时查询模糊匹配的电影、电视剧TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        multis = query_tmdb(self.search, "multi", {"query": title}) or []
        for multi in multis:
            if multi.get("media_type") in ["movie", "tv"]:
                multi['media_type'] = MediaType.MOVIE if multi.get("media_type") == "movie" else MediaType.TV
                ret_infos.append(multi)
        return ret_infos

    def __search_movie_tmdbinfos(self, title, year):
        """
        查询模糊匹配的所有电影TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        if year:
            movies = query_tmdb(self.search, "movies", {"query": title, "year": year}) or []
        else:
            movies = query_tmdb(self.search, "movies", {"query": title}) or []
        for movie in movies:
            if title in movie.get("title"):
                movie['media_type'] = MediaType.MOVIE
                ret_infos.append(movie)
        return ret_infos

    def __search_tv_tmdbinfos(self, title, year):
        """
        查询模糊匹配的所有电视剧TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        if year:
            tvs = query_tmdb(self.search, "tv_shows", {"query": title, "first_air_date_year": year}) or []
        else:
            tvs = query_tmdb(self.search, "tv_shows", {"query": title}) or []
        for tv in tvs:
            if title in tv.get("name"):
                tv['media_type'] = MediaType.TV
                ret_infos.append(tv)
        return ret_infos

    @staticmethod
    def __make_cache_key(meta_info):
        """
        生成缓存的key
        """
        if not meta_info:
            return None
        return f"[{meta_info.type.value}]{meta_info.get_name()}-{meta_info.year}-{meta_info.begin_season}"

    def get_cache_info(self, meta_info):
        """
        根据名称查询是否已经有缓存
        """
        if not meta_info:
            return {}
        if self.__is_release_group_name(meta_info):
            # A publisher is not a stable work alias; never reuse a historical
            # misparse across unrelated releases from that same publisher.
            return {}
        # Work-level caches contain no special-episode proof. Force RSS/indexer
        # callers through full recognition instead of leaving a valid special
        # permanently unconfirmed after the download evidence gate rejects it.
        note = getattr(meta_info, "note", None) or {}
        if any(note.get(key) for key in ("special_episode", "fractional_episode", "extra", "ordinal_candidates")):
            return {}
        cached = self.meta.get_meta_data_by_key(self.__make_cache_key(meta_info))
        name = meta_info.get_name()
        cached_title = cached.get("title") or ""
        if (cached_title and name and len(name) <= 4 and StringUtils.is_all_chinese(name)
                and cached_title.startswith(name) and cached_title != name):
            log.warn("【Meta】忽略短片名与另一作品前缀相同的历史缓存")
            return {}
        if (cached.get("id") and self.__resolve_tmdb_mtype(meta_type=cached.get("type"))
                != self.__resolve_tmdb_mtype(meta_type=meta_info.type)):
            log.warn("【Meta】忽略与作品类型冲突的历史识别缓存")
            return {}
        if (cached.get("id") and meta_info.type == MediaType.ANIME
                and cached.get("type") != MediaType.ANIME):
            return {}
        return cached

    @staticmethod
    def __cacheable_release(meta_info):
        # File-scoped interpretations must not teach a reusable ordinary alias.
        note = meta_info.note or {}
        return (not any(note.get(key) for key in ("special_episode", "fractional_episode", "extra",
                                                  "ordinal_candidates", "ordinal_resolution"))
                and not Media.__is_release_group_name(meta_info))

    @staticmethod
    def __is_release_group_name(meta_info):
        name = Media.__normalize_identity_name(meta_info.get_name())
        groups = getattr(meta_info, "resource_team", None) or ""
        groups = groups if isinstance(groups, list) else str(groups).split("@")
        return bool(name and any(name == Media.__normalize_identity_name(group)
                    and ReleaseGroupsMatcher().is_group_label(group) for group in groups if group))

    @staticmethod
    def __is_same_search_name(name1, name2):
        """
        比较两个检索名称是否相同（忽略大小写和特殊字符）
        """
        if not name1 or not name2:
            return False
        return StringUtils.handler_special_chars(name1).upper() == StringUtils.handler_special_chars(name2).upper()

    @staticmethod
    def __extract_cn_fallback_name(meta_info):
        """
        提取中文兜底检索名
        """
        def _clean_candidate(text):
            if not text:
                return ""
            text = str(text).strip()
            text = text.replace("／", "/")
            text = re.sub(r"^\s*[\[\]【】()（）「」]+|[\[\]【】()（）「」]+\s*$", "", text)
            # 去掉末尾集号标记（例如 - 06、第06集）
            text = re.sub(r"(?i)\s*[-_~]?\s*(?:第?\s*\d{1,4}\s*[集话話期]?)\s*$", "", text)
            text = re.sub(r"(?i)\s*[-_~]?\s*\d{1,4}(?:[vV]\d{1,2})?\s*$", "", text)
            text = re.sub(r"\s+", " ", text).strip()
            text = re.sub(r"[\s._\-~:：]+$", "", text).strip()
            return text

        def _is_cn_metadata_tag(pure):
            if re.fullmatch(r"第?[0-9一二三四五六七八九十百两]+\s*[季部辑集话話期]", pure):
                return True

            lang_tags = (
                "中文|国语|国配|普通话|汉语|华语|粤语|粤配|台配|日语|日配|"
                "英语|英字|韩语|韩字|俄语|泰语|法语|德语|西语|"
                "简中|繁中|简体|繁体|简繁|繁简|中字|中配|"
                "中日|中英|中韩|双语|多语|"
                "内封|外挂|内嵌|硬字幕|软字幕|特效字幕|官中|官译|"
                "无字|生肉|熟肉|字幕|音轨|配音"
            )
            if re.fullmatch(rf"(?:{lang_tags})+", pure):
                return True

            return False

        def _is_valid_cn_candidate(text):
            if not text:
                return False
            if not StringUtils.is_chinese(text):
                return False

            # 含明显元信息分隔符时，通常不是纯标题
            if re.search(r"[\[\]【】{}<>|_]", text):
                return False

            pure = re.sub(r"\s+", "", text)
            if len(pure) < 2 or len(pure) > 40:
                return False

            if _is_cn_metadata_tag(pure):
                return False

            zh_count = len(re.findall(r"[\u4e00-\u9fff]", text))
            if zh_count < 2:
                return False

            # 中文占比过低的混合串通常是发布信息而非片名
            if zh_count / max(len(pure), 1) < 0.35:
                return False

            # 英文字符过多时容易是“中英混合+标签”串
            if len(re.findall(r"[A-Za-z]", text)) >= 8:
                return False

            # 排除技术标签和字幕说明
            if re.search(r"(?i)\b(?:HEVC|AVC|X26[45]|AAC|EAC3|FLAC|WEB[- ]?RIP|WEB[- ]?DL|BDRIP|BLURAY|REMUX|MKV|MP4|1080P|2160P|720P|10BIT|8BIT)\b", text):
                return False
            if re.search(r"字幕|内封|外挂|简繁|简体|繁体|中字|双语|中日|招募", text):
                return False
            return True

        def _score_candidate(text):
            zh_count = len(re.findall(r"[\u4e00-\u9fff]", text))
            pure_len = len(re.sub(r"\s+", "", text))
            # 中文字符越多越优先，长度越短略优先
            return zh_count * 10 - pure_len

        if not meta_info:
            return None

        candidates = []

        # 优先使用已识别中文名（经清洗后再校验）
        cn_name = _clean_candidate(meta_info.cn_name or "")
        if _is_valid_cn_candidate(cn_name):
            candidates.append(cn_name)

        org_string = (meta_info.org_string or "").strip()
        if not org_string:
            return candidates[0] if candidates else None

        # 去掉开头发布组 [xxx]
        org_string = re.sub(r"^\s*\[[^\]]*]\s*", "", org_string).strip()

        # 1) 先从分隔段（/）中提取
        split_parts = re.split(r"\s*[／/]\s*", org_string)
        for part in split_parts:
            part = (part or "").strip()
            if not part:
                continue
            # 段内 []/【】内容作为候选
            for b1, b2 in re.findall(r"\[([^\]]+)\]|【([^】]+)】", part):
                block = _clean_candidate(b1 or b2)
                if _is_valid_cn_candidate(block):
                    candidates.append(block)
            # 去掉括号段后作为候选
            plain = _clean_candidate(re.sub(r"\[[^\]]*]\s*|【[^】]*】\s*", " ", part))
            if _is_valid_cn_candidate(plain):
                candidates.append(plain)

        # 2) 再从整串 []/【】内容兜底提取
        for b1, b2 in re.findall(r"\[([^\]]+)\]|【([^】]+)】", org_string):
            block = _clean_candidate(b1 or b2)
            if _is_valid_cn_candidate(block):
                candidates.append(block)

        if not candidates:
            return None

        # 去重后按分数选最优
        uniq_candidates = []
        seen = set()
        for item in candidates:
            key = StringUtils.handler_special_chars(item).upper()
            if key in seen:
                continue
            seen.add(key)
            uniq_candidates.append(item)

        uniq_candidates.sort(key=lambda x: _score_candidate(x), reverse=True)
        return uniq_candidates[0]

    @staticmethod
    def __resolve_tmdb_mtype(meta_type=None, hint_type=None):
        target_type = hint_type or meta_type
        if target_type == MediaType.MOVIE:
            return MediaType.MOVIE
        if target_type in [MediaType.TV, MediaType.ANIME]:
            return MediaType.TV
        return None

    @staticmethod
    def __expect_anime_genre(meta_info):
        """
        候选作品是否必须带“动画”分类。

        类型已经是动漫时按动漫校验；否则在 LLM 明确判定是动漫、且发布名本身就是
        字幕组风格的动漫发布名时同样按动漫校验。保守模式下 LLM 的类型不会覆盖规则
        结果，如果没有这个判断，LLM 答不出中文名时就会绑定到同名真人剧/剧集。
        """
        if not meta_info:
            return False
        if meta_info.type == MediaType.ANIME:
            return True
        llm_note = (getattr(meta_info, "note", None) or {}).get("llm") or {}
        if not isinstance(llm_note, dict) or llm_note.get("type_hint"):
            return False
        if llm_note.get("type") != MediaType.ANIME:
            return False
        return is_fansub_release_name(getattr(meta_info, "org_string", "") or "")

    @staticmethod
    def __get_genre_ids(info):
        if not info:
            return []
        # Providers may explicitly return null rather than an absent genre list.
        genres = info.get("genre_ids") or [g.get("id") for g in (info.get("genres") or [])]
        return [str(genre).upper() for genre in genres or []]

    # 新建的 TMDB 条目常常还没有分类，这类条目只按原语言判断是否可能是动画
    ANIME_ORIGINAL_LANGUAGES = ("ja", "zh", "cn", "ko")
    TITLE_SUBTITLE_SEPARATORS = " 　～~:：-－—・·!！?？,，、/／(（[【「『"

    @staticmethod
    def __lacks_anime_genre(info):
        genres = Media.__get_genre_ids(info)
        if genres:
            return not set(genres).intersection(set(ANIME_GENREIDS))
        return (info.get("original_language") or "").lower() not in Media.ANIME_ORIGINAL_LANGUAGES

    @staticmethod
    def __normalize_identity_name(name):
        return re.sub(r"[\s·・:：\-－_.,，!！?？～~]+", "", str(name or "")).upper()

    @staticmethod
    def __candidate_all_names(info):
        names = [info.get("name"), info.get("title"),
                 info.get("original_name"), info.get("original_title")]
        alternative = info.get("alternative_titles") or {}
        for item in (alternative.get("results") or alternative.get("titles") or []):
            names.append(item.get("title"))
        for item in (info.get("translations") or {}).get("translations") or []:
            data = item.get("data") or {}
            names.extend([data.get("name"), data.get("title")])
        return [name for name in names if name]

    @staticmethod
    def __is_other_work_by_prefix(meta_info, info, short_name, candidate_name):
        """
        短片名只是候选名前缀时，候选可能是另一部作品（海贼王 / 海贼王女），也可能只是
        带副标题的正式名（无职转生 / 无职转生～到了异世界就拿出真本事～）。
        候选别名里有该短名，或 LLM 已从候选列表选中此作品且短名后紧跟副标题分隔符时放行。
        """
        target = Media.__normalize_identity_name(short_name)
        if any(Media.__normalize_identity_name(name) == target
               for name in Media.__candidate_all_names(info)):
            return False
        llm_note = (getattr(meta_info, "note", None) or {}).get("llm") or {}
        suffix = candidate_name[len(short_name):]
        if (isinstance(llm_note, dict) and llm_note.get("candidate_verified")
                and str(llm_note.get("tmdb_id")) == str(info.get("id"))
                and suffix[:1] in Media.TITLE_SUBTITLE_SEPARATORS):
            return False
        return True

    @staticmethod
    def __known_seasons_match(meta_info, info):
        """Reject catalogue contradictions without inventing data for legacy bindings."""
        if info.get("media_type") != MediaType.TV or meta_info.begin_season is None:
            return True
        seasons = info.get("seasons")
        if seasons is None:
            # Legacy bound identities may lack a manifest. Search candidates
            # separately require one before selecting an otherwise unknown work.
            return True
        if not isinstance(seasons, list) or any(not hasattr(s, "get") for s in seasons):
            return False
        return set(meta_info.get_season_list()).issubset(s.get("season_number") for s in seasons)

    @staticmethod
    def _valid_media_identity(meta_info, info):
        return bool(info) and Media.__identity_conflict(meta_info, info) is None

    @staticmethod
    def __identity_conflict(meta_info, info):
        """Name the failed check: prefix/anime disprove a work, a missing season does not."""
        short_name = getattr(meta_info, "cn_name", None) or ""
        candidate_name = info.get("name") or info.get("title") or ""
        if (short_name and len(short_name) <= 4 and candidate_name.startswith(short_name)
                and candidate_name != short_name
                and Media.__is_other_work_by_prefix(meta_info, info, short_name, candidate_name)):
            log.warn("【Meta】短片名仅与候选前缀相同，拒绝绑定另一作品")
            return "prefix"
        if Media.__expect_anime_genre(meta_info):
            if Media.__lacks_anime_genre(info):
                log.warn("【Meta】动漫候选缺少动画分类，拒绝绑定：%s" % candidate_name)
                return "anime"
        if (not (getattr(meta_info, "note", None) or {}).get("fractional_episode")
                and not Media.__known_seasons_match(meta_info, info)):
            log.warn("【Meta】候选作品不存在请求的季，拒绝绑定")
            return "season"
        return None

    @staticmethod
    def __is_other_work(meta_info, info, mtype_hint=None):
        """
        候选是否根本是另一部作品（同名绑错），区别于季集映射暂时无法核验。
        只有作品不对时才应丢弃历史缓存重新检索。
        """
        if not info:
            return False
        short_name = getattr(meta_info, "cn_name", None) or ""
        candidate_name = info.get("name") or info.get("title") or ""
        if (short_name and len(short_name) <= 4 and candidate_name.startswith(short_name)
                and candidate_name != short_name
                and Media.__is_other_work_by_prefix(meta_info, info, short_name, candidate_name)):
            return True
        if Media.__expect_anime_genre(meta_info) or mtype_hint == MediaType.ANIME:
            return Media.__lacks_anime_genre(info)
        return False

    def __load_cached_identity(self, meta_info, cache_info, media_key, mtype_hint=None,
                               chinese=True, append_to_response=None, manual=None, evidence_cache=None):
        """
        使用历史缓存的作品身份并重新核验本条资源的季集映射。
        返回 (TMDB信息, 是否需要重新检索)：证据未知或本次候选身份冲突时保留待确认；
        缓存身份/明确年份被证伪时丢弃该条缓存并重新检索。
        """
        proposed_id, proposed_type = self.__extract_llm_tmdb_target(meta_info, mtype_hint)
        if proposed_id and (str(proposed_id) != str(cache_info.get("id"))
                            or proposed_type != self.__resolve_tmdb_mtype(cache_info.get("type"))):
            # Neither a historical alias nor model candidate membership proves
            # which conflicting identity is correct. Keep the file for review.
            meta_info.skip_reason = "缓存作品与本次 LLM 候选身份冲突，请核对作品"
            return None, False
        info = self.get_tmdb_info(mtype=cache_info.get("type"),
                                  tmdbid=cache_info.get("id"),
                                  chinese=chinese,
                                  append_to_response=append_to_response)
        if not info:
            meta_info.skip_reason = "缓存作品详情不可用，保留源文件待重试"
            return None, False
        if (proposed_id and info.get("media_type") == MediaType.TV and meta_info.year
                and not (meta_info.note or {}).get("llm", {}).get("inferred_year")):
            try:
                if not self.__llm_year_matches(meta_info, info):
                    self.meta.delete_meta_data(media_key)
                    return None, True
            except RecognitionPending as error:
                meta_info.skip_reason = str(error)
                return None, False
        if manual and any(meta_info.note.get(key) for key in ("ordinal_candidates", "ordinal_default")):
            # A cached ID is the same work constraint as an explicit binding;
            # validate the manual target before applying any release mapping.
            resolved = self.resolve_ordinal_identity(meta_info, bound=info, mtype_hint=mtype_hint,
                                                      manual=manual, evidence_cache=evidence_cache)
            return resolved or None, False
        evidence = {}
        if self._prepare_media_identity(meta_info, info, mtype_hint=mtype_hint, evidence=evidence):
            return info, False
        # A warm cache must retain the source just like an unresolved search.
        # Do not reinterpret missing genre/mapping data as a different work.
        if evidence["state"] == Evidence.UNKNOWN:
            meta_info.skip_reason = "缓存作品的季集证据不足，保留源文件待重试"
            return None, False
        if self.__is_other_work(meta_info, info, mtype_hint=mtype_hint):
            log.warn("【Meta】历史识别缓存与发布名不符，忽略缓存并重新检索：%s" % cache_info.get("id"))
            self.meta.delete_meta_data(media_key)
            return None, True
        meta_info.skip_reason = "缓存作品与请求季集不符，保留源文件待确认"
        return None, False

    def _apply_episode_mapping(self, meta_info, info, season_fetch=None):
        """Apply an explicit per-work release numbering rule, verified by TMDB."""
        if not info:
            return
        episodes = meta_info.get_episode_list()
        mapped_note = (meta_info.note or {}).get("episode_mapping") or {}
        if mapped_note.get("provider") == "configured":
            # This proof belongs to one work and one unchanged output, not any
            # object carrying an episode_mapping (specials use that key too).
            if (info.get("media_type") == MediaType.TV
                    and mapped_note.get("tmdb_id") == str(info.get("id"))
                    and mapped_note.get("target_type") == "TV"
                    and meta_info.get_season_list() == [mapped_note.get("target_season")]
                    and episodes == mapped_note.get("target_episodes")):
                return
            raise ValueError("已有季集映射与当前作品或编号冲突，请重新解析发布编号")
        if info.get("media_type") != MediaType.TV:
            return
        if general_only():
            return
        mappings = (Config().get_config("media") or {}).get("episode_mappings", DEFAULT_EPISODE_MAPPINGS) or []
        if not mappings:
            return
        if not episodes:
            return
        matches = [rule for rule in mappings
                   if str(rule.get("tmdb_id")) == str(info.get("id"))
                   and meta_info.get_season_list() == [rule.get("source_season")]
                   and all(rule.get("source_begin", 1) <= ep <= rule.get("source_end", 0)
                           for ep in episodes)]
        if not matches:
            return
        if len(matches) != 1:
            raise ValueError("季集映射规则冲突")
        rule = matches[0]
        target = int(rule["target_season"])
        mapped = [ep + int(rule.get("offset", 0)) for ep in episodes]
        # Ordinal batches reuse provider evidence without changing ordinary mapping keys.
        detail = (season_fetch(info, target) if season_fetch else
                  self.get_tmdb_tv_season_detail(info["id"], target)) or {}
        valid = {e.get("episode_number") for e in detail.get("episodes", [])}
        if not set(mapped).issubset(valid):
            raise ValueError("季集映射目标尚未得到TMDB确认")
        note = dict(meta_info.note or {})
        note["episode_mapping"] = {"provider": "configured", "tmdb_id": str(info["id"]),
                                   "target_type": "TV", "source_season": meta_info.begin_season,
                                   "source_episodes": episodes, "target_season": target,
                                   "target_episodes": mapped}
        meta_info.note = note
        meta_info.begin_season = target
        meta_info.end_season = None
        meta_info.total_seasons = 1
        meta_info.begin_episode = mapped[0]
        meta_info.end_episode = mapped[-1] if len(mapped) > 1 else None
        meta_info.total_episodes = len(mapped)
        log.info("【Meta】已验证作品季集映射：%s" % note["episode_mapping"])

    def _confirm_fractional_episode(self, meta_info, info, batch_cache=None, manual=None):
        """Validate explicit EP targets first, otherwise confirm the release label."""
        fraction = (meta_info.note or {}).get("fractional_episode")
        if not fraction or not info or info.get("media_type") != MediaType.TV or not info.get("id"):
            return False
        cache = batch_cache if batch_cache is not None else {}
        language = getattr(self.tmdb, "language", None)
        language = language if isinstance(language, str) else "zh"

        def cached(kind, season, fetch):
            cache_key = (str(info["id"]), language, kind, season)
            if cache_key not in cache:
                try:
                    cache[cache_key] = fetch()
                except Exception as err:
                    log.warn("【Meta】小数集 TMDB 查询失败：%s" % err)
                    cache[cache_key] = None
            return cache[cache_key]

        def valid_episode(ep, season):
            return (hasattr(ep, "get") and type(ep.get("episode_number")) is int
                    and ep["episode_number"] >= 0
                    and ep.get("season_number", season) == season
                    and str(ep.get("show_id", info["id"])) == str(info["id"]))

        source_season = fraction.get("source_season", meta_info.begin_season)
        # The dedicated review dialog carries file-scoped evidence; retain its
        # original path/configuration checks even though it also sends EP controls.
        if manual is not None and not info.get("_file_episode_confirmation"):
            # Explicit EP controls outrank filename decimals, including malformed
            # numeric titles. Keep the fractional note for collision protection.
            target_season, begin, end = manual
            if target_season is None:
                target_season = source_season
                if target_season is None:
                    # Malformed protection may have removed the whole S/E token.
                    marker = re.match(r"(?i)^S(\d{1,2})EP?", fraction["raw"])
                    target_season = int(marker[1]) if marker else None
            last = begin if end is None else end
            if (type(target_season) is not int or target_season < 0
                    or type(begin) is not int or type(last) is not int
                    or begin < 0 or last < begin):
                fraction["reason"] = "手动季集无效：请指定非负整数季号和有效集数范围"
                return False
            detail = cached("season", target_season, lambda: self.get_tmdb_tv_season_detail(
                tmdbid=info["id"], season=target_season))
            episodes = detail.get("episodes") if hasattr(detail, "get") else None
            if not isinstance(episodes, list):
                fraction["reason"] = "无法核验手动目标集数：TMDB 季集列表不可用"
                return False
            targets = {}
            for ep in episodes:
                if (hasattr(ep, "get") and type(ep.get("episode_number")) is int
                        and begin <= ep["episode_number"] <= last):
                    if (not valid_episode(ep, target_season) or not (ep.get("name") or ep.get("air_date"))
                            or ep["episode_number"] in targets):
                        fraction["reason"] = "手动目标单集信息无效或重复，保留源文件"
                        return False
                    targets[ep["episode_number"]] = ep
            if len(targets) != last - begin + 1:
                fraction["reason"] = "手动目标集数在 TMDB 中不存在或范围不完整，保留源文件"
                return False
            try:
                SpecialResolver(self, cache).validate_fractional_target(
                    meta_info.note.get("special_episode"), info, target_season,
                    [targets[number] for number in range(begin, last + 1)], manual=True)
            except ValueError as error:
                fraction["reason"] = str(error)
                return False
            meta_info.begin_season, meta_info.end_season = target_season, None
            meta_info.begin_episode, meta_info.end_episode = begin, end
            meta_info.total_seasons, meta_info.total_episodes = 1, len(targets)
            fraction.update(status="confirmed", manual=True)
            fraction.pop("reason", None)
            if meta_info.note.get("special_episode"):
                meta_info.note["special_episode"].update(status="confirmed", provider="tmdb",
                    target_type="TV", target_id=info["id"])
            meta_info.note["episode_mapping"] = {
                "source_episode": fraction["raw"], "source_season": source_season,
                "target_season": target_season, "target_episode": begin,
                "target_end_episode": end, "evidence": "manual"}
            meta_info._numbering_result = NumberingResult.verified(meta_info, info)
            return True
        # Automatic recognition still requires an unambiguous release label.
        # A file-scoped review may resolve one malformed label (e.g. a numeric
        # title), but must not silently select one endpoint of a merged release.
        confirmed = info.get("_file_episode_confirmation")
        key = episode_key(fraction["raw"])
        if not key and not (confirmed and fraction.get("source") == "malformed"):
            return False
        rules = (Config().get_config("media") or {}).get("fractional_episode_mappings") or []
        matching = [rule for rule in rules
                    if key is not None and str(rule.get("tmdb_id")) == str(info["id"])
                    and episode_key(rule.get("source_episode")) == key
                    and (rule.get("source_season") is None or rule.get("source_season") == source_season)]
        # A web confirmation is scoped to the original file and revalidated against TMDB.
        # Never place this transient selection in global configuration or identity caches.
        if confirmed:
            if confirmed.get("path") != fraction.get("file_path"):
                fraction["reason"] = "人工确认与源文件或已有映射冲突"
                return False
            target_season, target_episode = confirmed.get("season"), confirmed.get("episode")
            if type(target_season) is not int or type(target_episode) is not int:
                return False
            if matching and (len(matching) != 1 or matching[0].get("target_season") != target_season
                             or matching[0].get("target_episode") != target_episode):
                fraction["reason"] = "人工确认与已有小数集映射冲突"
                return False
            detail = self.get_tmdb_tv_season_detail(info["id"], target_season) or {}
            target = next((ep for ep in detail.get("episodes", [])
                           if valid_episode(ep, target_season) and ep["episode_number"] == target_episode), None)
            if not target or not (target.get("name") or target.get("air_date")):
                fraction["reason"] = "人工确认的 TMDB 单集已失效"
                return False
            if not matching:
                matching = [dict(target_season=target_season, target_episode=target_episode,
                                 episode_title=target.get("name"), air_date=target.get("air_date"))]
        candidates = {}
        try:
            seasons = info.get("seasons")
            if not isinstance(seasons, list) or not seasons:
                detail = cached("series", None, lambda: self.get_tmdb_info(MediaType.TV, info["id"]))
                seasons = (detail or {}).get("seasons")
            if not isinstance(seasons, list) or not seasons:
                return False
            numbers = {item.get("season_number") for item in seasons}
            if any(type(number) is not int or number < 0 for number in numbers):
                return False
            if matching:
                # A configured but invalid/conflicting rule never falls back to guessing.
                if len(matching) != 1:
                    fraction["reason"] = "小数集配置映射重复或冲突"
                    return False
                rule = matching[0]
                season = rule.get("target_season")
                if type(season) is not int or season not in numbers or type(rule.get("target_episode")) is not int:
                    return False
                episodes = cached("episodes", season, lambda: self.get_tmdb_season_episodes(
                    tmdbid=info["id"], season=season))
                for ep in episodes or []:
                    if not valid_episode(ep, season) or ep["episode_number"] != rule["target_episode"]:
                        continue
                    title_ok = rule.get("episode_title") and normalized(rule["episode_title"]) == normalized(ep.get("name"))
                    date_ok = rule.get("air_date") and rule["air_date"] == ep.get("air_date")
                    if title_ok or date_ok:
                        candidates[(season, ep["episode_number"])] = (
                            ep, rule["episode_title"] if title_ok else rule["air_date"])
            else:
                subtitle = normalized(fraction.get("episode_title"))
                # Backward-compatible notes created before structured subtitle extraction.
                if not subtitle:
                    stem = os.path.splitext(os.path.basename(meta_info.org_string or ""))[0]
                    match = re.search(r"\d+\.\d{1,2}[A-Za-z]?(?:[\]】])?\s*[-–—]\s*([^\[【(]+)", stem)
                    subtitle = normalized(match[1]) if match else ""
                for season in sorted(numbers):
                    detail = cached("season", season, lambda: self.get_tmdb_tv_season_detail(
                        tmdbid=info["id"], season=season))
                    if not hasattr(detail, "get") or not isinstance(detail.get("episodes"), list):
                        fraction["reason"] = "TMDB 季集列表不完整，不能确认唯一映射"
                        return False
                    # SDK 返回 AsObj；同时核对作品声明的集数，拒绝部分列表。
                    expected = next((item.get("episode_count") for item in seasons
                                     if item.get("season_number") == season), None)
                    if type(expected) is int and len(detail["episodes"]) != expected:
                        fraction["reason"] = "TMDB 季集列表数量不完整"
                        return False
                    for ep in detail["episodes"]:
                        if not valid_episode(ep, season):
                            return False
                        refs = release_references("%s\n%s" % (ep.get("name") or "", ep.get("overview") or ""))
                        same_refs = [ref for ref in refs if ref[0] == key]
                        season_conflict = any(ref[1] is not None and source_season is not None
                                              and ref[1] != source_season for ref in same_refs)
                        title_ok = bool(subtitle and normalized(ep.get("name")) == subtitle)
                        number_ok = bool(same_refs and not season_conflict)
                        # A title and explicit release-number evidence must not disagree.
                        if title_ok and (season_conflict or (refs and not same_refs)):
                            fraction["reason"] = "单集标题与发布编号证据冲突"
                            return False
                        if title_ok or number_ok:
                            evidence = ep.get("name") if title_ok else same_refs[0][2]
                            candidates[(season, ep["episode_number"])] = (ep, evidence)
        except Exception as err:
            log.warn("【Meta】小数集 TMDB 确认失败：%s" % err)
            return False
        if len(candidates) != 1:
            fraction["reason"] = "小数集无唯一 TMDB 候选"
            return False
        (season, number), (ep, evidence) = next(iter(candidates.items()))
        try:
            SpecialResolver(self, cache).validate_fractional_target(
                meta_info.note.get("special_episode"), info, season, [ep])
        except ValueError as error:
            fraction["reason"] = str(error)
            return False
        meta_info.begin_season, meta_info.end_season = season, None
        meta_info.begin_episode, meta_info.end_episode = number, None
        meta_info.total_seasons = meta_info.total_episodes = 1
        fraction.update(status="confirmed", key=key)
        if (meta_info.note or {}).get("special_episode"):
            # Mixed OAD + decimal labels use the existing fractional evidence path.
            meta_info.note["special_episode"].update(status="confirmed", provider="tmdb",
                target_type="TV", target_id=info["id"], episode_id=ep.get("id"))
        fraction.pop("reason", None)
        meta_info.note["episode_mapping"] = {
            "source_episode": fraction["raw"], "source_season": source_season,
            "target_season": season, "target_episode": number, "evidence": evidence}
        meta_info._numbering_result = NumberingResult.verified(meta_info, info)
        return True

    def _resolve_numbering(self, meta_info, info, manual=False, manual_season=False):
        """Resolve required numbering atomically; absence and failed evidence are distinct."""
        fields = ("begin_season", "end_season", "total_seasons", "begin_episode",
                  "end_episode", "total_episodes", "note")
        original = {field: copy.deepcopy(value) for field, value in vars(meta_info).items() if field in fields}
        previous = getattr(meta_info, "_numbering_result", None)
        release_season = meta_info.begin_season
        release_episodes = self.__episode_list_of(meta_info)
        result = NumberingResult(NumberingState.NOT_REQUESTED)
        manual_fields = (meta_info.note or {}).get("_manual_numbering") or {}
        try:
            if not manual and not manual_fields:
                self._apply_episode_mapping(meta_info, info)
                if (meta_info.note or {}).get("episode_mapping"):
                    result = NumberingResult.verified(meta_info, info)
                else:
                    result = self._resolve_llm_numbering(meta_info, info)
                    if result.state == NumberingState.NOT_REQUESTED:
                        result = self._resolve_absolute_numbering(meta_info, info)
                if result.ready and not self.__verify_remapped_episodes(
                        meta_info, info, release_season=release_season, release_episodes=release_episodes):
                    result = NumberingResult(NumberingState.UNRESOLVED, "发布季集与目标编号缺少完整映射证据")
                elif result.ready and result.state == NumberingState.VERIFIED:
                    # Absolute conversion may refine the verified season's episode.
                    result = NumberingResult.verified(meta_info, info)
            else:
                # An explicit EP does not authorize changing or ignoring the
                # file's season. Only an explicit season or provider proof can.
                result = NumberingResult.verified(meta_info, info,
                    season_authorized=manual_season or "begin_season" in manual_fields
                    or bool(previous and previous.authorizes_season(meta_info, info)))
        except (ValueError, TypeError, KeyError) as error:
            result = NumberingResult(NumberingState.UNRESOLVED, "季集映射无法核验：%s" % error)
        if not result.ready:
            for field in fields:
                if field in original:
                    setattr(meta_info, field, original[field])
                else:
                    vars(meta_info).pop(field, None)
            meta_info.skip_reason = result.reason
        elif previous is not None and meta_info.skip_reason == previous.reason:
            # A successful retry replaces this resolver's own failure reason,
            # without clearing an unrelated special/identity rejection.
            meta_info.skip_reason = None
        meta_info._numbering_result = result
        return result

    def _prepare_media_identity(self, meta_info, info, mtype_hint=None, evidence=None):
        # Keep the Boolean API for existing callers. Search retries also need
        # to know whether a failed check disproved the work or lacked evidence.
        if evidence is not None:
            evidence["state"] = Evidence.UNKNOWN

        def finish(valid, definitive=True):
            if evidence is not None:
                evidence["state"] = (Evidence.VALID if valid else
                                     Evidence.INVALID if definitive else Evidence.UNKNOWN)
            return valid

        def identity_result():
            if (info.get("media_type") == MediaType.TV and meta_info.begin_season is not None
                    and not (meta_info.note or {}).get("fractional_episode")):
                seasons = info.get("seasons")
                if (not isinstance(seasons, list) or any(not hasattr(season, "get")
                        or type(season.get("season_number")) is not int for season in seasons)):
                    # Null or malformed manifests are unavailable evidence, not
                    # an exception or a reason to pick another same-name work.
                    return finish(False, False)
            if self._valid_media_identity(meta_info, info):
                return finish(True)
            conflict = self.__identity_conflict(meta_info, info)
            # TMDB often lags a newly airing season: absence never proves another
            # work. Name and genre conflicts are definitive when genres are known.
            definitive = (conflict in (None, "prefix") or (conflict == "anime"
                          and bool(Media.__get_genre_ids(info) or info.get("original_language"))))
            return finish(False, definitive)

        if not info:
            return False
        if (info.get("media_type") == MediaType.MOVIE and meta_info.type in (MediaType.TV, MediaType.ANIME)
                and (meta_info.begin_season is not None or meta_info.begin_episode is not None)
                and not requires_confirmation(meta_info)):
            # The parser's default MOVIE remains unknown, but explicit TV
            # numbering must survive auxiliary/mixed search candidate paths.
            return finish(False)
        # A verified provider/LLM identity can contradict the two-digit title default.
        # Reuse that evidence without issuing another name search or changing ordinary
        # release-season cache semantics. Candidate validation clears this flag first.
        if info and (meta_info.note or {}).get("ordinal_default"):
            resolver = OrdinalResolver(self)
            if resolver.prefers_alternate(meta_info, info):
                return finish(bool(resolver.resolve(meta_info, bound=info, mtype_hint=mtype_hint)), False)
        # 默认电影只是解析器的未知类型回退；仅用户明确指定的类型约束候选身份。
        if mtype_hint:
            expected = self.__resolve_tmdb_mtype(meta_type=mtype_hint)
            actual = self.__resolve_tmdb_mtype(meta_type=(info or {}).get("media_type"))
            if expected != actual:
                log.warn("【Meta】候选作品与明确指定的媒体类型冲突，拒绝绑定")
                return finish(False, actual is not None)
            if mtype_hint == MediaType.ANIME:
                if Media.__lacks_anime_genre(info):
                    log.warn("【Meta】明确指定动漫但候选缺少动画分类，拒绝绑定")
                    return finish(False, bool(Media.__get_genre_ids(info) or info.get("original_language")))
        # 小数集的发布季不能参与普通整数映射；具体单集稍后独立核验。
        if (meta_info.note or {}).get("fractional_episode"):
            return identity_result()
        if (meta_info.note or {}).get("_manual_numbering"):
            # The file lookup already carries explicit target numbers. Validate
            # work/type/season identity without applying release mappings again.
            self._resolve_numbering(meta_info, info)
            return identity_result()
        # Reject a wrong adaptation before using its episode metadata.
        if Media.__expect_anime_genre(meta_info) and info:
            if Media.__lacks_anime_genre(info):
                return finish(False, bool(Media.__get_genre_ids(info) or info.get("original_language")))
        # 候选校验会临时改写季集；失败时完整恢复，避免名称回退把改写结果当成发布编号。
        fields = ("begin_season", "end_season", "total_seasons", "begin_episode",
                  "end_episode", "total_episodes", "note")
        original = {key: copy.deepcopy(value) for key, value in vars(meta_info).items()
                    if key in fields}
        accepted = False
        try:
            numbering = self._resolve_numbering(meta_info, info)
            if not numbering.ready:
                return finish(False, False)
            accepted = identity_result()
            return accepted
        finally:
            if not accepted:
                for key in fields:
                    if key in original:
                        setattr(meta_info, key, original[key])
                    else:
                        # 原字段若来自 MetaBase 默认值，删除临时实例值即可恢复。
                        vars(meta_info).pop(key, None)

    @staticmethod
    def __episode_list_of(meta_info):
        getter = getattr(meta_info, "get_episode_list", None)
        if not callable(getter):
            return []
        try:
            return list(getter() or [])
        except Exception:
            return []

    def __verify_remapped_episodes(self, meta_info, info, release_season=None, release_episodes=None):
        """
        发布季标记与最终 TMDB 季号不一致时，集号必须有明确依据（季集映射规则、LLM 给出的
        目标季集号、或可验证的绝对集号换算），否则拒绝绑定并保留待重试。
        """
        if release_season is None or not release_episodes:
            return True
        season = getattr(meta_info, "begin_season", None)
        if season is None or int(season) == int(release_season):
            return True
        note = getattr(meta_info, "note", None) or {}
        if note.get("episode_mapping"):
            return True
        binding = note.get("season_binding") or {}
        if binding.get("tmdb_episode") is not None and len(release_episodes) == 1:
            return True
        mapped = self.__convert_absolute_episodes(meta_info, info, release_episodes)
        if mapped:
            meta_info.begin_episode = mapped[0]
            meta_info.end_episode = mapped[-1] if len(mapped) > 1 else None
            meta_info.total_episodes = len(mapped)
            updated = dict(meta_info.note or {})
            updated["absolute_episode_mapping"] = {
                "tmdb_id": info.get("id"),
                "target_season": meta_info.begin_season,
                "source_episodes": release_episodes,
                "target_episodes": mapped
            }
            meta_info.note = updated
            log.info("【Meta】按前季集数换算绝对集号：发布S%s %s -> TMDB S%s %s"
                     % (str(release_season).rjust(2, "0"), release_episodes,
                        str(meta_info.begin_season).rjust(2, "0"), mapped))
            return True
        log.warn("【Meta】发布季号%s与TMDB季号%s不一致且集号缺少依据，保留待重试：%s"
                 % (release_season, season, meta_info.org_string))
        log.warn("【Meta】如需固定该作品映射，可在 media.episode_mappings 增加：%s"
                 % self.__suggest_episode_mapping(meta_info, info, release_season, release_episodes))
        return False

    def _resolve_absolute_numbering(self, meta_info, info, target_season=None, valid_episodes=None):
        """Resolve anime totals using the same season/episode evidence in titles and files."""
        episodes = self.__episode_list_of(meta_info)
        # A directory season constrains the target; it does not prove the child
        # file's episode is already numbered within that season.
        explicit_season = (meta_info.begin_season is not None
                           and (meta_info.begin_season != (meta_info.note or {}).get("directory_season")
                                or meta_info.end_season is not None))
        if (not episodes or min(episodes) < 1
                or not info or info.get("media_type") != MediaType.TV
                or not set(self.__get_genre_ids(info)).intersection(ANIME_GENREIDS)):
            return NumberingResult(NumberingState.NOT_REQUESTED)
        counts = {item.get("season_number"): item.get("episode_count")
                  for item in (info.get("seasons") or [])}
        if explicit_season:
            # 发布标题可能同时写 Season 2 和累计集号（如 43）。季号限定
            # 目标季；只有超出该季集数时才尝试换算，普通季内编号保持不变。
            count = counts.get(meta_info.begin_season)
            if (meta_info.end_season is not None or meta_info.begin_season <= 1
                    or type(count) is not int or count <= 0 or max(episodes) <= count):
                return NumberingResult(NumberingState.NOT_REQUESTED)
        if target_season is None and meta_info.begin_season is not None:
            target_season = meta_info.begin_season
        unresolved = NumberingResult(NumberingState.UNRESOLVED, "总集号缺少完整的分季集数或目标单集证据")
        if target_season is None:
            first_count = counts.get(1)
            # Ordinary first-season episodes retain their existing numbering;
            # only totals beyond a known first season need automatic conversion.
            if type(first_count) is not int or first_count <= 0 or max(episodes) <= first_count:
                return NumberingResult(NumberingState.NOT_REQUESTED)
            offset = 0
            expected_season = 1
            for number in sorted(number for number in counts if number > 0):
                count = counts[number]
                if number != expected_season or type(count) is not int or count <= 0:
                    return unresolved
                if min(episodes) <= offset + count:
                    # A merged file spanning seasons has no single season target.
                    if max(episodes) > offset + count:
                        return unresolved
                    target_season = number
                    break
                offset += count
                expected_season += 1
            if target_season is None:
                return unresolved
        if valid_episodes is None:
            detail = self.get_tmdb_tv_season_detail(info.get("id"), int(target_season)) or {}
            valid_episodes = {item.get("episode_number") for item in detail.get("episodes", [])}
        # Some providers keep absolute episode numbers inside a season (for
        # example S23E1179). Use their actual numbers before subtracting counts.
        mapped = (episodes if set(episodes).issubset(valid_episodes) else
                  self.__convert_absolute_episodes(meta_info, info, episodes,
                      target_season=target_season, valid_episodes=valid_episodes))
        if not mapped:
            return unresolved
        if meta_info.begin_season == target_season and mapped == episodes:
            return NumberingResult.verified(meta_info, info)
        meta_info.begin_season, meta_info.end_season, meta_info.total_seasons = target_season, None, 1
        meta_info.begin_episode = mapped[0]
        meta_info.end_episode = mapped[-1] if len(mapped) > 1 else None
        meta_info.total_episodes = len(mapped)
        meta_info.note["absolute_episode_mapping"] = {
            "tmdb_id": info.get("id"), "target_season": target_season,
            "source_episodes": episodes, "target_episodes": mapped
        }
        log.info("【Meta】动漫按前季集数换算总集号：%s -> S%s %s"
                 % (episodes, str(target_season).rjust(2, "0"), mapped))
        return NumberingResult.verified(meta_info, info)

    def __convert_absolute_episodes(self, meta_info, info, episodes, target_season=None, valid_episodes=None):
        """
        发布方按绝对集号编号、TMDB 按期分季时，用前几季集数之和换算并核对目标季集列表。
        """
        target_season = meta_info.begin_season if target_season is None else target_season
        if target_season is None or int(target_season) <= 1:
            return None
        counts = {item.get("season_number"): item.get("episode_count")
                  for item in (info.get("seasons") or [])}
        prior_seasons = list(range(1, int(target_season)))
        if not all(isinstance(counts.get(number), int) and counts.get(number) > 0
                   for number in prior_seasons):
            return None
        offset = sum(counts[number] for number in prior_seasons)
        if offset <= 0:
            return None
        mapped = [episode - offset for episode in episodes]
        if any(episode < 1 for episode in mapped):
            return None
        if valid_episodes is None:
            detail = self.get_tmdb_tv_season_detail(info.get("id"), int(target_season)) or {}
            valid_episodes = {item.get("episode_number") for item in detail.get("episodes", [])}
        if not valid_episodes or not set(mapped).issubset(valid_episodes):
            return None
        return mapped

    @staticmethod
    def __suggest_episode_mapping(meta_info, info, release_season, episodes):
        return ('{"tmdb_id": %s, "source_season": %s, "source_begin": %s, "source_end": %s, '
                '"target_season": %s, "offset": 0}  # offset = 目标季集号 - 发布集号'
                % (info.get("id"), release_season, min(episodes), max(episodes),
                   meta_info.begin_season if meta_info.begin_season is not None else "?"))

    def _resolve_llm_numbering(self, meta_info, info):
        """
        采用经校验的 LLM 季号：季号需存在于该作品的季列表，集号需存在于该季的集列表。
        仅当作品级季集映射规则未命中时生效。
        """
        if not info or meta_info.type == MediaType.MOVIE:
            return NumberingResult(NumberingState.NOT_REQUESTED)
        llm_note = {}
        if isinstance(getattr(meta_info, "note", None), dict):
            llm_note = meta_info.note.get("llm") or {}
        if not isinstance(llm_note, dict) or not llm_note.get("season_verified"):
            return NumberingResult(NumberingState.NOT_REQUESTED)
        # One verified season cannot represent an explicit multi-season release.
        # Preserve the range for the downstream task/file checks.
        if len(meta_info.get_season_list()) > 1:
            return NumberingResult(NumberingState.UNRESOLVED, "LLM 单季目标不能替代原始多季范围")
        season = llm_note.get("tmdb_season")
        if season is None:
            return NumberingResult(NumberingState.UNRESOLVED, "LLM 已请求季绑定但缺少目标季号")
        if str(llm_note.get("tmdb_id")) != str(info.get("id")):
            log.warn(llm_log_message("Meta", "LLM季号与已识别作品不一致，暂不采用：%s" % season))
            return NumberingResult(NumberingState.NOT_REQUESTED)
        detail = self.get_tmdb_tv_season_detail(info.get("id"), int(season)) or {}
        valid_episodes = {ep.get("episode_number") for ep in detail.get("episodes", [])}
        if not valid_episodes:
            return NumberingResult(NumberingState.UNRESOLVED, "LLM 目标季集列表不可用，保留源文件待重试")
        episodes = meta_info.get_episode_list()
        applied_episode = None
        llm_episode = llm_note.get("tmdb_episode")
        # A scalar LLM target cannot represent a multi-episode release. Validate
        # every episode below, including any absolute-to-season conversion.
        if len(episodes) <= 1 and llm_episode is not None:
            if int(llm_episode) not in valid_episodes:
                return NumberingResult(NumberingState.UNRESOLVED, "LLM 目标单集不在目标季列表中")
            applied_episode = int(llm_episode)
            meta_info.begin_episode = applied_episode
            meta_info.end_episode = None
            meta_info.total_episodes = 1
        elif episodes and not set(episodes).issubset(valid_episodes):
            if meta_info.begin_season in (None, int(season)):
                # A verified season alone does not turn a release total into a
                # season-local episode. Require the same conversion as preview.
                absolute = self._resolve_absolute_numbering(meta_info, info, target_season=int(season),
                                                            valid_episodes=valid_episodes)
                if absolute.state != NumberingState.VERIFIED:
                    return NumberingResult(NumberingState.UNRESOLVED, "目标季无法核验完整发布集号")
            else:
                log.warn(llm_log_message("Meta", "LLM季号已验证但集号%s不在该季集列表中，保留原集号" % episodes))
        note = dict(meta_info.note or {})
        note["season_binding"] = {
            "tmdb_id": info.get("id"),
            "tmdb_season": int(season),
            "tmdb_season_name": llm_note.get("tmdb_season_name"),
            "tmdb_episode": applied_episode,
            "evidence": llm_note.get("season_evidence"),
            "release_season": llm_note.get("release_season")
        }
        meta_info.note = note
        meta_info.begin_season = int(season)
        meta_info.end_season = None
        meta_info.total_seasons = 1
        log.info(llm_log_message("Meta", "采用LLM判定的季号：S%s%s（依据：%s，标题季标记：%s）"
                 % (str(season).rjust(2, "0"),
                    "E%s" % applied_episode if applied_episode else "",
                    llm_note.get("season_evidence") or "llm",
                    llm_note.get("release_season"))))
        return NumberingResult.verified(meta_info, info)

    def __extract_llm_tmdb_target(self, meta_info, mtype_hint=None):
        if not meta_info:
            return None, None
        llm_note = {}
        if isinstance(meta_info.note, dict):
            llm_note = meta_info.note.get("llm") or {}
        if not isinstance(llm_note, dict):
            return None, None
        tmdb_id = llm_note.get("tmdb_id")
        if not tmdb_id:
            return None, None
        try:
            tmdb_id = int(tmdb_id)
        except Exception:
            return None, None
        if tmdb_id <= 0:
            return None, None
        tmdb_type = str(llm_note.get("tmdb_type") or "").strip().lower()
        if tmdb_type == "movie":
            mtype = MediaType.MOVIE
        elif tmdb_type == "tv":
            mtype = MediaType.TV
        else:
            mtype = self.__resolve_tmdb_mtype(meta_type=meta_info.type, hint_type=mtype_hint)
        expected_type = self.__resolve_tmdb_mtype(meta_type=meta_info.type, hint_type=mtype_hint)
        # 没有集号的动漫发布（剧场版 BD 等）允许绑定经候选列表验证的电影
        anime_movie = (mtype == MediaType.MOVIE and not mtype_hint
                       and meta_info.type == MediaType.ANIME
                       and getattr(meta_info, "begin_episode", None) is None
                       and llm_note.get("candidate_verified"))
        if (expected_type and mtype != expected_type and not anime_movie
                and (mtype_hint or meta_info.type != MediaType.MOVIE)):
            log.warn(llm_log_message("Meta", "LLM候选类型与作品类型冲突，回退名称检索"))
            return None, None
        # 仅接受经外部候选列表验证的ID，不能凭LLM生成的数字直接绑定作品。
        if not llm_note.get("candidate_verified"):
            return None, None
        return tmdb_id, mtype

    def __search_media_with_name(self, meta_info, query_name, strict=None, allow_aliases=True,
                                 chinese=True, append_to_response=None, queried=None):
        """
        根据指定检索词执行媒体检索（含 tmdbweb/关键词辅助）
        """
        if not meta_info or not query_name:
            return {}
        queried = queried if queried is not None else set()
        query_key = (StringUtils.handler_special_chars(query_name).upper(), meta_info.type,
                     meta_info.year, tuple(meta_info.get_season_list()), tuple(meta_info.get_episode_list()),
                     strict, chinese, append_to_response, allow_aliases)
        if query_key in queried:
            return {}
        queried.add(query_key)

        checked_candidates = {}

        def check_tv_candidate(candidate):
            if not candidate or not candidate.get("id"):
                return None
            key = str(candidate["id"])
            if key not in checked_candidates:
                detail = self.__candidate_detail(MediaType.TV, candidate["id"],
                                                 chinese=chinese, append_to_response=append_to_response)
                if not detail or not isinstance(detail.get("seasons"), list):
                    # Unavailable evidence is not a disproved identity. Retain
                    # the original candidate for the normal fail-closed path,
                    # rather than switching works because one lookup failed.
                    raise RecognitionPending("候选作品详情或季清单不可用，保留待确认")
                # Candidate attempts must not mutate the live release numbering
                # or leak a rejected mapping into the next work. The selected
                # candidate is prepared once on the live object by the caller.
                probe = copy.copy(meta_info)
                probe.note = copy.deepcopy(getattr(meta_info, "note", None) or {})
                evidence = {}
                valid = self._prepare_media_identity(probe, detail, mtype_hint=meta_info.type, evidence=evidence)
                # Numbering lookup/configuration failures are UNKNOWN, just as
                # in ordinal resolution. Only a definite identity mismatch may
                # advance to a different work from the same search response.
                if valid:
                    checked_candidates[key] = detail
                elif evidence.get("state") == Evidence.INVALID:
                    checked_candidates[key] = None
                else:
                    raise RecognitionPending(probe.skip_reason or "候选作品的季集证据不足，保留待确认")
            return checked_candidates[key]

        check_tv_candidate.detail_options = dict(chinese=chinese, append_to_response=append_to_response)
        if general_only():
            check_tv_candidate.release = meta_info.org_string
            check_tv_candidate.review = getattr(meta_info, "_review_candidates", None)

        if meta_info.type not in [MediaType.TV, MediaType.ANIME] and not meta_info.year:
            file_media_info = self.__search_multi_tmdb(file_media_name=query_name)
        else:
            if meta_info.type in [MediaType.TV, MediaType.ANIME]:
                file_media_info = self.__search_tmdb(file_media_name=query_name,
                                                     first_media_year=meta_info.year,
                                                     search_type=MediaType.TV,
                                                     media_year=meta_info.year,
                                                     season_number=meta_info.begin_season,
                                                     anime_only=meta_info.type == MediaType.ANIME,
                                                     candidate_check=check_tv_candidate)
                inferred_year = (getattr(meta_info, "note", None) or {}).get("llm", {}).get("inferred_year")
                if not file_media_info and meta_info.year and (
                        inferred_year or (self._rmt_match_mode == MatchMode.NORMAL and not strict)):
                    file_media_info = self.__search_tmdb(file_media_name=query_name,
                                                         search_type=MediaType.TV,
                                                         anime_only=meta_info.type == MediaType.ANIME,
                                                         candidate_check=check_tv_candidate)
            else:
                file_media_info = self.__search_tmdb(file_media_name=query_name,
                                                     first_media_year=meta_info.year,
                                                     search_type=MediaType.MOVIE)
                if not file_media_info:
                    file_media_info = self.__search_tmdb(file_media_name=query_name,
                                                         first_media_year=meta_info.year,
                                                         search_type=MediaType.TV)
                if not file_media_info and self._rmt_match_mode == MatchMode.NORMAL and not strict:
                    file_media_info = self.__search_multi_tmdb(file_media_name=query_name)

        if not file_media_info and self._search_tmdbweb:
            file_media_info = self.__search_tmdb_web(file_media_name=query_name, mtype=meta_info.type)

        if not file_media_info and self._search_keyword:
            cache_name = cacheman["tmdb_supply"].get(query_name)
            is_movie = False
            if not cache_name:
                cache_name, is_movie = self.__search_engine(query_name)
                cacheman["tmdb_supply"].set(query_name, cache_name)
            if cache_name:
                log.info("【Meta】开始辅助查询：%s ..." % cache_name)
                if meta_info.type in (MediaType.TV, MediaType.ANIME):
                    file_media_info = self.__search_tmdb(
                        file_media_name=cache_name, search_type=MediaType.TV,
                        first_media_year=meta_info.year, media_year=meta_info.year,
                        season_number=meta_info.begin_season,
                        anime_only=meta_info.type == MediaType.ANIME, candidate_check=check_tv_candidate)
                elif is_movie:
                    file_media_info = self.__search_tmdb(file_media_name=cache_name, search_type=MediaType.MOVIE)
                else:
                    file_media_info = self.__search_multi_tmdb(file_media_name=cache_name)
        if not file_media_info and allow_aliases:
            aliases = {}
            if not general_only():
                aliases.update(DEFAULT_NAME_ALIASES)
                aliases.update((Config().get_config("media") or {}).get("name_aliases") or {})
            # 规则名与 LLM 名都作为检索词试一次，避免某一侧译名失配导致整条识别失败
            llm_note = (getattr(meta_info, "note", None) or {}).get("llm") or {}
            fallback_names = [aliases.get(query_name), getattr(meta_info, "en_name", None)]
            for key in ("rule_names", "llm_names"):
                names = llm_note.get(key)
                if isinstance(names, list):
                    fallback_names.extend(names)
            for name in fallback_names:
                if name and not self.__is_same_search_name(query_name, name):
                    file_media_info = self.__search_media_with_name(
                        meta_info, name, strict=strict, allow_aliases=False,
                        chinese=chinese, append_to_response=append_to_response, queried=queried)
                    if file_media_info:
                        break
        return file_media_info

    def __confirm_search_result(self, meta_info, file_media_info,
                                chinese=True, append_to_response=None, mtype_hint=None, validate_year=False):
        """
        返回 (候选, 证据状态)；只有未命中或明确不符才能继续名称兜底。
        成功候选已完成季集映射，未知结果必须保源，不能授权改绑另一作品。
        """
        if not file_media_info:
            return {}, Evidence.INVALID
        if not file_media_info.get("genres"):
            file_media_info = self.__candidate_detail(file_media_info.get("media_type"),
                                                      file_media_info.get("id"),
                                                      chinese=chinese,
                                                      append_to_response=append_to_response)
        if not file_media_info:
            meta_info.skip_reason = "候选作品详情不可用，保留待确认"
            return {}, Evidence.UNKNOWN
        if (validate_year and file_media_info.get("media_type") == MediaType.TV and meta_info.year
                and not (meta_info.note or {}).get("llm", {}).get("inferred_year")):
            try:
                if not self.__llm_year_matches(meta_info, file_media_info):
                    return {}, Evidence.INVALID
            except RecognitionPending as error:
                meta_info.skip_reason = str(error)
                return {}, Evidence.UNKNOWN
        evidence = {}
        if not self._prepare_media_identity(meta_info, file_media_info, mtype_hint=mtype_hint, evidence=evidence):
            # Explain missing evidence separately from a disproved identity.
            reason = ("候选证据不足，保留待确认" if evidence.get("state") == Evidence.UNKNOWN
                      else "候选与发布名不符，放弃候选")
            log.warn("【Meta】%s 的TMDB%s：%s" % (getattr(meta_info, "org_string", "") or "",
                     reason, file_media_info.get("name") or file_media_info.get("title") or ""))
            if evidence["state"] == Evidence.UNKNOWN:
                meta_info.skip_reason = reason
            return {}, evidence["state"]
        return file_media_info, Evidence.VALID

    def __search_media_by_alias_candidates(self, meta_info, strict=None,
                                           chinese=True, append_to_response=None, mtype_hint=None, queried=None):
        """
        TMDB 名称检索未命中时，合并 Bangumi 候选名对应的作品，唯一确认后采用。

        案例：zh-CN 下用 “Hundred” 搜不到《百武装战记》(66109)，只能搜到同名剧集；
        Bangumi 候选里有中文名与原名，用它检索即可命中正确条目。
        """
        if not meta_info:
            return {}
        query_name = meta_info.get_name()
        if not query_name:
            return {}
        try:
            alias_names = LLMMetaParser().get_alias_candidates(
                title=query_name, subtitle=getattr(meta_info, "subtitle", None))
        except RecognitionPending:
            raise
        except Exception as err:
            log.debug("【Meta】外部候选名称检索失败：%s" % str(err))
            return {}
        accepted = {}
        for name in dict.fromkeys(alias_names or []):
            if not name or self.__is_same_search_name(query_name, name):
                continue
            # External names can belong to different subjects, not merely to
            # one work. Validate each interpretation without mutating the live
            # release, and commit numbering only after identity is unique.
            probe = copy.copy(meta_info)
            probe.note = copy.deepcopy(meta_info.note)
            file_media_info, state = self.__confirm_search_result(
                probe,
                self.__search_media_with_name(meta_info=probe, query_name=name,
                                              strict=strict, allow_aliases=False,
                                              chinese=chinese, append_to_response=append_to_response, queried=queried),
                chinese=chinese, append_to_response=append_to_response, mtype_hint=mtype_hint)
            if state == Evidence.UNKNOWN:
                meta_info.skip_reason = probe.skip_reason
                return {}
            if file_media_info:
                accepted[identity(file_media_info)] = (file_media_info, probe)
                if len(accepted) > 1:
                    meta_info.skip_reason = "外部候选名称对应多部作品，保留待确认"
                    return {}
        if accepted:
            file_media_info, probe = next(iter(accepted.values()))
            meta_info.__dict__.update(probe.__dict__)
            return file_media_info
        return {}

    def prepare_bound_release(self, meta_info, bound_info, mtype_hint=None):
        """
        An independently matched work (IMDb) still needs this release's numbering
        and the same final admission as name and file recognition.
        """
        if not bound_info:
            return False
        note = meta_info.note or {}
        # An explicit type (including ANIME's animation genre) constrains the
        # identity check and the final admission alike.
        if any(note.get(key) for key in ("ordinal_candidates", "ordinal_default")):
            prepared = self.resolve_ordinal_identity(meta_info, bound=bound_info, mtype_hint=mtype_hint)
            if prepared and not meta_info.note.get("ordinal_resolution"):
                # The compatibility default still needs the original identity
                # and number-mapping checks; it is not a bypass.
                prepared = self._prepare_media_identity(meta_info, bound_info, mtype_hint=mtype_hint)
        else:
            prepared = self._prepare_media_identity(meta_info, bound_info, mtype_hint=mtype_hint)
        if not prepared:
            return False
        meta_info.set_tmdb_info(bound_info)
        self._finalize_recognition(meta_info, mtype_hint=mtype_hint)
        return not meta_info.skip_reason

    def resolve_ordinal_identity(self, meta_info, bound=None, mtype_hint=None,
                                 evidence_cache=None, manual=None):
        """Shared by name lookup, bound files and IMDb; never stores work-cache proof."""
        resolver = OrdinalResolver(self, evidence_cache)
        defaults = (meta_info.note or {}).get("ordinal_default")
        if defaults and bound and manual is None:
            # Two digits incur no new query unless the bound work supplies contrary
            # title evidence. Manual targets always take precedence over this default.
            if not resolver.prefers_alternate(meta_info, bound):
                return bound
        return resolver.resolve(meta_info, bound=bound, mtype_hint=mtype_hint, manual=manual)

    def __search_media_info(self, meta_info, **options):
        """Do not collapse provider/candidate UNKNOWN into an ordinary search miss."""
        try:
            return self.__lookup_media_identity(meta_info, **options)
        except RecognitionPending as error:
            meta_info.skip_reason = str(error)
            return {}

    def __lookup_media_identity(self, meta_info, mtype_hint=None, strict=None,
                            chinese=True, append_to_response=None, evidence_cache=None, manual=None):
        """
        按发布名检索作品：LLM 直出 ID → 名称检索 → 中文兜底 → 外部（Bangumi）候选名。
        每个候选只准备一次作品身份（含季集映射），明确不符才继续兜底，证据不足保留待确认；
        返回的结果已完成准备，调用方不能再次准备，否则会重复偏移集号。
        """
        if ((meta_info.note or {}).get("ordinal_candidates")
                or (manual and (meta_info.note or {}).get("ordinal_default"))):
            return self.resolve_ordinal_identity(meta_info, mtype_hint=mtype_hint,
                                                 evidence_cache=evidence_cache, manual=manual)
        file_media_info = None
        queried = set()
        llm_tmdb_id, llm_tmdb_type = self.__extract_llm_tmdb_target(meta_info=meta_info,
                                                                    mtype_hint=mtype_hint)
        if llm_tmdb_id:
            log.info(llm_log_message("Meta", "尝试使用LLM直出TMDBID：%s ..." % llm_tmdb_id))
            file_media_info, state = self.__confirm_search_result(
                meta_info, {"id": llm_tmdb_id, "media_type": llm_tmdb_type},
                chinese=chinese, append_to_response=append_to_response, mtype_hint=mtype_hint,
                validate_year=True)
            if state == Evidence.UNKNOWN:
                return {}
            if not file_media_info:
                log.warn(llm_log_message("Meta", "LLM直出TMDBID无效或未命中，回退名称检索：%s" % llm_tmdb_id))
        main_query_name = meta_info.get_name()
        if not file_media_info:
            file_media_info, state = self.__confirm_search_result(
                meta_info,
                self.__search_media_with_name(meta_info=meta_info,
                                              query_name=main_query_name,
                                              strict=strict, chinese=chinese,
                                              append_to_response=append_to_response, queried=queried),
                chinese=chinese,
                append_to_response=append_to_response,
                mtype_hint=mtype_hint)
            if state == Evidence.UNKNOWN:
                return {}
        # 主检索失败或候选与发布名不符时，尝试使用中文名兜底检索
        cn_fallback_name = None
        if not file_media_info:
            cn_fallback_name = self.__extract_cn_fallback_name(meta_info)
            if cn_fallback_name and not self.__is_same_search_name(main_query_name, cn_fallback_name):
                log.info("【Meta】%s 使用中文兜底识别：%s" % (main_query_name, cn_fallback_name))
                file_media_info, state = self.__confirm_search_result(
                    meta_info,
                    self.__search_media_with_name(meta_info=meta_info,
                                                  query_name=cn_fallback_name,
                                                  strict=strict, chinese=chinese,
                                                  append_to_response=append_to_response, queried=queried),
                    chinese=chinese,
                    append_to_response=append_to_response,
                    mtype_hint=mtype_hint)
                if state == Evidence.UNKNOWN:
                    return {}
                if file_media_info:
                    meta_info.cn_name = cn_fallback_name
            # 双重失败时默认展示中文名
            if not file_media_info and cn_fallback_name:
                meta_info.cn_name = cn_fallback_name
                meta_info.en_name = None
        # 仍没有结果时，用 Bangumi 候选名（中文名/原名）再查一次 TMDB
        if not file_media_info:
            file_media_info = self.__search_media_by_alias_candidates(
                meta_info=meta_info,
                strict=strict,
                chinese=chinese,
                append_to_response=append_to_response,
                mtype_hint=mtype_hint, queried=queried)
        return file_media_info or {}

    def _recognize_guarded(self, prepared, settings, *, subtitle=None, hint=None,
                           chinese=True, append=None, path=None, context=None, use_llm=True):
        result = self._recognize_primary(prepared, settings, subtitle=subtitle, hint=hint,
                                         chinese=chinese, append=append, path=path, context=context, use_llm=use_llm)
        reason = getattr(result, "skip_reason", None)
        if (not reason or settings.get("general_only") is not True or not use_llm
                or not LLMMetaParser().can_review_candidates() or hint == MediaType.MOVIE
                or not reason.startswith(("候选详情读取已达上限", "存在证据不足的同名候选", "多部作品名称",
                                          "文件或发布标题标明的集号", "外部候选名称对应多部作品",
                                          "完整标题与候选身份冲突", "原始发布名与候选作品缺少",
                                          "Bangumi 候选检索不可用", "篇章下另含子标题", "篇章与明确季号冲突",
                                          "作品或季集信息不足"))):
            return result
        from app.media.meta.extended_review import second_opinion
        try:
            checked = second_opinion(self, prepared["title"], prepared, subtitle, hint, path, context,
                                     self.__candidate_all_names, self.__candidate_detail)
            return checked or result
        except Exception as exc:
            log.warn("【Meta】二次复核未能确认作品 (%s)" % type(exc).__name__)
            return result

    def _recognize_primary(self, prepared, settings, *, subtitle=None, hint=None,
                           chinese=True, append=None, path=None, context=None, use_llm=True):
        """Rules first, optional language model second. No mutable identity cache here."""
        from app.media.meta import release_guard as guard

        original = prepared["original"]
        text = guard.clean_title(prepared["title"])
        general_mode = settings.get("general_only") is True
        context = context or {}

        def reject(reason):
            log.warn("【Meta】自动识别需复核：%s" % reason)
            retained = MetaBase(original, subtitle, bool(path))
            retained.skip_reason = reason
            retained.note["recognition_path"] = "unconfirmed"
            return retained

        def parse(use_llm):
            return MetaInfo(original, subtitle=subtitle, mtype=hint, use_llm=use_llm,
                            _prepared=prepared)

        def verified(meta, info, via, rule=None):
            if meta.skip_reason:
                raise guard.Unconfirmed(meta.skip_reason)
            if not rule:
                names = self.__candidate_all_names(info)
                if via != "context_review":
                    guard.prepare_ordinary(meta, info, text, bool(path))
                    target = general.refine(meta, info, text, names, self.tv) if general_mode else None
                    guard.check_numbers(text, meta, bool(path), verified_season=target)
                source = general.base(text) if general_mode else text
                if not guard.title_supported(source, [meta.cn_name, meta.en_name], names) and not (
                        general_mode and general.combined_title(source, info)):
                    raise guard.Unconfirmed("原始发布名与候选作品缺少独立名称证据")
            guard.validate(meta, info, self.get_tmdb_tv_season_detail, hint=hint, context=context,
                           rule=rule, is_file=bool(path), text=text)
            # Seal the checked output for master’s downstream admission and selection checks.
            meta._numbering_result = NumberingResult.verified(meta, info)
            meta.set_tmdb_info(info)
            self._finalize_recognition(meta, file=bool(path), mtype_hint=hint)
            if meta.skip_reason:
                raise guard.Unconfirmed(meta.skip_reason)
            if not meta.tmdb_info or meta.tmdb_id != info.get("id"):
                raise guard.Unconfirmed("作品类型与文件内容冲突")
            meta.note["recognition_path"] = via
            return meta

        try:
            if len(text) > 4000:
                return reject("发布名过长，无法安全核验")
            if re.search(r"(?i)\[\s*\d+[-~]\d+\s*[+]\s*(?:SP|OVA|OAD)\b", text):
                return reject("合集同时包含正片及特别篇，需分别确认")
            rule = None if general_mode else guard.select_rule(text, settings.get("rules", []))
            meta = parse(False)
            if rule:
                guard.apply_rule(meta, rule, text, bool(path))
                kind = MediaType.MOVIE if rule["type"] == "movie" else MediaType.TV
                info = self.get_tmdb_info(kind, rule["tmdb_id"], chinese=chinese, append_to_response=append)
                return verified(meta, info, "release_rule", rule)

            guard.isolate_air_year(meta, text)
            air_year = meta.note.get("episode_air_year")
            if (path and (context.get("tmdb_info") or {}).get("media_type") == MediaType.TV
                    and not meta.get_episode_list() and guard.numbering(text)[1] is None):
                return reject("单文件缺少明确集号，不能套用下载任务编号")

            # Do not let a weak match overwrite an authoritative download task.
            # Look up the source separately; require agreement with the task below.
            for fallback in (False, True):
                if fallback:
                    if not use_llm or not LLMMetaParser().is_enabled():
                        break
                    meta = parse(True)
                    if air_year:
                        meta.note["episode_air_year"] = air_year
                    if not (meta.note.get("llm") or {}).get("applied"):
                        break
                if meta.skip_reason or not meta.get_name():
                    continue
                review = general_mode and not fallback and use_llm and LLMMetaParser().can_review_candidates()
                if review:
                    meta._review_candidates = []
                info = self.__search_media_info(meta_info=meta, mtype_hint=hint,
                                                strict=True, chinese=chinese,
                                                append_to_response=append)
                candidates = vars(meta).pop("_review_candidates", [])
                if meta.skip_reason:
                    if candidates and meta.skip_reason.startswith(("多部作品名称精确匹配", "存在证据不足的同名候选")):
                        from app.media.meta.context_review import review as review_candidates
                        guard.check_numbers(text, meta, bool(path))
                        picked = review_candidates(meta, text, candidates, self.get_tmdb_tv_season_detail,
                                                   self.__candidate_all_names)
                        if picked:
                            return verified(meta, picked, "context_review")
                    return reject(meta.skip_reason)
                if not info:
                    continue
                return verified(meta, info, "llm" if fallback else "rules")
            return reject("作品或季集信息不足，保留待确认")
        except guard.Unconfirmed as exc:
            return reject(str(exc))
        except Exception as exc:
            # No partial metadata and no API credential-bearing exception strings.
            return reject("自动识别校验中断（%s）" % type(exc).__name__)

    @_shares_candidate_details
    def get_media_info(self, title,
                       subtitle=None,
                       mtype=None,
                       strict=None,
                       cache=True,
                       chinese=True,
                       append_to_response=None, *, use_llm=True):
        """
        只有名称信息，判别是电影还是电视剧并搜刮TMDB信息，用于种子名称识别
        :param title: 种子名称
        :param subtitle: 种子副标题
        :param mtype: 类型：电影、电视剧、动漫
        :param strict: 是否严格模式，为true时，不会再去掉年份再查一次
        :param cache: 是否使用缓存，默认TRUE
        :param chinese: 原标题为英文时是否从别名中检索中文名称
        :param append_to_response: 额外查询的信息
        :param use_llm: 只读详情使用规则解析；主动识别沿用 LLM 配置
        :return: 带有TMDB信息的MetaInfo对象
        """
        # 独立识别不应用转移忽略词；文件整理入口负责配置过滤。
        if not self.tmdb:
            log.error("【Meta】TMDB API Key 未设置！")
            return None
        if not title:
            return None
        from app.media.meta.release_guard import settings
        guard = settings()
        prepared = prepare_title(title) if guard.get("enabled") else None
        if prepared and not prepared["fractional"] and not prepared["special"]:
            return self._recognize_guarded(prepared, guard, subtitle=subtitle, hint=mtype,
                                           chinese=chinese, append=append_to_response, use_llm=use_llm)
        meta_info = MetaInfo(title, subtitle=subtitle, mtype=mtype, use_llm=use_llm, _prepared=prepared)
        if requires_confirmation(meta_info) and not (meta_info.note or {}).get("fractional_episode"):
            return self._finalize_recognition(
                SpecialResolver(self).resolve(meta_info, mtype_hint=mtype), mtype_hint=mtype)
        if not meta_info.get_name() or not meta_info.type:
            log.warn("【Rmt】%s 未识别出有效信息！" % meta_info.org_string)
            return None
        if mtype:
            meta_info.type = mtype
        media_key = self.__make_cache_key(meta_info)
        file_media_info = None
        need_search = True
        cache_info = self.get_cache_info(meta_info) if cache else {}
        if cache_info.get("id"):
            # 缓存只确认作品，本条资源的季集映射仍需重新核验
            file_media_info, need_search = self.__load_cached_identity(
                meta_info, cache_info, media_key, mtype_hint=mtype,
                chinese=chinese, append_to_response=append_to_response)
        if need_search:
            # 返回结果已完成身份准备，不能再次准备
            file_media_info = self.__search_media_info(meta_info=meta_info,
                                                       mtype_hint=mtype,
                                                       strict=strict,
                                                       chinese=chinese,
                                                       append_to_response=append_to_response)
        # 赋值TMDB信息并返回
        meta_info.set_tmdb_info(file_media_info)
        if (meta_info.note or {}).get("fractional_episode"):
            if (not self._reject_multiseason_fractional(meta_info)
                    and not self._confirm_fractional_episode(meta_info, file_media_info)):
                meta_info.skip_reason = (meta_info.note["fractional_episode"].get("reason")
                                         or "小数集缺少唯一且可核验的 TMDB 单集映射")
        self._finalize_recognition(meta_info, mtype_hint=mtype)
        if (need_search and file_media_info and meta_info.tmdb_info and not meta_info.skip_reason
                and self.__cacheable_release(meta_info)):
            self.__insert_media_cache(media_key=media_key, file_media_info=file_media_info)
        return meta_info

    def __insert_media_cache(self, media_key, file_media_info):
        """
        将TMDB信息插入缓存
        """
        if file_media_info:
            # 缓存标题
            cache_title = file_media_info.get(
                "title") if file_media_info.get(
                "media_type") == MediaType.MOVIE else file_media_info.get("name")
            # 缓存年份
            cache_year = file_media_info.get('release_date') if file_media_info.get(
                "media_type") == MediaType.MOVIE else file_media_info.get('first_air_date')
            if cache_year:
                cache_year = cache_year[:4]
            # 缓存类型：需要判断是否为动漫
            cache_type = file_media_info.get("media_type")
            if cache_type == MediaType.TV:
                # 检查是否为动漫（genre_ids 包含 16）
                genre_ids = file_media_info.get("genre_ids")
                if not genre_ids and file_media_info.get("genres"):
                    genre_ids = [g.get("id") for g in file_media_info.get("genres") if g.get("id")]
                if genre_ids:
                    if isinstance(genre_ids, list):
                        genre_ids = [str(val).upper() for val in genre_ids]
                    else:
                        genre_ids = [str(genre_ids).upper()]
                    if set(genre_ids).intersection(set(ANIME_GENREIDS)):
                        cache_type = MediaType.ANIME
            self.meta.update_meta_data({
                media_key: {
                    "id": file_media_info.get("id"),
                    "type": cache_type,
                    "year": cache_year,
                    "title": cache_title,
                    "poster_path": file_media_info.get("poster_path"),
                    "backdrop_path": file_media_info.get("backdrop_path")
                }
            })
        else:
            self.meta.update_meta_data({media_key: {'id': 0}})

    @staticmethod
    def _finalize_recognition(meta_info, file=False, mtype_hint=None):
        """The sole final admission check, shared by title and file entry points."""
        reason = download_block_reason(meta_info, allow_extra=file)
        numbering = getattr(meta_info, "_numbering_result", None)
        if (not reason and meta_info.tmdb_info and not (meta_info.note or {}).get("extra")
                and not (numbering and numbering.authorizes_season(meta_info, meta_info.tmdb_info))
                and not Media.__known_seasons_match(meta_info, meta_info.tmdb_info)):
            reason = "最终季号未获作品季清单确认，保留源文件"
        if not reason and mtype_hint and meta_info.tmdb_info:
            expected = Media.__resolve_tmdb_mtype(meta_type=mtype_hint)
            actual = Media.__resolve_tmdb_mtype(meta_type=meta_info.tmdb_info.get("media_type"))
            if expected != actual:
                reason = "最终作品类型与明确指定的类型冲突"
            elif mtype_hint == MediaType.ANIME and Media.__lacks_anime_genre(meta_info.tmdb_info):
                reason = "最终作品缺少所要求的动画分类"
        if reason:
            meta_info.skip_reason = reason
        elif (file and meta_info.tmdb_info and meta_info.type != MediaType.MOVIE
              and not (meta_info.note or {}).get("extra")):
            if not meta_info.get_episode_list():
                meta_info.skip_reason = "单文件缺少可验证集号，保留源文件"
            elif len(meta_info.get_season_list()) != 1:
                meta_info.skip_reason = "单文件包含多季集号，无法确定目标季，请手动指定单季"
        return meta_info

    def _apply_manual_numbering(self, meta_info, season, episodes=None, info=None, evidence_cache=None):
        """Apply per-file targets, verifying final ordinal numbers before mutation."""
        # Switching the form to movies may leave hidden EP fields populated.
        if meta_info.type == MediaType.MOVIE or (season is None and episodes is None):
            return
        target = copy.copy(meta_info)
        if season is not None:
            # A manual single season replaces any parsed season range.
            target.begin_season, target.end_season, target.total_seasons = season, None, 1
        if episodes is not None:
            begin, end = episodes
            target.begin_episode, target.end_episode = begin, end
            target.total_episodes = (end if end is not None else begin) - begin + 1
        ordinal = info and any(meta_info.note.get(key) for key in
                               ("ordinal_candidates", "ordinal_default", "ordinal_resolution"))
        if ordinal:
            # Reuse the same verifier and batch evidence as explicitly bound
            # ordinal files. A later override cannot reuse proof for old numbers.
            resolver = OrdinalResolver(self, evidence_cache)
            if resolver.validate(target, info, manual=True) != Evidence.VALID:
                meta_info.skip_reason = "人工序数季目标缺少可核验的作品或季集证据"
                return
        for field in ("begin_season", "end_season", "total_seasons",
                      "begin_episode", "end_episode", "total_episodes"):
            setattr(meta_info, field, getattr(target, field))
        if info:
            self._resolve_numbering(meta_info, info, manual=True,
                                    manual_season=season is not None or bool(ordinal))

    @staticmethod
    def _inherit_directory_identity(target, source):
        """Fill a missing title without detaching its interpretations from evidence."""
        season_fields = ("begin_season", "end_season", "total_seasons")
        episode_fields = ("begin_episode", "end_episode", "total_episodes")
        # A directory cannot supply an individual file's episode number. Nearer
        # explicit seasons also constrain every inherited title interpretation.
        retained = {field: getattr(target, field) for field in episode_fields}
        if target.begin_episode is not None:
            retained["total_episodes"] = len(target.get_episode_list())
        if target.begin_season is not None:
            retained.update({field: getattr(target, field) for field in season_fields})
        target.cn_name, target.en_name = source.cn_name, source.en_name
        if not target.year:
            target.year = source.year
        if target.type != MediaType.TV and source.type:
            target.type = source.type
        if target.begin_season is None:
            for field in season_fields:
                setattr(target, field, getattr(source, field))
            if source.begin_season is not None:
                target.note["directory_season"] = source.begin_season
        choices = source.note.get("ordinal_candidates") or source.note.get("ordinal_default")
        if choices:
            # The two-digit release default concerns that release's episode;
            # it cannot choose a directory's identity for a different child file.
            target.note["ordinal_candidates"] = [dict(fields, **retained) for fields in choices]
            target.skip_reason = "目录名称的序数季解释尚未唯一确认"

    @staticmethod
    def _inherit_directory_season(target, parent_name, mtype=None):
        """Use the same nearest-directory season hint with and without a bound work."""
        if (target.begin_season is not None
                or not re.search(r"(?i)(?:\bS\d{1,2}(?:\b|[ ._-])|\bSeason\b|季)", parent_name)):
            return
        # Generic staging directories must not trigger another title parse or
        # consume a second set of LLM release-extraction evidence.
        directory = MetaInfo(parent_name, mtype=mtype, use_llm=False)
        if directory.begin_season is None:
            return
        target.begin_season = directory.begin_season
        target.end_season = directory.end_season
        target.total_seasons = directory.total_seasons
        target.note["directory_season"] = directory.begin_season

    @staticmethod
    def _reject_multiseason_fractional(meta_info):
        """Do not collapse one fractional label that explicitly spans seasons."""
        fraction = (meta_info.note or {}).get("fractional_episode")
        if fraction and len(meta_info.get_season_list()) > 1:
            meta_info.skip_reason = "小数集来源包含多个发布季，不能安全映射为单季"
            return True
        return False

    @_shares_candidate_details
    def get_media_info_on_files(self,
                                file_list,
                                tmdb_info=None,
                                media_type=None,
                                season=None,
                                episode_format: EpisodeFormat = None,
                                chinese=True,
                                download_context=None, download_contexts=None,
                                bluray=False, check_files=True):
        """
        根据文件清单，搜刮TMDB信息，用于文件名称的识别
        :param file_list: 文件清单，如果是列表也可以是单个文件，也可以是一个目录
        :param tmdb_info: 如有传入TMDB信息则以该TMDB信息赋于所有文件，否则按名称从TMDB检索，用于手工识别时传入
        :param media_type: 媒体类型：电影、电视剧、动漫，如有传入以该类型赋于所有文件，否则按名称从TMDB检索并识别
        :param season: 季号，如有传入以该季号赋于所有文件，否则从名称中识别
        :param episode_format: EpisodeFormat
        :param chinese: 原标题为英文时是否从别名中检索中文名称
        :param bluray: 历史参数名，表示整盘目录（BDMV / VIDEO_TS）；目录不要求单文件集号
        :param check_files: 是否检查本地文件；种子清单仅做识别时为 False，不扫描本地目录
        :return: 带有TMDB信息的每个文件对应的MetaInfo对象字典
        """
        # Invalid batch parameters must fail before per-file exception handling hides them.
        season = EpisodeFormat.normalize_season(season)
        # 存储文件路径与媒体的对应关系
        if not self.tmdb:
            log.error("【Meta】TMDB API Key 未设置！")
            return {}
        return_media_infos = {}
        # 不是list的转为list
        if not isinstance(file_list, list):
            file_list = [file_list]
        # Prepare each filename once after user rules, then reuse evidence during parsing.
        prepared = {path: prepare_title(os.path.basename(path)) for path in file_list}
        fractions = {path: value["fractional"] for path, value in prepared.items()}
        specials = {path: value["special"] for path, value in prepared.items()}
        # Keep the directory form explicit at the admission boundary.  Direct
        # Media callers may pass an original-disc path without going through
        # FileTransfer, so do not rely solely on its optional hint.
        disc_paths = {path for path in file_list
                      if check_files and os.path.isdir(path) and PathUtils.get_disc_dir(path)}
        disc_parents = {}
        file_list = sorted(file_list, key=lambda path: (bool(fractions[path] or specials[path]), bool(fractions[path])))
        fractional_cache = {}
        task_identities = {}
        # 只按下载器提供的任务键分组，不能使用父目录或片名近似分组。
        for ctx in [download_context] + list((download_contexts or {}).values()):
            if ctx and ctx.get("task_key") and (ctx.get("tmdb_info") or {}).get("id"):
                task_identities.setdefault(ctx["task_key"], set()).add(identity(ctx["tmdb_info"]))
        confirmed_tasks = {}
        default_info, default_type, default_context = tmdb_info, media_type, download_context
        from app.media.meta.release_guard import settings
        guard = settings()
        # 遍历每个文件，看得出来的名称是不是不一样，不一样的先搜索媒体信息
        for file_path in file_list:
            identity_prepared = False
            pending_cache = None
            manual_cache = False
            tmdb_info, media_type, download_context = default_info, default_type, default_context
            context = (download_contexts or {}).get(file_path) or download_context
            try:
                if context:
                    download_context = context
                    context_info = context.get("tmdb_info")
                    task_key = context.get("task_key")
                    if (fractions[file_path] or specials[file_path]) and task_key and len(task_identities.get(task_key, set())) > 1:
                        raise ValueError("同一下载任务包含冲突作品身份")
                    if ((fractions[file_path] or specials[file_path]) and tmdb_info and context_info
                            and identity(tmdb_info) != identity(context_info)):
                        raise ValueError("手动绑定与下载任务作品身份冲突")
                    tmdb_info = context_info or tmdb_info or confirmed_tasks.get(task_key)
                    if tmdb_info:
                        media_type = tmdb_info.get("media_type") or media_type
                if check_files and not os.path.exists(file_path):
                    log.warn("【Meta】%s 不存在" % file_path)
                    if fractions[file_path] or specials[file_path]:
                        raise FileNotFoundError("特殊内容源文件已消失：%s" % file_path)
                    continue
                # 解析媒体名称
                # 先用自己的名称
                file_name = os.path.basename(file_path)
                # An empty formatter or a nonmatching rule is not an EP override.
                try:
                    begin, end = (episode_format.split_episode(file_name)
                                  if episode_format and media_type != MediaType.MOVIE
                                  and (tmdb_info or {}).get("media_type") != MediaType.MOVIE else (None, None))
                except ValueError as error:
                    # Direct recognition callers also get an explicit per-file failure,
                    # instead of losing the file or silently accepting a negative EP.
                    invalid = MetaBase(file_name, fileflag=True)
                    invalid.skip_reason = str(error)
                    return_media_infos[file_path] = invalid
                    continue
                episode_target = (begin, end) if begin is not None else None
                manual_episode = (season, begin, end) if episode_target is not None else None
                # Retained fields belong to the chosen title interpretation;
                # pass only explicit overrides into ordinal resolution.
                manual_numbering = {}
                if season is not None:
                    manual_numbering.update(begin_season=season, end_season=None, total_seasons=1)
                if episode_target is not None:
                    manual_numbering.update(begin_episode=begin, end_episode=end,
                        total_episodes=(end if end is not None else begin) - begin + 1)
                if (guard.get("enabled") and not manual_numbering and not bluray
                        and file_path not in disc_paths and not fractions[file_path] and not specials[file_path]
                        and (default_info is None or default_context)):
                    if default_info and context and identity(default_info) != identity(context.get("tmdb_info") or {}):
                        raise ValueError("人工作品与下载任务身份冲突")
                    guarded = self._recognize_guarded(prepared[file_path], guard, hint=default_type,
                                                      chinese=chinese, path=file_path, context=context)
                    return_media_infos[file_path] = guarded
                    if context and context.get("task_key") and guarded.tmdb_info and not guarded.skip_reason:
                        task_identities.setdefault(context["task_key"], set()).add(identity(guarded.tmdb_info))
                        confirmed_tasks[context["task_key"]] = guarded.tmdb_info
                    continue
                if specials[file_path] and not fractions[file_path]:
                    meta_info = MetaInfo(file_name, use_llm=not bool(download_context), _prepared=prepared[file_path])
                    manual = None
                    # Existing manual controls are explicit target evidence, not a guess.
                    if not download_context:
                        if (tmdb_info or {}).get("media_type") == MediaType.MOVIE:
                            manual = {"media_type": "movie", "tmdb_id": tmdb_info["id"]}
                        elif begin is not None and not meta_info.note.get("extra"):
                            if end is not None and end != begin:
                                meta_info.skip_reason = "特殊集只支持核验单个目标集，请逐文件确认"
                                return_media_infos[file_path] = meta_info
                                continue
                            manual = {"media_type": "tv", "season": season if season is not None
                                      else requires_confirmation(meta_info).get("source_season"),
                                      "episode": begin}
                            if tmdb_info:
                                manual["tmdb_id"] = tmdb_info["id"]
                    # A task target constrains independently verified file evidence;
                    # it must never act as a manual override for every task member.
                    meta_info = SpecialResolver(self, fractional_cache).resolve(
                        meta_info, bound=tmdb_info, context=download_context, manual=manual,
                        mtype_hint=default_type)
                    return_media_infos[file_path] = meta_info
                    continue
                parent_name = os.path.basename(os.path.dirname(file_path))
                parent_parent_name = os.path.basename(PathUtils.get_parent_paths(file_path, 2))
                # 过滤掉 BDMV / VIDEO_TS 原盘内部文件，整理入口应先归一化为根目录。
                if check_files and not os.path.isdir(file_path) and os.path.exists(file_path):
                    # Disc-set detection lists the directory. Sibling episodes
                    # share this result for one recognition batch.
                    directory = os.path.dirname(file_path) or os.curdir
                    if directory not in disc_parents:
                        disc_parents[directory] = PathUtils.get_disc_dir(directory)
                    if disc_parents[directory]:
                        log.info("【Meta】%s 跳过原盘内部文件：" % file_path)
                        continue
                # 没有自带TMDB信息
                if not tmdb_info:
                    # 识别名称
                    meta_info = MetaInfo(title=file_name, mtype=media_type, _prepared=prepared[file_path])
                    # 仅在主文件名未识别出有效名称时，才使用上级目录兜底；
                    # 避免因“年份缺失”触发目录名（如 动漫/video3）进入LLM，导致季数被误覆盖。
                    if not meta_info.get_name():
                        parent_info = MetaInfo(parent_name)
                        if not parent_info.get_name():
                            # A nearer title owns its identity/year. Ascend only
                            # to find a missing title, preserving local season clues.
                            parent_parent_info = MetaInfo(parent_parent_name)
                            self._inherit_directory_identity(parent_info, parent_parent_info)
                        self._inherit_directory_identity(meta_info, parent_info)
                    # 手动媒体类型优先于目录兜底；明确的目录季号单独继承并核验。
                    if media_type:
                        meta_info.type = media_type
                    self._inherit_directory_season(meta_info, parent_name, media_type)
                    if not meta_info.get_name() or not meta_info.type:
                        log.warn("【Rmt】%s 未识别出有效信息！" % meta_info.org_string)
                        if (meta_info.note or {}).get("fractional_episode"):
                            meta_info.skip_reason = "小数集未识别出作品，保留原文件"
                            return_media_infos[file_path] = meta_info
                        continue
                    # Validate ordinary candidates against the explicit target,
                    # not an incorrect source season that manual input corrects.
                    manual_lookup = (meta_info.type != MediaType.MOVIE
                        and (season is not None or manual_episode is not None)
                        and not any(meta_info.note.get(key) for key in
                            ("fractional_episode", "ordinal_candidates", "ordinal_default")))
                    if manual_lookup:
                        self._apply_manual_numbering(meta_info, season, episode_target)
                        meta_info.note["_manual_numbering"] = manual_numbering
                    # 区配缓存及TMDB
                    media_key = self.__make_cache_key(meta_info)
                    file_media_info = None
                    need_search = True
                    cache_info = self.get_cache_info(meta_info)
                    if cache_info.get("id"):
                        # 缓存只确认作品，本条资源的季集映射仍需重新核验
                        file_media_info, need_search = self.__load_cached_identity(
                            meta_info, cache_info, media_key, mtype_hint=media_type, chinese=chinese,
                            manual=manual_numbering or None, evidence_cache=fractional_cache)
                    if need_search:
                        # 返回结果已完成身份准备，不能再次准备
                        file_media_info = self.__search_media_info(meta_info=meta_info,
                                                                   mtype_hint=media_type,
                                                                   chinese=chinese,
                                                                   evidence_cache=fractional_cache,
                                                                   manual=manual_numbering or None)
                        # A publisher is never a reusable work alias (read and write side).
                        if file_media_info and self.__cacheable_release(meta_info):
                            pending_cache = (media_key, file_media_info)
                    # This flag is local to candidate validation, never reusable evidence.
                    meta_info.note.pop("_manual_numbering", None)
                    # 赋值TMDB信息
                    meta_info.set_tmdb_info(file_media_info)
                    if (meta_info.note or {}).get("fractional_episode"):
                        meta_info.note["fractional_episode"]["file_path"] = file_path
                        if (not self._reject_multiseason_fractional(meta_info)
                                and not self._confirm_fractional_episode(
                                meta_info, file_media_info, fractional_cache, manual=manual_episode)):
                            meta_info.skip_reason = (meta_info.note["fractional_episode"].get("reason")
                                                     or "小数集缺少唯一且可核验的 TMDB 单集映射")
                    elif file_media_info:
                        # Leaving TMDB ID blank only changes how the work is found;
                        # it must not discard the user's explicit season/EP controls.
                        self._apply_manual_numbering(meta_info, season, episode_target,
                                                     info=file_media_info, evidence_cache=fractional_cache)
                # 自带TMDB信息
                else:
                    # 已绑定作品身份时不再让LLM根据缩写文件名改写类型和季集。
                    # 已绑定身份提供类型，避免纯数字电影文件被作为电视剧集号解析。
                    bound_type = tmdb_info.get("media_type") or media_type
                    meta_info = MetaInfo(title=file_name, mtype=bound_type,
                                         use_llm=not bool(download_context), _prepared=prepared[file_path])
                    self._inherit_directory_season(meta_info, parent_name, bound_type)
                    ordinal = any((meta_info.note or {}).get(key) for key in
                                  ("ordinal_candidates", "ordinal_default"))
                    if ordinal:
                        # The original manual identity must survive task-context selection.
                        if (default_info and download_context and download_context.get("tmdb_info")
                                and identity(default_info) != identity(download_context["tmdb_info"])):
                            meta_info.skip_reason = "人工作品与下载任务身份冲突"
                            return_media_infos[file_path] = meta_info
                            continue
                        if not self.resolve_ordinal_identity(meta_info, bound=tmdb_info,
                                mtype_hint=default_type or media_type,
                                evidence_cache=fractional_cache, manual=manual_numbering or None):
                            return_media_infos[file_path] = meta_info
                            continue
                        identity_prepared = bool(meta_info.note.get("ordinal_resolution"))
                    fractional = (meta_info.note or {}).get("fractional_episode")
                    if fractional:
                        fractional["file_path"] = file_path
                    if (fractional and not self._reject_multiseason_fractional(meta_info)
                            and not self._confirm_fractional_episode(
                            meta_info, tmdb_info, fractional_cache, manual=manual_episode)):
                        meta_info.skip_reason = (meta_info.note["fractional_episode"].get("reason")
                                                 or "小数集缺少唯一且可核验的 TMDB 单集映射")
                        return_media_infos[file_path] = meta_info
                        log.info("【Meta】%s 跳过：%s" % (file_path, meta_info.skip_reason))
                        continue
                    # 第 0 季是有效手动目标；仅未传入和空字符串表示没有季号覆盖。
                    has_season_override = season not in (None, "")
                    # Only a successfully parsed per-file target overrides release
                    # mappings; a nonmatching pattern supplies no manual evidence.
                    has_episode_override = episode_target is not None
                    if not fractional and (has_season_override or has_episode_override):
                        # Apply explicit user targets before comparing the parsed
                        # release number with a download task. This is the same
                        # precedence used by the unbound/cache paths.
                        self._apply_manual_numbering(meta_info, season, episode_target,
                                                     info=tmdb_info, evidence_cache=fractional_cache)
                    # 使用解析器实际读出的季号，覆盖中文、罗马数字及 2x03 等格式；
                    # 必须在正式映射前记录，不能把映射或默认季号当作文件标记。
                    explicit_season = meta_info.begin_season is not None
                    release_season = meta_info.begin_season
                    release_seasons = meta_info.get_season_list() if explicit_season else []
                    # Reject the source range before any automatic numbering
                    # conversion can make it appear to belong to one task season.
                    if (download_context and bound_type != MediaType.MOVIE and not fractional
                            and len(release_seasons) > 1):
                        meta_info.skip_reason = "下载文件包含多个发布季，不能按单季任务自动改写"
                        return_media_infos[file_path] = meta_info
                        continue
                    if (not fractional and not identity_prepared
                            and not has_season_override and not has_episode_override):
                        numbering = self._resolve_numbering(meta_info, tmdb_info)
                        if not numbering.ready:
                            return_media_infos[file_path] = meta_info
                            continue
                    task_filled_season = False
                    if download_context and bound_type != MediaType.MOVIE:
                        seasons = download_context.get("seasons") or []
                        episodes = download_context.get("episodes") or []
                        # 上下文无编号语义标记时保持保守；只有明确发布编号才按来源校验。
                        if fractional:
                            numbering = download_context.get("numbering", "unknown")
                            # Manual targets use formal TMDB numbers; task constraints
                            # still apply to every selected episode, not filename decimals.
                            if fractional.get("manual"):
                                numbering = "tmdb"
                            check_season = (fractional.get("source_season") if numbering == "release"
                                            else meta_info.begin_season)
                            conflict = bool(seasons and check_season not in seasons)
                            # Imported/caller-provided release contexts remain supported; new tasks use TMDB.
                            if numbering == "release":
                                conflict = conflict or bool(episodes and fractional["key"] not in
                                    {episode_key(ep) for ep in episodes})
                            else:
                                conflict = conflict or bool(episodes and not
                                    set(meta_info.get_episode_list()).issubset(set(episodes)))
                            # Only new, explicitly scoped season packs permit confirmed
                            # S00 extras from the same release season. Legacy and selected
                            # episode tasks retain their strict formal-number constraints.
                            pack_special = (
                                not fractional.get("manual") and numbering == "tmdb"
                                and download_context.get("scope") == "season_pack"
                                and not episodes and meta_info.begin_season == 0
                                and fractional.get("source_season") is not None
                                and fractional["source_season"] in (download_context.get("release_seasons") or []))
                            if conflict and not pack_special:
                                meta_info.skip_reason = "小数集映射与下载任务编号约束冲突或语义不明"
                            saved_target = download_context.get("special_target")
                            if saved_target and (identity(dict(media_type=saved_target.get("media_type"),
                                                               id=saved_target.get("tmdb_id"))) != identity(tmdb_info)
                                    or saved_target.get("season") != meta_info.begin_season
                                    or meta_info.get_episode_list() != [saved_target.get("episode")]):
                                meta_info.skip_reason = "小数集映射与下载任务特殊集目标冲突"
                            meta_info.set_tmdb_info(tmdb_info)
                            self._finalize_recognition(meta_info, file=True, mtype_hint=default_type)
                            return_media_infos[file_path] = meta_info
                            continue
                        # A manual season is only accepted or rejected by the task (C1).
                        if (explicit_season and not fractional and not has_season_override
                                and len(seasons) == 1 and meta_info.begin_season not in seasons):
                            # RSS 阶段已按季名把发布季映射到 TMDB 季（小书痴 S04 -> TMDB S02），
                            # 文件沿用 RSS 原标题的同一发布季标记时按下载任务的季号整理。
                            source_title = download_context.get("source_title")
                            source_meta = MetaInfo(title=source_title, mtype=bound_type,
                                                   use_llm=False) if source_title else None
                            if (source_meta and len(release_seasons) == 1
                                    and source_meta.get_season_list() == release_seasons):
                                log.info("【Meta】文件沿用RSS发布季标记S%s，按下载任务季号整理为S%s"
                                         % (release_season, seasons[0]))
                                meta_info.begin_season = seasons[0]
                                meta_info.end_season = None
                        # Mapped/LLM seasons are checked too, rather than overwritten below.
                        if (meta_info.begin_season is not None and seasons
                                and not set(meta_info.get_season_list()).issubset(seasons)):
                            if has_season_override:
                                raise ValueError("手动季号与下载任务冲突：%s" % file_name)
                            raise ValueError("文件季号与RSS下载任务冲突：%s" % file_name)
                        if len(seasons) == 1 and meta_info.begin_season is None and not fractional:
                            # The task constrains, but does not prove, this season;
                            # final admission still checks the work's season manifest.
                            meta_info.begin_season = seasons[0]
                            task_filled_season = True
                        file_episodes = meta_info.get_episode_list()
                        if (has_episode_override and episodes
                                and not set(file_episodes).issubset(set(episodes))):
                            raise ValueError("手动集号与下载任务冲突：%s" % file_name)
                        if file_episodes and episodes and not set(file_episodes).issubset(set(episodes)):
                            # 仅在TMDB完整给出之前各季集数、且映射后命中RSS集号时转换绝对集号。
                            counts = {entry.get("season_number"): entry.get("episode_count")
                                      for entry in (tmdb_info.get("seasons") or [])}
                            prior = list(range(1, seasons[0])) if len(seasons) == 1 else []
                            can_map = (not explicit_season and prior
                                       and all(isinstance(counts.get(s), int) and counts[s] > 0 for s in prior))
                            offset = sum(counts[s] for s in prior) if can_map else 0
                            mapped = [ep - offset for ep in file_episodes]
                            if not offset or not set(mapped).issubset(set(episodes)):
                                raise ValueError("文件集号与RSS下载任务冲突，需确认绝对集数映射：%s" % file_name)
                            meta_info.begin_episode = mapped[0]
                            meta_info.end_episode = mapped[-1] if len(mapped) > 1 else None
                            log.info("【Meta】按已验证的前季集数转换绝对集号：%s -> %s" % (file_episodes, mapped))
                        if (not file_episodes and len(file_list) == 1 and len(episodes) == 1
                                and download_context.get("allow_episode_fallback", True)):
                            # A task may complete an absent episode, but must
                            # verify that new target rather than reuse a pack's
                            # episode-less proof or refresh a conflicting mapping.
                            if meta_info.begin_season is None:
                                meta_info.skip_reason = "下载任务补号缺少明确目标季"
                                return_media_infos[file_path] = meta_info
                                continue
                            resolver = SpecialResolver(self, fractional_cache)
                            try:
                                _, target = resolver.target_episode(tmdb_info, meta_info.begin_season,
                                                                    episodes[0], allow_zero=True)
                            except ValueError as error:
                                meta_info.skip_reason = "下载任务补号无法核验：%s" % error
                                return_media_infos[file_path] = meta_info
                                continue
                            meta_info.begin_episode, meta_info.end_episode = target["episode_number"], None
                            meta_info.total_episodes = 1
                            meta_info._numbering_result = NumberingResult.verified(meta_info, tmdb_info)
                        if not meta_info.get_episode_list():
                            raise ValueError("下载文件缺少可验证集号：%s" % file_name)
                    meta_info.set_tmdb_info(tmdb_info)
                    manual_cache = (not download_context and not tmdb_info.get("_file_episode_confirmation")
                                    and self.__cacheable_release(meta_info))
                    previous = getattr(meta_info, "_numbering_result", None)
                    current = NumberingResult.target_of(meta_info, tmdb_info)
                    if (task_filled_season and previous and previous.state == NumberingState.VERIFIED
                            and previous.target[2] is None and previous.target[:2] == current[:2]
                            and previous.target[4:] == current[4:]):
                        # The manual EP proof still covers this file. The task only
                        # supplied the missing season and proves nothing itself (C5):
                        # live TMDB episodes may authorize it, otherwise final
                        # admission checks the season manifest.
                        resolver = SpecialResolver(self, fractional_cache)
                        try:
                            for number in meta_info.get_episode_list():
                                resolver.target_episode(tmdb_info, meta_info.begin_season, number,
                                                        allow_zero=True)
                            live = True
                        except ValueError:
                            live = False
                        meta_info._numbering_result = NumberingResult.verified(
                            meta_info, tmdb_info, season_authorized=live)
                disc_item = file_path in disc_paths or (bluray and len(file_list) == 1)
                self._finalize_recognition(
                    meta_info, file=not disc_item, mtype_hint=default_type)
                if meta_info.tmdb_info and not meta_info.skip_reason:
                    if pending_cache:
                        self.__insert_media_cache(media_key=pending_cache[0], file_media_info=pending_cache[1])
                    if manual_cache:
                        self.save_rename_cache(file_name, tmdb_info)
                # 按文件路径存储
                if getattr(meta_info, "skip_reason", None):
                    log.info("【Meta】%s 跳过：%s" % (file_path, meta_info.skip_reason))
                return_media_infos[file_path] = meta_info
                if (context and context.get("task_key") and not fractions[file_path]
                        and meta_info.tmdb_info and not meta_info.skip_reason):
                    task_key = context["task_key"]
                    task_identities.setdefault(task_key, set()).add(identity(meta_info.tmdb_info))
                    confirmed_tasks[task_key] = meta_info.tmdb_info
            except Exception as err:
                if fractions.get(file_path) or specials.get(file_path):
                    skipped = MetaBase(os.path.basename(file_path), fileflag=True)
                    if fractions.get(file_path):
                        skipped.note["fractional_episode"] = fractions[file_path]
                    else:
                        special = specials[file_path]
                        skipped.note["extra" if special["is_extra"] else "special_episode"] = special
                    skipped.skip_reason = "小数集识别失败，保留源文件：%s" % err
                    return_media_infos[file_path] = skipped
                # Keep the existing contextual log as the single error output.
                log.error("【Rmt】发生错误：%s - %s" % (str(err), traceback.format_exc()))
        # Early special/error branches use exactly the same admission rule.
        return {
            path: self._finalize_recognition(
                meta, file=not (path in disc_paths or (bluray and len(file_list) == 1)),
                mtype_hint=default_type)
            for path, meta in return_media_infos.items()
        }

    @staticmethod
    def __dict_tmdbinfos(infos, mtype=None):
        """
        TMDB电影信息转为字典
        """
        if not infos:
            return []
        ret_infos = []
        for info in infos:
            tmdbid = info.get("id")
            # The API contract is a numeric score, including the missing-score case.
            vote = round(float(info.get("vote_average")), 1) if info.get("vote_average") else 0
            image = TMDB_IMAGE_W500_URL % info.get("poster_path")
            overview = info.get("overview")
            if mtype:
                media_type = mtype.value
                year = info.get("release_date")[0:4] if info.get(
                    "release_date") and mtype == MediaType.MOVIE else info.get(
                    "first_air_date")[0:4] if info.get(
                    "first_air_date") else ""
                typestr = 'MOV' if mtype == MediaType.MOVIE else 'TV'
                title = info.get("title") if mtype == MediaType.MOVIE else info.get("name")
            else:
                media_type = MediaType.MOVIE.value if info.get(
                    "media_type") == "movie" else MediaType.TV.value
                year = info.get("release_date")[0:4] if info.get(
                    "release_date") and info.get(
                    "media_type") == "movie" else info.get(
                    "first_air_date")[0:4] if info.get(
                    "first_air_date") else ""
                typestr = 'MOV' if info.get("media_type") == "movie" else 'TV'
                title = info.get("title") if info.get("media_type") == "movie" else info.get("name")

            ret_infos.append({
                'id': tmdbid,
                'orgid': tmdbid,
                'tmdbid': tmdbid,
                'title': title,
                'type': typestr,
                'media_type': media_type,
                'year': year,
                'vote': vote,
                'image': image,
                'overview': overview
            })

        return ret_infos

    def get_tmdb_hot_movies(self, page):
        """
        获取热门电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.movie:
            return []
        return self.__dict_tmdbinfos(self.movie.popular(page), MediaType.MOVIE)

    def get_tmdb_hot_tvs(self, page):
        """
        获取热门电视剧
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.tv:
            return []
        return self.__dict_tmdbinfos(self.tv.popular(page), MediaType.TV)

    def get_tmdb_new_movies(self, page):
        """
        获取最新电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.movie:
            return []
        return self.__dict_tmdbinfos(self.movie.now_playing(page), MediaType.MOVIE)

    def get_tmdb_new_tvs(self, page):
        """
        获取最新电视剧
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.tv:
            return []
        return self.__dict_tmdbinfos(self.tv.on_the_air(page), MediaType.TV)

    def get_tmdb_upcoming_movies(self, page):
        """
        获取即将上映电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.movie:
            return []
        return self.__dict_tmdbinfos(self.movie.upcoming(page), MediaType.MOVIE)

    def get_tmdb_trending_all_week(self, page=1):
        """
        获取即将上映电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.movie:
            return []
        return self.__dict_tmdbinfos(self.trending.all_week(page=page))

    def __get_tmdb_movie_detail(self, tmdbid, append_to_response=None):
        """
        获取电影的详情
        :param tmdbid: TMDB ID
        :return: TMDB信息
        """
        """
        {
          "adult": false,
          "backdrop_path": "/r9PkFnRUIthgBp2JZZzD380MWZy.jpg",
          "belongs_to_collection": {
            "id": 94602,
            "name": "穿靴子的猫（系列）",
            "poster_path": "/anHwj9IupRoRZZ98WTBvHpTiE6A.jpg",
            "backdrop_path": "/feU1DWV5zMWxXUHJyAIk3dHRQ9c.jpg"
          },
          "budget": 90000000,
          "genres": [
            {
              "id": 16,
              "name": "动画"
            },
            {
              "id": 28,
              "name": "动作"
            },
            {
              "id": 12,
              "name": "冒险"
            },
            {
              "id": 35,
              "name": "喜剧"
            },
            {
              "id": 10751,
              "name": "家庭"
            },
            {
              "id": 14,
              "name": "奇幻"
            }
          ],
          "homepage": "",
          "id": 315162,
          "imdb_id": "tt3915174",
          "original_language": "en",
          "original_title": "Puss in Boots: The Last Wish",
          "overview": "时隔11年，臭屁自大又爱卖萌的猫大侠回来了！如今的猫大侠（安东尼奥·班德拉斯 配音），依旧幽默潇洒又不拘小节、数次“花式送命”后，九条命如今只剩一条，于是不得不请求自己的老搭档兼“宿敌”——迷人的软爪妞（萨尔玛·海耶克 配音）来施以援手来恢复自己的九条生命。",
          "popularity": 8842.129,
          "poster_path": "/rnn30OlNPiC3IOoWHKoKARGsBRK.jpg",
          "production_companies": [
            {
              "id": 33,
              "logo_path": "/8lvHyhjr8oUKOOy2dKXoALWKdp0.png",
              "name": "Universal Pictures",
              "origin_country": "US"
            },
            {
              "id": 521,
              "logo_path": "/kP7t6RwGz2AvvTkvnI1uteEwHet.png",
              "name": "DreamWorks Animation",
              "origin_country": "US"
            }
          ],
          "production_countries": [
            {
              "iso_3166_1": "US",
              "name": "United States of America"
            }
          ],
          "release_date": "2022-12-07",
          "revenue": 260725470,
          "runtime": 102,
          "spoken_languages": [
            {
              "english_name": "English",
              "iso_639_1": "en",
              "name": "English"
            },
            {
              "english_name": "Spanish",
              "iso_639_1": "es",
              "name": "Español"
            }
          ],
          "status": "Released",
          "tagline": "",
          "title": "穿靴子的猫2",
          "video": false,
          "vote_average": 8.614,
          "vote_count": 2291
        }
        """
        if not self.movie:
            return {}
        try:
            log.info("【Meta】正在查询TMDB电影：%s ..." % tmdbid)
            tmdbinfo = self.movie.details(tmdbid, append_to_response)
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return None

    def __get_tmdb_tv_detail(self, tmdbid, append_to_response=None):
        """
        获取电视剧的详情
        :param tmdbid: TMDB ID
        :return: TMDB信息
        """
        """
        {
          "adult": false,
          "backdrop_path": "/uDgy6hyPd82kOHh6I95FLtLnj6p.jpg",
          "created_by": [
            {
              "id": 35796,
              "credit_id": "5e84f06a3344c600153f6a57",
              "name": "Craig Mazin",
              "gender": 2,
              "profile_path": "/uEhna6qcMuyU5TP7irpTUZ2ZsZc.jpg"
            },
            {
              "id": 1295692,
              "credit_id": "5e84f03598f1f10016a985c0",
              "name": "Neil Druckmann",
              "gender": 2,
              "profile_path": "/bVUsM4aYiHbeSYE1xAw2H5Z1ANU.jpg"
            }
          ],
          "episode_run_time": [],
          "first_air_date": "2023-01-15",
          "genres": [
            {
              "id": 18,
              "name": "剧情"
            },
            {
              "id": 10765,
              "name": "Sci-Fi & Fantasy"
            },
            {
              "id": 10759,
              "name": "动作冒险"
            }
          ],
          "homepage": "https://www.hbo.com/the-last-of-us",
          "id": 100088,
          "in_production": true,
          "languages": [
            "en"
          ],
          "last_air_date": "2023-01-15",
          "last_episode_to_air": {
            "air_date": "2023-01-15",
            "episode_number": 1,
            "id": 2181581,
            "name": "当你迷失在黑暗中",
            "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
            "production_code": "",
            "runtime": 81,
            "season_number": 1,
            "show_id": 100088,
            "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
            "vote_average": 8,
            "vote_count": 33
          },
          "name": "最后生还者",
          "next_episode_to_air": {
            "air_date": "2023-01-22",
            "episode_number": 2,
            "id": 4071039,
            "name": "虫草变异菌",
            "overview": "",
            "production_code": "",
            "runtime": 55,
            "season_number": 1,
            "show_id": 100088,
            "still_path": "/jkUtYTmeap6EvkHI4n0j5IRFrIr.jpg",
            "vote_average": 10,
            "vote_count": 1
          },
          "networks": [
            {
              "id": 49,
              "name": "HBO",
              "logo_path": "/tuomPhY2UtuPTqqFnKMVHvSb724.png",
              "origin_country": "US"
            }
          ],
          "number_of_episodes": 9,
          "number_of_seasons": 1,
          "origin_country": [
            "US"
          ],
          "original_language": "en",
          "original_name": "The Last of Us",
          "overview": "不明真菌疫情肆虐之后的美国，被真菌感染的人都变成了可怕的怪物，乔尔（Joel）为了换回武器答应将小女孩儿艾莉（Ellie）送到指定地点，由此开始了两人穿越美国的漫漫旅程。",
          "popularity": 5585.639,
          "poster_path": "/nOY3VBFO0VnlN9nlRombnMTztyh.jpg",
          "production_companies": [
            {
              "id": 3268,
              "logo_path": "/tuomPhY2UtuPTqqFnKMVHvSb724.png",
              "name": "HBO",
              "origin_country": "US"
            },
            {
              "id": 11073,
              "logo_path": "/aCbASRcI1MI7DXjPbSW9Fcv9uGR.png",
              "name": "Sony Pictures Television Studios",
              "origin_country": "US"
            },
            {
              "id": 23217,
              "logo_path": "/kXBZdQigEf6QiTLzo6TFLAa7jKD.png",
              "name": "Naughty Dog",
              "origin_country": "US"
            },
            {
              "id": 115241,
              "logo_path": null,
              "name": "The Mighty Mint",
              "origin_country": "US"
            },
            {
              "id": 119645,
              "logo_path": null,
              "name": "Word Games",
              "origin_country": "US"
            },
            {
              "id": 125281,
              "logo_path": "/3hV8pyxzAJgEjiSYVv1WZ0ZYayp.png",
              "name": "PlayStation Productions",
              "origin_country": "US"
            }
          ],
          "production_countries": [
            {
              "iso_3166_1": "US",
              "name": "United States of America"
            }
          ],
          "seasons": [
            {
              "air_date": "2023-01-15",
              "episode_count": 9,
              "id": 144593,
              "name": "第 1 季",
              "overview": "",
              "poster_path": "/aUQKIpZZ31KWbpdHMCmaV76u78T.jpg",
              "season_number": 1
            }
          ],
          "spoken_languages": [
            {
              "english_name": "English",
              "iso_639_1": "en",
              "name": "English"
            }
          ],
          "status": "Returning Series",
          "tagline": "",
          "type": "Scripted",
          "vote_average": 8.924,
          "vote_count": 601
        }
        """
        if not self.tv:
            return {}
        try:
            log.info("【Meta】正在查询TMDB电视剧：%s ..." % tmdbid)
            tmdbinfo = self.tv.details(tmdbid, append_to_response)
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return None

    def get_tmdb_tv_season_detail(self, tmdbid, season: int):
        """
        获取电视剧季的详情
        :param tmdbid: TMDB ID
        :param season: 季，数字
        :return: TMDB信息
        """
        """
        {
          "_id": "5e614cd3357c00001631a6ef",
          "air_date": "2023-01-15",
          "episodes": [
            {
              "air_date": "2023-01-15",
              "episode_number": 1,
              "id": 2181581,
              "name": "当你迷失在黑暗中",
              "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
              "production_code": "",
              "runtime": 81,
              "season_number": 1,
              "show_id": 100088,
              "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
              "vote_average": 8,
              "vote_count": 33,
              "crew": [
                {
                  "job": "Writer",
                  "department": "Writing",
                  "credit_id": "619c370063536a00619a08ee",
                  "adult": false,
                  "gender": 2,
                  "id": 35796,
                  "known_for_department": "Writing",
                  "name": "Craig Mazin",
                  "original_name": "Craig Mazin",
                  "popularity": 15.211,
                  "profile_path": "/uEhna6qcMuyU5TP7irpTUZ2ZsZc.jpg"
                },
              ],
              "guest_stars": [
                {
                  "character": "Marlene",
                  "credit_id": "63c4ca5e5f2b8d00aed539fc",
                  "order": 500,
                  "adult": false,
                  "gender": 1,
                  "id": 1253388,
                  "known_for_department": "Acting",
                  "name": "Merle Dandridge",
                  "original_name": "Merle Dandridge",
                  "popularity": 21.679,
                  "profile_path": "/lKwHdTtDf6NGw5dUrSXxbfkZLEk.jpg"
                }
              ]
            },
          ],
          "name": "第 1 季",
          "overview": "",
          "id": 144593,
          "poster_path": "/aUQKIpZZ31KWbpdHMCmaV76u78T.jpg",
          "season_number": 1
        }
        """
        if not self.tv:
            return {}
        try:
            log.info("【Meta】正在查询TMDB电视剧：%s，季：%s ..." % (tmdbid, season))
            tmdbinfo = self.tv.season_details(tmdbid, season)
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return {}

    def get_tmdb_tv_seasons_byid(self, tmdbid):
        """
        根据TMDB查询TMDB电视剧的所有季
        """
        if not tmdbid:
            return []
        return self.get_tmdb_tv_seasons(
            tv_info=self.__get_tmdb_tv_detail(
                tmdbid=tmdbid
            )
        )

    @staticmethod
    def get_tmdb_tv_seasons(tv_info):
        """
        查询TMDB电视剧的所有季
        :param tv_info: TMDB 的季信息
        :return: 带有season_number、episode_count 的每季总集数的字典列表
        """
        """
        "seasons": [
            {
              "air_date": "2006-01-08",
              "episode_count": 11,
              "id": 3722,
              "name": "特别篇",
              "overview": "",
              "poster_path": "/snQYndfsEr3Sto2jOmkmsQuUXAQ.jpg",
              "season_number": 0
            },
            {
              "air_date": "2005-03-27",
              "episode_count": 9,
              "id": 3718,
              "name": "第 1 季",
              "overview": "",
              "poster_path": "/foM4ImvUXPrD2NvtkHyixq5vhPx.jpg",
              "season_number": 1
            }
        ]
        """
        if not tv_info:
            return []
        return tv_info.get("seasons") or []

    def get_tmdb_season_episodes(self, tmdbid, season: int):
        """
        :param: tmdbid: TMDB ID
        :param: season: 季号
        """
        """
        从TMDB的季集信息中获得某季的集信息
        """
        """
        "episodes": [
            {
              "air_date": "2023-01-15",
              "episode_number": 1,
              "id": 2181581,
              "name": "当你迷失在黑暗中",
              "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
              "production_code": "",
              "runtime": 81,
              "season_number": 1,
              "show_id": 100088,
              "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
              "vote_average": 8,
              "vote_count": 33
            },
          ]
        """
        if not tmdbid:
            return []
        season_info = self.get_tmdb_tv_season_detail(tmdbid=tmdbid, season=season)
        if not season_info:
            return []
        return season_info.get("episodes") or []

    @staticmethod
    def get_tmdb_backdrops(tmdbinfo):
        """
        获取TMDB的背景图
        """
        """
        {
          "backdrops": [
            {
              "aspect_ratio": 1.778,
              "height": 2160,
              "iso_639_1": "en",
              "file_path": "/qUroDlCDUMwRWbkyjZGB9THkMgZ.jpg",
              "vote_average": 5.312,
              "vote_count": 1,
              "width": 3840
            },
            {
              "aspect_ratio": 1.778,
              "height": 2160,
              "iso_639_1": "en",
              "file_path": "/iyxvxEQIfQjzJJTfszZxmH5UV35.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 3840
            },
            {
              "aspect_ratio": 1.778,
              "height": 720,
              "iso_639_1": "en",
              "file_path": "/8SRY6IcMKO1E5p83w7bjvcqklp9.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 1280
            },
            {
              "aspect_ratio": 1.778,
              "height": 1080,
              "iso_639_1": "en",
              "file_path": "/erkJ7OxJWFdLBOcn2MvIdhTLHTu.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 1920
            }
          ]
        }
        """
        if not tmdbinfo:
            return []
        backdrops = tmdbinfo.get("images", {}).get("backdrops") or []
        result = [TMDB_IMAGE_ORIGINAL_URL % backdrop.get("file_path") for backdrop in backdrops]
        result.append(TMDB_IMAGE_ORIGINAL_URL % tmdbinfo.get("backdrop_path"))
        return result

    @staticmethod
    def get_tmdb_season_episodes_num(tv_info, season: int):
        """
        从TMDB的季信息中获得具体季有多少集
        :param season: 季号，数字
        :param tv_info: 已获取的TMDB季的信息
        :return: 该季的总集数
        """
        if not tv_info:
            return 0
        seasons = tv_info.get("seasons")
        if not seasons:
            return 0
        for sea in seasons:
            if sea.get("season_number") == int(season):
                return int(sea.get("episode_count"))
        return 0

    @staticmethod
    def __dict_media_crews(crews):
        """
        字典化媒体工作人员
        """
        return [{
            "id": crew.get("id"),
            "gender": crew.get("gender"),
            "known_for_department": crew.get("known_for_department"),
            "name": crew.get("name"),
            "original_name": crew.get("original_name"),
            "popularity": crew.get("popularity"),
            "image": TMDB_IMAGE_FACE_URL % crew.get("profile_path"),
            "credit_id": crew.get("credit_id"),
            "department": crew.get("department"),
            "job": crew.get("job"),
            "profile": TMDB_PEOPLE_PROFILE_URL % crew.get('id')
        } for crew in crews or []]

    @staticmethod
    def __dict_media_casts(casts):
        """
        字典化媒体演职人员
        """
        return [{
            "id": cast.get("id"),
            "gender": cast.get("gender"),
            "known_for_department": cast.get("known_for_department"),
            "name": cast.get("name"),
            "original_name": cast.get("original_name"),
            "popularity": cast.get("popularity"),
            "image": TMDB_IMAGE_FACE_URL % cast.get("profile_path"),
            "cast_id": cast.get("cast_id"),
            "role": cast.get("character"),
            "credit_id": cast.get("credit_id"),
            "order": cast.get("order"),
            "profile": TMDB_PEOPLE_PROFILE_URL % cast.get('id')
        } for cast in casts or []]

    def get_tmdb_directors_actors(self, tmdbinfo):
        """
        查询导演和演员
        :param tmdbinfo: TMDB元数据
        :return: 导演列表，演员列表
        """
        """
        "cast": [
          {
            "adult": false,
            "gender": 2,
            "id": 3131,
            "known_for_department": "Acting",
            "name": "Antonio Banderas",
            "original_name": "Antonio Banderas",
            "popularity": 60.896,
            "profile_path": "/iWIUEwgn2KW50MssR7tdPeFoRGW.jpg",
            "cast_id": 2,
            "character": "Puss in Boots (voice)",
            "credit_id": "6052480e197de4006bb47b9a",
            "order": 0
          }
        ],
        "crew": [
          {
            "adult": false,
            "gender": 2,
            "id": 5524,
            "known_for_department": "Production",
            "name": "Andrew Adamson",
            "original_name": "Andrew Adamson",
            "popularity": 9.322,
            "profile_path": "/qqIAVKAe5LHRbPyZUlptsqlo4Kb.jpg",
            "credit_id": "63b86b2224b33300a0585bf1",
            "department": "Production",
            "job": "Executive Producer"
          }
        ]
        """
        if not tmdbinfo:
            return [], []
        _credits = tmdbinfo.get("credits")
        if not _credits:
            return [], []
        directors = []
        actors = []
        for cast in self.__dict_media_casts(_credits.get("cast")):
            if cast.get("known_for_department") == "Acting":
                actors.append(cast)
        for crew in self.__dict_media_crews(_credits.get("crew")):
            if crew.get("job") == "Director":
                directors.append(crew)
        return directors, actors

    def get_tmdb_cats(self, mtype, tmdbid):
        """
        获取TMDB的演员列表
        :param: mtype: 媒体类型
        :param: tmdbid: TMDBID
        """
        try:
            if mtype == MediaType.MOVIE:
                if not self.movie:
                    return []
                return self.__dict_media_casts(self.movie.credits(tmdbid).get("cast"))
            else:
                if not self.tv:
                    return []
                return self.__dict_media_casts(self.tv.credits(tmdbid).get("cast"))
        except Exception as err:
            log.error("【Meta】演职人员查询失败：%s" % str(err))
        return []

    @staticmethod
    def get_tmdb_genres_names(tmdbinfo):
        """
        从TMDB数据中获取风格名称
        """
        """
        "genres": [
            {
              "id": 16,
              "name": "动画"
            },
            {
              "id": 28,
              "name": "动作"
            },
            {
              "id": 12,
              "name": "冒险"
            },
            {
              "id": 35,
              "name": "喜剧"
            },
            {
              "id": 10751,
              "name": "家庭"
            },
            {
              "id": 14,
              "name": "奇幻"
            }
          ]
        """
        if not tmdbinfo:
            return ""
        genres = tmdbinfo.get("genres") or []
        genres_list = [genre.get("name") for genre in genres]
        return ", ".join(genres_list) if genres_list else ""

    def get_tmdb_genres(self, mtype):
        """
        获取TMDB的风格列表
        :param: mtype: 媒体类型
        """
        if not self.genre:
            return []
        try:
            if mtype == MediaType.MOVIE:
                return self.genre.movie_list()
            else:
                return self.genre.tv_list()
        except Exception as err:
            log.error("【Meta】媒体类型查询失败：%s" % str(err))
        return []

    @staticmethod
    def get_get_production_country_names(tmdbinfo):
        """
        从TMDB数据中获取制片国家名称
        """
        """
        "production_countries": [
            {
              "iso_3166_1": "US",
              "name": "美国"
            }
          ]
        """
        if not tmdbinfo:
            return ""
        countries = tmdbinfo.get("production_countries") or []
        countries_list = [country.get("name") for country in countries]
        return ", ".join(countries_list) if countries_list else ""

    @staticmethod
    def get_tmdb_production_company_names(tmdbinfo):
        """
        从TMDB数据中获取制片公司名称
        """
        """
        "production_companies": [
            {
              "id": 2,
              "logo_path": "/wdrCwmRnLFJhEoH8GSfymY85KHT.png",
              "name": "DreamWorks Animation",
              "origin_country": "US"
            }
          ]
        """
        if not tmdbinfo:
            return ""
        companies = tmdbinfo.get("production_companies") or []
        companies_list = [company.get("name") for company in companies]
        return ", ".join(companies_list) if companies_list else ""

    @staticmethod
    def get_tmdb_crews(tmdbinfo, nums=None):
        """
        从TMDB数据中获取制片人员
        """
        if not tmdbinfo:
            return ""
        crews = tmdbinfo.get("credits", {}).get("crew") or []
        result = [{crew.get("name"): crew.get("job")} for crew in crews]
        if nums:
            return result[:nums]
        else:
            return result

    def get_tmdb_en_title(self, media_info):
        """
        按已确认的媒体 ID 获取英文名，不修改共享语言或执行中文标题转换。
        """
        client = self.movie if media_info.type == MediaType.MOVIE else self.tv
        if not client or not media_info.tmdb_id:
            return None
        try:
            # Pass language all the way into the request URL/cache key. Using
            # get_tmdb_info here would change the environment for every worker.
            en_info = client.details(media_info.tmdb_id, language="en-US")
            if en_info:
                return en_info.get("title") if media_info.type == MediaType.MOVIE else en_info.get("name")
        except Exception as err:
            log.warn(f"【Meta】获取TMDB英文名称失败：{err}")
        return None

    def get_episode_title(self, media_info):
        """
        获取剧集的标题
        """
        if media_info.type == MediaType.MOVIE:
            return None
        if media_info.tmdb_id:
            # Zero is a valid explicit episode; only absence prevents a lookup.
            if media_info.begin_episode is None:
                return None
            episodes = self.get_tmdb_season_episodes(tmdbid=media_info.tmdb_id,
                                                     season=int(media_info.get_season_seq()))
            for episode in episodes:
                if episode.get("episode_number") == media_info.begin_episode:
                    return episode.get("name")
        return None

    def get_movie_discover(self, page=1):
        """
        发现电影
        """
        if not self.movie:
            return []
        try:
            movies = self.movie.discover(page)
            if movies:
                return movies.get("results")
        except Exception as e:
            print(str(e))
        return []

    def get_movie_similar(self, tmdbid, page=1):
        """
        查询类似电影
        """
        if not self.movie:
            return []
        try:
            movies = self.movie.similar(movie_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(movies, MediaType.MOVIE)
        except Exception as e:
            print(str(e))
            return []

    def get_movie_recommendations(self, tmdbid, page=1):
        """
        查询电影关联推荐
        """
        if not self.movie:
            return []
        try:
            movies = self.movie.recommendations(movie_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(movies, MediaType.MOVIE)
        except Exception as e:
            print(str(e))
            return []

    def get_tv_similar(self, tmdbid, page=1):
        """
        查询类似电视剧
        """
        if not self.tv:
            return []
        try:
            tvs = self.tv.similar(tv_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(tvs, MediaType.TV)
        except Exception as e:
            print(str(e))
            return []

    def get_tv_recommendations(self, tmdbid, page=1):
        """
        查询电视剧关联推荐
        """
        if not self.tv:
            return []
        try:
            tvs = self.tv.recommendations(tv_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(tvs, MediaType.TV)
        except Exception as e:
            print(str(e))
            return []

    def get_tmdb_discover(self, mtype, params=None, page=1):
        """
        浏览电影、电视剧（复杂过滤条件）
        """
        if not self.discover:
            return []
        try:
            if mtype == MediaType.MOVIE:
                movies = self.discover.discover_movies(params=params, page=page)
                return self.__dict_tmdbinfos(movies, mtype)
            elif mtype == MediaType.TV:
                tvs = self.discover.discover_tv_shows(params=params, page=page)
                return self.__dict_tmdbinfos(tvs, mtype)
        except Exception as e:
            print(str(e))
        return []

    def get_person_medias(self, personid, mtype, page=1):
        """
        查询人物相关影视作品
        """
        if not self.person:
            return []
        result = []
        try:
            if mtype == MediaType.MOVIE:
                movies = self.person.movie_credits(person_id=personid) or []
                result = self.__dict_tmdbinfos(movies, mtype)
            elif mtype == MediaType.TV:
                tvs = self.person.tv_credits(person_id=personid) or []
                result = self.__dict_tmdbinfos(tvs, mtype)
            return result[(page - 1) * 20: page * 20]
        except Exception as e:
            print(str(e))
        return []

    @staticmethod
    def __search_engine(feature_name):
        """
        辅助识别关键字
        """
        is_movie = False
        if not feature_name:
            return None, is_movie
        # 剔除不必要字符
        feature_name = re.compile(r"^\w+字幕[组社]?", re.IGNORECASE).sub("", feature_name)
        backlist = sorted(KEYWORD_BLACKLIST, key=lambda x: len(x), reverse=True)
        for single in backlist:
            feature_name = feature_name.replace(single, " ")
        if not feature_name:
            return None, is_movie

        def cal_score(strongs, r_dict):
            for i, s in enumerate(strongs):
                if len(strongs) < 5:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_3[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_3[1]
                elif len(strongs) < 10:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_2[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_2[1] if i < (len(strongs) >> 1) else KEYWORD_SEARCH_WEIGHT_2[2]
                else:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_1[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_1[1] if i < (len(strongs) >> 2) else KEYWORD_SEARCH_WEIGHT_1[
                            2] if i < (
                                len(strongs) >> 1) \
                            else KEYWORD_SEARCH_WEIGHT_1[3] if i < (len(strongs) >> 2 + len(strongs) >> 1) else \
                            KEYWORD_SEARCH_WEIGHT_1[
                                4]
                if r_dict.__contains__(s.lower()):
                    r_dict[s.lower()] += score
                    continue
                r_dict[s.lower()] = score

        bing_url = "https://www.cn.bing.com/search?q=%s&qs=n&form=QBRE&sp=-1" % feature_name
        baidu_url = "https://www.baidu.com/s?ie=utf-8&tn=baiduhome_pg&wd=%s" % feature_name
        res_bing = RequestUtils(timeout=5).get_res(url=bing_url)
        res_baidu = RequestUtils(timeout=5).get_res(url=baidu_url)
        ret_dict = {}
        if res_bing and res_bing.status_code == 200:
            html_text = res_bing.text
            if html_text:
                html = etree.HTML(html_text)
                strongs_bing = list(
                    filter(lambda x: (0 if not x else difflib.SequenceMatcher(None, feature_name,
                                                                              x).ratio()) > KEYWORD_STR_SIMILARITY_THRESHOLD,
                           map(lambda x: x.text, html.cssselect(
                               "#sp_requery strong, #sp_recourse strong, #tile_link_cn strong, .b_ad .ad_esltitle~div strong, h2 strong, .b_caption p strong, .b_snippetBigText strong, .recommendationsTableTitle+.b_slideexp strong, .recommendationsTableTitle+table strong, .recommendationsTableTitle+ul strong, .pageRecoContainer .b_module_expansion_control strong, .pageRecoContainer .b_title>strong, .b_rs strong, .b_rrsr strong, #dict_ans strong, .b_listnav>.b_ans_stamp>strong, #b_content #ans_nws .na_cnt strong, .adltwrnmsg strong"))))
                if strongs_bing:
                    title = html.xpath("//aside//h2[@class = \" b_entityTitle\"]/text()")
                    if len(title) > 0:
                        if title:
                            t = re.compile(r"\s*\(\d{4}\)$").sub("", title[0])
                            ret_dict[t] = 200
                            if html.xpath("//aside//div[@data-feedbk-ids = \"Movie\"]"):
                                is_movie = True
                    cal_score(strongs_bing, ret_dict)
        if res_baidu and res_baidu.status_code == 200:
            html_text = res_baidu.text
            if html_text:
                html = etree.HTML(html_text)
                ems = list(
                    filter(lambda x: (0 if not x else difflib.SequenceMatcher(None, feature_name,
                                                                              x).ratio()) > KEYWORD_STR_SIMILARITY_THRESHOLD,
                           map(lambda x: x.text, html.cssselect("em"))))
                if len(ems) > 0:
                    cal_score(ems, ret_dict)
        if not ret_dict:
            return None, False
        ret = sorted(ret_dict.items(), key=lambda d: d[1], reverse=True)
        log.info("【Meta】推断关键字为：%s ..." % ([k[0] for i, k in enumerate(ret) if i < 4]))
        if len(ret) == 1:
            keyword = ret[0][0]
        else:
            pre = ret[0]
            nextw = ret[1]
            if nextw[0].find(pre[0]) > -1:
                # 满分直接判定
                if int(pre[1]) >= 100:
                    keyword = pre[0]
                # 得分相差30 以上， 选分高
                elif int(pre[1]) - int(nextw[1]) > KEYWORD_DIFF_SCORE_THRESHOLD:
                    keyword = pre[0]
                # 重复的不选
                elif nextw[0].replace(pre[0], "").strip() == pre[0]:
                    keyword = pre[0]
                # 纯数字不选
                elif pre[0].isdigit():
                    keyword = nextw[0]
                else:
                    keyword = nextw[0]

            else:
                keyword = pre[0]
        log.info("【Meta】选择关键字为：%s " % keyword)
        return keyword, is_movie

    @staticmethod
    def __get_genre_ids_from_detail(genres):
        """
        从TMDB详情中获取genre_id列表
        """
        if not genres:
            return []
        genre_ids = []
        for genre in genres:
            genre_ids.append(genre.get('id'))
        return genre_ids

    @staticmethod
    def __get_tmdb_chinese_title(tmdbinfo):
        """
        从别名中获取中文标题
        """
        if not tmdbinfo:
            return None
        if tmdbinfo.get("media_type") == MediaType.MOVIE:
            alternative_titles = tmdbinfo.get("alternative_titles", {}).get("titles", [])
        else:
            alternative_titles = tmdbinfo.get("alternative_titles", {}).get("results", [])
        for alternative_title in alternative_titles:
            iso_3166_1 = alternative_title.get("iso_3166_1")
            if iso_3166_1 == "CN":
                title = alternative_title.get("title")
                if title and StringUtils.is_chinese(title) and zhconv.convert(title, "zh-hans") == title:
                    return title
        return tmdbinfo.get("title") if tmdbinfo.get("media_type") == MediaType.MOVIE else tmdbinfo.get("name")

    def get_tmdbperson_chinese_name(self, person_id):
        """
        查询TMDB人物中文名称
        """
        if not self.person:
            return ""
        alter_names = []
        name = ""
        try:
            aka_names = self.person.details(person_id).get("also_known_as", []) or []
        except Exception as err:
            log.error("【Meta】人物中文名查询失败：%s" % str(err))
            return ""
        for aka_name in aka_names:
            if StringUtils.is_chinese(aka_name):
                alter_names.append(aka_name)
        if len(alter_names) == 1:
            name = alter_names[0]
        elif len(alter_names) > 1:
            for alter_name in alter_names:
                if alter_name == zhconv.convert(alter_name, 'zh-hans'):
                    name = alter_name
        return name

    def get_tmdbperson_aka_names(self, person_id):
        """
        查询人物又名
        """
        if not self.person:
            return []
        try:
            aka_names = self.person.details(person_id).get("also_known_as", []) or []
            return aka_names
        except Exception as err:
            log.error("【Meta】人物别名查询失败：%s" % str(err))
            return []

    def get_random_discover_backdrop(self):
        """
        获取TMDB热门电影随机一张背景图
        """
        movies = self.get_movie_discover()
        if movies:
            backdrops = [movie.get("backdrop_path") for movie in movies]
            return TMDB_IMAGE_ORIGINAL_URL % backdrops[round(random.uniform(0, len(backdrops) - 1))]
        return ""

    def save_rename_cache(self, file_name, cache_info):
        """
        将手动识别的信息加入缓存
        """
        if not file_name or not cache_info:
            return
        meta_info = MetaInfo(title=file_name)
        if not meta_info.get_name() or not self.__cacheable_release(meta_info):
            # Do not learn empty/group-only or file-scoped names as reusable works.
            return
        # Human/ordinal decisions are file evidence, never reusable shortened names.
        if any(meta_info.note.get(key) for key in ("ordinal_candidates", "ordinal_default")):
            return
        self.__insert_media_cache(self.__make_cache_key(meta_info), cache_info)

    @staticmethod
    def merge_media_info(target, source):
        """
        将soruce中有效的信息合并到target中并返回
        """
        target.set_tmdb_info(source.tmdb_info)
        target.fanart_poster = source.get_poster_image()
        target.fanart_backdrop = source.get_backdrop_image()
        target.set_download_info(download_setting=source.download_setting,
                                 save_path=source.save_path)
        return target

    def get_tmdbid_by_imdbid(self, imdbid):
        """
        根据IMDBID查询TMDB信息
        """
        if not self.find:
            return None
        try:
            result = self.find.find_by_imdbid(imdbid) or {}
            tmdbinfo = result.get('movie_results') or result.get("tv_results")
            if tmdbinfo:
                tmdbinfo = tmdbinfo[0]
                return tmdbinfo.get("id")
        except Exception as err:
            log.error("【Meta】TMDB作品ID查询失败：%s" % str(err))
        return None

    @staticmethod
    def get_detail_url(mtype, tmdbid):
        """
        获取TMDB/豆瓣详情页地址
        """
        if not tmdbid:
            return ""
        if str(tmdbid).startswith("DB:"):
            return "https://movie.douban.com/subject/%s" % str(tmdbid).replace("DB:", "")
        elif mtype == MediaType.MOVIE:
            return "https://www.themoviedb.org/movie/%s" % tmdbid
        else:
            return "https://www.themoviedb.org/tv/%s" % tmdbid

    def get_episode_images(self, tv_id, season_id, episode_id, orginal=False):
        """
        获取剧集中某一集封面
        """
        if not self.episode:
            return ""
        res = self.episode.images(tv_id, season_id, episode_id)
        if res:
            if orginal:
                return TMDB_IMAGE_ORIGINAL_URL % res[0].get("file_path")
            else:
                return TMDB_IMAGE_W500_URL % res[0].get("file_path")
        else:
            return ""

    def get_tmdb_factinfo(self, media_info):
        """
        获取TMDB发布信息
        """
        result = []
        if media_info.vote_average:
            result.append({"评分": media_info.vote_average})
        if media_info.original_title:
            result.append({"原始标题": media_info.original_title})
        status = media_info.tmdb_info.get("status")
        if status:
            result.append({"状态": status})
        if media_info.release_date:
            result.append({"上映日期": media_info.release_date})
        revenue = media_info.tmdb_info.get("revenue")
        if revenue:
            result.append({"收入": StringUtils.str_amount(revenue)})
        budget = media_info.tmdb_info.get("budget")
        if media_info.vote_average:
            result.append({"成本": StringUtils.str_amount(budget)})
        if budget:
            result.append({"原始语言": media_info.original_language})
        production_country = self.get_get_production_country_names(tmdbinfo=media_info.tmdb_info)
        if production_country:
            result.append({"出品国家": production_country}),
        production_company = self.get_tmdb_production_company_names(tmdbinfo=media_info.tmdb_info)
        if production_company:
            result.append({"制作公司": production_company})

        return result
