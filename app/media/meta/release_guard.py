"""Opt-in checks for automatic release identification.

An explicit release rule can select one work and one bounded numbering scheme.
A download constraint, a conflicting rule, or missing provider data vetoes it.
Nothing in this module writes to the history or to the normal identity cache.
"""
import html
import unicodedata
from functools import lru_cache

import regex as re

from app.utils.types import MediaType


class Unconfirmed(ValueError):
    """Stop automatic processing without publishing a partial match."""


def settings():
    from config import Config
    value = (Config().get_config("media") or {}).get("recognition_guard")
    if value is None:
        return {}
    # A malformed opt-in must not silently re-enable unchecked matching.
    if not isinstance(value, dict) or not isinstance(value.get("enabled", False), bool):
        return {"enabled": True, "rules": None}
    return value


def enabled():
    return settings().get("enabled") is True


def general_only():
    options = settings()
    return options.get("enabled") is True and options.get("general_only") is True


def clean_title(value):
    return unicodedata.normalize("NFKC", html.unescape(str(value or ""))).strip()


def integer(value, lo=1, hi=99999):
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


@lru_cache(maxsize=256)
def _pattern(pattern):
    if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 512:
        raise Unconfirmed("作品规则的匹配表达式为空或过长")
    return re.compile(pattern, re.IGNORECASE)


def select_rule(text, rules):
    if not isinstance(rules, list) or len(rules) > 256:
        raise Unconfirmed("作品规则必须是最多 256 项的列表")
    selected = None
    for rule in rules:
        if not isinstance(rule, dict):
            raise Unconfirmed("作品规则格式不正确")
        try:
            expression = _pattern(rule.get("match"))
            if expression.search("", timeout=0.02):
                raise Unconfirmed("作品规则不能匹配空标题")
            match = expression.search(text, timeout=0.02)
            if not match:
                continue
            if not match.group().strip():
                raise Unconfirmed("作品规则缺少实际匹配文本")
        except (re.error, TypeError, TimeoutError) as exc:
            raise Unconfirmed("作品规则无效或匹配超时") from exc
        if selected is not None:
            raise Unconfirmed("多个作品规则同时命中")
        selected = rule
    return selected


def check_rule(rule):
    base = {"match", "type", "tmdb_id", "year"}
    tv = {"season", "source_season", "first", "last", "offset", "allow_pack"}
    if (not integer(rule.get("tmdb_id"), hi=999999999)
            or not integer(rule.get("year"), 1800, 2199)
            or rule.get("type") not in ("movie", "tv", "anime")):
        raise Unconfirmed("作品规则缺少有效的类型、TMDB ID 或年份")
    if rule["type"] == "movie":
        if set(rule) - base:
            raise Unconfirmed("电影作品规则包含不支持的字段")
        return
    if (set(rule) - base - tv or not integer(rule.get("season"), hi=999)
            or not integer(rule.get("source_season", rule["season"]), hi=999)
            or not integer(rule.get("first", 1)) or not integer(rule.get("last"))
            or rule.get("first", 1) > rule["last"]
            or not integer(rule.get("offset", 0), -99999)
            or not isinstance(rule.get("allow_pack", False), bool)):
        raise Unconfirmed("剧集作品规则的季集范围或字段无效")


# Read the number from this release, never from its parent/download title.
# Distinct S/E tokens and separated episode lists are not a single range.
_FORMAL = re.compile(r"(?i)(?<![a-z0-9])S(\d{1,3})[ ._-]*E(?:P)?(\d{1,5})"
                     r"(?:[ ]*[-~][ ]*E?(\d{1,5}))?(?!\d|[.]\d{1,2}(?!\d))")
_BRACKET = re.compile(r"(?i)\[\s*(\d{1,3})(?:\s*[-~]\s*(\d{1,3}))?"
                      r"(?:v\d+)?\s*(?:Fin|End|完|(?:精修|精校|修正)?合集|TV全集[^\]]*)?\s*\]")
_TRAILING = re.compile(r"(?i)(?:\s+-\s*|\s+#|\bEP?|第)(\d{1,4})(?:\s*[-~]\s*E?(\d{1,4}))?"
                       r"(?:v\d+)?(?=\s*(?:[話话集]|\[|\(|$|\.(?:mkv|mp4|ts|avi|m4v|ass|ssa|srt|sub|idx|sup|vtt)$))")
