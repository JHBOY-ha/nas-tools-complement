import argparse
import hashlib
import json
import os
import random
import re
import traceback
import uuid
from contextlib import contextmanager
from enum import Enum
from functools import wraps
from threading import Lock
from time import sleep

import log
from app.conf import ModuleConf
from app.helper import DbHelper, ProgressHelper
from app.helper import ThreadHelper
from app.media import Media, Category, Scraper
from app.media.meta import MetaInfo
from app.media.meta.extra_transfer import EXTRA_FOLDERS, publish_extra, publish_exclusive
from app.media.meta.special import extract_special
from app.mediaserver import MediaServer
from app.message import Message
from app.subtitle import Subtitle
from app.utils import EpisodeFormat, PathUtils, StringUtils, SystemUtils, ExceptionUtils
from app.utils.types import MediaType, SyncType, RmtMode
from app.utils.security_utils import compile_ignore_pattern
from app.utils.workload import get_transfer_gate, TaskQueueFull
from app.utils.isolated_io import get_io_pool, isolated_stat
from config import RMT_SUBEXT, RMT_MEDIAEXT, RMT_FAVTYPE, RMT_MIN_FILESIZE, DEFAULT_MOVIE_FORMAT, \
    DEFAULT_TV_FORMAT, Config

# 转移操作原先由一把全局锁串行化，导致一次大文件复制、或一次挂起的 rclone/mc
# 云端传输，会阻塞所有转移任务（定时转移、目录同步、手工转移一起停摆）。
# 改为按目标路径加锁：同一目标的并发转移仍然互斥，不同文件则可并行，既保留
# 竞态保护又消除全局排队。条目在无人等待时移除，不会长期增长。
_target_locks = {}
_target_locks_guard = Lock()


def _reserve_transfer_records(function):
    """Retain record admission across file I/O without retaining a SQLite lock."""
    @wraps(function)
    def reserved(*args, **kwargs):
        from app.db.main_db import MainDb
        with MainDb().reserve_write():
            return function(*args, **kwargs)
    return reserved


@contextmanager
def _transfer_lock(target_file):
    """
    按目标路径加锁，替代原先的全局锁
    """
    key = os.path.normcase(os.path.abspath(str(target_file)))
    with _target_locks_guard:
        entry = _target_locks.get(key)
        if entry is None:
            entry = [Lock(), 0]
            _target_locks[key] = entry
        entry[1] += 1
    entry[0].acquire()
    try:
        yield
    finally:
        entry[0].release()
        with _target_locks_guard:
            entry[1] -= 1
            if entry[1] <= 0 and _target_locks.get(key) is entry:
                _target_locks.pop(key, None)


