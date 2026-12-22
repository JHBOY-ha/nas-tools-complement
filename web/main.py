import base64
import datetime
import io
import os.path
import re
import shutil
import socket
import stat
import sqlite3
import tempfile
import time
import traceback
import urllib
import uuid
import xml.dom.minidom
from functools import wraps
from math import floor
from pathlib import Path
from threading import Lock, Timer, Event
from urllib import parse

from flask import Flask, abort, request, json, redirect, render_template, make_response, session, send_from_directory, send_file, g
from flask.wrappers import Request as FlaskRequest
from flask_compress import Compress
from flask_login import LoginManager, login_user, login_required, current_user
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import RequestEntityTooLarge, RequestTimeout
from werkzeug.http import parse_options_header

import log
from app.brushtask import BrushTask
from app.conf import ModuleConf, SystemConfig
from app.db.transactions import is_database_contention
from app.downloader import Downloader
from app.filter import Filter
from app.helper import SecurityHelper, MetaHelper, ChromeHelper, ThreadHelper, DbHelper
from app.indexer import Indexer
from app.library import MediaLibrary
from app.media import DouBan
from app.media.doubanapi import DoubanWeb
from app.media.meta import MetaInfo
from app.mediaserver import WebhookEvent, MediaServer
from app.message import Message
from app.rsschecker import RssChecker
from app.sites import Sites
from app.speedlimiter import SpeedLimiter
from app.subscribe import Subscribe
from app.sync import Sync
from app.subtitle import Subtitle
from app.torrentremover import TorrentRemover
from app.utils import DomUtils, SystemUtils, ExceptionUtils, StringUtils, PathUtils
from app.utils.types import *
from app.utils.workload import TaskQueueFull
from app.utils.isolated_fs import IsolatedFile, fs_os
from config import PT_TRANSFER_INTERVAL, Config, RMT_MEDIAEXT
from web.action import WebAction
from web.apiv1 import apiv1_bp
from web.backend.WXBizMsgCrypt3 import WXBizMsgCrypt
from web.backend.user import User
from web.backend.wallpaper import get_login_wallpaper
from web.backend.web_utils import WebUtils
from web.backend.action_permissions import PAGE_ACTIONS, action_allowed
from web.security import require_auth
from html import escape
from web.backend.uploads import save_upload, upload_directory

# 配置文件锁
ConfigLock = Lock()

_SUBTITLE_UPLOAD_HTTP_LIMIT = 260 * 1024 * 1024
# Werkzeug 2.1 reads multipart bodies in 64 KiB chunks and retains a small
# boundary tail.  Keep the decoder buffer above one full chunk, while enforcing
# the smaller aggregate field budget explicitly after parsing.
_SUBTITLE_UPLOAD_MULTIPART_BUFFER = 128 * 1024
_SUBTITLE_UPLOAD_MAX_FIELD_BYTES = 64 * 1024
_SUBTITLE_UPLOAD_MAX_PARTS = 64
_SUBTITLE_UPLOAD_MAX_FILE_PARTS = 40
# A wall-clock timer interrupts the server socket, including trickle traffic
# that can repeatedly reset a per-read timeout.
_SUBTITLE_UPLOAD_BODY_TIMEOUT_SECONDS = 120


class _MultipartPartLimitStream:
    """Count multipart boundaries before Werkzeug allocates every part.

    Werkzeug 2.1 does not provide a parser-level part limit.  The wrapper is
    intentionally scoped to the subtitle upload endpoint and remains useful
    with newer Werkzeug versions as a defense-in-depth streaming limit.
    """

    _max_boundary_padding = 1024

    def __init__(self, stream, boundary, max_parts, max_bytes=None):
        self._stream = stream
        self._marker = b"--" + boundary if boundary else b""
        self._max_parts = max(int(max_parts or 0), 1)
        self._max_bytes = max(int(max_bytes or 0), 1) if max_bytes else None
        self._bytes_read = 0
        self._tail = b""
        self._boundaries = 0
        self._overlong_padding_closing = None

    def _checked(self, data, eof=False):
        data = data or b""
        self._bytes_read += len(data)
        if self._max_bytes is not None and self._bytes_read > self._max_bytes:
            raise RequestEntityTooLarge("字幕上传请求超过当前批次字节限制")
        if self._marker:
            scan_data = bytes(data)
            if self._overlong_padding_closing is not None:
                index = 0
                while index < len(scan_data) and scan_data[index] in (9, 32):
                    index += 1
                if index >= len(scan_data):
                    if eof:
                        closing = self._overlong_padding_closing
                        self._overlong_padding_closing = None
                        if closing:
                            raise RequestEntityTooLarge(
                                "字幕上传 multipart 边界空白过长"
                            )
                    return data
                closing = self._overlong_padding_closing
                self._overlong_padding_closing = None
                if scan_data[index] in (10, 13):
                    raise RequestEntityTooLarge(
                        "字幕上传 multipart 边界空白过长"
                    )
                # The overlong whitespace was followed by ordinary content,
                # so the candidate was not a delimiter.  Continue scanning
                # after that whitespace for later real boundary lines.
                scan_data = scan_data[index:]
            combined = self._tail + scan_data
            offset = 0
            processed_through = 0
            while True:
                marker_at = combined.find(self._marker, offset)
                if marker_at < 0:
                    break
                if marker_at <= 0 or combined[marker_at - 1] not in (10, 13):
                    # The initial delimiter is not part of the N subsequent
                    # boundaries used for the part count.  Any other token
                    # without a line-break prefix is ordinary file content;
                    # do not apply delimiter padding rules to it.
                    processed_through = marker_at + 1
                    offset = marker_at + 1
                    continue
                suffix_at = marker_at + len(self._marker)
                if suffix_at >= len(combined):
                    break
                suffix_byte = combined[suffix_at]
                closing = False
                if suffix_byte == 45:
                    if suffix_at + 1 >= len(combined):
                        break
                    if combined[suffix_at:suffix_at + 2] == b"--":
                        closing = True
                        suffix_at += 2
                padding_start = suffix_at
                while suffix_at < len(combined) and combined[suffix_at] in (9, 32):
                    suffix_at += 1
                padding_length = suffix_at - padding_start
                if padding_length > self._max_boundary_padding:
                    if suffix_at >= len(combined) and not eof:
                        self._overlong_padding_closing = closing
                        processed_through = len(combined)
                        break
                    if (suffix_at >= len(combined) and closing) \
                            or (suffix_at < len(combined)
                                and combined[suffix_at] in (10, 13)):
                        raise RequestEntityTooLarge(
                            "字幕上传 multipart 边界空白过长"
                        )
                    valid_suffix = False
                elif suffix_at >= len(combined):
                    if not eof:
                        break
                    valid_suffix = closing
                else:
                    valid_suffix = combined[suffix_at] in (10, 13)
                # Werkzeug 2.1 accepts CRLF, bare LF and bare CR multipart line
                # endings.  A token is a delimiter only when it also has the
                # RFC boundary suffix; subtitle text containing
                # ``\n--boundary-anything`` or ``\n--boundary--anything`` must
                # not consume the part budget.
                if valid_suffix:
                    self._boundaries += 1
                processed_through = marker_at + 1
                offset = marker_at + 1
            # For N parts there are N CRLF-prefixed boundaries after the
            # initial boundary, including the closing boundary.
            if self._boundaries > self._max_parts:
                raise RequestEntityTooLarge("字幕上传 multipart 组件过多")
            tail_size = len(self._marker) + self._max_boundary_padding + 5
            discard = max(len(combined) - tail_size, processed_through, 0)
            self._tail = combined[discard:]
        return data

    def read(self, size=-1):
        data = self._stream.read(size)
        return self._checked(data, eof=not data and size != 0)

    def readinto(self, buffer):
        readinto = getattr(self._stream, "readinto", None)
        if callable(readinto):
            size = readinto(buffer)
            if size:
                self._checked(memoryview(buffer)[:size])
            elif len(buffer):
                self._checked(b"", eof=True)
            return size
        data = self._stream.read(len(buffer))
        size = len(data or b"")
        if size:
            buffer[:size] = data
            self._checked(data)
        elif len(buffer):
            self._checked(b"", eof=True)
        return size

    def readline(self, size=-1):
        data = self._stream.readline(size)
        return self._checked(data, eof=not data and size != 0)

    def __getattr__(self, name):
        return getattr(self._stream, name)


class _NasToolsRequest(FlaskRequest):
    """Spool subtitle multipart parts on the task staging volume.

    This avoids Werkzeug first filling an unrelated system temporary volume.
    The task manager validates/hash-checks these files and atomically adopts
    them, so the normal path does not write a second full copy.
    """

    def _is_subtitle_upload(self):
        return self.path.rstrip("/") == "/subtitle/upload"

    def _apply_body_read_timeout(self):
        """Bound how long the client may take to send the multipart body.

        Touch only the server's socket. A live stream that cannot be
        interrupted is rejected instead of silently disabling the deadline.
        Returns a callable that restores the previous timeout.
        """
        sock = self.environ.get("werkzeug.socket")
        self._subtitle_body_expired = Event()
        if sock is None:
            raw = self.environ.get('wsgi.input')
            raw = getattr(raw, '_stream', raw)
            if type(raw) is io.BytesIO:
                return lambda: None
            if isinstance(raw, io.IOBase):
                try:
                    # EnvironBuilder and buffering gateways may supply a
                    # completed regular file, never a live client connection.
                    if stat.S_ISREG(os.fstat(raw.fileno()).st_mode):
                        return lambda: None
                except (OSError, io.UnsupportedOperation):
                    pass
            raise RequestTimeout('当前 WSGI 服务未提供可中断的上传连接，请使用受支持的服务配置')
        try:
            previous = sock.gettimeout()
            sock.settimeout(_SUBTITLE_UPLOAD_BODY_TIMEOUT_SECONDS)
        except (OSError, AttributeError):
            raise RequestTimeout('无法设置上传读取总时限') from None

        deadline_lock = Lock()
        deadline_active = True

        def expire():
            with deadline_lock:
                if not deadline_active:
                    return
                self._subtitle_body_expired.set()
                try:
                    sock.shutdown(socket.SHUT_RD)
                except (OSError, AttributeError):
                    pass

        timer = Timer(_SUBTITLE_UPLOAD_BODY_TIMEOUT_SECONDS, expire)
        timer.daemon = True
        timer.start()

        def restore():
            nonlocal deadline_active
            # cancel() alone cannot stop a callback that already started. Close
            # the deadline under its lock before returning this socket to WSGI.
            with deadline_lock:
                deadline_active = False
            timer.cancel()
            try:
                sock.settimeout(previous)
            except (OSError, AttributeError):
                pass

        return restore

    def _load_form_data(self):
        is_subtitle_upload = self._is_subtitle_upload()
        if is_subtitle_upload:
            # These assignments work with the Flask 3 properties and with the
            # plain Request attributes used by the pinned Flask/Werkzeug 2.1.
            self.max_form_memory_size = (
                _SUBTITLE_UPLOAD_MULTIPART_BUFFER
                if self.mimetype == "multipart/form-data"
                else _SUBTITLE_UPLOAD_MAX_FIELD_BYTES
            )
            try:
                self.max_form_parts = _SUBTITLE_UPLOAD_MAX_PARTS
            except (AttributeError, TypeError):
                pass
            content_type, options = parse_options_header(
                self.environ.get("CONTENT_TYPE", "")
            )
            boundary = options.get("boundary") if content_type == "multipart/form-data" else None
            raw_stream = self.environ.get("wsgi.input")
            if raw_stream and not isinstance(raw_stream, _MultipartPartLimitStream):
                try:
                    boundary = boundary.encode("ascii", "strict") \
                        if isinstance(boundary, str) else bytes(boundary or b"")
                except (UnicodeEncodeError, TypeError, ValueError):
                    boundary = b""
                self.environ["wsgi.input"] = _MultipartPartLimitStream(
                    raw_stream, boundary, _SUBTITLE_UPLOAD_MAX_PARTS,
                    max_bytes=getattr(
                        self, "_subtitle_upload_body_limit",
                        _SUBTITLE_UPLOAD_HTTP_LIMIT
                    )
                )
        restore_timeout = self._apply_body_read_timeout() if is_subtitle_upload else None
        try:
            result = super()._load_form_data()
            if is_subtitle_upload and self._subtitle_body_expired.is_set():
                raise RequestTimeout('字幕上传超过总时限')
        except (socket.timeout, TimeoutError):
            raise RequestTimeout("字幕上传读取超时，客户端可能已停止发送数据")
        except Exception:
            if is_subtitle_upload and self._subtitle_body_expired.is_set():
                raise RequestTimeout('字幕上传超过总时限') from None
            raise
        finally:
            if restore_timeout is not None:
                restore_timeout()
        # Expiry can win the lock after parsing's first check but before restore.
        if is_subtitle_upload and self._subtitle_body_expired.is_set():
            raise RequestTimeout('字幕上传超过总时限')
        if is_subtitle_upload:
            # The multipart decoder's memory option protects its rolling
            # buffer, not submitted field values.  Bound all non-file fields
            # separately so increasing the decoder headroom does not weaken
            # the request policy.
            field_bytes = sum(
                len(str(key).encode("utf-8")) + len(str(value).encode("utf-8"))
                for key, value in self.__dict__.get("form", {}).items(multi=True)
            )
            if field_bytes > _SUBTITLE_UPLOAD_MAX_FIELD_BYTES:
                raise RequestEntityTooLarge("字幕上传表单字段超过 64 KiB")
        return result

    def make_form_data_parser(self):
        parser = super().make_form_data_parser()
        if self._is_subtitle_upload():
            parser.max_form_memory_size = (
                _SUBTITLE_UPLOAD_MULTIPART_BUFFER
                if self.mimetype == "multipart/form-data"
                else _SUBTITLE_UPLOAD_MAX_FIELD_BYTES
            )
            if hasattr(parser, "max_form_parts"):
                parser.max_form_parts = _SUBTITLE_UPLOAD_MAX_PARTS
        return parser

    def _get_file_stream(self, total_content_length, content_type,
                         filename=None, content_length=None):
        if self._is_subtitle_upload():
            part_count = int(getattr(self, "_subtitle_upload_file_parts", 0)) + 1
            self._subtitle_upload_file_parts = part_count
            if part_count > _SUBTITLE_UPLOAD_MAX_FILE_PARTS:
                raise RequestEntityTooLarge("字幕上传文件组件超过 40 个")
            manager = getattr(self, '_subtitle_admission_manager', None)
            incoming_root = getattr(manager, '_incoming_root', None)
            if not isinstance(incoming_root, str):
                incoming_root = os.path.join(Config().get_temp_path(), 'subtitle-upload-incoming')
            fs_os.makedirs(incoming_root, exist_ok=True)
            path = os.path.join(incoming_root, 'subtitle-http-%s.upload' % uuid.uuid4().hex)
            # Inode-bound writes happen in bounded workers, while every actual
            # file byte is charged to this request's ingress reservation.
            stream = IsolatedFile(path, 'x+b', on_write=getattr(manager, 'account_upload_write', None))
            if manager is not None:
                manager.register_upload_stream(path)
            paths = getattr(self, "_subtitle_upload_temp_paths", None)
            if paths is None:
                paths = []
                self._subtitle_upload_temp_paths = paths
            paths.append(stream.name)
            streams = getattr(self, "_subtitle_upload_temp_streams", None)
            if streams is None:
                streams = []
                self._subtitle_upload_temp_streams = streams
            streams.append(stream)
            return stream
        return super()._get_file_stream(
            total_content_length, content_type, filename, content_length
        )

    def close(self):
        try:
            super().close()
        finally:
            # A multipart parse error can leave streams outside request.files.
            # Close every stream we created before unlinking it (required on
            # Windows and also prevents descriptor leaks on Linux).
            for stream in getattr(self, "_subtitle_upload_temp_streams", []):
                try:
                    stream.close()
                except OSError:
                    pass
            for path in getattr(self, "_subtitle_upload_temp_paths", []):
                try:
                    if fs_os.path.isfile(path):
                        fs_os.remove(path)
                except OSError:
                    pass

