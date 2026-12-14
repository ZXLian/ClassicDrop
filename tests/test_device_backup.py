"""Backing up an iPod's music, videos, podcasts and audiobooks to a computer folder (device_backup.py)."""
import json
import os
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_classicdrop import FIXTURES, Device, fingerprint, mock_device
from test_native_covers import covered_m4a, picture
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

import device_backup
from device_backup import MANIFEST, backup_device
from library import playlist_edit, reclassify_tracks
from progress import Cancelled
from transfer import apply_device_covers, transfer, update_library


class DeviceBackupTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.root = self.site / "ipod"
        self.backups = self.site / "backups"
        self.out = self.site / "backup"
        self.out.mkdir()
        self.device = mock_device(self.root)
        song = covered_m4a(self.site / "Song.m4a", "red")
        mp3 = self.site / "Tone.mp3"
        shutil.copyfile(FIXTURES / "tone.mp3", mp3)
        book = self.site / "Chapter.m4b"
        shutil.copyfile(FIXTURES / "aac.m4a", book)
        episode = covered_m4a(self.site / "Episode.m4a", "blue")
        transfer(self.device, [song, mp3, book, episode], self.backups)
        self.device = Device.open(self.root)
        snap = self.device.library.snapshot
        self.assertEqual(len(snap.tracks), 4)
        self.song = next(t for t in snap.tracks if t.title == "Song")
        self.episode = next(t for t in snap.tracks if t.title == "Episode")
        self.tone = next(t for t in snap.tracks if t.metadata.location.endswith(".mp3"))
        self.book = next(t for t in snap.tracks if t.metadata.location.endswith(".m4b"))
        tracks = []
        for t in snap.tracks:  # details changed in the library only, as the song editor does
            if t.track_id == self.song.track_id:
                t = replace(t, title="晴天", artist="周杰伦", album="叶惠美", track_number=3)
            elif t.track_id == self.tone.track_id:
                t = replace(t, title="Tone", artist="Tester", album="Sines", track_number=1)
            elif t.track_id == self.book.track_id:
                t = replace(t, title="第一章", artist="作者", album="某书", track_number=1)
            elif t.track_id == self.episode.track_id:
                t = replace(t, title="第 12 期", album="某节目")
            tracks.append(t)
        desired = replace(snap, tracks=tuple(tracks))
        desired = reclassify_tracks(desired, [self.episode.track_id], "podcast")
        self.save(desired)
        self.save(playlist_edit(self.device.library.snapshot, [self.tone.track_id, self.song.track_id], name="跑步"))

    def save(self, desired):
        update_library(self.device, desired, self.backups)
        self.device = Device.open(self.root)

    def backup(self, **kwargs):
        return backup_device(self.device, self.out, **kwargs)

    def test_tree_layout_carries_the_library_details_and_playlists(self):
        result = self.backup()
        self.assertEqual((result.copied, result.updated, result.skipped, result.failed), (4, 0, 0, []))
        song = self.out / "音乐" / "周杰伦" / "叶惠美" / "03 晴天.m4a"
        tone = self.out / "音乐" / "Tester" / "Sines" / "01 Tone.mp3"
        book = self.out / "有声书" / "作者 - 某书" / "01 第一章.m4b"
        self.assertTrue(song.is_file() and tone.is_file() and book.is_file())
        episode, = (self.out / "播客" / "某节目").iterdir()
        self.assertTrue(episode.name.endswith(" 第 12 期.m4a"))
        tags = MP4(song).tags
        self.assertEqual((tags["©nam"], tags["©ART"], tags["©alb"], tags["trkn"]),
                         (["晴天"], ["周杰伦"], ["叶惠美"], [(3, 0)]))
        self.assertTrue(tags["covr"])
        id3 = MP3(tone).tags
        self.assertEqual((str(id3["TIT2"]), str(id3["TPE1"]), str(id3["TALB"])), ("Tone", "Tester", "Sines"))
        self.assertEqual(id3.version[:2], (2, 3))
        # The audio itself is the iPod's: only tags differ.
        original = self.root / self.device.library.snapshot.tracks[0].metadata.location
        self.assertEqual(MP4(song).info.length, MP4(original).info.length)
        playlist = (self.out / "歌单" / "跑步.m3u8").read_text(encoding="utf8").splitlines()
        self.assertEqual(playlist[0], "#EXTM3U")
        paths = [line for line in playlist if not line.startswith("#")]
        self.assertEqual([(self.out / "歌单" / p).resolve() for p in paths], [tone.resolve(), song.resolve()])
        self.assertEqual(result.playlists, 1)
        # No scratch file is left behind, and the iPod is only read.
        self.assertFalse(any(p.name.startswith(".classicdrop-") and p.name != MANIFEST for p in self.out.rglob("*")))
        self.assertEqual(Device.open(self.root).version, self.device.version)

    def test_flat_layout(self):
        self.backup(layout="flat")
        names = sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob("*")
                       if p.is_file() and p.suffix != ".json")
        self.assertIn("音乐/周杰伦 - 晴天.m4a", names)
        self.assertIn("音乐/Tester - Tone.mp3", names)
        self.assertIn("有声书/作者 - 第一章.m4b", names)

    def test_second_backup_copies_only_what_changed_and_keeps_edited_copies(self):
        self.backup()
        again = self.backup()
        self.assertEqual((again.copied, again.updated, again.skipped), (0, 0, 4))
        song = self.out / "音乐" / "周杰伦" / "叶惠美" / "03 晴天.m4a"
        tone = self.out / "音乐" / "Tester" / "Sines" / "01 Tone.mp3"
        before_tone = fingerprint(tone)
        tone.write_bytes(tone.read_bytes() + b"edited by the user")
        edited = fingerprint(tone)
        snap = self.device.library.snapshot
        self.save(replace(snap, tracks=tuple(
            replace(t, album="叶惠美 (Remastered)") if t.title == "晴天"
            else replace(t, title="Tone 2") if t.title == "Tone" else t for t in snap.tracks)))
        changed = self.backup()
        self.assertEqual((changed.copied, changed.updated, changed.skipped), (0, 2, 2))
        # Untouched since the last backup: moved to where the new album puts it.
        self.assertFalse(song.exists())
        self.assertFalse(song.parent.exists())
        moved = self.out / "音乐" / "周杰伦" / "叶惠美 (Remastered)" / "03 晴天.m4a"
        self.assertEqual(MP4(moved).tags["©alb"], ["叶惠美 (Remastered)"])
        # Changed by the user: left alone, the new details go into a new copy.
        self.assertEqual(fingerprint(tone), edited)
        self.assertNotEqual(edited, before_tone)
        self.assertTrue((self.out / "音乐" / "Tester" / "Sines" / "01 Tone 2.mp3").is_file())

    def edit_tone(self, **changes):
        snap = self.device.library.snapshot
        self.save(replace(snap, tracks=tuple(replace(t, **changes) if t.track_id == self.tone.track_id else t
                                             for t in snap.tracks)))

    def test_same_stamp_edit_survives_in_place_update(self):
        self.backup()
        tone, = self.out.rglob("*.mp3")
        stamp = tone.stat()
        edited = tone.read_bytes()[:-4] + b"Mine"
        tone.write_bytes(edited)
        os.utime(tone, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.edit_tone(genre="Rock")
        self.assertEqual(self.backup().updated, 1)
        self.assertEqual(tone.read_bytes(), edited)
        new, = (p for p in self.out.rglob("*.mp3") if p != tone)
        self.assertEqual(str(MP3(new).tags["TCON"]), "Rock")
        self.assertIn(new.name, (self.out / "歌单/跑步.m3u8").read_text(encoding="utf8"))
        self.assertEqual(self.backup().skipped, 4)

    def test_edit_during_copy_survives_move(self):
        self.backup()
        tone, = self.out.rglob("*.mp3")
        self.edit_tone(title="New")
        def edit(line):
            if line.startswith("备份 1/1"):
                tone.write_bytes(b"local edit")
        self.assertEqual(self.backup(report=edit).updated, 1)
        self.assertEqual(tone.read_bytes(), b"local edit")

    def test_unverified_legacy_copy_is_not_overwritten(self):
        self.backup()
        tone, = self.out.rglob("*.mp3")
        original = tone.read_bytes()
        path = self.out / MANIFEST
        data = json.loads(path.read_bytes())
        import hashlib
        art = device_backup._Artwork(self.device)
        for track in self.device.library.snapshot.tracks:
            key = self.device.backup_key + "|" + track.metadata.location.replace("\\", "/").casefold()
            item = data["items"][key]
            fields = [device_backup._details(track), "tree", bool(art.artwork_id(track))]
            raw = json.dumps(fields, ensure_ascii=False, sort_keys=True).encode("utf8")
            item["meta"] = hashlib.sha256(raw).hexdigest()
            item.pop("sha256")
        path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(self.backup().skipped, 4)
        self.edit_tone(genre="Rock")
        self.assertEqual(self.backup().updated, 1)
        self.assertEqual(tone.read_bytes(), original)

    def test_cover_change_and_reclassification_are_incremental_updates(self):
        images = []
        for color in ("red", "blue"):
            apply_device_covers(self.device, {self.tone.track_id: picture(color)}, self.backups)
            self.device = Device.open(self.root)
            result = self.backup()
            tone, = self.out.rglob("*.mp3")
            images.append(MP3(tone).tags.getall("APIC")[0].data)
        self.assertEqual(result.updated, 1)
        self.assertNotEqual(*images)
        self.save(reclassify_tracks(self.device.library.snapshot, [self.tone.track_id], "audiobook"))
        self.assertEqual(self.backup().updated, 1)
        self.assertFalse(tone.exists())
        self.assertEqual(len(list((self.out / "有声书").rglob("*.mp3"))), 1)

    def test_unchanged_scan_does_not_rehash_audio(self):
        self.backup()
        with patch.object(device_backup, "fingerprint", wraps=fingerprint) as digest:
            self.assertEqual(self.backup().skipped, 4)
        self.assertFalse(any(call.args[0].suffix.lower() in (".mp3", ".m4a", ".m4b")
                             for call in digest.call_args_list))

    def test_playlist_write_failure_is_reported(self):
        (self.out / "歌单").touch()
        result = self.backup()
        self.assertEqual((result.playlists, result.copied), (0, 4))
        self.assertEqual([name for name, _ in result.failed], ["跑步"])

    def test_interrupted_compaction_replays_only_complete_checkpoints(self):
        save = device_backup._save_manifest
        def interrupt(directory, manifest):
            if manifest["items"]:
                raise OSError("interrupted")
            save(directory, manifest)
        with patch.object(device_backup, "_SAVE_EVERY", 2), \
                patch.object(device_backup, "_save_manifest", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.backup()
        pending, = self.out.glob("*.pending")
        with pending.open("ab") as stream:
            stream.write(b'{"incomplete"')
        self.assertEqual(self.backup().skipped, 4)
        self.assertFalse(pending.exists())
        self.assertEqual(len(list(self.out.rglob("*.mp3"))), 1)

    def test_checkpoints_do_not_rewrite_the_whole_manifest(self):
        with patch.object(device_backup, "_SAVE_EVERY", 1), \
                patch.object(device_backup, "_save_manifest", wraps=device_backup._save_manifest) as save:
            self.assertEqual(self.backup().copied, 4)
            self.assertLessEqual(save.call_count, 2)
        self.assertEqual(self.backup().skipped, 4)

    def test_artwork_from_the_ipod_fills_a_copy_without_a_picture(self):
        location = next(t for t in self.device.library.snapshot.tracks if t.title == "晴天").metadata.location
        on_ipod = MP4(self.root / location)
        del on_ipod["covr"]
        on_ipod.save()
        self.backup()
        copy = MP4(self.out / "音乐" / "周杰伦" / "叶惠美" / "03 晴天.m4a")
        self.assertTrue(bytes(copy["covr"][0]).startswith(b"\x89PNG"))

    def test_cancel_keeps_what_was_copied(self):
        calls = []
        def cancelled():
            calls.append(1)
            return any(p.suffix == ".m4a" for p in self.out.rglob("*") if not p.name.startswith("."))
        with self.assertRaises(Cancelled):
            self.backup(cancelled=cancelled)
        manifest = json.loads((self.out / MANIFEST).read_text(encoding="utf8"))
        self.assertGreaterEqual(len(manifest["items"]), 1)
        rest = self.backup()
        self.assertEqual(rest.copied + rest.skipped, 4)
        self.assertGreaterEqual(rest.skipped, 1)
        self.assertFalse(any(p.name.startswith(".classicdrop-") and p.name != MANIFEST for p in self.out.rglob("*")))

    def test_folder_on_the_ipod_or_changed_library_is_refused(self):
        with self.assertRaisesRegex(ValueError, "电脑上的备份文件夹"):
            backup_device(self.device, self.root / "iPod_Control")
        with self.assertRaisesRegex(ValueError, "不支持"):
            self.backup(layout="nested")
        stale = self.device
        self.save(replace(stale.library.snapshot, device_name="改名"))
        with self.assertRaisesRegex(ValueError, "曲库已改变"):
            backup_device(stale, self.out)

    def test_names_windows_refuses_are_made_safe(self):
        self.assertEqual(device_backup._component('a/b:c*?"<>|', "x"), "a_b_c______")
        self.assertEqual(device_backup._component("  . ", "fallback"), "fallback")
        self.assertEqual(device_backup._component("CON", "x"), "_CON" if device_backup.system.WINDOWS else "CON")


class BackupDialogTests(unittest.TestCase):
    def test_dialog_returns_folder_and_layout_and_is_english(self):
        import re
        import tkinter as tk
        import dialogs
        import i18n
        import theme
        root = tk.Tk()
        self.addCleanup(root.destroy)
        theme.use(theme.CURRENT)
        before = i18n.current()
        self.addCleanup(i18n.use, before)
        i18n.use("en")
        chosen = []
        dialog = dialogs.open_backup_dialog(root, lambda *v: v[0] if len(v) == 1 else v, device_name="iPod",
                                            folder="C:/Backups", layout="flat", layouts=device_backup.LAYOUTS,
                                            on_start=lambda folder, layout: chosen.append((folder, layout)))
        texts, buttons = [], {}
        def walk(widget):
            try:
                text = str(widget.cget("text"))
                texts.append(text)
                if widget.winfo_class() == "TButton":
                    buttons[text] = widget
            except tk.TclError:
                pass
            for child in widget.winfo_children():
                walk(child)
        walk(dialog)
        self.assertFalse([t for t in texts if re.search(r"[㐀-鿿]", t)])
        self.assertIn("One Folder per Type", texts)
        buttons["Start Backup"].invoke()
        self.assertEqual(chosen, [("C:/Backups", "flat")])


if __name__ == "__main__":
    unittest.main()
