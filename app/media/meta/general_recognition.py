"""Release evidence from provider titles only. No work IDs or per-title mappings."""
import re

import zhconv

from app.media.meta.recognition import cached_recognition_query
from app.media.meta.release_guard import Unconfirmed, clean_title, numbering
from app.utils.types import MediaType


def key(value):
    value = zhconv.convert(clean_title(value), 'zh-cn').casefold()
    return re.sub(r'[^\w★☆]+|_', '', value)


def parts(text):
    """Ignore the fansub tag, episode titles and technical blocks."""
    title = re.sub(r'^\s*(?:\[[^\]]{1,70}\]|【[^】]{1,70}】)\s*', '', clean_title(text), count=1)
    title = re.split(r'(?i)\[\s*\d|\s+-\s+\d{1,4}\b|(?<![a-z0-9])s\d{1,3}[ ._-]*ep?\d|'
                     r'[ ._]\d{3,4}[pi]\b|\[(?:web|BD|HEVC|AVC|CR |NF )', title, maxsplit=1)[0]
    return [s.strip(' ._[]【】') for s in re.split(r'(?<!\d)/|/(?!\d)|\]\s*\[', title) if s.strip()]


def base(value):
    return re.sub(r'(?i)(?:第[一二三四五六七八九十\d]+[季期]|(?<![a-z])s(?:eason *)?\d{1,2}\b)', '', value)


def prefer_full(text, query, candidates, names):
    """Only discriminate within the fully read set, before checking numbering."""
    fragments = {key(base(s)) for s in parts(text)}
    fragments = {s for s in fragments if len(s) >= 4}
    if not fragments:
        return None
    hits = {}
    for item in candidates:
        matches = fragments.intersection(key(t) for t in names(item))
        if matches:
            hits[item['id']] = matches
    if len(hits) == 1:
        ident, values = next(iter(hits.items()))
        if any(v != key(query) and (len(v) > len(key(query)) or '☆' in v or '★' in v) for v in values):
            return ident
    if len(hits) > 1:
        # A distinctive subtitle must account for all other matched titles too.
        winners = [i for i, m in hits.items() if all(m > h for j, h in hits.items() if j != i)]
        if winners:
            return winners[0]
        original = [i['id'] for i in candidates if i['id'] in hits
                    and key(i.get('original_name')) in fragments and i.get('first_air_date')]
        if len(original) == 1 and len(key(query)) >= 8 and key(query) in fragments:
            return original[0]
    return None


def canonical(value):
    value = clean_title(value).casefold()
    for num, word in enumerate(('first', 'second', 'third', 'fourth', 'fifth'), 1):
        value = re.sub(r'\b' + word + r'\s+season\b', 's' + str(num), value)
    value = re.sub(r'(?<![a-z])s(?:eason[ ._-]*)?0*(\d+)', r's\1', value)
    value = re.sub(r'\b(act|part)\s*(ii|iii|iv|v)\b',
                   lambda m: m[1] + str(('i','ii','iii','iv','v').index(m[2])+1), value)
    return key(value)


def named_target(text, info, aliases, english):
    fields = [canonical(s) for s in parts(text)]
    titles = {canonical(info.get(k)) for k in ('name', 'original_name')}
    found = []
    for item in list(info.get('seasons') or []) + list(english.get('seasons') or []):
        n = item.get('season_number')
        name = canonical(item.get('name'))
        if not n or not name or name in titles or re.fullmatch(
                r's\d+|第.+[季期]|specials?|本篇|正片|part\d+|cour\d+', name):
            continue
        # A first-season label can simply be a localized series name.
        if n == 1 and any(key(a) == name for a in aliases) and any(
                f.startswith(name) and len(f) >= len(name) + 4 for f in fields):
            continue
        stem = re.sub(r'(?:篇|编|arc)$', '', name)
        if len(stem) == 1 and stem.isalpha() and stem.isascii():
            # Single-letter sequel: require the full alias, never the letter alone.
            known = {key(a) for a in aliases}
            if any(t + stem in fields and t + stem in known for t in titles if len(t) >= 4):
                found.append((n, name))
        elif len(stem) >= 4 and any(stem in f for f in fields):
            found.append((n, stem))
        elif name.endswith('arc') and len(stem) >= 12:
            # Localized arc suffixes can differ. Require two complete shared
            # words plus an exact alternate title registered for the work.
            words = clean_title(item['name']).split()
            prefix = canonical(' '.join(words[:2]))
            if (len(words) >= 4 and len(prefix) >= 9
                    and any(prefix in f and f in {canonical(a) for a in aliases} for f in fields)):
                found.append((n, prefix))
    # A shorter embedded chapter is not independent evidence.
    unique = {(n, a) for n, a in found if not any(a != b and a in b for _, b in found)}
    if len({n for n, _ in unique}) > 1:
        raise Unconfirmed('发布名包含不同季的篇章证据')
    return next(iter(sorted(unique)), (None, ''))