# Flask App
App = Flask(__name__)
App.request_class = _NasToolsRequest
App.config['JSON_AS_ASCII'] = False
App.secret_key = os.urandom(24)
App.permanent_session_lifetime = datetime.timedelta(days=30)


@App.teardown_appcontext
def _release_db_session(error=None):
    """
    请求结束时归还数据库连接

    werkzeug 每个请求一个新线程，而只读查询同样会签出连接并持有到事务结束；
    不在此归还的话，每个请求线程都会泄漏一条连接，直到连接池耗尽。
    """
    from app.db.session_scope import release_db_connections
    try:
        release_db_connections()
    except Exception as err:
        log.error("【Db】请求结束归还数据库连接失败：%s" % str(err))
    return False

# 启用压缩
Compress(App)

# 登录管理模块
LoginManager = LoginManager()
LoginManager.login_view = "login"
LoginManager.init_app(App)

# API注册
App.register_blueprint(apiv1_bp, url_prefix="/api/v1")


@App.before_request
def check_page_permission():
    """Block direct settings/backup access before a view can expose credentials."""
    command = PAGE_ACTIONS.get(request.endpoint)
    # Anonymous requests retain the view's Flask-Login redirect behavior.
    if command and current_user.is_authenticated and not action_allowed(current_user, command):
        return {"code": -1, "msg": "没有访问此页面的权限"}, 403


@App.after_request
def add_header(r):
    """
    统一添加Http头，标用缓存，避免Flask多线程+Chrome内核会发生的静态资源加载出错的问题
    r.headers["Cache-Control"] = "no-cache, no-store, max-age=0"
    r.headers["Pragma"] = "no-cache"
    r.headers["Expires"] = "0"
    """
    # Acceptance is distinct from completion for browser and REST callers alike.
    if getattr(g, 'action_task_accepted', False) and r.status_code == 200:
        r.status_code = 202
    return r


# 定义获取登录用户的方法
@LoginManager.user_loader
def load_user(user_id):
    try:
        return User().get(user_id)
    except OperationalError as error:
        # 身份查询先于取消和修复入队；此处遇锁时，整个请求仍可安全重试。
        if request.endpoint in ("subtitle_task_cancel", "library_subtitle_repair", "library_subtitle_repair_batch") \
                and is_database_contention(error):
            body = {"code": -1, "retryable": True, "msg": "数据库繁忙，暂时无法核验账号，请稍后重试"}
            if request.endpoint == "subtitle_task_cancel":
                body["cancel_retryable"] = True
            abort(make_response(body, 503, {"Retry-After": "5"}))
        raise


# 页面不存在
@App.errorhandler(404)
def page_not_found(error):
    return render_template("404.html", error=error), 404


# 服务错误
@App.errorhandler(500)
def page_server_error(error):
    return render_template("500.html", error=error), 500


def action_login_check(func):
    """
    Action安全认证
    """

    @wraps(func)
    def login_check(*args, **kwargs):
        if not current_user.is_authenticated:
            return {"code": -1, "msg": "用户未登录"}
        return func(*args, **kwargs)

    return login_check


# 主页面
@App.route('/', methods=['GET', 'POST'])
def login():
    def redirect_to_navigation(userinfo):
        """
        跳转到导航页面
        """
        # 判断当前的运营环境
        SystemFlag = SystemUtils.get_system()
        SyncMod = Config().get_config('pt').get('rmt_mode')
        TMDBFlag = 1 if Config().get_config('app').get('rmt_tmdbkey') else 0
        if not SyncMod:
            SyncMod = "link"
        RmtModeDict = WebAction().get_rmt_modes()
        RestypeDict = ModuleConf.TORRENT_SEARCH_PARAMS.get("restype")
        PixDict = ModuleConf.TORRENT_SEARCH_PARAMS.get("pix")
        SiteFavicons = Sites().get_site_favicon()
        Indexers = Indexer().get_indexers()
        SearchSource = "douban" if Config().get_config("laboratory").get("use_douban_titles") else "tmdb"
        CustomScriptCfg = SystemConfig().get_system_config("CustomScript")
        return render_template('navigation.html',
                               GoPage=GoPage,
                               UserName=userinfo.username,
                               UserPris=str(userinfo.pris).split(","),
                               SystemFlag=SystemFlag.value,
                               TMDBFlag=TMDBFlag,
                               AppVersion=WebUtils.get_current_version(),
                               RestypeDict=RestypeDict,
                               PixDict=PixDict,
                               SyncMod=SyncMod,
                               SiteFavicons=SiteFavicons,
                               RmtModeDict=RmtModeDict,
                               Indexers=Indexers,
                               SearchSource=SearchSource,
                               CustomScriptCfg=CustomScriptCfg)

    def redirect_to_login(errmsg=''):
        """
        跳转到登录页面
        """
        return render_template('login.html',
                               GoPage=GoPage,
                               LoginWallpaper=get_login_wallpaper(),
                               err_msg=errmsg)

    # 登录认证
    if request.method == 'GET':
        GoPage = request.args.get("next") or ""
        if GoPage.startswith('/'):
            GoPage = GoPage[1:]
        if current_user.is_authenticated:
            userid = current_user.id
            username = current_user.username
            if userid is None or username is None:
                return redirect_to_login()
            else:
                # 登录成功
                return redirect_to_navigation(User().get_user(username))
        else:
            return redirect_to_login()

    else:
        GoPage = request.form.get('next') or ""
        if GoPage.startswith('/'):
            GoPage = GoPage[1:]
        username = request.form.get('username')
        password = request.form.get('password')
        remember = request.form.get('remember')
        if not username:
            return redirect_to_login('请输入用户名')
        user_info = User().get_user(username)
        if not user_info:
            return redirect_to_login('用户名或密码错误')
        # 校验密码
        if user_info.verify_password(password):
            # 创建用户 Session
            login_user(user_info)
            session.permanent = True if remember else False
            # 登录成功
            return redirect_to_navigation(user_info)
        else:
            return redirect_to_login('用户名或密码错误')


# 开始
@App.route('/index', methods=['POST', 'GET'])
@login_required
def index():
    # 媒体服务器类型
    MSType = Config().get_config('media').get('media_server')
    # 获取媒体数量
    MediaCounts = WebAction().get_library_mediacount()
    if MediaCounts.get("code") == 0:
        ServerSucess = True
    else:
        ServerSucess = False

    # 获得活动日志
    Activity = WebAction().get_library_playhistory().get("result")

    # 磁盘空间
    LibrarySpaces = WebAction().get_library_spacesize()

    # 转移历史统计
    TransferStatistics = WebAction().get_transfer_statistics()

    return render_template("index.html",
                           ServerSucess=ServerSucess,
                           MediaCount={'MovieCount': MediaCounts.get("Movie"),
                                       'SeriesCount': MediaCounts.get("Series"),
                                       'SongCount': MediaCounts.get("Music"),
                                       "EpisodeCount": MediaCounts.get("Episodes")},
                           Activitys=Activity,
                           UserCount=MediaCounts.get("User"),
                           FreeSpace=LibrarySpaces.get("FreeSpace"),
                           TotalSpace=LibrarySpaces.get("TotalSpace"),
                           UsedSapce=LibrarySpaces.get("UsedSapce"),
                           UsedPercent=LibrarySpaces.get("UsedPercent"),
                           MovieChartLabels=TransferStatistics.get("MovieChartLabels"),
                           TvChartLabels=TransferStatistics.get("TvChartLabels"),
                           MovieNums=TransferStatistics.get("MovieNums"),
                           TvNums=TransferStatistics.get("TvNums"),
                           AnimeNums=TransferStatistics.get("AnimeNums"),
                           MediaServerType=MSType
                           )


# 资源搜索页面
@App.route('/search', methods=['POST', 'GET'])
@login_required
def search():
    res = WebAction().get_search_result()
    indexer = Indexer()
    return render_template("search.html",
                           Count=res["total"],
                           Results=res["result"],
                           SearchQuery=res["query"],
                           SearchMessage=res["search_message"],
                           SiteDict=indexer.get_indexer_hash_dict(),
                           CanConfigureIndexer=action_allowed(current_user, PAGE_ACTIONS["indexer"]),
                           CanManageSites=(indexer.get_client_type() == IndexerType.BUILTIN
                                           and action_allowed(current_user, PAGE_ACTIONS["sites"])),
                           UPCHAR=chr(8593))


# 电影订阅页面
@App.route('/movie_rss', methods=['POST', 'GET'])
@login_required
def movie_rss():
    RssItems = WebAction().get_movie_rss_list().get("result")
    RuleGroups = {str(group["id"]): group["name"] for group in Filter().get_rule_groups()}
    DownloadSettings = Downloader().get_download_setting()
    return render_template("rss/movie_rss.html",
                           Count=len(RssItems),
                           RuleGroups=RuleGroups,
                           DownloadSettings=DownloadSettings,
                           Items=RssItems
                           )


# 电视剧订阅页面
@App.route('/tv_rss', methods=['POST', 'GET'])
@login_required
def tv_rss():
    RssItems = WebAction().get_tv_rss_list().get("result")
    RuleGroups = {str(group["id"]): group["name"] for group in Filter().get_rule_groups()}
    DownloadSettings = Downloader().get_download_setting()
    return render_template("rss/tv_rss.html",
                           Count=len(RssItems),
                           RuleGroups=RuleGroups,
                           DownloadSettings=DownloadSettings,
                           Items=RssItems
                           )


# 订阅历史页面
@App.route('/rss_history', methods=['POST', 'GET'])
@login_required
def rss_history():
    mtype = request.args.get("t")
    RssHistory = WebAction().get_rss_history({"type": mtype}).get("result")
    return render_template("rss/rss_history.html",
                           Count=len(RssHistory),
                           Items=RssHistory,
                           Type=mtype
                           )


# 订阅日历页面
@App.route('/rss_calendar', methods=['POST', 'GET'])
@login_required
def rss_calendar():
    Today = datetime.datetime.strftime(datetime.datetime.now(), '%Y-%m-%d')
    # 电影订阅
    RssMovieItems = [
        {
            "tmdbid": movie.get("tmdbid"),
            "rssid": movie.get("id")
        } for movie in Subscribe().get_subscribe_movies().values() if movie.get("tmdbid")
    ]
    # 电视剧订阅
    RssTvItems = [
        {
            "id": tv.get("tmdbid"),
            "rssid": tv.get("id"),
            "season": int(str(tv.get('season')).replace("S", "")),
            "name": tv.get("name"),
        } for tv in Subscribe().get_subscribe_tvs().values() if tv.get('season') and tv.get("tmdbid")
    ]
    # 自定义订阅
    RssTvItems += RssChecker().get_userrss_mediainfos()
    # 电视剧订阅去重
    Uniques = set()
    UniqueTvItems = []
    for item in RssTvItems:
        unique = f"{item.get('id')}_{item.get('season')}"
        if unique not in Uniques:
            Uniques.add(unique)
            UniqueTvItems.append(item)
    return render_template("rss/rss_calendar.html",
                           Today=Today,
                           RssMovieItems=RssMovieItems,
                           RssTvItems=UniqueTvItems)


# 站点维护页面
@App.route('/site', methods=['POST', 'GET'])
@login_required
def sites():
    CfgSites = Sites().get_sites()
    RuleGroups = {str(group["id"]): group["name"] for group in Filter().get_rule_groups()}
    DownloadSettings = {did: attr["name"] for did, attr in Downloader().get_download_setting().items()}
    ChromeOk = ChromeHelper().get_status()
    CookieCloudCfg = SystemConfig().get_system_config('CookieCloud')
    CookieUserInfoCfg = SystemConfig().get_system_config('CookieUserInfo')
    return render_template("site/site.html",
                           BuiltinSearch=Indexer().get_client_type() == IndexerType.BUILTIN,
                           Sites=CfgSites,
                           RuleGroups=RuleGroups,
                           DownloadSettings=DownloadSettings,
                           ChromeOk=ChromeOk,
                           CookieCloudCfg=CookieCloudCfg,
                           CookieUserInfoCfg=CookieUserInfoCfg)


# 站点列表页面
@App.route('/sitelist', methods=['POST', 'GET'])
@login_required
def sitelist():
    IndexerSites = Indexer().get_builtin_indexers(check=False, public=False)
    return render_template("site/sitelist.html",
                           Sites=IndexerSites,
                           Count=len(IndexerSites))


# 站点资源页面
@App.route('/resources', methods=['POST', 'GET'])
@login_required
def resources():
    site_id = request.args.get("site")
    site_name = request.args.get("title")
    page = request.args.get("page") or 0
    keyword = request.args.get("keyword")
    Results = WebAction().action("list_site_resources", {"id": site_id, "page": page, "keyword": keyword}).get(
        "data") or []
    return render_template("site/resources.html",
                           Results=Results,
                           SiteId=site_id,
                           Title=site_name,
                           KeyWord=keyword,
                           TotalCount=len(Results),
                           PageRange=range(0, 10),
                           CurrentPage=int(page),
                           TotalPage=10)


# 推荐页面
@App.route('/recommend', methods=['POST', 'GET'])
@login_required
def recommend():
    Type = request.args.get("type") or ""
    SubType = request.args.get("subtype") or ""
    Title = request.args.get("title") or ""
    SubTitle = request.args.get("subtitle") or ""
    CurrentPage = request.args.get("page") or 1
    Week = request.args.get("week") or ""
    TmdbId = request.args.get("tmdbid") or ""
    PersonId = request.args.get("personid") or ""
    Keyword = request.args.get("keyword") or ""
    Source = request.args.get("source") or ""
    FilterKey = request.args.get("filter") or ""
    # Filters require a mapping, including when URLs contain JSON null or arrays.
    try:
        Params = json.loads(request.args.get("params")) if request.args.get("params") else {}
    except ValueError:
        Params = {}
    if not isinstance(Params, dict):
        Params = {}
    return render_template("discovery/recommend.html",
                           Type=Type,
                           SubType=SubType,
                           Title=Title,
                           CurrentPage=CurrentPage,
                           Week=Week,
                           TmdbId=TmdbId,
                           PersonId=PersonId,
                           SubTitle=SubTitle,
                           Keyword=Keyword,
                           Source=Source,
                           Filter=FilterKey,
                           FilterConf=ModuleConf.DISCOVER_FILTER_CONF.get(FilterKey) if FilterKey else {},
                           Params=Params)


