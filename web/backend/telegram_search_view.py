"""Read-only Telegram message rendering and shared preference filtering.

These functions consume session snapshots, with no persistence, transport or
job scheduling. Automatic selection uses the same filtered results as the view.
"""
import math
import re
import time
from collections import Counter

from app.conf import ModuleConf
from app.helper.search_sessions import ACTIVE_SEARCH_STATES, unpack_media
from app.utils import StringUtils

PAGE_SIZE = 5


def matches_site(item, preferences):
    # 旧快照没有来源 ID，仅此时按名称兼容历史偏好。
    if preferences.get('site_ids') and item.get('search_source_id'):
        return item['search_source_id'] in preferences['site_ids']
    return not preferences['sites'] or item.get('site') in preferences['sites']


def selected_source(item, preferences, index=None):
    """同一资源可能存在于多个来源。选定站点后，展示和提交都必须使用它的地址。"""
    sources = item.get('sources', [])
    if index is not None:
        if 0 <= index < len(sources) and matches_site(sources[index], preferences):
            return sources[index]
        return None
    if matches_site(item, preferences):
        return item
    return next((source for source in sources if matches_site(source, preferences)), None)


def visible_results(record: dict) -> list[tuple[str, dict]]:
    prefs = record['preferences']
    # 共用高级搜索的分辨率表达式，2160p 偏好也匹配标为 4K 的网页资源。
    quality = prefs['quality']
    if quality == '2160p':
        quality = ModuleConf.TORRENT_SEARCH_PARAMS['pix']['4k']
    items = []
    for rid, data in record['results'].items():
        if quality and not re.search(quality, str(data.get('resource_pix') or ''), re.I):
            continue
        if prefs['max_gb'] and float(data.get('size') or 0) > prefs['max_gb'] * 1024 ** 3:
            continue
        source = selected_source(data, prefs)
        if source:
            items.append((rid, data if source is data else {**data, **source}))
    return sorted(items, key=lambda item: (int(item[1].get('res_order') or 0),
                  int(item[1].get('site_order') or 0), int(item[1].get('seeders') or 0)), reverse=True)


