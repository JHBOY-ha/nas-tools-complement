import log
from app.helper import DbHelper
from app.indexer import Indexer
from config import Config
from app.message import Message
from app.downloader import Downloader
from app.media import Media
from app.helper import ProgressHelper
from app.utils.types import SearchType


def media_search_filters(media_info, sites):
    """各片名轮次必须使用同一作品、季集和站点约束。"""
    seasons = media_info.get_season_list() if media_info.begin_season is not None else None
    episodes = media_info.get_episode_list()
    return {"season": [1] if episodes and not seasons else seasons,
            "episode": episodes, "year": media_info.year, "type": media_info.type,
            "site": sites, "seeders": True}


def download_fallback_sites(results, context):
    """仅网页命中时，继续在同轮已选的可下载站点尝试其他片名。"""
    if not context.get('include_web') or not results or any(item.enclosure for item in results):
        return []
    return [site['name'] for site in context.get('report', {}).values() if not site.get('detail_only')]


class Searcher:
    downloader = None
    media = None
    message = None
    indexer = None
    progress = None
    dbhelper = None

    _search_auto = True

    def __init__(self):
        self.downloader = Downloader()
        self.media = Media()
        self.message = Message()
        self.progress = ProgressHelper()
        self.dbhelper = DbHelper()
        self.indexer = Indexer()
        self.init_config()

    def init_config(self):
        self._search_auto = Config().get_config("pt").get('search_auto', True)

    def search_medias(self,
                      key_word: [str, list],
                      filter_args: dict,
                      match_media=None,
                      in_from: SearchType = None,
                      search_context: dict = None):
        """
        根据关键字调用索引器检查媒体
        :param key_word: 检索的关键字，不能为空
        :param filter_args: 过滤条件
        :param match_media: 区配的媒体信息
        :param in_from: 搜索渠道
        :param search_context: 单次逻辑搜索的片名缓存和站点查询记录
        :return: 命中的资源媒体信息列表
        """
        if not key_word:
            return []
        if not self.indexer:
            return []
        return self.indexer.search_by_keyword(key_word=key_word,
                                              filter_args=filter_args,
                                              match_media=match_media,
                                              in_from=in_from,
                                              search_context=search_context)

    def search_one_media(self, media_info,
                         in_from: SearchType,
                         no_exists: dict,
                         sites: list = None,
                         filters: dict = None,
                         user_name=None, search_context=None, search_only=False):
        """
        只检索和下载一个资源，用于精确检索下载，由微信、Telegram或豆瓣调用
        :param media_info: 已识别的媒体信息
        :param in_from: 搜索渠道
        :param no_exists: 缺失的剧集清单
        :param sites: 检索哪些站点
        :param filters: 过滤条件，为空则不过滤
        :param search_only: 仅收集资源到 search_context，不改写共享结果或触发下载
        :param user_name: 用户名
        :return: 请求的资源是否全部下载完整，如完整则返回媒体信息
                 请求的资源如果是剧集则返回下载后仍然缺失的季集信息
                 搜索到的结果数量
                 下载到的结果数量，如为None则表示未开启自动下载
        """
        if not media_info:
            return None, {}, 0, 0
        # 进度计数重置
        if not search_only:
            self.progress.start('search')
        filter_args = media_search_filters(media_info, sites)
        if filters:
            filter_args.update(filters)
        # 两轮共用局部上下文，复用片名并跳过已搜索的站点/关键词组合。
        if search_context is None:
            search_context = {}
        if media_info.keyword:
            # 直接使用搜索词搜索
            first_search_name = media_info.keyword
            second_search_name = None
        else:
            # 中文名
            if media_info.cn_name:
                search_cn_name = media_info.cn_name
            else:
                search_cn_name = media_info.title
            # 英文名
            search_en_name = None
            if media_info.en_name:
                search_en_name = media_info.en_name
            else:
                if media_info.original_language == "en":
                    search_en_name = media_info.original_title
                else:
                    # 请求级英文语言不会改变媒体识别使用的默认语言。
                    en_title = self.media.get_tmdb_en_title(media_info)
                    if en_title:
                        search_en_name = en_title
            search_context["english_word"] = search_en_name
            # 两次搜索名称
            second_search_name = None
            if Config().get_config("laboratory").get("search_en_title"):
                if search_en_name:
                    first_search_name = search_en_name
                    second_search_name = search_cn_name
                else:
                    first_search_name = search_cn_name
            else:
                first_search_name = search_cn_name
                if search_en_name:
                    second_search_name = search_en_name
        # 开始搜索
        log.info("【Searcher】开始检索 %s ..." % first_search_name)
        media_list = self.search_medias(key_word=first_search_name,
                                        filter_args=filter_args,
                                        match_media=media_info,
                                        in_from=in_from,
                                        search_context=search_context)
        fallback = download_fallback_sites(media_list, search_context) if search_only else []
        # 使用名称重新搜索
        if not (search_context.get("cancel_event") and search_context["cancel_event"].is_set()) \
                and (not media_list or fallback) \
                and second_search_name \
                and second_search_name != first_search_name:
            log.info("【Searcher】尝试通过 %s 重新检索 ..." % second_search_name)
            media_list.extend(self.search_medias(key_word=second_search_name,
                                                 filter_args=dict(filter_args, site=fallback) if fallback else filter_args,
                                                 match_media=media_info,
                                                 in_from=in_from,
                                                 search_context=search_context))

        if search_only:
            # Interactive sessions own their snapshots and decide downloads only
            # after the complete search, including cancellation, has finished.
            search_context['results'] = media_list
            return None, no_exists, len(media_list), None

        if len(media_list) == 0:
            log.info("【Searcher】%s 未搜索到任何资源" % second_search_name)
            return None, no_exists, 0, 0
        else:
            if in_from in self.message.get_search_types():
                # 保存搜索记录
                self.dbhelper.delete_all_search_torrents()
                # 搜索结果排序
                media_list = sorted(media_list, key=lambda x: "%s%s%s%s" % (str(x.title).ljust(100, ' '),
                                                                            str(x.res_order).rjust(3, '0'),
                                                                            str(x.site_order).rjust(3, '0'),
                                                                            str(x.seeders).rjust(10, '0')),
                                    reverse=True)
                # 插入数据库
                self.dbhelper.insert_search_results(media_list)
                # 微信未开自动下载时返回
                if not self._search_auto:
                    return None, no_exists, len(media_list), None
            # 择优下载
            download_items, left_medias = self.downloader.batch_download(in_from=in_from,
                                                                         media_list=media_list,
                                                                         need_tvs=no_exists,
                                                                         user_name=user_name)
            # 统计下载情况，下全了返回True，没下全返回False
            if not download_items:
                log.info("【Searcher】%s 未下载到资源" % media_info.title)
                return None, left_medias, len(media_list), 0
            else:
                log.info("【Searcher】实际下载了 %s 个资源" % len(download_items))
                # 还有剩下的缺失，说明没下完，返回False
                if left_medias:
                    return None, left_medias, len(media_list), len(download_items)
                # 全部下完了
                else:
                    return download_items[0], no_exists, len(media_list), len(download_items)