# 推荐页面
@App.route('/ranking', methods=['POST', 'GET'])
@login_required
def ranking():
    return render_template("discovery/ranking.html",
                           DiscoveryType="RANKING")


# 豆瓣电影
@App.route('/douban_movie', methods=['POST', 'GET'])
@login_required
def douban_movie():
    return render_template("discovery/recommend.html",
                           Type="DOUBANTAG",
                           SubType="MOV",
                           Title="豆瓣电影",
                           Filter="douban_movie",
                           FilterConf=ModuleConf.DISCOVER_FILTER_CONF.get('douban_movie'))


# 豆瓣电视剧
@App.route('/douban_tv', methods=['POST', 'GET'])
@login_required
def douban_tv():
    return render_template("discovery/recommend.html",
                           Type="DOUBANTAG",
                           SubType="TV",
                           Title="豆瓣电视剧",
                           Filter="douban_tv",
                           FilterConf=ModuleConf.DISCOVER_FILTER_CONF.get('douban_tv'))


@App.route('/douban/cover', endpoint='douban_cover')
@App.route('/douban/subject/<int:subject_id>/preview')
@login_required
def douban_subject_preview(subject_id=None):
    douban = DoubanWeb()
    url = douban.subject_preview(subject_id) if subject_id is not None else request.args.get("url")
    image = douban.cover_image(url)
    if not image and subject_id is not None:
        # 分享页可能只返回验证跳转，缺图的卡片仍可从同一作品的详情取封面。
        try:
            detail = DouBan().get_douban_detail(str(subject_id)) or {}
        except ValueError:  # 上游返回 HTML 而非 JSON 时按缺图处理。
            detail = {}
        pic = detail.get("pic") or {}
        alternative = detail.get("cover_url") or pic.get("normal") or pic.get("large")
        if alternative and alternative != url:
            image = douban.cover_image(alternative)
    if not image:
        return "", 404, {"Cache-Control": "no-store"}
    content, mime = image
    return content, 200, {"Content-Type": mime, "Cache-Control": "private, max-age=3600",
                          "X-Content-Type-Options": "nosniff"}


@App.route('/tmdb_movie', methods=['POST', 'GET'])
@login_required
def tmdb_movie():
    return render_template("discovery/recommend.html",
                           Type="DISCOVER",
                           SubType="MOV",
                           Title="TMDB电影",
                           Filter="tmdb_movie",
                           FilterConf=ModuleConf.DISCOVER_FILTER_CONF.get('tmdb_movie'))


@App.route('/tmdb_tv', methods=['POST', 'GET'])
@login_required
def tmdb_tv():
    return render_template("discovery/recommend.html",
                           Type="DISCOVER",
                           SubType="TV",
                           Title="TMDB电视剧",
                           Filter="tmdb_tv",
                           FilterConf=ModuleConf.DISCOVER_FILTER_CONF.get('tmdb_tv'))


# Bangumi每日放送
@App.route('/bangumi', methods=['POST', 'GET'])
@login_required
def discovery_bangumi():
    return render_template("discovery/ranking.html",
                           DiscoveryType="BANGUMI")


# 媒体详情页面
@App.route('/media_detail', methods=['POST', 'GET'])
@login_required
def media_detail():
    TmdbId = request.args.get("id")
    Type = request.args.get("type")
    return render_template("discovery/mediainfo.html",
                           TmdbId=TmdbId,
                           Type=Type)


# 演职人员页面
@App.route('/discovery_person', methods=['POST', 'GET'])
@login_required
def discovery_person():
    TmdbId = request.args.get("tmdbid")
    Title = request.args.get("title")
    SubTitle = request.args.get("subtitle")
    Type = request.args.get("type")
    return render_template("discovery/person.html",
                           TmdbId=TmdbId,
                           Title=Title,
                           SubTitle=SubTitle,
                           Type=Type)


# 正在下载页面
@App.route('/downloading', methods=['POST', 'GET'])
@login_required
def downloading():
    DispTorrents = WebAction().get_downloading().get("result")
    return render_template("download/downloading.html",
                           DownloadCount=len(DispTorrents),
                           Torrents=DispTorrents,
                           Client=Config().get_config("pt").get("pt_client"))


# 近期下载页面
@App.route('/downloaded', methods=['POST', 'GET'])
@login_required
def downloaded():
    CurrentPage = request.args.get("page") or 1
    return render_template("discovery/recommend.html",
                           Type='DOWNLOADED',
                           Title='近期下载',
                           CurrentPage=CurrentPage)


@App.route('/torrent_remove', methods=['POST', 'GET'])
@login_required
def torrent_remove():
    TorrentRemoveTasks = TorrentRemover().get_torrent_remove_tasks()
    return render_template("download/torrent_remove.html",
                           DownloaderConfig=ModuleConf.TORRENTREMOVER_DICT,
                           Count=len(TorrentRemoveTasks),
                           TorrentRemoveTasks=TorrentRemoveTasks)


# 数据统计页面
@App.route('/statistics', methods=['POST', 'GET'])
@login_required
def statistics():
    # 刷新单个site
    refresh_site = request.args.getlist("refresh_site")
    # 强制刷新所有
    refresh_force = True if request.args.get("refresh_force") else False
    # 总上传下载
    TotalUpload = 0
    TotalDownload = 0
    TotalSeedingSize = 0
    TotalSeeding = 0
    # 站点标签及上传下载
    SiteNames = []
    SiteUploads = []
    SiteDownloads = []
    SiteRatios = []
    SiteErrs = {}
    # 站点上传下载
    SiteData = Sites().get_pt_date(specify_sites=refresh_site, force=refresh_force)
    if isinstance(SiteData, dict):
        for name, data in SiteData.items():
            if not data:
                continue
            up = data.get("upload", 0)
            dl = data.get("download", 0)
            ratio = data.get("ratio", 0)
            seeding = data.get("seeding", 0)
            seeding_size = data.get("seeding_size", 0)
            err_msg = data.get("err_msg", "")

            SiteErrs.update({name: err_msg})

            if not up and not dl and not ratio:
                continue
            if not str(up).isdigit() or not str(dl).isdigit():
                continue
            if name not in SiteNames:
                SiteNames.append(name)
                TotalUpload += int(up)
                TotalDownload += int(dl)
                TotalSeeding += int(seeding)
                TotalSeedingSize += int(seeding_size)
                SiteUploads.append(int(up))
                SiteDownloads.append(int(dl))
                SiteRatios.append(round(float(ratio), 1))

    # 近期上传下载各站点汇总
    CurrentUpload, CurrentDownload, _, _, _ = Sites().get_pt_site_statistics_history(
        days=2)

    # 站点用户数据
    SiteUserStatistics = WebAction().get_site_user_statistics({"encoding": "DICT"}).get("data")

    return render_template("site/statistics.html",
                           CurrentDownload=CurrentDownload,
                           CurrentUpload=CurrentUpload,
                           TotalDownload=TotalDownload,
                           TotalUpload=TotalUpload,
                           TotalSeedingSize=TotalSeedingSize,
                           TotalSeeding=TotalSeeding,
                           SiteDownloads=SiteDownloads,
                           SiteUploads=SiteUploads,
                           SiteRatios=SiteRatios,
                           SiteNames=SiteNames,
                           SiteErr=SiteErrs,
                           SiteUserStatistics=SiteUserStatistics)


# 刷流任务页面
@App.route('/brushtask', methods=['POST', 'GET'])
@login_required
def brushtask():
    # 站点列表
    CfgSites = Sites().get_sites(brush=True)
    # 下载器列表
    Downloaders = BrushTask().get_downloader_info()
    # 任务列表
    Tasks = BrushTask().get_brushtask_info()
    return render_template("site/brushtask.html",
                           Count=len(Tasks),
                           Sites=CfgSites,
                           Tasks=Tasks,
                           Downloaders=Downloaders)


# 自定义下载器页面
@App.route('/userdownloader', methods=['POST', 'GET'])
@login_required
def userdownloader():
    downloaders = BrushTask().get_downloader_info()
    return render_template("download/userdownloader.html",
                           Count=len(downloaders),
                           Downloaders=downloaders)


