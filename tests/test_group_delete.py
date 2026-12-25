"""按分组多选删除的逻辑测试（不依赖真实 Tk 窗口与 iPod）。"""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app
from library import MediaType


def fake_track(track_id: int, title: str, artist: str, album: str) -> SimpleNamespace:
    return SimpleNamespace(
        track_id=track_id, title=title, artist=artist, album=album,
        media_types=(MediaType.AUDIO,),
        metadata=SimpleNamespace(location=str(Path("iPod_Control/Music") / f"{title}.m4a"),
                                 podcast=False, podcast_guid=None, podcast_rss_url=None),
        ipod=None,
    )


class GroupDeleteLogicTests(unittest.TestCase):
    def make_app(self, tracks, browse):
        fake = object.__new__(app.App)
        fake.browse = browse
        fake.group_keys = []
        fake.device = SimpleNamespace(
            library=SimpleNamespace(snapshot=SimpleNamespace(tracks=tracks)))
        return fake

    def bind_groups(self, instance, keys):
        """把 group_keys 和选区 iid 绑定：iid 用字符串索引。"""
        instance.group_keys = list(keys)
        selected = tuple(str(i) for i in range(len(keys)))
        instance.groups = SimpleNamespace(selection=lambda: selected, index=lambda iid: int(iid))

    def test_selected_group_keys_excludes_all_artists_virtual_item(self):
        tracks = [fake_track(1, "A", "林俊杰", "专辑甲"), fake_track(2, "B", "王菲", "专辑乙")]
        instance = self.make_app(tracks, "artist")
        self.bind_groups(instance, [None, "林俊杰", "王菲"])
        self.assertEqual(instance.selected_group_keys(), ["林俊杰", "王菲"])

    def test_album_group_maps_to_all_its_tracks(self):
        t1 = fake_track(1, "A", "林俊杰", "专辑甲")
        t2 = fake_track(2, "B", "林俊杰", "专辑甲")
        t3 = fake_track(3, "C", "王菲", "专辑乙")
        instance = self.make_app([t1, t2, t3], "album")
        self.bind_groups(instance, ["专辑甲", "专辑乙"])
        with patch.object(instance, "selected_group_keys", return_value=["专辑甲"]):
            got = instance.selected_group_tracks()
        self.assertEqual([t.track_id for t in got], [1, 2])

    def test_artist_group_maps_across_albums(self):
        t1 = fake_track(1, "A", "林俊杰", "专辑甲")
        t2 = fake_track(2, "B", "林俊杰", "专辑丙")
        t3 = fake_track(3, "C", "王菲", "专辑乙")
        instance = self.make_app([t1, t2, t3], "artist")
        self.bind_groups(instance, ["林俊杰", "王菲"])
        with patch.object(instance, "selected_group_keys", return_value=["林俊杰"]):
            got = instance.selected_group_tracks()
        self.assertEqual([t.track_id for t in got], [1, 2])

    def test_multi_group_selection_collects_union_without_duplicates(self):
        t1 = fake_track(1, "A", "林俊杰", "专辑甲")
        t2 = fake_track(2, "B", "王菲", "专辑乙")
        t3 = fake_track(3, "C", "陈奕迅", "专辑丙")
        instance = self.make_app([t1, t2, t3], "album")
        self.bind_groups(instance, ["专辑甲", "专辑乙", "专辑丙"])
        with patch.object(instance, "selected_group_keys", return_value=["专辑甲", "专辑乙"]):
            got = instance.selected_group_tracks()
        self.assertEqual([t.track_id for t in got], [1, 2])

    def test_no_selection_returns_empty(self):
        t1 = fake_track(1, "A", "林俊杰", "专辑甲")
        instance = self.make_app([t1], "album")
        instance.groups = SimpleNamespace(selection=lambda: ())
        with patch.object(instance, "selected_group_keys", return_value=[]):
            self.assertEqual(instance.selected_group_tracks(), [])

    def test_group_list_uses_extended_selection(self):
        self.assertIn("selectmode=\"extended\"", Path(app.__file__).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