_SEASON = re.compile(r"(?i)(?<![a-z0-9])S(?:eason[ ._]*)?(\d{1,3})(?![a-z0-9]|[.]\d{1,2}(?!\d))")


def numbering(text):
    formal = list(_FORMAL.finditer(text))
    if len(formal) > 1:
        raise Unconfirmed("含有多个独立季集标记")
    if formal:
        m = formal[0]
        if any(int(extra[1]) != int(m[1]) for extra in _SEASON.finditer(text)):
            raise Unconfirmed("文件含有冲突的季号")
        if any((int(extra[1]), int(extra[2] or extra[1])) != (int(m[2]), int(m[3] or m[2]))
               for extra in _BRACKET.finditer(text)):
            raise Unconfirmed("文件含有冲突的集号")
        if re.match(r"(?i)[ ._+~-]*E\d|[+~-]\d", text[m.end():]):
            raise Unconfirmed("含有无法完整表达的多集编号")
        return int(m[1]), int(m[2]), int(m[3] or m[2])
    seasons = {int(m[1]) for m in _SEASON.finditer(text)}
    seasons.update(int(n) for n in re.findall(r"(?i)\b(\d{1,2})(?:st|nd|rd|th) Season\b", text))
    if len(seasons) > 1:
        raise Unconfirmed("含有多个独立发布季")
    spans = {(int(m[1]), int(m[2] or m[1])) for pattern in (_BRACKET, _TRAILING)
             for m in pattern.finditer(text)}
    if len(spans) > 1:
        raise Unconfirmed("含有冲突的发布集号")
    first, last = next(iter(spans), (None, None))
    return next(iter(seasons), None), first, last


def apply_rule(meta, rule, text, is_file):
    """Set a working copy's proposed numbers. The caller must validate the provider."""
    check_rule(rule)
    season, first, last = numbering(text)
    if rule["type"] == "movie":
        release_years = {int(n) for n in re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d|[pPiI])", text)}
        if release_years and rule["year"] not in release_years:
            raise Unconfirmed("电影发布年份与作品规则冲突")
        if season is not None or first is not None:
            raise Unconfirmed("电影规则不能接管带明确剧集编号的发布")
        meta.type = MediaType.MOVIE
        meta.begin_season = meta.end_season = meta.begin_episode = meta.end_episode = None
        meta.total_seasons = meta.total_episodes = 0
        return
    if season is not None and season != rule.get("source_season", rule["season"]):
        raise Unconfirmed("发布季与作品规则冲突")
    if first is None:
        # Bare episode numbers are only allowed in a reviewed title format.
        m = re.search(r"(?i)\s(\d{1,3})(?:\s+END)?\s*\[(?:BD|WEB|\d{3,4}p)", text)
        if m:
            first = last = int(m[1])
        elif is_file or not rule.get("allow_pack") or meta.get_episode_list():
            raise Unconfirmed("作品规则缺少可验证的文件集号")
    if first is not None:
        if not rule.get("first", 1) <= first <= last <= rule["last"]:
            raise Unconfirmed("集号超出已核对的发布范围")
        first += rule.get("offset", 0)
        last += rule.get("offset", 0)
        if not 1 <= first <= last <= 99999:
            raise Unconfirmed("作品规则映射出了无效集号")
    meta.type = MediaType.TV
    meta.begin_season, meta.end_season, meta.total_seasons = rule["season"], None, 1
    meta.begin_episode, meta.end_episode = first, last if first != last else None
    meta.total_episodes = last - first + 1 if first is not None else 0