# 服务页面
@App.route('/service', methods=['POST', 'GET'])
@login_required
def service():
    scheduler_cfg_list = []
    RuleGroups = Filter().get_rule_groups()
    pt = Config().get_config('pt')
    if pt:
        # RSS订阅
        pt_check_interval = pt.get('pt_check_interval')
        if str(pt_check_interval).isdigit():
            tim_rssdownload = str(round(int(pt_check_interval) / 60)) + " 分钟"
            rss_state = 'ON'
        else:
            tim_rssdownload = ""
            rss_state = 'OFF'
        svg = '''
            <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-cloud-download" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
                 <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
                 <path d="M19 18a3.5 3.5 0 0 0 0 -7h-1a5 4.5 0 0 0 -11 -2a4.6 4.4 0 0 0 -2.1 8.4"></path>
                 <line x1="12" y1="13" x2="12" y2="22"></line>
                 <polyline points="9 19 12 22 15 19"></polyline>
            </svg>
        '''

        scheduler_cfg_list.append(
            {'name': 'RSS订阅', 'time': tim_rssdownload, 'state': rss_state, 'id': 'rssdownload', 'svg': svg,
             'color': "blue"})

        search_rss_interval = pt.get('search_rss_interval')
        if str(search_rss_interval).isdigit():
            if int(search_rss_interval) < 6:
                search_rss_interval = 6
            tim_rsssearch = str(int(search_rss_interval)) + " 小时"
            rss_search_state = 'ON'
        else:
            tim_rsssearch = ""
            rss_search_state = 'OFF'

        svg = '''
            <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-search" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
                <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
                <circle cx="10" cy="10" r="7"></circle>
                <line x1="21" y1="21" x2="15" y2="15"></line>
            </svg>
        '''

        scheduler_cfg_list.append(
            {'name': '订阅搜索', 'time': tim_rsssearch, 'state': rss_search_state, 'id': 'subscribe_search_all',
             'svg': svg,
             'color': "blue"})

        # 下载文件转移
        pt_monitor = pt.get('pt_monitor')
        if pt_monitor:
            tim_pttransfer = str(round(PT_TRANSFER_INTERVAL / 60)) + " 分钟"
            sta_pttransfer = 'ON'
        else:
            tim_pttransfer = ""
            sta_pttransfer = 'OFF'
        svg = '''
        <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-replace" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
             <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
             <rect x="3" y="3" width="6" height="6" rx="1"></rect>
             <rect x="15" y="15" width="6" height="6" rx="1"></rect>
             <path d="M21 11v-3a2 2 0 0 0 -2 -2h-6l3 3m0 -6l-3 3"></path>
             <path d="M3 13v3a2 2 0 0 0 2 2h6l-3 -3m0 6l3 -3"></path>
        </svg>
        '''
        scheduler_cfg_list.append(
            {'name': '下载文件转移', 'time': tim_pttransfer, 'state': sta_pttransfer, 'id': 'pttransfer', 'svg': svg,
             'color': "green"})

        # 删种
        torrent_remove_tasks = TorrentRemover().get_torrent_remove_tasks()
        if torrent_remove_tasks:
            sta_autoremovetorrents = 'ON'
            svg = '''
            <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-trash" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
                 <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
                 <line x1="4" y1="7" x2="20" y2="7"></line>
                 <line x1="10" y1="11" x2="10" y2="17"></line>
                 <line x1="14" y1="11" x2="14" y2="17"></line>
                 <path d="M5 7l1 12a2 2 0 0 0 2 2h8a2 2 0 0 0 2 -2l1 -12"></path>
                 <path d="M9 7v-3a1 1 0 0 1 1 -1h4a1 1 0 0 1 1 1v3"></path>
            </svg>
            '''
            scheduler_cfg_list.append(
                {'name': '自动删种', 'state': sta_autoremovetorrents,
                 'id': 'autoremovetorrents', 'svg': svg, 'color': "twitter"})

        # 自动签到
        tim_ptsignin = pt.get('ptsignin_cron')
        if tim_ptsignin:
            if str(tim_ptsignin).find(':') == -1:
                tim_ptsignin = "%s 小时" % tim_ptsignin
            sta_ptsignin = 'ON'
            svg = '''
            <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-user-check" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
                 <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
                 <circle cx="9" cy="7" r="4"></circle>
                 <path d="M3 21v-2a4 4 0 0 1 4 -4h4a4 4 0 0 1 4 4v2"></path>
                 <path d="M16 11l2 2l4 -4"></path>
            </svg>
            '''
            scheduler_cfg_list.append(
                {'name': '站点签到', 'time': tim_ptsignin, 'state': sta_ptsignin, 'id': 'ptsignin', 'svg': svg,
                 'color': "facebook"})

    # 目录同步
    sync_paths = Sync().get_sync_dirs()
    if sync_paths:
        sta_sync = 'ON'
        svg = '''
        <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-refresh" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
                <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
                <path d="M20 11a8.1 8.1 0 0 0 -15.5 -2m-.5 -4v4h4"></path>
                <path d="M4 13a8.1 8.1 0 0 0 15.5 2m.5 4v-4h-4"></path>
        </svg>
        '''
        scheduler_cfg_list.append(
            {'name': '目录同步', 'time': '实时监控', 'state': sta_sync, 'id': 'sync', 'svg': svg,
             'color': "orange"})
    # 豆瓣同步
    douban_cfg = Config().get_config('douban')
    if douban_cfg:
        interval = douban_cfg.get('interval')
        if interval:
            interval = "%s 小时" % interval
            sta_douban = "ON"
            svg = '''
            <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-bookmarks" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
               <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
               <path d="M13 7a2 2 0 0 1 2 2v12l-5 -3l-5 3v-12a2 2 0 0 1 2 -2h6z"></path>
               <path d="M9.265 4a2 2 0 0 1 1.735 -1h6a2 2 0 0 1 2 2v12l-1 -.6"></path>
            </svg>
            '''
            scheduler_cfg_list.append(
                {'name': '豆瓣想看', 'time': interval, 'state': sta_douban, 'id': 'douban', 'svg': svg,
                 'color': "pink"})

    # 清理文件整理缓存
    svg = '''
    <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-eraser" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
       <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
       <path d="M19 20h-10.5l-4.21 -4.3a1 1 0 0 1 0 -1.41l10 -10a1 1 0 0 1 1.41 0l5 5a1 1 0 0 1 0 1.41l-9.2 9.3"></path>
       <path d="M18 13.3l-6.3 -6.3"></path>
    </svg>
    '''
    scheduler_cfg_list.append(
        {'name': '清理转移缓存', 'time': '手动', 'state': 'OFF', 'id': 'blacklist', 'svg': svg, 'color': 'red'})

    # 清理RSS缓存
    svg = '''
            <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-eraser" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
               <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
               <path d="M19 20h-10.5l-4.21 -4.3a1 1 0 0 1 0 -1.41l10 -10a1 1 0 0 1 1.41 0l5 5a1 1 0 0 1 0 1.41l-9.2 9.3"></path>
               <path d="M18 13.3l-6.3 -6.3"></path>
            </svg>
            '''
    scheduler_cfg_list.append(
        {'name': '清理RSS缓存', 'time': '手动', 'state': 'OFF', 'id': 'rsshistory', 'svg': svg, 'color': 'purple'})

    # 名称识别测试
    svg = '''
    <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-alphabet-greek" width="40" height="40" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
       <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
       <path d="M10 10v7"></path>
       <rect x="5" y="10" width="5" height="7" rx="2"></rect>
       <path d="M14 20v-11a2 2 0 0 1 2 -2h1a2 2 0 0 1 2 2v1a2 2 0 0 1 -2 2a2 2 0 0 1 2 2v1a2 2 0 0 1 -2 2"></path>
    </svg>
    '''
    scheduler_cfg_list.append(
        {'name': '名称识别测试', 'time': '', 'state': 'OFF', 'id': 'nametest', 'svg': svg, 'color': 'lime'})

    # 过滤规则测试
    svg = '''
    <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-adjustments-horizontal" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
       <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
       <circle cx="14" cy="6" r="2"></circle>
       <line x1="4" y1="6" x2="12" y2="6"></line>
       <line x1="16" y1="6" x2="20" y2="6"></line>
       <circle cx="8" cy="12" r="2"></circle>
       <line x1="4" y1="12" x2="6" y2="12"></line>
       <line x1="10" y1="12" x2="20" y2="12"></line>
       <circle cx="17" cy="18" r="2"></circle>
       <line x1="4" y1="18" x2="15" y2="18"></line>
       <line x1="19" y1="18" x2="20" y2="18"></line>
    </svg>
    '''
    scheduler_cfg_list.append(
        {'name': '过滤规则测试', 'time': '', 'state': 'OFF', 'id': 'ruletest', 'svg': svg, 'color': 'yellow'})

    # 网络连通性测试
    svg = '''
    <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-network" width="40" height="40" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
       <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
       <circle cx="12" cy="9" r="6"></circle>
       <path d="M12 3c1.333 .333 2 2.333 2 6s-.667 5.667 -2 6"></path>
       <path d="M12 3c-1.333 .333 -2 2.333 -2 6s.667 5.667 2 6"></path>
       <path d="M6 9h12"></path>
       <path d="M3 19h7"></path>
       <path d="M14 19h7"></path>
       <circle cx="12" cy="19" r="2"></circle>
       <path d="M12 15v2"></path>
    </svg>
    '''
    targets = ModuleConf.NETTEST_TARGETS
    anime_targets = ModuleConf.NETTEST_ANIME_TARGETS
    scheduler_cfg_list.append(
        {'name': '网络连通性测试', 'time': '', 'state': 'OFF', 'id': 'nettest', 'svg': svg, 'color': 'cyan',
         "targets": targets})

    # 动漫网络连通性测试
    scheduler_cfg_list.append(
        {'name': '网络连通性测试-anime', 'time': '', 'state': 'OFF', 'id': 'nettest_anime', 'svg': svg, 'color': 'azure',
         "targets": anime_targets})

    # 网络测速
    speedtest_svg = '''
    <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-rocket" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
       <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
       <path d="M4 13a8 8 0 0 1 7 7a6 6 0 0 0 3 -5a9 9 0 0 0 6 -8a3 3 0 0 0 -3 -3a9 9 0 0 0 -8 6a6 6 0 0 0 -5 3"></path>
       <path d="M7 14a6 6 0 0 0 -3 6a6 6 0 0 0 6 -3"></path>
       <circle cx="15" cy="9" r="1"></circle>
    </svg>
    '''
    speedtest_targets = ModuleConf.SPEEDTEST_TARGETS
    scheduler_cfg_list.append(
        {'name': '网络测速', 'time': '', 'state': 'OFF', 'id': 'speedtest', 'svg': speedtest_svg, 'color': 'indigo'})

    # 备份
    svg = '''
    <svg t="1660720525544" class="icon" viewBox="0 0 1024 1024" version="1.1" xmlns="http://www.w3.org/2000/svg" p-id="1559" width="16" height="16">
    <path d="M646 1024H100A100 100 0 0 1 0 924V258a100 100 0 0 1 100-100h546a100 100 0 0 1 100 100v31a40 40 0 1 1-80 0v-31a20 20 0 0 0-20-20H100a20 20 0 0 0-20 20v666a20 20 0 0 0 20 20h546a20 20 0 0 0 20-20V713a40 40 0 0 1 80 0v211a100 100 0 0 1-100 100z" fill="#ffffff" p-id="1560"></path>
    <path d="M924 866H806a40 40 0 0 1 0-80h118a20 20 0 0 0 20-20V100a20 20 0 0 0-20-20H378a20 20 0 0 0-20 20v8a40 40 0 0 1-80 0v-8A100 100 0 0 1 378 0h546a100 100 0 0 1 100 100v666a100 100 0 0 1-100 100z" fill="#ffffff" p-id="1561"></path>
    <path d="M469 887a40 40 0 0 1-27-10L152 618a40 40 0 0 1 1-60l290-248a40 40 0 0 1 66 30v128a367 367 0 0 0 241-128l94-111a40 40 0 0 1 70 35l-26 109a430 430 0 0 1-379 332v142a40 40 0 0 1-40 40zM240 589l189 169v-91a40 40 0 0 1 40-40c144 0 269-85 323-214a447 447 0 0 1-323 137 40 40 0 0 1-40-40v-83z" fill="#ffffff" p-id="1562"></path>
    </svg>
    '''
    scheduler_cfg_list.append(
        {'name': '备份&恢复', 'time': '', 'state': 'OFF', 'id': 'backup', 'svg': svg, 'color': 'green'})
    return render_template("service.html",
                           Count=len(scheduler_cfg_list),
                           RuleGroups=RuleGroups,
                           SchedulerTasks=scheduler_cfg_list,
                           NetTestTargets=targets,
                           NetTestAnimeTargets=anime_targets,
                           SpeedTestTargets=speedtest_targets)


# 历史记录页面
@App.route('/history', methods=['POST', 'GET'])
@login_required
def history():
    pagenum = request.args.get("pagenum")
    keyword = request.args.get("s") or ""
    current_page = request.args.get("page")
    Result = WebAction().get_transfer_history({"keyword": keyword, "page": current_page, "pagenum": pagenum})
    if Result.get("totalPage") <= 5:
        StartPage = 1
        EndPage = Result.get("totalPage")
    else:
        if Result.get("currentPage") <= 3:
            StartPage = 1
            EndPage = 5
        elif Result.get("currentPage") >= Result.get("totalPage") - 2:
            StartPage = Result.get("totalPage") - 4
            EndPage = Result.get("totalPage")
        else:
            StartPage = Result.get("currentPage") - 2
            if Result.get("totalPage") > Result.get("currentPage") + 2:
                EndPage = Result.get("currentPage") + 2
            else:
                EndPage = Result.get("totalPage")
    PageRange = range(StartPage, EndPage + 1)

    return render_template("rename/history.html",
                           TotalCount=Result.get("total"),
                           Count=len(Result.get("result")),
                           Historys=Result.get("result"),
                           Search=keyword,
                           CurrentPage=Result.get("currentPage"),
                           TotalPage=Result.get("totalPage"),
                           PageRange=PageRange,
                           PageNum=Result.get("currentPage"))


# TMDB缓存页面
@App.route('/tmdbcache', methods=['POST', 'GET'])
@login_required
def tmdbcache():
    page_num = request.args.get("pagenum")
    if not page_num:
        page_num = 30
    search_str = request.args.get("s")
    if not search_str:
        search_str = ""
    current_page = request.args.get("page")
    if not current_page:
        current_page = 1
    else:
        current_page = int(current_page)
    total_count, tmdb_caches = MetaHelper().dump_meta_data(search_str, current_page, page_num)

    total_page = floor(total_count / page_num) + 1

    if total_page <= 5:
        start_page = 1
        end_page = total_page
    else:
        if current_page <= 3:
            start_page = 1
            end_page = 5
        else:
            start_page = current_page - 3
            if total_page > current_page + 3:
                end_page = current_page + 3
            else:
                end_page = total_page

    page_range = range(start_page, end_page + 1)

    return render_template("rename/tmdbcache.html",
                           TotalCount=total_count,
                           Count=len(tmdb_caches),
                           TmdbCaches=tmdb_caches,
                           Search=search_str,
                           CurrentPage=current_page,
                           TotalPage=total_page,
                           PageRange=page_range,
                           PageNum=page_num)


# 手工识别页面
@App.route('/unidentification', methods=['POST', 'GET'])
@login_required
def unidentification():
    Items = WebAction().get_unknown_list().get("items")
    return render_template("rename/unidentification.html",
                           TotalCount=len(Items),
                           Items=Items)


# 文件管理页面
@App.route('/mediafile', methods=['POST', 'GET'])
@login_required
def mediafile():
    download_dirs = Downloader().get_download_visit_dirs()
    if download_dirs:
        try:
            DirD = os.path.commonpath(download_dirs).replace("\\", "/")
        except Exception as err:
            print(str(err))
            DirD = "/"
    else:
        DirD = "/"
    DirR = request.args.get("dir")
    return render_template("rename/mediafile.html",
                           Dir=DirR or DirD,
                           MediaServerType=Config().get_config('media').get('media_server') or "emby")


# 媒体库字幕管理页面
@App.route('/medialibrary', methods=['POST', 'GET'])
@login_required
def medialibrary():
    return render_template("rename/medialibrary.html",
                           MediaServerType=Config().get_config('media').get('media_server') or "emby")


# 基础设置页面
@App.route('/basic', methods=['POST', 'GET'])
@login_required
def basic():
    # Read canonical values so a legacy scalar cannot break settings rendering.
    proxies = Config().get_proxies()
    proxy = (proxies.get("http") or proxies.get("https") or proxies.get("all")) if isinstance(proxies, dict) else None
    if proxy:
        proxy = proxy.replace("http://", "")
    RmtModeDict = WebAction().get_rmt_modes()
    CustomScriptCfg = SystemConfig().get_system_config("CustomScript")
    return render_template("setting/basic.html",
                           Config=Config().get_config(),
                           Proxy=proxy,
                           RmtModeDict=RmtModeDict,
                           CustomScriptCfg=CustomScriptCfg)


# 自定义识别词设置页面
@App.route('/customwords', methods=['POST', 'GET'])
@login_required
def customwords():
    groups = WebAction().get_customwords().get("result")
    return render_template("setting/customwords.html",
                           Groups=groups,
                           GroupsCount=len(groups))


# 目录同步页面
@App.route('/directorysync', methods=['POST', 'GET'])
@login_required
def directorysync():
    RmtModeDict = WebAction().get_rmt_modes()
    SyncPaths = WebAction().get_directorysync().get("result")
    return render_template("setting/directorysync.html",
                           SyncPaths=SyncPaths,
                           SyncCount=len(SyncPaths),
                           RmtModeDict=RmtModeDict)


# 豆瓣页面
@App.route('/douban', methods=['POST', 'GET'])
@login_required
def douban():
    DoubanHistory = WebAction().get_douban_history().get("result")
    return render_template("setting/douban.html",
                           Config=Config().get_config(),
                           HistoryCount=len(DoubanHistory),
                           DoubanHistory=DoubanHistory)


# 下载器页面
@App.route('/downloader', methods=['POST', 'GET'])
@login_required
def downloader():
    return render_template("setting/downloader.html",
                           Config=Config().get_config(),
                           SpeedLimitConf=SystemConfig().get_system_config("SpeedLimit") or {},
                           DownloaderConf=ModuleConf.DOWNLOADER_CONF)


# 下载设置页面
@App.route('/download_setting', methods=['POST', 'GET'])
@login_required
def download_setting():
    DownloadSetting = Downloader().get_download_setting()
    DefaultDownloadSetting = Downloader().get_default_download_setting()
    Count = len(DownloadSetting)
    return render_template("setting/download_setting.html",
                           DownloadSetting=DownloadSetting,
                           DefaultDownloadSetting=DefaultDownloadSetting,
                           DownloaderTypes=DownloaderType,
                           Count=Count)


# 索引器页面
@App.route('/indexer', methods=['POST', 'GET'])
@login_required
def indexer():
    indexers = Indexer().get_builtin_indexers(check=False)
    private_count = len([item.id for item in indexers if not item.public])
    public_count = len([item.id for item in indexers if item.public])
    return render_template("setting/indexer.html",
                           Config=Config().get_config(),
                           PrivateCount=private_count,
                           PublicCount=public_count,
                           Indexers=indexers,
                           IndexerConf=ModuleConf.INDEXER_CONF)


# 媒体库页面
@App.route('/library', methods=['POST', 'GET'])
@login_required
def library():
    return render_template("setting/library.html", Config=Config().get_config())


@App.route('/library/items', methods=['POST'])
@login_required
def library_items():
    """
    媒体库项目列表
    """
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        return MediaLibrary().list_items(data)
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return {"code": -1, "msg": str(e)}


@App.route('/library/summary', methods=['POST'])
@login_required
def library_summary():
    """
    字幕状态标签计数，仅读取数据库中的同步记录与字幕状态快照
    """
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        return MediaLibrary().summary_counts(data)
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return {"code": -1, "msg": str(e)}


@App.route('/library/refresh', methods=['POST'])
@login_required
def library_refresh():
    """
    手动刷新当前页：逐项读取媒体服务器最新信息并更新本地记录，不做全量同步
    """
    try:
        data = request.get_json(silent=True) or {}
        return MediaLibrary().refresh_items(data)
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return {"code": -1, "msg": "刷新失败，请稍后重试"}


@App.route('/library/episodes', methods=['POST'])
@login_required
def library_episodes():
    """
    媒体库剧集列表
    """
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        return MediaLibrary().get_episodes(data)
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return {"code": -1, "msg": str(e)}


def _online_subtitle_service():
    from app.helper.online_subtitles import OnlineSubtitles
    config = Config().get_config("subtitle") or {}
    # Online/manual use shares saved credentials even if another automatic
    # downloader is selected or the OpenSubtitles automatic switch is off.
    return OnlineSubtitles((config.get("assrt") or {}).get("token"), opensubtitles=Subtitle().opensubtitles)


def _online_subtitle_signer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(App.secret_key, salt="online-subtitles")