def render_search_message(record: dict) -> tuple[str, list[list[dict[str, str]]]]:
    def button(label, action, argument='0'):
        return {'text': label, 'callback_data': f"nts:{record['id']}:{record['epoch']}:{action}:{argument}"}
    media = unpack_media(record['selected']) if record['selected'] else None
    title = media.get_title_string() if media else record['query']
    lines, rows = [title[:180], record['message']], []
    if media:
        lines += [f'{media.original_title or media.title} · 评分 {media.vote_average or "未知"}',
                  str(media.overview or '')[:240]]
    for rid, operation in list(record['downloads'].items())[-5:]:
        name = record['results'].get(rid, {}).get('org_string') or rid
        lines.append(f"下载任务 {str(name)[:70]}：{operation['message']}")
    if time.time() > record['expires_at']:
        rows = [[button('重新搜索', 'restart'), button('下载状态', 'status')]]
        if record['state'] in ACTIVE_SEARCH_STATES | {'failed', 'interrupted'}:
            rows.insert(0, [button('停止搜索', 'cancel')])
        return '\n'.join(lines + ['搜索已过期，请重新搜索。已提交的下载仍保留。']), rows
    if record['state'] in ('canceled', 'interrupted', 'failed'):
        rows = [[button('重新搜索', 'restart'), button('换一部', 'change')], [button('下载状态', 'status')]]
        if record['state'] != 'canceled':
            rows.insert(0, [button('停止搜索', 'cancel')])
        return '\n'.join(lines), rows
    view = record['view']
    # 搜索尚在进行时，当前详情可能被容量上限淘汰，或被新的站点偏好排除。
    detail = record['results'].get(record.get('detail')) if view == 'detail' else None
    detail_source = selected_source(detail, record['preferences']) if detail else None
    if view == 'preferences':
        prefs = record['preferences']
        lines += ['筛选仅作用于当前结果；扩大站点范围后请重新搜索。',
                  '画质：' + (prefs['quality'] or '不限'),
                  '大小上限：' + (str(prefs['max_gb']) + ' GB' if prefs['max_gb'] else '不限'),
                  '站点：' + ('、'.join(prefs['sites']) or '全部')]
        rows = [[button('切换画质', 'quality'), button('切换大小', 'size')],
                [button('选择站点', 'sites'), button('下载设置', 'settings')],
                [button('保存为我的偏好', 'save')],
                [button('返回资源' if record['selected'] else '返回电影选择',
                        'results' if record['selected'] else 'candidates')]]
    elif view in ('sites', 'settings'):
        options = record.get('site_options' if view == 'sites' else 'setting_options', [])
        page = min(record['page'], max(0, math.ceil(len(options) / PAGE_SIZE) - 1))
        for index in range(page * PAGE_SIZE, min(len(options), (page + 1) * PAGE_SIZE)):
            label = options[index] if view == 'sites' else options[index]['name']
            argument = str(index)
            if view == 'sites' and record.get('site_option_ids'):
                argument = record['site_option_ids'][index]
                if index and options.count(label) > 1:
                    label = f"{label[:37]} ({argument[1:9]})"
            rows.append([button(label[:50], 'site' if view == 'sites' else 'setting', argument)])
        rows.append([button('上一页', 'page', str(max(0, page - 1))), button('下一页', 'page', str(page + 1))])
        rows.append([button('返回筛选', 'preferences')])
    elif view == 'candidates':
        count = len(record['candidates'])
        page = min(record['page'], max(0, math.ceil(count / PAGE_SIZE) - 1))
        for index in range(page * PAGE_SIZE, min(count, (page + 1) * PAGE_SIZE)):
            media = unpack_media(record['candidates'][index])
            lines.append(f'{index + 1}. {media.get_title_string()} / {media.original_title or ""} · 评分 {media.vote_average or "未知"}')
            rows.append([button(media.get_title_string()[:60], 'pick', str(index))])
        if count:
            rows.append([button('上一页', 'page', str(max(0, page - 1))), button('下一页', 'page', str(page + 1))])
        if record['more_candidates']:
            rows.append([button('查询更多候选', 'more')])
        if record['state'] == 'candidates':
            rows.append([button('搜索偏好', 'preferences')])
    elif detail_source:
        rid = record['detail']
        item = {**detail, **detail_source}
        lines += [str(item.get('org_string', ''))[:700], str(item.get('description') or '')[:1000],
                  '音轨/字幕：请以发布说明为准，未确认信息不作推断']
        rows = [[button('返回资源', 'results')]]
        if item.get('enclosure'):
            rows[0].insert(0, button('下载这个资源', 'download', rid))
        else:
            lines.append(f"来源：{item.get('site') or ''} · 仅提供站点详情，无法直接下载")
        if item.get('enclosure') and len(item.get('sources', [])) > 1:
            for index, source in enumerate(item['sources']):
                if source.get('enclosure') and matches_site(source, record['preferences']):
                    rows.append([button(f"从 {source['site']} 下载", 'source', f'{rid}_{index}')])
        url = item.get('page_url') or ''
        if url.startswith(('https://', 'http://')):
            rows.append([{'text': '站点详情', 'url': url}])
    else:
        report = Counter(value['state'] for value in record['report'].values())
        completed = sum(report[value] for value in ('done', 'empty', 'filtered', 'failed', 'unsupported'))
        if report:
            lines.append(f"站点：{completed}/{len(record['report'])} 已返回；超时 {report['timeout']}；失败 {report['failed']}；繁忙 {report['busy']}")
            lines.append(f"无结果 {report['empty']}；过滤后为空 {report['filtered']}；片名不支持 {report['unsupported']}")
            warnings = [f"{site['name'][:40]}：{site['reason'][:100]}"
                        for site in record['report'].values() if site.get('reason')]
            lines.extend(warnings[:3])
        items = visible_results(record)
        page = min(record['page'], max(0, math.ceil(len(items) / PAGE_SIZE) - 1))
        lines.append(f'有效资源 {len(items)} / 已收集 {len(record["results"])}，第 {page + 1} 页')
        if len(record['results']) >= 500:
            lines.append('已保留前 500 条资源，可缩小站点或关键词范围重新搜索。')
        if record['state'] in ACTIVE_SEARCH_STATES:
            lines.append('搜索尚未完成；开启自动下载时，会等待全部搜索结束。')
        for index, (rid, item) in enumerate(items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], start=page * PAGE_SIZE + 1):
            size = StringUtils.str_filesize(int(item.get('size') or 0))
            lines += [f"{index}. {str(item.get('org_string') or item.get('title'))[:150]}",
                      f"{size} · 做种 {item.get('seeders') or 0} · {item.get('site') or ''}"]
            if not item.get('enclosure'):
                rows.append([button(f'{index} 仅查看详情', 'detail', rid)])
                continue
            operation = record['downloads'].get(rid)
            if operation:
                lines.append(operation['message'])
            retryable = not operation or operation['state'] == 'not_submitted'
            rows.append([button(f'{index} 下载' if retryable else f'{index} 查看状态',
                                'download' if retryable else 'status', rid if retryable else '0'), button('详情', 'detail', rid)])
        if items:
            rows.append([button('上一页', 'page', str(max(0, page - 1))), button('下一页', 'page', str(page + 1))])
        rows.append([button('筛选与偏好', 'preferences'), button('刷新结果', 'results')])
        if not items and record['selected'] and record['state'] not in ACTIVE_SEARCH_STATES | {'exists'}:
            rows.append([button('订阅这部作品', 'subscribe')])
    if record['state'] in ACTIVE_SEARCH_STATES:
        rows.append([button('停止搜索', 'cancel')])
    else:
        rows.append([button('重新搜索', 'restart'), button('换一部', 'change')])
    if record['selected'] and (record['selected'].get('poster_path') or '').startswith('https://'):
        rows.append([{'text': '查看海报', 'url': record['selected']['poster_path']}])
    if record['downloads']:
        rows.append([button('查询下载状态', 'status')])
    return '\n'.join(lines)[:3900], rows
