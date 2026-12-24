"""One album whose songs name featured artists differently must stay one album on the iPod, in track order."""
import gc
import shutil
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.id3 import TALB, TIT2, TPE1, TPE2, TRCK
from mutagen.mp3 import MP3

from test_classicdrop import FIXTURES, Device, mock_device
from iPodDB.library import Track, TrackMetadata
from library import (album_artist_fills, album_artist_suggestion, album_mates, lead_artist, led_by, one_release,
                     split_albums, with_album_artist)
from transfer import transfer, update_library


def song(track_id, artist, album="Album", album_artist="", number=0):
    meta = TrackMetadata(location=f"iPod_Control/Music/F00/CD{track_id:012X}.mp3")
    return Track(track_id, f"Song {track_id}", artist, album, 1000, track_number=number,
                 album_artist=album_artist, metadata=meta)


class Rules(unittest.TestCase):
    def snapshot(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return mock_device(Path(tmp.name) / "ipod").library.snapshot

    def test_lead_artist_of_the_tags_on_a_real_ipod(self):
        for tag, lead in (("Travis Scott/Migos/PeeWee Longway", "Travis Scott"), ("周兴哲 & 许玮甯", "周兴哲"),
                          ("周兴哲 Feat. 杨凯琳", "周兴哲"), ("姜昕,王钰棋", "姜昕"), ("RADWIMPS, 十明", "RADWIMPS"),
                          ("A x B", "A"), ("Max", "Max"), ("Felix With", "Felix With")):
            self.assertEqual(lead_artist(tag), lead, tag)

    def test_suggestion_keeps_a_name_that_holds_a_separator(self):
        self.assertEqual(album_artist_suggestion([song(1, "AC/DC"), song(2, "AC/DC feat. Someone")]), ("AC/DC", True))
        self.assertEqual(album_artist_suggestion([song(1, "Travis Scott"), song(2, "Travis Scott/Young Thug")]),
                         ("Travis Scott", True))
        self.assertEqual(album_artist_suggestion([song(1, "A/B"), song(2, "A/C")]), ("A", True))
        self.assertEqual(album_artist_suggestion([song(1, "RADWIMPS"), song(2, "RADWIMPS, 十明"), song(3, "陣内一真")]),
                         ("RADWIMPS", False))
        self.assertEqual(album_artist_suggestion([song(1, "")]), ("", False))
        self.assertTrue(led_by("AC/DC feat. X", "AC/DC"))
        self.assertFalse(led_by("ACDC", "AC"))

    def test_split_albums(self):
        tracks = [song(1, "A", "One"), song(2, "A/B", "One"), song(3, "C", "Two"), song(4, "C", "Two"),
                  song(5, "D", "Three", album_artist="D"), song(6, "D & E", "Three", album_artist="D")]
        self.assertEqual(set(split_albums(tracks)), {"One"})

    def test_only_compatible_partially_tagged_albums_are_merge_candidates(self):
        named = song(1, "A", album_artist="A")
        plain = song(2, "A/B")
        self.assertEqual(split_albums([named, plain]), {"Album": (named, plain)})
        self.assertEqual(split_albums([named, song(3, "A")]), {})
        self.assertEqual(split_albums([named, plain, song(3, "B", album_artist="B")]), {})
        self.assertEqual(album_artist_fills([named, plain]), {2: "A"})

    def test_fills_only_what_is_certain(self):
        new = [song(-1, "A"), song(-2, "A/B"), song(-3, "X", "Other"), song(-4, "Y", "Other")]
        self.assertEqual(album_artist_fills(new), {-1: "A", -2: "A"})
        # A song tagged with its album artist is left alone; so is an album the batch can't settle on its own.
        self.assertEqual(album_artist_fills([song(-1, "A", album_artist="Z"), song(-2, "A/B")]), {})
        self.assertEqual(album_artist_fills([song(-1, "A")]), {})
        # Joining an album already on the iPod.
        on_ipod = [song(1, "A", album_artist="A"), song(2, "A/B", album_artist="A")]
        self.assertEqual(album_artist_fills([song(-1, "A feat. C")], on_ipod), {-1: "A"})
        self.assertEqual(album_artist_fills([song(-1, "Q")], on_ipod), {})
        self.assertEqual(album_artist_fills([song(-1, "A/B")], [song(1, "A")]), {-1: "A"})

    def test_a_same_named_album_by_someone_else_or_another_release_is_left_alone(self):
        queen = [song(1, "Queen", "Greatest Hits", number=1), song(2, "Queen feat. David Bowie", "Greatest Hits", number=2)]
        abba = [song(3, "ABBA", "Greatest Hits", album_artist="ABBA", number=1), song(4, "ABBA", "Greatest Hits", number=2)]
        self.assertEqual([t.track_id for t in album_mates(queen + abba, queen[:1])], [1, 2])
        self.assertEqual([t.track_id for t in album_mates(queen + abba, abba[1:])], [3, 4])
        # AC/DC's album artist and an "AC/DC feat." song are one album; the selection counts without an album name.
        acdc = [song(5, "AC/DC", "Live", album_artist="AC/DC"), song(6, "AC/DC feat. X", "Live"), song(7, "X", "")]
        self.assertEqual([t.track_id for t in album_mates(acdc, [acdc[1], acdc[2]])], [5, 6, 7])

        # One "Greatest Hits" by an artist and another by their band: the track numbers repeat.
        solo = [song(11, "Bob Marley", "Greatest Hits", number=1), song(12, "Bob Marley", "Greatest Hits", number=2)]
        band = [song(-1, "Bob Marley & The Wailers", "Greatest Hits", number=1),
                song(-2, "Bob Marley & The Wailers", "Greatest Hits", number=2)]
        self.assertFalse(one_release(solo + band))
        self.assertEqual(album_artist_fills(band, solo, include_existing=True), {})
        self.assertEqual(split_albums(solo + band), {})
        # Filling the new release's own lead would still list it with the old one, so it is left too...
        deluxe = [song(-1, "Bob Marley", "Greatest Hits", number=1), song(-2, "Bob Marley feat. X", "Greatest Hits", number=2)]
        self.assertEqual(album_artist_fills(deluxe, solo, include_existing=True), {})
        # ...but a new release with a lead of its own is kept together, without touching the songs on the iPod.
        featured = [band[0], song(-2, "Bob Marley & The Wailers feat. X", "Greatest Hits", number=2)]
        self.assertEqual(album_artist_fills(featured, solo, include_existing=True),
                         {-1: "Bob Marley & The Wailers", -2: "Bob Marley & The Wailers"})
        # A song joining its own album is still filled, with the existing songs.
        joining = [song(-3, "Bob Marley feat. X", "Greatest Hits", number=3)]
        self.assertEqual(album_artist_fills(joining, solo, include_existing=True),
                         {-3: "Bob Marley", 11: "Bob Marley", 12: "Bob Marley"})

    def test_with_album_artist_checks_the_name(self):
        snap = replace(self.snapshot(), tracks=(song(1, "A"),))
        self.assertEqual(with_album_artist(snap, [1], " A ").tracks[0].album_artist, "A")
        with self.assertRaises(ValueError):
            with_album_artist(snap, [1], "A\nB")
        with self.assertRaises(ValueError):
            with_album_artist(snap, [2], "A")


class OnTheIpod(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.root = self.site / "ipod"
        self.backups = self.site / "backups"
        self.device = mock_device(self.root)

    def tagged(self, number, artist, album="DAYS BEFORE RODEO", album_artist=None):
        path = self.site / f"{number:02d} {artist.replace('/', '_')}.mp3"
        shutil.copyfile(FIXTURES / "tone.mp3", path)
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.add(TPE1(encoding=3, text=[artist]))
        audio.tags.add(TALB(encoding=3, text=[album]))
        audio.tags.add(TRCK(encoding=3, text=[str(number)]))
        audio.tags.add(TIT2(encoding=3, text=[f"Track {number}"]))
        if album_artist:
            audio.tags.add(TPE2(encoding=3, text=[album_artist]))
        audio.save()
        return path

    def album(self):
        self.device = Device.open(self.root)
        return sorted((t.track_number, t.album_artist, t.ipod.album_id) for t in self.device.library.snapshot.tracks)

    def test_a_sent_album_stays_one_album(self):
        files = [self.tagged(1, "Travis Scott"), self.tagged(2, "Travis Scott/Rich Homie Quan/Young Thug"),
                 self.tagged(3, "Travis Scott"), self.tagged(5, "Travis Scott/The 1975/Big Sean")]
        transfer(self.device, files, self.backups)
        rows = self.album()
        self.assertEqual({aa for _, aa, _ in rows}, {"Travis Scott"})
        self.assertEqual(len({album_id for _, _, album_id in rows}), 1)
        # A song sent later joins it.
        transfer(self.device, [self.tagged(6, "Travis Scott/Young Thug")], self.backups)
        rows = self.album()
        self.assertEqual(len({album_id for _, _, album_id in rows}), 1)
        self.assertEqual({aa for _, aa, _ in rows}, {"Travis Scott"})

    def test_featured_song_sent_first_is_joined_when_the_lead_arrives(self):
        transfer(self.device, [self.tagged(1, "A/B")], self.backups)
        self.assertEqual(self.album()[0][1], "")
        transfer(self.device, [self.tagged(2, "A")], self.backups)
        rows = self.album()
        self.assertEqual({aa for _, aa, _ in rows}, {"A"})
        self.assertEqual(len({album_id for _, _, album_id in rows}), 1)

    def test_an_album_already_split_on_the_ipod_is_joined(self):
        files = [self.tagged(1, "A"), self.tagged(2, "A/B"), self.tagged(3, "A"), self.tagged(4, "A/C")]
        # As an older version sent it: no album artist, so the iPod lists three albums.
        with patch("library.album_artist_fills", return_value={}):
            transfer(self.device, files, self.backups)
        self.assertEqual(len({album_id for _, _, album_id in self.album()}), 3)
        snap = self.device.library.snapshot
        (album, tracks), = split_albums(snap.tracks).items()
        self.assertEqual(album_artist_suggestion(tracks), ("A", True))
        update_library(self.device, with_album_artist(snap, [t.track_id for t in tracks], "A"), self.backups)
        rows = self.album()
        self.assertEqual(len({album_id for _, _, album_id in rows}), 1)
        self.assertEqual(split_albums(self.device.library.snapshot.tracks), {})

    def test_set_album_artist_leaves_a_same_named_album_by_someone_else(self):
        import app
        files = [self.tagged(1, "Queen", "Greatest Hits"), self.tagged(2, "Queen/David Bowie", "Greatest Hits"),
                 self.tagged(1, "ABBA", "Greatest Hits", album_artist="ABBA"), self.tagged(2, "ABBA", "Greatest Hits")]
        with patch("library.album_artist_fills", return_value={}):
            transfer(self.device, files, self.backups)
        device = Device.open(self.root)
        window = app.TkinterDnD.Tk()

        def cleanup():
            for timer in window.tk.call("after", "info"):
                window.tk.call("after", "cancel", timer)
            if window.winfo_exists():
                window.destroy()
            gc.collect()
        self.addCleanup(cleanup)
        ui = app.App(window, check_updates=False)
        window.geometry("960x620+28000+28000")
        ui.device = device
        queen = next(t for t in device.library.snapshot.tracks if t.artist == "Queen")
        with patch.object(app, "BACKUPS", self.backups), patch.object(ui, "selected", return_value=[queen]), \
                patch.object(app.simpledialog, "askstring", return_value="Queen") as asked, \
                patch.object(app.messagebox, "showerror") as error:
            ui._set_album_artist()
            end = time.monotonic() + 20
            while (ui.busy or ui.device is device) and time.monotonic() < end:
                window.update()
                time.sleep(0.01)
            error.assert_not_called()
        self.assertIn("共 2 首", asked.call_args.args[1])
        # The two Queen songs are joined; ABBA's songs keep what they had (one tagged, one not).
        self.assertEqual(sorted((t.artist, t.album_artist) for t in Device.open(self.root).library.snapshot.tracks),
                         [("ABBA", ""), ("ABBA", "ABBA"), ("Queen", "Queen"), ("Queen/David Bowie", "Queen")])


if __name__ == "__main__":
    unittest.main()
