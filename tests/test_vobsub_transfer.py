"""Ordinary movie sidecars, through the actual transfer entry and retry paths."""
import os
from pathlib import Path
import shutil
import tempfile
from unittest import TestCase
from unittest.mock import patch

from app.filetransfer import FileTransfer
from app.utils.types import RmtMode


class VobSubTransferTest(TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.video = self.root / 'Arrival.2016.mkv'
        self.target = self.root / 'library' / 'Arrival (2016).mkv'
        self.target.parent.mkdir()
        self.video.write_bytes(b'video')
        self.sub = self.video.with_suffix('.chs.SUB')
        self.idx = self.video.with_suffix('.chs.IDX')
        self.sub.write_bytes(b'\0picture bytes')
        self.idx.write_bytes(b'# VobSub index file, v7\nid: zh, index: 0')
        self.transfer = FileTransfer.__new__(FileTransfer)

    def sidecars(self, mode):
        return self.transfer._FileTransfer__transfer_subtitles(str(self.video), str(self.target), mode)

    def test_local_modes_keep_components_together_under_the_configured_transfer_mode(self):
        for mode in (RmtMode.COPY, RmtMode.LINK, RmtMode.SOFTLINK, RmtMode.MOVE):
            with self.subTest(mode=mode):
                self.assertEqual(self.sidecars(mode), 0)
                for src, ext, content in ((self.sub, '.sub', b'\0picture bytes'),
                                          (self.idx, '.idx', b'# VobSub index file, v7\nid: zh, index: 0')):
                    target = self.target.with_suffix('.chi.zh-cn' + ext)
                    self.assertEqual(target.read_bytes(), content)
                    self.assertEqual(target.is_symlink(), mode == RmtMode.SOFTLINK)
                    if mode != RmtMode.MOVE:
                        self.assertEqual(os.path.samefile(src, target), mode != RmtMode.COPY)
                    else:
                        self.assertFalse(src.exists())
                    target.unlink()

    def test_conflicting_index_and_previously_published_sub_are_resolved_as_a_pair(self):
        base = self.target.with_suffix('.chi.zh-cn.sub')
        base.write_bytes(self.sub.read_bytes())
        self.assertEqual(self.sidecars(RmtMode.COPY), 0)
        self.assertEqual(base.with_suffix('.idx').read_bytes(), self.idx.read_bytes())
        occupied = b'x' * self.idx.stat().st_size
        base.with_suffix('.idx').write_bytes(occupied)
        for _ in range(2):
            self.assertEqual(self.sidecars(RmtMode.COPY), 0)
        numbered = self.target.with_suffix('.chi.zh-cn.简体中文(1).sub')
        self.assertEqual(numbered.read_bytes(), self.sub.read_bytes())
        self.assertEqual(numbered.with_suffix('.idx').read_bytes(), self.idx.read_bytes())
        self.assertEqual(base.with_suffix('.idx').read_bytes(), occupied)
        self.assertEqual(len(list(self.target.parent.iterdir())), 4)

    def test_interrupted_move_cleanup_completes_on_retry(self):
        unlink = os.unlink
        def interrupt(path, *args, **kwargs):
            if path == str(self.sub):
                raise PermissionError('file busy')
            return unlink(path, *args, **kwargs)
        with patch('app.media.meta.vobsub_transfer.os.unlink', side_effect=interrupt):
            with self.assertRaises(PermissionError):
                self.sidecars(RmtMode.MOVE)
        self.assertTrue(self.sub.exists())
        self.assertFalse(self.idx.exists())
        target = self.target.with_suffix('.chi.zh-cn.sub')
        saved = self.root / 'verified-output'
        target.rename(saved)
        target.write_bytes(b'replaced track')
        with self.assertRaisesRegex(ValueError, '已发布的字幕发生变化'):
            self.sidecars(RmtMode.MOVE)
        self.assertTrue(self.sub.exists())
        os.replace(saved, target)
        self.assertEqual(self.sidecars(RmtMode.MOVE), 0)
        self.assertFalse(self.sub.exists())
        self.assertEqual(self.target.with_suffix('.chi.zh-cn.sub').read_bytes(), b'\0picture bytes')
        self.assertTrue(self.target.with_suffix('.chi.zh-cn.idx').is_file())

    def test_failed_primary_copy_retries_from_normal_media_transfer(self):
        from tests.test_bluray_transfer import BlurayTransferTest
        fixture = BlurayTransferTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        copy = fixture.transfer._FileTransfer__transfer_command
        def fail_primary(file_item, target_file, rmt_mode):
            if file_item == str(self.sub):
                return -1
            return copy(file_item, target_file, rmt_mode)
        with patch.object(fixture.transfer, '_FileTransfer__transfer_command', side_effect=fail_primary):
            self.assertFalse(fixture.run_transfer(in_path=str(self.video))[0])
        self.assertTrue(all(path.exists() for path in (self.sub, self.idx, self.video)))
        self.assertFalse(fixture.transfer.dbhelper.is_transfer_in_blacklist(str(self.video)))
        ok, message = fixture.run_transfer(in_path=str(self.video))
        self.assertTrue(ok, message)
        tracks = list(fixture.library.rglob('*.sub'))
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].read_bytes(), self.sub.read_bytes())
        self.assertEqual(tracks[0].with_suffix('.idx').read_bytes(), self.idx.read_bytes())
        self.assertTrue(fixture.transfer.dbhelper.is_transfer_in_blacklist(str(self.video)))

    def test_standalone_microdvd_avoids_orphan_index_and_binary_sub_needs_index(self):
        self.idx.unlink()
        with self.assertRaisesRegex(ValueError, "SUB"):
            self.sidecars(RmtMode.MOVE)
        self.assertTrue(self.sub.exists())
        self.sub.write_bytes(b'{1}{24}First line\n')
        orphan = self.target.with_suffix('.chi.zh-cn.IDX')
        orphan.write_bytes(b'other index')
        self.assertEqual(self.sidecars(RmtMode.COPY), 0)
        self.assertFalse(orphan.with_suffix('.sub').exists())
        self.assertEqual(next(self.target.parent.glob('*.sub')).read_bytes(), self.sub.read_bytes())

    def test_remote_copy_distinguishes_two_tracks_and_reuses_names_on_retry(self):
        second = self.video.with_suffix('.zh-cn.sub')
        second.write_bytes(self.sub.read_bytes())
        second.with_suffix('.idx').write_bytes(b'different index')
        for mode in (RmtMode.RCLONECOPY, RmtMode.MINIOCOPY):
            with self.subTest(mode=mode):
                objects = {}
                def transport(file_item, target_file, rmt_mode):
                    self.assertEqual(rmt_mode, mode)
                    objects[Path(target_file).name] = Path(file_item).read_bytes()
                    return 0
                with patch.object(self.transfer, '_FileTransfer__transfer_command', side_effect=transport):
                    self.assertEqual(self.sidecars(mode), 0)
                    self.assertEqual(self.sidecars(mode), 0)
                indexes = [name for name in objects if name.endswith('.idx')]
                self.assertEqual(len(objects), 4)
                self.assertEqual({objects[name] for name in indexes}, {self.idx.read_bytes(), b'different index'})
                for name in indexes:
                    self.assertEqual(objects[str(Path(name).with_suffix('.sub'))], self.sub.read_bytes())

    def test_remote_move_failure_keeps_movie_and_both_sidecars_for_retry(self):
        for mode in (RmtMode.RCLONE, RmtMode.MINIO):
            with self.subTest(mode=mode):
                self.video.write_bytes(b'video')
                self.sub.write_bytes(b'\0subtitle')
                self.idx.write_bytes(b'index')
                remote = self.root / mode.name
                remote.mkdir()
                moves = []
                fail_primary = True
                def transport(file_item, target_file, rmt_mode):
                    if file_item == str(self.sub) and fail_primary:
                        return -1
                    shutil.copyfile(file_item, remote / Path(target_file).name)
                    if rmt_mode == mode:
                        moves.append(file_item)
                        Path(file_item).unlink()
                    return 0
                with patch.object(self.transfer, '_FileTransfer__transfer_command', side_effect=transport):
                    def run():
                        return self.transfer._FileTransfer__transfer_file(str(self.video), str(self.target), mode)
                    self.assertNotEqual(run(), 0)
                    self.assertTrue(all(path.exists() for path in (self.video, self.idx, self.sub)))
                    fail_primary = False
                    self.assertEqual(run(), 0)
                self.assertEqual(moves, [str(self.video)])
                self.assertFalse(any(path.exists() for path in (self.video, self.idx, self.sub)))
                payload = next(remote.glob('*.sub'))
                self.assertEqual(payload.read_bytes(), b'\0subtitle')
                self.assertEqual(payload.with_suffix('.idx').read_bytes(), b'index')
                self.assertEqual(len(list(remote.iterdir())), 3)