def validate(meta, info, fetch_season, hint=None, context=None, rule=None, is_file=False, text=""):
    if not info or not integer(info.get("id"), hi=999999999):
        raise Unconfirmed("未取得可验证的作品详情")
    kind = info.get("media_type")
    if kind not in (MediaType.TV, MediaType.MOVIE):
        raise Unconfirmed("作品类型未知")
    movie = kind == MediaType.MOVIE
    if not (info.get("release_date") if movie else info.get("first_air_date")):
        raise Unconfirmed("作品没有可核实的首映日期")
    if (hint and (hint == MediaType.MOVIE) != movie) or (rule and (rule["type"] == "movie") != movie):
        raise Unconfirmed("作品类型冲突")
    if hint == MediaType.ANIME or (rule and rule["type"] == "anime"):
        ids = info.get("genre_ids") or [g.get("id") for g in info.get("genres") or []]
        if not any(str(n) == "16" for n in ids):
            raise Unconfirmed("作品缺少动画分类")
    if rule:
        date = info.get("release_date" if movie else "first_air_date")
        if rule["tmdb_id"] != info.get("id") or str(date or "")[:4] != str(rule["year"]):
            raise Unconfirmed("作品规则与 TMDB 身份或首映年份冲突")
    if context:
        bound = context.get("tmdb_info") or {}
        if bound.get("id") != info["id"] or bound.get("media_type") != kind:
            raise Unconfirmed("作品身份与原下载任务冲突")
        if context.get("special_target"):
            raise Unconfirmed("下载任务含有需要单独核验的特殊内容")
    if movie:
        if (meta.get_episode_list() or meta.begin_season is not None
                or (context and (context.get("seasons") or context.get("episodes")))):
            raise Unconfirmed("电影候选不能接管剧集编号")
        return
    seasons, episodes = meta.get_season_list(), meta.get_episode_list()
    if (len(seasons) != 1 or not integer(seasons[0], hi=999)
            or (is_file and not episodes)):
        raise Unconfirmed("普通文件需要单季及明确集号")
    season = seasons[0]
    if sum(s.get("season_number") == season for s in info.get("seasons") or []) != 1:
        raise Unconfirmed("目标季不存在或不唯一")
    if context:
        scheme = context.get("numbering")
        task_seasons, task_episodes = seasons, episodes
        if scheme != "tmdb":
            src, begin, end = numbering(text)
            if scheme not in (None, "release") or begin is None or end < begin:
                raise Unconfirmed("旧下载任务的编号语义未确认")
            raw = list(range(begin, end + 1))
            if scheme == "release":
                task_seasons, task_episodes = ([src] if src is not None else []), raw
            elif raw != episodes or (src is not None and src != season):
                # With no numbering tag, both interpretations must give the same answer.
                raise Unconfirmed("旧下载任务不能安全换算编号")
        for field, values in (("seasons", task_seasons), ("episodes", task_episodes)):
            allowed = context.get(field)
            if allowed and (not isinstance(allowed, list) or not all(integer(v, 0) for v in allowed)
                            or not values or not set(values).issubset(allowed)):
                raise Unconfirmed("季集与原下载任务冲突")
    if not episodes:
        if meta.begin_episode is not None or meta.end_episode is not None:
            raise Unconfirmed("无效的单集范围不能作为整季处理")
        return
    data = fetch_season(info["id"], season) or {}
    entries = data.get("episodes") or []
    numbers = [ep.get("episode_number") for ep in entries]
    if (data.get("season_number") != season or not all(integer(n) for n in numbers)
            or len(set(numbers)) != len(numbers) or not set(episodes).issubset(numbers)
            or any(ep.get("season_number", season) != season
                   or ep.get("show_id", info["id"]) != info["id"] for ep in entries)):
        raise Unconfirmed("TMDB 单集列表未能完整验证目标季集")
    if not rule and general_only():
        from app.media.meta.general_recognition import check_chapter_episode
        check_chapter_episode(text, info, season, entries, episodes)
    year = (meta.note or {}).get("episode_air_year")
    if year and any(str(ep.get("air_date") or "")[:4] != year
                    for ep in entries if ep["episode_number"] in episodes):
        raise Unconfirmed("集标题后的年份与正式单集日期不一致")


def title_supported(raw, parsed_names, provider_names):
    """Compare against the unmodified release, not a name invented by a model."""
    def key(s):
        return re.sub(r"[\W_]+", "", clean_title(s).casefold())

    source = key(raw)
    candidates = {key(name) for name in provider_names if name}
    # A long, otherwise exact romanization can differ solely in Japanese を.
    japanese = key(re.sub(r"(?i)\bwo\b", "o", raw))
    if any(len(name) >= 25 and name in japanese for name in
           (key(re.sub(r"(?i)\bwo\b", "o", n)) for n in provider_names if n)):
        return True
    parsed = {key(name) for name in parsed_names if name}
    if any(name and name in source for name in parsed & candidates):
        return True
    # Allow a translated title or abbreviation only where the release has
    # enough information to distinguish it from a short common word.
    if any(len(name) >= 4 and name in source for name in candidates):
        return True
    return any(len(name) >= 12 and name in source and
               any(other.startswith(name) for other in candidates) for name in parsed)