def _online_subtitle_media_path(value):
    path = os.path.realpath(str(value or ""))
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in RMT_MEDIAEXT:
        raise ValueError("请选择可访问的媒体文件")
    if not any(PathUtils.is_path_in_path(os.path.realpath(root), path)
               for root in _get_all_media_library_root_paths()):
        raise ValueError("媒体文件不在媒体库目录范围内")
    return path


@App.route('/library/subtitle/search', methods=['POST'])
@login_required
def library_online_subtitle_search():
    try:
        data = request.get_json(silent=True) or {}
        path = _online_subtitle_media_path(data.get("media_path"))
        items, warnings = _online_subtitle_service().search(data.get("keyword"), path, data.get("provider") or "all", data.get("media") or {})
        results = []
        for item in items:
            result = {key: item[key] for key in ("name", "provider", "format", "language", "hash_match")}
            result["match_label"] = item.get("match_label") or ""
            result["ticket"] = _online_subtitle_signer().dumps({"item": item, "path": path, "user": str(current_user.get_id())})
            results.append(result)
        return {"code": 0, "items": results, "warnings": warnings}
    except ValueError as error:
        return {"code": -1, "msg": str(error)}
    except Exception:
        return {"code": -1, "msg": "在线字幕检索失败，请稍后重试"}


@App.route('/library/subtitle/preview', methods=['POST'])
@login_required
def library_subtitle_preview():
    """
    上传前预估语言与目标文件名；只接收文件名，不读取字幕内容，也不写入任何文件
    """
    try:
        data = request.get_json(silent=True) or {}
        path = _online_subtitle_media_path(data.get("media_path"))
        filenames = data.get("filenames")
        if not isinstance(filenames, list) or not filenames or len(filenames) > 40 \
                or any(not isinstance(name, str) or not name or len(name) > 255 for name in filenames):
            raise ValueError("字幕文件名无效")
        server = str(data.get("server") or "").strip().lower()
        if server not in ("emby", "jellyfin", "plex"):
            server = str((Config().get_config("media") or {}).get("media_server") or "emby").lower()
        return {"code": 0, "items": Subtitle().preview_upload_names(path, filenames, server)}
    except ValueError as error:
        return {"code": -1, "msg": str(error)}
    except Exception as error:
        ExceptionUtils.exception_traceback(error)
        return {"code": -1, "msg": "无法预估字幕文件名"}


@App.route('/library/subtitle/download', methods=['POST'])
@login_required
def library_online_subtitle_download():
    import hashlib
    from io import BytesIO
    from itsdangerous import BadData
    from werkzeug.datastructures import FileStorage
    manager = None
    admitted = False
    try:
        data = request.get_json(silent=True) or {}
        try:
            payload = _online_subtitle_signer().loads(data.get("ticket") or "", max_age=1800)
        except BadData:
            raise ValueError("搜索结果已过期，请重新搜索")
        if payload.get("user") != str(current_user.get_id()):
            raise ValueError("搜索结果无效，请重新搜索")
        path = _online_subtitle_media_path(payload["path"])
        quota_download = payload["item"].get("provider") == "opensubtitles"
        if quota_download and data.get("confirm_quota") is not True:
            raise ValueError("下载 OpenSubtitles 字幕将消耗一次账户配额，请确认后再下载")
        if not quota_download:
            name, content = _online_subtitle_service().files(payload["item"], data.get("member"))
            if content is None:
                return {"code": 0, "members": name}
        server = str((Config().get_config("media") or {}).get("media_server") or "emby").lower()
        if server not in ("emby", "jellyfin", "plex"):
            raise ValueError("全局影视服务器配置无效")
        # Reuse the master's bounded task pipeline: publication, validation,
        # targeted media refresh and SQLite status updates happen in its worker.
        manager = _subtitle_tasks()
        if not quota_download:
            manager.acquire_upload_admission(len(content))
            admitted = True
        roots = _get_all_media_library_root_paths()
        authorization = _path_authorization_snapshot(path, roots)
        if not authorization:
            raise ValueError("目标媒体路径发生变化，请重新选择媒体")
        task_payload = {
            "media_file": path, "target_media_file": path, "canonical_media_file": path,
            "linked_target": True, "rmt_mode": "", "server": server, "align_mode": "none",
            "path_authorization": {"source": authorization, "target": authorization}
        }
        # OpenSubtitles always returns one converted SRT, so irrelevant archive
        # member input must not change its request identity and spend quota again.
        identity = str(data.get("ticket") or "") + "\n" + ("" if quota_download else str(data.get("member") or ""))
        request_id = "online-" + hashlib.sha256(identity.encode()).hexdigest()
        if quota_download:
            def download_files():
                name, content = _online_subtitle_service().files(payload["item"])
                return [FileStorage(stream=BytesIO(content), filename=name)]
            task, reused = manager.submit_download_upload(
                owner=_subtitle_task_owner(), files_factory=download_files, payload=task_payload,
                server=server, request_id=request_id)
            return _subtitle_task_response(task, reused, "字幕已下载并加入处理队列，可在任务中心查看进度")
        task, reused = manager.submit_upload(
            owner=_subtitle_task_owner(),
            files=[FileStorage(stream=BytesIO(content), filename=name)],
            payload=task_payload, server=server,
            request_id=request_id)
        return _subtitle_task_response(task, reused, "字幕已下载并加入处理队列，可在任务中心查看进度")
    except ValueError as error:
        return {"code": -1, "msg": str(error)}
    except Exception as error:
        if getattr(error, "status_code", None):
            return _subtitle_task_error(error)
        return {"code": -1, "msg": "字幕下载或处理失败，请尝试其他字幕结果"}
    finally:
        if admitted and manager is not None:
            manager.release_upload_admission()


@App.route('/library/subtitle/audit', methods=['POST'])
@login_required
def library_subtitle_audit():
    """创建一个有界的后台外挂字幕检测任务。"""
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        category = str(data.get("category") or "").strip().lower()
        subcategory = str(data.get("subcategory") or "").strip()
        mode = str(data.get("mode") or "linked").strip().lower()
        server_type = str(
            data.get("server") or Config().get_config('media').get('media_server') or "emby"
        ).lower()
        if category not in ["movie", "tv", "anime"]:
            return {"code": -1, "msg": "请选择要检测的媒体分类"}, 400
        if server_type not in ["emby", "jellyfin", "plex"]:
            return {"code": -1, "msg": "请选择目标影视服务器"}, 400
        if mode not in ["linked", "deep"]:
            return {"code": -1, "msg": "字幕检测范围无效"}, 400
        deep_confirmed = _request_bool(data.get("deep_confirmed")) \
            or _request_bool(data.get("confirmed"))
        if mode == "deep" and not deep_confirmed:
            return {
                "code": -1,
                "msg": "深度目录扫描需要明确确认",
                "confirmation_required": True
            }, 400
        payload = {
            "category": category,
            "subcategory": subcategory,
            "mode": mode,
            "server": server_type,
            "deep_confirmed": deep_confirmed
        }
        scope_key = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        task, reused = _subtitle_tasks().submit_task(
            "audit",
            owner=_subtitle_task_owner(),
            payload=payload,
            request_id=data.get("request_id"),
            server=server_type,
            scope_key=scope_key,
            dedupe_key=scope_key
        )
        return _subtitle_task_response(task, reused, "已启动字幕检测任务")
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return _subtitle_task_error(e)


@App.route('/library/subtitle/audit/history', methods=['GET'])
@login_required
def library_subtitle_audit_history():
    """从 SQLite 任务记录读取最近 3 次完整或部分检测。"""
    try:
        manager = _subtitle_tasks()
        server_type = str(request.args.get("server") or "").strip().lower()
        if server_type and server_type not in ["emby", "jellyfin", "plex"]:
            return {"code": -1, "msg": "影视服务器配置无效"}, 400
        history = manager.recent_audit_results(server=server_type, limit=3)
        if not history:
            # Before the one-time migration has run, retain read compatibility.
            legacy = MediaLibrary().get_external_subtitle_audit_history()
            if server_type:
                legacy["history"] = [
                    item for item in (legacy.get("history") or [])
                    if str(item.get("server") or "").lower() == server_type
                ][:3]
            return legacy
        return {"code": 0, "history": history[:3]}
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return {"code": -1, "msg": str(e)}


@App.route('/library/subtitle/audit/categories', methods=['GET'])
@login_required
def library_subtitle_audit_categories():
    """读取字幕检测可用的媒体小分类。"""
    try:
        return MediaLibrary().get_external_subtitle_audit_categories()
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return {"code": -1, "msg": str(e)}


def _enqueue_library_subtitle_repair(data, owner):
    """单片和批量入口共用同一套路径授权、任务去重和队列容量检查。"""
    from app.helper.subtitle_tasks import SubtitleTaskError
    media_file = os.path.normpath(str(data.get("media_path") or ""))
    media_config = Config().get_config('media') or {}
    server_type = str(data.get("server") or media_config.get('media_server') or "emby").lower()
    payload = {
        "media_path": media_file,
        "server": server_type,
        "server_item_id": data.get("server_item_id") or "",
        "parent_server_item_id": data.get("parent_server_item_id") or "",
        "library_id": data.get("library_id") or ""
    }
    request_id = str(data.get("request_id") or "").strip()
    manager = _subtitle_tasks(start=False)
    if request_id:
        receipt = manager.get_repair_receipt(owner, request_id, payload)
        if receipt is not None:
            return receipt, True
    if not media_file or not os.path.isfile(media_file):
        raise SubtitleTaskError("媒体文件不存在")
    if os.path.splitext(media_file)[-1].lower() not in RMT_MEDIAEXT:
        raise SubtitleTaskError("请选择有效的媒体文件")
    if not _is_within_media_library(media_file):
        raise SubtitleTaskError("媒体文件不在媒体库目录范围内")
    if server_type not in ["emby", "jellyfin", "plex"]:
        raise SubtitleTaskError("影视服务器配置无效")
    path_authorization = _path_authorization_snapshot(
        media_file, _get_all_media_library_root_paths()
    )
    if not path_authorization:
        raise SubtitleTaskError("媒体文件路径在入队前发生变化，请重试", status_code=409)
    payload["path_authorization"] = {"repair": path_authorization}
    dedupe_key = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return manager.submit_task(
        "repair",
        owner=owner,
        payload=payload,
        request_id=request_id,
        server=server_type,
        dedupe_key=dedupe_key
    )


@App.route('/library/subtitle/repair', methods=['POST'])
@login_required
def library_subtitle_repair():
    """创建单个媒体的外挂字幕二次处理任务。"""
    from app.helper.subtitle_tasks import SubtitleTaskError
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        task, reused = _enqueue_library_subtitle_repair(data, _subtitle_task_owner())
        return _subtitle_task_response(task, reused, "已加入字幕二次处理队列")
    except SubtitleTaskError as error:
        return _subtitle_task_error(error)
    except OperationalError as error:
        if is_database_contention(error):
            return {"code": -1, "msg": "数据库繁忙，请稍后重试"}, 503
        ExceptionUtils.exception_traceback(error)
        return {"code": -1, "msg": "修复请求未能确认，请在任务中心核对"}, 500
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return _subtitle_task_error(e)


@App.route('/library/subtitle/repair/batch', methods=['POST'])
@login_required
def library_subtitle_repair_batch():
    from app.helper.subtitle_tasks import SubtitleTaskError
    from app.db.transactions import DatabaseBusy, DatabaseContention
    data = request.get_json(silent=True)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not 1 <= len(items) <= 18 or not all(isinstance(item, dict) for item in items):
        return {"code": -1, "msg": "请选择本页 1 至 18 部电影"}, 400

    owner = _subtitle_task_owner()
    results = []
    # 每部电影独立入队；后续文件失效或队列满时，已受理的任务仍可在任务中心跟踪。
    for index, item in enumerate(items):
        try:
            task, reused = _enqueue_library_subtitle_repair(item, owner)
            results.append({"task_id": task["task_id"], "status": task["status"], "reused": reused})
        except Exception as error:
            if isinstance(error, DatabaseContention) or is_database_contention(error):
                # 同一写库或回执查询被锁后，不对余下每部电影再等一次 SQLite 超时。
                results.append({"error": "数据库繁忙，本次提交待重试", "retryable": True})
                results.extend({"error": "数据库繁忙，本次未尝试提交", "retryable": True} for _ in items[index + 1:])
                break
            if isinstance(error, (SubtitleTaskError, DatabaseBusy)):
                results.append({"error": str(error)})
            else:
                ExceptionUtils.exception_traceback(error)
                results.append({"error": "提交结果未确认，请在任务中心核对", "unconfirmed": True})
    return {"code": 0, "results": results}


_LIBRARY_IMAGE_TYPES = ("Primary", "Backdrop", "Thumb", "Logo", "Banner", "Art")
_LIBRARY_IMAGE_TAG = re.compile(r"[A-Za-z0-9._-]{1,128}")
_LIBRARY_IMAGE_ID = re.compile(r"[A-Za-z0-9._:/-]{1,200}")
_LIBRARY_THUMB_WIDTH = 320
_LIBRARY_THUMB_QUALITY = 85


def _library_image_item_id(itemid):
    """
    规范化海报路由中的项目ID。Emby/Jellyfin的ID只允许单段；Plex的ID是
    /library/metadata/N 形式的路径，路由中省略了开头的斜杠。
    """
    itemid = str(itemid or "")
    if not _LIBRARY_IMAGE_ID.fullmatch(itemid) or ".." in itemid.split("/"):
        return ""
    server_type = MediaServer().get_type()
    if str(getattr(server_type, "value", "")).lower() == "plex":
        return "/" + itemid.lstrip("/")
    return "" if "/" in itemid else itemid


@App.route('/library/image/<path:itemid>', methods=['GET'])
@login_required
def library_image(itemid):
    """
    代理媒体服务器封面，避免前端暴露媒体服务器API Key
    """
    def not_found():
        response = make_response("", 404)
        response.headers["Cache-Control"] = "private, max-age=300"
        return response

    try:
        itemid = _library_image_item_id(itemid)
        if not itemid:
            return not_found()
        image_type = request.args.get("type") or "Primary"
        if image_type not in _LIBRARY_IMAGE_TYPES:
            return not_found()
        tag = request.args.get("tag") or ""
        if not _LIBRARY_IMAGE_TAG.fullmatch(tag):
            tag = ""
        try:
            res = MediaServer().get_item_image(
                itemid, image_type, max_width=_LIBRARY_THUMB_WIDTH,
                quality=_LIBRARY_THUMB_QUALITY, tag=tag or None)
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            res = None
        content_type = (res.headers.get("Content-Type") or "") if res else ""
        if not res or res.status_code != 200 or not content_type.lower().startswith("image/"):
            poster_file = MediaLibrary().get_local_poster_file(itemid)
            if poster_file:
                # Local fallback files can change without a version: revalidate.
                response = send_file(poster_file)
                response.headers["Cache-Control"] = "private, no-cache"
                return response
            return not_found()
        response = make_response(res.content)
        response.headers["Content-Type"] = content_type
        # A versioned URL changes whenever the server's poster changes, so the
        # browser may keep it; unversioned posters keep the short cache.
        response.headers["Cache-Control"] = (
            "private, max-age=31536000, immutable" if tag else "private, max-age=3600")
        return response
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return not_found()