def sequel(text, aliases):
    fields = {key(s) for s in parts(text)}
    names = {key(a) for a in aliases}
    numbers = set()
    for f in fields:
        for label, n in (('贰', 2), ('弐', 2), ('ii', 2), ('iii', 3), ('iv', 4), ('2', 2), ('3', 3)):
            if f.endswith(label) and len(f) >= 6 and f[:-len(label)] in names:
                numbers.add(n)
    if len(numbers) > 1:
        raise Unconfirmed('发布名包含不同续作序号')
    return next(iter(numbers), None)


def refine(meta, info, text, names, tv):
    if info.get('media_type') != MediaType.TV:
        check_movie(text, info, names)
        return
    if re.search(r'(?i)\[movie\]', text):
        raise Unconfirmed('电影标记与剧集候选冲突')
    seasons = [s['season_number'] for s in info.get('seasons') or [] if s.get('season_number', 0) > 0]
    if (len(seasons) < 2 or not meta.get_episode_list() or meta.end_season is not None
            or meta.note.get('absolute_episode_mapping') or meta.note.get('episode_mapping')):
        return
    if nested_chapter(text, names):
        raise Unconfirmed('篇章下另含子标题，不能确定是否重新计集')
    src, first, _ = numbering(text)
    target, label = named_target(text, info, names, {})
    if not target and any(g.get('id') == 16 for g in info.get('genres', [])):
        detail = cached_recognition_query(('season-names', info['id'], 'en-US'),
                                          lambda: tv.details(info['id'], None, language='en-US'))
        if not detail or detail.get('id') != info['id']:
            raise Unconfirmed('无法核实多语言季名')
        target, label = named_target(text, info, names, detail)
    if not target and first is not None and src is None and meta.begin_season in (None, 1):
        target = sequel(text, names)
        label = 'ordinal'
    if not target:
        return
    if target not in seasons:
        raise Unconfirmed('续作序号与正式分季不一致')
    if src and src != target and not label.endswith('s' + str(src)):
        raise Unconfirmed('篇章与明确季号冲突，需核对分季方式')
    if meta.begin_season not in (None, 1, src, target):
        raise Unconfirmed('篇章与已识别季号冲突')
    meta.begin_season = target
    meta.note['general_evidence'] = {'source': src, 'target': target, 'title': label}
    return target


def combined_title(text, info):
    local, original = key(info.get('name')), key(info.get('original_name'))
    return bool(local and original and local != original and
                any(key(s) in (local + original, original + local) for s in parts(text)))


def check_movie(text, info, names):
    # Film series often share a title stem. Require the subtitle when one is present.
    years = set(re.findall(r'(?i)(?<![\dx×])(?:19|20)\d{2}(?!\d|[x×]\d)', text))
    if len(years) == 1 and str(info.get('release_date') or '')[:4] not in years:
        raise Unconfirmed('电影发行年份与候选首映年份不符')
    fields = [key(s) for s in parts(text)]
    known = {key(n) for n in names}
    title = key(info.get('title'))
    if (len(fields) > 1 and title and len(fields[0]) >= len(title) + 4
            and title in fields[0] and fields[0] not in known):
        raise Unconfirmed('电影候选未覆盖完整的系列副标题')


def nested_chapter(text, names):
    # An extra subtitle after a registered arc can restart numbering within it.
    known = {key(n) for n in names}
    for field in parts(text):
        if key(field) in known:
            continue
        for marker in re.finditer(r'(?i)(?:[篇編编]|[- ]hen)(?=\s*[-:～~]|\s+[a-z]{3,})', field):
            title = key(field[:marker.end()])
            if len(title) >= 5 and title in known and len(key(field[marker.end():])) >= 3:
                return True
    return False


def check_chapter_episode(text, info, season, entries, selected):
    """Veto a local episode index when a subheading points to another episode."""
    if len(selected) != 1:
        return
    title = next((key(s.get('name')) for s in info.get('seasons') or []
                  if s.get('season_number') == season), '')
    if len(title) < 4:
        return
    for part in parts(text):
        for match in re.finditer(r'[:～]|\s+-\s+', part):
            if not key(part[:match.start()]).endswith(title):
                continue
            subtitle = key(part[match.end():].split(']')[0])
            if len(subtitle) < 4:
                continue
            matching = {ep['episode_number'] for ep in entries
                        if key(ep.get('name')).startswith(subtitle[:4])}
            if matching and selected[0] not in matching:
                raise Unconfirmed('子标题与当前单集不符，可能使用了篇内编号')