def check_numbers(text, meta, is_file, *, verified_season=None):
    """Protect explicit numbering in releases without a reviewed mapping."""
    season, first, last = numbering(text)
    absolute = (meta.note or {}).get("absolute_episode_mapping") or {}
    if (absolute and first is not None and absolute.get("source_episodes") == list(range(first, last + 1))
            and absolute.get("target_episodes") == meta.get_episode_list()
            and meta.get_season_list() == [absolute.get("target_season")]):
        return
    if ((meta.note or {}).get("episode_mapping") or {}).get("provider") == "configured":
        return
    if season is not None and meta.get_season_list() != [verified_season or season]:
        raise Unconfirmed("发布季与候选季不一致，需确认编号映射")
    if first is not None:
        if last < first or first < 1 or last - first > 2000:
            raise Unconfirmed("发布集号范围无效")
        if meta.get_episode_list() != list(range(first, last + 1)):
            raise Unconfirmed("文件或发布标题标明的集号与候选不一致")
    if is_file and meta.type != MediaType.MOVIE and not meta.get_episode_list():
        raise Unconfirmed("文件没有可核实的集号")


def prepare_ordinary(meta, info, text, is_file):
    """Repair unambiguous release syntax before validating all episode IDs."""
    if meta.skip_reason:
        raise Unconfirmed(meta.skip_reason)
    if re.search(r"(?:修正|修复|修復|修訂|更新)第.{1,7}[集話话]字幕", text):
        # The annotation may be the only number on a re-upload of a whole pack.
        if numbering(text)[1] is None:
            raise Unconfirmed("字幕修正说明不足以确定发布范围")
    if info.get("media_type") != MediaType.TV:
        return
    if (not (meta.note or {}).get("episode_mapping") and not (meta.note or {}).get("absolute_episode_mapping") and
            not (meta.note or {}).get("llm", {}).get("applied") and
            meta.begin_season in (None, 1) and meta.end_season is None
            and meta.get_episode_list() and numbering(text)[0] is None):
        named = named_season(text, info)
        if named:
            meta.begin_season = named
            meta.note["provider_season_name"] = named
    if (not is_file and meta.begin_season is None and meta.begin_episode is None
            and info.get("seasons") and meta.type == MediaType.MOVIE):
        regular = [s["season_number"] for s in info["seasons"] if s.get("season_number", 0) > 0]
        if regular == [1]:
            meta.type, meta.begin_season = MediaType.TV, 1
    if (is_file or (meta.note or {}).get("episode_mapping") or
            (meta.note or {}).get("llm", {}).get("applied")):
        return
    matches = list(_BRACKET.finditer(text))
    if len(matches) == 1 and matches[0][2] is not None and not _FORMAL.search(text):
        _, begin, end = numbering(text)
        if begin and begin < end and meta.get_episode_list() in ([], [begin], [end]):
            meta.type = MediaType.TV
            meta.begin_episode, meta.end_episode = begin, end
            meta.total_episodes = end - begin + 1


def isolate_air_year(meta, text):
    """A year after SxxExx and the episode title must match that episode's air date."""
    formal = _FORMAL.search(text)
    year = str(meta.year or "")
    if not formal or not re.fullmatch(r"(?:19|20)\d{2}", year):
        return
    if re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", text[:formal.start()]):
        return
    tail = text[formal.end():]
    if re.match(r"[ ._-]+[a-zA-Z\u4e00-\u9fff][^\[\]]{1,90}?[ ._-]+" + year + r"(?!\d)", tail):
        meta.note["episode_air_year"] = year
        meta.year = None


def named_season(text, info):
    """Require a unique literal, non-generic season title bounded by separators."""
    hits = set()
    for s in info.get("seasons") or []:
        n = s.get("season_number")
        name = clean_title(s.get("name")).strip(" !?。")
        if (not integer(n, hi=999) or len(name) < 3 or name.isdecimal()
                or re.fullmatch(r"(?i)(?:season\s*\d+|第\s*.+?\s*[季期]|specials?|特别篇)", name)):
            continue
        if re.search(r"(?i)(?<!\w)" + re.escape(name) + r"(?!\w)", text):
            hits.add(n)
    if len(hits) > 1:
        raise Unconfirmed("发布名含有多个正式季名")
    return next(iter(hits), None)