# 媒体服务器页面
@App.route('/mediaserver', methods=['POST', 'GET'])
@login_required
def mediaserver():
    return render_template("setting/mediaserver.html",
                           Config=Config().get_config(),
                           MediaServerConf=ModuleConf.MEDIASERVER_CONF)


# 通知消息页面
@App.route('/notification', methods=['POST', 'GET'])
@login_required
def notification():
    MessageClients = Message().get_message_client_info()
    Channels = ModuleConf.MESSAGE_CONF.get("client")
    Switchs = ModuleConf.MESSAGE_CONF.get("switch")
    return render_template("setting/notification.html",
                           Channels=Channels,
                           Switchs=Switchs,
                           ClientCount=len(MessageClients),
                           MessageClients=MessageClients)


# 字幕设置页面
@App.route('/subtitle', methods=['POST', 'GET'])
@login_required
def subtitle():
    try:
        auto_download_usage = Subtitle().get_auto_download_usage()
    except Exception as err:
        # The usage line is informational; a database error must not hide the settings.
        ExceptionUtils.exception_traceback(err)
        auto_download_usage = None
    return render_template("setting/subtitle.html",
                           Config=Config().get_config(),
                           AutoDownloadUsage=auto_download_usage)


# 字幕库的独立任务设置页；同时支持直接读取与 navmenu 的 POST 页面加载。
@App.route('/subtitle_task_settings', methods=['POST', 'GET'])
@login_required
def subtitle_task_settings_page():
    return render_template("setting/subtitle_task_settings.html")


# 用户管理页面
@App.route('/users', methods=['POST', 'GET'])
@login_required
def users():
    Users = WebAction().get_users().get("result")
    return render_template("setting/users.html", Users=Users, UserCount=len(Users))


# 过滤规则设置页面
@App.route('/filterrule', methods=['POST', 'GET'])
@login_required
def filterrule():
    result = WebAction().get_filterrules()
    return render_template("setting/filterrule.html",
                           Count=len(result.get("ruleGroups")),
                           RuleGroups=result.get("ruleGroups"),
                           Init_RuleGroups=result.get("initRules"))


# 自定义订阅页面
@App.route('/user_rss', methods=['POST', 'GET'])
@login_required
def user_rss():
    Tasks = RssChecker().get_rsstask_info()
    RssParsers = RssChecker().get_userrss_parser()
    RuleGroups = {str(group["id"]): group["name"] for group in Filter().get_rule_groups()}
    DownloadSettings = {did: attr["name"] for did, attr in Downloader().get_download_setting().items()}
    RestypeDict = ModuleConf.TORRENT_SEARCH_PARAMS.get("restype")
    PixDict = ModuleConf.TORRENT_SEARCH_PARAMS.get("pix")
    return render_template("rss/user_rss.html",
                           Tasks=Tasks,
                           Count=len(Tasks),
                           RssParsers=RssParsers,
                           RuleGroups=RuleGroups,
                           RestypeDict=RestypeDict,
                           PixDict=PixDict,
                           DownloadSettings=DownloadSettings)


# RSS解析器页面
@App.route('/rss_parser', methods=['POST', 'GET'])
@login_required
def rss_parser():
    RssParsers = RssChecker().get_userrss_parser()
    return render_template("rss/rss_parser.html",
                           RssParsers=RssParsers,
                           Count=len(RssParsers))


# 事件响应
@App.route('/do', methods=['POST'])
@action_login_check
def do():
    try:
        cmd = request.form.get("cmd")
        data = request.form.get("data")
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return {"code": -1, "msg": str(e)}
    if data:
        data = json.loads(data)
    return WebAction().action(cmd, data)


# 目录事件响应
@App.route('/dirlist', methods=['POST'])
@login_required
def dirlist():
    r = ['<ul class="jqueryFileTree" style="display: none;">']
    try:
        r = ['<ul class="jqueryFileTree" style="display: none;">']
        in_dir = request.form.get('dir')
        ft = request.form.get("filter")
        if not in_dir or in_dir == "/":
            if SystemUtils.get_system() == OsType.WINDOWS:
                partitions = SystemUtils.get_windows_drives()
                if partitions:
                    dirs = partitions
                else:
                    dirs = [os.path.join("C:/", f) for f in os.listdir("C:/")]
            else:
                dirs = [os.path.join("/", f) for f in os.listdir("/")]
        else:
            d = os.path.normpath(urllib.parse.unquote(in_dir))
            if not os.path.isdir(d):
                d = os.path.dirname(d)
            dirs = [os.path.join(d, f) for f in os.listdir(d)]
        for ff in dirs:
            f = os.path.basename(ff)
            if not f:
                f = ff
            if os.path.isdir(ff):
                r.append('<li class="directory collapsed"><a rel="%s/">%s</a></li>' % (
                    escape(ff.replace("\\", "/"), quote=True), escape(f.replace("\\", "/"))))
            else:
                if ft != "HIDE_FILES_FILTER":
                    e = os.path.splitext(f)[1][1:]
                    r.append('<li class="file ext_%s"><a rel="%s">%s</a></li>' % (
                        escape(e, quote=True), escape(ff.replace("\\", "/"), quote=True),
                        escape(f.replace("\\", "/"))))
        r.append('</ul>')
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        # OS errors also contain user-supplied paths; they are text, never markup.
        r.append('加载路径失败: %s' % escape(str(e)))
    r.append('</ul>')
    return make_response(''.join(r), 200)


# 禁止搜索引擎
@App.route('/robots.txt', methods=['GET', 'POST'])
def robots():
    return send_from_directory("", "robots.txt")


# 响应企业微信消息
@App.route('/wechat', methods=['GET', 'POST'])
def wechat():
    # 当前在用的交互渠道
    interactive_client = Message().get_interactive_client(SearchType.WX)
    if not interactive_client:
        return make_response("NAStool没有启用微信交互", 200)
    conf = interactive_client.get("config")
    sToken = conf.get('token')
    sEncodingAESKey = conf.get('encodingAESKey')
    sCorpID = conf.get('corpid')
    if not sToken or not sEncodingAESKey or not sCorpID:
        return
    wxcpt = WXBizMsgCrypt(sToken, sEncodingAESKey, sCorpID)
    sVerifyMsgSig = request.args.get("msg_signature")
    sVerifyTimeStamp = request.args.get("timestamp")
    sVerifyNonce = request.args.get("nonce")

    if request.method == 'GET':
        if not sVerifyMsgSig and not sVerifyTimeStamp and not sVerifyNonce:
            return "NAStool微信交互服务正常！<br>微信回调配置步聚：<br>1、在微信企业应用接收消息设置页面生成Token和EncodingAESKey并填入设置->消息通知->微信对应项，打开微信交互开关。<br>2、保存并重启本工具，保存并重启本工具，保存并重启本工具。<br>3、在微信企业应用接收消息设置页面输入此地址：http(s)://IP:PORT/wechat（IP、PORT替换为本工具的外网访问地址及端口，需要有公网IP并做好端口转发，最好有域名）。"
        sVerifyEchoStr = request.args.get("echostr")
        log.debug("收到微信验证请求: echostr= %s" % sVerifyEchoStr)
        ret, sEchoStr = wxcpt.VerifyURL(sVerifyMsgSig, sVerifyTimeStamp, sVerifyNonce, sVerifyEchoStr)
        if ret != 0:
            log.error("微信请求验证失败 VerifyURL ret: %s" % str(ret))
        # 验证URL成功，将sEchoStr返回给企业号
        return sEchoStr
    else:
        try:
            sReqData = request.data
            log.debug("收到微信消息：%s" % str(sReqData))
            ret, sMsg = wxcpt.DecryptMsg(sReqData, sVerifyMsgSig, sVerifyTimeStamp, sVerifyNonce)
            if ret != 0:
                log.error("解密微信消息失败 DecryptMsg ret = %s" % str(ret))
                return make_response("ok", 200)
            # 解析XML报文
            """
            1、消息格式：
            <xml>
               <ToUserName><![CDATA[toUser]]></ToUserName>
               <FromUserName><![CDATA[fromUser]]></FromUserName> 
               <CreateTime>1348831860</CreateTime>
               <MsgType><![CDATA[text]]></MsgType>
               <Content><![CDATA[this is a test]]></Content>
               <MsgId>1234567890123456</MsgId>
               <AgentID>1</AgentID>
            </xml>
            2、事件格式：
            <xml>
                <ToUserName><![CDATA[toUser]]></ToUserName>
                <FromUserName><![CDATA[UserID]]></FromUserName>
                <CreateTime>1348831860</CreateTime>
                <MsgType><![CDATA[event]]></MsgType>
                <Event><![CDATA[subscribe]]></Event>
                <AgentID>1</AgentID>
            </xml>            
            """
            dom_tree = xml.dom.minidom.parseString(sMsg.decode('UTF-8'))
            root_node = dom_tree.documentElement
            # 消息类型
            msg_type = DomUtils.tag_value(root_node, "MsgType")
            # 用户ID
            user_id = DomUtils.tag_value(root_node, "FromUserName")
            # 没的消息类型和用户ID的消息不要
            if not msg_type or not user_id:
                log.info("收到微信心跳报文...")
                return make_response("ok", 200)
            # 解析消息内容
            content = ""
            if msg_type == "event":
                # 事件消息
                event_key = DomUtils.tag_value(root_node, "EventKey")
                if event_key:
                    log.info("点击菜单：%s" % event_key)
                    keys = event_key.split('#')
                    if len(keys) > 2:
                        content = ModuleConf.WECHAT_MENU.get(keys[2])
            elif msg_type == "text":
                # 文本消息
                content = DomUtils.tag_value(root_node, "Content", default="")
            if content:
                # 处理消息内容
                WebAction().handle_message_job(msg=content,
                                               in_from=SearchType.WX,
                                               user_id=user_id,
                                               user_name=user_id)
            return make_response(content, 200)
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            log.error("微信消息处理发生错误：%s - %s" % (str(err), traceback.format_exc()))
            return make_response("ok", 200)


def _queue_media_webhook(event_action, limit_action, payload):
    """Reserve both callbacks together in the interactive queue before ack."""
    try:
        ThreadHelper().start_threads([
            (event_action, (payload,)), (limit_action, (payload,))
        ], pool='interactive')
    except TaskQueueFull as error:
        # A retriable response prevents silently losing half of a paired event
        # when background traffic has exhausted admission capacity.
        return str(error), 503, {'Retry-After': '5'}
    return 'Ok'


# Plex Webhook
@App.route('/plex', methods=['POST'])
def plex_webhook():
    if not SecurityHelper().check_mediaserver_ip(request.remote_addr):
        log.warn(f"非法IP地址的媒体服务器消息通知：{request.remote_addr}")
        return '不允许的IP地址请求'
    request_json = json.loads(request.form.get('payload', {}))
    log.debug("收到Plex Webhook报文：%s" % str(request_json))
    return _queue_media_webhook(WebhookEvent().plex_action,
                                SpeedLimiter().plex_action, request_json)


# Jellyfin Webhook
@App.route('/jellyfin', methods=['POST'])
def jellyfin_webhook():
    if not SecurityHelper().check_mediaserver_ip(request.remote_addr):
        log.warn(f"非法IP地址的媒体服务器消息通知：{request.remote_addr}")
        return '不允许的IP地址请求'
    request_json = request.get_json()
    log.debug("收到Jellyfin Webhook报文：%s" % str(request_json))
    return _queue_media_webhook(WebhookEvent().jellyfin_action,
                                SpeedLimiter().jellyfin_action, request_json)


@App.route('/emby', methods=['POST'])
# Emby Webhook
def emby_webhook():
    if not SecurityHelper().check_mediaserver_ip(request.remote_addr):
        log.warn(f"非法IP地址的媒体服务器消息通知：{request.remote_addr}")
        return '不允许的IP地址请求'
    request_json = json.loads(request.form.get('data', {}))
    log.debug("收到Emby Webhook报文：%s" % str(request_json))
    return _queue_media_webhook(WebhookEvent().emby_action,
                                SpeedLimiter().emby_action, request_json)


# Telegram消息响应
@App.route('/telegram', methods=['POST', 'GET'])
def telegram():
    """
    {
        'update_id': ,
        'message': {
            'message_id': ,
            'from': {
                'id': ,
                'is_bot': False,
                'first_name': '',
                'username': '',
                'language_code': 'zh-hans'
            },
            'chat': {
                'id': ,
                'first_name': '',
                'username': '',
                'type': 'private'
            },
            'date': ,
            'text': ''
        }
    }
    """
    # 当前在用的交互渠道
    interactive_client = Message().get_interactive_client(SearchType.TG)
    if not interactive_client:
        return 'NAStool未启用Telegram交互'
    msg_json = request.get_json()
    if not SecurityHelper().check_telegram_ip(request.remote_addr):
        log.error("收到来自 %s 的非法Telegram消息：%s" % (request.remote_addr, msg_json))
        return '不允许的IP地址请求'
    if msg_json:
        client = interactive_client['client']
        callback = msg_json.get('callback_query')
        message = msg_json.get('message', {})
        actor = callback.get('from', {}) if callback else message.get('from', {})
        user_id = actor.get('id')
        text = message.get('text') or ''
        allowed = client.get_admin() if text.startswith('/') else client.get_users()
        if str(user_id) not in allowed:
            if callback:
                client.answer_search_callback(callback['id'], '你没有使用此机器人的权限')
            return '不允许的用户'
        from web.backend.telegram_search import TelegramSearch
        try:
            if callback:
                TelegramSearch().callback(callback)
            elif text:
                # Preserve existing service commands, subscriptions and direct
                # links. Movie searches use isolated message-bound sessions.
                from web.backend.search_torrents import SEARCH_MEDIA_TYPE
                numeric_choice = text.isdigit() and int(text) < 10
                legacy = (text.startswith(('/', '订阅', 'http', 'magnet:')) or
                          (numeric_choice and not message.get('reply_to_message') and
                           SEARCH_MEDIA_TYPE.get(user_id) == 'SUBSCRIBE'))
                if legacy:
                    WebAction().handle_message_job(msg=text, in_from=SearchType.TG,
                                                   user_id=user_id, user_name=actor.get('username'))
                else:
                    if not numeric_choice:
                        # Numeric film titles also start a new search rather
                        # than continuing a previous subscription selection.
                        # A new session search supersedes legacy numeric-reply
                        # mode, but never replaces another session's candidates.
                        SEARCH_MEDIA_TYPE[user_id] = 'SESSION_SEARCH'
                    TelegramSearch().receive(text, user_id, message.get('chat', {}).get('id', user_id),
                                             actor.get('username'), msg_json.get('update_id'),
                                             message.get('reply_to_message', {}).get('message_id'))
        except TaskQueueFull:
            if callback:
                client.answer_search_callback(callback['id'], '任务队列繁忙，请稍后重试')
            return 'Busy', 503
        except RuntimeError:
            # A transport failure must not consume a webhook update as success.
            return 'Telegram unavailable', 503
    return 'Ok'


