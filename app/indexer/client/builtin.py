import copy
import datetime
import time

import log
from app.helper import IndexerHelper, IndexerConf, ProgressHelper, ChromeHelper
from app.indexer.client._base import _IIndexClient
from app.indexer.client._web_source import SourceError, WebSource
from app.indexer.client._rarbg import Rarbg
from app.indexer.client._render_spider import RenderSpider
from app.indexer.client._spider import TorrentSpider
from app.indexer.client._tnode import TNodeSpider
from app.sites import Sites
from app.utils import StringUtils
from app.utils.search_cancellation import search_is_canceled
from app.utils.types import SearchType, IndexerType
from config import Config


class BuiltinIndexer(_IIndexClient):
    schema = "builtin"
    _client_config = {}
    index_type = IndexerType.BUILTIN.value
    progress = None
    sites = None

    def __init__(self, config=None):
        super().__init__()
        self._client_config = config or {}
        self.init_config()

    def init_config(self):
        self.sites = Sites()
        self.progress = ProgressHelper()

    @classmethod
    def match(cls, ctype):
        return True if ctype in [cls.schema, cls.index_type] else False

    def get_status(self):
        """
        检查连通性
        :return: True、False
        """
        return True

    def get_indexers(self, check=True, public=True, indexer_id=None, web=False):
        ret_indexers = []
        # 选中站点配置
        indexer_sites = Config().get_config("pt").get("indexer_sites") or []
        domains = set()
        chrome_ok = ChromeHelper().get_status()
        public_sites = {StringUtils.get_url_domain(host): (host, attr)
                        for host, attr in self.sites.get_public_sites()}
        for site in self.sites.get_sites():
            url = site.get("signurl") or site.get("rssurl")
            domain = StringUtils.get_url_domain(url)
            if not domain or domain in domains:
                continue
            if web and site.get('web_search') is False:
                # 禁用后也不能经下方全局公开站点清单重新加入。
                domains.add(domain)
                continue
            enabled = web and public and site.get('web_search') is True
            if site.get('search_mode') == 'web':
                if enabled:
                    ret_indexers.append(IndexerConf(
                        datas={'id': f"web-{site['id']}", 'domain': site['search_url'], 'parser': 'WebSource'},
                        name=site['name'], public=True, render=False, rule=site.get('rule'),
                        proxy=site.get('proxy'), ua=site.get('ua'), pri=site.get('pri')))
                    domains.add(domain)
                continue
            known_public = domain in public_sites
            if known_public and not public:
                continue
            if not site.get('cookie') and not (enabled and known_public):
                continue
            # 公开来源使用内建解析器和规范地址，保留用户的名称、优先级和过滤规则。
            if known_public:
                url, attr = public_sites[domain]
            else:
                attr = site
            indexer = IndexerHelper().get_indexer(
                url=url, cookie=site.get('cookie'), ua=site.get('ua'), name=site.get('name'),
                rule=site.get('rule'), pri=site.get('pri'), public=known_public,
                proxy=attr.get('proxy'), render=attr.get('render') if chrome_ok else False,
                language=attr.get('language'), parser=attr.get('parser'))
            if not indexer:
                continue
            if indexer_id and indexer.id == indexer_id:
                return indexer
            indexer.web_enabled = enabled and known_public
            if check and indexer_sites and indexer.id not in indexer_sites and not indexer.web_enabled:
                continue
            domains.add(domain)
            ret_indexers.append(indexer)
        if public:
            for domain, (host, attr) in public_sites.items():
                if domain in domains:
                    continue
                indexer = IndexerHelper().get_indexer(url=host, public=True, proxy=attr.get("proxy"),
                                                      render=attr.get("render"), language=attr.get("language"),
                                                      parser=attr.get("parser"))
                if not indexer:
                    continue
                if indexer_id and indexer.id == indexer_id:
                    return indexer
                if check and indexer_sites and indexer.id not in indexer_sites:
                    continue
                ret_indexers.append(indexer)
        return ret_indexers

    def search(self, order_seq,
               indexer,
               key_word,
               filter_args: dict,
               match_media,
               in_from: SearchType, stats=None):
        """
        根据关键字多线程检索；stats 仅记录本站原始数量和失败原因。
        """
        if not indexer or not key_word:
            return None
        if search_is_canceled():
            return []
        # 手动启用的公开来源仅用于 Web 和 Telegram，不能扩展后台订阅范围。
        interactive = in_from in (SearchType.WEB, SearchType.TG)
        indexer_sites = Config().get_config("pt").get("indexer_sites") or []
        if indexer.parser == 'WebSource':
            if not interactive:
                return []
        elif indexer_sites and indexer.id not in indexer_sites and not (
                interactive and indexer.web_enabled):
            return []
        # fix 共用同一个dict时会导致某个站点的更新全局全效
        if filter_args is None:
            _filter_args = {}
        else:
            _filter_args = copy.deepcopy(filter_args)
        # 不在设定搜索范围的站点过滤掉
        if _filter_args.get("site") and indexer.name not in _filter_args.get("site"):
            return []
        # 搜索条件没有过滤规则时，使用站点的过滤规则
        if not _filter_args.get("rule") and indexer.rule:
            _filter_args.update({"rule": indexer.rule})
        # 计算耗时
        start_time = datetime.datetime.now()
        log.info(f"【{self.index_type}】开始检索Indexer：{indexer.name} ...")
        # 特殊符号处理
        search_word = StringUtils.handler_special_chars(text=key_word,
                                                        replace_word=" ",
                                                        allow_space=True)
        # 避免对英文站搜索中文
        if indexer.language == "en" and StringUtils.is_chinese(search_word):
            if stats is not None:
                stats["state"] = "unsupported"
            log.warn(f"【{self.index_type}】{indexer.name} 无法使用中文名搜索")
            return []
        result_array = []
        try:
            if indexer.parser == 'WebSource':
                source = WebSource(indexer.domain, indexer.proxy, indexer.ua)
                result_array = source.search(search_word, _filter_args)
                if stats is not None and source.warnings:
                    stats['reason'] = '；'.join(source.warnings)
            elif indexer.parser == "Rarbg":
                imdb_id = match_media.imdb_id if match_media else None
                result_array = Rarbg().search(keyword=search_word, indexer=indexer, imdb_id=imdb_id)
            elif indexer.parser == "TNodeSpider":
                result_array = TNodeSpider(indexer=indexer).search(keyword=search_word)
            elif indexer.parser == "RenderSpider":
                result_array = RenderSpider().search(keyword=search_word,
                                                     indexer=indexer,
                                                     mtype=match_media.type if match_media else None)
            else:
                result_array = self.__spider_search(keyword=search_word,
                                                    indexer=indexer,
                                                    mtype=match_media.type if match_media else None)
        except SourceError as err:
            if stats is not None:
                stats.update(state='failed', reason=str(err))
            log.warn(f"【{indexer.name}】{err}")
            return []
        except Exception as err:
            if stats is not None:
                stats["state"] = "failed"
            print(str(err))
        if search_is_canceled():
            return []
        if stats is not None:
            stats["raw"] = len(result_array)
        if len(result_array) == 0:
            log.warn(f"【{self.index_type}】{indexer.name} 未检索到数据")
            if not _filter_args.get("_session_search"):
                self.progress.update(ptype='search', text=f"{indexer.name} 未检索到数据")
            return []
        else:
            log.warn(f"【{self.index_type}】{indexer.name} 返回数据：{len(result_array)}")
            results = self.filter_search_results(result_array=result_array,
                                              order_seq=order_seq,
                                              indexer=indexer,
                                              filter_args=_filter_args,
                                              match_media=match_media,
                                              start_time=start_time)
            if stats is not None:
                stats["state"] = "done" if results else "filtered"
            return results

    def list(self, index_id, page=0, keyword=None):
        """
        根据站点ID检索站点首页资源
        """
        if not index_id:
            return []
        indexer: IndexerConf = self.get_indexers(indexer_id=index_id)
        if not indexer:
            return []
        if indexer.parser == "RenderSpider":
            return RenderSpider().search(keyword=keyword,
                                         indexer=indexer,
                                         page=page)
        elif indexer.parser == "TNodeSpider":
            return TNodeSpider(indexer=indexer).search(keyword=keyword, page=page)
        return self.__spider_search(indexer=indexer,
                                    page=page,
                                    keyword=keyword)

    @staticmethod
    def __spider_search(indexer, keyword=None, page=None, mtype=None, timeout=30):
        """
        根据关键字搜索单个站点
        """
        spider = TorrentSpider()
        spider.setparam(indexer=indexer,
                        keyword=keyword,
                        page=page,
                        mtype=mtype)
        spider.start()
        # 循环判断是否获取到数据
        sleep_count = 0
        while not spider.is_complete:
            sleep_count += 1
            time.sleep(1)
            if sleep_count > timeout:
                break
        # 返回数据
        result_array = spider.torrents_info_array.copy()
        spider.torrents_info_array.clear()
        return result_array
