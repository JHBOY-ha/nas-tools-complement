import base64
import datetime
import importlib
import hmac
import json
import ntpath
import os.path
import re
import shutil
import signal
import subprocess
import time
from copy import deepcopy
from math import floor
from urllib.parse import unquote, urlsplit

import cn2an
from flask import current_app, g, has_request_context, copy_current_request_context, request, session
from flask_login import logout_user, current_user
from werkzeug.security import generate_password_hash

import log
from app.brushtask import BrushTask
from app.conf import SystemConfig, ModuleConf
from app.doubansync import DoubanSync
from app.downloader import Downloader
from app.downloader.client import Qbittorrent, Transmission
from app.filetransfer import FileTransfer
from app.filter import Filter
from app.helper import DbHelper, ProgressHelper, ThreadHelper, \
    MetaHelper, DisplayHelper, WordsHelper, CookieCloudHelper, OpenSubtitles
from app.indexer import Indexer, SiteSelectionError
from app.media import Category, Media, Bangumi, DouBan
from app.media.meta import MetaInfo, MetaBase
from app.media.meta.special import download_block_reason
from app.media.tmdbv3api import TMDb, TMDbException
from app.mediaserver import MediaServer
from app.message import Message, MessageCenter
from app.rss import Rss
from app.rsschecker import RssChecker
from app.scheduler import stop_scheduler
from app.sites import Sites
from app.sites.sitecookie import SiteCookie
from app.subscribe import Subscribe
from app.subtitle import Subtitle, parse_auto_download_limit
from app.sync import Sync, stop_monitor
from app.torrentremover import TorrentRemover
from app.speedlimiter import SpeedLimiter
from app.utils import StringUtils, EpisodeFormat, RequestUtils, PathUtils, \
    SystemUtils, ExceptionUtils, Torrent
from app.utils.types import RmtMode, OsType, SearchType, DownloaderType, SyncType, MediaType, MovieTypes, TvTypes
from app.utils.security_utils import parse_episode_offset, parse_rule_dict, normalize_proxies, compile_ignore_pattern
from web.backend.uploads import upload_directory, uploaded_path
from app.utils.exclusive_publish import rename_exclusive
from app.llm_source import current_llm_source, llm_source
from app.utils.workload import TaskQueueFull
from app.helper.action_tasks import ActionTasks, COMMAND_TITLES
from config import RMT_MEDIAEXT, TMDB_IMAGE_W500_URL, RMT_SUBEXT, Config
from web.backend.search_torrents import search_medias_for_web, search_media_by_message
from web.backend.web_utils import WebUtils
from web.backend.special_confirmation import SpecialConfirmation, special_file
from web.backend.action_permissions import ACTION_PERMISSIONS, action_allowed
from web.backend.user import User


