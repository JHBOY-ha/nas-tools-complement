import os
import uuid
from threading import Lock

import log
from app.conf import ModuleConf
from app.filetransfer import FileTransfer
from app.helper import DbHelper, ThreadHelper, SubmoduleHelper
from app.media import Media
from app.media.meta import MetaInfo
from app.media.meta.special import download_block_reason
from app.mediaserver import MediaServer
from app.message import Message
from app.sites import Sites
from app.subtitle import Subtitle
from app.conf import SystemConfig
from app.utils import Torrent, StringUtils, SystemUtils, ExceptionUtils, PathUtils
from app.utils.commons import singleton
from app.utils.search_cancellation import SearchCancelled
from app.utils.types import MediaType, DownloaderType, SearchType, RmtMode
from app.utils.workload import TaskQueueFull
from config import Config, PT_TAG, RMT_MEDIAEXT, RMT_SUBEXT

lock = Lock()
client_lock = Lock()


class DownloadNotReady(ValueError):
    """A monitored download must remain queued without publishing or recording failure."""


@singleton
class Downloader:
    clients = {}
    _downloader_schema = []
    _default_client_type = None
    _pt_monitor_only = None
    _download_order = None
    _pt_rmt_mode = None
    _downloaddir = []
    _download_setting = {}

    message = None
    mediaserver = None
    filetransfer = None
    media = None
    sites = None
    dbhelper = None
    systemconfig = None

    def __init__(self):
        self._downloader_schema = SubmoduleHelper.import_submodules(
            'app.downloader.client',
            filter_func=lambda _, obj: hasattr(obj, 'schema')
        )
        log.debug(f"【Downloader】: 已经加载的下载器：{self._downloader_schema}")
        self.init_config()

    def init_config(self):
        self.dbhelper = DbHelper()
        self.message = Message()
        self.mediaserver = MediaServer()
        self.filetransfer = FileTransfer()
        self.media = Media()
        self.sites = Sites()
        self.systemconfig = SystemConfig()
        # 下载器配置
        pt = Config().get_config('pt')
        if pt:
            self._default_client_type = ModuleConf.DOWNLOADER_DICT.get(pt.get('pt_client')) or DownloaderType.QB
            self._pt_monitor_only = pt.get("pt_monitor_only")
            self._download_order = pt.get("download_order")
            self._pt_rmt_mode = ModuleConf.RMT_MODES.get(pt.get("rmt_mode", "copy"), RmtMode.COPY)
        # 下载目录配置
        self._downloaddir = Config().get_config('downloaddir') or []
        # 下载设置
        self._download_setting = {
            "-1": {
                "id": -1,
                "name": "预设",
                "category": '',
                "tags": PT_TAG,
                "content_layout": 0,
                "is_paused": 0,
                "upload_limit": 0,
                "download_limit": 0,
                "ratio_limit": 0,
                "seeding_time_limit": 0,
                "downloader": ""}
        }
        download_settings = self.dbhelper.get_download_setting()
        for download_setting in download_settings:
            self._download_setting[str(download_setting.ID)] = {
                "id": download_setting.ID,
                "name": download_setting.NAME,
                "category": download_setting.CATEGORY,
                "tags": download_setting.TAGS,
                "content_layout": download_setting.CONTENT_LAYOUT,
                "is_paused": download_setting.IS_PAUSED,
                "upload_limit": download_setting.UPLOAD_LIMIT,
                "download_limit": download_setting.DOWNLOAD_LIMIT,
                "ratio_limit": download_setting.RATIO_LIMIT / 100,
                "seeding_time_limit": download_setting.SEEDING_TIME_LIMIT,
                "downloader": download_setting.DOWNLOADER}
        # 连接测试使用临时客户端；保存配置后，实际下载也必须重建客户端，
        # 不能继续复用旧地址、旧凭据或启动时登录失败的实例。
        with client_lock:
            self.clients = {}

    def __build_class(self, ctype, conf=None):
        for downloader_schema in self._downloader_schema:
            try:
                if downloader_schema.match(ctype):
                    return downloader_schema(conf)
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
        return None

    @property
    def default_client(self):
        return self.__get_client(self._default_client_type)

    def __get_client(self, ctype: DownloaderType, conf: dict = None):
        if not ctype:
            return None
        with client_lock:
            if not self.clients.get(ctype.value):
                self.clients[ctype.value] = self.__build_class(ctype.value, conf)
            return self.clients.get(ctype.value)

    @staticmethod
    def _build_download_context(media_info):
        """选集和下载完成后的整理使用相同的作品及发布范围约束。"""
        info = getattr(media_info, "tmdb_info", None)
        if not info or not info.get("id"):
            return None
        tmdb_type = info.get("media_type")
        if tmdb_type not in [MediaType.MOVIE, MediaType.TV]:
            return None
        payload = {
            "tmdb_info": info,
            # 当前创建的任务保存的是经 TMDB 映射后的正式编号。旧记录不猜测语义。
            "numbering": "tmdb",
            "source_title": media_info.org_string,
            "seasons": media_info.get_season_list(),
            "episodes": media_info.get_episode_list()
        }
        # A season pack may include verified specials outside its main TMDB season.
        # Persist its release scope separately; never relax a single-episode task.
        if tmdb_type == MediaType.TV and payload["seasons"] and not payload["episodes"]:
            release = MetaInfo(media_info.org_string, mtype=MediaType.TV, use_llm=False)
            if release.begin_season is not None and not release.get_episode_list():
                payload["scope"] = "season_pack"
                payload["release_seasons"] = release.get_season_list()
        # Persist a verified target as a constraint, never as a per-file override.
        special = (getattr(media_info, "note", None) or {}).get("special_episode")
        if special and special.get("status") == "confirmed":
            payload["special_target"] = {"media_type": tmdb_type.name, "tmdb_id": info["id"],
                                         "season": media_info.begin_season,
                                         "episode": media_info.begin_episode}
        return payload

    def _create_download_context(self, media_info, dl_type):
        payload = self._build_download_context(media_info)
        if not payload:
            return None
        # TMDB AsObj is mapping-like, but nested objects are not JSON serializable.
        def plain(value):
            if hasattr(value, "items"):
                return {key: plain(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [plain(item) for item in value]
            return value

        payload = plain(payload)
        payload["tmdb_info"]["media_type"] = payload["tmdb_info"]["media_type"].name
        context_id = uuid.uuid4().hex
        if not self.dbhelper.save_download_context(context_id, dl_type.value, payload):
            raise RuntimeError("保存下载识别信息失败，未添加下载任务")
        return "NASTOOL_CTX_" + context_id

    def _get_download_context(self, task, dl_type):
        tags = task.get("tags") or []
        if isinstance(tags, str):
            tags = [tag.strip() for tag in tags.split(",")]
        context_tags = [tag for tag in tags if tag.startswith("NASTOOL_CTX_")]
        if not context_tags:
            # Tasks created before DOWNLOAD_CONTEXT used only the generic NASTOOL
            # tag.  Recover them through the exact downloader id/RSS enclosure link
            # when the legacy records are unambiguous.
            context = self.dbhelper.get_legacy_download_context(task.get("id"))
            if not context:
                return None
            tmdb_info = self.media.get_tmdb_info(
                mtype=context["tmdb_info"]["media_type"],
                tmdbid=context["tmdb_info"]["id"])
            if not tmdb_info:
                # The exact RSS/hash association is already authoritative.  Keep
                # enough metadata to organize the file when TMDB is temporarily
                # unreachable; a later refresh can replace this partial record.
                tmdb_info = dict(context["tmdb_info"])
                if context["tmdb_info"]["media_type"] == MediaType.MOVIE:
                    tmdb_info.update({
                        "title": context.get("title"),
                        "release_date": context.get("year")
                    })
                else:
                    tmdb_info.update({
                        "name": context.get("title"),
                        "first_air_date": context.get("year"),
                        "genre_ids": [16] if context.get("legacy_type") in
                        (MediaType.ANIME.value, "ANI", "anime") else []
                    })
                log.warn("【Downloader】旧下载任务无法查询 TMDB 详情，使用已验证的 RSS 元数据")
            context["tmdb_info"] = tmdb_info
            context["task_key"] = "%s:%s" % (dl_type.value, task.get("id"))
            return context
        if len(context_tags) != 1:
            raise ValueError("下载任务有多个作品身份标记，需手动核对")
        payload = self.dbhelper.get_download_context(context_tags[0][12:], dl_type.value)
        if not payload:
            raise ValueError("下载任务的作品身份记录缺失，需手动核对")
        payload["task_key"] = "%s:%s" % (dl_type.value, task.get("id"))
        payload["tmdb_info"]["media_type"] = MediaType[payload["tmdb_info"]["media_type"]]
        return payload

    def _monitored_downloaders(self):
        """Check the default and explicit download routes, not saved credentials."""
        config = Config()
        default = (config.get_config('pt') or {}).get('pt_client')
        selected = {ModuleConf.DOWNLOADER_DICT.get(default, DownloaderType.QB)}
        for setting in self._download_setting.values():
            override = self.__get_client_type(setting.get('downloader'))
            if override:
                selected.add(override)
        # Legacy installations without a default may use either configured client.
        for kind, section, host in ((DownloaderType.QB, 'qbittorrent', 'qbhost'),
                                    (DownloaderType.TR, 'transmission', 'trhost')):
            if default and kind not in selected:
                continue
            if (config.get_config(section) or {}).get(host):
                yield kind

    def check_monitored_files_complete(self, file_list, *, resolve_contexts=False):
        """Defer unfinished transfers and optionally collect exact tagged file bindings."""
        wanted = {os.path.realpath(path): path for path in file_list}
        contexts = {}
        wanted_dirs = None
        for kind in self._monitored_downloaders():
            client = self.__get_client(kind)
            if not client:
                raise DownloadNotReady(f'{kind.value} 无法确认下载完成状态，稍后重试目录同步')
            torrents, error = client.get_torrents()
            if error:
                raise DownloadNotReady(f'{kind.value} 无法查询下载完成状态，稍后重试目录同步')
            for torrent in torrents:
                if kind == DownloaderType.QB:
                    complete = torrent.get('progress', 0) >= 1 and torrent.get('state') not in {
                        'checkingUP', 'checkingDL', 'checkingResumeData', 'moving', 'error', 'missingFiles'}
                else:
                    # The adapter's progress property rounds to two decimals;
                    # 100.00% can still have bytes left to write.
                    complete = torrent.left_until_done == 0 and not torrent.error and torrent.status not in {
                        'checking', 'check pending'}
                tags = torrent.get("tags") if kind == DownloaderType.QB else getattr(torrent, "labels", [])
                if isinstance(tags, str):
                    tags = [tag.strip() for tag in tags.split(",")]
                if complete and not (resolve_contexts and any(
                        tag.startswith("NASTOOL_CTX_") for tag in tags or [])):
                    continue
                save_path = torrent.get('save_path') if kind == DownloaderType.QB else torrent.download_dir
                if not save_path:
                    raise DownloadNotReady('下载任务保存目录未知，稍后重试目录同步')
                root = os.path.realpath(client.get_replace_path(save_path))
                # Only fetch manifests that can overlap this batch (including
                # selected Blu-ray directories). Unrelated local files stay usable.
                # Different Windows drives are disjoint, not a failed download check.
                if not any(PathUtils.is_path_in_path(root, path) or PathUtils.is_path_in_path(path, root)
                           for path in wanted):
                    continue
                tid = torrent.get('hash') if kind == DownloaderType.QB else torrent.id
                files = client.get_files(tid)
                if not files:
                    raise DownloadNotReady('无法读取下载文件清单，稍后重试目录同步')
                # Only directory targets can contain a member. Classify once
                # per batch, after finding an overlapping unfinished torrent.
                if wanted_dirs is None:
                    wanted_dirs = [path for path in wanted if os.path.isdir(path)]
                context = None
                for item in files:
                    name = item.get('name') if kind == DownloaderType.QB else item.name
                    if not name:
                        continue
                    member = os.path.realpath(os.path.join(root, name))
                    if not complete:
                        if member in wanted or any(PathUtils.is_path_in_path(path, member) for path in wanted_dirs):
                            raise DownloadNotReady('下载任务尚未完成，稍后重试目录同步')
                        continue
                    if member not in wanted or not PathUtils.is_path_in_path(root, member):
                        continue
                    if context is None:
                        context = self._get_download_context({"id": tid, "tags": tags}, kind)
                        if not context:
                            raise ValueError("已标记的下载任务缺少作品身份")
                        context["allow_episode_fallback"] = len(files) == 1
                    if wanted[member] in contexts:
                        raise ValueError("同一文件属于多个已绑定任务，请核对")
                    contexts[wanted[member]] = context
        return contexts

    def download(self,
                 media_info,
                 is_paused=None,
                 tag=None,
                 download_dir=None,
                 download_setting=None,
                 torrent_file=None, task_tag=None, before_submit=None):
        """
        添加下载任务，根据当前使用的下载器分别调用不同的客户端处理
        :param media_info: 需下载的媒体信息，含URL地址
        :param is_paused: 是否暂停下载
        :param tag: 种子标签
        :param download_dir: 指定下载目录
        :param download_setting: 下载设置id
        :param task_tag: 交互搜索提交的持久化关联标签
        :param torrent_file: 种子文件路径
        :param before_submit: 可选的提交前校验；种子及目录查询结束后、调用下载器前执行
        :return: 种子或状态，错误信息
        """
        # Direct/manual downloads must obey the same evidence gate as batch RSS.
        blocked = download_block_reason(media_info)
        if blocked:
            return None, blocked
        # 标题
        title = media_info.org_string
        # 详情页面
        page_url = media_info.page_url
        # 默认值
        _xpath, _hash, site_info, dl_files_folder, dl_files, retmsg = None, False, {}, "", [], ""
        # 有种子文件时解析种子信息
        if torrent_file:
            url = os.path.basename(torrent_file)
            content, dl_files_folder, dl_files, retmsg = Torrent().read_torrent_content(torrent_file)
        # 没有种子文件解析链接
        else:
            url = media_info.enclosure
            if not url:
                return None, "下载链接为空"
            # 获取种子内容，磁力链不解析
            if url.startswith("magnet:"):
                content = url
            else:
                # [XPATH]为需从详情页面解析磁力链
                if url.startswith("["):
                    _xpath = url[1:-1]
                    url = page_url
                # #XPATH#为需从详情页面解析磁力Hash
                elif url.startswith("#"):
                    _xpath = url[1:-1]
                    _hash = True
                    url = page_url
                # 从详情页面XPATH解析下载链接
                if _xpath:
                    content = self.sites.parse_site_download_url(page_url=url,
                                                                 xpath=_xpath)
                    if not content:
                        return None, "无法从详情页面：%s 解析出下载链接" % url
                    # 解析出磁力链，补充Trackers
                    if content.startswith("magnet:"):
                        content = Torrent.add_trackers_to_magnet(url=content, title=title)
                    # 解析出来的是HASH值，转换为磁力链
                    elif _hash:
                        content = Torrent.convert_hash_to_magnet(hash_text=content, title=title)
                        if not content:
                            return None, "%s 转换磁力链失败" % content
                # 从HTTP链接下载种子
                else:
                    # 获取Cookie和ua等
                    site_info = self.sites.get_site_attr(url)
                    # 下载种子文件，并读取信息
                    _, content, dl_files_folder, dl_files, retmsg = Torrent().get_torrent_info(
                        url=url,
                        cookie=site_info.get("cookie"),
                        ua=site_info.get("ua"),
                        referer=page_url if site_info.get("referer") else None,
                        proxy=site_info.get("proxy")
                    )
        # 解析完成
        if retmsg:
            log.warn("【Downloader】%s" % retmsg)
        if not content:
            return None, retmsg

        # 下载设置
        if not download_setting and media_info.site:
            download_setting = self.sites.get_site_download_setting(media_info.site)
        if download_setting:
            download_attr = self.get_download_setting(download_setting) \
                            or self.get_download_setting(self.get_default_download_setting())
        else:
            download_attr = self.get_download_setting(self.get_default_download_setting())
        # 下载器类型
        dl_type = self.__get_client_type(download_attr.get("downloader")) or self._default_client_type
        # 下载器客户端
        downloader = self.__get_client(dl_type)
        if not downloader:
            return None, "未找到可用的下载器，请检查下载设置中的下载器配置"

        # 开始添加下载
        try:
            # 分类
            category = download_attr.get("category")
            # 合并TAG
            tags = download_attr.get("tags")
            if tags:
                tags = tags.split(";")
                if tag:
                    tags.append(tag)
            else:
                if tag:
                    tags = [tag]
            if task_tag:
                tags = list(tags or []) + [task_tag]
            # 通过持久化任务标签传递作品身份；标签由下载器保存，重启后仍可恢复。
            if dl_type in [DownloaderType.QB, DownloaderType.TR]:
                context_tag = self._create_download_context(media_info, dl_type)
                if context_tag:
                    tags = list(tags or []) + [context_tag]
            # 布局
            content_layout = download_attr.get("content_layout")
            if content_layout == 1:
                content_layout = "Original"
            elif content_layout == 2:
                content_layout = "Subfolder"
            elif content_layout == 3:
                content_layout = "NoSubfolder"
            else:
                content_layout = ""
            # 暂停
            if is_paused is None:
                is_paused = StringUtils.to_bool(download_attr.get("is_paused"))
            else:
                is_paused = True if is_paused else False
            # 上传限速
            upload_limit = download_attr.get("upload_limit")
            # 下载限速
            download_limit = download_attr.get("download_limit")
            # 分享率
            ratio_limit = download_attr.get("ratio_limit")
            # 做种时间
            seeding_time_limit = download_attr.get("seeding_time_limit")
            # 下载目录
            if not download_dir:
                download_info = self.__get_download_dir_info(media_info)
                download_dir = download_info.get('path')
                download_label = download_info.get('label')
                if not category:
                    category = download_label
            # Torrent fetching and directory lookup can outlive an interactive
            # stop. Recheck at the last boundary before sending to the client.
            if before_submit:
                before_submit()
            # 添加下载
            print_url = content if isinstance(content, str) else url
            if is_paused:
                log.info("【Downloader】正在提交下载任务（添加后暂停）：%s，目录：%s，Url：%s" % (title, download_dir, print_url))
            else:
                log.info("【Downloader】正在提交下载任务：%s，目录：%s，Url：%s" % (title, download_dir, print_url))
            if dl_type == DownloaderType.TR:
                ret = downloader.add_torrent(content,
                                             is_paused=is_paused,
                                             download_dir=download_dir,
                                             cookie=site_info.get("cookie"))
                if ret:
                    downloader.change_torrent(tid=ret.id,
                                              tag=tags,
                                              upload_limit=upload_limit,
                                              download_limit=download_limit,
                                              ratio_limit=ratio_limit,
                                              seeding_time_limit=seeding_time_limit)
            elif dl_type == DownloaderType.QB:
                ret = downloader.add_torrent(content,
                                             is_paused=is_paused,
                                             download_dir=download_dir,
                                             tag=tags,
                                             category=category,
                                             content_layout=content_layout,
                                             upload_limit=upload_limit,
                                             download_limit=download_limit,
                                             ratio_limit=ratio_limit,
                                             seeding_time_limit=seeding_time_limit,
                                             cookie=site_info.get("cookie"),
                                             raise_on_error=True)
            else:
                ret = downloader.add_torrent(content,
                                             is_paused=is_paused,
                                             tag=tags,
                                             download_dir=download_dir,
                                             category=category)
            # 添加下载成功
            if ret:
                # 登记下载历史
                self.dbhelper.insert_download_history(media_info)
                # 下载站点字幕文件
                if page_url \
                        and download_dir \
                        and dl_files \
                        and site_info \
                        and site_info.get("subtitle"):
                    # 下载访问目录
                    visit_dir = self.get_download_visit_dir(download_dir)
                    if visit_dir:
                        if dl_files_folder:
                            subtitle_dir = os.path.join(visit_dir, dl_files_folder)
                        else:
                            subtitle_dir = visit_dir
                        try:
                            ThreadHelper().start_thread(
                                Subtitle().download_subtitle_from_site,
                                (media_info, site_info.get("cookie"), site_info.get("ua"), subtitle_dir)
                            )
                        except TaskQueueFull:
                            # The torrent and download history already succeeded;
                            # subtitle queue pressure must not report a false failure.
                            log.warn("【Downloader】字幕下载队列繁忙，下载任务已添加，可稍后补下载字幕")
                return ret, ""
            else:
                return ret, "下载器未确认添加成功，请检查下载器连接和日志，并核对任务列表"
        except SearchCancelled:
            # The caller needs to distinguish a safe cancellation from an
            # uncertain downloader response; never translate it to a failure.
            raise
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error("【Downloader】添加下载任务出错：%s" % str(e))
            return None, str(e)

    def transfer(self):
        """
        转移下载完成的文件，进行文件识别重命名到媒体库目录
        """
        if self.default_client:
            try:
                lock.acquire()
                if self._pt_monitor_only:
                    tag = [PT_TAG]
                else:
                    tag = None
                trans_tasks = self.default_client.get_transfer_task(tag=tag)
                if trans_tasks:
                    log.info("【Downloader】开始转移下载文件...")
                else:
                    return
                for task in trans_tasks:
                    try:
                        context = self._get_download_context(task, self._default_client_type)
                        done_flag, done_msg = self.filetransfer.transfer_media(
                            in_from=self._default_client_type,
                            in_path=task.get("path"), rmt_mode=self._pt_rmt_mode,
                            download_context=context)
                    except Exception as err:
                        ExceptionUtils.exception_traceback(err)
                        done_flag, done_msg = False, str(err)
                    if not done_flag:
                        log.warn("【Downloader】%s 整理失败：%s" % (task.get("path"), done_msg))
                        continue
                    if self._pt_rmt_mode in [RmtMode.MOVE, RmtMode.RCLONE, RmtMode.MINIO]:
                        log.warn("【Downloader】移动模式下删除种子文件：%s" % task.get("id"))
                        self.default_client.delete_torrents(delete_file=True, ids=task.get("id"))
                    else:
                        self.default_client.set_torrents_status(ids=task.get("id"), tags=task.get("tags"))
                log.info("【Downloader】下载文件转移结束")
            finally:
                lock.release()

    def get_remove_torrents(self, downloader=None, config=None):
        """
        查询符合删种策略的种子信息
        :return: 符合删种策略的种子信息列表
        """
        if not downloader or not config:
            return []
        _client = self.__get_client(downloader)
        if self._pt_monitor_only:
            config["filter_tags"] = config["tags"] + [PT_TAG]
        else:
            config["filter_tags"] = config["tags"]
        torrents = _client.get_remove_torrents(config=config)
        torrents.sort(key=lambda x: x.get("name"))
        return torrents

    def get_downloading_torrents(self):
        """
        查询正在下载中的种子信息
        :return: 客户端类型，下载中的种子信息列表
        """
        if not self.default_client:
            return self._default_client_type, []
        if self._pt_monitor_only:
            tag = [PT_TAG]
        else:
            tag = None
        try:
            return self._default_client_type, self.default_client.get_downloading_torrents(tag=tag)
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            return self._default_client_type, []

    def get_downloading_progress(self):
        """
        查询正在下载中的进度信息
        """
        if not self.default_client:
            return []
        if self._pt_monitor_only:
            tag = [PT_TAG]
        else:
            tag = None
        return self.default_client.get_downloading_progress(tag=tag)

    def get_search_task_status(self, tag, setting=None, site=None, *, coverage_media=None):
        """Resolve a search submission by its durable downloader tag, not title."""
        setting = setting or (self.sites.get_site_download_setting(site) if site else None)
        attributes = self.get_download_setting(setting or self.get_default_download_setting()) or {}
        kind = self.__get_client_type(attributes.get('downloader')) or self._default_client_type
        if kind not in (DownloaderType.QB, DownloaderType.TR):
            return {'message': '此下载器暂不支持按搜索标签查询，请在下载器核对'}
        client = self.__get_client(kind)
        if not client:
            return {'lookup_failed': True}
        tasks, failed = client.get_torrents(tag=tag)
        if failed:
            return {'lookup_failed': True}
        if not tasks:
            return {}
        task = tasks[0]
        if kind == DownloaderType.QB:
            task_id, progress = task.hash, float(task.progress)
        else:
            task_id, progress = str(task.id), float(task.percentDone)
        tags = str(task.tags or '').split(',') if kind == DownloaderType.QB else (task.labels or [])
        if '已整理' in [value.strip() for value in tags]:
            state, message = 'organized', '下载与整理完成'
        elif progress >= 1:
            state, message = 'complete', '下载完成，整理状态以整理通知为准'
        else:
            state, message = 'downloading', f'下载中 {progress * 100:.1f}%'
        result = {'task_id': task_id, 'state': state, 'message': message, 'progress': progress}
        if coverage_media is not None and len(tasks) == 1:
            result['selected_episodes'] = self._selected_task_episodes(client, kind, task_id, coverage_media)
        return result

    def _selected_task_episodes(self, client, kind, task_id, media):
        files = client.get_files(task_id)
        if not files:
            return None
        if kind == DownloaderType.QB:
            if any(item.get('priority') is None for item in files):
                return None
            names = [item['name'] for item in files if item['priority'] > 0]
        else:
            names = [item.name for item in files if item.selected]
        videos = [name for name in names if os.path.splitext(name)[1].lower() in RMT_MEDIAEXT]
        if names and not videos:
            return None
        recognized = self._get_torrent_file_episodes(videos, media)
        # An unrecognized selected video can still cover part of the request.
        # Report unknown rather than treating the readable subset as the whole task.
        if len(recognized) != len(set(videos)):
            return None
        return sorted({number for values in recognized.values() for number in values})

    def get_torrents(self, torrent_ids):
        """
        根据ID或状态查询下载器中的种子信息
        :param torrent_ids: 种子ID列表
        :return: 客户端类型，种子信息列表, 是否发生异常
        """
        if not self.default_client:
            return None, [], True
        torrent_list, _ = self.default_client.get_torrents(ids=torrent_ids)
        return self._default_client_type, torrent_list

    def start_torrents(self, downloader=None, ids=None):
        """
        下载控制：开始
        :param downloader: 下载器类型
        :param ids: 种子ID列表
        :return: 处理状态
        """
        if not ids:
            return False
        if not downloader:
            if not self.default_client:
                return False
            return self.default_client.start_torrents(ids)
        else:
            _client = self.__get_client(downloader)
            return _client.start_torrents(ids)

    def stop_torrents(self, downloader=None, ids=None):
        """
        下载控制：停止
        :param downloader: 下载器类型
        :param ids: 种子ID列表
        :return: 处理状态
        """
        if not ids:
            return False
        if not downloader:
            if not self.default_client:
                return False
            return self.default_client.stop_torrents(ids)
        else:
            _client = self.__get_client(downloader)
            return _client.stop_torrents(ids)

    def delete_torrents(self, downloader=None, ids=None, delete_file=False):
        """
        删除种子
        :param downloader: 下载器类型
        :param ids: 种子ID列表
        :param delete_file: 是否删除文件
        :return: 处理状态
        """
        if not ids:
            return False
        if not downloader:
            if not self.default_client:
                return False
            return self.default_client.delete_torrents(delete_file=delete_file, ids=ids)
        else:
            _client = self.__get_client(downloader)
            return _client.delete_torrents(delete_file=delete_file, ids=ids)

    def batch_download(self,
                       in_from: SearchType,
                       media_list: list,
                       need_tvs: dict = None,
                       user_name=None, task_tag=None, before_submit=None):
        """
        根据命中的种子媒体信息，添加下载，由RSS或Searcher调用
        :param in_from: 来源
        :param media_list: 命中并已经识别好的媒体信息列表，包括名称、年份、季、集等信息
        :param need_tvs: 缺失的剧集清单，对于剧集只有在该清单中的季和集才会下载，对于电影无需输入该参数
        :param user_name: 用户名称
        :param task_tag: 可选的交互任务关联标签，不改变原有下载规则
        :param before_submit: 传给实际下载提交的取消/准入校验
        :return: 已经添加了下载的媒体信息表表、剩余未下载到的媒体信息
        """

        # 已下载的项目
        return_items = []
        # 返回按季、集数倒序排序的列表
        download_list = self.get_download_list(media_list)

        def __download(download_item, torrent_file=None, tag=None, is_paused=None):
            """
            下载及发送通知
            """
            download_item.user_name = user_name
            state, msg = self.download(
                media_info=download_item,
                download_dir=download_item.save_path,
                download_setting=download_item.download_setting,
                torrent_file=torrent_file,
                tag=tag,
                task_tag=task_tag,
                is_paused=is_paused,
                **({'before_submit': before_submit} if before_submit else {}))
            if state and not is_paused:
                if download_item not in return_items:
                    return_items.append(download_item)
                self.message.send_download_message(in_from, download_item)
            elif not state:
                self.message.send_download_fail_message(download_item, msg)
            return state

        def __update_seasons(tmdbid, need, current):
            """
            更新need_tvs季数
            """
            need = list(set(need).difference(set(current)))
            for cur in current:
                for nt in need_tvs.get(tmdbid):
                    if cur == nt.get("season") or (cur == 1 and nt.get("season") is None):
                        need_tvs[tmdbid].remove(nt)
            if not need_tvs.get(tmdbid):
                need_tvs.pop(tmdbid)
            return need

        def __update_episodes(tmdbid, seq, need, current):
            """
            更新need_tvs集数
            """
            need = list(set(need).difference(set(current)))
            if need:
                need_tvs[tmdbid][seq]["episodes"] = need
            else:
                need_tvs[tmdbid].pop(seq)
                if not need_tvs.get(tmdbid):
                    need_tvs.pop(tmdbid)
            return need

        def __get_season_episodes(tmdbid, season):
            """
            获取需要的季的集数
            """
            if not need_tvs.get(tmdbid):
                return 0
            for nt in need_tvs.get(tmdbid):
                if season == nt.get("season"):
                    return nt.get("total_episodes")
            return 0

        # 下载掉所有的电影
        for item in download_list:
            if item.type == MediaType.MOVIE:
                __download(item)

        # 电视剧整季匹配
        if need_tvs:
            # 先把整季缺失的拿出来，看是否刚好有所有季都满足的种子
            need_seasons = {}
            for need_tmdbid, need_tv in need_tvs.items():
                for tv in need_tv:
                    if not tv:
                        continue
                    if not tv.get("episodes"):
                        if not need_seasons.get(need_tmdbid):
                            need_seasons[need_tmdbid] = []
                        # 第 0 季同样是正式编号，只有缺少季号才沿用首季默认值。
                        need_seasons[need_tmdbid].append(1 if tv.get("season") is None else tv["season"])
            # 查找整季包含的种子，只处理整季没集的种子或者是集数超过季的种子
            for need_tmdbid, need_season in need_seasons.items():
                for item in download_list:
                    if item.type == MediaType.MOVIE:
                        continue
                    item_season = item.get_season_list()
                    if item.get_episode_list():
                        continue
                    if need_tmdbid == item.tmdb_id:
                        if set(item_season).issubset(set(need_season)):
                            if len(item_season) == 1:
                                # 只有一季的可能是命名错误，需要打开种子鉴别，只有实际集数大于等于总集数才下载
                                torrent_episodes, torrent_path = self.get_torrent_episodes(
                                    url=item.enclosure,
                                    media_info=item,
                                    page_url=item.page_url)
                                if (not torrent_episodes and not torrent_path) \
                                        or len(torrent_episodes) >= __get_season_episodes(need_tmdbid, item_season[0]):
                                    download_state = __download(download_item=item, torrent_file=torrent_path)
                                else:
                                    log.info(
                                        f"【Downloader】种子 {item.org_string} 未含集数信息，解析文件数为 {len(torrent_episodes)}")
                                    continue
                            else:
                                download_state = __download(item)
                            if download_state:
                                # 更新仍需季集
                                need_season = __update_seasons(tmdbid=need_tmdbid,
                                                               need=need_season,
                                                               current=item_season)
        # 电视剧季内的集匹配
        if need_tvs:
            need_tv_list = list(need_tvs)
            for need_tmdbid in need_tv_list:
                need_tv = need_tvs.get(need_tmdbid)
                if not need_tv:
                    continue
                index = 0
                for tv in need_tv:
                    need_season = 1 if tv.get("season") is None else tv["season"]
                    need_episodes = tv.get("episodes")
                    total_episodes = tv.get("total_episodes")
                    # 缺失整季的转化为缺失集进行比较
                    if not need_episodes:
                        need_episodes = list(range(1, total_episodes + 1))
                    for item in download_list:
                        if item.type == MediaType.MOVIE:
                            continue
                        if item.tmdb_id == need_tmdbid:
                            if item in return_items:
                                continue
                            item_season = item.get_season_list()
                            if len(item_season) != 1 or item_season[0] != need_season:
                                continue
                            item_episodes = item.get_episode_list()
                            if not item_episodes:
                                continue
                            # 只处理单季含集的种子，从集最多的开始下
                            if set(item_episodes).issubset(set(need_episodes)):
                                if __download(item):
                                    # 更新仍需集数
                                    need_episodes = __update_episodes(tmdbid=need_tmdbid,
                                                                      need=need_episodes,
                                                                      seq=index,
                                                                      current=item_episodes)
                    index += 1

        # 仍然缺失的剧集，从整季中选择需要的集数文件下载，仅支持QB和TR
        if need_tvs:
            need_tv_list = list(need_tvs)
            for need_tmdbid in need_tv_list:
                need_tv = need_tvs.get(need_tmdbid)
                if not need_tv:
                    continue
                index = 0
                for tv in need_tv:
                    need_season = 1 if tv.get("season") is None else tv["season"]
                    need_episodes = tv.get("episodes")
                    if not need_episodes:
                        continue
                    for item in download_list:
                        if item.type == MediaType.MOVIE:
                            continue
                        if item in return_items:
                            continue
                        if not need_episodes:
                            break
                        # 选中一个单季整季的或单季包括需要的所有集的
                        if item.tmdb_id == need_tmdbid \
                                and (not item.get_episode_list()
                                     or set(item.get_episode_list()).issuperset(set(need_episodes))) \
                                and len(item.get_season_list()) == 1 \
                                and item.get_season_list()[0] == need_season:
                            # 检查种子看是否有需要的集
                            torrent_episodes, torrent_path = self.get_torrent_episodes(
                                url=item.enclosure,
                                media_info=item,
                                page_url=item.page_url)
                            selected_episodes = set(torrent_episodes).intersection(set(need_episodes))
                            if not selected_episodes:
                                log.info("【Downloader】%s 没有需要的集，跳过..." % item.org_string)
                                continue
                            # 添加下载并暂停
                            torrent_tag = "NT" + StringUtils.generate_random_str(5)
                            ret = __download(download_item=item,
                                             torrent_file=torrent_path,
                                             tag=torrent_tag,
                                             is_paused=True)
                            if not ret:
                                continue
                            # 获取下载器
                            downloader = self._default_client_type
                            if item.download_setting:
                                download_attr = self.get_download_setting(item.download_setting)
                                if download_attr.get("downloader"):
                                    downloader = self.__get_client_type(download_attr.get("downloader"))
                            _client = self.__get_client(downloader)
                            # 获取刚添加的任务ID
                            if downloader == DownloaderType.TR:
                                torrent_id = ret.id
                            elif downloader == DownloaderType.QB:
                                torrent_id = _client.get_torrent_id_by_tag(tag=torrent_tag, status=["paused"])
                            else:
                                continue
                            if not torrent_id:
                                log.error("【Downloader】获取下载器添加的任务信息出错：%s，tag=%s" % (
                                    item.org_string, torrent_tag))
                                continue
                            # 设置任务只下载想要的文件
                            log.info("【Downloader】从 %s 中选取集：%s" % (item.org_string, selected_episodes))
                            selected_episodes = self.set_files_status(
                                torrent_id, selected_episodes, downloader, media_info=item)
                            if not selected_episodes:
                                self.message.send_download_fail_message(item, "未能核验需要下载的文件，任务保持暂停，请核对季集")
                                continue
                            # 文件清单与预览使用同一识别逻辑；实际选集成功后才消除缺集。
                            need_episodes = __update_episodes(tmdbid=need_tmdbid,
                                                              need=need_episodes,
                                                              seq=index,
                                                              current=selected_episodes)
                            # 重新开始任务
                            log.info("【Downloader】%s 开始下载 " % item.org_string)
                            _client.start_torrents(torrent_id)
                            # 记录下载项
                            return_items.append(item)
                            self.message.send_download_message(in_from, item)
                index += 1

        # 返回下载的资源，剩下没下完的
        return return_items, need_tvs

    def check_exists_medias(self, meta_info, no_exists=None, total_ep=None):
        """
        检查媒体库，查询是否存在，对于剧集同时返回不存在的季集信息
        :param meta_info: 已识别的媒体信息，包括标题、年份、季、集信息
        :param no_exists: 在调用该方法前已经存储的不存在的季集信息，有传入时该函数检索的内容将会叠加后输出
        :param total_ep: 各季的总集数
        :return: 当前媒体是否缺失，各标题总的季集和缺失的季集，需要发送的消息
        """
        if no_exists is None:
            no_exists = {}
        # An unknown special is not a missing season; leave coverage untouched.
        blocked = download_block_reason(meta_info)
        if blocked:
            return None, no_exists, [blocked]
        if not total_ep:
            total_ep = {}
        # 查找的季
        if meta_info.begin_season is None:
            search_season = None
        else:
            search_season = meta_info.get_season_list()
        # 查找的集
        search_episode = meta_info.get_episode_list()
        if search_episode and not search_season:
            search_season = [1]

        # 返回的消息列表
        message_list = []
        if meta_info.type != MediaType.MOVIE:
            # 是否存在的标志
            return_flag = False
            # 检索电视剧的信息
            tv_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=meta_info.tmdb_id)
            if tv_info:
                # 传入检查季
                total_seasons = []
                if search_season:
                    for season in search_season:
                        known_seasons = {entry.get("season_number") for entry in tv_info.get("seasons", [])}
                        if known_seasons and season not in known_seasons:
                            return None, no_exists, ["TMDB作品不存在请求的季，需核对识别结果"]
                        if search_episode and len(search_season) != 1:
                            return None, no_exists, ["多季资源的集数归属不明确，需核对"]
                        if total_ep.get(season):
                            episode_num = total_ep.get(season)
                        else:
                            episode_num = self.media.get_tmdb_season_episodes_num(tv_info=tv_info, season=season)
                        if not episode_num:
                            log.info("【Downloader】%s 第%s季 不存在" % (meta_info.get_title_string(), season))
                            message_list.append("%s 第%s季 不存在" % (meta_info.get_title_string(), season))
                            return None, no_exists, message_list
                        detail = self.media.get_tmdb_tv_season_detail(meta_info.tmdb_id, season)
                        episode_numbers = sorted({e["episode_number"] for e in (detail or {}).get("episodes", [])
                                                  if isinstance(e.get("episode_number"), int)})
                        if not episode_numbers:
                            return None, no_exists, ["TMDB季集详情暂不可用，保留待重试"]
                        if search_episode and not set(search_episode).issubset(episode_numbers):
                            message_list.append("请求集数超出TMDB季集范围，需核对季号或绝对集数")
                            log.warn("【Downloader】%s" % message_list[-1])
                            return None, no_exists, message_list
                        total_seasons.append({"season_number": season, "episode_count": len(episode_numbers),
                                              "episode_numbers": episode_numbers})
                        log.info(
                            "【Downloader】%s 第%s季 共有 %s 集" % (meta_info.get_title_string(), season, episode_num))
                else:
                    # 共有多少季，每季有多少季
                    total_seasons = self.media.get_tmdb_tv_seasons(tv_info=tv_info)
                    log.info(
                        "【Downloader】%s %s 共有 %s 季" % (
                            meta_info.type.value, meta_info.get_title_string(), len(total_seasons)))
                    message_list.append(
                        "%s %s 共有 %s 季" % (meta_info.type.value, meta_info.get_title_string(), len(total_seasons)))
                # 没有得到总季数时，返回None
                if not total_seasons:
                    return_flag = None
                else:
                    # 查询缺少多少集
                    for season in total_seasons:
                        season_number = season.get("season_number")
                        episode_count = season.get("episode_count")
                        if season_number is None or not episode_count:
                            continue
                        episode_numbers = season.get("episode_numbers")
                        if episode_numbers is None:
                            detail = self.media.get_tmdb_tv_season_detail(meta_info.tmdb_id, season_number)
                            episode_numbers = sorted({e["episode_number"] for e in (detail or {}).get("episodes", [])
                                                      if isinstance(e.get("episode_number"), int)})
                            if not episode_numbers:
                                return None, no_exists, ["TMDB季集详情暂不可用，保留待重试"]
                            episode_count = len(episode_numbers)
                        # 检查Emby
                        no_exists_episodes = self.mediaserver.get_no_exists_episodes(meta_info,
                                                                                     season_number,
                                                                                     episode_count,
                                                                                     episode_numbers=episode_numbers)
                        # 任一来源已有该集即可证明存在；空结果不等于无需检查其它盘。
                        local_missing = self.filetransfer.get_no_exists_medias(
                            meta_info, season_number, episode_count, episode_numbers=episode_numbers)
                        if no_exists_episodes is None:
                            no_exists_episodes = local_missing
                        else:
                            no_exists_episodes = sorted(set(no_exists_episodes).intersection(local_missing))
                        if no_exists_episodes:
                            # 排序
                            no_exists_episodes.sort()
                            # 缺失集初始化
                            if not no_exists.get(meta_info.tmdb_id):
                                no_exists[meta_info.tmdb_id] = []
                            # 缺失集提示文本
                            exists_tvs_str = "、".join(["%s" % tv for tv in no_exists_episodes])
                            # 存入总缺失集
                            if (len(no_exists_episodes) >= episode_count
                                    and episode_numbers == list(range(1, episode_count + 1))):
                                no_item = {"season": season_number, "episodes": [], "total_episodes": episode_count}
                                log.info(
                                    "【Downloader】%s 第%s季 缺失 %s 集" % (
                                        meta_info.get_title_string(), season_number, episode_count))
                                if search_season:
                                    message_list.append(
                                        "%s 第%s季 缺失 %s 集" % (meta_info.title, season_number, episode_count))
                                else:
                                    message_list.append("第%s季 缺失 %s 集" % (season_number, episode_count))
                            else:
                                no_item = {"season": season_number, "episodes": no_exists_episodes,
                                           "total_episodes": episode_count}
                                log.info(
                                    "【Downloader】%s 第%s季 缺失集：%s" % (
                                        meta_info.get_title_string(), season_number, exists_tvs_str))
                                if search_season:
                                    message_list.append(
                                        "%s 第%s季 缺失集：%s" % (meta_info.title, season_number, exists_tvs_str))
                                else:
                                    message_list.append("第%s季 缺失集：%s" % (season_number, exists_tvs_str))
                            if no_item not in no_exists.get(meta_info.tmdb_id):
                                no_exists[meta_info.tmdb_id].append(no_item)
                            # 输入检查集
                            if search_episode:
                                # 有集数，肯定只有一季
                                if not set(search_episode).intersection(set(no_exists_episodes)):
                                    # 搜索的跟不存在的没有交集，说明都存在了
                                    msg = f"媒体库中已存在剧集：\n" \
                                          f" • {meta_info.get_title_string()} {meta_info.get_season_episode_string()}"
                                    log.info(f"【Downloader】{msg}")
                                    message_list.append(msg)
                                    return_flag = True
                                    break
                        else:
                            log.info("【Downloader】%s 第%s季 共%s集 已全部存在" % (
                                meta_info.get_title_string(), season_number, episode_count))
                            if search_season:
                                message_list.append(
                                    "%s 第%s季 共%s集 已全部存在" % (meta_info.title, season_number, episode_count))
                            else:
                                message_list.append(
                                    "第%s季 共%s集 已全部存在" % (season_number, episode_count))
            else:
                log.info("【Downloader】%s 无法查询到媒体详细信息" % meta_info.get_title_string())
                message_list.append("%s 无法查询到媒体详细信息" % meta_info.get_title_string())
                return_flag = None
            # 全部存在
            if return_flag is False and not no_exists.get(meta_info.tmdb_id):
                return_flag = True
            # 返回
            return return_flag, no_exists, message_list
        # 检查电影
        else:
            exists_movies = self.mediaserver.get_movies(meta_info.title, meta_info.year)
            if not exists_movies:
                exists_movies = self.filetransfer.get_no_exists_medias(meta_info)
            if exists_movies:
                movies_str = "\n • ".join(["%s (%s)" % (m.get('title'), m.get('year')) for m in exists_movies])
                msg = f"媒体库中已存在电影：\n • {movies_str}"
                log.info(f"【Downloader】{msg}")
                message_list.append(msg)
                return True, {}, message_list
            return False, {}, message_list

    def set_files_status(self, tid, need_episodes, downloader, media_info):
        """
        设置文件下载状态，选中需要下载的季集对应的文件下载，其余不下载
        :param tid: 种子的hash或id
        :param need_episodes: 需要下载的文件的集信息
        :param downloader: 下载器
        :param media_info: 已确认的种子作品及季集，用于将文件发布编号映射为正式编号
        :return: 返回选中的集的列表
        """
        seasons = media_info.get_season_list()
        if len(seasons) != 1 or downloader not in (DownloaderType.TR, DownloaderType.QB):
            return []
        wanted = {(seasons[0], episode) for episode in need_episodes}
        client = self.__get_client(downloader)
        files = client.get_files(tid)
        if not files:
            return []
        names = [item.name if downloader == DownloaderType.TR else item.get("name") for item in files]
        episode_map = self._get_torrent_file_episodes(names, media_info, include_subtitles=True)
        # Only verified video contributes coverage. A matching subtitle (including
        # both VobSub members) follows the selected episodes but cannot fill a gap.
        selected = {name for name, episodes in episode_map.items()
                    if os.path.splitext(name)[1].lower() in RMT_MEDIAEXT and set(episodes).issubset(wanted)}
        covered = {number for name in selected for number in episode_map[name]}
        from app.media.meta.release_guard import enabled
        if not covered or (enabled() and covered != wanted):
            return []
        selected.update(name for name, episodes in episode_map.items() if set(episodes).issubset(covered))

        if downloader == DownloaderType.TR:
            selection = {index: {'priority': 'normal', 'selected': name in selected}
                         for index, name in enumerate(names)}
            if client.set_files(file_info={tid: selection}) is False:
                return []
        else:
            excluded = [item.get("index") for item in files if item.get("name") not in selected]
            if excluded and client.set_files(torrent_hash=tid, file_ids=excluded, priority=0) is False:
                return []
        return sorted(episode for _, episode in covered)

    def get_download_list(self, media_list):
        """
        对媒体信息进行排序、去重
        """
        if not media_list:
            return []
        # Filter before dedupe so an unresolved high-priority OVA cannot displace
        # a valid season pack or clear its outstanding episodes in batch_download.
        media_list = [item for item in media_list if not download_block_reason(item)]

        # 排序函数，标题、站点、资源类型、做种数量
        def get_sort_str(x):
            season_len = str(len(x.get_season_list())).rjust(2, '0')
            episode_len = str(len(x.get_episode_list())).rjust(4, '0')
            # 排序：标题、资源类型、站点、做种、季集
            if self._download_order == "seeder":
                return "%s%s%s%s%s" % (str(x.title).ljust(100, ' '),
                                       str(x.res_order).rjust(3, '0'),
                                       str(x.seeders).rjust(10, '0'),
                                       str(x.site_order).rjust(3, '0'),
                                       "%s%s" % (season_len, episode_len))
            else:
                return "%s%s%s%s%s" % (str(x.title).ljust(100, ' '),
                                       str(x.res_order).rjust(3, '0'),
                                       str(x.site_order).rjust(3, '0'),
                                       str(x.seeders).rjust(10, '0'),
                                       "%s%s" % (season_len, episode_len))

        # 匹配的资源中排序分组选最好的一个下载
        # 按站点顺序、资源匹配顺序、做种人数下载数逆序排序
        media_list = sorted(media_list, key=lambda x: get_sort_str(x), reverse=True)

        # 排序后重新加入数组，只保留每个逻辑媒体的最高优先级资源。
        best_items = {}
        for t_item in media_list:
            identity = self.get_download_identity(t_item)
            current = best_items.get(identity)
            if current is None or self._download_priority(t_item) > self._download_priority(current):
                best_items[identity] = t_item
        return list(best_items.values())

    @staticmethod
    def get_download_identity(item):
        """Return a stable identity for one logical media resource."""
        tmdb_id = str(getattr(item, "tmdb_id", "") or "").strip()
        media_type = getattr(item, "type", None)
        if tmdb_id:
            if media_type == MediaType.MOVIE:
                return "tmdb", "movie", tmdb_id
            return (
                "tmdb",
                "tv",
                tmdb_id,
                tuple(item.get_season_list()),
                tuple(item.get_episode_list())
            )
        if media_type != MediaType.MOVIE:
            return (
                "name",
                "tv",
                item.get_title_string(),
                tuple(item.get_season_list()),
                tuple(item.get_episode_list())
            )
        return "name", "movie", item.get_title_string()

    def _download_priority(self, item):
        """Return the quality priority used when two items share an identity."""
        def number(value):
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        res_order = number(getattr(item, "res_order", 0))
        site_order = number(getattr(item, "site_order", 0))
        seeders = number(getattr(item, "seeders", 0))
        if self._download_order == "seeder":
            return res_order, seeders, site_order
        return res_order, site_order, seeders

    def get_download_dirs(self, setting=None):
        """
        返回下载器中设置的保存目录
        """
        if not self._downloaddir:
            return []
        if not setting:
            setting = self.get_default_download_setting()
        # 查询下载设置
        download_setting = self.get_download_setting(sid=setting)
        # 下载设置为QB
        if download_setting \
                and download_setting.get('downloader') == "Qbittorrent" \
                and Config().get_config("qbittorrent").get("auto_management"):
            return []
        # 默认下载器为QB
        if download_setting \
                and not download_setting.get('downloader') \
                and Config().get_config("pt").get("pt_client") == "qbittorrent" \
                and Config().get_config("qbittorrent").get("auto_management"):
            return []
        # 查询目录
        save_path_list = [attr.get("save_path") for attr in self._downloaddir if attr.get("save_path")]
        save_path_list.sort()
        return list(set(save_path_list))

    def get_download_visit_dirs(self):
        """
        返回下载器中设置的访问目录
        """
        if not self._downloaddir:
            return []
        visit_path_list = [attr.get("container_path") or attr.get("save_path") for attr in self._downloaddir if
                           attr.get("save_path")]
        visit_path_list.sort()
        return list(set(visit_path_list))

    def get_download_visit_dir(self, download_dir):
        """
        返回下载器中设置的访问目录
        """
        if not self.default_client:
            return ""
        return self.default_client.get_replace_path(download_dir)

    def __get_download_dir_info(self, media):
        """
        根据媒体信息读取一个下载目录的信息
        """
        if media and media.tmdb_info:
            for attr in self._downloaddir or []:
                if not attr:
                    continue
                if attr.get("type") and attr.get("type") != media.type.value:
                    continue
                if attr.get("category") and attr.get("category") != media.category:
                    continue
                if not attr.get("save_path") and not attr.get("label"):
                    continue
                if (attr.get("container_path") or attr.get("save_path")) \
                        and os.path.exists(attr.get("container_path") or attr.get("save_path")) \
                        and media.size \
                        and float(SystemUtils.get_free_space_gb(attr.get("container_path") or attr.get("save_path"))) \
                        < float(int(StringUtils.num_filesize(media.size)) / 1024 / 1024 / 1024):
                    continue
                return {"path": attr.get("save_path"), "label": attr.get("label")}
        return {"path": None, "label": None}

    def get_default_client_type(self):
        """
        返回下载器类型
        """
        return self._default_client_type

    @staticmethod
    def __get_client_type(type_name):
        """
        根据名称返回下载器类型
        """
        if not type_name:
            return None
        for dict_type in DownloaderType:
            if dict_type.name == type_name or dict_type.value == type_name:
                return dict_type

    def _get_torrent_file_episodes(self, file_names, media_info, include_subtitles=False):
        """返回已核验的 (季, 集) 坐标；整季包里的番外不能补位正片。"""
        context = self._build_download_context(media_info)
        if not context or download_block_reason(media_info):
            return {}
        # 清单中的缺集号不能借单文件下载任务补齐，否则可能选错附件。
        context["allow_episode_fallback"] = False
        extensions = RMT_MEDIAEXT + RMT_SUBEXT + ['.idx', '.sup'] if include_subtitles else RMT_MEDIAEXT
        names = [name for name in file_names if name and os.path.splitext(name)[1].lower() in extensions]
        recognized = self.media.get_media_info_on_files(
            names, download_context=context, check_files=False)
        return {name: [(meta.begin_season, episode) for episode in meta.get_episode_list()]
                for name, meta in recognized.items()
                if meta.tmdb_info and not download_block_reason(meta)
                and len(meta.get_season_list()) == 1 and meta.get_episode_list()}

    def get_torrent_episodes(self, url, media_info, page_url=None):
        """
        解析种子文件，获取已核验的 TMDB 季内集数
        :return: 集数列表、种子路径
        """
        site_info = self.sites.get_site_attr(url)
        # 保存种子文件
        file_path, _, folder, files, retmsg = Torrent().get_torrent_info(
            url=url,
            cookie=site_info.get("cookie"),
            ua=site_info.get("ua"),
            referer=page_url if site_info.get("referer") else None,
            proxy=site_info.get("proxy")
        )
        if not files:
            log.error("【Downloader】读取种子文件集数出错：%s" % retmsg)
            return [], None
        names = [os.path.join(folder, name) if folder else name for name in files]
        episode_map = self._get_torrent_file_episodes(names, media_info)
        # This preview counts coverage for the requested single season only.
        seasons = media_info.get_season_list()
        episodes = sorted({episode for numbers in episode_map.values() for season, episode in numbers
                           if len(seasons) == 1 and season == seasons[0]})
        return episodes, file_path

    def get_download_setting(self, sid=None):
        """
        获取下载设置
        :return: 下载设置
        """
        if sid:
            return self._download_setting.get(str(sid))
        else:
            return self._download_setting

    def get_default_download_setting(self):
        """
        获取默认下载设置
        :return: 默认下载设置id
        """
        default_download_setting = SystemConfig().get_system_config("DefaultDownloadSetting") or "-1"
        if not self._download_setting.get(default_download_setting):
            default_download_setting = "-1"
        return default_download_setting

    def set_speed_limit(self, downloader, download_limit=None, upload_limit=None):
        """
        设置速度限制
        """
        if not downloader:
            return []
        _client = self.__get_client(downloader)
        try:
            download_limit = int(download_limit) if download_limit else 0
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            download_limit = 0
        try:
            upload_limit = int(upload_limit) if upload_limit else 0
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            upload_limit = 0
        _client.set_speed_limit(download_limit=download_limit, upload_limit=upload_limit)