# Synology Chat消息响应
@App.route('/synology', methods=['POST', 'GET'])
def synology():
    """
    token: bot token
    user_id
    username
    post_id
    timestamp
    text
    """
    # 当前在用的交互渠道
    interactive_client = Message().get_interactive_client(SearchType.SYNOLOGY)
    if not interactive_client:
        return 'NAStool未启用Synology Chat交互'
    msg_data = request.form
    if not SecurityHelper().check_synology_ip(request.remote_addr):
        log.error("收到来自 %s 的非法Synology Chat消息：%s" % (request.remote_addr, msg_data))
        return '不允许的IP地址请求'
    if msg_data:
        token = msg_data.get("token")
        if not interactive_client.get("client").check_token(token):
            log.error("收到来自 %s 的非法Synology Chat消息：token校验不通过！" % request.remote_addr)
            return 'token校验不通过'
        text = msg_data.get("text")
        user_id = int(msg_data.get("user_id"))
        log.info("收到Synology Chat消息：from=%s, text=%s" % (user_id, text))
        # 获取用户名
        user_name = msg_data.get("username")
        if text:
            WebAction().handle_message_job(msg=text,
                                           in_from=SearchType.SYNOLOGY,
                                           user_id=user_id,
                                           user_name=user_name)
    return 'Ok'


# Slack消息响应
@App.route('/slack', methods=['POST'])
def slack():
    """
    # 消息
    {
        'client_msg_id': '',
        'type': 'message',
        'text': 'hello',
        'user': '',
        'ts': '1670143568.444289',
        'blocks': [{
            'type': 'rich_text',
            'block_id': 'i2j+',
            'elements': [{
                'type': 'rich_text_section',
                'elements': [{
                    'type': 'text',
                    'text': 'hello'
                }]
            }]
        }],
        'team': '',
        'client': '',
        'event_ts': '1670143568.444289',
        'channel_type': 'im'
    }
    # 快捷方式
    {
      "type": "shortcut",
      "token": "XXXXXXXXXXXXX",
      "action_ts": "1581106241.371594",
      "team": {
        "id": "TXXXXXXXX",
        "domain": "shortcuts-test"
      },
      "user": {
        "id": "UXXXXXXXXX",
        "username": "aman",
        "team_id": "TXXXXXXXX"
      },
      "callback_id": "shortcut_create_task",
      "trigger_id": "944799105734.773906753841.38b5894552bdd4a780554ee59d1f3638"
    }
    # 按钮点击
    {
      "type": "block_actions",
      "team": {
        "id": "T9TK3CUKW",
        "domain": "example"
      },
      "user": {
        "id": "UA8RXUSPL",
        "username": "jtorrance",
        "team_id": "T9TK3CUKW"
      },
      "api_app_id": "AABA1ABCD",
      "token": "9s8d9as89d8as9d8as989",
      "container": {
        "type": "message_attachment",
        "message_ts": "1548261231.000200",
        "attachment_id": 1,
        "channel_id": "CBR2V3XEX",
        "is_ephemeral": false,
        "is_app_unfurl": false
      },
      "trigger_id": "12321423423.333649436676.d8c1bb837935619ccad0f624c448ffb3",
      "client": {
        "id": "CBR2V3XEX",
        "name": "review-updates"
      },
      "message": {
        "bot_id": "BAH5CA16Z",
        "type": "message",
        "text": "This content can't be displayed.",
        "user": "UAJ2RU415",
        "ts": "1548261231.000200",
        ...
      },
      "response_url": "https://hooks.slack.com/actions/AABA1ABCD/1232321423432/D09sSasdasdAS9091209",
      "actions": [
        {
          "action_id": "WaXA",
          "block_id": "=qXel",
          "text": {
            "type": "plain_text",
            "text": "View",
            "emoji": true
          },
          "value": "click_me_123",
          "type": "button",
          "action_ts": "1548426417.840180"
        }
      ]
    }
    """
    # 只有本地转发请求能访问
    if not SecurityHelper().check_slack_ip(request.remote_addr):
        log.warn(f"非法IP地址的Slack消息通知：{request.remote_addr}")
        return '不允许的IP地址请求'

    # 当前在用的交互渠道
    interactive_client = Message().get_interactive_client(SearchType.SLACK)
    if not interactive_client:
        return 'NAStool未启用Slack交互'
    msg_json = request.get_json()
    if msg_json:
        if msg_json.get("type") == "message":
            channel = msg_json.get("client")
            text = msg_json.get("text")
            username = ""
        elif msg_json.get("type") == "block_actions":
            channel = msg_json.get("client", {}).get("id")
            text = msg_json.get("actions")[0].get("value")
            username = msg_json.get("user", {}).get("name")
        elif msg_json.get("type") == "event_callback":
            channel = msg_json.get("event", {}).get("client")
            text = re.sub(r"<@[0-9A-Z]+>", "", msg_json.get("event", {}).get("text"), flags=re.IGNORECASE).strip()
            username = ""
        elif msg_json.get("type") == "shortcut":
            channel = ""
            text = msg_json.get("callback_id")
            username = msg_json.get("user", {}).get("username")
        else:
            return "Error"
        WebAction().handle_message_job(msg=text,
                                       in_from=SearchType.SLACK,
                                       user_id=channel,
                                       user_name=username)
    return "Ok"


# Jellyseerr Overseerr订阅接口
@App.route('/subscribe', methods=['POST', 'GET'])
@require_auth
def subscribe():
    """
    {
        "notification_type": "{{notification_type}}",
        "event": "{{event}}",
        "subject": "{{subject}}",
        "message": "{{message}}",
        "image": "{{image}}",
        "{{media}}": {
            "media_type": "{{media_type}}",
            "tmdbId": "{{media_tmdbid}}",
            "tvdbId": "{{media_tvdbid}}",
            "status": "{{media_status}}",
            "status4k": "{{media_status4k}}"
        },
        "{{request}}": {
            "request_id": "{{request_id}}",
            "requestedBy_email": "{{requestedBy_email}}",
            "requestedBy_username": "{{requestedBy_username}}",
            "requestedBy_avatar": "{{requestedBy_avatar}}"
        },
        "{{issue}}": {
            "issue_id": "{{issue_id}}",
            "issue_type": "{{issue_type}}",
            "issue_status": "{{issue_status}}",
            "reportedBy_email": "{{reportedBy_email}}",
            "reportedBy_username": "{{reportedBy_username}}",
            "reportedBy_avatar": "{{reportedBy_avatar}}"
        },
        "{{comment}}": {
            "comment_message": "{{comment_message}}",
            "commentedBy_email": "{{commentedBy_email}}",
            "commentedBy_username": "{{commentedBy_username}}",
            "commentedBy_avatar": "{{commentedBy_avatar}}"
        },
        "{{extra}}": []
    }
    """
    req_json = request.get_json()
    if not req_json:
        return make_response("非法请求！", 400)
    notification_type = req_json.get("notification_type")
    if notification_type not in ["MEDIA_APPROVED", "MEDIA_AUTO_APPROVED"]:
        return make_response("ok", 200)
    subject = req_json.get("subject")
    media_type = MediaType.MOVIE if req_json.get("media", {}).get("media_type") == "movie" else MediaType.TV
    tmdbId = req_json.get("media", {}).get("tmdbId")
    if not media_type or not tmdbId or not subject:
        return make_response("请求参数不正确！", 500)
    # 添加订阅
    code = 0
    msg = "ok"
    meta_info = MetaInfo(title=subject, mtype=media_type)
    if media_type == MediaType.MOVIE:
        code, msg, meta_info = Subscribe().add_rss_subscribe(mtype=media_type,
                                                             name=meta_info.get_name(),
                                                             year=meta_info.year,
                                                             mediaid=tmdbId)
        meta_info.user_name = req_json.get("request", {}).get("requestedBy_username")
        Message().send_rss_success_message(in_from=SearchType.API,
                                           media_info=meta_info)
    else:
        seasons = []
        for extra in req_json.get("extra", []):
            if extra.get("name") == "Requested Seasons":
                seasons = [int(str(sea).strip()) for sea in extra.get("value").split(", ") if str(sea).isdigit()]
                break
        for season in seasons:
            code, msg, meta_info = Subscribe().add_rss_subscribe(mtype=media_type,
                                                                 name=meta_info.get_name(),
                                                                 year=meta_info.year,
                                                                 mediaid=tmdbId,
                                                                 season=season)
            Message().send_rss_success_message(in_from=SearchType.API,
                                               media_info=meta_info)
    if code == 0:
        return make_response("ok", 200)
    else:
        return make_response(msg, 500)


# 备份配置文件
@App.route('/backup', methods=['POST'])
@login_required
def backup():
    """Return private Online Backup snapshots, never a copy of a hot database."""
    from app.db.backup import create_backup
    from app.db.transactions import DatabaseBusy, DatabaseWriteError
    try:
        archive = create_backup(Config().get_config_path())
    except (DatabaseBusy, DatabaseWriteError) as error:
        return make_response(str(error), 503)
    except Exception:
        # Archive/SQLite exception strings can contain paths and parameters.
        log.error('创建一致性备份失败，请检查暂存卷和数据库状态')
        return make_response('创建备份失败，请检查可用空间和数据库状态', 400)
    return send_file(archive)


# 上传文件到服务器
@App.route('/upload', methods=['POST'])
@login_required
def upload():
    """Backup staging remains administrator-only via PAGE_ACTIONS."""
    return _save_web_upload('backup', '.zip')


@App.route('/upload/torrent', methods=['POST'])
@login_required
def upload_torrent():
    """Torrent intake uses download permission, independently of restore access."""
    return _save_web_upload('torrent', '.torrent')


def _save_web_upload(kind, extension):
    try:
        directory = upload_directory(Config().get_temp_path(), kind, current_user.get_id())
        return save_upload(request.files['file'], directory, extension)
    except (ValueError, KeyError):
        return {"code": 1, "msg": "上传文件名或类型无效", "filepath": ""}, 400
    except OSError:
        return {"code": 1, "msg": "上传失败，请检查暂存目录", "filepath": ""}, 400


def _get_all_media_library_root_paths():
    """汇总所有已配置的媒体库根路径（电影/电视剧/动漫）"""
    media = Config().get_config('media') or {}
    roots = []
    for key in ("movie_path", "tv_path", "anime_path"):
        val = media.get(key)
        if val:
            roots.extend(val if isinstance(val, list) else [val])
    return [p for p in roots if p]


def _is_within_roots(path, roots):
    """Require the lexical media file's parent directory inside a trusted root.

    Media-link layouts intentionally use a symlink file in the library that
    points back to a download volume.  Subtitles belong beside that lexical
    link, so authorization follows parent directories but not the final file
    symlink.
    """
    if not path:
        return False
    try:
        lexical_path = os.path.abspath(os.path.normpath(path))
        candidate = os.path.normcase(os.path.realpath(os.path.dirname(lexical_path)))
    except (OSError, ValueError, TypeError):
        return False
    for root in roots or []:
        try:
            real_root = os.path.normcase(os.path.realpath(os.path.abspath(root)))
            if os.path.commonpath([real_root, candidate]) == real_root:
                return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def _is_within_media_library(path):
    """判断路径是否在任一媒体库根目录范围内"""
    return _is_within_roots(path, _get_all_media_library_root_paths())


def _get_subtitle_upload_source_roots():
    roots = list(_get_all_media_library_root_paths())
    try:
        roots.extend(Downloader().get_download_visit_dirs() or [])
    except Exception as error:
        log.warn("【SubtitleTask】读取下载访问目录失败：%s" % str(error))
    return roots


def _is_allowed_subtitle_upload_source(path):
    """Allow only configured download-visible paths or media-library roots."""
    return _is_within_roots(path, _get_subtitle_upload_source_roots())


def _path_authorization_snapshot(path, roots):
    """Persist lexical placement plus link/referent identities for TOCTOU checks."""
    if not path:
        return None
    try:
        lexical_path = os.path.abspath(os.path.normpath(path))
        parent_real = os.path.normcase(os.path.realpath(os.path.dirname(lexical_path)))
        referent_real = os.path.normcase(os.path.realpath(lexical_path))
        matched_roots = []
        for root in roots or []:
            if not root:
                continue
            try:
                real_root = os.path.normcase(os.path.realpath(os.path.abspath(root)))
                if os.path.commonpath([real_root, parent_real]) == real_root:
                    matched_roots.append(real_root)
            except (OSError, ValueError, TypeError):
                # Different Windows drive letters are expected when media and
                # download libraries span several volumes; keep checking the
                # remaining trusted roots.
                continue
        if not matched_roots or not os.path.isfile(lexical_path):
            return None
        link_stat = os.lstat(lexical_path)
        referent_stat = os.stat(lexical_path)

        def identity(stat_result):
            return {
                "device": int(getattr(stat_result, "st_dev", 0) or 0),
                "inode": int(getattr(stat_result, "st_ino", 0) or 0),
                "size": int(getattr(stat_result, "st_size", 0) or 0),
                "mtime_ns": int(getattr(stat_result, "st_mtime_ns", 0) or 0)
            }

        return {
            "path": lexical_path,
            # Compatibility fields remain readable by pre-upgrade workers.
            "real_path": referent_real,
            "directory": parent_real,
            "parent_real": parent_real,
            "referent_real": referent_real,
            "is_link": bool(os.path.islink(lexical_path)),
            "trusted_roots": sorted(set(matched_roots)),
            "identity": identity(referent_stat),
            "link_identity": identity(link_stat),
            "referent_identity": identity(referent_stat)
        }
    except (OSError, ValueError, TypeError):
        return None


def _subtitle_task_owner():
    return str(current_user.get_id() if current_user.is_authenticated else "")


def _subtitle_task_admin():
    return current_user.is_authenticated and str(current_user.get_id()) == "0"


def _request_bool(value):
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ["1", "true", "yes", "on", "y"]


def _subtitle_tasks(start=True):
    """Lazily register task processors after the application DB is available."""
    from app.helper.subtitle_tasks import get_subtitle_task_manager
    from app.helper.subtitle_task_processors import register_subtitle_task_processors
    manager = get_subtitle_task_manager()
    register_subtitle_task_processors(manager)
    if start:
        manager.start()
    return manager


def _subtitle_task_error(error):
    status = int(getattr(error, "status_code", getattr(error, "code", 500)) or 500)
    if status < 400 or status > 599:
        status = 500
    return {"code": -1, "msg": str(error), "error": str(error)}, status


def _subtitle_task_response(task, reused=False, created_message="已加入字幕任务队列"):
    task = dict(task or {})
    task["reused"] = bool(reused)
    task["deduplicated"] = bool(reused)
    return {
        "code": 0,
        "msg": "已连接到现有字幕任务" if reused else created_message,
        "task_id": task.get("task_id") or task.get("id"),
        "status": task.get("status"),
        "reused": bool(reused),
        "data": task
    }, 200 if reused else 202