class WebAction:
    dbhelper = None
    _actions = {}
    TvTypes = ['TV', '电视剧']
    # Exact legacy identifiers preserve existing settings buttons; the client
    # cannot select an arbitrary Python module, class, or expression.
    CONNECTION_TESTS = {
        "app.downloader.client.qbittorrent|Qbittorrent": ("app.downloader.client.qbittorrent", "Qbittorrent"),
        "app.downloader.client.transmission|Transmission": ("app.downloader.client.transmission", "Transmission"),
        "app.downloader.client.client115|Client115": ("app.downloader.client.client115", "Client115"),
        "app.downloader.client.aria2|Aria2": ("app.downloader.client.aria2", "Aria2"),
        "app.downloader.client.pikpak|PikPak": ("app.downloader.client.pikpak", "PikPak"),
        "app.mediaserver.client.emby|Emby": ("app.mediaserver.client.emby", "Emby"),
        "app.mediaserver.client.jellyfin|Jellyfin": ("app.mediaserver.client.jellyfin", "Jellyfin"),
        "app.mediaserver.client.plex|Plex": ("app.mediaserver.client.plex", "Plex"),
        "app.indexer.client.jackett|Jackett": ("app.indexer.client.jackett", "Jackett"),
        "app.indexer.client.prowlarr|Prowlarr": ("app.indexer.client.prowlarr", "Prowlarr"),
        "app.media.meta.llm_parser|LLMMetaParser": ("app.media.meta.llm_parser", "LLMMetaParser"),
    }

    def __init__(self):
        self.dbhelper = DbHelper()
        self._actions = {
            "sch": self.__sch,
            "search": self.__search,
            "download": self.__download,
            "download_link": self.__download_link,
            "download_torrent": self.__download_torrent,
            "pt_start": self.__pt_start,
            "pt_stop": self.__pt_stop,
            "pt_remove": self.__pt_remove,
            "pt_info": self.__pt_info,
            "del_unknown_path": self.__del_unknown_path,
            "rename": self.__rename,
            "rename_udf": self.__rename_udf,
            "delete_history": self.__delete_history,
            "logging": self.__logging,
            "version": self.__version,
            "update_site": self.__update_site,
            "get_site": self.__get_site,
            "del_site": self.__del_site,
            "get_site_favicon": self.__get_site_favicon,
            "restart": self.__restart,
            "update_system": self.update_system,
            "reset_db_version": self.__reset_db_version,
            "logout": self.__logout,
            "update_config": self.__update_config,
            "update_directory": self.__update_directory,
            "add_or_edit_sync_path": self.__add_or_edit_sync_path,
            "get_sync_path": self.__get_sync_path,
            "delete_sync_path": self.__delete_sync_path,
            "check_sync_path": self.__check_sync_path,
            "remove_rss_media": self.__remove_rss_media,
            "add_rss_media": self.__add_rss_media,
            "re_identification": self.re_identification,
            "special_confirmation": self.special_confirmation,
            "media_info": self.__media_info,
            "test_connection": self.__test_connection,
            "user_manager": self.__user_manager,
            "refresh_rss": self.__refresh_rss,
            "refresh_message": self.__refresh_message,
            "delete_tmdb_cache": self.__delete_tmdb_cache,
            "movie_calendar_data": self.__movie_calendar_data,
            "tv_calendar_data": self.__tv_calendar_data,
            "modify_tmdb_cache": self.__modify_tmdb_cache,
            "rss_detail": self.__rss_detail,
            "truncate_blacklist": self.truncate_blacklist,
            "truncate_rsshistory": self.truncate_rsshistory,
            "add_brushtask": self.__add_brushtask,
            "del_brushtask": self.__del_brushtask,
            "brushtask_detail": self.__brushtask_detail,
            "add_downloader": self.__add_downloader,
            "delete_downloader": self.__delete_downloader,
            "get_downloader": self.__get_downloader,
            "name_test": self.__name_test,
            "rule_test": self.__rule_test,
            "net_test": self.__net_test,
            "speed_test": self.__speed_test,
            "add_filtergroup": self.__add_filtergroup,
            "restore_filtergroup": self.__restore_filtergroup,
            "set_default_filtergroup": self.__set_default_filtergroup,
            "del_filtergroup": self.__del_filtergroup,
            "add_filterrule": self.__add_filterrule,
            "del_filterrule": self.__del_filterrule,
            "filterrule_detail": self.__filterrule_detail,
            "get_site_activity": self.__get_site_activity,
            "get_site_history": self.__get_site_history,
            "get_recommend": self.get_recommend,
            "get_downloaded": self.get_downloaded,
            "get_site_seeding_info": self.__get_site_seeding_info,
            "clear_tmdb_cache": self.__clear_tmdb_cache,
            "check_site_attr": self.__check_site_attr,
            "refresh_process": self.__refresh_process,
            "restory_backup": self.__restory_backup,
            "start_mediasync": self.__start_mediasync,
            "mediasync_state": self.__mediasync_state,
            "get_tvseason_list": self.__get_tvseason_list,
            "get_userrss_task": self.__get_userrss_task,
            "delete_userrss_task": self.__delete_userrss_task,
            "update_userrss_task": self.__update_userrss_task,
            "get_rssparser": self.__get_rssparser,
            "delete_rssparser": self.__delete_rssparser,
            "update_rssparser": self.__update_rssparser,
            "run_userrss": self.__run_userrss,
            "run_brushtask": self.__run_brushtask,
            "list_site_resources": self.__list_site_resources,
            "list_rss_articles": self.__list_rss_articles,
            "rss_article_test": self.__rss_article_test,
            "list_rss_history": self.__list_rss_history,
            "rss_articles_check": self.__rss_articles_check,
            "rss_articles_download": self.__rss_articles_download,
            "add_custom_word_group": self.__add_custom_word_group,
            "delete_custom_word_group": self.__delete_custom_word_group,
            "add_or_edit_custom_word": self.__add_or_edit_custom_word,
            "get_custom_word": self.__get_custom_word,
            "delete_custom_word": self.__delete_custom_word,
            "check_custom_words": self.__check_custom_words,
            "export_custom_words": self.__export_custom_words,
            "analyse_import_custom_words_code": self.__analyse_import_custom_words_code,
            "import_custom_words": self.__import_custom_words,
            "get_categories": self.__get_categories,
            "re_rss_history": self.__re_rss_history,
            "delete_rss_history": self.__delete_rss_history,
            "share_filtergroup": self.__share_filtergroup,
            "import_filtergroup": self.__import_filtergroup,
            "get_transfer_statistics": self.get_transfer_statistics,
            "get_library_spacesize": self.get_library_spacesize,
            "get_library_mediacount": self.get_library_mediacount,
            "get_library_playhistory": self.get_library_playhistory,
            "get_search_result": self.get_search_result,
            "search_media_infos": self.search_media_infos,
            "get_movie_rss_list": self.get_movie_rss_list,
            "get_tv_rss_list": self.get_tv_rss_list,
            "get_rss_history": self.get_rss_history,
            "get_transfer_history": self.get_transfer_history,
            "get_unknown_list": self.get_unknown_list,
            "get_customwords": self.get_customwords,
            "get_directorysync": self.get_directorysync,
            "get_users": self.get_users,
            "get_filterrules": self.get_filterrules,
            "get_downloading": self.get_downloading,
            "test_site": self.__test_site,
            "get_sub_path": self.__get_sub_path,
            "rename_file": self.__rename_file,
            "delete_files": self.__delete_files,
            "download_subtitle": self.__download_subtitle,
            "test_opensubtitles": self.__test_opensubtitles,
            "get_download_setting": self.__get_download_setting,
            "update_download_setting": self.__update_download_setting,
            "delete_download_setting": self.__delete_download_setting,
            "update_message_client": self.__update_message_client,
            "delete_message_client": self.__delete_message_client,
            "check_message_client": self.__check_message_client,
            "get_message_client": self.__get_message_client,
            "test_message_client": self.__test_message_client,
            "openclaw_qr_start": self.__openclaw_qr_start,
            "openclaw_qr_status": self.__openclaw_qr_status,
            "get_sites": self.__get_sites,
            "get_indexers": self.__get_indexers,
            "get_download_dirs": self.__get_download_dirs,
            "find_hardlinks": self.__find_hardlinks,
            "update_sites_cookie_ua": self.__update_sites_cookie_ua,
            "set_site_captcha_code": self.__set_site_captcha_code,
            "update_torrent_remove_task": self.__update_torrent_remove_task,
            "get_torrent_remove_task": self.__get_torrent_remove_task,
            "delete_torrent_remove_task": self.__delete_torrent_remove_task,
            "get_remove_torrents": self.__get_remove_torrents,
            "auto_remove_torrents": self.__auto_remove_torrents,
            "get_douban_history": self.get_douban_history,
            "delete_douban_history": self.__delete_douban_history,
            "list_brushtask_torrents": self.__list_brushtask_torrents,
            "set_system_config": self.__set_system_config,
            "get_site_user_statistics": self.get_site_user_statistics,
            "send_custom_message": self.send_custom_message,
            "cookiecloud_sync": self.__cookiecloud_sync,
            "media_detail": self.media_detail,
            "media_similar": self.__media_similar,
            "media_recommendations": self.__media_recommendations,
            "media_person": self.__media_person,
            "person_medias": self.__person_medias,
            "save_user_script": self.__save_user_script,
            "run_directory_sync": self.__run_directory_sync
        }
        # Status endpoints still verify ownership and the original operation's
        # permission; their generic routing permission alone grants no data.
        self._actions.update({
            'get_action_task': self._action_task,
            'get_action_tasks': self._action_task_list,
            'find_action_task': self._find_action_task,
            'cancel_action_task': self._cancel_action_task,
        })

    def action(self, cmd, data=None):
        # API-key integrations are explicitly authenticated by require_auth.
        # Browser sessions and JWT users share the same fail-closed policy.
        if has_request_context():
            if not isinstance(cmd, str) or cmd not in ACTION_PERMISSIONS:
                return {"code": -1, "msg": "没有执行此操作的权限"}
            user = getattr(g, "api_user", None) or current_user
            if not getattr(g, "api_key_authenticated", False) and not action_allowed(user, cmd):
                return {"code": -1, "msg": "没有执行此操作的权限"}
        func = self._actions.get(cmd)
        if not func:
            return {"code": -1, "msg": "非授权访问！"}
        action_name = COMMAND_TITLES.get(cmd, cmd)
        parent = current_llm_source()
        source = f"{parent} · {action_name}" if parent else action_name
        if has_request_context() and request.endpoint == "do":
            page = request.headers.get("X-NAStool-Page")
            # Use only registered static routes. A client-supplied URL can contain secrets.
            if page and any(rule.rule == page and not rule.arguments for rule in current_app.url_map.iter_rules()):
                source = {
                    "/douban_tv": "豆瓣电视剧", "/douban_movie": "豆瓣电影", "/ranking": "榜单推荐",
                    "/tmdb_tv": "TMDB电视剧", "/tmdb_movie": "TMDB电影", "/recommend": "推荐列表",
                    "/media_detail": "媒体详情", "/history": "整理历史", "/user_rss": "自定义订阅",
                }.get(page, f"页面 {page}")
                if cmd in COMMAND_TITLES:
                    source = f"{source} · {action_name}"
        with llm_source(source):
            try:
                if has_request_context() and not getattr(g, '_action_task_worker', False) \
                        and cmd in COMMAND_TITLES \
                        and (cmd != 'special_confirmation' or (data or {}).get('stage') == 'confirm'):
                    return self._enqueue_action(cmd, data or {}, func)
                return func(data)
            except TaskQueueFull as error:
                # Preserve existing action responses while making rejected
                # admission visible instead of falsely reporting "started".
                return {"code": -1, "msg": str(error), "retmsg": str(error)}

    @staticmethod
    def _action_principal():
        key = bool(getattr(g, 'api_key_authenticated', False))
        user = getattr(g, 'api_user', None) or current_user
        owner = 'api-key' if key else str(user.get_id())
        admin = key or str(user.get_id()) == '0'
        return owner, user, key, admin

    def _enqueue_action(self, command, data, function):
        if not isinstance(data, dict):
            return {'code': -1, 'retcode': -1, 'msg': '操作参数必须是对象', 'retmsg': '操作参数必须是对象'}
        owner, user, key, _admin = self._action_principal()
        username = getattr(user, 'username', None)
        original_key = (request.headers.get('Authorization') or '').split()
        original_key = original_key[-1] if key and original_key else None
        data = deepcopy(data)
        if command == 'sch':
            services = {'autoremovetorrents': TorrentRemover().auto_remove_torrents,
                        'pttransfer': Downloader().transfer, 'ptsignin': Sites().signin,
                        'sync': Sync().transfer_all_sync, 'rssdownload': Rss().rssdownload,
                        'douban': DoubanSync().sync, 'subscribe_search_all': Subscribe().subscribe_search_all}
            service = services.get(data.get('item'))
            if service is None:
                return {'code': -1, 'msg': '未知服务'}
            # Execute the service itself, not its former "thread started" ack.
            def function(_data):
                with llm_source(f"{current_llm_source()} → {data['item']}"):
                    result = service()
                # 目录同步的 False 包括锁繁忙和逐文件/记录失败，均须保留失败终态。
                if result is False:
                    return {'code': -1, 'retmsg': '服务未执行或执行失败，请查看日志后重试'}
                return result or {'code': 0, 'retmsg': '服务执行结束'}
        elif command == 'start_mediasync':
            def function(_data):
                # 同步失败和未执行都不能作为成功结果交给异步任务登记。
                result = MediaServer().sync_mediaserver()
                if result is True:
                    return {'code': 0, 'msg': '媒体库同步执行结束'}
                if result is None:
                    return {'code': -1, 'msg': '未配置媒体服务器，媒体库同步未执行'}
                return {'code': -1, 'msg': '媒体库同步失败，保留上次数据，请重试'}

        @copy_current_request_context
        def run():
            g._action_task_worker = True
            if key:
                latest = (Config().get_config('security') or {}).get('api_key')
                if not isinstance(latest, str) or not original_key \
                        or not hmac.compare_digest(latest.encode(), original_key.encode()):
                    return {'code': -1, 'retcode': -1, 'msg': '接口认证已失效，操作未执行', 'retmsg': '接口认证已失效，操作未执行'}
                g.api_key_authenticated = True
            else:
                # A queued request cannot retain permissions revoked after
                # admission. Use fresh identity and the original command policy.
                fresh = User().get_user(username) if username else None
                if not fresh or str(fresh.get_id()) != owner or not action_allowed(fresh, command):
                    return {'code': -1, 'retcode': -1, 'msg': '用户或权限已失效，操作未执行', 'retmsg': '用户或权限已失效，操作未执行'}
                g.api_user = fresh
                g._login_user = fresh
            return function(data)

        try:
            task, reused = ActionTasks().submit(
                command, data, owner, run,
                request_id=request.headers.get('Idempotency-Key') or request.headers.get('X-Request-ID')
            )
        except ValueError as error:
            return {'code': -1, 'retcode': -1, 'msg': str(error), 'retmsg': str(error)}
        except OSError:
            return {'code': -1, 'retcode': -1, 'msg': '无法持久记录任务，操作未准入，请检查暂存卷',
                    'retmsg': '无法持久记录任务，操作未准入，请检查暂存卷'}
        g.action_task_accepted = True
        return {'code': 0, 'retcode': 0, 'async': True, 'operation_type': 'background_action',
                'task_id': task['task_id'], 'task': task, 'reused': reused,
                'status_url': '/api/v1/service/task/' + task['task_id'],
                'msg': '任务已排队，请查看执行结果', 'retmsg': '任务已排队，请查看执行结果'}

    @staticmethod
    def _visible_action_task(record):
        if not record:
            return False
        owner, user, key, admin = WebAction._action_principal()
        return bool((admin or record['owner'] == owner) and
                    (key or action_allowed(user, record['command'])))

    def _action_task(self, data):
        record = ActionTasks().get((data or {}).get('task_id'))
        if not self._visible_action_task(record):
            return {'code': -1, 'msg': '任务不存在或无权查看'}
        return {'code': 0, 'task': record}

    def _find_action_task(self, data):
        owner, _user, _key, _admin = self._action_principal()
        record = ActionTasks().find(owner, (data or {}).get('request_id'))
        if not self._visible_action_task(record):
            return {'code': -1, 'msg': '尚未查到该请求的任务，执行结果未确认'}
        return {'code': 0, 'task': record}

    def _action_task_list(self, data):
        owner, _user, _key, admin = self._action_principal()
        records = ActionTasks().list(None if admin else owner)
        return {'code': 0, 'tasks': [r for r in records if self._visible_action_task(r)]}

    def _cancel_action_task(self, data):
        record = ActionTasks().get((data or {}).get('task_id'))
        if not self._visible_action_task(record):
            return {'code': -1, 'msg': '任务不存在或无权取消'}
        if not ActionTasks().cancel(record['task_id']):
            return {'code': -1, 'msg': '任务已开始或结束，无法取消排队', 'task': ActionTasks().get(record['task_id'])}
        return {'code': 0, 'task': ActionTasks().get(record['task_id'])}

    def api_action(self, cmd, data=None):
        result = self.action(cmd, data)
        if not result:
            return {
                "code": -1,
                "success": False,
                "message": "服务异常，未获取到返回结果"
            }
        code = result.get("code", result.get("retcode", 0))
        if not code or str(code) == "0":
            success = True
        else:
            success = False
        message = result.get("msg", result.get("retmsg", ""))
        for key in ['code', 'retcode', 'msg', 'retmsg']:
            if key in result:
                result.pop(key)
        return {
            "code": code,
            "success": success,
            "message": message,
            "data": result
        }

    @staticmethod
    def restart_server():
        """
        停止进程
        """
        # 停止定时服务
        stop_scheduler()
        # 停止监控
        stop_monitor()
        # 签退
        logout_user()
        # 关闭虚拟显示
        DisplayHelper().quit()
        # 重启进程
        if os.name == "nt":
            os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))
        elif SystemUtils.is_synology():
            os.system(
                "ps -ef | grep -v grep | grep 'python run.py'|awk '{print $2}'|xargs kill -9")
        else:
            os.system("pm2 restart NAStool")

    @staticmethod
    def handle_message_job(msg, in_from=SearchType.OT, user_id=None, user_name=None):
        """
        处理消息事件
        """
        if not msg:
            return
        commands = {
            "/ptr": {"func": TorrentRemover().auto_remove_torrents, "desp": "删种"},
            "/ptt": {"func": Downloader().transfer, "desp": "下载文件转移"},
            "/pts": {"func": Sites().signin, "desp": "站点签到"},
            "/rst": {"func": Sync().transfer_all_sync, "desp": "目录同步"},
            "/rss": {"func": Rss().rssdownload, "desp": "RSS订阅"},
            "/db": {"func": DoubanSync().sync, "desp": "豆瓣同步"},
            "/ssa": {"func": Subscribe().subscribe_search_all, "desp": "订阅搜索"},
            "/tbl": {"func": WebAction().truncate_blacklist, "desp": "清理转移缓存"},
            "/trh": {"func": WebAction().truncate_rsshistory, "desp": "清理RSS缓存"},
            "/utf": {"func": WebAction().unidentification, "desp": "重新识别"},
            "/udt": {"func": WebAction().update_system, "desp": "系统更新"}
        }
        command = commands.get(msg)
        message = Message()

        try:
            if command:
                # 启动服务
                func = command.get("func")
                ThreadHelper().start_thread(func, (), task_key=('service', func.__qualname__))
                message.send_channel_msg(
                    channel=in_from, title="正在运行 %s ..." % command.get("desp"), user_id=user_id)
            else:
                # 站点检索或者添加订阅
                ThreadHelper().start_thread(search_media_by_message,
                                            (msg, in_from, user_id, user_name))
        except TaskQueueFull as error:
            # Message ingress may consume its offset only once. Surface rejected
            # admission to that user instead of letting it disappear in a 500.
            message.send_channel_msg(channel=in_from, title=str(error), user_id=user_id)

    @staticmethod
    def set_config_value(cfg, cfg_key, cfg_value):
        """
        根据Key设置配置值
        """
        # 密码
        if cfg_key == "app.login_password":
            if cfg_value and not cfg_value.startswith("[hash]"):
                cfg['app']['login_password'] = "[hash]%s" % generate_password_hash(
                    cfg_value)
            else:
                cfg['app']['login_password'] = cfg_value or "password"
            return cfg
        # 代理
        if cfg_key == "app.proxies":
            if cfg_value is not None and not isinstance(cfg_value, str):
                raise ValueError("代理地址必须为文本")
            valid_previous = True
            try:
                previous = normalize_proxies(cfg.get('app', {}).get('proxies'))
            except ValueError:
                # 非法历史配置仍允许通过设置页修正。
                previous = {}
                valid_previous = False
            displayed = previous.get('http') or previous.get('https') or previous.get('all') or ''
            if valid_previous and (cfg_value or '').strip() == displayed.replace('http://', ''):
                # 表单会提交未编辑的字段；保留完整映射及原始存储格式。
                return cfg
            if (set(previous) - {'http', 'https'} or
                    (previous.get('http') and previous.get('https') and
                     previous['http'] != previous['https'])):
                # 单地址输入无法表达主机规则、绕过项或不同协议出口，不静默丢弃。
                raise ValueError("当前包含高级代理规则，请在配置文件中修改代理，避免丢失规则")
            if cfg_value:
                value = cfg_value.strip()
                if "://" not in value:
                    value = "http://" + value
                # Validate before changing the live configuration or persistence.
                cfg['app']['proxies'] = normalize_proxies({"http": value, "https": value})
            else:
                cfg['app']['proxies'] = {"https": None, "http": None}
            return cfg
        # OpenSubtitles 自动下载上限：保存为整数，非法值拒绝且不改动配置
        if cfg_key == "subtitle.opensubtitles.auto_download_limit":
            cfg_value = parse_auto_download_limit(cfg_value)
        # 豆瓣用户列表
        if cfg_key == "douban.users":
            vals = cfg_value.split(",")
            cfg['douban']['users'] = vals
            return cfg
        # 索引器
        if cfg_key == "jackett.indexers":
            vals = cfg_value.split("\n")
            cfg['jackett']['indexers'] = vals
            return cfg
        # 最大支持三层赋值
        keys = cfg_key.split(".")
        if keys:
            if len(keys) == 1:
                cfg[keys[0]] = cfg_value
            elif len(keys) == 2:
                if not cfg.get(keys[0]):
                    cfg[keys[0]] = {}
                cfg[keys[0]][keys[1]] = cfg_value
            elif len(keys) == 3:
                if cfg.get(keys[0]):
                    if not cfg[keys[0]].get(keys[1]) or isinstance(cfg[keys[0]][keys[1]], str):
                        cfg[keys[0]][keys[1]] = {}
                    cfg[keys[0]][keys[1]][keys[2]] = cfg_value
                else:
                    cfg[keys[0]] = {}
                    cfg[keys[0]][keys[1]] = {}
                    cfg[keys[0]][keys[1]][keys[2]] = cfg_value

        return cfg

    @staticmethod
    def set_config_directory(cfg, oper, cfg_key, cfg_value, update_value=None):
        """
        更新目录数据
        """

        def remove_sync_path(obj, key):
            if not isinstance(obj, list):
                return []
            ret_obj = []
            for item in obj:
                if item.split("@")[0].replace("\\", "/") != key.split("@")[0].replace("\\", "/"):
                    ret_obj.append(item)
            return ret_obj

        # 最大支持二层赋值
        keys = cfg_key.split(".")
        if keys:
            if len(keys) == 1:
                if cfg.get(keys[0]):
                    if not isinstance(cfg[keys[0]], list):
                        cfg[keys[0]] = [cfg[keys[0]]]
                    if oper == "add":
                        cfg[keys[0]].append(cfg_value)
                    elif oper == "sub":
                        cfg[keys[0]].remove(cfg_value)
                        if not cfg[keys[0]]:
                            cfg[keys[0]] = None
                    elif oper == "set":
                        cfg[keys[0]].remove(cfg_value)
                        if update_value:
                            cfg[keys[0]].append(update_value)
                else:
                    cfg[keys[0]] = cfg_value
            elif len(keys) == 2:
                if cfg.get(keys[0]):
                    if not cfg[keys[0]].get(keys[1]):
                        cfg[keys[0]][keys[1]] = []
                    if not isinstance(cfg[keys[0]][keys[1]], list):
                        cfg[keys[0]][keys[1]] = [cfg[keys[0]][keys[1]]]
                    if oper == "add":
                        cfg[keys[0]][keys[1]].append(
                            cfg_value.replace("\\", "/"))
                    elif oper == "sub":
                        cfg[keys[0]][keys[1]] = remove_sync_path(
                            cfg[keys[0]][keys[1]], cfg_value)
                        if not cfg[keys[0]][keys[1]]:
                            cfg[keys[0]][keys[1]] = None
                    elif oper == "set":
                        cfg[keys[0]][keys[1]] = remove_sync_path(
                            cfg[keys[0]][keys[1]], cfg_value)
                        if update_value:
                            cfg[keys[0]][keys[1]].append(
                                update_value.replace("\\", "/"))
                else:
                    cfg[keys[0]] = {}
                    cfg[keys[0]][keys[1]] = cfg_value.replace("\\", "/")
        return cfg

    @staticmethod
    def __sch(data):
        """
        启动定时服务
        """
        commands = {
            "autoremovetorrents": TorrentRemover().auto_remove_torrents,
            "pttransfer": Downloader().transfer,
            "ptsignin": Sites().signin,
            "sync": Sync().transfer_all_sync,
            "rssdownload": Rss().rssdownload,
            "douban": DoubanSync().sync,
            "subscribe_search_all": Subscribe().subscribe_search_all,
        }
        sch_item = data.get("item")
        if sch_item and commands.get(sch_item):
            # Coalesce repeated clicks while the same service is queued/running;
            # message commands use the same key and do not create duplicate scans.
            func = commands.get(sch_item)
            ThreadHelper().start_thread(func, (), task_key=('service', func.__qualname__))
        return {"retmsg": "服务已启动", "item": sch_item}

    @staticmethod
    def _search_owner():
        # REST JWTs populate g.api_user; trusted API-key requests have their own
        # namespace. Browser usernames remain compatible with saved sessions.
        if getattr(g, 'api_key_authenticated', False):
            return 'api-key'
        return (getattr(g, 'api_user', None) or current_user).username

    @staticmethod
    def __search(data):
        """
        WEB检索资源
        """
        search_word = data.get("search_word")
        ident_flag = False if data.get("unident") else True
        filters = data.get("filters")
        tmdbid = data.get("tmdbid")
        media_type = data.get("media_type")
        if media_type:
            if media_type in MovieTypes:
                media_type = MediaType.MOVIE
            else:
                media_type = MediaType.TV
        if search_word:
            from app.helper.search_sessions import SearchSessions
            searches = SearchSessions()
            owner = WebAction._search_owner()
            record, _ = searches.create(owner, owner, search_word, channel='web')
            session['search_id'] = record['id']
            try:
                ret, ret_msg = search_medias_for_web(content=search_word,
                                                     ident_flag=ident_flag,
                                                     filters=filters,
                                                     tmdbid=tmdbid,
                                                     media_type=media_type, search_id=record["id"])
            except SiteSelectionError as error:
                ProgressHelper().end('search')
                ret, ret_msg = 1, str(error)
            except Exception:
                # Failed searches must be terminal so normal TTL eviction can
                # reclaim their slots, including failures before publication.
                with searches.edit(record['id']) as current:
                    current.update(state='failed', message='搜索失败，请重试')
                raise
            if ret != 0:
                with searches.edit(record['id']) as current:
                    current.update(state='failed', message=ret_msg)
                return {"code": ret, "msg": ret_msg, "search_id": record["id"]}
            return {"code": 0, "search_id": record["id"]}
        return {"code": 0}

    def __download(self, data):
        """
        从WEB添加下载
        """
        dl_id = data.get("id")
        dl_dir = data.get("dir")
        dl_setting = data.get("setting")
        owner = self._search_owner()
        if ':' in str(dl_id):
            from app.helper.search_sessions import SearchSessions, unpack_media
            sid, rid = str(dl_id).split(':', 1)
            try:
                record = SearchSessions().owned(sid, owner, owner)
                if record['channel'] != 'web' or record['expires_at'] < time.time():
                    raise ValueError('搜索已过期，请重新搜索')
                media = unpack_media(record['results'][rid])
                if media.page_url and not media.enclosure:
                    return {"retcode": -1, "retmsg": "该资源仅提供详情页，无法直接下载"}
            except (ValueError, KeyError) as error:
                return {"retcode": -1, "retmsg": '搜索资源不存在或已过期'}
            with SearchSessions().edit(sid) as current:
                prior = current['downloads'].get(rid)
                if prior and prior['state'] != 'not_submitted':
                    return {"retcode": 0 if prior['state'] == 'accepted' else -1, "retmsg": prior['message']}
                current['downloads'][rid] = {'state': 'submitting', 'message': '正在提交，请勿重复点击'}
            # Retry failures before client submission, but retain uncertain
            # requests after that boundary to prevent duplicate downloads.
            attempted = False
            def before_submit():
                nonlocal attempted
                attempted = True
            try:
                if not media.tmdb_info:
                    # Quick searches (including recognition fallback) only parse
                    # releases. Resolve numbering now, keeping the selected site
                    # and torrent rather than replacing the resource snapshot.
                    resource = media
                    media = Media().get_media_info(title=resource.org_string, subtitle=resource.description)
                    if media:
                        media.set_torrent_info(site=resource.site,
                                               site_order=resource.site_order,
                                               enclosure=resource.enclosure,
                                               res_order=resource.res_order,
                                               filter_rule=resource.filter_rule,
                                               size=resource.size,
                                               seeders=resource.seeders,
                                               peers=resource.peers,
                                               description=resource.description,
                                               page_url=resource.page_url,
                                               upload_volume_factor=resource.upload_volume_factor,
                                               download_volume_factor=resource.download_volume_factor)
                if media:
                    ret, message = Downloader().download(media, download_dir=dl_dir, download_setting=dl_setting,
                                                         before_submit=before_submit)
                else:
                    ret, message = None, '识别媒体信息失败'
            except Exception:
                ret, message = None, '提交状态待确认，请检查下载器' if attempted else '下载前处理失败，请重试'
            if ret:
                state, receipt_message = 'accepted', '已提交下载'
            elif attempted:
                state, receipt_message = 'unknown', '提交状态待确认，请检查下载器'
            else:
                state, receipt_message = 'not_submitted', message or '尚未提交下载，请重试'
            with SearchSessions().edit(sid) as current:
                current['downloads'][rid] = {'state': state, 'message': receipt_message}
            if ret:
                media.user_name = owner
                Message().send_download_message(SearchType.WEB, media)
            return {"retcode": 0 if ret else -1, "retmsg": '' if ret else message or receipt_message}
        results = self.dbhelper.get_search_result_by_id(dl_id)
        for res in results:
            media = Media().get_media_info(title=res.TORRENT_NAME, subtitle=res.DESCRIPTION)
            if not media:
                continue
            media.set_torrent_info(enclosure=res.ENCLOSURE,
                                   size=res.SIZE,
                                   site=res.SITE,
                                   page_url=res.PAGEURL,
                                   upload_volume_factor=float(
                                       res.UPLOAD_VOLUME_FACTOR),
                                   download_volume_factor=float(res.DOWNLOAD_VOLUME_FACTOR))
            # 添加下载
            ret, ret_msg = Downloader().download(media_info=media,
                                                 download_dir=dl_dir,
                                                 download_setting=dl_setting)
            if ret:
                # 发送消息
                media.user_name = owner
                Message().send_download_message(in_from=SearchType.WEB,
                                                can_item=media)
            else:
                return {"retcode": -1, "retmsg": ret_msg}
        return {"retcode": 0, "retmsg": ""}

    @staticmethod
    def __download_link(data):
        """
        从WEB添加下载链接
        """
        site = data.get("site")
        enclosure = data.get("enclosure")
        title = data.get("title")
        description = data.get("description")
        page_url = data.get("page_url")
        size = data.get("size")
        seeders = data.get("seeders")
        uploadvolumefactor = data.get("uploadvolumefactor")
        downloadvolumefactor = data.get("downloadvolumefactor")
        dl_dir = data.get("dl_dir")
        dl_setting = data.get("dl_setting")
        if not title or not enclosure:
            return {"code": -1, "msg": "种子信息有误"}
        media = Media().get_media_info(title=title, subtitle=description)
        media.site = site
        media.enclosure = enclosure
        media.page_url = page_url
        media.size = size
        media.upload_volume_factor = float(uploadvolumefactor)
        media.download_volume_factor = float(downloadvolumefactor)
        media.seeders = seeders
        # 添加下载
        ret, ret_msg = Downloader().download(media_info=media,
                                             download_dir=dl_dir,
                                             download_setting=dl_setting)
        if ret:
            # 发送消息
            media.user_name = current_user.username
            Message().send_download_message(SearchType.WEB, media)
            return {"code": 0, "msg": "下载成功"}
        else:
            return {"code": 1, "msg": ret_msg or "如连接正常，请检查下载任务是否存在"}

    @staticmethod
    def __download_torrent(data):
        """
        从种子文件添加下载
        """

        def __download(_media_info, _file_path):
            _media_info.site = "WEB"
            # 添加下载
            ret, ret_msg = Downloader().download(media_info=_media_info,
                                                 download_dir=dl_dir,
                                                 download_setting=dl_setting,
                                                 torrent_file=_file_path)
            # 发送消息
            _media_info.user_name = current_user.username
            if ret:
                Message().send_download_message(SearchType.WEB, _media_info)
            else:
                Message().send_download_fail_message(_media_info, ret_msg)

        dl_dir = data.get("dl_dir")
        dl_setting = data.get("dl_setting")
        files = data.get("files") or []
        magnets = data.get("magnets") or []
        if not files and not magnets:
            return {"code": -1, "msg": "没有种子文件或磁链"}
        # Validate the entire batch before adding downloads; clients cannot bypass
        # upload confinement by submitting an absolute path or another user's name.
        prepared = []
        try:
            owner = getattr(g, 'api_user', None) or current_user
            directory = upload_directory(Config().get_temp_path(), 'torrent', owner.get_id())
            for item in files:
                name = item.get("upload", {}).get("filename")
                prepared.append((item.get('name') or name, uploaded_path(directory, name, '.torrent')))
        except (ValueError, AttributeError, TypeError):
            return {"code": -1, "msg": "种子文件尚未上传成功或路径无效"}
        for file_name, file_path in prepared:
            media_info = Media().get_media_info(title=file_name)
            __download(media_info, file_path)
        for magnet in magnets:
            if not magnet:
                continue
            file_path = None
            title = Torrent().get_magnet_title(magnet)
            if title:
                media_info = Media().get_media_info(title=title)
            else:
                media_info = MetaInfo(title="磁力链接")
                media_info.org_string = magnet
            media_info.set_torrent_info(enclosure=magnet,
                                        download_volume_factor=0,
                                        upload_volume_factor=1)
            __download(media_info, file_path)
        return {"code": 0, "msg": "添加下载完成！"}

    @staticmethod
    def __pt_start(data):
        """
        开始下载
        """
        tid = data.get("id")
        if id:
            Downloader().start_torrents(ids=tid)
        return {"retcode": 0, "id": tid}

    @staticmethod
    def __pt_stop(data):
        """
        停止下载
        """
        tid = data.get("id")
        if id:
            Downloader().stop_torrents(ids=tid)
        return {"retcode": 0, "id": tid}

    @staticmethod
    def __pt_remove(data):
        """
        删除下载
        """
        tid = data.get("id")
        if id:
            Downloader().delete_torrents(ids=tid, delete_file=True)
        return {"retcode": 0, "id": tid}

    @staticmethod
    def __pt_info(data):
        """
        查询具体种子的信息
        """
        ids = data.get("ids")
        Client, Torrents = Downloader().get_torrents(torrent_ids=ids)
        DispTorrents = []
        for torrent in Torrents:
            if not torrent:
                continue
            if Client == DownloaderType.QB:
                if torrent.get('state') in ['pausedDL']:
                    state = "Stoped"
                    speed = "已暂停"
                else:
                    state = "Downloading"
                    dlspeed = StringUtils.str_filesize(torrent.get('dlspeed'))
                    eta = StringUtils.str_timelong(torrent.get('eta'))
                    upspeed = StringUtils.str_filesize(torrent.get('upspeed'))
                    speed = "%s%sB/s %s%sB/s %s" % (chr(8595),
                                                    dlspeed, chr(8593), upspeed, eta)
                # 进度
                progress = round(torrent.get('progress') * 100)
                # 主键
                key = torrent.get('hash')
            elif Client == DownloaderType.Client115:
                state = "Downloading"
                dlspeed = StringUtils.str_filesize(torrent.get('peers'))
                upspeed = StringUtils.str_filesize(torrent.get('rateDownload'))
                speed = "%s%sB/s %s%sB/s" % (chr(8595),
                                             dlspeed, chr(8593), upspeed)
                # 进度
                progress = round(torrent.get('percentDone'), 1)
                # 主键
                key = torrent.get('info_hash')
            elif Client == DownloaderType.Aria2:
                if torrent.get('status') != 'active':
                    state = "Stoped"
                    speed = "已暂停"
                else:
                    state = "Downloading"
                    dlspeed = StringUtils.str_filesize(
                        torrent.get('downloadSpeed'))
                    upspeed = StringUtils.str_filesize(
                        torrent.get('uploadSpeed'))
                    speed = "%s%sB/s %s%sB/s" % (chr(8595),
                                                 dlspeed, chr(8593), upspeed)
                # 进度
                progress = round(int(torrent.get('completedLength')) /
                                 int(torrent.get("totalLength")), 1) * 100
                # 主键
                key = torrent.get('gid')
            elif Client == DownloaderType.PikPak:
                key = torrent.get('id')
                if torrent.get('finish'):
                    speed = "PikPak: 下载完成"
                else:
                    speed = "PikPak: 下载中"
                state = ""
                progress = ""
            else:
                if torrent.status in ['stopped']:
                    state = "Stoped"
                    speed = "已暂停"
                else:
                    state = "Downloading"
                    dlspeed = StringUtils.str_filesize(torrent.rateDownload)
                    upspeed = StringUtils.str_filesize(torrent.rateUpload)
                    speed = "%s%sB/s %s%sB/s" % (chr(8595),
                                                 dlspeed, chr(8593), upspeed)
                # 进度
                progress = round(torrent.progress, 1)
                # 主键
                key = torrent.id

            torrent_info = {'id': key, 'speed': speed,
                            'state': state, 'progress': progress}
            if torrent_info not in DispTorrents:
                DispTorrents.append(torrent_info)
        return {"retcode": 0, "torrents": DispTorrents}

    def __del_unknown_path(self, data):
        """
        删除路径
        """
        tids = data.get("id")
        if isinstance(tids, list):
            for tid in tids:
                if not tid:
                    continue
                self.dbhelper.delete_transfer_unknown(tid)
            return {"retcode": 0}
        else:
            retcode = self.dbhelper.delete_transfer_unknown(tids)
            return {"retcode": retcode}

    def __rename(self, data):
        """
        手工转移
        """
        path = dest_dir = None
        syncmod = ModuleConf.RMT_MODES.get(data.get("syncmod"))
        logid = data.get("logid")
        if logid:
            paths = self.dbhelper.get_transfer_path_by_id(logid)
            if paths:
                path = os.path.join(
                    paths[0].SOURCE_PATH, paths[0].SOURCE_FILENAME)
                dest_dir = paths[0].DEST
            else:
                return {"retcode": -1, "retmsg": "未查询到转移日志记录"}
        else:
            unknown_id = data.get("unknown_id")
            if unknown_id:
                paths = self.dbhelper.get_unknown_path_by_id(unknown_id)
                if paths:
                    path = paths[0].PATH
                    dest_dir = paths[0].DEST
                else:
                    return {"retcode": -1, "retmsg": "未查询到未识别记录"}
        if not dest_dir:
            dest_dir = ""
        if not path:
            return {"retcode": -1, "retmsg": "输入路径有误"}
        tmdbid = data.get("tmdb")
        mtype = data.get("type")
        season = data.get("season")
        episode_format = data.get("episode_format")
        episode_details = data.get("episode_details")
        episode_offset = data.get("episode_offset")
        min_filesize = data.get("min_filesize")
        if mtype in MovieTypes:
            media_type = MediaType.MOVIE
        elif mtype in TvTypes:
            media_type = MediaType.TV
        else:
            media_type = MediaType.ANIME
        # 如果改次手动修复时一个单文件，自动修复改目录下同名文件，需要配合episode_format生效
        need_fix_all = False
        if os.path.splitext(path)[-1].lower() in RMT_MEDIAEXT and episode_format:
            path = os.path.dirname(path)
            need_fix_all = True
        # 开始转移
        succ_flag, ret_msg = self.__manual_transfer(inpath=path,
                                                    syncmod=syncmod,
                                                    outpath=dest_dir,
                                                    media_type=media_type,
                                                    episode_format=episode_format,
                                                    episode_details=episode_details,
                                                    episode_offset=episode_offset,
                                                    need_fix_all=need_fix_all,
                                                    min_filesize=min_filesize,
                                                    tmdbid=tmdbid,
                                                    season=season)
        if succ_flag:
            if not need_fix_all and not logid:
                # 更新记录状态
                self.dbhelper.update_transfer_unknown_state(path)
            return {"retcode": 0, "retmsg": "转移成功"}
        else:
            pending = []
            if special_file(path):
                pending.append({"flag": "history" if logid else "unidentification",
                                "id": logid or data.get("unknown_id"), "filename": os.path.basename(path)})
            return {"retcode": 2, "retmsg": ret_msg, "pending": pending}

    def __rename_udf(self, data):
        """
        自定义识别
        """
        inpath = data.get("inpath")
        if not os.path.exists(inpath):
            return {"retcode": -1, "retmsg": "输入路径不存在"}
        outpath = data.get("outpath")
        syncmod = ModuleConf.RMT_MODES.get(data.get("syncmod"))
        tmdbid = data.get("tmdb")
        mtype = data.get("type")
        season = data.get("season")
        episode_format = data.get("episode_format")
        episode_details = data.get("episode_details")
        episode_offset = data.get("episode_offset")
        min_filesize = data.get("min_filesize")
        if mtype in MovieTypes:
            media_type = MediaType.MOVIE
        elif mtype in TvTypes:
            media_type = MediaType.TV
        else:
            media_type = MediaType.ANIME
        # 开始转移
        succ_flag, ret_msg = self.__manual_transfer(inpath=inpath,
                                                    syncmod=syncmod,
                                                    outpath=outpath,
                                                    media_type=media_type,
                                                    episode_format=episode_format,
                                                    episode_details=episode_details,
                                                    episode_offset=episode_offset,
                                                    min_filesize=min_filesize,
                                                    tmdbid=tmdbid,
                                                    season=season)
        if succ_flag:
            return {"retcode": 0, "retmsg": "转移成功"}
        else:
            return {"retcode": 2, "retmsg": ret_msg}

    @staticmethod
    def __manual_transfer(inpath,
                          syncmod,
                          outpath=None,
                          media_type=None,
                          episode_format=None,
                          episode_details=None,
                          episode_offset=None,
                          min_filesize=None,
                          tmdbid=None,
                          season=None,
                          need_fix_all=False
                          ):
        """
        开始手工转移文件
        """
        inpath = os.path.normpath(inpath)
        if outpath:
            outpath = os.path.normpath(outpath)
        if not os.path.exists(inpath):
            return False, "输入路径不存在"
        try:
            # Reject malformed controls before TMDB lookup; movie inputs do not
            # consume hidden episode fields left over from the TV form.
            episode = (EpisodeFormat(None) if media_type == MediaType.MOVIE else
                       EpisodeFormat(episode_format, episode_details, episode_offset))
        except ValueError as error:
            return False, str(error)
        if tmdbid:
            # 有输入TMDBID
            tmdb_info = Media().get_tmdb_info(mtype=media_type, tmdbid=tmdbid)
            if not tmdb_info:
                return False, "识别失败，无法查询到TMDB信息"
            # 按识别的信息转移
            succ_flag, ret_msg = FileTransfer().transfer_media(in_from=SyncType.MAN,
                                                               in_path=inpath,
                                                               rmt_mode=syncmod,
                                                               target_dir=outpath,
                                                               tmdb_info=tmdb_info,
                                                               media_type=media_type,
                                                               season=season,
                                                               episode=(episode, need_fix_all),
                                                               min_filesize=min_filesize,
                                                               udf_flag=True)
        else:
            # 按识别的信息转移
            # 按名称识别作品时，也必须保留用户明确选择的目标季号。
            succ_flag, ret_msg = FileTransfer().transfer_media(in_from=SyncType.MAN,
                                                               in_path=inpath,
                                                               rmt_mode=syncmod,
                                                               target_dir=outpath,
                                                               media_type=media_type,
                                                               season=season,
                                                               episode=(episode, need_fix_all),
                                                               min_filesize=min_filesize,
                                                               udf_flag=True)
        return succ_flag, ret_msg

    def __delete_history(self, data):
        """Validate the full batch, then delete files before committing history."""
        flag = data.get("flag")
        prepared = []
        try:
            for logid in data.get("logids") or []:
                rows = self.dbhelper.get_transfer_path_by_id(logid)
                if rows:
                    prepared.append((logid, self.__history_delete_plan(rows[0], flag)))
        except (ValueError, OSError) as err:
            return {"retcode": 1, "retmsg": str(err)}
        for logid, operations in prepared:
            try:
                for kind, path, filename in operations:
                    if kind == "file":
                        success, message = self.delete_media_file(path, filename)
                        if not success:
                            return {"retcode": 1, "retmsg": message}
                    elif kind == "directory":
                        shutil.rmtree(path)
                    else:
                        # Clean up only actually empty parents, preserving sidecars
                        # or other files that the legacy record cannot identify.
                        try:
                            os.rmdir(path)
                        except OSError:
                            pass
            except OSError:
                return {"retcode": 1, "retmsg": "文件删除失败，历史记录已保留"}
            # DbPersist commits here; never erase recovery evidence on validation failure.
            if self.dbhelper.delete_transfer_log_by_id(logid) is False:
                return {"retcode": 1, "retmsg": "文件已处理，但历史记录删除失败"}
        return {"retcode": 0}

    def __history_delete_plan(self, row, flag):
        """Reconstruct only unambiguous legacy targets; never guess a season range."""
        operations = []
        if flag in ("del_source", "del_all"):
            operations.append(("file", row.SOURCE_PATH, row.SOURCE_FILENAME))
        if flag not in ("del_dest", "del_all"):
            return operations
        if row.DEST_PATH and row.DEST_FILENAME:
            operations.append(("file", row.DEST_PATH, row.DEST_FILENAME))
            return operations
        season = str(row.SEASON_EPISODE or "")
        if season and not re.fullmatch(r"S\d{1,3}", season):
            raise ValueError("历史记录缺少目标路径，无法安全删除季集范围；文件和记录已保留")
        meta_info = MetaInfo(title=row.SOURCE_FILENAME, use_llm=False)
        meta_info.title, meta_info.category, meta_info.year = row.TITLE, row.CATEGORY, row.YEAR
        if season:
            meta_info.begin_season, meta_info.end_season = int(season[1:]), None
        meta_info.type = MediaType.MOVIE if row.TYPE == MediaType.MOVIE.value else MediaType.TV
        if meta_info.type != MediaType.MOVIE and len(meta_info.get_season_list()) != 1:
            raise ValueError("无法确认历史记录的单季目标，文件和记录已保留")
        target = FileTransfer().get_dest_path_by_info(dest=row.DEST, meta_info=meta_info)
        if not target or not row.DEST or not meta_info.title or meta_info.title not in target:
            raise ValueError("无法确认历史记录的目标路径，文件和记录已保留")
        root, resolved = os.path.realpath(row.DEST), os.path.realpath(target)
        if resolved == root or os.path.commonpath((root, resolved)) != root:
            raise ValueError("历史目标路径超出媒体目录，文件和记录已保留")
        if not os.path.isdir(target):
            raise ValueError("历史目标目录不存在，记录已保留")
        if not meta_info.get_season_list() or not meta_info.get_episode_string():
            operations.append(("directory", target, None))
        else:
            expected = set(meta_info.get_episode_list())
            targets = []
            for file_path in PathUtils.get_dir_files(target):
                info = MetaInfo(os.path.basename(file_path), use_llm=False)
                episodes = set(info.get_episode_list())
                if episodes and episodes.issubset(expected):
                    targets.append(("file", os.path.dirname(file_path), os.path.basename(file_path)))
            if not targets:
                raise ValueError("未找到可确认的历史目标文件，记录已保留")
            operations.extend(targets)
        parent = os.path.dirname(resolved)
        if meta_info.get_season_list() and parent != root and os.path.commonpath((root, parent)) == root:
            operations.append(("empty_directory", parent, None))
        return operations

    @staticmethod
    def delete_media_file(filedir, filename):
        """
        删除媒体文件，空目录也支被删除
        """
        filedir = os.path.normpath(filedir).replace("\\", "/")
        file = os.path.join(filedir, filename)
        try:
            # Missing targets are already deleted; other I/O errors must retain history.
            try:
                os.remove(file)
            except FileNotFoundError:
                return True, f"{file} 已不存在"
            nfoname = f"{os.path.splitext(filename)[0]}.nfo"
            nfofile = os.path.join(filedir, nfoname)
            if os.path.exists(nfofile):
                os.remove(nfofile)
            # Only remove truly empty directories; sidecars and extras are not
            # evidence that a directory can be recursively discarded.
            parents = [filedir]
            if re.findall(r"^S\d{2}|^Season", os.path.basename(filedir), re.I):
                parents.append(os.path.dirname(filedir))
            for parent in parents:
                try:
                    os.rmdir(parent)
                except OSError:
                    pass
            return True, f"{file} 删除成功"
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return False, f"{file} 删除失败"

    @staticmethod
    def __logging(data):
        """
        查询实时日志
        """
        log_list = []
        refresh_new = data.get('refresh_new')
        source = data.get('source')

        if not source:
            if not refresh_new:
                log_list = list(log.LOG_QUEUE)
            elif log.LOG_INDEX:
                if log.LOG_INDEX > len(list(log.LOG_QUEUE)):
                    log_list = list(log.LOG_QUEUE)
                else:
                    log_list = list(log.LOG_QUEUE)[-log.LOG_INDEX:]
            log.LOG_INDEX = 0
        else:
            queue_logs = list(log.LOG_QUEUE)
            for message in queue_logs:
                if str(message.get("source")) == source:
                    log_list.append(message)
                else:
                    continue

            if refresh_new:
                if int(refresh_new) < len(log_list):
                    log_list = log_list[int(refresh_new):]
                elif int(refresh_new) >= len(log_list):
                    log_list = []
        return {"loglist": log_list}

    @staticmethod
    def __version(data):
        """
        检查新版本
        """
        version, url, flag = WebUtils.get_latest_version()
        if flag:
            return {"code": 0, "version": version, "url": url}
        return {"code": -1, "version": "", "url": ""}

    def __update_site(self, data):
        """
        维护站点信息
        """

        def __is_site_duplicate(query_name, query_tid):
            # 检查是否重名
            _sites = self.dbhelper.get_site_by_name(name=query_name)
            for site in _sites:
                site_id = site.ID
                if str(site_id) != str(query_tid):
                    return True
            return False

        tid = data.get('site_id')
        name = (data.get('site_name') or '').strip()
        site_pri = data.get('site_pri')
        rssurl = data.get('site_rssurl')
        signurl = (data.get('site_signurl') or '').strip()
        cookie = data.get('site_cookie')
        note = data.get('site_note')
        if isinstance(note, dict) and 'web_search' in note:
            from app.indexer.client._web_source import source_home, SourceError
            address = signurl or rssurl
            # 服务端按域名决定模式；网页检索使用首页，不改写 PT 的签到路径。
            note['search_mode'] = Sites().search_mode(address)
            note.pop('search_url', None)
            if note['web_search']:
                if note['search_mode'] == 'web' or not cookie:
                    try:
                        home = source_home(signurl)
                    except SourceError as error:
                        return {"code": 400, "msg": str(error)}
                    if '://' not in signurl:
                        signurl = 'https://' + signurl
                    note['search_url'] = home
                    note['search_mode'] = Sites().search_mode(home)
                domain = StringUtils.get_url_domain(signurl or rssurl)
                name = name or domain
                for existing in Sites().get_sites():
                    if str(existing['id']) == str(tid):
                        continue
                    if StringUtils.get_url_domain(existing.get('signurl') or existing.get('rssurl')) == domain:
                        return {"code": 400, "msg": "该网址已添加，请编辑已有站点"}
                    if existing['name'].casefold() == name.casefold():
                        return {"code": 400, "msg": "站点名称重复"}
                if Sites().conflicts_with_public_name(name, domain):
                    return {"code": 400, "msg": "名称与内建公开站点重复，请换一个名称"}
        if name == '全部站点':
            return {"code": 400, "msg": "“全部站点”是保留选项，请换一个名称"}
        if isinstance(note, dict):
            note = json.dumps(note)
        rss_uses = data.get('site_include')

        if __is_site_duplicate(name, tid):
            return {"code": 400, "msg": "站点名称重复"}

        if tid:
            sites = self.dbhelper.get_site_by_id(tid)
            # 站点不存在
            if not sites:
                return {"code": 400, "msg": "站点不存在"}

            old_name = sites[0].NAME

            ret = self.dbhelper.update_config_site(tid=tid,
                                                   name=name,
                                                   site_pri=site_pri,
                                                   rssurl=rssurl,
                                                   signurl=signurl,
                                                   cookie=cookie,
                                                   note=note,
                                                   rss_uses=rss_uses)
            if ret and (name != old_name):
                # 更新历史站点数据信息
                self.dbhelper.update_site_user_statistics_site_name(
                    name, old_name)
                self.dbhelper.update_site_seed_info_site_name(name, old_name)
                self.dbhelper.update_site_statistics_site_name(name, old_name)

        else:
            ret = self.dbhelper.insert_config_site(name=name,
                                                   site_pri=site_pri,
                                                   rssurl=rssurl,
                                                   signurl=signurl,
                                                   cookie=cookie,
                                                   note=note,
                                                   rss_uses=rss_uses)
        # 生效站点配置
        Sites().init_config()
        # 初始化刷流任务
        BrushTask().init_config()
        return {"code": ret}

    @staticmethod
    def __get_site(data):
        """
        查询单个站点信息
        """
        tid = data.get("id")
        site_free = False
        site_2xfree = False
        site_hr = False
        if tid:
            ret = Sites().get_sites(siteid=tid)
            if ret and ret.get('web_search') is None:
                address = ret.get('signurl') or ret.get('rssurl')
                ret = dict(ret, legacy_search=bool(ret.get('cookie') and Sites().search_mode(address) == 'builtin'))
            if ret.get("rssurl"):
                site_attr = Sites().get_grapsite_conf(ret.get("rssurl"))
                if site_attr.get("FREE"):
                    site_free = True
                if site_attr.get("2XFREE"):
                    site_2xfree = True
                if site_attr.get("HR"):
                    site_hr = True
        else:
            ret = []
        return {"code": 0, "site": ret, "site_free": site_free, "site_2xfree": site_2xfree, "site_hr": site_hr}

    @staticmethod
    def __get_sites(data):
        """
        查询多个站点信息
        """
        rss = True if data.get("rss") else False
        brush = True if data.get("brush") else False
        signin = True if data.get("signin") else False
        statistic = True if data.get("statistic") else False
        basic = True if data.get("basic") else False
        if basic:
            sites = Sites().get_site_dict(rss=rss,
                                          brush=brush,
                                          signin=signin,
                                          statistic=statistic)
        else:
            sites = Sites().get_sites(rss=rss,
                                      brush=brush,
                                      signin=signin,
                                      statistic=statistic)
        return {"code": 0, "sites": sites}

    def __del_site(self, data):
        """
        删除单个站点信息
        """
        tid = data.get("id")
        if tid:
            ret = self.dbhelper.delete_config_site(tid)
            Sites().init_config()
            BrushTask().init_config()
            return {"code": ret}
        else:
            return {"code": 0}

    def __restart(self, data):
        """
        重启
        """
        # 退出主进程
        self.restart_server()
        return {"code": 0}

    def update_system(self, data=None):
        """
        更新
        """
        try:
            # List arguments keep configuration out of shell command syntax.
            if SystemUtils.is_synology():
                if SystemUtils.execute('/bin/ps -w -x | grep -v grep | grep -w "nastool update" | wc -l') == '0':
                    subprocess.run(["nastool", "update"], check=True)
                    self.restart_server()
            else:
                proxy = normalize_proxies(Config().get_proxies())
                for protocol in ("http", "https"):
                    # Git's global proxy setting also accepts the all fallback.
                    value = (proxy.get(protocol) or proxy.get("https" if protocol == "http" else "http")
                             or proxy.get("all"))
                    if value:
                        subprocess.run(["git", "config", "--global", protocol + ".proxy", value], check=True)
                    else:
                        result = subprocess.run(["git", "config", "--global", "--unset", protocol + ".proxy"])
                        # git returns 5 when the key does not exist.
                        if result.returncode not in (0, 5):
                            raise subprocess.CalledProcessError(result.returncode, result.args)
                subprocess.run(["git", "clean", "-dffx"], check=True)
                branch = "dev" if os.environ.get("NASTOOL_VERSION") == "dev" else "master"
                subprocess.run(["git", "fetch", "--depth", "1", "origin",
                                f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], check=True)
                subprocess.run(["git", "reset", "--hard", "origin/" + branch], check=True)
                subprocess.run(["git", "submodule", "update", "--init", "--recursive"], check=True)
                subprocess.run(["pip", "install", "-r", "/nas-tools/requirements.txt"], check=True)
                self.restart_server()
        except (ValueError, OSError, subprocess.CalledProcessError):
            # Command details may contain proxy credentials; return a safe error.
            return {"code": 1, "msg": "更新失败，请检查代理配置及更新环境"}
        return {"code": 0}

    def __reset_db_version(self, data):
        """
        重置数据库版本
        """
        try:
            self.dbhelper.drop_table("alembic_version")
            return {"code": 0}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": str(e)}

    @staticmethod
    def __logout(data):
        """
        注销
        """
        logout_user()
        return {"code": 0}

    def __update_config(self, data):
        """
        更新配置信息
        """
        # A later invalid field must not partially mutate the live configuration.
        cfg = deepcopy(Config().get_config())
        cfgs = dict(data).items()
        # 仅测试不保存
        config_test = False
        # 修改配置
        for key, value in cfgs:
            if key == "test" and value:
                config_test = True
                continue
            # 生效配置
            try:
                cfg = self.set_config_value(cfg, key, value)
            except ValueError as err:
                return {"code": 1, "msg": str(err)}

        try:
            for key in ("ignored_paths", "ignored_files"):
                compile_ignore_pattern((cfg.get("media") or {}).get(key))
        except ValueError as err:
            return {"code": 1, "msg": str(err)}

        # Return validated temporary settings to the probe, without global mutation.
        if config_test:
            return {"code": 0, "config": cfg}
        # 保存配置
        if not config_test:
            Config().save_config(cfg)
            if any(str(key).startswith("subtitle.") for key, _ in cfgs):
                Subtitle().init_config()

        return {"code": 0}

    def __add_or_edit_sync_path(self, data):
        """
        维护同步目录
        """
        sid = data.get("sid")
        source = data.get("from")
        dest = data.get("to")
        unknown = data.get("unknown")
        mode = data.get("syncmod")
        rename = 1 if StringUtils.to_bool(data.get("rename"), False) else 0
        enabled = 1 if StringUtils.to_bool(data.get("enabled"), False) else 0
        # 源目录检查
        if not source:
            return {"code": 1, "msg": f'源目录不能为空'}
        if not os.path.exists(source):
            return {"code": 1, "msg": f'{source}目录不存在'}
        # windows目录用\，linux目录用/
        source = os.path.normpath(source)
        # 目的目录检查，目的目录可为空
        if dest:
            dest = os.path.normpath(dest)
            if PathUtils.is_path_in_path(source, dest):
                return {"code": 1, "msg": "目的目录不可包含在源目录中"}
        if unknown:
            unknown = os.path.normpath(unknown)

        # 硬链接不能跨盘
        if mode == "link" and dest:
            common_path = os.path.commonprefix([source, dest])
            if not common_path or common_path == "/":
                return {"code": 1, "msg": "硬链接不能跨盘"}

        # 编辑先删再增
        if sid:
            self.dbhelper.delete_config_sync_path(sid)
        # 若启用，则关闭其他相同源目录的同步目录
        if enabled == 1:
            self.dbhelper.check_config_sync_paths(source=source,
                                                  enabled=0)
        # 插入数据库
        self.dbhelper.insert_config_sync_path(source=source,
                                              dest=dest,
                                              unknown=unknown,
                                              mode=mode,
                                              rename=rename,
                                              enabled=enabled)
        Sync().init_config()
        return {"code": 0, "msg": ""}

    def __get_sync_path(self, data):
        """
        查询同步目录
        """
        try:
            sid = data.get("sid")
            sync_item = self.dbhelper.get_config_sync_paths(sid=sid)[0]
            syncpath = {'id': sync_item.ID,
                        'from': sync_item.SOURCE,
                        'to': sync_item.DEST or "",
                        'unknown': sync_item.UNKNOWN or "",
                        'syncmod': sync_item.MODE,
                        'rename': sync_item.RENAME,
                        'enabled': sync_item.ENABLED}
            return {"code": 0, "data": syncpath}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": "查询识别词失败"}

    def __delete_sync_path(self, data):
        """
        移出同步目录
        """
        sid = data.get("sid")
        self.dbhelper.delete_config_sync_path(sid)
        Sync().init_config()
        return {"code": 0}

    def __check_sync_path(self, data):
        """
        维护同步目录
        """
        flag = data.get("flag")
        sid = data.get("sid")
        checked = data.get("checked")
        if flag == "rename":
            self.dbhelper.check_config_sync_paths(sid=sid,
                                                  rename=1 if checked else 0)
            Sync().init_config()
            return {"code": 0}
        elif flag == "enable":
            # 若启用，则关闭其他相同源目录的同步目录
            if checked:
                sync_item = self.dbhelper.get_config_sync_paths(sid=sid)[0]
                self.dbhelper.check_config_sync_paths(source=sync_item.SOURCE,
                                                      enabled=0)
            self.dbhelper.check_config_sync_paths(sid=sid,
                                                  enabled=1 if checked else 0)
            Sync().init_config()
            return {"code": 0}
        else:
            return {"code": 1}

    def __remove_rss_media(self, data):
        """
        移除RSS订阅
        """
        name = data.get("name")
        mtype = data.get("type")
        year = data.get("year")
        season = data.get("season")
        rssid = data.get("rssid")
        page = data.get("page")
        tmdbid = data.get("tmdbid")
        if not str(tmdbid).isdigit():
            tmdbid = None
        if name and not rssid:
            name = MetaInfo(title=name).get_name()
        if mtype:
            if mtype in MovieTypes:
                self.dbhelper.delete_rss_movie(
                    title=name, year=year, rssid=rssid, tmdbid=tmdbid)
            else:
                self.dbhelper.delete_rss_tv(
                    title=name, season=season, rssid=rssid, tmdbid=tmdbid)
        return {"code": 0, "page": page, "name": name}

    def __add_rss_media(self, data):
        """
        添加RSS订阅
        """
        name = data.get("name")
        _subscribe = Subscribe()
        year = data.get("year")
        keyword = data.get("keyword")
        season = data.get("season")
        fuzzy_match = data.get("fuzzy_match")
        mediaid = data.get("mediaid")
        rss_sites = data.get("rss_sites")
        search_sites = data.get("search_sites")
        over_edition = data.get("over_edition")
        filter_restype = data.get("filter_restype")
        filter_pix = data.get("filter_pix")
        filter_team = data.get("filter_team")
        filter_rule = data.get("filter_rule")
        save_path = data.get("save_path")
        download_setting = data.get("download_setting")
        total_ep = data.get("total_ep")
        current_ep = data.get("current_ep")
        rssid = data.get("rssid")
        page = data.get("page")
        mtype = MediaType.MOVIE if data.get(
            "type") in MovieTypes else MediaType.TV
        media_info = None
        if isinstance(season, list):
            code = 0
            msg = ""
            added_media = None
            for sea in season:
                code, msg, media_info = _subscribe.add_rss_subscribe(mtype=mtype,
                                                                     name=name,
                                                                     year=year,
                                                                     keyword=keyword,
                                                                     season=sea,
                                                                     fuzzy_match=fuzzy_match,
                                                                     mediaid=mediaid,
                                                                     rss_sites=rss_sites,
                                                                     search_sites=search_sites,
                                                                     over_edition=over_edition,
                                                                     filter_restype=filter_restype,
                                                                     filter_pix=filter_pix,
                                                                     filter_team=filter_team,
                                                                     filter_rule=filter_rule,
                                                                     save_path=save_path,
                                                                     download_setting=download_setting,
                                                                     rssid=rssid)
                if code == 0:
                    added_media = media_info
                elif code != 9 or rssid:
                    break
            # 榜单不会预查订阅。某一季已存在时，继续添加用户确认的其余季。
            if not rssid and added_media and code == 9:
                code, msg, media_info = 0, "添加订阅成功", added_media
        else:
            code, msg, media_info = _subscribe.add_rss_subscribe(mtype=mtype,
                                                                 name=name,
                                                                 year=year,
                                                                 keyword=keyword,
                                                                 season=season,
                                                                 fuzzy_match=fuzzy_match,
                                                                 mediaid=mediaid,
                                                                 rss_sites=rss_sites,
                                                                 search_sites=search_sites,
                                                                 over_edition=over_edition,
                                                                 filter_restype=filter_restype,
                                                                 filter_pix=filter_pix,
                                                                 filter_team=filter_team,
                                                                 filter_rule=filter_rule,
                                                                 save_path=save_path,
                                                                 download_setting=download_setting,
                                                                 total_ep=total_ep,
                                                                 current_ep=current_ep,
                                                                 rssid=rssid)
        if not rssid and media_info:
            if mtype == MediaType.MOVIE:
                rssid = self.dbhelper.get_rss_movie_id(
                    title=name, tmdbid=media_info.tmdb_id)
            else:
                rssid = self.dbhelper.get_rss_tv_id(
                    title=name, tmdbid=media_info.tmdb_id,
                    season=media_info.get_season_string() if media_info.begin_season is not None else None)
        return {"code": code, "msg": msg, "page": page, "name": name, "rssid": rssid}

    def special_confirmation(self, data):
        """Use the existing authenticated action route for review and confirmed output."""
        return SpecialConfirmation(self.dbhelper, Media(), FileTransfer()).run(data)

    def re_identification(self, data):
        """
        未识别的重新识别
        """
        flag = data.get("flag")
        ids = data.get("ids")
        ret_flag = True
        ret_msg = []
        pending = []
        if flag == "unidentification":
            for wid in ids:
                paths = self.dbhelper.get_unknown_path_by_id(wid)
                if paths:
                    path = paths[0].PATH
                    dest_dir = paths[0].DEST
                    rmt_mode = ModuleConf.get_enum_item(
                        RmtMode, paths[0].MODE) if paths[0].MODE else None
                else:
                    return {"retcode": -1, "retmsg": "未查询到未识别记录"}
                if not dest_dir:
                    dest_dir = ""
                if not path:
                    return {"retcode": -1, "retmsg": "未识别路径有误"}
                succ_flag, msg = FileTransfer().transfer_media(in_from=SyncType.MAN,
                                                               rmt_mode=rmt_mode,
                                                               in_path=path,
                                                               target_dir=dest_dir)
                if succ_flag:
                    self.dbhelper.update_transfer_unknown_state(path)
                else:
                    ret_flag = False
                    # Failed special files have a recoverable, per-file review action.
                    if special_file(path):
                        pending.append({"id": wid, "flag": flag, "filename": os.path.basename(path)})
                    if msg not in ret_msg:
                        ret_msg.append(msg)
        elif flag == "history":
            for wid in ids:
                paths = self.dbhelper.get_transfer_path_by_id(wid)
                if paths:
                    path = os.path.join(
                        paths[0].SOURCE_PATH, paths[0].SOURCE_FILENAME)
                    dest_dir = paths[0].DEST
                    rmt_mode = ModuleConf.get_enum_item(
                        RmtMode, paths[0].MODE) if paths[0].MODE else None
                else:
                    return {"retcode": -1, "retmsg": "未查询到转移日志记录"}
                if not dest_dir:
                    dest_dir = ""
                if not path:
                    return {"retcode": -1, "retmsg": "未识别路径有误"}
                succ_flag, msg = FileTransfer().transfer_media(in_from=SyncType.MAN,
                                                               rmt_mode=rmt_mode,
                                                               in_path=path,
                                                               target_dir=dest_dir)
                if not succ_flag:
                    ret_flag = False
                    # Failed special files have a recoverable, per-file review action.
                    if special_file(path):
                        pending.append({"id": wid, "flag": flag, "filename": os.path.basename(path)})
                    if msg not in ret_msg:
                        ret_msg.append(msg)
        if ret_flag:
            return {"retcode": 0, "retmsg": "转移成功"}
        else:
            return {"retcode": 2, "retmsg": "、".join(ret_msg), "pending": pending}

    def __media_info(self, data):
        """
        查询媒体信息
        """
        mediaid = data.get("id")
        mtype = data.get("type")
        title = data.get("title")
        year = data.get("year")
        page = data.get("page")
        rssid = data.get("rssid")
        seasons = []
        link_url = ""
        vote_average = 0
        poster_path = ""
        release_date = ""
        overview = ""
        # 类型
        if mtype in MovieTypes:
            media_type = MediaType.MOVIE
        else:
            media_type = MediaType.TV

        # 先取订阅信息
        rssid_ok = False
        if rssid:
            rssid = str(rssid)
            if media_type == MediaType.MOVIE:
                rssinfo = Subscribe().get_subscribe_movies(rid=rssid)
            else:
                rssinfo = Subscribe().get_subscribe_tvs(rid=rssid)
            if not rssinfo:
                return {
                    "code": 1,
                    "retmsg": "无法查询到订阅信息",
                    "rssid": rssid,
                    "type_str": media_type.value
                }
            overview = rssinfo[rssid].get("overview")
            poster_path = rssinfo[rssid].get("poster")
            title = rssinfo[rssid].get("name")
            vote_average = rssinfo[rssid].get("vote")
            year = rssinfo[rssid].get("year")
            release_date = rssinfo[rssid].get("release_date")
            link_url = Media().get_detail_url(mtype=media_type,
                                              tmdbid=rssinfo[rssid].get("tmdbid"))
            if overview and poster_path:
                rssid_ok = True

        # 订阅信息不足
        if not rssid_ok:
            if mediaid:
                media = WebUtils.get_mediainfo_from_id(
                    mtype=media_type, mediaid=mediaid)
            else:
                media = Media().get_media_info(
                    title=f"{title} {year}", mtype=media_type)
            if not media or not media.tmdb_info:
                return {
                    "code": 1,
                    "retmsg": "无法查询到TMDB信息",
                    "rssid": rssid,
                    "type_str": media_type.value
                }
            if not mediaid:
                mediaid = media.tmdb_id
            link_url = media.get_detail_url()
            overview = media.overview
            poster_path = media.get_poster_image()
            title = media.title
            vote_average = round(float(media.vote_average or 0), 1)
            year = media.year
            if media_type != MediaType.MOVIE:
                release_date = media.tmdb_info.get('first_air_date')
                seasons = [{
                    "text": "第%s季" % cn2an.an2cn(season.get("season_number"), mode='low'),
                    "num": season.get("season_number")} for season in
                    Media().get_tmdb_tv_seasons(tv_info=media.tmdb_info)]
            else:
                release_date = media.tmdb_info.get('release_date')

            # 查订阅信息
            if not rssid:
                if media_type == MediaType.MOVIE:
                    rssid = self.dbhelper.get_rss_movie_id(
                        title=title, tmdbid=mediaid)
                else:
                    rssid = self.dbhelper.get_rss_tv_id(
                        title=title, tmdbid=mediaid)

        return {
            "code": 0,
            "type": mtype,
            "type_str": media_type.value,
            "page": page,
            "title": title,
            "vote_average": vote_average,
            "poster_path": poster_path,
            "release_date": release_date,
            "year": year,
            "overview": overview,
            "link_url": link_url,
            "tmdbid": mediaid,
            "rssid": rssid,
            "seasons": seasons
        }

    def __test_connection(self, data):
        """
        测试连通性
        """
        command = (data or {}).get("command")
        commands = command if isinstance(command, list) else [command]
        # Validate the entire list before performing any network or config work.
        if not commands or len(commands) > 12 or any(
                not isinstance(item, str) or item not in self.CONNECTION_TESTS for item in commands):
            return {"code": 1, "msg": "不支持的连通性测试"}
        for item in commands:
            module_name, class_name = self.CONNECTION_TESTS[item]
            module_obj = None
            try:
                temporary_config = data.get("config")
                factory = getattr(importlib.import_module(module_name), class_name)
                # Service clients accept isolated constructor settings; LLM has
                # its own per-probe configuration API and remains a singleton.
                is_llm = class_name == "LLMMetaParser"
                module_obj = (factory(config=temporary_config)
                              if isinstance(temporary_config, dict) and not is_llm else factory())
                if hasattr(module_obj, "init_config"):
                    module_obj.init_config()
                ret = (module_obj.get_status(config=temporary_config)
                       if is_llm and isinstance(temporary_config, dict) else module_obj.get_status())
                if not ret:
                    return {"code": 1}
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                return {"code": 1}
            finally:
                try:
                    Config().init_config()
                    if module_obj and hasattr(module_obj, "init_config"):
                        module_obj.init_config()
                except Exception as err:
                    ExceptionUtils.exception_traceback(err)
                    return {"code": 1}
        return {"code": 0}

    def __user_manager(self, data):
        """
        用户管理
        """
        oper = data.get("oper")
        name = data.get("name")
        if oper == "add":
            password = generate_password_hash(str(data.get("password")))
            pris = data.get("pris")
            if isinstance(pris, list):
                pris = ",".join(pris)
            ret = self.dbhelper.insert_user(name, password, pris)
        else:
            ret = self.dbhelper.delete_user(name)

        if ret == 1 or ret:
            return {"code": 0, "success": False}
        return {"code": -1, "success": False, 'message': '操作失败'}

    @staticmethod
    def __refresh_rss(data):
        """
        重新搜索RSS
        """
        mtype = data.get("type")
        rssid = data.get("rssid")
        page = data.get("page")
        if mtype == "MOV":
            ThreadHelper().start_thread(Subscribe().subscribe_search_movie, (rssid,),
                                        task_key=('subscribe', 'MOV', str(rssid)))
        else:
            ThreadHelper().start_thread(Subscribe().subscribe_search_tv, (rssid,),
                                        task_key=('subscribe', 'TV', str(rssid)))
        return {"code": 0, "page": page}

    @staticmethod
    def get_system_message(lst_time):
        messages = MessageCenter().get_system_messages(lst_time=lst_time)
        if messages:
            lst_time = messages[0].get("time")
        return {
            "code": 0,
            "message": messages,
            "lst_time": lst_time
        }

    def __refresh_message(self, data):
        """
        刷新首页消息中心
        """
        lst_time = data.get("lst_time")
        system_msg = self.get_system_message(lst_time=lst_time)
        messages = system_msg.get("message")
        lst_time = system_msg.get("lst_time")
        message_html = []
        for message in list(reversed(messages)):
            level = "bg-red" if message.get("level") == "ERROR" else ""
            content = re.sub(r"#+", "<br>",
                             re.sub(r"<[^>]+>", "",
                                    re.sub(r"<br/?>", "####", message.get("content"), flags=re.IGNORECASE)))
            message_html.append(f"""
            <div class="list-group-item">
              <div class="row align-items-center">
                <div class="col-auto">
                  <span class="status-dot {level} d-block"></span>
                </div>
                <div class="col text-truncate">
                  <span class="text-wrap">{message.get("title")}</span>
                  <div class="d-block text-muted text-truncate mt-n1 text-wrap">{content}</div>
                  <div class="d-block text-muted text-truncate mt-n1 text-wrap">{message.get("time")}</div>
                </div>
              </div>
            </div>
            """)
        return {"code": 0, "message": message_html, "lst_time": lst_time}

    @staticmethod
    def __delete_tmdb_cache(data):
        """
        删除tmdb缓存
        """
        if MetaHelper().delete_meta_data(data.get("cache_key")):
            MetaHelper().save_meta_data()
        return {"code": 0}

    @staticmethod
    def __movie_calendar_data(data):
        """
        查询电影上映日期
        """
        tid = data.get("id")
        rssid = data.get("rssid")
        if tid and tid.startswith("DB:"):
            doubanid = tid.replace("DB:", "")
            douban_info = DouBan().get_douban_detail(
                doubanid=doubanid, mtype=MediaType.MOVIE)
            if not douban_info:
                return {"code": 1, "retmsg": "无法查询到豆瓣信息"}
            poster_path = douban_info.get("cover_url") or ""
            title = douban_info.get("title")
            rating = douban_info.get("rating", {}) or {}
            vote_average = rating.get("value") or "无"
            release_date = douban_info.get("pubdate")
            if release_date:
                release_date = re.sub(
                    r"\(.*\)", "", douban_info.get("pubdate")[0])
            if not release_date:
                return {"code": 1, "retmsg": "上映日期不正确"}
            else:
                return {"code": 0,
                        "type": "电影",
                        "title": title,
                        "start": release_date,
                        "id": tid,
                        "year": release_date[0:4] if release_date else "",
                        "poster": poster_path,
                        "vote_average": vote_average,
                        "rssid": rssid
                        }
        else:
            if tid:
                tmdb_info = Media().get_tmdb_info(mtype=MediaType.MOVIE, tmdbid=tid)
            else:
                return {"code": 1, "retmsg": "没有TMDBID信息"}
            if not tmdb_info:
                return {"code": 1, "retmsg": "无法查询到TMDB信息"}
            poster_path = TMDB_IMAGE_W500_URL % tmdb_info.get('poster_path') if tmdb_info.get(
                'poster_path') else ""
            title = tmdb_info.get('title')
            vote_average = tmdb_info.get("vote_average")
            release_date = tmdb_info.get('release_date')
            if not release_date:
                return {"code": 1, "retmsg": "上映日期不正确"}
            else:
                return {"code": 0,
                        "type": "电影",
                        "title": title,
                        "start": release_date,
                        "id": tid,
                        "year": release_date[0:4] if release_date else "",
                        "poster": poster_path,
                        "vote_average": vote_average,
                        "rssid": rssid
                        }

    @staticmethod
    def __tv_calendar_data(data):
        """
        查询电视剧上映日期
        """
        tid = data.get("id")
        season = data.get("season")
        name = data.get("name")
        rssid = data.get("rssid")
        if tid and tid.startswith("DB:"):
            doubanid = tid.replace("DB:", "")
            douban_info = DouBan().get_douban_detail(doubanid=doubanid, mtype=MediaType.TV)
            if not douban_info:
                return {"code": 1, "retmsg": "无法查询到豆瓣信息"}
            poster_path = douban_info.get("cover_url") or ""
            title = douban_info.get("title")
            rating = douban_info.get("rating", {}) or {}
            vote_average = rating.get("value") or "无"
            release_date = re.sub(r"\(.*\)", "", douban_info.get("pubdate")[0])
            if not release_date:
                return {"code": 1, "retmsg": "上映日期不正确"}
            else:
                return {"code": 0,
                        "type": "电视剧",
                        "title": title,
                        "start": release_date,
                        "id": tid,
                        "year": release_date[0:4] if release_date else "",
                        "poster": poster_path,
                        "vote_average": vote_average,
                        "rssid": rssid
                        }
        else:
            if tid:
                tmdb_info = Media().get_tmdb_tv_season_detail(tmdbid=tid, season=season)
            else:
                return {"code": 1, "retmsg": "没有TMDBID信息"}
            if not tmdb_info:
                return {"code": 1, "retmsg": "无法查询到TMDB信息"}
            episode_events = []
            air_date = tmdb_info.get("air_date")
            if not tmdb_info.get("poster_path"):
                tv_tmdb_info = Media().get_tmdb_info(mtype=MediaType.TV, tmdbid=tid)
                if tv_tmdb_info:
                    poster_path = TMDB_IMAGE_W500_URL % tv_tmdb_info.get(
                        "poster_path")
                else:
                    poster_path = ""
            else:
                poster_path = TMDB_IMAGE_W500_URL % tmdb_info.get(
                    "poster_path")
            year = air_date[0:4] if air_date else ""
            for episode in tmdb_info.get("episodes"):
                episode_events.append({
                    "type": "剧集",
                    "title": "%s 第%s季第%s集" % (
                        name,
                        season,
                        episode.get("episode_number")
                    ) if season != 1 else "%s 第%s集" % (
                        name,
                        episode.get("episode_number")
                    ),
                    "start": episode.get("air_date"),
                    "id": tid,
                    "year": year,
                    "poster": poster_path,
                    "vote_average": episode.get("vote_average") or "无",
                    "rssid": rssid
                })
            return {"code": 0, "events": episode_events}

    @staticmethod
    def __rss_detail(data):
        rid = data.get("rssid")
        mtype = data.get("rsstype")
        if mtype in MovieTypes:
            rssdetail = Subscribe().get_subscribe_movies(rid=rid)
            if not rssdetail:
                return {"code": 1}
            rssdetail = list(rssdetail.values())[0]
            rssdetail["type"] = "MOV"
        else:
            rssdetail = Subscribe().get_subscribe_tvs(rid=rid)
            if not rssdetail:
                return {"code": 1}
            rssdetail = list(rssdetail.values())[0]
            rssdetail["type"] = "TV"
        return {"code": 0, "detail": rssdetail}

    @staticmethod
    def __modify_tmdb_cache(data):
        """
        修改TMDB缓存的标题
        """
        if MetaHelper().modify_meta_data(data.get("key"), data.get("title")):
            MetaHelper().save_meta_data(force=True)
        return {"code": 0}

    def truncate_blacklist(self, data):
        """
        清空文件转移黑名单记录
        """
        self.dbhelper.truncate_transfer_blacklist()
        return {"code": 0}

    def truncate_rsshistory(self, data):
        """
        清空RSS历史记录
        """
        self.dbhelper.truncate_rss_history()
        self.dbhelper.truncate_rss_episodes()
        return {"code": 0}

    def __add_brushtask(self, data):
        """
        新增刷流任务
        """
        # 输入值
        brushtask_id = data.get("brushtask_id")
        brushtask_name = data.get("brushtask_name")
        brushtask_site = data.get("brushtask_site")
        brushtask_interval = data.get("brushtask_interval")
        brushtask_downloader = data.get("brushtask_downloader")
        brushtask_totalsize = data.get("brushtask_totalsize")
        brushtask_state = data.get("brushtask_state")
        brushtask_transfer = 'Y' if data.get("brushtask_transfer") else 'N'
        brushtask_sendmessage = 'Y' if data.get(
            "brushtask_sendmessage") else 'N'
        brushtask_forceupload = 'Y' if data.get(
            "brushtask_forceupload") else 'N'
        brushtask_free = data.get("brushtask_free")
        brushtask_hr = data.get("brushtask_hr")
        brushtask_torrent_size = data.get("brushtask_torrent_size")
        brushtask_include = data.get("brushtask_include")
        brushtask_exclude = data.get("brushtask_exclude")
        brushtask_dlcount = data.get("brushtask_dlcount")
        brushtask_peercount = data.get("brushtask_peercount")
        brushtask_seedtime = data.get("brushtask_seedtime")
        brushtask_seedratio = data.get("brushtask_seedratio")
        brushtask_seedsize = data.get("brushtask_seedsize")
        brushtask_dltime = data.get("brushtask_dltime")
        brushtask_avg_upspeed = data.get("brushtask_avg_upspeed")
        brushtask_iatime = data.get("brushtask_iatime")
        brushtask_pubdate = data.get("brushtask_pubdate")
        brushtask_upspeed = data.get("brushtask_upspeed")
        brushtask_downspeed = data.get("brushtask_downspeed")
        # 选种规则
        rss_rule = {
            "free": brushtask_free,
            "hr": brushtask_hr,
            "size": brushtask_torrent_size,
            "include": brushtask_include,
            "exclude": brushtask_exclude,
            "dlcount": brushtask_dlcount,
            "peercount": brushtask_peercount,
            "pubdate": brushtask_pubdate,
            "upspeed": brushtask_upspeed,
            "downspeed": brushtask_downspeed
        }
        # 删除规则
        remove_rule = {
            "time": brushtask_seedtime,
            "ratio": brushtask_seedratio,
            "uploadsize": brushtask_seedsize,
            "dltime": brushtask_dltime,
            "avg_upspeed": brushtask_avg_upspeed,
            "iatime": brushtask_iatime
        }
        # 添加记录
        item = {
            "name": brushtask_name,
            "site": brushtask_site,
            "free": brushtask_free,
            "interval": brushtask_interval,
            "downloader": brushtask_downloader,
            "seed_size": brushtask_totalsize,
            "transfer": brushtask_transfer,
            "state": brushtask_state,
            "rss_rule": rss_rule,
            "remove_rule": remove_rule,
            "sendmessage": brushtask_sendmessage,
            "forceupload": brushtask_forceupload
        }
        self.dbhelper.insert_brushtask(brushtask_id, item)

        # 重新初始化任务
        BrushTask().init_config()
        return {"code": 0}

    def __del_brushtask(self, data):
        """
        删除刷流任务
        """
        brush_id = data.get("id")
        if brush_id:
            self.dbhelper.delete_brushtask(brush_id)
            # 重新初始化任务
            BrushTask().init_config()
            return {"code": 0}
        return {"code": 1}

    def __brushtask_detail(self, data):
        """
        查询刷流任务详情
        """
        brush_id = data.get("id")
        brushtask = self.dbhelper.get_brushtasks(brush_id)
        if not brushtask:
            return {"code": 1, "task": {}}
        site_info = Sites().get_sites(siteid=brushtask.SITE)
        try:
            # Legacy records remain readable, but expressions are never run.
            rss_rule = parse_rule_dict(brushtask.RSS_RULE)
            remove_rule = parse_rule_dict(brushtask.REMOVE_RULE)
        except ValueError:
            return {"code": 1, "msg": "刷流规则格式无效", "task": {}}
        task = {
            "id": brushtask.ID,
            "name": brushtask.NAME,
            "site": brushtask.SITE,
            "interval": brushtask.INTEVAL,
            "state": brushtask.STATE,
            "downloader": brushtask.DOWNLOADER,
            "transfer": brushtask.TRANSFER,
            "free": brushtask.FREELEECH,
            "rss_rule": rss_rule,
            "remove_rule": remove_rule,
            "seed_size": brushtask.SEED_SIZE,
            "download_count": brushtask.DOWNLOAD_COUNT,
            "remove_count": brushtask.REMOVE_COUNT,
            "download_size": StringUtils.str_filesize(brushtask.DOWNLOAD_SIZE),
            "upload_size": StringUtils.str_filesize(brushtask.UPLOAD_SIZE),
            "lst_mod_date": brushtask.LST_MOD_DATE,
            "site_url": StringUtils.get_base_url(site_info.get("signurl") or site_info.get("rssurl")),
            "sendmessage": brushtask.SENDMESSAGE,
            "forceupload": brushtask.FORCEUPLOAD
        }
        return {"code": 0, "task": task}

    def __add_downloader(self, data):
        """
        添加自定义下载器
        """
        test = data.get("test")
        dl_id = data.get("id")
        dl_name = data.get("name")
        dl_type = data.get("type")
        if test:
            # 测试
            if dl_type == "qbittorrent":
                downloader = Qbittorrent(
                    config={
                        "qbhost": data.get("host"),
                        "qbport": data.get("port"),
                        "qbusername": data.get("username"),
                        "qbpassword": data.get("password")
                    })
            else:
                downloader = Transmission(
                    config={
                        "trhost": data.get("host"),
                        "trport": data.get("port"),
                        "trusername": data.get("username"),
                        "trpassword": data.get("password")
                    })
            if downloader.get_status():
                return {"code": 0}
            else:
                return {"code": 1}
        else:
            # 保存
            self.dbhelper.update_user_downloader(
                did=dl_id,
                name=dl_name,
                dtype=dl_type,
                user_config={
                    "host": data.get("host"),
                    "port": data.get("port"),
                    "username": data.get("username"),
                    "password": data.get("password"),
                    "save_dir": data.get("save_dir")
                },
                note=None)
            BrushTask().init_config()
            return {"code": 0}

    def __delete_downloader(self, data):
        """
        删除自定义下载器
        """
        dl_id = data.get("id")
        if dl_id:
            self.dbhelper.delete_user_downloader(dl_id)
            BrushTask().init_config()
        return {"code": 0}

    def __get_downloader(self, data):
        """
        查询自定义下载器
        """
        dl_id = data.get("id")
        if dl_id:
            info = self.dbhelper.get_user_downloaders(dl_id)
            if info:
                return {"code": 0, "info": info.as_dict()}
        return {"code": 1}

    def __name_test(self, data):
        """
        名称识别测试
        """
        name = data.get("name")
        if not name:
            return {"code": -1}
        media_info = Media().get_media_info(title=name)
        if not media_info:
            return {"code": 0, "data": {"name": "无法识别"}}
        return {"code": 0, "data": self.mediainfo_dict(media_info)}

    @staticmethod
    def mediainfo_dict(media_info):
        if not media_info:
            return {}
        tmdb_id = media_info.tmdb_id
        tmdb_link = media_info.get_detail_url()
        recognition_reason = download_block_reason(media_info) or ""
        tmdb_S_E_link = ""
        if tmdb_id and not recognition_reason:
            if media_info.get_season_string():
                tmdb_S_E_link = "%s/season/%s" % (tmdb_link,
                                                  media_info.get_season_seq())
                if media_info.get_episode_string():
                    tmdb_S_E_link = "%s/episode/%s" % (
                        tmdb_S_E_link, media_info.get_episode_seq())
        return {
            "type": media_info.type.value if media_info.type else "",
            "name": media_info.get_name(),
            "title": media_info.title,
            "year": media_info.year,
            "season_episode": media_info.get_season_episode_string(),
            "recognition_reason": recognition_reason,
            "part": media_info.part,
            "tmdbid": tmdb_id,
            "tmdblink": tmdb_link,
            "tmdb_S_E_link": tmdb_S_E_link,
            "category": media_info.category,
            "restype": media_info.resource_type,
            "effect": media_info.resource_effect,
            "pix": media_info.resource_pix,
            "team": media_info.resource_team,
            "video_codec": media_info.video_encode,
            "audio_codec": media_info.audio_encode,
            "org_string": media_info.org_string,
            "ignored_words": media_info.ignored_words or [],
            "replaced_words": media_info.replaced_words or [],
            "offset_words": media_info.offset_words or []
        }

    @staticmethod
    def __rule_test(data):
        title = data.get("title")
        subtitle = data.get("subtitle")
        size = data.get("size")
        rulegroup = data.get("rulegroup")
        if not title:
            return {"code": -1}
        meta_info = MetaInfo(title=title, subtitle=subtitle)
        meta_info.size = float(size) * 1024 ** 3 if size else 0
        match_flag, res_order, match_msg = \
            Filter().check_torrent_filter(meta_info=meta_info,
                                          filter_args={"rule": rulegroup})
        return {
            "code": 0,
            "flag": match_flag,
            "text": "匹配" if match_flag else "未匹配",
            "order": 100 - res_order if res_order else 0
        }

    @staticmethod
    def __net_test(data):
        # 网络测试仅请求指定目标；代理和错误诊断沿用各目标的原有处理。
        target = str(data or "").strip()
        if not target:
            return {"res": False, "time": "0 毫秒"}

        # 兼容只传域名的历史逻辑
        if not target.startswith("http://") and not target.startswith("https://"):
            if target == "image.tmdb.org":
                target = target + "/t/p/w500/wwemzKWzjKYJFfCeiB57q3r4Bcm.png"
            if target == "qyapi.weixin.qq.com":
                target = target + "/cgi-bin/message/send"
            if target == "api.opensubtitles.com":
                target = target + "/api/v1/infos/languages"
            target = "https://" + target

        start_time = datetime.datetime.now()
        try:
            hostname = urlsplit(target).hostname
        except ValueError:
            hostname = None
        if hostname in ("api.themoviedb.org", "api.tmdb.org"):
            # API roots can return 401/404 without indicating a network failure.
            # Probe the real authenticated endpoint through the SDK transport,
            # without changing the running clients' domain, key or proxy state.
            try:
                TMDb.test_connection(
                    api_key=Config().get_config("app").get("rmt_tmdbkey"),
                    proxies=Config().get_proxies(), domain=hostname)
                result = {"res": True}
            except Exception as err:
                # RequestException text may contain the API key in the URL.
                message = str(err) if isinstance(err, TMDbException) else type(err).__name__
                log.warn(f"【Network】TMDB API 测试失败：{message}")
                result = {"res": False, "msg": message}
            elapsed_ms = int((datetime.datetime.now() - start_time).total_seconds() * 1000)
            result["time"] = "%s 毫秒" % elapsed_ms
            return result
        if hostname == "www.themoviedb.org":
            # The HTML site is independent of API health. Keep its real status
            # and expose safe diagnostics instead of collapsing every error to False.
            try:
                # 与网页辅助识别共用官网 UA 配置，不影响 API 和其他站点。
                response = RequestUtils(headers=Config().get_tmdb_web_ua(),
                                        proxies=normalize_proxies(Config().get_proxies()),
                                        timeout=TMDb.REQUEST_TIMEOUT).get_res(target, raise_errors=True)
                # HTTP reachability and page availability are separate outcomes.
                result = {"res": response is not None and response.ok, "reachable": response is not None}
                if response is not None:
                    result["http_status"] = response.status_code
                if not result["res"]:
                    if response is None:
                        result["msg"] = "TMDB 官网未收到响应"
                    elif response.status_code == 403:
                        # A forbidden response proves reachability but denies page access.
                        result["msg"] = "TMDB 官网拒绝访问（HTTP 403）"
                    else:
                        result["msg"] = f"TMDB 官网返回 HTTP {response.status_code}"
            except Exception as err:
                # Error text can include authenticated proxy URLs; type names suffice.
                result = {"res": False, "reachable": False, "msg": f"TMDB 官网连接异常：{type(err).__name__}"}
            if not result["res"]:
                log.warn(f"【Network】{result['msg']}")
            elapsed_ms = int((datetime.datetime.now() - start_time).total_seconds() * 1000)
            result["time"] = "%s 毫秒" % elapsed_ms
            return result
        if target.find("themoviedb") != -1 \
                or target.find("telegram") != -1 \
                or target.find("fanart") != -1 \
                or target.find("tmdb") != -1 \
                or target.find("opensubtitles") != -1:
            res = RequestUtils(proxies=Config().get_proxies(),
                               timeout=5).get_res(target)
        else:
            res = RequestUtils(timeout=5).get_res(target)
        seconds = int((datetime.datetime.now() -
                      start_time).total_seconds() * 1000)
        if not res:
            return {"res": False, "time": "%s 毫秒" % seconds}
        elif res.ok:
            return {"res": True, "time": "%s 毫秒" % seconds}
        else:
            return {"res": False, "time": "%s 毫秒" % seconds}

    @staticmethod
    def __speed_test(data):
        """
        网络测速 - 测量下载或上传速度
        :param data: str（URL）或 dict（{"url":..., "type": "download"|"upload", "seed_url": ...}）
        :return: {"code": 0, "speed": "12.34 Mbps", "transferred": "5.00 MB", "time": "3.21 秒"}
        """
        import requests as _requests

        if isinstance(data, dict):
            url = str(data.get("url") or "").strip()
            test_type = str(data.get("type") or "download").strip()
            seed_url = str(data.get("seed_url") or "").strip()
        else:
            url = str(data or "").strip()
            test_type = "download"
            seed_url = ""

        if not url:
            return {"code": -1, "msg": "测速URL不能为空"}

        proxies = None
        if any(k in url for k in ["cloudflare", "github", "themoviedb", "tmdb", "telegram", "fanart"]):
            cfg_proxies = Config().get_proxies()
            if cfg_proxies:
                proxies = cfg_proxies

        max_bytes = 10 * 1024 * 1024   # 最多传输 10MB
        max_seconds = 10               # 最多测试 10 秒
        ua = Config().get_ua()

        def _build_http_fallback(test_url, test_seed_url):
            if test_url.startswith("https://test.ustc.edu.cn"):
                fallback_url = "http://" + test_url[len("https://"):]
                fallback_seed_url = ""
                if test_seed_url and test_seed_url.startswith("https://test.ustc.edu.cn"):
                    fallback_seed_url = "http://" + test_seed_url[len("https://"):]
                return fallback_url, fallback_seed_url
            return None, None

        def _run_test(test_url, test_seed_url):
            headers = {"User-Agent": ua, "Referer": test_seed_url or test_url}
            # 部分测速服务（如中科大）需要先访问主页以获取 cookie
            session = _requests.Session()
            session.headers.update({"User-Agent": ua})
            # 网络测速仅使用应用内显式代理配置，避免继承容器 HTTP(S)_PROXY 导致误走代理。
            session.trust_env = False
            if test_seed_url:
                session.get(test_seed_url, timeout=8, verify=False, proxies=proxies)

            start_time = datetime.datetime.now()

            if test_type == "upload":
                # 上传测速：生成数据流 POST 到目标
                upload_size = min(max_bytes, 5 * 1024 * 1024)  # 默认上传 5MB
                payload = b"\x00" * upload_size
                r = session.post(test_url, data=payload, timeout=max_seconds + 5,
                                 verify=False, headers=headers, proxies=proxies)
                elapsed = (datetime.datetime.now() - start_time).total_seconds()
                if not r or not r.ok:
                    return {"code": -1, "msg": f"上传失败 HTTP {r.status_code if r else 'N/A'}", "speed": "N/A"}
                total_bytes = upload_size
            else:
                # 下载测速：流式 GET
                r = session.get(test_url, stream=True, timeout=30, verify=False,
                                headers=headers, proxies=proxies)
                if not r or not r.ok:
                    return {"code": -1, "msg": f"连接失败 HTTP {r.status_code if r else 'N/A'}", "speed": "N/A"}
                total_bytes = 0
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        total_bytes += len(chunk)
                    elapsed = (datetime.datetime.now() - start_time).total_seconds()
                    if elapsed >= max_seconds or total_bytes >= max_bytes:
                        break
                r.close()
                elapsed = (datetime.datetime.now() - start_time).total_seconds()

            if elapsed > 0 and total_bytes > 0:
                speed_mbps = round((total_bytes * 8) / elapsed / 1_000_000, 2)
                transferred_mb = round(total_bytes / 1024 / 1024, 2)
                return {
                    "code": 0,
                    "speed": f"{speed_mbps} Mbps",
                    "transferred": f"{transferred_mb} MB",
                    "time": f"{round(elapsed, 2)} 秒"
                }
            else:
                return {"code": -1, "msg": "未收到数据", "speed": "N/A"}

        try:
            return _run_test(url, seed_url)
        except _requests.exceptions.SSLError as e:
            fallback_url, fallback_seed_url = _build_http_fallback(url, seed_url)
            if not fallback_url:
                return {"code": -1, "msg": str(e), "speed": "N/A"}
            try:
                log.warn(f"测速站点 {url} HTTPS 握手失败，降级到 HTTP 重试：{e}")
                return _run_test(fallback_url, fallback_seed_url)
            except Exception as retry_err:
                return {"code": -1, "msg": str(retry_err), "speed": "N/A"}
        except Exception as e:
            return {"code": -1, "msg": str(e), "speed": "N/A"}

    @staticmethod
    def __get_site_activity(data):
        """
        查询site活动[上传，下载，魔力值]
        :param data: {"name":site_name}
        :return:
        """
        if not data or "name" not in data:
            return {"code": 1, "msg": "查询参数错误"}

        resp = {"code": 0}

        resp.update(
            {"dataset": Sites().get_pt_site_activity_history(data["name"])})
        return resp

    @staticmethod
    def __get_site_history(data):
        """
        查询site 历史[上传，下载]
        :param data: {"days":累计时间}
        :return:
        """
        if not data or "days" not in data or not isinstance(data["days"], int):
            return {"code": 1, "msg": "查询参数错误"}

        resp = {"code": 0}
        _, _, site, upload, download = Sites(
        ).get_pt_site_statistics_history(data["days"] + 1)

        # 调整为dataset组织数据
        dataset = [["site", "upload", "download"]]
        dataset.extend([[site, upload, download]
                       for site, upload, download in zip(site, upload, download)])
        resp.update({"dataset": dataset})
        return resp

    @staticmethod
    def __get_site_seeding_info(data):
        """
        查询site 做种分布信息 大小，做种数
        :param data: {"name":site_name}
        :return:
        """
        if not data or "name" not in data:
            return {"code": 1, "msg": "查询参数错误"}

        resp = {"code": 0}

        seeding_info = Sites().get_pt_site_seeding_info(
            data["name"]).get("seeding_info", [])
        # 调整为dataset组织数据
        dataset = [["seeders", "size"]]
        dataset.extend(seeding_info)

        resp.update({"dataset": dataset})
        return resp

    def __add_filtergroup(self, data):
        """
        新增规则组
        """
        name = data.get("name")
        default = data.get("default")
        if not name:
            return {"code": -1}
        self.dbhelper.add_filter_group(name, default)
        Filter().init_config()
        return {"code": 0}

    def __restore_filtergroup(self, data):
        """
        恢复初始规则组
        """
        groupids = data.get("groupids")
        init_rulegroups = data.get("init_rulegroups")
        for groupid in groupids:
            try:
                self.dbhelper.delete_filtergroup(groupid)
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
            for init_rulegroup in init_rulegroups:
                if str(init_rulegroup.get("id")) == groupid:
                    for sql in init_rulegroup.get("sql"):
                        self.dbhelper.excute(sql)
        Filter().init_config()
        return {"code": 0}

    def __set_default_filtergroup(self, data):
        groupid = data.get("id")
        if not groupid:
            return {"code": -1}
        self.dbhelper.set_default_filtergroup(groupid)
        Filter().init_config()
        return {"code": 0}

    def __del_filtergroup(self, data):
        groupid = data.get("id")
        self.dbhelper.delete_filtergroup(groupid)
        Filter().init_config()
        return {"code": 0}

    def __add_filterrule(self, data):
        rule_id = data.get("rule_id")
        item = {
            "group": data.get("group_id"),
            "name": data.get("rule_name"),
            "pri": data.get("rule_pri"),
            "include": data.get("rule_include"),
            "exclude": data.get("rule_exclude"),
            "size": data.get("rule_sizelimit"),
            "free": data.get("rule_free")
        }
        self.dbhelper.insert_filter_rule(ruleid=rule_id, item=item)
        Filter().init_config()
        return {"code": 0}

    def __del_filterrule(self, data):
        ruleid = data.get("id")
        self.dbhelper.delete_filterrule(ruleid)
        Filter().init_config()
        return {"code": 0}

    @staticmethod
    def __filterrule_detail(data):
        rid = data.get("ruleid")
        groupid = data.get("groupid")
        ruleinfo = Filter().get_rules(groupid=groupid, ruleid=rid)
        if ruleinfo:
            ruleinfo['include'] = "\n".join(ruleinfo.get("include"))
            ruleinfo['exclude'] = "\n".join(ruleinfo.get("exclude"))
        return {"code": 0, "info": ruleinfo}

    def get_recommend(self, data):
        Type = data.get("type")
        SubType = data.get("subtype")
        CurrentPage = data.get("page")
        if not CurrentPage:
            CurrentPage = 1
        else:
            CurrentPage = int(CurrentPage)

        res_list = []
        if Type in ['MOV', 'TV']:
            if SubType == "hm":
                # TMDB热门电影
                res_list = Media().get_tmdb_hot_movies(CurrentPage)
            elif SubType == "ht":
                # TMDB热门电视剧
                res_list = Media().get_tmdb_hot_tvs(CurrentPage)
            elif SubType == "nm":
                # TMDB最新电影
                res_list = Media().get_tmdb_new_movies(CurrentPage)
            elif SubType == "nt":
                # TMDB最新电视剧
                res_list = Media().get_tmdb_new_tvs(CurrentPage)
            elif SubType == "dbom":
                # 豆瓣正在上映
                res_list = DouBan().get_douban_online_movie(CurrentPage)
            elif SubType == "dbhm":
                # 豆瓣热门电影
                res_list = DouBan().get_douban_hot_movie(CurrentPage)
            elif SubType == "dbht":
                # 豆瓣热门电视剧
                res_list = DouBan().get_douban_hot_tv(CurrentPage)
            elif SubType == "dbdh":
                # 豆瓣热门动画
                res_list = DouBan().get_douban_hot_anime(CurrentPage)
            elif SubType == "dbnm":
                # 豆瓣最新电影
                res_list = DouBan().get_douban_new_movie(CurrentPage)
            elif SubType == "dbtop":
                # 豆瓣TOP250电影
                res_list = DouBan().get_douban_top250_movie(CurrentPage)
            elif SubType == "dbzy":
                # 豆瓣最新电视剧
                res_list = DouBan().get_douban_hot_show(CurrentPage)
            elif SubType == "dbct":
                # 华语口碑剧集榜
                res_list = DouBan().get_douban_chinese_weekly_tv(CurrentPage)
            elif SubType == "dbgt":
                # 全球口碑剧集榜
                res_list = DouBan().get_douban_weekly_tv_global(CurrentPage)
            elif SubType == "sim":
                # 相似推荐
                TmdbId = data.get("tmdbid")
                res_list = self.__media_similar({
                    "tmdbid": TmdbId,
                    "page": CurrentPage,
                    "type": Type
                }).get("data")
            elif SubType == "more":
                # 更多推荐
                TmdbId = data.get("tmdbid")
                res_list = self.__media_recommendations({
                    "tmdbid": TmdbId,
                    "page": CurrentPage,
                    "type": Type
                }).get("data")
            elif SubType == "person":
                # 人物作品
                PersonId = data.get("personid")
                res_list = self.__person_medias({
                    "personid": PersonId,
                    "type": Type,
                    "page": CurrentPage
                }).get("data")
            elif SubType == "bangumi":
                # Bangumi每日放送
                Week = data.get("week")
                res_list = Bangumi().get_bangumi_calendar(page=CurrentPage, week=Week)
        elif Type == "SEARCH":
            # 搜索词条
            Keyword = data.get("keyword")
            Source = data.get("source")
            medias = WebUtils.search_media_infos(
                keyword=Keyword, source=Source, page=CurrentPage)
            res_list = [media.to_dict() for media in medias]
        elif Type == "DOWNLOADED":
            # 近期下载
            res_list = self.get_downloaded({
                "page": CurrentPage
            }).get("Items")
        elif Type == "TRENDING":
            # TMDB流行趋势
            res_list = Media().get_tmdb_trending_all_week(page=CurrentPage)
        elif Type == "DISCOVER":
            # TMDB发现
            mtype = MediaType.MOVIE if SubType in MovieTypes else MediaType.TV
            # 过滤参数 with_genres with_original_language
            params = data.get("params") or {}
            res_list = Media().get_tmdb_discover(mtype=mtype, page=CurrentPage, params=params)
        elif Type == "DOUBANTAG":
            # 豆瓣发现
            mtype = MediaType.MOVIE if SubType in MovieTypes else MediaType.TV
            # 参数
            params = data.get("params") or {}
            # 排序
            sort = params.get("sort") or "T"
            # 选中的分类
            tags = params.get("tags") or ""
            # 过滤参数
            res_list = DouBan().get_douban_disover(mtype=mtype,
                                                   sort=sort,
                                                   tags=tags,
                                                   page=CurrentPage)

        # 榜单和发现页只展示来源数据。null 表示未查询；不能把浏览整页变成逐片识别。
        if Type not in ("SEARCH", "DOWNLOADED"):
            return {"code": 0, "Items": [dict(item, fav=None, rssid=None) for item in res_list]}

        # 主动搜索与下载历史继续显示本地状态，列表类型本身不是影片的媒体类型。
        filetransfer = FileTransfer()
        for res in res_list:
            fav, rssid = filetransfer.get_media_exists_flag(mtype=res.get("type") or Type,
                                                            title=res.get("title"),
                                                            year=res.get("year"),
                                                            mediaid=res.get("id"))
            res.update({
                'fav': fav,
                'rssid': rssid
            })
        return {"code": 0, "Items": res_list}

    def get_downloaded(self, data):
        page = data.get("page")
        Items = self.dbhelper.get_download_history(page=page)
        if Items:
            return {"code": 0, "Items": [{
                'id': item.TMDBID,
                'orgid': item.TMDBID,
                'tmdbid': item.TMDBID,
                'title': item.TITLE,
                'type': 'MOV' if item.TYPE == "电影" else "TV",
                'media_type': item.TYPE,
                'year': item.YEAR,
                'vote': item.VOTE,
                'image': item.POSTER,
                'overview': item.TORRENT,
                "date": item.DATE,
                "site": item.SITE
            } for item in Items]}
        else:
            return {"code": 0, "Items": []}

    @staticmethod
    def parse_brush_rule_string(rules: dict):
        if not rules:
            return ""
        rule_filter_string = {"gt": ">", "lt": "<", "bw": ""}
        rule_htmls = []
        if rules.get("size"):
            sizes = rules.get("size").split("#")
            if sizes[0]:
                if sizes[1]:
                    sizes[1] = sizes[1].replace(",", "-")
                rule_htmls.append(
                    '<span class="badge badge-outline text-blue me-1 mb-1" title="种子大小">种子大小: %s %sGB</span>'
                    % (rule_filter_string.get(sizes[0]), sizes[1]))
        if rules.get("pubdate"):
            pubdates = rules.get("pubdate").split("#")
            if pubdates[0]:
                if pubdates[1]:
                    pubdates[1] = pubdates[1].replace(",", "-")
                rule_htmls.append(
                    '<span class="badge badge-outline text-blue me-1 mb-1" title="发布时间">发布时间: %s %s小时</span>'
                    % (rule_filter_string.get(pubdates[0]), pubdates[1]))
        if rules.get("upspeed"):
            rule_htmls.append('<span class="badge badge-outline text-blue me-1 mb-1" title="上传限速">上传限速: %sB/s</span>'
                              % StringUtils.str_filesize(int(rules.get("upspeed")) * 1024))
        if rules.get("downspeed"):
            rule_htmls.append('<span class="badge badge-outline text-blue me-1 mb-1" title="下载限速">下载限速: %sB/s</span>'
                              % StringUtils.str_filesize(int(rules.get("downspeed")) * 1024))
        if rules.get("include"):
            rule_htmls.append(
                '<span class="badge badge-outline text-green me-1 mb-1 text-wrap text-start" title="包含规则">包含: %s</span>'
                % rules.get("include"))
        if rules.get("hr"):
            rule_htmls.append(
                '<span class="badge badge-outline text-red me-1 mb-1" title="排除HR">排除: HR</span>')
        if rules.get("exclude"):
            rule_htmls.append(
                '<span class="badge badge-outline text-red me-1 mb-1 text-wrap text-start" title="排除规则">排除: %s</span>'
                % rules.get("exclude"))
        if rules.get("dlcount"):
            rule_htmls.append('<span class="badge badge-outline text-blue me-1 mb-1" title="同时下载数量限制">同时下载: %s</span>'
                              % rules.get("dlcount"))
        if rules.get("peercount"):
            peer_counts = None
            if rules.get("peercount") == "#":
                peer_counts = None
            elif "#" in rules.get("peercount"):
                peer_counts = rules.get("peercount").split("#")
                peer_counts[1] = peer_counts[1].replace(",", "-") if (len(peer_counts) >= 2 and peer_counts[1]) else \
                    peer_counts[1]
            else:
                try:
                    # 兼容性代码
                    peer_counts = ["lt", int(rules.get("peercount"))]
                except Exception as err:
                    ExceptionUtils.exception_traceback(err)
                    pass
            if peer_counts:
                rule_htmls.append(
                    '<span class="badge badge-outline text-blue me-1 mb-1" title="当前做种人数限制">做种人数: %s %s</span>'
                    % (rule_filter_string.get(peer_counts[0]), peer_counts[1]))
        if rules.get("time"):
            times = rules.get("time").split("#")
            if times[0]:
                rule_htmls.append(
                    '<span class="badge badge-outline text-orange me-1 mb-1" title="做种时间">做种时间: %s %s小时</span>'
                    % (rule_filter_string.get(times[0]), times[1]))
        if rules.get("ratio"):
            ratios = rules.get("ratio").split("#")
            if ratios[0]:
                rule_htmls.append(
                    '<span class="badge badge-outline text-orange me-1 mb-1" title="分享率">分享率: %s %s</span>'
                    % (rule_filter_string.get(ratios[0]), ratios[1]))
        if rules.get("uploadsize"):
            uploadsizes = rules.get("uploadsize").split("#")
            if uploadsizes[0]:
                rule_htmls.append(
                    '<span class="badge badge-outline text-orange me-1 mb-1" title="上传量">上传量: %s %sGB</span>'
                    % (rule_filter_string.get(uploadsizes[0]), uploadsizes[1]))
        if rules.get("dltime"):
            dltimes = rules.get("dltime").split("#")
            if dltimes[0]:
                rule_htmls.append(
                    '<span class="badge badge-outline text-orange me-1 mb-1" title="下载耗时">下载耗时: %s %s小时</span>'
                    % (rule_filter_string.get(dltimes[0]), dltimes[1]))
        if rules.get("avg_upspeed"):
            avg_upspeeds = rules.get("avg_upspeed").split("#")
            if avg_upspeeds[0]:
                rule_htmls.append(
                    '<span class="badge badge-outline text-orange me-1 mb-1" title="平均上传速度">平均上传速度: %s %sKB/S</span>'
                    % (rule_filter_string.get(avg_upspeeds[0]), avg_upspeeds[1]))
        if rules.get("iatime"):
            iatimes = rules.get("iatime").split("#")
            if iatimes[0]:
                rule_htmls.append(
                    '<span class="badge badge-outline text-orange me-1 mb-1" title="未活动时间">未活动时间: %s %s小时</span>'
                    % (rule_filter_string.get(iatimes[0]), iatimes[1]))

        return "<br>".join(rule_htmls)

    @staticmethod
    def __clear_tmdb_cache(data):
        """
        清空TMDB缓存
        """
        try:
            MetaHelper().clear_meta_data()
            os.remove(MetaHelper().get_meta_data_path())
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 0, "msg": str(e)}
        return {"code": 0}

    @staticmethod
    def __check_site_attr(data):
        """
        检查站点标识
        """
        site_attr = Sites().get_grapsite_conf(data.get("url"))
        site_free = site_2xfree = site_hr = False
        if site_attr.get("FREE"):
            site_free = True
        if site_attr.get("2XFREE"):
            site_2xfree = True
        if site_attr.get("HR"):
            site_hr = True
        return {"code": 0, "site_free": site_free, "site_2xfree": site_2xfree, "site_hr": site_hr}

    @staticmethod
    def __refresh_process(data):
        """
        刷新进度条
        """
        detail = ProgressHelper().get_process(data.get("type"))
        if detail:
            return {"code": 0, "value": detail.get("value"), "text": detail.get("text")}
        else:
            return {"code": 1, "value": 0, "text": "正在处理..."}

    @staticmethod
    def __restory_backup(data):
        """Validate and stage a private restore; active database files stay open safely."""
        from app.db.backup import stage_restore
        from app.db.transactions import DatabaseBusy, DatabaseWriteError
        # Consume only this administrator's staged upload, never a client path.
        try:
            owner = getattr(g, 'api_user', None) or current_user
            # The trusted integration key has the same restore authority as root;
            # retain its REST workflow for backups uploaded by the administrator.
            owner_id = '0' if getattr(g, 'api_key_authenticated', False) else owner.get_id()
            directory = upload_directory(Config().get_temp_path(), 'backup', owner_id)
            file_path = uploaded_path(directory, (data or {}).get('file_name'), '.zip')
        except ValueError:
            return {'code': 1, 'msg': '备份文件不存在或路径无效'}
        try:
            return stage_restore(file_path, Config().get_config_path())
        except (DatabaseBusy, DatabaseWriteError) as error:
            return {'code': 1, 'msg': str(error)}
        except Exception:
            return {'code': 1, 'msg': '备份校验或暂存失败，请检查备份及可用空间'}
        finally:
            if os.path.isfile(file_path) and not os.path.islink(file_path):
                os.remove(file_path)

    @staticmethod
    def __start_mediasync(data):
        """
        开始媒体库同步
        """
        # A library sync can be long; repeat requests reuse its existing work.
        ThreadHelper().start_thread(MediaServer().sync_mediaserver, (),
                                    task_key=('service', 'MediaServer.sync_mediaserver'))
        return {"code": 0}

    @staticmethod
    def __mediasync_state(data):
        """
        获取媒体库同步数据情况
        """
        status = MediaServer().get_mediasync_status()
        if not status:
            return {"code": 0, "text": "未同步"}
        else:
            return {"code": 0, "text": "电影：%s，电视剧：%s，同步时间：%s" %
                                       (status.get("movie_count"),
                                        status.get("tv_count"),
                                        status.get("time"))}

    @staticmethod
    def __get_tvseason_list(data):
        """
        获取剧集季列表
        """
        tmdbid = data.get("tmdbid")
        title = data.get("title")
        if title:
            # 用户仍可取消选季；仅用规则解析原始季标，正式提交再识别。
            title_season = MetaInfo(title=title, use_llm=False).begin_season
        else:
            title_season = None
        if not str(tmdbid).isdigit():
            media_info = WebUtils.get_mediainfo_from_id(mtype=MediaType.TV,
                                                        mediaid=tmdbid, use_llm=False)
            if not media_info or not media_info.tmdb_info:
                return {"code": 1, "msg": "未查询到TMDB媒体信息", "seasons": []}
            season_infos = Media().get_tmdb_tv_seasons(media_info.tmdb_info)
        else:
            season_infos = Media().get_tmdb_tv_seasons_byid(tmdbid=tmdbid)
        if title_season:
            seasons = [
                {
                    "text": "第%s季" % title_season,
                    "num": title_season
                }
            ]
        else:
            seasons = [
                {
                    "text": "第%s季" % cn2an.an2cn(season.get("season_number"), mode='low'),
                    "num": season.get("season_number")
                }
                for season in season_infos
            ]
        return {"code": 0, "seasons": seasons}

    @staticmethod
    def __get_userrss_task(data):
        """
        获取自定义订阅详情
        """
        taskid = data.get("id")
        return {"code": 0, "detail": RssChecker().get_rsstask_info(taskid=taskid)}

    def __delete_userrss_task(self, data):
        """
        删除自定义订阅
        """
        if self.dbhelper.delete_userrss_task(data.get("id")):
            RssChecker().init_config()
            return {"code": 0}
        else:
            return {"code": 1}

    def __update_userrss_task(self, data):
        """
        新增或修改自定义订阅
        """
        uses = data.get("uses")
        params = {
            "id": data.get("id"),
            "name": data.get("name"),
            "address": data.get("address"),
            "parser": data.get("parser"),
            "interval": data.get("interval"),
            "uses": uses,
            "include": data.get("include"),
            "exclude": data.get("exclude"),
            "filter_rule": data.get("rule"),
            "state": data.get("state"),
            "save_path": data.get("save_path"),
            "download_setting": data.get("download_setting"),
        }
        if uses == "D":
            params.update({
                "recognization": data.get("recognization")
            })
        elif uses == "R":
            params.update({
                "over_edition": data.get("over_edition"),
                "sites": data.get("sites"),
                "filter_args": {
                    "restype": data.get("restype"),
                    "pix": data.get("pix"),
                    "team": data.get("team")
                }
            })
        else:
            return {"code": 1}
        if self.dbhelper.update_userrss_task(params):
            RssChecker().init_config()
            return {"code": 0}
        else:
            return {"code": 1}

    @staticmethod
    def __get_rssparser(data):
        """
        获取订阅解析器详情
        """
        pid = data.get("id")
        return {"code": 0, "detail": RssChecker().get_userrss_parser(pid=pid)}

    def __delete_rssparser(self, data):
        """
        删除订阅解析器
        """
        if self.dbhelper.delete_userrss_parser(data.get("id")):
            RssChecker().init_config()
            return {"code": 0}
        else:
            return {"code": 1}

    def __update_rssparser(self, data):
        """
        新增或更新订阅解析器
        """
        params = {
            "id": data.get("id"),
            "name": data.get("name"),
            "type": data.get("type"),
            "format": data.get("format"),
            "params": data.get("params")
        }
        if self.dbhelper.update_userrss_parser(params):
            RssChecker().init_config()
            return {"code": 0}
        else:
            return {"code": 1}

    @staticmethod
    def __run_userrss(data):
        # 业务层区分执行失败与正常空结果，任务中心直接保存真实终态。
        return RssChecker().check_task_rss(data.get("id"))

    @staticmethod
    def __run_brushtask(data):
        return BrushTask().check_task_rss(data.get("id"))

    @staticmethod
    def __list_site_resources(data):
        resources = Indexer().list_builtin_resources(index_id=data.get("id"),
                                                     page=data.get("page"),
                                                     keyword=data.get("keyword"))
        if not resources:
            return {"code": 1, "msg": "获取站点资源出现错误，无法连接到站点！"}
        else:
            return {"code": 0, "data": resources}

    @staticmethod
    def __list_rss_articles(data):
        uses = RssChecker().get_rsstask_info(taskid=data.get("id")).get("uses")
        articles = RssChecker().get_rss_articles(data.get("id"))
        count = len(articles)
        if articles:
            return {"code": 0, "data": articles, "count": count, "uses": uses}
        else:
            return {"code": 1, "msg": "未获取到报文"}

    def __rss_article_test(self, data):
        taskid = data.get("taskid")
        title = data.get("title")
        if not taskid:
            return {"code": -1}
        if not title:
            return {"code": -1}
        media_info, match_flag, exist_flag = RssChecker(
        ).test_rss_articles(taskid=taskid, title=title, year=data.get("year"), mtype=data.get("type"))
        if not media_info:
            return {"code": 0, "data": {"name": "无法识别"}}
        media_dict = self.mediainfo_dict(media_info)
        media_dict.update({"match_flag": match_flag, "exist_flag": exist_flag})
        return {"code": 0, "data": media_dict}

    def __list_rss_history(self, data):
        downloads = []
        historys = self.dbhelper.get_userrss_task_history(data.get("id"))
        count = len(historys)
        for history in historys:
            params = {
                "title": history.TITLE,
                "downloader": history.DOWNLOADER,
                "date": history.DATE
            }
            downloads.append(params)
        if downloads:
            return {"code": 0, "data": downloads, "count": count}
        else:
            return {"code": 1, "msg": "无下载记录"}

    @staticmethod
    def __rss_articles_check(data):
        if not data.get("articles"):
            return {"code": 2}
        res = RssChecker().check_rss_articles(
            flag=data.get("flag"), articles=data.get("articles"))
        if res:
            return {"code": 0}
        else:
            return {"code": 1}

    @staticmethod
    def __rss_articles_download(data):
        if not data.get("articles"):
            return {"code": 2, "msg": "未选择需要下载的报文"}
        res, message = RssChecker().download_rss_articles(
            taskid=data.get("taskid"), articles=data.get("articles"))
        if res:
            return {"code": 0}
        else:
            return {"code": 1, "msg": message}

    def __add_custom_word_group(self, data):
        try:
            tmdb_id = data.get("tmdb_id")
            tmdb_type = data.get("tmdb_type")
            if tmdb_type == "tv":
                if not self.dbhelper.is_custom_word_group_existed(tmdbid=tmdb_id, gtype=2):
                    tmdb_info = Media().get_tmdb_info(mtype=MediaType.TV, tmdbid=tmdb_id)
                    if not tmdb_info:
                        return {"code": 1, "msg": "添加失败，无法查询到TMDB信息"}
                    self.dbhelper.insert_custom_word_groups(title=tmdb_info.get("name"),
                                                            year=tmdb_info.get(
                                                                "first_air_date")[0:4],
                                                            gtype=2,
                                                            tmdbid=tmdb_id,
                                                            season_count=tmdb_info.get("number_of_seasons"))
                    return {"code": 0, "msg": ""}
                else:
                    return {"code": 1, "msg": "识别词组（TMDB ID）已存在"}
            elif tmdb_type == "movie":
                if not self.dbhelper.is_custom_word_group_existed(tmdbid=tmdb_id, gtype=1):
                    tmdb_info = Media().get_tmdb_info(mtype=MediaType.MOVIE, tmdbid=tmdb_id)
                    if not tmdb_info:
                        return {"code": 1, "msg": "添加失败，无法查询到TMDB信息"}
                    self.dbhelper.insert_custom_word_groups(title=tmdb_info.get("title"),
                                                            year=tmdb_info.get(
                                                                "release_date")[0:4],
                                                            gtype=1,
                                                            tmdbid=tmdb_id,
                                                            season_count=0)
                    return {"code": 0, "msg": ""}
                else:
                    return {"code": 1, "msg": "识别词组（TMDB ID）已存在"}
            else:
                return {"code": 1, "msg": "无法识别媒体类型"}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": str(e)}

    def __delete_custom_word_group(self, data):
        try:
            gid = data.get("gid")
            self.dbhelper.delete_custom_word_group(gid=gid)
            WordsHelper().init_config()
            return {"code": 0, "msg": ""}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": str(e)}

    def __add_or_edit_custom_word(self, data):
        try:
            wid = data.get("id")
            gid = data.get("gid")
            group_type = data.get("group_type")
            replaced = data.get("new_replaced")
            replace = data.get("new_replace")
            front = data.get("new_front")
            back = data.get("new_back")
            offset = data.get("new_offset")
            whelp = data.get("new_help")
            wtype = str(data.get("type"))
            if wtype not in ("1", "2", "3", "4"):
                return {"code": 1, "msg": "识别词类型无效"}
            season = data.get("season")
            enabled = data.get("enabled")
            regex = data.get("regex")
            # 集数偏移格式检查
            if wtype in ["3", "4"]:
                try:
                    parse_episode_offset(offset)
                except ValueError:
                    return {"code": 1, "msg": "偏移集数格式有误"}
            if wid:
                self.dbhelper.delete_custom_word(wid=wid)
            # 电影
            if group_type == "1":
                season = -2
            # 屏蔽
            if wtype == "1":
                if not self.dbhelper.is_custom_words_existed(replaced=replaced):
                    self.dbhelper.insert_custom_word(replaced=replaced,
                                                     replace="",
                                                     front="",
                                                     back="",
                                                     offset="",
                                                     wtype=wtype,
                                                     gid=gid,
                                                     season=season,
                                                     enabled=enabled,
                                                     regex=regex,
                                                     whelp=whelp if whelp else "")
                    WordsHelper().init_config()
                    return {"code": 0, "msg": ""}
                else:
                    return {"code": 1, "msg": "识别词已存在\n（被替换词：%s）" % replaced}
            # 替换
            elif wtype == "2":
                if not self.dbhelper.is_custom_words_existed(replaced=replaced):
                    self.dbhelper.insert_custom_word(replaced=replaced,
                                                     replace=replace,
                                                     front="",
                                                     back="",
                                                     offset="",
                                                     wtype=wtype,
                                                     gid=gid,
                                                     season=season,
                                                     enabled=enabled,
                                                     regex=regex,
                                                     whelp=whelp if whelp else "")
                    WordsHelper().init_config()
                    return {"code": 0, "msg": ""}
                else:
                    return {"code": 1, "msg": "识别词已存在\n（被替换词：%s）" % replaced}
            # 集偏移
            elif wtype == "4":
                if not self.dbhelper.is_custom_words_existed(front=front, back=back):
                    self.dbhelper.insert_custom_word(replaced="",
                                                     replace="",
                                                     front=front,
                                                     back=back,
                                                     offset=offset,
                                                     wtype=wtype,
                                                     gid=gid,
                                                     season=season,
                                                     enabled=enabled,
                                                     regex=regex,
                                                     whelp=whelp if whelp else "")
                    WordsHelper().init_config()
                    return {"code": 0, "msg": ""}
                else:
                    return {"code": 1, "msg": "识别词已存在\n（前后定位词：%s@%s）" % (front, back)}
            # 替换+集偏移
            elif wtype == "3":
                if not self.dbhelper.is_custom_words_existed(replaced=replaced):
                    self.dbhelper.insert_custom_word(replaced=replaced,
                                                     replace=replace,
                                                     front=front,
                                                     back=back,
                                                     offset=offset,
                                                     wtype=wtype,
                                                     gid=gid,
                                                     season=season,
                                                     enabled=enabled,
                                                     regex=regex,
                                                     whelp=whelp if whelp else "")
                    WordsHelper().init_config()
                    return {"code": 0, "msg": ""}
                else:
                    return {"code": 1, "msg": "识别词已存在\n（被替换词：%s）" % replaced}
            else:
                return {"code": 1, "msg": ""}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": str(e)}

    def __get_custom_word(self, data):
        try:
            wid = data.get("wid")
            word_info = self.dbhelper.get_custom_words(wid=wid)
            if word_info:
                word_info = word_info[0]
                word = {"id": word_info.ID,
                        "replaced": word_info.REPLACED,
                        "replace": word_info.REPLACE,
                        "front": word_info.FRONT,
                        "back": word_info.BACK,
                        "offset": word_info.OFFSET,
                        "type": word_info.TYPE,
                        "group_id": word_info.GROUP_ID,
                        "season": word_info.SEASON,
                        "enabled": word_info.ENABLED,
                        "regex": word_info.REGEX,
                        "help": word_info.HELP, }
            else:
                word = {}
            return {"code": 0, "data": word}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": "查询识别词失败"}

    def __delete_custom_word(self, data):
        try:
            wid = data.get("id")
            self.dbhelper.delete_custom_word(wid)
            WordsHelper().init_config()
            return {"code": 0, "msg": ""}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": str(e)}

    def __check_custom_words(self, data):
        try:
            flag_dict = {"enable": 1, "disable": 0}
            ids_info = data.get("ids_info")
            enabled = flag_dict.get(data.get("flag"))
            ids = [id_info.split("_")[1] for id_info in ids_info]
            for wid in ids:
                self.dbhelper.check_custom_word(wid=wid, enabled=enabled)
            WordsHelper().init_config()
            return {"code": 0, "msg": ""}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": "识别词状态设置失败"}

    def __export_custom_words(self, data):
        try:
            note = data.get("note")
            ids_info = data.get("ids_info").split("@")
            group_ids = []
            word_ids = []
            for id_info in ids_info:
                wid = id_info.split("_")
                group_ids.append(wid[0])
                word_ids.append(wid[1])
            export_dict = {}
            for group_id in group_ids:
                if group_id == "-1":
                    export_dict["-1"] = {"id": -1,
                                         "title": "通用",
                                         "type": 1,
                                         "words": {}, }
                else:
                    group_info = self.dbhelper.get_custom_word_groups(
                        gid=group_id)
                    if group_info:
                        group_info = group_info[0]
                        export_dict[str(group_info.ID)] = {"id": group_info.ID,
                                                           "title": group_info.TITLE,
                                                           "year": group_info.YEAR,
                                                           "type": group_info.TYPE,
                                                           "tmdbid": group_info.TMDBID,
                                                           "season_count": group_info.SEASON_COUNT,
                                                           "words": {}, }
            for word_id in word_ids:
                word_info = self.dbhelper.get_custom_words(wid=word_id)
                if word_info:
                    word_info = word_info[0]
                    export_dict[str(word_info.GROUP_ID)]["words"][str(word_info.ID)] = {"id": word_info.ID,
                                                                                        "replaced": word_info.REPLACED,
                                                                                        "replace": word_info.REPLACE,
                                                                                        "front": word_info.FRONT,
                                                                                        "back": word_info.BACK,
                                                                                        "offset": word_info.OFFSET,
                                                                                        "type": word_info.TYPE,
                                                                                        "season": word_info.SEASON,
                                                                                        "regex": word_info.REGEX,
                                                                                        "help": word_info.HELP, }
            export_string = json.dumps(export_dict) + "@@@@@@" + str(note)
            string = base64.b64encode(
                export_string.encode("utf-8")).decode('utf-8')
            return {"code": 0, "string": string}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": str(e)}

    @staticmethod
    def __analyse_import_custom_words_code(data):
        try:
            import_code = data.get('import_code')
            string = base64.b64decode(import_code.encode(
                "utf-8")).decode('utf-8').split("@@@@@@")
            note_string = string[1]
            import_dict = json.loads(string[0])
            groups = []
            for group in import_dict.values():
                wid = group.get('id')
                title = group.get("title")
                year = group.get("year")
                wtype = group.get("type")
                tmdbid = group.get("tmdbid")
                season_count = group.get("season_count") or ""
                words = group.get("words")
                if tmdbid:
                    link = "https://www.themoviedb.org/%s/%s" % (
                        "movie" if int(wtype) == 1 else "tv", tmdbid)
                else:
                    link = ""
                groups.append({"id": wid,
                               "name": "%s（%s）" % (title, year) if year else title,
                               "link": link,
                               "type": wtype,
                               "seasons": season_count,
                               "words": words})
            return {"code": 0, "groups": groups, "note_string": note_string}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": str(e)}

    def __import_custom_words(self, data):
        try:
            import_code = data.get('import_code')
            ids_info = data.get('ids_info')
            string = base64.b64decode(import_code.encode(
                "utf-8")).decode('utf-8').split("@@@@@@")
            import_dict = json.loads(string[0])
            # Validate every selected offset before any group/word is inserted.
            for id_info in ids_info:
                group_id, word_id = id_info.split("_")
                word = import_dict[group_id]["words"][word_id]
                if int(word.get("type")) in (3, 4):
                    parse_episode_offset(word.get("offset"))
            import_group_ids = [id_info.split("_")[0] for id_info in ids_info]
            group_id_dict = {}
            for import_group_id in import_group_ids:
                import_group_info = import_dict.get(import_group_id)
                if int(import_group_info.get("id")) == -1:
                    group_id_dict["-1"] = -1
                    continue
                title = import_group_info.get("title")
                year = import_group_info.get("year")
                gtype = import_group_info.get("type")
                tmdbid = import_group_info.get("tmdbid")
                season_count = import_group_info.get("season_count")
                if not self.dbhelper.is_custom_word_group_existed(tmdbid=tmdbid, gtype=gtype):
                    self.dbhelper.insert_custom_word_groups(title=title,
                                                            year=year,
                                                            gtype=gtype,
                                                            tmdbid=tmdbid,
                                                            season_count=season_count)
                group_info = self.dbhelper.get_custom_word_groups(
                    tmdbid=tmdbid, gtype=gtype)
                if group_info:
                    group_id_dict[import_group_id] = group_info[0].ID
            for id_info in ids_info:
                id_info = id_info.split('_')
                import_group_id = id_info[0]
                import_word_id = id_info[1]
                import_word_info = import_dict.get(
                    import_group_id).get("words").get(import_word_id)
                gid = group_id_dict.get(import_group_id)
                replaced = import_word_info.get("replaced")
                replace = import_word_info.get("replace")
                front = import_word_info.get("front")
                back = import_word_info.get("back")
                offset = import_word_info.get("offset")
                whelp = import_word_info.get("help")
                wtype = int(import_word_info.get("type"))
                season = import_word_info.get("season")
                regex = import_word_info.get("regex")
                # 屏蔽, 替换, 替换+集偏移
                if wtype in [1, 2, 3]:
                    if self.dbhelper.is_custom_words_existed(replaced=replaced):
                        return {"code": 1, "msg": "识别词已存在\n（被替换词：%s）" % replaced}
                # 集偏移
                elif wtype == 4:
                    if self.dbhelper.is_custom_words_existed(front=front, back=back):
                        return {"code": 1, "msg": "识别词已存在\n（前后定位词：%s@%s）" % (front, back)}
                self.dbhelper.insert_custom_word(replaced=replaced,
                                                 replace=replace,
                                                 front=front,
                                                 back=back,
                                                 offset=offset,
                                                 wtype=wtype,
                                                 gid=gid,
                                                 season=season,
                                                 enabled=1,
                                                 regex=regex,
                                                 whelp=whelp if whelp else "")
            WordsHelper().init_config()
            return {"code": 0, "msg": ""}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1, "msg": str(e)}

    @staticmethod
    def __get_categories(data):
        if data.get("type") == "电影":
            categories = Category().get_movie_categorys()
        elif data.get("type") == "电视剧":
            categories = Category().get_tv_categorys()
        else:
            categories = Category().get_anime_categorys()
        return {"code": 0, "category": list(categories), "id": data.get("id"), "value": data.get("value")}

    def __delete_rss_history(self, data):
        rssid = data.get("rssid")
        self.dbhelper.delete_rss_history(rssid=rssid)
        return {"code": 0}

    def __re_rss_history(self, data):
        rssid = data.get("rssid")
        rtype = data.get("type")
        rssinfo = self.dbhelper.get_rss_history(rtype=rtype, rid=rssid)
        if rssinfo:
            if rtype == "MOV":
                mtype = MediaType.MOVIE
            else:
                mtype = MediaType.TV
            if rssinfo[0].SEASON:
                season = int(str(rssinfo[0].SEASON).replace("S", ""))
            else:
                season = None
            code, msg, _ = Subscribe().add_rss_subscribe(mtype=mtype,
                                                         name=rssinfo[0].NAME,
                                                         year=rssinfo[0].YEAR,
                                                         season=season,
                                                         mediaid=rssinfo[0].TMDBID,
                                                         total_ep=rssinfo[0].TOTAL,
                                                         current_ep=rssinfo[0].START)
            return {"code": code, "msg": msg}
        else:
            return {"code": 1, "msg": "订阅历史记录不存在"}

    def __share_filtergroup(self, data):
        gid = data.get("id")
        group_info = self.dbhelper.get_config_filter_group(gid=gid)
        if not group_info:
            return {"code": 1, "msg": "规则组不存在"}
        group_rules = self.dbhelper.get_config_filter_rule(groupid=gid)
        if not group_rules:
            return {"code": 1, "msg": "规则组没有对应规则"}
        rules = []
        for rule in group_rules:
            rules.append({
                "name": rule.ROLE_NAME,
                "pri": rule.PRIORITY,
                "include": rule.INCLUDE,
                "exclude": rule.EXCLUDE,
                "size": rule.SIZE_LIMIT,
                "free": rule.NOTE
            })
        rule_json = {
            "name": group_info[0].GROUP_NAME,
            "rules": rules
        }
        json_string = base64.b64encode(json.dumps(
            rule_json).encode("utf-8")).decode('utf-8')
        return {"code": 0, "string": json_string}

    def __import_filtergroup(self, data):
        content = data.get("content")
        try:
            json_str = base64.b64decode(
                str(content).encode("utf-8")).decode('utf-8')
            json_obj = json.loads(json_str)
            if json_obj:
                if not json_obj.get("name"):
                    return {"code": 1, "msg": "数据格式不正确"}
                self.dbhelper.add_filter_group(name=json_obj.get("name"))
                group_id = self.dbhelper.get_filter_groupid_by_name(
                    json_obj.get("name"))
                if not group_id:
                    return {"code": 1, "msg": "数据内容不正确"}
                if json_obj.get("rules"):
                    for rule in json_obj.get("rules"):
                        self.dbhelper.insert_filter_rule(item={
                            "group": group_id,
                            "name": rule.get("name"),
                            "pri": rule.get("pri"),
                            "include": rule.get("include"),
                            "exclude": rule.get("exclude"),
                            "size": rule.get("size"),
                            "free": rule.get("free")
                        })
                Filter().init_config()
            return {"code": 0, "msg": ""}
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            return {"code": 1, "msg": "数据格式不正确，%s" % str(err)}

    @staticmethod
    def get_library_spacesize(data=None):
        """
        查询媒体库存储空间
        """
        # 磁盘空间
        UsedPercent = 0
        TotalSpaceList = []
        media = Config().get_config('media')
        if media:
            # 电影目录
            movie_paths = media.get('movie_path')
            if not isinstance(movie_paths, list):
                movie_paths = [movie_paths]
            movie_used, movie_total = 0, 0
            for movie_path in movie_paths:
                if not movie_path:
                    continue
                used, total = SystemUtils.get_used_of_partition(movie_path)
                if "%s-%s" % (used, total) not in TotalSpaceList:
                    TotalSpaceList.append("%s-%s" % (used, total))
                    movie_used += used
                    movie_total += total
            # 电视目录
            tv_paths = media.get('tv_path')
            if not isinstance(tv_paths, list):
                tv_paths = [tv_paths]
            tv_used, tv_total = 0, 0
            for tv_path in tv_paths:
                if not tv_path:
                    continue
                used, total = SystemUtils.get_used_of_partition(tv_path)
                if "%s-%s" % (used, total) not in TotalSpaceList:
                    TotalSpaceList.append("%s-%s" % (used, total))
                    tv_used += used
                    tv_total += total
            # 动漫目录
            anime_paths = media.get('anime_path')
            if not isinstance(anime_paths, list):
                anime_paths = [anime_paths]
            anime_used, anime_total = 0, 0
            for anime_path in anime_paths:
                if not anime_path:
                    continue
                used, total = SystemUtils.get_used_of_partition(anime_path)
                if "%s-%s" % (used, total) not in TotalSpaceList:
                    TotalSpaceList.append("%s-%s" % (used, total))
                    anime_used += used
                    anime_total += total
            # 总空间
            TotalSpaceAry = []
            if movie_total not in TotalSpaceAry:
                TotalSpaceAry.append(movie_total)
            if tv_total not in TotalSpaceAry:
                TotalSpaceAry.append(tv_total)
            if anime_total not in TotalSpaceAry:
                TotalSpaceAry.append(anime_total)
            TotalSpace = sum(TotalSpaceAry)
            # 已使用空间
            UsedSapceAry = []
            if movie_used not in UsedSapceAry:
                UsedSapceAry.append(movie_used)
            if tv_used not in UsedSapceAry:
                UsedSapceAry.append(tv_used)
            if anime_used not in UsedSapceAry:
                UsedSapceAry.append(anime_used)
            UsedSapce = sum(UsedSapceAry)
            # 电影电视使用百分比格式化
            if TotalSpace:
                UsedPercent = "%0.1f" % ((UsedSapce / TotalSpace) * 100)
            # 总剩余空间 格式化
            FreeSpace = "{:,} TB".format(
                round((TotalSpace - UsedSapce) / 1024 / 1024 / 1024 / 1024, 2))
            # 总使用空间 格式化
            UsedSapce = "{:,} TB".format(
                round(UsedSapce / 1024 / 1024 / 1024 / 1024, 2))
            # 总空间 格式化
            TotalSpace = "{:,} TB".format(
                round(TotalSpace / 1024 / 1024 / 1024 / 1024, 2))

            return {"code": 0,
                    "UsedPercent": UsedPercent,
                    "FreeSpace": FreeSpace,
                    "UsedSapce": UsedSapce,
                    "TotalSpace": TotalSpace}

    def get_transfer_statistics(self, data=None):
        """
        查询转移历史统计数据
        """
        MovieChartLabels = []
        MovieNums = []
        TvChartData = {}
        TvNums = []
        AnimeNums = []
        for statistic in self.dbhelper.get_transfer_statistics():
            if statistic[0] == "电影":
                MovieChartLabels.append(statistic[1])
                MovieNums.append(statistic[2])
            else:
                if not TvChartData.get(statistic[1]):
                    TvChartData[statistic[1]] = {"tv": 0, "anime": 0}
                if statistic[0] == "电视剧":
                    TvChartData[statistic[1]]["tv"] += statistic[2]
                elif statistic[0] == "动漫":
                    TvChartData[statistic[1]]["anime"] += statistic[2]
        TvChartLabels = list(TvChartData)
        for tv_data in TvChartData.values():
            TvNums.append(tv_data.get("tv"))
            AnimeNums.append(tv_data.get("anime"))

        return {
            "code": 0,
            "MovieChartLabels": MovieChartLabels,
            "MovieNums": MovieNums,
            "TvChartLabels": TvChartLabels,
            "TvNums": TvNums,
            "AnimeNums": AnimeNums
        }

    @staticmethod
    def get_library_mediacount(data=None):
        """
        查询媒体库统计数据
        """
        MediaServerClient = MediaServer()
        media_counts = MediaServerClient.get_medias_count()
        UserCount = MediaServerClient.get_user_count()
        if media_counts:
            return {
                "code": 0,
                "Movie": "{:,}".format(media_counts.get('MovieCount')),
                "Series": "{:,}".format(media_counts.get('SeriesCount')),
                "Episodes": "{:,}".format(media_counts.get('EpisodeCount')) if media_counts.get(
                    'EpisodeCount') else "",
                "Music": "{:,}".format(media_counts.get('SongCount')),
                "User": UserCount
            }
        else:
            return {"code": -1, "msg": "媒体库服务器连接失败"}

    @staticmethod
    def get_library_playhistory(data=None):
        """
        查询媒体库播放记录
        """
        return {"code": 0, "result": MediaServer().get_activity_log(30)}

    def get_search_result(self, data=None):
        """
        查询所有搜索结果
        """
        SearchResults = {}
        search_query = ''
        search_message = ''
        source_labels = {}
        if has_request_context():
            from app.helper.search_sessions import SearchSessions, unpack_media
            sid = (data or {}).get('search_id') or request.args.get('search_id') or session.get('search_id')
            res = []
            # Older message channels still link to the legacy table explicitly;
            # native web/Telegram sessions never write to that shared table.
            legacy = request.args.get('legacy') == '1'
            if not sid and not legacy and (getattr(g, 'api_user', None) or getattr(g, 'api_key_authenticated', False)):
                # Stateless API clients used to ask for the latest result without
                # a search_id or cookie. Keep that lookup within the caller's namespace.
                sid = SearchSessions().latest_web_search(self._search_owner())
            elif legacy or not sid:
                res = self.dbhelper.get_search_results()
                sid = None
            if sid:
                try:
                    owner = self._search_owner()
                    record = SearchSessions().owned(sid, owner, owner)
                    if record['channel'] == 'web':
                        ids = list(record['results'])
                        # 片名和终态提示来自同一份已核验归属的快照，切换标签页后仍与结果对应。
                        search_query = record['query']
                        search_message = record.get('source_warning', '')
                        if record['state'] in ('failed', 'interrupted'):
                            search_message = record['message']
                        res = self.dbhelper.make_search_results(
                            [unpack_media(record['results'][rid]) for rid in ids],
                            title=record['query'], ident_flag=record.get('ident_flag', True))
                        # 旧站点可能与内建来源同名。区分筛选标签，但向下载器传原始站点名称。
                        for data in record['results'].values():
                            source_labels.setdefault(data.get('site'), set()).add(data.get('search_source_id'))
                        for row, rid in zip(res, ids):
                            row.ID = sid + ':' + rid
                            row.search_source_id = record['results'][rid].get('search_source_id')
                except ValueError:
                    pass
        else:
            res = self.dbhelper.get_search_results()
        total = len(res)
        for item in res:
            # 质量(来源、效果)、分辨率
            if item.RES_TYPE:
                try:
                    res_mix = json.loads(item.RES_TYPE)
                except Exception as err:
                    ExceptionUtils.exception_traceback(err)
                    continue
                respix = res_mix.get("respix") or ""
                video_encode = res_mix.get("video_encode") or ""
                restype = res_mix.get("restype") or ""
                reseffect = res_mix.get("reseffect") or ""
            else:
                restype = ""
                respix = ""
                reseffect = ""
                video_encode = ""
            # 分组标识 (来源，分辨率)
            group_key = re.sub(r"[-.\s@|]", "", f"{respix}_{restype}").lower()
            # 分组信息
            group_info = {
                "respix": respix,
                "restype": restype,
            }
            # 种子唯一标识 （大小，质量(来源、效果)，制作组组成）
            unique_key = re.sub(r"[-.\s@|]", "",
                                f"{respix}_{restype}_{video_encode}_{reseffect}_{item.SIZE}_{item.OTHERINFO}").lower()
            # 标识信息
            unique_info = {
                "video_encode": video_encode,
                "size": item.SIZE,
                "reseffect": reseffect,
                "releasegroup": item.OTHERINFO
            }
            # 结果
            title_string = f"{item.TITLE}"
            if item.YEAR:
                title_string = f"{title_string} ({item.YEAR})"
            # 电视剧季集标识
            mtype = item.TYPE or ""
            SE_key = item.ES_STRING if item.ES_STRING and mtype != "MOV" else "MOV"
            media_type = {"MOV": "电影", "TV": "电视剧", "ANI": "动漫"}.get(mtype)
            # 种子信息
            source_id = getattr(item, 'search_source_id', None)
            site_label = item.SITE
            if source_id and len(source_labels.get(site_label, ())) > 1:
                site_label = f"{site_label} ({source_id[:8]})"
            torrent_item = {
                "id": item.ID,
                "seeders": item.SEEDERS,
                "enclosure": item.ENCLOSURE,
                "site": item.SITE,
                "site_label": site_label,
                "source_id": source_id,
                "torrent_name": item.TORRENT_NAME,
                "description": item.DESCRIPTION,
                "pageurl": item.PAGEURL,
                "uploadvalue": item.UPLOAD_VOLUME_FACTOR,
                "downloadvalue": item.DOWNLOAD_VOLUME_FACTOR,
                "size": item.SIZE,
                "respix": respix,
                "restype": restype,
                "reseffect": reseffect,
                "releasegroup": item.OTHERINFO,
                "video_encode": video_encode
            }
            # 促销
            free_item = {
                "value": f"{item.UPLOAD_VOLUME_FACTOR} {item.DOWNLOAD_VOLUME_FACTOR}",
                "name": MetaBase.get_free_string(item.UPLOAD_VOLUME_FACTOR, item.DOWNLOAD_VOLUME_FACTOR)
            }
            # 季
            filter_season = SE_key.split()[0] if SE_key and SE_key not in [
                "MOV", "TV"] else None
            # 合并搜索结果
            if SearchResults.get(title_string):
                # 种子列表
                result_item = SearchResults[title_string]
                torrent_dict = SearchResults[title_string].get("torrent_dict")
                SE_dict = torrent_dict.get(SE_key)
                if SE_dict:
                    group = SE_dict.get(group_key)
                    if group:
                        unique = group.get("group_torrents").get(unique_key)
                        if unique:
                            unique["torrent_list"].append(torrent_item)
                            group["group_total"] += 1
                        else:
                            group["group_total"] += 1
                            group.get("group_torrents")[unique_key] = {
                                "unique_info": unique_info,
                                "torrent_list": [torrent_item]
                            }
                    else:
                        SE_dict[group_key] = {
                            "group_info": group_info,
                            "group_total": 1,
                            "group_torrents": {
                                unique_key: {
                                    "unique_info": unique_info,
                                    "torrent_list": [torrent_item]
                                }
                            }
                        }
                else:
                    torrent_dict[SE_key] = {
                        group_key: {
                            "group_info": group_info,
                            "group_total": 1,
                            "group_torrents": {
                                unique_key: {
                                    "unique_info": unique_info,
                                    "torrent_list": [torrent_item]
                                }
                            }
                        }
                    }
                # 过滤条件
                torrent_filter = dict(result_item.get("filter"))
                if free_item not in torrent_filter.get("free"):
                    torrent_filter["free"].append(free_item)
                if site_label not in torrent_filter.get("site"):
                    torrent_filter["site"].append(site_label)
                if video_encode \
                        and video_encode not in torrent_filter.get("video"):
                    torrent_filter["video"].append(video_encode)
                if filter_season \
                        and filter_season not in torrent_filter.get("season"):
                    torrent_filter["season"].append(filter_season)
            else:
                # 是否已存在
                if item.TMDBID:
                    exist_flag = MediaServer().check_item_exists(
                        title=item.TITLE, year=item.YEAR, tmdbid=item.TMDBID)
                else:
                    exist_flag = False
                SearchResults[title_string] = {
                    # DOM/CSS identifiers must not contain the download ID's colon.
                    "key": str(item.ID).replace(':', '_'),
                    "title": item.TITLE,
                    "year": item.YEAR,
                    "type_key": mtype,
                    "image": item.IMAGE,
                    "type": media_type,
                    "vote": item.VOTE,
                    "tmdbid": item.TMDBID,
                    "backdrop": item.IMAGE,
                    "poster": item.POSTER,
                    "overview": item.OVERVIEW,
                    "exist": exist_flag,
                    "torrent_dict": {
                        SE_key: {
                            group_key: {
                                "group_info": group_info,
                                "group_total": 1,
                                "group_torrents": {
                                    unique_key: {
                                        "unique_info": unique_info,
                                        "torrent_list": [torrent_item]
                                    }
                                }
                            }
                        }
                    },
                    "filter": {
                        "site": [site_label],
                        "free": [free_item],
                        "video": [video_encode] if video_encode else [],
                        "season": [filter_season] if filter_season else []
                    }
                }

        # 提升整季的顺序到顶层
        def se_sort(k):
            k = re.sub(r" +|(?<=s\d)\D*?(?=e)|(?<=s\d\d)\D*?(?=e)",
                       " ", k[0], flags=re.I).split()
            return (k[0], k[1]) if len(k) > 1 else ("Z" + k[0], "ZZZ")

        # 开始排序季集顺序
        for title, item in SearchResults.items():
            # 排序筛选器 季
            item["filter"]["season"].sort(reverse=True)
            # 排序种子列 集
            item["torrent_dict"] = sorted(item["torrent_dict"].items(),
                                          key=se_sort,
                                          reverse=True)
        return {"code": 0, "total": total, "result": SearchResults,
                "query": search_query, "search_message": search_message}

    @staticmethod
    def search_media_infos(data):
        """
        根据关键字搜索相似词条
        """
        SearchWord = data.get("keyword")
        if not SearchWord:
            return []
        SearchSourceType = data.get("searchtype")
        medias = WebUtils.search_media_infos(keyword=SearchWord,
                                             source=SearchSourceType)

        return {"code": 0, "result": [media.to_dict() for media in medias]}

    @staticmethod
    def get_movie_rss_list(data=None):
        """
        查询所有电影订阅
        """
        return {"code": 0, "result": Subscribe().get_subscribe_movies()}

    @staticmethod
    def get_tv_rss_list(data=None):
        """
        查询所有电视剧订阅
        """
        return {"code": 0, "result": Subscribe().get_subscribe_tvs()}

    def get_rss_history(self, data):
        """
        查询所有订阅历史
        """
        mtype = data.get("type")
        return {"code": 0, "result": [rec.as_dict() for rec in self.dbhelper.get_rss_history(rtype=mtype)]}

    @staticmethod
    def get_downloading(data=None):
        """
        查询正在下载的任务
        """
        torrents = Downloader().get_downloading_progress()
        MediaHander = Media()
        for torrent in torrents:
            # 识别
            name = torrent.get("name")
            media_info = MediaHander.get_media_info(title=name)
            if not media_info:
                torrent.update({
                    "title": name,
                    "image": ""
                })
                continue
            if not media_info.tmdb_info:
                year = media_info.year
                if year:
                    title = "%s (%s) %s" % (media_info.get_name(),
                                            year, media_info.get_season_episode_string())
                else:
                    title = "%s %s" % (media_info.get_name(),
                                       media_info.get_season_episode_string())
            else:
                title = "%s %s" % (media_info.get_title_string(
                ), media_info.get_season_episode_string())
            poster_path = media_info.get_poster_image()
            torrent.update({
                "title": title,
                "image": poster_path or ""
            })
        return {"code": 0, "result": torrents}

    def get_transfer_history(self, data):
        """
        查询媒体整理历史记录
        """
        PageNum = data.get("pagenum")
        if not PageNum:
            PageNum = 30
        SearchStr = data.get("keyword")
        CurrentPage = data.get("page")
        if not CurrentPage:
            CurrentPage = 1
        else:
            CurrentPage = int(CurrentPage)
        totalCount, historys = self.dbhelper.get_transfer_history(
            SearchStr, CurrentPage, PageNum)
        historys_list = []
        for history in historys:
            history = history.as_dict()
            sync_mode = history.get("MODE")
            rmt_mode = ModuleConf.get_dictenum_key(
                ModuleConf.RMT_MODES, sync_mode) if sync_mode else ""
            history.update({
                "SYNC_MODE": sync_mode,
                "RMT_MODE": rmt_mode
            })
            historys_list.append(history)
        TotalPage = floor(totalCount / PageNum) + 1

        return {
            "code": 0,
            "total": totalCount,
            "result": historys_list,
            "totalPage": TotalPage,
            "pageNum": PageNum,
            "currentPage": CurrentPage
        }

    def get_unknown_list(self, data=None):
        """
        查询所有未识别记录
        """
        Items = []
        Records = self.dbhelper.get_transfer_unknown_paths()
        for rec in Records:
            if not rec.PATH:
                continue
            path = rec.PATH.replace("\\", "/") if rec.PATH else ""
            path_to = rec.DEST.replace("\\", "/") if rec.DEST else ""
            sync_mode = rec.MODE or ""
            rmt_mode = ModuleConf.get_dictenum_key(ModuleConf.RMT_MODES,
                                                   sync_mode) if sync_mode else ""
            Items.append({
                "id": rec.ID,
                "path": path,
                "to": path_to,
                "name": path,
                "sync_mode": sync_mode,
                "rmt_mode": rmt_mode,
            })

        return {"code": 0, "items": Items}

    def unidentification(self):
        """
        重新识别所有未识别记录
        """
        ItemIds = []
        Records = self.dbhelper.get_transfer_unknown_paths()
        for rec in Records:
            if not rec.PATH:
                continue
            ItemIds.append(rec.ID)

        if len(ItemIds) > 0:
            WebAction.re_identification(self, {"flag": "unidentification", "ids": ItemIds})

    def get_customwords(self, data=None):
        words = []
        words_info = self.dbhelper.get_custom_words(gid=-1)
        for word_info in words_info:
            words.append({"id": word_info.ID,
                          "replaced": word_info.REPLACED,
                          "replace": word_info.REPLACE,
                          "front": word_info.FRONT,
                          "back": word_info.BACK,
                          "offset": word_info.OFFSET,
                          "type": word_info.TYPE,
                          "group_id": word_info.GROUP_ID,
                          "season": word_info.SEASON,
                          "enabled": word_info.ENABLED,
                          "regex": word_info.REGEX,
                          "help": word_info.HELP, })
        groups = [{"id": "-1",
                   "name": "通用",
                   "link": "",
                   "type": "1",
                   "seasons": "0",
                   "words": words}]
        groups_info = self.dbhelper.get_custom_word_groups()
        for group_info in groups_info:
            gid = group_info.ID
            name = "%s (%s)" % (group_info.TITLE, group_info.YEAR)
            gtype = group_info.TYPE
            if gtype == 1:
                link = "https://www.themoviedb.org/movie/%s" % group_info.TMDBID
            else:
                link = "https://www.themoviedb.org/tv/%s" % group_info.TMDBID
            words = []
            words_info = self.dbhelper.get_custom_words(gid=gid)
            for word_info in words_info:
                words.append({"id": word_info.ID,
                              "replaced": word_info.REPLACED,
                              "replace": word_info.REPLACE,
                              "front": word_info.FRONT,
                              "back": word_info.BACK,
                              "offset": word_info.OFFSET,
                              "type": word_info.TYPE,
                              "group_id": word_info.GROUP_ID,
                              "season": word_info.SEASON,
                              "enabled": word_info.ENABLED,
                              "regex": word_info.REGEX,
                              "help": word_info.HELP, })
            groups.append({"id": gid,
                           "name": name,
                           "link": link,
                           "type": group_info.TYPE,
                           "seasons": group_info.SEASON_COUNT,
                           "words": words})
        return {
            "code": 0,
            "result": groups
        }

    def get_directorysync(self, data=None):
        """
        查询所有同步目录
        """
        sync_paths = self.dbhelper.get_config_sync_paths()
        SyncPaths = []
        if sync_paths:
            for sync_item in sync_paths:
                SyncPath = {'id': sync_item.ID,
                            'from': sync_item.SOURCE,
                            'to': sync_item.DEST or "",
                            'unknown': sync_item.UNKNOWN or "",
                            'syncmod': sync_item.MODE,
                            'syncmod_name': RmtMode[sync_item.MODE.upper()].value,
                            'rename': sync_item.RENAME,
                            'enabled': sync_item.ENABLED}
                SyncPaths.append(SyncPath)
        SyncPaths = sorted(SyncPaths, key=lambda o: o.get("from"))
        return {"code": 0, "result": SyncPaths}

    def get_users(self, data=None):
        """
        查询所有用户
        """
        user_list = self.dbhelper.get_users()
        Users = []
        for user in user_list:
            pris = str(user.PRIS).split(",")
            Users.append({"id": user.ID, "name": user.NAME, "pris": pris})
        return {"code": 0, "result": Users}

    @staticmethod
    def get_filterrules(data=None):
        """
        查询所有过滤规则
        """
        RuleGroups = Filter().get_rule_infos()
        sql_file = os.path.join(Config().get_root_path(),
                                "config", "init_filter.sql")
        with open(sql_file, "r", encoding="utf-8") as f:
            sql_list = f.read().split(';\n')
            Init_RuleGroups = []
            i = 0
            while i < len(sql_list):
                rulegroup = {}
                rulegroup_info = re.findall(
                    r"[0-9]+,'[^\"]+NULL", sql_list[i], re.I)[0].split(",")
                rulegroup['id'] = int(rulegroup_info[0])
                rulegroup['name'] = rulegroup_info[1][1:-1]
                rulegroup['rules'] = []
                rulegroup['sql'] = [sql_list[i]]
                if i + 1 < len(sql_list):
                    rules = re.findall(
                        r"[0-9]+,'[^\"]+NULL", sql_list[i + 1], re.I)[0].split("),\n (")
                    for rule in rules:
                        rule_info = {}
                        rule = rule.split(",")
                        rule_info['name'] = rule[2][1:-1]
                        rule_info['include'] = rule[4][1:-1]
                        rule_info['exclude'] = rule[5][1:-1]
                        rulegroup['rules'].append(rule_info)
                    rulegroup["sql"].append(sql_list[i + 1])
                Init_RuleGroups.append(rulegroup)
                i = i + 2
        return {
            "code": 0,
            "ruleGroups": RuleGroups,
            "initRules": Init_RuleGroups
        }

    def __update_directory(self, data):
        """
        维护媒体库目录
        """
        cfg = self.set_config_directory(Config().get_config(),
                                        data.get("oper"),
                                        data.get("key"),
                                        data.get("value"),
                                        data.get("replace_value"))
        # 保存配置
        Config().save_config(cfg)
        return {"code": 0}

    @staticmethod
    def __test_site(data):
        """
        测试站点连通性
        """
        if "keyword" in data:
            from app.indexer.client._web_source import SourceError, WebSource
            site = Sites().get_sites(siteid=data.get("id")) if str(data.get("id", "")).isdigit() else {}
            if not site or site.get("search_mode") != "web" or not site.get("web_search"):
                return {"code": -1, "msg": "请先启用网页搜索来源"}
            keyword = data["keyword"]
            if not isinstance(keyword, str) or not 1 <= len(keyword.strip()) <= 120:
                return {"code": -1, "msg": "请输入 1 至 120 个字符的片名"}
            source = None
            try:
                source = WebSource(site['search_url'], site['proxy'], site['ua'])
                results = source.search(keyword.strip(), {}, probe=True)
            except SourceError as error:
                return {"code": -1, "stage": source.stage if source else '连接', "msg": str(error)}
            return {"code": 0, "count": len(results), "msg": '；'.join(source.warnings)}

        flag, msg, times = Sites().test_connection(data.get("id"))
        code = 0 if flag else -1
        return {"code": code, "msg": msg, "time": times}

    @staticmethod
    def __get_sub_path(data):
        """
        查询下级子目录
        """
        r = []
        try:
            ft = data.get("filter") or "ALL"
            d = data.get("dir")
            if not d or d == "/":
                if SystemUtils.get_system() == OsType.WINDOWS:
                    partitions = SystemUtils.get_windows_drives()
                    if partitions:
                        dirs = [os.path.join(partition, "/")
                                for partition in partitions]
                    else:
                        dirs = [os.path.join("C:/", f)
                                for f in os.listdir("C:/")]
                else:
                    dirs = [os.path.join("/", f) for f in os.listdir("/")]
            else:
                d = os.path.normpath(unquote(d))
                if not os.path.isdir(d):
                    d = os.path.dirname(d)
                dirs = [os.path.join(d, f) for f in os.listdir(d)]
            dirs.sort()
            for ff in dirs:
                if os.path.isdir(ff):
                    if 'ONLYDIR' in ft or 'ALL' in ft:
                        r.append({
                            "path": ff.replace("\\", "/"),
                            "name": os.path.basename(ff),
                            "type": "dir",
                            "rel": os.path.dirname(ff).replace("\\", "/")
                        })
                else:
                    ext = os.path.splitext(ff)[-1][1:]
                    flag = False
                    if 'ONLYFILE' in ft or 'ALL' in ft:
                        flag = True
                    elif "MEDIAFILE" in ft and f".{str(ext).lower()}" in RMT_MEDIAEXT:
                        flag = True
                    elif "SUBFILE" in ft and f".{str(ext).lower()}" in RMT_SUBEXT:
                        flag = True
                    if flag:
                        r.append({
                            "path": ff.replace("\\", "/"),
                            "name": os.path.basename(ff),
                            "type": "file",
                            "rel": os.path.dirname(ff).replace("\\", "/"),
                            "ext": ext,
                            "size": StringUtils.str_filesize(os.path.getsize(ff))
                        })

        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {
                "code": -1,
                "message": '加载路径失败: %s' % str(e)
            }
        return {
            "code": 0,
            "count": len(r),
            "data": r
        }

    def __rename_file(self, data):
        """
        文件重命名
        """
        path = data.get("path")
        name = data.get("name")
        # Check the real parent, permitting library-file symlinks while excluding
        # directory symlink escapes. The target is always a sibling basename.
        if (not isinstance(path, str) or not isinstance(name, str) or not name
                or name in (".", "..") or any(char in name for char in ("/", "\\", "\0"))
                or os.path.isabs(name) or ntpath.splitdrive(name)[0]):
            return {"code": -1, "msg": "文件名无效"}
        media = Config().get_config("media") or {}
        roots = []
        for key in ("movie_path", "tv_path", "anime_path", "unknown_path"):
            value = media.get(key)
            if value:
                roots.extend(value if isinstance(value, list) else [value])
        for row in self.dbhelper.get_config_sync_paths():
            roots.extend(value for value in (row.SOURCE, row.DEST, row.UNKNOWN) if value)
        for row in Config().get_config("downloaddir") or []:
            if isinstance(row, dict):
                value = row.get("container_path") or row.get("save_path")
                if value:
                    roots.append(value)
        parent = os.path.realpath(os.path.dirname(os.path.abspath(path)))
        try:
            if not any(os.path.commonpath((parent, os.path.realpath(root))) == os.path.realpath(root)
                       for root in roots):
                return {"code": -1, "msg": "文件不在已配置的媒体或同步目录内"}
            target = os.path.join(parent, name)
            if os.path.lexists(target):
                return {"code": -1, "msg": "目标文件已存在"}
            # Reuse the native no-replace operation, including concurrent targets.
            rename_exclusive(os.path.join(parent, os.path.basename(path)), target)
        except (OSError, ValueError):
            return {"code": -1, "msg": "文件重命名失败"}
        return {"code": 0}

    def __delete_files(self, data):
        """
        删除文件
        """
        files = data.get("files")
        if files:
            # 删除文件
            for file in files:
                del_flag, del_msg = self.delete_media_file(filedir=os.path.dirname(file),
                                                           filename=os.path.basename(file))
                if not del_flag:
                    log.error(f"【MediaFile】{del_msg}")
                else:
                    log.info(f"【MediaFile】{del_msg}")
        return {"code": 0}

    @staticmethod
    def __download_subtitle(data):
        """
        从配置的字幕服务下载单个文件的字幕
        """
        path = data.get("path")
        name = data.get("name")
        media = Media().get_media_info(title=name)
        if not media or not media.tmdb_info:
            return {"code": -1, "msg": f"{name} 无法从TMDB查询到媒体信息"}
        if not media.imdb_id:
            media.set_tmdb_info(Media().get_tmdb_info(mtype=media.type,
                                                      tmdbid=media.tmdb_id))
        subtitle_item = [{"type": media.type,
                          "file": os.path.splitext(path)[0],
                          "file_ext": os.path.splitext(name)[-1],
                          "name": media.en_name if media.en_name else media.cn_name,
                          "title": media.title,
                          "year": media.year,
                          "season": media.begin_season,
                          "episode": media.begin_episode,
                          "bluray": False,
                          "imdbid": media.imdb_id}]
        # File-manager downloads retain the source subtitle, then resolve the
        # trusted transfer history for library naming, publication and refresh.
        from app.helper.mediafile_subtitles import MediaFileSubtitles
        success, retmsg = MediaFileSubtitles().download(
            subtitle_item[0], selected_file_id=data.get("file_id"))
        if success:
            return {"code": 0, "msg": retmsg}
        elif isinstance(retmsg, dict):
            return {
                "code": 1,
                "msg": retmsg.get("msg"),
                "candidates": retmsg.get("candidates") or []
            }
        else:
            return {"code": -1, "msg": retmsg}

    @staticmethod
    def __test_opensubtitles(data):
        """Validate OpenSubtitles credentials without consuming download quota."""
        current = ((Config().get_config("subtitle") or {}).get("opensubtitles") or {}).copy()
        for key in ("api_key", "username", "password", "languages"):
            value = data.get(key)
            if value not in (None, ""):
                current[key] = value
        client = OpenSubtitles(current)
        info, error = client.get_user_info()
        if error:
            return {"code": -1, "msg": error}
        return {
            "code": 0,
            "msg": "OpenSubtitles账户验证成功",
            "data": {
                "level": info.get("level"),
                "vip": bool(info.get("vip")),
                "allowed_downloads": info.get("allowed_downloads"),
                "downloads_count": info.get("downloads_count"),
                "remaining_downloads": info.get("remaining_downloads"),
                "reset_time": info.get("reset_time"),
                "reset_time_utc": info.get("reset_time_utc")
            }
        }

    @staticmethod
    def __get_download_setting(data):
        sid = data.get("sid")
        if sid:
            download_setting = Downloader().get_download_setting(sid=sid)
        else:
            download_setting = list(
                Downloader().get_download_setting().values())
        return {"code": 0, "data": download_setting}

    def __update_download_setting(self, data):
        sid = data.get("sid")
        name = data.get("name")
        category = data.get("category")
        tags = data.get("tags")
        content_layout = data.get("content_layout")
        is_paused = data.get("is_paused")
        upload_limit = data.get("upload_limit")
        download_limit = data.get("download_limit")
        ratio_limit = data.get("ratio_limit")
        seeding_time_limit = data.get("seeding_time_limit")
        downloader = data.get("downloader")
        self.dbhelper.update_download_setting(sid=sid,
                                              name=name,
                                              category=category,
                                              tags=tags,
                                              content_layout=content_layout,
                                              is_paused=is_paused,
                                              upload_limit=upload_limit or 0,
                                              download_limit=download_limit or 0,
                                              ratio_limit=ratio_limit or 0,
                                              seeding_time_limit=seeding_time_limit or 0,
                                              downloader=downloader)
        Downloader().init_config()
        return {"code": 0}

    def __delete_download_setting(self, data):
        sid = data.get("sid")
        self.dbhelper.delete_download_setting(sid=sid)
        Downloader().init_config()
        return {"code": 0}

    def __update_message_client(self, data):
        """
        更新消息设置
        """
        name = data.get("name")
        cid = data.get("cid")
        ctype = data.get("type")
        config = data.get("config")
        switchs = data.get("switchs")
        interactive = data.get("interactive")
        enabled = data.get("enabled")
        if not (ModuleConf.MESSAGE_CONF.get('client') or {}).get(ctype, {}).get('search_type'):
            interactive = 0
        if int(interactive or 0):
            self.__disable_same_search_type_clients(ctype=ctype, current_cid=cid)
        if cid:
            self.dbhelper.delete_message_client(cid=cid)
        self.dbhelper.insert_message_client(name=name,
                                            ctype=ctype,
                                            config=config,
                                            switchs=switchs,
                                            interactive=interactive,
                                            enabled=enabled)
        Message().init_config()
        return {"code": 0}

    def __delete_message_client(self, data):
        """
        删除消息设置
        """
        if self.dbhelper.delete_message_client(cid=data.get("cid")):
            Message().init_config()
            return {"code": 0}
        else:
            return {"code": 1}

    def __check_message_client(self, data):
        """
        维护消息设置
        """
        flag = data.get("flag")
        cid = data.get("cid")
        ctype = data.get("type")
        checked = data.get("checked")
        if flag == "interactive":
            # TG/WX只能开启一个交互
            if checked:
                if not (ModuleConf.MESSAGE_CONF.get('client') or {}).get(ctype, {}).get('search_type'):
                    self.dbhelper.check_message_client(cid=cid, interactive=0)
                    Message().init_config()
                    return {"code": 0}
                self.__disable_same_search_type_clients(ctype=ctype, current_cid=cid)
            self.dbhelper.check_message_client(cid=cid,
                                               interactive=1 if checked else 0)
            Message().init_config()
            return {"code": 0}
        elif flag == "enable":
            self.dbhelper.check_message_client(cid=cid,
                                               enabled=1 if checked else 0)
            Message().init_config()
            return {"code": 0}
        else:
            return {"code": 1}

    def __disable_same_search_type_clients(self, ctype, current_cid=None):
        """
        同一个交互渠道只保留一个入口。
        """
        clients_conf = ModuleConf.MESSAGE_CONF.get('client') or {}
        search_type = clients_conf.get(ctype, {}).get('search_type')
        if not search_type:
            self.dbhelper.check_message_client(interactive=0, ctype=ctype)
            return
        same_types = [
            client_type for client_type, client_conf in clients_conf.items()
            if client_conf.get('search_type') == search_type
        ]
        for client in self.dbhelper.get_message_client() or []:
            if client.TYPE not in same_types:
                continue
            if current_cid and str(client.ID) == str(current_cid):
                continue
            self.dbhelper.check_message_client(cid=client.ID, interactive=0)

    @staticmethod
    def __get_message_client(data):
        """
        获取消息设置
        """
        cid = data.get("cid")
        return {"code": 0, "detail": Message().get_message_client_info(cid=cid)}

    @staticmethod
    def __test_message_client(data):
        """
        测试消息设置
        """
        ctype = data.get("type")
        config = json.loads(data.get("config"))
        res = Message().get_status(ctype=ctype, config=config)
        if res:
            return {"code": 0}
        else:
            return {"code": 1}

    @staticmethod
    def __openclaw_qr_start(data=None):
        """
        启动 openclaw-weixin 扫码登录：拉取二维码
        """
        from app.helper.openclaw_helper import OpenClawHelper
        ret = OpenClawHelper().start()
        if ret.get("ok"):
            return {"code": 0,
                    "qrcode": ret["qrcode"],
                    "qrcode_img_content": ret["qrcode_img_content"]}
        return {"code": 1, "msg": ret.get("msg") or "获取二维码失败"}

    @staticmethod
    def __openclaw_qr_status(data):
        """
        轮询扫码状态
        """
        from app.helper.openclaw_helper import OpenClawHelper
        qrcode = (data or {}).get("qrcode")
        ret = OpenClawHelper().status(qrcode)
        return {"code": 0, "result": ret}

    @staticmethod
    def __get_indexers(data=None):
        """
        获取索引器
        """
        return {"code": 0, "indexers": Indexer().get_indexer_dict(web=bool((data or {}).get("web")))}

    @staticmethod
    def __get_download_dirs(data):
        """
        获取下载目录
        """
        sid = data.get("sid")
        site = data.get("site")
        if not sid and site:
            sid = Sites().get_site_download_setting(site_name=site)
        dirs = Downloader().get_download_dirs(setting=sid)
        return {"code": 0, "paths": dirs}

    @staticmethod
    def __find_hardlinks(data):
        files = data.get("files")
        file_dir = data.get("dir")
        if not files:
            return []
        if not file_dir and os.name != "nt":
            # 取根目录下一级为查找目录
            file_dir = os.path.commonpath(files).replace("\\", "/")
            if file_dir != "/":
                file_dir = "/" + str(file_dir).split("/")[1]
            else:
                return []
        hardlinks = {}
        if files:
            try:
                for file in files:
                    hardlinks[os.path.basename(file)] = SystemUtils(
                    ).find_hardlinks(file=file, fdir=file_dir)
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
                return {"code": 1}
        return {"code": 0, "data": hardlinks}

    @staticmethod
    def __update_sites_cookie_ua(data):
        """
        更新所有站点的Cookie和UA
        """
        siteid = data.get("siteid")
        username = data.get("username")
        password = data.get("password")
        twostepcode = data.get("two_step_code")
        ocrflag = data.get("ocrflag")
        # 保存设置
        SystemConfig().set_system_config(key="CookieUserInfo",
                                         value={
                                             "username": username,
                                             "password": password,
                                             "two_step_code": twostepcode
                                         })
        retcode, messages = SiteCookie().update_sites_cookie_ua(siteid=siteid,
                                                                username=username,
                                                                password=password,
                                                                twostepcode=twostepcode,
                                                                ocrflag=ocrflag)
        if retcode == 0:
            Sites().init_config()
        return {"code": retcode, "messages": messages}

    @staticmethod
    def __set_site_captcha_code(data):
        """
        设置站点验证码
        """
        code = data.get("code")
        value = data.get("value")
        SiteCookie().set_code(code=code, value=value)
        return {"code": 0}

    @staticmethod
    def __update_torrent_remove_task(data):
        """
        更新自动删种任务
        """
        flag, msg = TorrentRemover().update_torrent_remove_task(data=data)
        if not flag:
            return {"code": 1, "msg": msg}
        else:
            TorrentRemover().init_config()
            return {"code": 0}

    @staticmethod
    def __get_torrent_remove_task(data=None):
        """
        获取自动删种任务
        """
        if data:
            tid = data.get("tid")
        else:
            tid = None
        return {"code": 0, "detail": TorrentRemover().get_torrent_remove_tasks(taskid=tid)}

    @staticmethod
    def __delete_torrent_remove_task(data):
        """
        删除自动删种任务
        """
        tid = data.get("tid")
        flag = TorrentRemover().delete_torrent_remove_task(taskid=tid)
        if flag:
            TorrentRemover().init_config()
            return {"code": 0}
        else:
            return {"code": 1}

    @staticmethod
    def __get_remove_torrents(data):
        """
        获取满足自动删种任务的种子
        """
        tid = data.get("tid")
        flag, torrents = TorrentRemover().get_remove_torrents(taskid=tid)
        if not flag or not torrents:
            return {"code": 1, "msg": "未获取到符合处理条件种子"}
        return {"code": 0, "data": torrents}

    @staticmethod
    def __auto_remove_torrents(data):
        """
        执行自动删种任务
        """
        tid = data.get("tid")
        TorrentRemover().auto_remove_torrents(taskids=tid)
        return {"code": 0}

    @staticmethod
    def __get_site_favicon(data):
        """
        获取站点图标
        """
        sitename = data.get("name")
        return {"code": 0, "icon": Sites().get_site_favicon(site_name=sitename)}

    def get_douban_history(self, data=None):
        """
        查询豆瓣同步历史
        """
        results = self.dbhelper.get_douban_history()
        return {"code": 0, "result": [item.as_dict() for item in results]}

    def __delete_douban_history(self, data):
        """
        删除豆瓣同步历史
        """
        self.dbhelper.delete_douban_history(data.get("id"))
        return {"code": 0}

    def __list_brushtask_torrents(self, data):
        """
        获取刷流任务的种子明细
        """
        results = self.dbhelper.get_brushtask_torrents(brush_id=data.get("id"),
                                                       active=False)
        if not results:
            return {"code": 1, "msg": "未下载种子或未获取到种子明细"}
        return {"code": 0, "data": [item.as_dict() for item in results]}

    @staticmethod
    def __set_system_config(data):
        """
        设置系统设置（数据库）
        """
        key = data.get("key")
        value = data.get("value")
        if not key or not value:
            return {"code": 1}
        try:
            SystemConfig().set_system_config(key=key, value=value)
            if key == "SpeedLimit":
                SpeedLimiter().init_config()
            return {"code": 0}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {"code": 1}

    @staticmethod
    def get_site_user_statistics(data):
        """
        获取站点用户统计信息
        """
        sites = data.get("sites")
        encoding = data.get("encoding") or "RAW"
        sort_by = data.get("sort_by")
        sort_on = data.get("sort_on")
        site_hash = data.get("site_hash")
        statistics = Sites().get_site_user_statistics(sites=sites, encoding=encoding)
        if sort_by and sort_on in ["asc", "desc"]:
            if sort_on == "asc":
                statistics.sort(key=lambda x: x[sort_by])
            else:
                statistics.sort(key=lambda x: x[sort_by], reverse=True)
        if site_hash == "Y":
            for item in statistics:
                item["site_hash"] = StringUtils.md5_hash(item.get("site"))
        return {"code": 0, "data": statistics}

    @staticmethod
    def send_custom_message(data):
        """
        发送自定义消息
        """
        title = data.get("title")
        text = data.get("text") or ""
        image = data.get("image") or ""
        Message().send_custom_message(title=title, text=text, image=image)
        return {"code": 0}

    @staticmethod
    def get_rmt_modes():
        RmtModes = ModuleConf.RMT_MODES_LITE if SystemUtils.is_lite_version(
        ) else ModuleConf.RMT_MODES
        return [{
            "value": value,
            "name": name.value
        } for value, name in RmtModes.items()]

    def __cookiecloud_sync(self, data):
        """
        CookieCloud数据同步
        """
        server = data.get("server")
        key = data.get("key")
        password = data.get("password")
        # 保存设置
        SystemConfig().set_system_config(key="CookieCloud",
                                         value={
                                             "server": server,
                                             "key": key,
                                             "password": password
                                         })
        # 同步数据
        contents, retmsg = CookieCloudHelper(server=server,
                                             key=key,
                                             password=password).download_data()
        if not contents:
            return {"code": 1, "msg": retmsg}
        success_count = 0
        for domain, content_list in contents.items():
            if domain.startswith('.'):
                domain = domain[1:]
            cookie_str = ""
            for content in content_list:
                cookie_str += content.get("name") + \
                    "=" + content.get("value") + ";"
            if not cookie_str:
                continue
            site_info = Sites().get_sites(siteurl=domain)
            if not site_info:
                continue
            self.dbhelper.update_site_cookie_ua(tid=site_info.get("id"),
                                                cookie=cookie_str)
            success_count += 1
        if success_count:
            # 重载站点信息
            Sites().init_config()
            return {"code": 0, "msg": f"成功更新 {success_count} 个站点的Cookie数据"}
        return {"code": 0, "msg": "同步完成，但未更新任何站点的Cookie！"}

    @staticmethod
    def media_detail(data):
        """
        获取媒体详情
        """
        # TMDBID 或 DB:豆瓣ID
        tmdbid = data.get("tmdbid")
        mtype = MediaType.MOVIE if data.get(
            "type") in MovieTypes else MediaType.TV
        if not tmdbid:
            return {"code": 1, "msg": "未指定媒体ID"}
        media_info = WebUtils.get_mediainfo_from_id(
            mtype=mtype, mediaid=tmdbid, use_llm=False)
        # 检查TMDB信息
        if not media_info or not media_info.tmdb_info:
            return {
                "code": 1,
                "msg": "无法查询到TMDB信息"
            }
        # 网页详情只展示资料；已有详情 API 调用方仍可获取单项的本地状态。
        fav, rssid = None, None
        if data.get("include_status") is not False:
            fav, rssid = FileTransfer().get_media_exists_flag(mtype=mtype, title=media_info.title,
                                                              year=media_info.year, mediaid=media_info.tmdb_id)
        MediaHander = Media()
        return {
            "code": 0,
            "data": {
                "tmdbid": media_info.tmdb_id,
                "douban_id": media_info.douban_id,
                "background": MediaHander.get_tmdb_backdrops(tmdbinfo=media_info.tmdb_info),
                "image": media_info.get_poster_image(),
                "vote": media_info.vote_average,
                "year": media_info.year,
                "title": media_info.title,
                "genres": MediaHander.get_tmdb_genres_names(tmdbinfo=media_info.tmdb_info),
                "overview": media_info.overview,
                "runtime": StringUtils.str_timehours(media_info.runtime),
                "fact": MediaHander.get_tmdb_factinfo(media_info),
                "crews": MediaHander.get_tmdb_crews(tmdbinfo=media_info.tmdb_info, nums=6),
                "actors": MediaHander.get_tmdb_cats(mtype=mtype, tmdbid=media_info.tmdb_id),
                "link": media_info.get_detail_url(),
                "douban_link": media_info.get_douban_detail_url(),
                "fav": fav,
                "rssid": rssid
            }
        }

    @staticmethod
    def __media_similar(data):
        """
        查询TMDB相似媒体
        """
        tmdbid = data.get("tmdbid")
        page = data.get("page") or 1
        mtype = MediaType.MOVIE if data.get(
            "type") in MovieTypes else MediaType.TV
        if not tmdbid:
            return {"code": 1, "msg": "未指定TMDBID"}
        if mtype == MediaType.MOVIE:
            result = Media().get_movie_similar(tmdbid=tmdbid, page=page)
        else:
            result = Media().get_tv_similar(tmdbid=tmdbid, page=page)
        return {"code": 0, "data": result}

    @staticmethod
    def __media_recommendations(data):
        """
        查询TMDB同类推荐媒体
        """
        tmdbid = data.get("tmdbid")
        page = data.get("page") or 1
        mtype = MediaType.MOVIE if data.get(
            "type") in MovieTypes else MediaType.TV
        if not tmdbid:
            return {"code": 1, "msg": "未指定TMDBID"}
        if mtype == MediaType.MOVIE:
            result = Media().get_movie_recommendations(tmdbid=tmdbid, page=page)
        else:
            result = Media().get_tv_recommendations(tmdbid=tmdbid, page=page)
        return {"code": 0, "data": result}

    @staticmethod
    def __media_person(data):
        """
        查询TMDB媒体所有演员
        """
        tmdbid = data.get("tmdbid")
        mtype = MediaType.MOVIE if data.get(
            "type") in MovieTypes else MediaType.TV
        if not tmdbid:
            return {"code": 1, "msg": "未指定TMDBID"}
        return {"code": 0, "data": Media().get_tmdb_cats(tmdbid=tmdbid,
                                                         mtype=mtype)}

    @staticmethod
    def __person_medias(data):
        """
        查询演员参演作品
        """
        personid = data.get("personid")
        page = data.get("page") or 1
        mtype = MediaType.MOVIE if data.get(
            "type") in MovieTypes else MediaType.TV
        if not personid:
            return {"code": 1, "msg": "未指定演员ID"}
        return {"code": 0, "data": Media().get_person_medias(personid=personid,
                                                             mtype=mtype,
                                                             page=page)}

    @staticmethod
    def __save_user_script(data):
        """
        保存用户自定义脚本
        """
        script = data.get("javascript") or ""
        css = data.get("css") or ""
        SystemConfig().set_system_config(key="CustomScript",
                                         value={
                                             "css": css,
                                             "javascript": script
                                         })
        return {"code": 0, "msg": "保存成功"}

    @staticmethod
    def __run_directory_sync(data):
        """
        执行单个目录的目录同步
        """
        # 与服务入口共用 Sync 的汇总结果；False 也可能是已经执行后的部分
        # 失败，不能一律声称“未执行”，更不能让 ActionTasks 保存成功终态。
        if Sync().transfer_all_sync(sid=data.get("sid")) is False:
            return {"code": -1, "msg": "目录同步未完成：任务繁忙或部分文件处理失败，请查看日志后重试"}
        return {"code": 0, "msg": "执行成功"}
