"""Publish ordinary .sub sidecars, keeping a VobSub index with its picture data."""
import hashlib
import json
import os

from app.media.meta.bluray_cleanup import disc_fingerprint
from app.media.meta.extra_transfer import has_pending_publication, publish_exclusive
from app.utils import SystemUtils
from app.utils.isolated_io import get_io_pool
from app.utils.types import RmtMode
from config import Config


def move_receipt(source_video, target_video, mode):
    if mode not in (RmtMode.MOVE, RmtMode.RCLONE, RmtMode.MINIO):
        return None
    key = json.dumps([os.path.abspath(source_video), os.path.abspath(target_video), mode.name])
    name = hashlib.sha256(key.encode()).hexdigest() + '.json'
    return os.path.join(Config().get_config_path(), 'vobsub-cleanup', name)


def finish_move(receipt):
    if not receipt or not os.path.isfile(receipt):
        return
    with open(receipt, encoding='utf-8') as stream:
        record = json.load(stream)
    # Both outputs were acknowledged before this receipt was written. For
    # local moves we can also verify that both directory entries still exist.
    def check_target(target):
        expected = record['targets'].get(target)
        if expected is not None and (os.path.islink(target) or disc_fingerprint(target) != expected):
            raise ValueError("已发布的字幕发生变化，保留源字幕：%s" % target)

    for target in record['targets']:
        check_target(target)
    for path, (expected, target) in record['sources'].items():
        if os.path.lexists(path):
            check_target(target)
            if target in record['targets'] and os.path.realpath(path) == os.path.realpath(target):
                raise ValueError("字幕源和目标指向同一路径，暂停清理：%s" % path)
            if disc_fingerprint(path) != expected:
                raise ValueError("源字幕发生变化，暂停清理：%s" % path)
            os.unlink(path)
    os.unlink(receipt)


def transfer_sub(source, index, media_stem, tags, mode, transfer, receipt):
    """Called under the destination stem lock. A partial pair is retryable."""
    components = {'.idx': os.path.abspath(index)} if index else {}
    components['.sub'] = os.path.abspath(source)
    originals = {path: disc_fingerprint(path) for path in components.values()}
    timeout = SystemUtils.get_external_transfer_timeout()
    bulk = get_io_pool('bulk')
    remote_copy = {RmtMode.RCLONE: RmtMode.RCLONECOPY, RmtMode.RCLONECOPY: RmtMode.RCLONECOPY,
                   RmtMode.MINIO: RmtMode.MINIOCOPY, RmtMode.MINIOCOPY: RmtMode.MINIOCOPY}.get(mode)
    verified = {}
    if remote_copy:
        # Remote object names cannot be reserved by inspecting the local mount.
        # A content-derived track name distinguishes releases and survives retries.
        hashes = [bulk.execute('hash', path=path, timeout=timeout) for path in components.values()]
        track = hashlib.sha256(''.join(hashes).encode()).hexdigest()[:24]
        stem = media_stem + '.source-' + track + tags[0]
        for ext, path in components.items():
            ret = transfer(path, stem + ext, remote_copy)
            if ret != 0:
                return ret
    else:
        stem, verified = _select_local_stem(os.path.abspath(media_stem), tags, components, mode, timeout)
        for ext, path in components.items():
            target = stem + ext
            if target not in verified or has_pending_publication(path, target):
                publish_exclusive(path, target, mode, transfer, lambda: True, retain_source=True)
                verified[target] = disc_fingerprint(target)
                if not _same_content(path, target, timeout):
                    raise OSError("字幕发布后内容不符：%s" % target)
        for target, expected in verified.items():
            if disc_fingerprint(target) != expected:
                raise OSError("已发布的字幕发生变化：%s" % target)
    if any(disc_fingerprint(path) != expected for path, expected in originals.items()):
        raise OSError("字幕在整理期间发生变化，已保留源文件")
    if receipt:
        # The first unlink can succeed while the second fails. Finish this exact
        # pair on retry, before classifying the remaining SUB as a standalone track.
        sources = {path: (originals[path], stem + ext) for ext, path in components.items()
                   if remote_copy or os.path.realpath(path) != os.path.realpath(stem + ext)}
        if sources:
            get_io_pool().execute('write_json_atomic', path=receipt, value={'sources': sources, 'targets': verified})
            finish_move(receipt)
    return 0


def _same_content(source, target, timeout):
    return os.path.samefile(source, target) or get_io_pool('bulk').execute(
        'compare', source=source, target=target, timeout=timeout)


def _select_local_stem(media_stem, tags, components, mode, timeout):
    # Older transfers kept the original extension case. On a case-sensitive NAS
    # an occupied .IDX or .SUB must not acquire a second, unrelated lowercase pair.
    candidate_names = {os.path.basename(media_stem) + tag for tag in tags}
    occupied = set()
    with os.scandir(os.path.dirname(media_stem)) as entries:
        for entry in entries:
            name, ext = os.path.splitext(entry.name)
            if name not in candidate_names or ext.lower() not in ('.idx', '.sub') or ext == ext.lower():
                continue
            canonical = os.path.splitext(entry.path)[0] + ext.lower()
            if not entry.is_file() or not os.path.isfile(canonical) or not os.path.samefile(entry.path, canonical):
                occupied.add(name)
    for tag in tags:
        stem = media_stem + tag
        # A standalone text SUB must not inherit an unrelated binary index.
        if os.path.basename(stem) in occupied or ('.idx' not in components and os.path.lexists(stem + '.idx')):
            continue
        existing = {}
        for ext, source in components.items():
            target = stem + ext
            if not os.path.lexists(target):
                continue
            if not os.path.isfile(target):
                break
            if os.path.islink(target) and (mode != RmtMode.SOFTLINK or not os.path.samefile(source, target)):
                break
            existing[target] = disc_fingerprint(target)
            if not _same_content(source, target, timeout):
                break
        else:
            return stem, existing
    raise FileExistsError("字幕轨道重名过多：%s" % media_stem)