# 手动上传字幕：HTTP 只负责流式暂存和入队，规范化/对齐/发布/刷新均在后台执行。
def _upload_season_pack(manager, policy, upload_files):
    """Preview and commit a server-resolved season mapping from a ZIP or selected files."""
    import hashlib
    from contextlib import ExitStack
    from werkzeug.datastructures import FileStorage
    from app.helper.subtitle_season_pack import open_season_source, build_plan

    if not upload_files:
        return {"code": -1, "msg": "请选择 ZIP 字幕包或字幕文件"}, 400
    try:
        season = int(request.form.get("season", ""))
        if not 0 <= season <= 999:
            raise ValueError()
    except (TypeError, ValueError):
        return {"code": -1, "msg": "请先选择具体的一季"}, 400
    server = str(request.form.get("server") or "").lower()
    if server not in ["emby", "jellyfin", "plex"]:
        return {"code": -1, "msg": "请选择有效的影视服务器"}, 400
    align = str(request.form.get("align") or "none").lower()
    if align not in ["none", "auto", "offset", "segmented", "llm"]:
        return {"code": -1, "msg": "字幕对齐模式无效"}, 400
    episodes = MediaLibrary().get_episodes({"item_id": request.form.get("item_id"), "server": server})
    if episodes.get("code") != 0:
        return episodes, 400
    digest = hashlib.sha256()
    total = 0
    for upload_file in upload_files:
        stream = getattr(upload_file, "stream", upload_file)
        stream.seek(0)
        digest.update(str(getattr(upload_file, "filename", "") or "").encode("utf-8", "ignore") + b"\0")
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            total += len(chunk)
            if total > policy["batch_limit_mb"] * 1024 * 1024:
                return {"code": -1, "msg": "字幕文件总大小超过单批总量限制"}, 413
            digest.update(chunk)
        stream.seek(0)
    with open_season_source(upload_files, policy) as (source, members):
        plan = build_plan(members, episodes.get("items") or [], season, digest.hexdigest())
        if request.form.get("upload_mode") == "season_preview":
            return dict(code=0, **plan)
        if request.form.get("plan_id") != plan["plan_id"]:
            return {"code": -1, "msg": "字幕或剧集信息发生变化，请重新预览匹配"}, 409
        selected_values = json.loads(request.form.get("members") or "[]")
        if not isinstance(selected_values, list) or len(selected_values) > 200 or any(not isinstance(value, str) for value in selected_values):
            return {"code": -1, "msg": "字幕文件选择无效"}, 400
        selected = set(selected_values)
        rows = [row for row in plan["rows"] if row["id"] in selected]
        if not rows or len(rows) != len(selected) or any(not row["target"] for row in rows):
            return {"code": -1, "msg": "请选择已匹配的字幕文件"}, 400
        item_limit = min(policy.get("season_max_batch_items", 100),
                         policy["llm_max_batch_items"] if align == "llm" else 200)
        if len(rows) > item_limit:
            return {"code": -1, "msg": f"当前模式最多选择 {item_limit} 个字幕，请减少勾选或调整任务设置"}, 413
        targets = {}
        roots = _get_all_media_library_root_paths()
        with ExitStack() as stack:
            files = []
            for row in rows:
                episode = row["target"]
                media = os.path.normpath(episode["path"])
                if os.path.splitext(media)[-1].lower() not in RMT_MEDIAEXT or not os.path.isfile(media):
                    return {"code": -1, "msg": f"目标剧集不存在：{row['season_episode']}"}, 409
                authorization = _path_authorization_snapshot(media, roots)
                if not authorization:
                    return {"code": -1, "msg": "目标剧集不在已配置的媒体库内，或路径已变化"}, 409
                name = f"{int(row['id']):03d}-" + row["name"].replace("/", "-")
                targets[name] = {
                    "media_file": media, "target_media_file": media,
                    "canonical_media_file": media, "linked_target": True,
                    "server": server, "align_mode": align,
                    "server_item_id": episode.get("server_item_id") or "",
                    "parent_server_item_id": episode.get("parent_server_item_id") or "",
                    "library_id": episode.get("library_id") or "",
                    "path_authorization": {"source": authorization, "target": authorization}
                }
                entry = members[int(row["id"])][1]
                reader = source.open(entry)
                stack.callback(reader.close)
                files.append(FileStorage(reader, filename=name))
            payload = dict(next(iter(targets.values())), season_targets=targets)
            task, reused = manager.submit_upload(
                owner=_subtitle_task_owner(), files=files, payload=payload, server=server,
                request_id="season-" + hashlib.sha256(json.dumps(
                    [request.form.get("request_id"), plan["plan_id"], sorted(selected), align, server]
                ).encode()).hexdigest()
            )
        return _subtitle_task_response(task, reused, f"已匹配 {len(rows)} 个字幕并加入处理队列")


@App.route('/subtitle/upload', methods=['POST'])
@login_required
def upload_subtitle():
    manager = None
    admission_acquired = False
    try:
        upload_type, upload_options = parse_options_header(
            request.environ.get("CONTENT_TYPE", "")
        )
        upload_boundary = upload_options.get("boundary") \
            if upload_type == "multipart/form-data" else None
        try:
            boundary_valid = bool(upload_boundary) \
                and len(str(upload_boundary).encode("ascii", "strict")) <= 70
        except (UnicodeEncodeError, TypeError, ValueError):
            boundary_valid = False
        if upload_type != "multipart/form-data" or not boundary_valid:
            return {"code": -1, "msg": "字幕上传仅接受合法的 multipart/form-data 请求"}, 415
        if request.content_length is not None \
                and int(request.content_length) > _SUBTITLE_UPLOAD_HTTP_LIMIT:
            return {"code": -1, "msg": "上传请求超过 260 MiB 硬限制"}, 413
        # Check the persistent queue and staging-volume safety margin before
        # touching request.form/request.files (which triggers multipart I/O).
        manager = _subtitle_tasks()
        manager.acquire_upload_admission(request.content_length)
        admission_acquired = True
        request._subtitle_admission_manager = manager
        policy = manager.get_settings()
        batch_body_limit = (
            max(int(policy.get("batch_limit_mb") or 250), 1) * 1024 * 1024
            + 1024 * 1024
        )
        request._subtitle_upload_body_limit = min(
            _SUBTITLE_UPLOAD_HTTP_LIMIT, batch_body_limit
        )
        if request.content_length is not None \
                and int(request.content_length) > request._subtitle_upload_body_limit:
            return {"code": -1, "msg": "上传请求超过当前批次字节限制"}, 413
        media_file = request.form.get("path")
        target_file = request.form.get("target_path") or ""
        server_type = str(request.form.get("server") or Config().get_config('media').get('media_server') or "emby").lower()
        align_mode = str(request.form.get("align") or "none").lower()
        upload_files = request.files.getlist("file")
        if request.form.get("upload_mode") in ["season_preview", "season_submit"]:
            try:
                return _upload_season_pack(manager, policy, upload_files)
            except ValueError as error:
                return {"code": -1, "msg": str(error)}, 400
        if not media_file:
            return {"code": -1, "msg": "媒体文件不能为空"}, 400
        media_file = os.path.normpath(media_file)
        if not os.path.exists(media_file) or not os.path.isfile(media_file):
            return {"code": -1, "msg": "媒体文件不存在"}, 400
        if os.path.splitext(media_file)[-1].lower() not in RMT_MEDIAEXT:
            return {"code": -1, "msg": "请选择有效的媒体文件"}, 400
        if not _is_allowed_subtitle_upload_source(media_file):
            return {"code": -1, "msg": "媒体文件不在已配置的下载访问目录或媒体库范围内"}, 400
        if server_type not in ["emby", "jellyfin", "plex"]:
            return {"code": -1, "msg": "请选择目标影视服务器"}, 400
        if align_mode not in ["auto", "offset", "segmented", "llm", "none"]:
            return {"code": -1, "msg": "请选择有效的字幕对齐模式"}, 400
        if not upload_files:
            return {"code": -1, "msg": "请选择字幕文件"}, 400
        if len(upload_files) > 40:
            return {"code": -1, "msg": "上传文件组件过多"}, 413

        # 查找该媒体文件的转移历史，获取整理模式和目标路径
        history = DbHelper().get_latest_transfer_history_by_source_full_path(media_file)
        rmt_mode = ModuleConf.get_enum_item(RmtMode, history.MODE) if history and history.MODE else None
        if not rmt_mode:
            rmt_mode = ModuleConf.RMT_MODES.get(Config().get_config('pt').get('rmt_mode') or "link")
        requested_target = os.path.normpath(target_file) if target_file else ""
        history_target = ""
        if history and history.DEST_PATH and history.DEST_FILENAME:
            history_target = os.path.normpath(os.path.join(history.DEST_PATH, history.DEST_FILENAME))
        if history_target:
            if requested_target and os.path.normcase(os.path.realpath(requested_target)) \
                    != os.path.normcase(os.path.realpath(history_target)):
                return {"code": -1, "msg": "上传目标与媒体链接历史不匹配"}, 400
            target_file = history_target
        elif requested_target:
            # 没有可信转移历史时，客户端不能把字幕写到库内另一部影片旁边。
            if os.path.normcase(os.path.realpath(requested_target)) \
                    != os.path.normcase(os.path.realpath(media_file)):
                return {"code": -1, "msg": "无法验证字幕目标与当前媒体的关联"}, 400
            target_file = ""
        # 已链接目标是字幕唯一主副本；无链接目标时才落到当前媒体目录。
        if target_file and not _is_within_media_library(target_file):
            return {"code": -1, "msg": "目标文件不在媒体库目录范围内"}, 400
        if target_file and (not os.path.isfile(target_file)
                            or os.path.splitext(target_file)[-1].lower() not in RMT_MEDIAEXT):
            return {"code": -1, "msg": "媒体链接目标文件不存在或无效"}, 400
        canonical_media = target_file or media_file
        source_roots = _get_subtitle_upload_source_roots()
        target_roots = _get_all_media_library_root_paths() if target_file else source_roots
        source_authorization = _path_authorization_snapshot(media_file, source_roots)
        target_authorization = _path_authorization_snapshot(canonical_media, target_roots)
        if not source_authorization or not target_authorization:
            return {"code": -1, "msg": "字幕任务路径在入队前发生变化，请重新提交"}, 409
        payload = {
            "media_file": media_file,
            "target_media_file": target_file,
            "canonical_media_file": canonical_media,
            "linked_target": bool(target_file),
            "rmt_mode": getattr(rmt_mode, "value", rmt_mode) if rmt_mode else "",
            "server": server_type,
            "align_mode": align_mode,
            "server_item_id": request.form.get("server_item_id") or "",
            "parent_server_item_id": request.form.get("parent_server_item_id") or "",
            "library_id": request.form.get("library_id") or "",
            "path_authorization": {
                "source": source_authorization,
                "target": target_authorization
            }
        }
        task, reused = manager.submit_upload(
            owner=_subtitle_task_owner(),
            files=upload_files,
            payload=payload,
            request_id=request.form.get("request_id"),
            server=server_type
        )
        return _subtitle_task_response(task, reused, "字幕已上传并加入处理队列")
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return _subtitle_task_error(e)
    finally:
        if admission_acquired and manager is not None:
            manager.release_upload_admission()


@App.route('/subtitle/tasks/settings', methods=['GET', 'POST'])
@login_required
def subtitle_task_settings():
    """读取或由管理员更新只影响新任务的资源策略。"""
    try:
        manager = _subtitle_tasks()
        if request.method == 'GET':
            return {"code": 0, "data": manager.get_settings()}
        if not _subtitle_task_admin():
            return {"code": -1, "msg": "只有管理员可以修改字幕任务限制"}, 403
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        settings = data.get("policy") if isinstance(data.get("policy"), dict) else data
        saved = manager.update_settings(settings, updated_by=_subtitle_task_owner())
        return {"code": 0, "msg": "字幕任务限制已保存，仅影响新任务", "data": saved}
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return _subtitle_task_error(e)


@App.route('/subtitle/tasks', methods=['GET'])
@login_required
def subtitle_task_list():
    try:
        task_types = [value for value in str(request.args.get("type") or "").split(",") if value]
        statuses = [value for value in str(request.args.get("status") or "").split(",") if value]
        page = max(int(request.args.get("page") or 1), 1)
        page_size = max(1, min(int(request.args.get("page_size") or request.args.get("limit") or 20), 100))
        offset = request.args.get("offset")
        offset = max(int(offset), 0) if offset is not None else (page - 1) * page_size
        result = _subtitle_tasks().list_tasks(
            owner=_subtitle_task_owner(),
            task_types=task_types or None,
            statuses=statuses or None,
            limit=page_size,
            offset=offset
        )
        if isinstance(result, list):
            result = {"items": result, "total": len(result), "limit": page_size, "offset": offset}
        return {"code": 0, "data": result}
    except (TypeError, ValueError):
        return {"code": -1, "msg": "任务分页参数无效"}, 400
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return _subtitle_task_error(e)


@App.route('/subtitle/tasks/<task_id>', methods=['GET'])
@login_required
def subtitle_task_detail(task_id):
    try:
        task = _subtitle_tasks().get_task(
            task_id,
            owner=_subtitle_task_owner(),
            admin=False
        )
        if not task:
            return {"code": -1, "msg": "字幕任务不存在"}, 404
        return {"code": 0, "data": task}
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return _subtitle_task_error(e)


@App.route('/subtitle/tasks/<task_id>/cancel', methods=['POST'])
@login_required
def subtitle_task_cancel(task_id):
    try:
        # 冷启动和 SQLite 等待也放在后台，HTTP 回执不会被同一把数据库锁挡住。
        task = _subtitle_tasks(start=False).request_cancel(task_id, owner=_subtitle_task_owner())
        if not task:
            return {"code": -1, "msg": "字幕任务不存在"}, 404
        if task.get("cancel_pending"):
            return {"code": 0, "cancel_pending": True,
                    "msg": "已收到取消请求，正在等待后台确认"}, 202
        return {"code": 0, "msg": "已请求取消字幕任务", "data": task}
    except TaskQueueFull as e:
        return {"code": -1, "msg": str(e)}, 503, {"Retry-After": "5"}
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return _subtitle_task_error(e)


# base64模板过滤器
@App.template_filter('b64encode')
def b64encode(s):
    return base64.b64encode(s.encode()).decode()


# split模板过滤器
@App.template_filter('split')
def split(string, char, pos):
    return string.split(char)[pos]


# 刷流规则过滤器
@App.template_filter('brush_rule_string')
def brush_rule_string(rules):
    return WebAction.parse_brush_rule_string(rules)


# 大小格式化过滤器
@App.template_filter('str_filesize')
def str_filesize(size):
    return StringUtils.str_filesize(size, pre=1)


# MD5 HASH过滤器
@App.template_filter('hash')
def md5_hash(text):
    return StringUtils.md5_hash(text)