class FileTransfer:
    media = None
    message = None
    category = None
    mediaserver = None
    scraper = None
    threadhelper = None
    dbhelper = None
    progress = None

    _default_rmt_mode = None
    _movie_path = None
    _tv_path = None
    _anime_path = None
    _movie_category_flag = None
    _tv_category_flag = None
    _anime_category_flag = None
    _unknown_path = None
    _min_filesize = RMT_MIN_FILESIZE
    _guard_monitor_size = False
    _filesize_cover = False
    _movie_dir_rmt_format = ""
    _movie_file_rmt_format = ""
    _tv_dir_rmt_format = ""
    _tv_season_rmt_format = ""
    _tv_file_rmt_format = ""
    _scraper_flag = False
    _scraper_nfo = {}
    _scraper_pic = {}
    _refresh_mediaserver = False
    _ignored_paths = []
    _ignored_files = ''
    _ignore_config_error = ""

    def __init__(self):
        self.media = Media()
        self.message = Message()
        self.category = Category()
        self.mediaserver = MediaServer()
        self.scraper = Scraper()
        self.threadhelper = ThreadHelper()
        self.dbhelper = DbHelper()
        self.progress = ProgressHelper()
        self.init_config()

    def init_config(self):
        media = Config().get_config('media')
        # Compile both patterns before publishing either. Invalid startup/legacy
        # settings pause transfers instead of crashing or silently removing filters.
        self._ignore_config_error = ""
        try:
            ignored_paths = compile_ignore_pattern((media or {}).get('ignored_paths'))
            ignored_files = compile_ignore_pattern((media or {}).get('ignored_files'))
        except ValueError as err:
            self._ignore_config_error = str(err)
            log.error("【Rmt】%s，暂停整理直到配置修正" % self._ignore_config_error)
        else:
            self._ignored_paths, self._ignored_files = ignored_paths, ignored_files
        self._scraper_flag = media.get("nfo_poster")
        self._scraper_nfo = Config().get_config('scraper_nfo')
        self._scraper_pic = Config().get_config('scraper_pic')
        if media:
            # 刷新媒体库开关
            self._refresh_mediaserver = media.get("refresh_mediaserver")
            # 电影目录
            self._movie_path = media.get('movie_path')
            if not isinstance(self._movie_path, list):
                if self._movie_path:
                    self._movie_path = [self._movie_path]
                else:
                    self._movie_path = []
            # 电影分类
            self._movie_category_flag = self.category.get_movie_category_flag()
            # 电视剧目录
            self._tv_path = media.get('tv_path')
            if not isinstance(self._tv_path, list):
                if self._tv_path:
                    self._tv_path = [self._tv_path]
                else:
                    self._tv_path = []
            # 电视剧分类
            self._tv_category_flag = self.category.get_tv_category_flag()
            # 动漫目录
            self._anime_path = media.get('anime_path')
            if not isinstance(self._anime_path, list):
                if self._anime_path:
                    self._anime_path = [self._anime_path]
                else:
                    self._anime_path = []
            # 动漫分类
            self._anime_category_flag = self.category.get_anime_category_flag()
            # 没有动漫目漫切换为电视剧目录和分类
            if not self._anime_path:
                self._anime_path = self._tv_path
                self._anime_category_flag = self._tv_category_flag
            # 未识别目录
            self._unknown_path = media.get('unknown_path')
            if not isinstance(self._unknown_path, list):
                if self._unknown_path:
                    self._unknown_path = [self._unknown_path]
                else:
                    self._unknown_path = []
            # 最小文件大小
            from app.media.meta.release_guard import enabled
            self._guard_monitor_size = enabled()
            min_filesize = media.get('min_filesize')
            if isinstance(min_filesize, int):
                self._min_filesize = min_filesize * 1024 * 1024
            elif isinstance(min_filesize, str) and min_filesize.isdigit():
                self._min_filesize = int(min_filesize) * 1024 * 1024
            # 高质量文件覆盖
            self._filesize_cover = media.get('filesize_cover')
            # 电影重命名格式
            movie_name_format = media.get('movie_name_format') or DEFAULT_MOVIE_FORMAT
            movie_formats = movie_name_format.rsplit('/', 1)
            if movie_formats:
                self._movie_dir_rmt_format = movie_formats[0]
                if len(movie_formats) > 1:
                    self._movie_file_rmt_format = movie_formats[-1]
            # 电视剧重命名格式
            tv_name_format = media.get('tv_name_format') or DEFAULT_TV_FORMAT
            tv_formats = tv_name_format.rsplit('/', 2)
            if tv_formats:
                self._tv_dir_rmt_format = tv_formats[0]
                if len(tv_formats) > 2:
                    self._tv_season_rmt_format = tv_formats[-2]
                    self._tv_file_rmt_format = tv_formats[-1]
        self._default_rmt_mode = ModuleConf.RMT_MODES.get(Config().get_config('pt').get('rmt_mode', 'copy'),
                                                          RmtMode.COPY)

    @staticmethod
    def __transfer_command(file_item, target_file, rmt_mode):
        """
        使用系统命令处理单个文件
        :param file_item: 文件路径
        :param target_file: 目标文件路径
        :param rmt_mode: RmtMode转移方式
        """
        # Target ownership remains exclusive; distinct targets share a small
        # FIFO I/O budget instead of starting unlimited large-file transfers.
        with _transfer_lock(target_file), get_transfer_gate().slot():
            if rmt_mode == RmtMode.LINK:
                # 更链接
                if isolated_stat(file_item).st_dev != isolated_stat(os.path.dirname(target_file)).st_dev:
                    log.error("【Rmt】硬链接源文件与目标目录不在同一文件系统")
                    return -1
                retcode, retmsg = SystemUtils.link(file_item, target_file)
            elif rmt_mode == RmtMode.SOFTLINK:
                # 软链接
                retcode, retmsg = SystemUtils.softlink(file_item, target_file)
            elif rmt_mode == RmtMode.MOVE:
                # 移动
                retcode, retmsg = SystemUtils.move(file_item, target_file)
            elif rmt_mode == RmtMode.RCLONE:
                # Rclone移动
                retcode, retmsg = SystemUtils.rclone_move(file_item, target_file)
            elif rmt_mode == RmtMode.RCLONECOPY:
                # Rclone复制
                retcode, retmsg = SystemUtils.rclone_copy(file_item, target_file)
            elif rmt_mode == RmtMode.MINIO:
                # Minio移动
                retcode, retmsg = SystemUtils.minio_move(file_item, target_file)
            elif rmt_mode == RmtMode.MINIOCOPY:
                # Minio复制
                retcode, retmsg = SystemUtils.minio_copy(file_item, target_file)
            else:
                # 复制
                retcode, retmsg = SystemUtils.copy(file_item, target_file)
        if retcode != 0:
            log.error("【Rmt】%s" % retmsg)
        return retcode

    def __transfer_subtitles(self, org_name, new_name, rmt_mode, *, sub_tracks_only=False):
        """
        根据文件名转移对应字幕文件
        :param org_name: 原文件名
        :param new_name: 新文件名
        :param rmt_mode: RmtMode转移方式
        :param sub_tracks_only: 旧版移动路径先完成 SUB 轨道，以便失败时从原视频重试
        """
        # 字幕正则式
        _zhcn_sub_re = r"([.\[(](((zh[-_])?(cn|ch[si]|sg|sc))|zho?" \
                       r"|chinese|(cn|ch[si]|sg|zho?|eng)[-_&](cn|ch[si]|sg|zho?|eng)" \
                       r"|简[体中]?)[.\])])" \
                       r"|([\u4e00-\u9fa5]{0,3}[中双][\u4e00-\u9fa5]{0,2}[字文语][\u4e00-\u9fa5]{0,3})" \
                       r"|简体|简中"
        _zhtw_sub_re = r"([.\[(](((zh[-_])?(hk|tw|cht|tc))" \
                       r"|繁[体中]?)[.\])])" \
                       r"|繁体中[文字]|中[文字]繁体|繁体"
        _eng_sub_re = r"[.\[(]eng[.\])]"

        # 比对文件名并转移字幕
        dir_name = os.path.dirname(org_name)
        file_name = os.path.basename(org_name)
        from app.media.meta.vobsub_transfer import finish_move, move_receipt, transfer_sub
        media_stem = os.path.splitext(new_name)[0]
        receipt = move_receipt(org_name, new_name, rmt_mode)
        if receipt:
            with _transfer_lock(media_stem + '.vobsub'):
                finish_move(receipt)
        if sub_tracks_only:
            # The pre-move check needs only SUB/IDX entries, even in a large season folder.
            with os.scandir(dir_name or '.') as entries:
                file_list = [entry.path for entry in entries
                             if entry.name.lower().endswith(('.sub', '.idx')) and entry.is_file()]
        else:
            file_list = PathUtils.get_dir_level1_files(dir_name or '.', RMT_SUBEXT + ['.idx'])
        indexes = {}
        for path in file_list:
            stem, ext = os.path.splitext(path)
            if ext.lower() == '.idx':
                indexes.setdefault(stem, []).append(path)
        if len(file_list) == 0:
            log.debug("【Rmt】%s 目录下没有找到字幕文件..." % dir_name)
        else:
            log.debug("【Rmt】字幕文件清单：" + str(file_list))
            metainfo = MetaInfo(title=file_name)
            for file_item in file_list:
                sub_stem, file_ext = os.path.splitext(file_item)
                if file_ext.lower() == '.idx':
                    continue
                sub_file_name = re.sub(_zhtw_sub_re,
                                       ".",
                                       re.sub(_zhcn_sub_re,
                                              ".",
                                              os.path.basename(file_item),
                                              flags=re.I),
                                       flags=re.I)
                sub_file_name = re.sub(_eng_sub_re, ".", sub_file_name, flags=re.I)
                sub_metainfo = MetaInfo(title=os.path.basename(file_item))
                if (os.path.splitext(file_name)[0] == os.path.splitext(sub_file_name)[0]) or \
                        (sub_metainfo.cn_name and sub_metainfo.cn_name == metainfo.cn_name) \
                        or (sub_metainfo.en_name and sub_metainfo.en_name == metainfo.en_name):
                    if metainfo.get_season_string() \
                            and metainfo.get_season_string() != sub_metainfo.get_season_string():
                        continue
                    if metainfo.get_episode_string() \
                            and metainfo.get_episode_string() != sub_metainfo.get_episode_string():
                        continue
                    new_file_type = ""
                    # 兼容jellyfin字幕识别(多重识别), emby则会识别最后一个后缀
                    if re.search(_zhcn_sub_re, file_item, re.I):
                        new_file_type = ".chi.zh-cn"
                    elif re.search(_zhtw_sub_re, file_item,
                                   re.I):
                        new_file_type = ".zh-tw"
                    elif re.search(_eng_sub_re, file_item, re.I):
                        new_file_type = ".eng"
                    # 同语种多条轨道沿用原有的重名编号。
                    new_sub_tag_dict = {
                        ".eng": ".英文",
                        ".chi.zh-cn": ".简体中文",
                        ".zh-tw": ".繁体中文"
                    }
                    new_sub_tag_list = [
                        new_file_type if t == 0 else "%s%s(%s)" % (new_file_type,
                                                                   new_sub_tag_dict.get(
                                                                       new_file_type, ""
                                                                   ),
                                                                   t) for t in range(6)
                    ]
                    if file_ext.lower() == '.sub':
                        companions = indexes.get(sub_stem, [])
                        if len(companions) > 1:
                            raise ValueError("SUB 对应多个 IDX，无法确认字幕索引：%s" % file_item)
                        companion = companions[0] if companions else None
                        if not companion and os.path.isfile(sub_stem + '.idx'):
                            # Case-insensitive volumes may spell the stem differently in scandir.
                            companion = sub_stem + '.idx'
                        if not companion:
                            from app.helper.subtitle_health import SubtitleHealth
                            validation = SubtitleHealth.validate_subtitle(file_item)
                            if not validation.get('valid'):
                                raise ValueError("SUB 字幕无法独立解析：%s" % validation.get('message'))
                        with get_transfer_gate().slot(), _transfer_lock(media_stem + '.vobsub'):
                            ret = transfer_sub(file_item, companion, media_stem,
                                               new_sub_tag_list, rmt_mode, self.__transfer_command, receipt)
                        if ret != 0:
                            return ret
                        continue
                    for new_sub_tag in new_sub_tag_list:
                        new_file = os.path.splitext(new_name)[0] + new_sub_tag + file_ext
                        # 如果字幕文件不存在, 直接转移字幕, 并跳出循环
                        try:
                            if not os.path.exists(new_file):
                                log.debug("【Rmt】正在处理字幕：%s" % os.path.basename(file_item))
                                retcode = self.__transfer_command(file_item=file_item,
                                                                  target_file=new_file,
                                                                  rmt_mode=rmt_mode)
                                if retcode == 0:
                                    log.info("【Rmt】字幕 %s %s完成" % (os.path.basename(file_item), rmt_mode.value))
                                    break
                                else:
                                    log.error(
                                        "【Rmt】字幕 %s %s失败，错误码 %s" % (file_name, rmt_mode.value, str(retcode)))
                                    return retcode
                            # 如果字幕文件的大小与已存在文件相同, 说明已经转移过了, 则跳出循环
                            elif os.path.getsize(new_file) == os.path.getsize(file_item):
                                log.info("【Rmt】字幕 %s 已存在" % new_file)
                                break
                            # 否则 循环继续 > 通过new_sub_tag_list 获取新的tag附加到字幕文件名, 继续检查是否能转移
                        except OSError as reason:
                            log.info("【Rmt】字幕 %s 出错了,原因: %s" % (new_file, str(reason)))
        return 0

    def __transfer_disc_dir(self, file_path, new_path, rmt_mode, record_callback, cleanup_receipts,
                            media, file_name, monitor):
        """
        转移 BDMV / VIDEO_TS 原盘；元数据和整盘校验成功后才能确认完成
        :param file_path: 原路径
        :param new_path: 新路径
        :param rmt_mode: RmtMode转移方式
        :param record_callback: 整盘校验后提交历史及去重记录；成功才允许清理源目录
        :param cleanup_receipts: 由整批转移确认完成后清除的目录清理回执
        :param file_name: 旧版 NFO 的模板文件名，不含媒体文件扩展名
        :param monitor: 为保留源文件的目录同步识别重复扫描
        :return: 此次完成了发布或验证；已确认未变化的监控原盘返回 False，免发后续通知
        """
        if rmt_mode not in (RmtMode.COPY, RmtMode.MOVE, RmtMode.LINK, RmtMode.SOFTLINK):
            # Remote commands have no locally verifiable destination. In particular,
            # a successful moveto/mc mv cannot authorize deleting the original disc.
            raise ValueError("原盘远程转移暂不支持完整性校验，请使用本地复制、移动或链接")
        from app.media.meta.bluray_cleanup import disc_fingerprint
        if rmt_mode == RmtMode.MOVE and os.path.islink(file_path):
            # os.walk follows its starting directory even with followlinks=False.
            raise ValueError("原盘源目录是软链接，保留真实目录")
        source_root, target_root = os.path.realpath(file_path), os.path.realpath(new_path)
        if (PathUtils.is_path_in_path(source_root, target_root)
                or PathUtils.is_path_in_path(target_root, source_root)):
            raise ValueError("原盘源目录和目标目录不能相同或互相包含")

        def snapshot():
            # A NAS scan error must not become a shorter, apparently complete disc.
            # Include hidden/sidecar files too: successful MOVE removes this tree.
            def scan_error(error):
                raise error
            files = {}
            directories = set()
            for root, dirs, names in os.walk(file_path, onerror=scan_error):
                directories.add(os.path.relpath(root, file_path))
                if any(os.path.islink(os.path.join(root, name)) for name in dirs):
                    raise ValueError("原盘包含目录软链接，无法完整校验，保留源目录")
                for name in names:
                    file = os.path.join(root, name)
                    files[file] = disc_fingerprint(file)
            return files, directories

        def verify(source, target):
            # Size alone cannot distinguish two editions or a damaged same-size copy.
            # MOVE must never accept a target symlink into the source being deleted.
            if (not os.path.isfile(target)
                    or (rmt_mode != RmtMode.SOFTLINK and (
                        os.path.islink(target) or PathUtils.is_path_in_path(source_root, os.path.realpath(target))))
                    or not (os.path.samefile(source, target) or get_io_pool('bulk').execute(
                        'compare', source=source, target=target,
                        timeout=SystemUtils.get_external_transfer_timeout()))):
                raise ValueError("原盘目标文件不完整或内容冲突，保留源文件：%s" % target)

        log.info("【Rmt】正在%s目录：%s 到 %s" % (rmt_mode.value, file_path, new_path))
        from app.media.meta.extra_transfer import has_pending_publication
        with _transfer_lock(new_path), get_transfer_gate().slot():
            disc_type = PathUtils.get_disc_type(file_path)
            movie_disc = media.type == MediaType.MOVIE and disc_type is not None
            nfo_paths = set()
            if movie_disc:
                from app.media.meta.disc_metadata import validate_movie_nfo
                names = ['movie.nfo'] + (['VIDEO_TS.nfo'] if disc_type == 'dvd' else [])
                nfo_paths = {os.path.join(root, name) for root in (file_path, new_path) for name in names}
                # Prior versions emitted a synthetic video-stem NFO for discs.
                # Validate that metadata too, but do not overwrite or rename it.
                nfo_paths.add(os.path.join(new_path, file_name + '.nfo'))
                for path in nfo_paths:
                    validate_movie_nfo(path, media.tmdb_id)
            originals, directories = snapshot()
            if not originals:
                raise ValueError("原盘目录为空，保留源目录")
            targets = {source: os.path.join(new_path, os.path.relpath(source, file_path))
                       for source in originals}

            def monitor_signature():
                # Persist only a digest. A replaced target, new disc member,
                # changed destination or scraper setting requires normal verification.
                paths = set(originals) | set(targets.values()) | nfo_paths
                identities = {path: (os.path.islink(path), disc_fingerprint(path, include_ctime=True))
                              for path in paths if os.path.isfile(path)}
                existing_dirs = sorted(d for d in directories if os.path.isdir(os.path.join(new_path, d)))
                evidence = [sorted(directories), identities, existing_dirs, new_path,
                            rmt_mode.name, media.tmdb_id, self._scraper_flag, self._scraper_nfo, self._scraper_pic]
                return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()

            if monitor:
                from app.helper import DictHelper
                monitor_key = os.path.abspath(file_path)
                if (self.dbhelper.is_transfer_in_blacklist(file_path)
                        and DictHelper().get('verified_disc', monitor_key) == monitor_signature()):
                    return False
            for directory in directories:
                os.makedirs(os.path.join(new_path, directory), exist_ok=True)
            # A complete retry only needs the final byte comparison. Preserve
            # the early conflict checks if any member, receipt or NFO needs work.
            pending_by_target = {target: has_pending_publication(source, target)
                                 for source, target in targets.items() if os.path.lexists(target)}
            complete = len(pending_by_target) == len(targets) and not any(pending_by_target.values())
            may_create_nfo = (movie_disc and self._scraper_flag
                              and not os.path.isfile(os.path.join(new_path, 'movie.nfo')))
            if not complete or may_create_nfo:
                for source, target in targets.items():
                    if target in pending_by_target:
                        verify(source, target)
                        if not pending_by_target[target]:
                            continue
                    publish_exclusive(source, target, rmt_mode, self.__transfer_command,
                                      lambda: True, retain_source=True)
            if movie_disc and self._scraper_flag:
                self.scraper.ensure_disc_movie_nfo(
                    media, (self._scraper_nfo or {}).get('movie') or {}, new_path)
            # Capture the source and destination state being verified, before
            # any record commit. A later replacement must invalidate this evidence.
            signature = monitor_signature() if monitor else None
            verified_targets = {}
            if movie_disc:
                for path in nfo_paths:
                    if rmt_mode == RmtMode.MOVE and os.path.dirname(path) == new_path and os.path.isfile(path):
                        verified_targets[path] = disc_fingerprint(path)
                    validate_movie_nfo(path, media.tmdb_id)
            for source, target in targets.items():
                if rmt_mode == RmtMode.MOVE and target not in verified_targets:
                    verified_targets[target] = disc_fingerprint(target)
                verify(source, target)
            if snapshot() != (originals, directories):
                raise ValueError("原盘源文件在转移期间变化，保留源目录等待重试")
            from app.db.main_db import MainDb
            with MainDb().write_transaction():
                if record_callback() is not True:
                    raise ValueError("原盘转移记录未确认，保留源目录等待重试")
                if monitor and DictHelper().set('verified_disc', monitor_key, signature) is False:
                    raise ValueError("原盘同步记录未确认")
            if rmt_mode == RmtMode.MOVE:
                from app.media.meta.bluray_cleanup import finish_cleanup, save_cleanup
                receipt, record = save_cleanup(file_path, originals, new_path, verified_targets)
                cleanup_receipts[os.path.abspath(file_path)] = receipt
                finish_cleanup(record)
        log.info("【Rmt】文件 %s %s完成" % (file_path, rmt_mode.value))
        return True

    def is_target_dir_path(self, path):
        """
        判断是否为目的路径下的路径
        :param path: 路径
        :return: True/False
        """
        if not path:
            return False
        for tv_path in self._tv_path:
            if PathUtils.is_path_in_path(tv_path, path):
                return True
        for movie_path in self._movie_path:
            if PathUtils.is_path_in_path(movie_path, path):
                return True
        for anime_path in self._anime_path:
            if PathUtils.is_path_in_path(anime_path, path):
                return True
        for unknown_path in self._unknown_path:
            if PathUtils.is_path_in_path(unknown_path, path):
                return True
        return False

    def __transfer_dir_files(self, src_dir, target_dir, rmt_mode, mark_processed=True):
        """
        按目录结构转移所有文件
        :param src_dir: 原路径
        :param target_dir: 新路径
        :param rmt_mode: RmtMode转移方式
        """
        file_list = PathUtils.get_dir_files(src_dir)
        retcode = 0
        for file in file_list:
            new_file = file.replace(src_dir, target_dir)
            if os.path.exists(new_file):
                log.warn("【Rmt】%s 文件已存在" % new_file)
                continue
            new_dir = os.path.dirname(new_file)
            if not os.path.exists(new_dir):
                os.makedirs(new_dir)
            retcode = self.__transfer_command(file_item=file,
                                              target_file=new_file,
                                              rmt_mode=rmt_mode)
            if retcode != 0:
                break
            else:
                if mark_processed:
                    self.dbhelper.insert_transfer_blacklist(file)
        return retcode

    def __transfer_origin_file(self, file_item, target_dir, rmt_mode):
        """
        按原文件名link文件到目的目录
        :param file_item: 原文件路径
        :param target_dir: 目的目录
        :param rmt_mode: RmtMode转移方式
        """
        if not file_item or not target_dir:
            return -1
        if not os.path.exists(file_item):
            log.warn("【Rmt】%s 不存在" % file_item)
            return -1
        # 计算目录目录
        parent_name = os.path.basename(os.path.dirname(file_item))
        target_dir = os.path.join(target_dir, parent_name)
        if not os.path.exists(target_dir):
            log.debug("【Rmt】正在创建目录：%s" % target_dir)
            os.makedirs(target_dir)
        # 目录
        if os.path.isdir(file_item):
            log.info("【Rmt】正在%s目录：%s 到 %s" % (rmt_mode.value, file_item, target_dir))
            retcode = self.__transfer_dir_files(src_dir=file_item,
                                                target_dir=target_dir,
                                                rmt_mode=rmt_mode,
                                                mark_processed=rmt_mode != RmtMode.LINK)
        # 文件
        else:
            target_file = os.path.join(target_dir, os.path.basename(file_item))
            if os.path.exists(target_file):
                log.warn("【Rmt】%s 文件已存在" % target_file)
                return 0
            retcode = self.__transfer_command(file_item=file_item,
                                              target_file=target_file,
                                              rmt_mode=rmt_mode)
            if retcode == 0 and rmt_mode != RmtMode.LINK:
                self.dbhelper.insert_transfer_blacklist(file_item)
        if retcode == 0:
            log.info("【Rmt】%s %s到unknown完成" % (file_item, rmt_mode.value))
        else:
            log.error("【Rmt】%s %s到unknown失败，错误码 %s" % (file_item, rmt_mode.value, retcode))
        return retcode

    def __transfer_file(self, file_item, new_file, rmt_mode, over_flag=False, old_file=None,
                        protected=False, record_callback=None):
        """
        转移一个文件，同时处理字幕
        :param file_item: 原文件路径
        :param new_file: 新文件路径
        :param rmt_mode: RmtMode转移方式
        :param over_flag: 是否覆盖，为True时会先删除再转移
        """
        file_name = os.path.basename(file_item)
        if protected or record_callback is not None:
            # The real history acknowledgement belongs inside publication:
            # MOVE sources and inode receipts survive a failed SQL commit.
            if not callable(record_callback):
                raise ValueError('受保护发布缺少数据库确认回调')
            # 字幕完成前保留发布凭据；失败后可复用媒体 inode，而非再次转移。
            return publish_exclusive(file_item, new_file, rmt_mode, self.__transfer_command, record_callback,
                                     finalize=lambda: self.__transfer_subtitles(
                                         org_name=file_item, new_name=new_file, rmt_mode=rmt_mode))
        if not over_flag and os.path.exists(new_file):
            log.warn("【Rmt】文件已存在：%s" % new_file)
            return 0
        if over_flag and rmt_mode == RmtMode.LINK:
            # 先成功创建新链接，再原子替换；失败时保留已有媒体。
            temporary = new_file + "." + uuid.uuid4().hex + ".linking"
            try:
                retcode = self.__transfer_command(file_item, temporary, rmt_mode)
                if retcode != 0:
                    return retcode
                os.replace(temporary, new_file)
                if old_file and old_file != new_file and os.path.isfile(old_file):
                    os.remove(old_file)
                return self.__transfer_subtitles(org_name=file_item, new_name=new_file, rmt_mode=rmt_mode)
            finally:
                if os.path.lexists(temporary):
                    os.remove(temporary)
        # These legacy move commands consume the source video immediately. Keep
        # its retry entry point available until its sidecars have been transferred.
        if rmt_mode in (RmtMode.MOVE, RmtMode.RCLONE, RmtMode.MINIO):
            retcode = self.__transfer_subtitles(org_name=file_item, new_name=new_file, rmt_mode=rmt_mode,
                                                sub_tracks_only=True)
            if retcode != 0:
                return retcode
        if over_flag and old_file and os.path.isfile(old_file):
            log.info("【Rmt】正在删除已存在的文件：%s" % old_file)
            os.remove(old_file)
        log.info("【Rmt】正在转移文件：%s 到 %s" % (file_name, new_file))
        retcode = self.__transfer_command(file_item=file_item,
                                          target_file=new_file,
                                          rmt_mode=rmt_mode)
        if retcode == 0:
            log.info("【Rmt】文件 %s %s完成" % (file_name, rmt_mode.value))
        else:
            log.error("【Rmt】文件 %s %s失败，错误码 %s" % (file_name, rmt_mode.value, str(retcode)))
            return retcode
        # 处理字幕
        return self.__transfer_subtitles(org_name=file_item,
                                         new_name=new_file,
                                         rmt_mode=rmt_mode)

    @_reserve_transfer_records
    def transfer_media(self,
                       in_from: Enum,
                       in_path,
                       rmt_mode: RmtMode = None,
                       files: list = None,
                       target_dir=None,
                       unknown_dir=None,
                       tmdb_info=None,
                       media_type: MediaType = None,
                       season=None,
                       episode: (EpisodeFormat, bool) = None,
                       min_filesize=None,
                       udf_flag=False,
                       root_path=False,
                       download_context=None):
        """
        识别并转移一个文件、多个文件或者目录
        :param in_from: 来源，即调用该功能的渠道
        :param in_path: 转移的路径，可能是一个文件也可以是一个目录
        :param files: 文件清单，非空时仅处理选中条目；原盘内部条目会归一化为整盘并去重
        :param target_dir: 目的文件夹，非空的转移到该文件夹，为空时则按类型转移到配置文件中的媒体库文件夹
        :param unknown_dir: 未识别文件夹，非空时未识别的媒体文件转移到该文件夹，为空时则使用配置文件中的未识别文件夹
        :param rmt_mode: 文件转移方式
        :param tmdb_info: 手动识别转移时传入的TMDB信息对象，如未输入，则按名称笔TMDB实时查询
        :param media_type: 手动识别转移时传入的文件类型，如未输入，则自动识别
        :param season: 手动识别目录或文件时传入的的字号，如未输入，则自动识别
        :param episode: (EpisodeFormat，是否批处理匹配)
        :param min_filesize: 过滤小文件大小的上限值
        :param udf_flag: 自定义转移标志，为True时代表是自定义转移，此时很多处理不一样
        :param root_path: 是否根目录下的文件
        :return: 处理状态，错误信息
        """

        cleaned = {}
        def __finish_transfer(status, message):
            if status:
                try:
                    for receipt in cleaned.values():
                        os.unlink(receipt)
                except OSError as error:
                    status, message = False, '原盘清理回执尚未确认：%s' % error
            if status:
                self.progress.update(ptype="filetransfer",
                                     value=100,
                                     text=f"{in_path} 转移成功！")
            else:
                self.progress.update(ptype="filetransfer",
                                     value=100,
                                     text=f"{in_path} 转移失败：{message}！")
            self.progress.end('filetransfer')
            return status, message

        # 开始进度
        self.progress.start('filetransfer')

        # 配置错误必须阻止整批处理；下载器会把成功结果视为可删除源数据。
        if getattr(self, '_ignore_config_error', ''):
            return __finish_transfer(False, "忽略词配置无效，暂停整理直到配置修正")

        # Report invalid manual input before scanning files or starting any transfer.
        try:
            season = EpisodeFormat.normalize_season(season)
        except ValueError as error:
            return __finish_transfer(False, str(error))

        episode = (None, False) if not episode else episode
        if not in_path:
            log.error("【Rmt】输入路径错误!")
            return __finish_transfer(False, "输入路径错误")

        if not rmt_mode:
            rmt_mode = self._default_rmt_mode

        if rmt_mode == RmtMode.MOVE:
            from app.media.meta.bluray_cleanup import resume_cleanup, remove_empty_tree
            try:
                cleaned = resume_cleanup(files or [in_path])
                if os.path.abspath(in_path) in cleaned or (cleaned and not os.path.lexists(in_path)):
                    return __finish_transfer(True, '已完成原盘源目录清理')
                if files and cleaned:
                    files = [path for path in files if not any(
                        PathUtils.is_path_in_path(root, os.path.abspath(path)) for root in cleaned)]
                    if not files:
                        return __finish_transfer(True, '已完成原盘源目录清理')
            except (OSError, ValueError) as error:
                return __finish_transfer(False, str(error))

        log.info("【Rmt】开始处理：%s，转移方式：%s" % (in_path, rmt_mode.value))

        success_flag = True
        error_message = ""
        disc_root = None
        if not files:
            # 如果传入的是个目录
            if os.path.isdir(in_path):
                if not os.path.exists(in_path):
                    log.error("【Rmt】文件转移失败，目录不存在 %s" % in_path)
                    return __finish_transfer(False, "目录不存在")
                # 回收站及隐藏的文件不处理
                if PathUtils.is_invalid_path(in_path):
                    return __finish_transfer(False, "回收站或者隐藏文件夹")
                # 判断是不是原盘文件夹
                try:
                    disc_root = PathUtils.get_disc_dir(in_path)
                except OSError as error:
                    return __finish_transfer(False, "目录扫描失败：%s" % error)
                if disc_root:
                    file_list = [disc_root]
                    log.info("【Rmt】当前为原盘文件夹：%s" % str(in_path))
                else:
                    if str(min_filesize) == "0":
                        # 不限制大小
                        now_filesize = 0
                    else:
                        # 未输入大小限制默认为配置大小限制
                        now_filesize = self._min_filesize if not str(min_filesize).isdigit() else int(
                            min_filesize) * 1024 * 1024
                    # Explicit special clips can be smaller than the ordinary media limit.
                    extras_enabled = ((Config().get_config("media") or {}).get("extras") or {}).get("enabled") is True
                    # 查找目录下的文件
                    diagnostics = {}
                    try:
                        file_list = PathUtils.get_dir_files(in_path=in_path,
                                                            episode_format=episode[0],
                                                            exts=RMT_MEDIAEXT,
                                                            filesize=0, raise_errors=True,
                                                            diagnostics=diagnostics, include_discs=True)
                    except ValueError as error:
                        return __finish_transfer(False, "集数参数无效：%s" % error)
                    except OSError as error:
                        # os.walk 默认吞掉子目录访问错误；不能把扫描失败当成空目录成功。
                        return __finish_transfer(False, "目录扫描失败：%s" % error)
                    def eligible(path):
                        try:
                            if (os.path.isdir(path) or os.path.getsize(path) >= now_filesize
                                    or bool(extract_special(os.path.basename(path), extras_enabled)[1])):
                                return True
                            diagnostics["below_min_size"] = diagnostics.get("below_min_size", 0) + 1
                            return False
                        except OSError:
                            # Let per-file recognition report a disappearing special.
                            return True
                    file_list = [path for path in file_list if eligible(path)]
                    log.debug("【Rmt】文件清单：" + str(file_list))
                    if len(file_list) == 0:
                        if cleaned:
                            try:
                                if remove_empty_tree(in_path):
                                    return __finish_transfer(True, '已完成原盘源目录清理')
                                return __finish_transfer(False, '源目录仍有未转移文件，已保留，请核对后重试')
                            except OSError as error:
                                return __finish_transfer(False, str(error))
                        # Explain actual rejections, rather than implying that
                        # an unrelated configured size limit caused every empty scan.
                        reasons = ["%s %s 个" % (label, diagnostics[key]) for key, label in (
                            ("invalid_path", "隐藏、回收站等无效路径"),
                            ("unsupported_extension", "不支持的文件后缀"),
                            ("episode_mismatch", "集数定位或筛选范围不匹配")) if diagnostics.get(key)]
                        if diagnostics.get("below_min_size"):
                            reasons.append("小于最小文件大小 %s 个（限制 %s）" % (
                                diagnostics["below_min_size"], StringUtils.str_filesize(now_filesize)))
                        message = "目录下未找到媒体文件：%s" % "；".join(reasons or ["未发现文件"])
                        log.warn("【Rmt】%s %s" % (in_path, message))
                        # 监控目录没有合格媒体是正常跳过；下载整理仍需失败，
                        # 不能据此授权下载器删除尚未处理的源数据。
                        return __finish_transfer(in_from == SyncType.MON, message)
            # 传入的是个文件
            else:
                if not os.path.exists(in_path):
                    log.error("【Rmt】文件转移失败，文件不存在：%s" % in_path)
                    return __finish_transfer(False, "文件不存在")
                # 判断是不是原盘文件夹
                try:
                    disc_root = PathUtils.get_disc_dir(in_path)
                except OSError as error:
                    return __finish_transfer(False, "目录扫描失败：%s" % error)
                if disc_root:
                    file_list = [disc_root]
                    log.info("【Rmt】当前为原盘文件夹：%s" % disc_root)
                else:
                    if os.path.splitext(in_path)[-1].lower() not in RMT_MEDIAEXT:
                        log.warn("【Rmt】不支持的媒体文件格式，不处理：%s" % in_path)
                        return __finish_transfer(False, "不支持的媒体文件格式")
                    file_list = [in_path]
        else:
            # 显式清单和目录扫描共用下面的原盘归一化；不扩展到未选择的兄弟电影。
            file_list = files

        normalized = []
        disc_paths = set()
        roots = {}
        try:
            for path in file_list:
                path = os.path.normpath(path)
                # Many selected clips share one STREAM directory; avoid rescanning
                # its ancestry for every clip while preserving each regular file.
                directory = path if os.path.isdir(path) else os.path.dirname(path)
                if directory not in roots:
                    roots[directory] = PathUtils.get_disc_dir(directory)
                bluray_root = roots[directory]
                if bluray_root:
                    path = bluray_root
                    disc_paths.add(path)
                if path not in normalized:
                    normalized.append(path)
        except OSError as error:
            return __finish_transfer(False, "目录扫描失败：%s" % error)
        file_list = normalized
        #  过滤掉文件列表
        file_list, msg = self.check_ignore(file_list=file_list)
        if not file_list:
            return __finish_transfer(not disc_paths, msg)
        ignored_discs = disc_paths.difference(file_list)
        if ignored_discs:
            # A partially selected batch cannot authorize deletion of ignored discs.
            success_flag = False
            error_message = "部分原盘被忽略，保留未转移的源目录"

        # Validate every selected target before publishing the first file. This
        # checks numeric results only, not whether TMDB has recorded the episode.
        if (episode[0] and media_type != MediaType.MOVIE
                and (tmdb_info or {}).get("media_type") != MediaType.MOVIE):
            for file_path in file_list:
                try:
                    episode[0].split_episode(os.path.basename(file_path))
                except ValueError as error:
                    return __finish_transfer(False, "%s：%s" % (os.path.basename(file_path), error))

        # Older deployments may write unfinished .mkv files directly into a
        # watched directory. Check exact task membership before any publication
        # or blacklist write. No size decision may discard a growing file.
        contexts = {}
        if in_from == SyncType.MON:
            from app.downloader import Downloader, DownloadNotReady
            try:
                if getattr(self, "_guard_monitor_size", False) is True:
                    contexts = Downloader().check_monitored_files_complete(
                        file_list, resolve_contexts=not tmdb_info and not download_context) or {}
                    if not disc_paths:
                        file_list = self.filter_monitor_files(file_list)
                        if not file_list:
                            return __finish_transfer(True, "文件低于目录监控大小限制")
                else:
                    Downloader().check_monitored_files_complete(file_list)
            except DownloadNotReady:
                self.progress.end('filetransfer')
                raise
            except ValueError as error:
                return __finish_transfer(False, str(error))
        # Old disc attempts could have recorded a blacklist before history completed.
        # Always verify directory contents instead of trusting that marker on retries.
        if in_from == SyncType.MON:
            file_list = [file_path for file_path in file_list
                         if file_path in disc_paths or self.dbhelper.is_transfer_notin_blacklist(file_path)]
            if not file_list:
                log.info("【Rmt】所有文件均已成功转移过，没有需要处理的文件！如需重新处理，请清理缓存（服务->清理转移缓存）")
                return __finish_transfer(success_flag, error_message or "没有新文件需要处理")
        # API检索出媒体信息，传入一个文件列表，得出每一个文件的名称，这里是当前目录下所有的文件了
        if download_context:
            tmdb_info = download_context["tmdb_info"]
            media_type = tmdb_info["media_type"]
            log.info("【Rmt】使用下载任务作品身份：%s，TMDB %s/%s" % (
                download_context.get("source_title"), media_type.value, tmdb_info.get("id")))
        Medias = self.media.get_media_info_on_files(
            file_list, tmdb_info, media_type, season, episode[0],
            download_context=download_context,
            bluray=bool(disc_paths), **({"download_contexts": contexts} if contexts else {}))
        if len(Medias or {}) != len(file_list):
            return __finish_transfer(False, "部分文件未能识别或与下载任务季集冲突，请核对")
        if not Medias:
            log.error("【Rmt】检索媒体信息出错！")
            return __finish_transfer(False, "检索媒体信息出错")

        # 更新进度
        self.progress.update(ptype="filetransfer", text=f"共 {len(Medias)} 个文件需要处理...")

        # 统计总的文件数、失败文件数、需要提醒的失败数
        duplicate_count = 0
        failed_count = len(ignored_discs)
        alert_count = 0
        alert_messages = []
        total_count = 0
        # 电视剧可能有多集，如果在循环里发消息就太多了，要在外面发消息
        message_medias = {}
        # 需要刷新媒体库的清单
        refresh_library_items = []
        # 需要下载字段的清单
        download_subtitle_items = []
        # 先检测小数集目标冲突，避免批次内较大文件覆盖先写入的版本。
        checked_roots = self._check_fractional_destinations(Medias, target_dir, rmt_mode)
        # 处理识别后的每一个文件或单个文件夹
        for file_item, media in Medias.items():
            try:
                # Disc state belongs to this item, not the entire mixed batch.
                disc_root = file_item if file_item in disc_paths else None
                disc_type = PathUtils.get_disc_type(file_item) if disc_root else None
                contains_dvd = disc_type == 'dvd'
                if disc_root and disc_type is None:
                    # Numbered sets retain their parent root. Inspect member types
                    # before MOVE removes the source, including mixed BDMV/DVD sets.
                    contains_dvd = any(PathUtils.get_disc_type(os.path.join(disc_root, name)) == 'dvd'
                                       for name in os.listdir(disc_root)
                                       if not PathUtils.is_invalid_path(os.path.join(disc_root, name)))
                # 跳过结果不得落入未识别目录，也不能执行重命名或转移。
                if getattr(media, "skip_reason", None):
                    log.info("【Rmt】%s 跳过：%s" % (file_item, media.skip_reason))
                    # 下载器把成功结果作为移动模式删种依据，故跳过必须返回失败。
                    success_flag = False
                    failed_count += 1
                    error_message = "跳过 %s：%s" % (os.path.basename(file_item), media.skip_reason)
                    # A retained source still needs a database ID for the confirmation dialog.
                    if self.dbhelper.is_need_insert_transfer_unknown(file_item):
                        self.dbhelper.insert_transfer_unknown(file_item, target_dir, rmt_mode)
                    continue
                # 总数量
                total_count = total_count + 1

                if not udf_flag:
                    if re.search(r'[./\s\[]+Sample[/.\s\]]+', file_item, re.IGNORECASE):
                        log.warn("【Rmt】%s 可能是预告片，跳过..." % file_item)
                        if disc_root:
                            return __finish_transfer(False, "原盘被预告片规则跳过，保留源目录")
                        continue

                # 文件名
                file_name = os.path.basename(file_item)
                # 更新进度
                self.progress.update(ptype="filetransfer",
                                     value=round(total_count/len(Medias) * 100) - (0.5/len(Medias) * 100),
                                     text="正在处理：%s ..." % file_name)

                # 数据库记录的路径
                if disc_root:
                    reg_path = disc_root
                else:
                    reg_path = file_item
                # 未识别
                if not media or not media.tmdb_info or not media.get_title_string():
                    log.warn("【Rmt】%s 无法识别媒体信息！" % file_name)
                    success_flag = False
                    error_message = "无法识别媒体信息"
                    self.progress.update(ptype="filetransfer", text=error_message)
                    if udf_flag:
                        return __finish_transfer(success_flag, error_message)
                    # 记录未识别
                    is_need_insert_unknown = self.dbhelper.is_need_insert_transfer_unknown(reg_path)
                    if is_need_insert_unknown:
                        self.dbhelper.insert_transfer_unknown(reg_path, target_dir, rmt_mode)
                        alert_count += 1
                    failed_count += 1
                    if error_message not in alert_messages and is_need_insert_unknown:
                        alert_messages.append(error_message)
                    if disc_root:
                        # The generic unknown-folder publisher handles individual
                        # files. A disc must remain intact for manual identification.
                        continue
                    # 原样转移过去
                    if unknown_dir:
                        log.warn("【Rmt】%s 按原文件名转移到未识别目录：%s" % (file_name, unknown_dir))
                        self.__transfer_origin_file(file_item=file_item, target_dir=unknown_dir, rmt_mode=rmt_mode)
                    elif self._unknown_path:
                        unknown_path = self.__get_best_unknown_path(in_path)
                        if not unknown_path:
                            continue
                        log.warn("【Rmt】%s 按原文件名转移到未识别目录：%s" % (file_name, unknown_path))
                        self.__transfer_origin_file(file_item=file_item, target_dir=unknown_path, rmt_mode=rmt_mode)
                    else:
                        log.error("【Rmt】%s 无法识别媒体信息！" % file_name)
                    continue
                if (media.note or {}).get("extra"):
                    # Extras bypass all regular-media history, scraping and subtitle work.
                    extra = media.note["extra"]
                    self._recheck_extra_destination(file_item, media, target_dir)
                    destination = extra["destination"]
                    def record_extra():
                        if self.dbhelper.insert_extra_transfer_history(
                                file_item, destination, media, extra["category"], rmt_mode) is not True:
                            return False
                        return self.dbhelper.insert_transfer_blacklist(file_item) is not False
                    publish_extra(file_item, destination, rmt_mode, self.__transfer_command, record_extra)
                    refresh = {"type": media.type, "category": media.category, "title": media.title,
                               "year": media.year, "target_path": extra["library_root"]}
                    if refresh not in refresh_library_items:
                        refresh_library_items.append(refresh)
                    continue
                # 当前文件大小
                media.size = os.path.getsize(file_item)
                # 目的目录，有输入target_dir时，往这个目录放
                if file_item in checked_roots:
                    dist_path = checked_roots[file_item]
                elif target_dir:
                    dist_path = target_dir
                else:
                    dist_path = self.__get_best_target_path(mtype=media.type, in_path=file_item, size=media.size,
                                                                 rmt_mode=rmt_mode)
                if not dist_path:
                    log.error("【Rmt】文件转移失败，目的路径不存在！")
                    success_flag = False
                    error_message = "目的路径不存在"
                    failed_count += 1
                    alert_count += 1
                    if error_message not in alert_messages:
                        alert_messages.append(error_message)
                    continue
                if dist_path and not os.path.exists(dist_path):
                    return __finish_transfer(False, "目录不存在：%s" % dist_path)

                # 判断文件是否已存在，返回：目录存在标志、目录名、文件存在标志、文件名
                dir_exist_flag, ret_dir_path, file_exist_flag, ret_file_path = self.__is_media_exists(dist_path, media)
                from app.media.meta.extra_transfer import has_pending_publication
                # 凭据跨进程/重启保留直到字幕完成；完整历史且无凭据才能去重。
                pending_publication = (not disc_root and file_exist_flag
                                       and has_pending_publication(file_item, ret_file_path))
                # 先解析本次目标，再判断是否允许补重试；其他目录中的同 inode
                # 只证明已入库，不能让字幕重试绕过去重并重新发布到另一个目录。
                if not disc_root and rmt_mode == RmtMode.LINK and not udf_flag and not self._filesize_cover:
                    existing = self._existing_media_files(media)
                    already_exists = bool(existing) if media.type == MediaType.MOVIE else False
                    if media.type != MediaType.MOVIE and media.get_episode_list():
                        covered = set()
                        for _, season_episode in existing:
                            item = MetaInfo(season_episode or '', mtype=MediaType.TV, use_llm=False)
                            for s in item.get_season_list():
                                covered.update((s, e) for e in item.get_episode_list())
                        wanted = {(s, e) for s in media.get_season_list() for e in media.get_episode_list()}
                        already_exists = bool(wanted) and wanted.issubset(covered)
                    # 有凭据时交给发布器校验；目标被外部替换也必须报错，不能
                    # 因已有历史而跳过验证并抹去待重试状态。
                    if already_exists and not pending_publication:
                        duplicate_count += 1
                        log.info("【Rmt】%s 已在媒体库入库，跳过重复硬链接" % file_name)
                        if self.dbhelper.insert_transfer_blacklist(file_item) is False:
                            success_flag = False
                            failed_count += 1
                            error_message = "防重复处理记录写入失败，等待重试"
                        continue
                    # 有待完成凭据或尚无历史时继续补重试；完整历史不重复刮削通知。
                # 新文件后缀
                file_ext = os.path.splitext(file_item)[-1]
                new_file = ret_file_path
                protected = any((media.note or {}).get(key, {}).get("status") == "confirmed"
                                for key in ("fractional_episode", "special_episode"))
                # Presence only selects recovery; publish_exclusive validates the
                # source/target evidence under its lock before acknowledging history.
                local_publication = (not disc_root and (not file_exist_flag or pending_publication) and
                                     rmt_mode in (RmtMode.LINK, RmtMode.COPY, RmtMode.MOVE, RmtMode.SOFTLINK))
                record_during_publication = bool(disc_root) or protected or local_publication
                publication_recorded = False
                from app.db.main_db import MainDb
                from app.db.transactions import DatabaseBusy, DatabaseWriteError
                if record_during_publication:
                    # Metadata lookup is outside both SQLite admission and the
                    # destination lock. The publication callback only writes SQL.
                    media.set_tmdb_info(self.media.get_tmdb_info(mtype=media.type,
                        tmdbid=media.tmdb_id, append_to_response="all"))
                def record_transfer():
                    nonlocal publication_recorded
                    with MainDb().write_transaction():
                        saved = self.dbhelper.insert_transfer_history(
                            in_from=in_from, rmt_mode=rmt_mode, in_path=reg_path,
                            out_path=new_file if not disc_root else None,
                            dest=dist_path, media_info=media)
                        # This acknowledges media bytes only. Subtitles have not
                        # run yet, so the monitor must still be allowed to retry.
                        if saved is False:
                            raise DatabaseWriteError('文件已落盘，记录未确认；请先核对，勿重复执行')
                    publication_recorded = True
                    return True
                def record_disc():
                    # The directory publisher holds one transaction around both
                    # records, and keeps MOVE sources if either write fails.
                    record_transfer()
                    return self.dbhelper.insert_transfer_blacklist(file_item) is not False
                if protected and file_exist_flag and not pending_publication and not os.path.samefile(file_item, ret_file_path):
                    raise ValueError("特殊集目标已存在不同文件，保留源文件")
                if pending_publication and record_during_publication:
                    # Feed the existing destination through exclusive publication,
                    # not overwrite/skip or the subtitle-only same-inode shortcut.
                    file_exist_flag = False
                    ret_file_path = os.path.splitext(ret_file_path)[0]
                # 已存在的文件数量
                exist_filenum = 0
                handler_flag = False
                # 路径存在
                if dir_exist_flag and not disc_root:
                    # 文件存在
                    if (file_exist_flag and rmt_mode == RmtMode.LINK
                            and os.path.samefile(file_item, ret_file_path)):
                        # A previous attempt may have published the file but
                        # failed to persist history or transfer subtitles. Reuse
                        # the media inode, but retry subtitles before blacklisting.
                        ret = self.__transfer_subtitles(org_name=file_item,
                                                        new_name=ret_file_path, rmt_mode=rmt_mode)
                        if ret != 0:
                            success_flag = False
                            failed_count += 1
                            alert_count += 1
                            error_message = "字幕转移失败，错误码 %s" % ret
                            alert_messages.append(error_message)
                            if udf_flag:
                                return __finish_transfer(False, error_message)
                            continue
                        handler_flag = True
                        new_file = ret_file_path
                        ret_file_path = os.path.splitext(ret_file_path)[0]
                    if file_exist_flag and not handler_flag:
                        exist_filenum = exist_filenum + 1
                        if rmt_mode != RmtMode.SOFTLINK:
                            if media.size > os.path.getsize(ret_file_path) and self._filesize_cover or udf_flag:
                                ret_file_path, ret_file_ext = os.path.splitext(ret_file_path)
                                new_file = "%s%s" % (ret_file_path, file_ext)
                                old_file = "%s%s" % (ret_file_path, ret_file_ext)
                                log.info("【Rmt】文件 %s 已存在，覆盖为 %s" % (old_file, new_file))
                                ret = self.__transfer_file(file_item=file_item,
                                                           new_file=new_file,
                                                           rmt_mode=rmt_mode,
                                                           over_flag=True, old_file=old_file, protected=protected,
                                                           record_callback=record_transfer if record_during_publication else None)
                                if ret != 0:
                                    success_flag = False
                                    error_message = "文件转移失败，错误码 %s" % ret
                                    self.progress.update(ptype="filetransfer", text=error_message)
                                    if udf_flag:
                                        return __finish_transfer(success_flag, error_message)
                                    failed_count += 1
                                    alert_count += 1
                                    if error_message not in alert_messages:
                                        alert_messages.append(error_message)
                                    continue
                                handler_flag = True
                            else:
                                if rmt_mode == RmtMode.LINK:
                                    duplicate_count += 1
                                    log.info("【Rmt】目标文件已存在，保留现有硬链接：%s" % ret_file_path)
                                else:
                                    log.warn("【Rmt】文件 %s 已存在" % ret_file_path)
                                    failed_count += 1
                                continue
                        else:
                            log.warn("【Rmt】文件 %s 已存在" % ret_file_path)
                            failed_count += 1
                            continue
                # 路径不存在
                elif not dir_exist_flag:
                    if not ret_dir_path:
                        log.error("【Rmt】拼装目录路径错误，无法从文件名中识别出季集信息：%s" % file_item)
                        success_flag = False
                        error_message = "识别失败，无法从文件名中识别出季集信息"
                        self.progress.update(ptype="filetransfer", text=error_message)
                        if udf_flag:
                            return __finish_transfer(success_flag, error_message)
                        # 记录未识别
                        is_need_insert_unknown = self.dbhelper.is_need_insert_transfer_unknown(reg_path)
                        if is_need_insert_unknown:
                            self.dbhelper.insert_transfer_unknown(reg_path, target_dir, rmt_mode)
                            alert_count += 1
                        failed_count += 1
                        if error_message not in alert_messages and is_need_insert_unknown:
                            alert_messages.append(error_message)
                        continue
                    else:
                        # 创建电录
                        log.debug("【Rmt】正在创建目录：%s" % ret_dir_path)
                        os.makedirs(ret_dir_path)
                # 转移原盘
                if disc_root:
                    # Only an existing video adds an extension to ret_file_path;
                    # unmatched template stems may contain meaningful dots.
                    disc_file_name = os.path.basename(ret_file_path or 'movie')
                    if file_exist_flag:
                        disc_file_name = os.path.splitext(disc_file_name)[0]
                    if not self.__transfer_disc_dir(file_item, ret_dir_path, rmt_mode, record_disc, cleaned,
                                                    media, disc_file_name,
                                                    monitor=in_from == SyncType.MON and rmt_mode != RmtMode.MOVE):
                        continue
                else:
                    # 开始转移文件
                    if not handler_flag:
                        if not ret_file_path:
                            log.error("【Rmt】拼装文件路径错误，无法从文件名中识别出集数：%s" % file_item)
                            success_flag = False
                            error_message = "识别失败，无法从文件名中识别出集数"
                            self.progress.update(ptype="filetransfer", text=error_message)
                            if udf_flag:
                                return __finish_transfer(success_flag, error_message)
                            # 记录未识别
                            is_need_insert_unknown = self.dbhelper.is_need_insert_transfer_unknown(reg_path)
                            if is_need_insert_unknown:
                                self.dbhelper.insert_transfer_unknown(reg_path, target_dir, rmt_mode)
                                alert_count += 1
                            failed_count += 1
                            if error_message not in alert_messages and is_need_insert_unknown:
                                alert_messages.append(error_message)
                            continue
                        new_file = "%s%s" % (ret_file_path, file_ext)
                        ret = self.__transfer_file(file_item=file_item,
                                                   new_file=new_file,
                                                   rmt_mode=rmt_mode,
                                                   over_flag=False, protected=protected,
                                                   record_callback=record_transfer if record_during_publication else None)
                        if ret != 0:
                            success_flag = False
                            error_message = "文件转移失败，错误码 %s" % ret
                            self.progress.update(ptype="filetransfer", text=error_message)
                            if udf_flag:
                                return __finish_transfer(success_flag, error_message)
                            failed_count += 1
                            alert_count += 1
                            if error_message not in alert_messages:
                                alert_messages.append(error_message)
                            continue
                # 媒体库刷新条目：类型-类别-标题-年份
                refresh_item = {"type": media.type, "category": media.category, "title": media.title,
                                "year": media.year, "target_path": dist_path}
                # 登记媒体库刷新
                if refresh_item not in refresh_library_items:
                    refresh_library_items.append(refresh_item)
                # 查询TMDB详情，需要全部数据
                if not record_during_publication:
                    media.set_tmdb_info(self.media.get_tmdb_info(mtype=media.type,
                                                                 tmdbid=media.tmdb_id,
                                                                 append_to_response="all"))
                # 下载字幕条目
                subtitle_item = {"type": media.type,
                                 "file": ret_file_path,
                                 "file_ext": os.path.splitext(file_item)[-1],
                                 "name": media.en_name if media.en_name else media.cn_name,
                                 "title": media.title,
                                 "year": media.year,
                                 "season": media.begin_season,
                                 "episode": media.begin_episode,
                                 "bluray": True if disc_root else False,
                                 "imdbid": media.imdb_id}
                # 转移历史记录
                try:
                    # Mark the whole item processed only after media AND subtitle
                    # stages succeed. Legacy paths still commit history with it.
                    with MainDb().write_transaction():
                        recorded = True if publication_recorded else record_transfer()
                        if recorded is not False and not disc_root:
                            recorded = self.dbhelper.insert_transfer_blacklist(file_item)
                        if recorded is False:
                            raise DatabaseWriteError('转移成功标记未确认，请核对后重试')
                except (DatabaseBusy, DatabaseWriteError):
                    recorded = False
                if recorded is False:
                    success_flag = False
                    failed_count += 1
                    alert_count += 1
                    error_message = "文件已落盘，但转移记录未确认；请先核对，勿重复执行"
                    log.error("【Rmt】%s：%s" % (error_message, file_item))
                    if error_message not in alert_messages:
                        alert_messages.append(error_message)
                    if udf_flag:
                        return __finish_transfer(False, error_message)
                    continue
                # Only enqueue follow-up work once the transfer is recorded.
                # DVDs, including numbered/mixed sets, have no standalone target
                # for the legacy Blu-ray/MP4 subtitle-provider adapter.
                if not contains_dvd and subtitle_item not in download_subtitle_items:
                    download_subtitle_items.append(subtitle_item)
                # 未识别手动识别或历史记录重新识别的批处理模式
                if isinstance(episode[1], bool) and episode[1]:
                    # 未识别手动识别，更改未识别记录为已处理
                    self.dbhelper.update_transfer_unknown_state(file_item)
                # 电影立即发送消息
                if media.type == MediaType.MOVIE:
                    self.message.send_transfer_movie_message(in_from,
                                                             media,
                                                             exist_filenum,
                                                             self._movie_category_flag)
                # 否则登记汇总发消息
                else:
                    # 按季汇总
                    message_key = "%s-%s" % (media.get_title_string(), media.get_season_string())
                    if not message_medias.get(message_key):
                        message_medias[message_key] = media
                    # 汇总集数、大小
                    if not message_medias[message_key].is_in_episode(media.get_episode_list()):
                        message_medias[message_key].total_episodes += media.total_episodes
                        message_medias[message_key].size += media.size
                # 生成nfo及poster
                if self._scraper_flag:
                    # 生成刮削文件
                    self.scraper.gen_scraper_files(media=media,
                                                   scraper_nfo=self._scraper_nfo,
                                                   scraper_pic=self._scraper_pic,
                                                   dir_path=ret_dir_path,
                                                   file_name='movie' if disc_type and media.type == MediaType.MOVIE
                                                   else os.path.basename(ret_file_path),
                                                   file_ext=file_ext)
                # 更新进度
                self.progress.update(ptype="filetransfer",
                                     value=round(total_count / len(Medias) * 100),
                                     text="%s 转移完成" % file_name)
                # 移动模式随机休眠（兼容一些网盘挂载目录）
                if rmt_mode == RmtMode.MOVE:
                    sleep(round(random.uniform(0, 1), 1))

            except Exception as err:
                success_flag = False
                failed_count += 1
                error_message = str(err)
                ExceptionUtils.exception_traceback(err)
                log.error("【Rmt】文件转移时发生错误：%s - %s" % (str(err), traceback.format_exc()))
        # 循环结束
        # 统计完成情况，发送通知
        if message_medias:
            self.message.send_transfer_tv_message(message_medias, in_from)
        # 刷新媒体库
        if refresh_library_items and self._refresh_mediaserver:
            self.mediaserver.refresh_library_by_items(refresh_library_items)
        # 启新进程下载字幕
        if download_subtitle_items:
            try:
                self.threadhelper.start_thread(Subtitle().download_subtitle_automatically, (download_subtitle_items,))
            except TaskQueueFull:
                # Media has already been published. Optional subtitle admission
                # must not turn that successful transfer into a failed retry.
                log.warn("【Rmt】字幕下载队列繁忙，媒体转移已完成，可稍后补下载字幕")
        # 总结
        log.info("【Rmt】%s 处理完成，总数：%s，失败：%s，重复：%s"
                 % (in_path, total_count, failed_count, duplicate_count))
        if alert_count > 0:
            self.message.send_transfer_fail_message(in_path, alert_count, "、".join(alert_messages))
        elif (failed_count == 0 and success_flag and rmt_mode == RmtMode.MOVE
              and not files and not root_path and os.path.isdir(in_path)):
            # A downloader may delete the entire source on success. An unrecognized
            # DVD or sidecar still belongs to the user even if no video suffix matches.
            try:
                if not remove_empty_tree(in_path):
                    return __finish_transfer(False, '源目录仍有未转移文件，已保留，请核对后重试')
            except OSError as error:
                return __finish_transfer(False, str(error))
        if failed_count and rmt_mode in (RmtMode.MOVE, RmtMode.RCLONE, RmtMode.MINIO):
            # A skipped collision still leaves a source file. Downloaders also
            # delete the payload when they receive a successful transfer result.
            return __finish_transfer(False, error_message or "部分文件未转移，已保留源文件")
        return __finish_transfer(success_flag, error_message)

    def transfer_manually(self, s_path, t_path, mode):
        """
        全量转移，用于使用命令调用
        :param s_path: 源目录
        :param t_path: 目的目录
        :param mode: 转移方式
        """
        if not s_path:
            return
        if not os.path.exists(s_path):
            print("【Rmt】源目录不存在：%s" % s_path)
            return
        if t_path:
            if not os.path.exists(t_path):
                print("【Rmt】目的目录不存在：%s" % t_path)
                return
        rmt_mode = ModuleConf.RMT_MODES.get(mode)
        if not rmt_mode:
            print("【Rmt】转移模式错误！")
            return
        print("【Rmt】转移模式为：%s" % rmt_mode.value)
        print("【Rmt】正在转移以下目录中的全量文件：%s" % s_path)
        for path in PathUtils.get_dir_level1_medias(s_path, RMT_MEDIAEXT):
            if PathUtils.is_invalid_path(path):
                continue
            ret, ret_msg = self.transfer_media(in_from=SyncType.MAN,
                                               in_path=path,
                                               target_dir=t_path,
                                               rmt_mode=rmt_mode)
            if not ret:
                print("【Rmt】%s 处理失败：%s" % (path, ret_msg))

    def __is_media_exists(self,
                          media_dest,
                          media):
        """
        判断媒体文件是否忆存在
        :param media_dest: 媒体文件所在目录
        :param media: 已识别的媒体信息
        :return: 目录是否存在，目录路径，文件是否存在，文件路径
        """
        # 返回变量
        dir_exist_flag = False
        file_exist_flag = False
        ret_dir_path = None
        ret_file_path = None
        # 电影
        if media.type == MediaType.MOVIE:
            # 目录名称
            dir_name, file_name = self.get_moive_dest_path(media)
            # 默认目录路径
            file_path = os.path.join(media_dest, dir_name)
            # 开启分类时目录路径
            if self._movie_category_flag:
                file_path = os.path.join(media_dest, media.category, dir_name)
                for m_type in [RMT_FAVTYPE, media.category]:
                    type_path = os.path.join(media_dest, m_type, dir_name)
                    # 目录是否存在
                    if os.path.exists(type_path):
                        file_path = type_path
                        break
            # 返回路径
            ret_dir_path = file_path
            # 路径存在标志
            if os.path.exists(file_path):
                dir_exist_flag = True
            # 文件路径
            file_dest = os.path.join(file_path, file_name)
            # 返回文件路径
            ret_file_path = file_dest
            # 文件是否存在
            for ext in RMT_MEDIAEXT:
                ext_dest = "%s%s" % (file_dest, ext)
                if os.path.exists(ext_dest):
                    file_exist_flag = True
                    ret_file_path = ext_dest
                    break
        # 电视剧或者动漫
        else:
            # 目录名称
            dir_name, season_name, file_name = self.get_tv_dest_path(media)
            # 剧集目录
            if (media.type == MediaType.TV and self._tv_category_flag) or (
                    media.type == MediaType.ANIME and self._anime_category_flag):
                media_path = os.path.join(media_dest, media.category, dir_name)
            else:
                media_path = os.path.join(media_dest, dir_name)
            # 季
            if media.get_season_list():
                # 季路径
                season_dir = os.path.join(media_path, season_name)
                # 返回目录路径
                ret_dir_path = season_dir
                # 目录是否存在
                if os.path.exists(season_dir):
                    dir_exist_flag = True
                # 处理集
                episodes = media.get_episode_list()
                if episodes:
                    # 集文件路径
                    file_path = os.path.join(season_dir, file_name)
                    # 返回文件路径
                    ret_file_path = file_path
                    # 文件存在标志
                    for ext in RMT_MEDIAEXT:
                        ext_dest = "%s%s" % (file_path, ext)
                        if os.path.exists(ext_dest):
                            file_exist_flag = True
                            ret_file_path = ext_dest
                            break
        return dir_exist_flag, ret_dir_path, file_exist_flag, ret_file_path

    def transfer_embyfav(self, item_path):
        """
        Emby/Jellyfin点红星后转移电影文件到精选分类
        :param item_path: 文件路径
        """
        if not item_path:
            return False
        if not self._movie_category_flag or not self._movie_path:
            return False
        if os.path.isdir(item_path):
            movie_dir = item_path
        else:
            movie_dir = os.path.dirname(item_path)
        # 已经是精选下的不处理
        movie_type = os.path.basename(os.path.dirname(movie_dir))
        if movie_type == RMT_FAVTYPE \
                or movie_type not in self.category.get_movie_categorys():
            return False
        movie_name = os.path.basename(movie_dir)
        movie_path = self.__get_best_target_path(mtype=MediaType.MOVIE, in_path=movie_dir)
        # 开始转移文件，转移到同目录下的精选目录
        org_path = os.path.join(movie_path, movie_type, movie_name)
        new_path = os.path.join(movie_path, RMT_FAVTYPE, movie_name)
        if os.path.exists(org_path):
            log.info("【Rmt】开始转移文件 %s 到 %s ..." % (org_path, new_path))
            if os.path.exists(new_path):
                log.info("【Rmt】目录 %s 已存在" % new_path)
                return False
            ret, retmsg = SystemUtils.move(org_path, new_path)
            if ret == 0:
                return True
            else:
                log.error("【Rmt】%s" % retmsg)
        else:
            log.error("【Rmt】%s 目录不存在" % org_path)
        return False

    def get_dest_path_by_info(self, dest, meta_info):
        """
        拼装转移重命名后的新文件地址
        :param dest: 目的目录
        :param meta_info: 媒体信息
        """
        if not dest or not meta_info:
            return None
        if meta_info.type == MediaType.MOVIE:
            dir_name, _ = self.get_moive_dest_path(meta_info)
            if self._movie_category_flag:
                return os.path.join(dest, meta_info.category, dir_name)
            else:
                return os.path.join(dest, dir_name)
        else:
            dir_name, season_name, _ = self.get_tv_dest_path(meta_info)
            if self._tv_category_flag:
                return os.path.join(dest, meta_info.category, dir_name, season_name)
            else:
                return os.path.join(dest, dir_name, season_name)

    def _existing_media_files(self, meta_info):
        """按作品身份查询各盘入库记录，同时验证文件仍实际存在。"""
        result = []
        for row in self.dbhelper.get_media_transfer_history(meta_info.tmdb_id, meta_info.type):
            if not row.DEST_PATH or not row.DEST_FILENAME:
                continue
            path = os.path.join(row.DEST_PATH, row.DEST_FILENAME)
            if not os.path.isfile(path):
                continue
            result.append((path, row.SEASON_EPISODE))
        return result

    def get_no_exists_medias(self, meta_info, season=None, total_num=None, episode_numbers=None):
        """
        根据媒体库目录结构，判断媒体是否存在
        :param meta_info: 已识别的媒体信息
        :param season: 季号，数字，剧集时需要
        :param total_num: 该季总集数，剧集时需要
        :return: 如果是电影返回已存在的电影清单：title、year，如果是剧集，则返回不存在的集的清单
        """
        # 电影
        if meta_info.type == MediaType.MOVIE:
            if self._existing_media_files(meta_info):
                return [{'title': meta_info.title, 'year': meta_info.year}]
            dir_name, _ = self.get_moive_dest_path(meta_info)
            for dest_path in self._movie_path:
                # 判断精选
                fav_path = os.path.join(dest_path, RMT_FAVTYPE, dir_name)
                fav_files = PathUtils.get_dir_files(fav_path, RMT_MEDIAEXT)
                # 其它分类
                if self._movie_category_flag:
                    dest_path = os.path.join(dest_path, meta_info.category, dir_name)
                else:
                    dest_path = os.path.join(dest_path, dir_name)
                files = PathUtils.get_dir_files(dest_path, RMT_MEDIAEXT)
                if len(files) > 0 or len(fav_files) > 0:
                    return [{'title': meta_info.title, 'year': meta_info.year}]
            return []
        # 电视剧
        else:
            dir_name, season_name, _ = self.get_tv_dest_path(meta_info)
            if season is None or not total_num:
                return []
            if meta_info.type == MediaType.ANIME:
                dest_paths = self._anime_path
                category_flag = self._anime_category_flag
            else:
                dest_paths = self._tv_path
                category_flag = self._tv_category_flag
            # 总需要的集
            total_episodes = (list(episode_numbers) if episode_numbers is not None
                          else list(range(1, total_num + 1)))
            # 已存在的集
            exists_episodes = []
            for _, season_episode in self._existing_media_files(meta_info):
                identity = MetaInfo(season_episode or '', mtype=MediaType.TV, use_llm=False)
                if season in identity.get_season_list():
                    exists_episodes.extend(identity.get_episode_list())
            for dest_path in dest_paths:
                if category_flag:
                    dest_path = os.path.join(dest_path, meta_info.category, dir_name, season_name)
                else:
                    dest_path = os.path.join(dest_path, dir_name, season_name)
                # 目录不存在
                if not os.path.exists(dest_path):
                    continue
                files = PathUtils.get_dir_files(dest_path, RMT_MEDIAEXT)
                for file in files:
                    file_meta_info = MetaInfo(os.path.basename(file), use_llm=False)
                    if not file_meta_info.get_season_list() or not file_meta_info.get_episode_list():
                        continue
                    if file_meta_info.get_name() != meta_info.title:
                        continue
                    if not file_meta_info.is_in_season(season):
                        continue
                    exists_episodes = list(set(exists_episodes).union(set(file_meta_info.get_episode_list())))
            return list(set(total_episodes).difference(set(exists_episodes)))

    def __get_best_target_path(self, mtype, in_path=None, size=0, rmt_mode=None):
        """
        查询一个最好的目录返回，有in_path时找与in_path同路径的，没有in_path时，顺序查找1个符合大小要求的，没有in_path和size时，返回第1个
        :param mtype: 媒体类型：电影、电视剧、动漫
        :param in_path: 源目录
        :param size: 文件大小
        """
        if not mtype:
            return None
        if mtype == MediaType.MOVIE:
            dest_paths = self._movie_path
        elif mtype == MediaType.TV:
            dest_paths = self._tv_path
        else:
            dest_paths = self._anime_path
        if rmt_mode == RmtMode.LINK and in_path:
            source_device = os.stat(in_path).st_dev
            candidates = dest_paths if isinstance(dest_paths, list) else [dest_paths]
            dest_paths = [path for path in candidates if path and os.path.isdir(path)
                          and os.stat(path).st_dev == source_device]
        if not dest_paths:
            return None
        if not isinstance(dest_paths, list):
            return dest_paths
        if isinstance(dest_paths, list) and len(dest_paths) == 1:
            return dest_paths[0]
        # 有输入路径的，匹配有共同上级路径的
        if in_path:
            # 先用自定义规则匹配 找同级目录最多的路径
            max_return_path = None
            max_path_len = 0
            for dest_path in dest_paths:
                try:
                    path_len = len(os.path.commonpath([in_path, dest_path]))
                    if path_len > max_path_len:
                        max_path_len = path_len
                        max_return_path = dest_path
                except Exception as err:
                    ExceptionUtils.exception_traceback(err)
                    continue
            if max_return_path:
                return max_return_path
        # 有输入大小的，匹配第1个满足空间存储要求的
        if size:
            for path in dest_paths:
                disk_free_size = SystemUtils.get_free_space_gb(path)
                if float(disk_free_size) > float(size / 1024 / 1024 / 1024):
                    return path
        # 默认返回第1个
        return dest_paths[0]

    def __get_best_unknown_path(self, in_path):
        """
        查找最合适的unknown目录
        :param in_path: 源目录
        """
        if not self._unknown_path:
            return None
        for unknown_path in self._unknown_path:
            if os.path.commonpath([in_path, unknown_path]) not in ["/", "\\"]:
                return unknown_path
        return self._unknown_path[0]

    def link_sync_file(self, src_path, in_file, target_dir, sync_transfer_mode):
        """
        对文件做纯链接处理，不做识别重命名，则监控模块调用
        :param : 来源渠道
        :param src_path: 源目录
        :param in_file: 源文件
        :param target_dir: 目的目录
        :param sync_transfer_mode: 明确的转移方式
        """
        new_file = in_file.replace(src_path, target_dir)
        # 纯链接同步同样不能把无效过滤配置记为成功的同步历史。
        if getattr(self, '_ignore_config_error', ''):
            return -1, "忽略词配置无效，暂停整理直到配置修正"
        from app.downloader import Downloader
        Downloader().check_monitored_files_complete([in_file])
        new_file_list, msg = self.check_ignore(file_list=[new_file])
        if not new_file_list:
            return 0, msg
        else:
            new_file = new_file_list[0]
        new_dir = os.path.dirname(new_file)
        if not os.path.exists(new_dir):
            os.makedirs(new_dir)
        return self.__transfer_command(file_item=in_file,
                                       target_file=new_file,
                                       rmt_mode=sync_transfer_mode), ""

    def _extra_destination(self, source, media, target_dir, directory_cache=None, revalidate=False):
        """Choose one verified parent directory, never every library or a source sibling."""
        config = (Config().get_config("media") or {}).get("extras") or {}
        profile = config.get("server_profile")
        if config.get("enabled") is not True or profile not in EXTRA_FOLDERS:
            raise ValueError("Extras 未启用或缺少有效 server_profile")
        fields = self.get_format_dict(media)
        template = self._movie_dir_rmt_format if media.type == MediaType.MOVIE else self._tv_dir_rmt_format
        dirname = re.sub(r"[-_\s.]*None", "", template.format(**fields))
        category = ((media.type == MediaType.MOVIE and self._movie_category_flag)
                    or (media.type == MediaType.TV and self._tv_category_flag)
                    or (media.type == MediaType.ANIME and self._anime_category_flag))
        def parent(root):
            return os.path.abspath(os.path.join(root, media.category, dirname) if category
                                   else os.path.join(root, dirname))
        key = (media.type.name, str(media.tmdb_id), dirname, bool(category),
               media.category if category else None)
        cache = directory_cache if directory_cache is not None else {}
        evidence = None
        if target_dir:
            root, folder = os.path.abspath(target_dir), parent(target_dir)
        else:
            evidence = cache.get(key)
            # Preflight shares one snapshot; publication rechecks its live witness.
            if evidence and revalidate and (not os.path.isdir(evidence["root"])
                                            or not os.path.isfile(evidence["witness"])):
                cache.pop(key, None)
                evidence = None
            if evidence is None:
                groups = {}
                for row in self.dbhelper.get_media_transfer_history(media.tmdb_id, media.type):
                    if not row.DEST or not row.DEST_PATH or not row.DEST_FILENAME:
                        continue
                    candidate = parent(row.DEST)
                    recorded = os.path.abspath(os.path.join(row.DEST_PATH, row.DEST_FILENAME))
                    if os.path.commonpath([candidate, recorded]) == candidate:
                        groups.setdefault((os.path.abspath(row.DEST), candidate), []).append(recorded)
                choices = []
                for (candidate_root, candidate_folder), records in groups.items():
                    # One live regular file proves this directory, but every other
                    # candidate directory must still be checked for ambiguity.
                    witness = next((record for record in records if os.path.isfile(record)), None)
                    if witness:
                        choices.append({"key": key, "root": candidate_root,
                                        "folder": candidate_folder, "witness": witness})
                if len(choices) != 1:
                    raise ValueError("Extras 所属作品目标目录不唯一或尚未入库，请指定目标目录")
                evidence = cache[key] = choices[0]
            root, folder = evidence["root"], evidence["folder"]
        if not os.path.isdir(root) or os.path.commonpath([root, folder]) != root or folder == root:
            raise ValueError("Extras 作品目录必须位于目标媒体库内")
        category_dir = EXTRA_FOLDERS[profile][media.note["extra"]["category"]]
        filename = StringUtils.clear_file_name(os.path.basename(source))
        destination = os.path.abspath(os.path.join(folder, category_dir, filename))
        # Prevent a pre-existing directory symlink from publishing outside the library.
        if os.path.commonpath([os.path.realpath(root), os.path.realpath(os.path.dirname(destination))]) != os.path.realpath(root):
            raise ValueError("Extras 目标路径越出媒体库")
        # Retain only the selected witness for publication; the batch cache is local.
        media.note["extra"]["directory_evidence"] = evidence
        return root, destination

    def _recheck_extra_destination(self, source, media, target_dir):
        """Revalidate the witness and path without changing a preflight destination."""
        extra = media.note["extra"]
        evidence = extra.get("directory_evidence")
        cache = {tuple(evidence["key"]): evidence} if evidence else {}
        root, destination = self._extra_destination(source, media, target_dir, cache, revalidate=True)
        # A moved library needs a new batch collision check, never silent rerouting.
        if root != extra["library_root"] or destination != extra["destination"]:
            raise ValueError("Extras 目标目录已变化，保留源文件等待重新预检")

    def _check_fractional_destinations(self, medias, target_dir, rmt_mode):
        """Preflight decimal destinations before publishing any file in the batch."""
        # All evidence-bound content receives the same preflight collision protection.
        fractional = {path for path, meta in medias.items() if meta and not meta.skip_reason
                      and any((meta.note or {}).get(key, {}).get("status") == "confirmed"
                              for key in ("fractional_episode", "special_episode", "extra"))}
        if not fractional:
            return {}
        roots, destinations = {}, {}
        extra_directories = {}  # Shared only by this preflight, never across batches.
        for path, meta in medias.items():
            if not meta or meta.skip_reason or not meta.tmdb_info:
                continue
            try:
                if (meta.note or {}).get("extra"):
                    root, destination = self._extra_destination(path, meta, target_dir, extra_directories)
                    meta.note["extra"].update(library_root=root, destination=destination)
                    destinations.setdefault(os.path.normcase(os.path.abspath(os.path.splitext(destination)[0])), []).append(path)
                    continue
                root = target_dir or self.__get_best_target_path(
                    mtype=meta.type, in_path=path, size=os.path.getsize(path), rmt_mode=rmt_mode)
                if not root:
                    raise ValueError("目标目录未确定")
                roots[path] = root
                _, _, exists, destination = self.__is_media_exists(root, meta)
                if not destination:
                    raise ValueError("无法生成目标文件名")
                stem = os.path.splitext(destination)[0] if exists else destination
                destinations.setdefault(os.path.normcase(os.path.abspath(stem)), []).append(path)
                # 已存在的不同内容不能被小数集按体积覆盖；同一硬链接重试可通过。
                if path in fractional and exists and not os.path.samefile(path, destination):
                    meta.skip_reason = "小数集目标已存在不同文件，保留源文件"
            except Exception as err:
                if path in fractional:
                    meta.skip_reason = "小数集目标校验失败：%s" % err
        for paths in destinations.values():
            if len(paths) < 2 or not fractional.intersection(paths):
                continue
            try:
                if all(os.path.samefile(paths[0], other) for other in paths[1:]):
                    continue
            except OSError as err:
                # Sources can disappear during preflight; fail this collision group only.
                for path in paths:
                    medias[path].skip_reason = "目标冲突校验失败，保留源文件：%s" % err
                continue
            # 整数文件仍可整理；同名小数文件全部跳过，避免先写入者获胜。
            for path in fractional.intersection(paths):
                medias[path].skip_reason = "小数集与本批其他文件目标冲突，保留源文件"
        return roots

    def get_format_dict(self, media):
        """
        根据媒体信息，返回Format字典
        """
        if not media:
            return {}
        episode_title = self.media.get_episode_title(media)
        # 此处使用独立对象，避免影响语言
        en_title = Media().get_tmdb_en_title(media)
        return {
            "title": StringUtils.clear_file_name(media.title),
            "en_title": StringUtils.clear_file_name(en_title),
            "original_name": StringUtils.clear_file_name(os.path.splitext(media.org_string or "")[0]),
            "original_title": StringUtils.clear_file_name(media.original_title),
            "name": StringUtils.clear_file_name(media.get_name()),
            "year": media.year,
            "edition": media.get_edtion_string() or None,
            # 独立剪辑版占位符；空值沿用可选字段的分隔符清理。
            "cut": getattr(media, "cut", None) or None,
            "videoFormat": media.resource_pix,
            "releaseGroup": media.resource_team,
            "effect": media.resource_effect,
            "videoCodec": media.video_encode,
            "audioCodec": media.audio_encode,
            "tmdbid": media.tmdb_id,
            "season": media.get_season_seq(),
            "episode": media.get_episode_seqs(),
            "episode_title": StringUtils.clear_file_name(episode_title),
            "season_episode": "%s%s" % (media.get_season_item(), media.get_episode_items()),
            "part": media.part
        }

    def get_moive_dest_path(self, media_info):
        """
        计算电影文件路径
        :return: 电影目录、电影名称
        """
        format_dict = self.get_format_dict(media_info)
        dir_name = re.sub(r"[-_\s.]*None", "", self._movie_dir_rmt_format.format(**format_dict))
        file_name = re.sub(r"[-_\s.]*None", "", self._movie_file_rmt_format.format(**format_dict))
        return dir_name, file_name

    def get_tv_dest_path(self, media_info):
        """
        计算电视剧文件路径
        :return: 电视剧目录、季目录、集名称
        """
        format_dict = self.get_format_dict(media_info)
        dir_name = re.sub(r"[-_\s.]*None", "", self._tv_dir_rmt_format.format(**format_dict))
        season_name = re.sub(r"[-_\s.]*None", "", self._tv_season_rmt_format.format(**format_dict))
        file_name = re.sub(r"[-_\s.]*None", "", self._tv_file_rmt_format.format(**format_dict))
        return dir_name, season_name, file_name

    def filter_monitor_files(self, paths):
        """Apply the scan threshold to incoming events before identification."""
        if not self._guard_monitor_size or not self._min_filesize:
            return list(paths)
        extras = ((Config().get_config("media") or {}).get("extras") or {}).get("enabled") is True
        selected = []
        for path in paths:
            try:
                if (os.path.getsize(path) < self._min_filesize
                        and not extract_special(os.path.basename(path), extras)[1]):
                    log.info("【Rmt】低于目录监控大小限制，忽略：%s" % path)
                    continue
            except OSError:
                # A disappeared file is not a successful size-filter decision.
                pass
            selected.append(path)
        return selected

    def check_ignore(self, file_list):
        """
        检查过滤文件列表中忽略项目
        :param file_list: 文件路径列表
        """
        if not file_list:
            return [], ""
        # Malformed persisted filters must never result in unfiltered transfers.
        if self._ignore_config_error:
            return [], "忽略词配置无效，暂停整理直到配置修正"
        #  过滤掉文件列表中文件路径包含文件路径转移忽略词的
        if self._ignored_paths:
            try:
                for file in file_list[:]:
                    if re.findall(self._ignored_paths, os.path.dirname(file)):
                        log.info(f"【Rmt】{file} 文件路径含转移忽略词，已忽略转移")
                        file_list.remove(file)
                if not file_list:
                    return [], "排除文件路径转移忽略词后，没有新文件需要处理"
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                log.error("【Rmt】文件路径转移忽略词设置有误：%s" % str(err))

        #  过滤掉文件列表中文件名包含文件名转移忽略词的
        if self._ignored_files:
            try:
                for file in file_list[:]:
                    if re.findall(self._ignored_files, os.path.basename(file)):
                        log.info(f"【Rmt】{file} 文件名包含转移忽略词，已忽略转移")
                        file_list.remove(file)
                if not file_list:
                    return [], "排除文件名转移忽略词后，没有新文件需要处理"
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                log.error("【Rmt】文件名转移忽略词设置有误：%s" % str(err))

        return file_list, ""

    def get_media_exists_flag(self, mtype, title, year, mediaid):
        """
        获取媒体存在标记：是否存在、是否订阅
        :param: mtype 媒体类型
        :param: title 媒体标题
        :param: year 媒体年份
        :param: mediaid TMDBID/DB:豆瓣ID/BG:Bangumi的ID
        :return: 1-已订阅/2-已下载/0-不存在未订阅, RSSID
        """
        if str(mediaid).isdigit():
            tmdbid = mediaid
        else:
            tmdbid = None
        if mtype in ["MOV", "电影", MediaType.MOVIE]:
            rssid = self.dbhelper.get_rss_movie_id(title=title, year=year, tmdbid=tmdbid)
        else:
            if not tmdbid:
                # 状态查询只需从片名提取本地订阅使用的名称和季号。
                meta_info = MetaInfo(title=title, use_llm=False)
                title = meta_info.get_name()
                season = meta_info.get_season_string()
                if season:
                    year = None
            else:
                season = None
            rssid = self.dbhelper.get_rss_tv_id(title=title, year=year, season=season, tmdbid=tmdbid)
        if rssid:
            # 已订阅
            fav = "1"
        elif MediaServer().check_item_exists(title=title, year=year, tmdbid=tmdbid):
            # 已下载
            fav = "2"
        else:
            # 未订阅、未下载
            fav = "0"
        return fav, rssid


if __name__ == "__main__":
    """
    手工转移时，使用命名行调用
    """
    Config().init_syspath()

    parser = argparse.ArgumentParser(description='文件转移工具')
    parser.add_argument('-m', '--mode', dest='mode', required=True,
                        help='转移模式：link copy softlink move rclone rclonecopy minio miniocopy')
    parser.add_argument('-s', '--source', dest='s_path', required=True, help='硬链接源目录路径')
    parser.add_argument('-d', '--target', dest='t_path', required=False, help='硬链接目的目录路径')
    args = parser.parse_args()
    if os.environ.get('NASTOOL_CONFIG'):
        print("【Rmt】配置文件地址：%s" % os.environ.get('NASTOOL_CONFIG'))
        print("【Rmt】源目录路径：%s" % args.s_path)
        if args.t_path:
            print("【Rmt】目的目录路径：%s" % args.t_path)
        else:
            print("【Rmt】目的目录为配置文件中的电影、电视剧媒体库目录")
        FileTransfer().transfer_manually(args.s_path, args.t_path, args.mode)
    else:
        print("【Rmt】未设置环境变量，请先设置 NASTOOL_CONFIG 环境变量为配置文件地址")
