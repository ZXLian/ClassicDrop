"""NCM 解密与无损转换的单元测试。

测试样本由本文件按 NCM 容器格式现场构造，不依赖真实网易云下载文件；
密钥、元数据、封面帧与流密钥都在测试侧独立实现，以验证产品代码确实按格式解密。
"""

import base64
import io
import json
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vendor")]

from Crypto.Cipher import AES
from imageio_ffmpeg import get_ffmpeg_exe
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from PIL import Image

import ncm
from audio_convert import source_audio

CORE_KEY = bytes.fromhex("687A4852416D736F356B496E62617857")
META_KEY = bytes.fromhex("2331346C6A6B5F215C5D2630553C2728")
RAW_KEY = b"neteasecloudmusic" + bytes(range(32))
_cover_buffer = io.BytesIO()
Image.new("RGB", (24, 24), "red").save(_cover_buffer, format="JPEG")
COVER = _cover_buffer.getvalue()  # 用真实 JPEG，导入扫描器会校验封面能否解码


def _pkcs7(data):
    pad = 16 - len(data) % 16
    return data + bytes([pad]) * pad


def _independent_box(key):
    """测试侧独立实现的 KSA 变体，与产品代码分开写以便交叉验证。"""
    box = list(range(256))
    last = 0
    for i in range(256):
        swap = box[i]
        c = (swap + last + key[i % len(key)]) & 0xFF
        box[i], box[c] = box[c], swap
        last = c
    return bytes(box)


def _make_ncm(payload, *, title="测试歌曲", artist="测试歌手", album="测试专辑",
              cover=None, padding=0, with_meta=True, with_cover=True,
              artists=None, music_id=0, album_id=0):
    key_block = bytes(b ^ 0x64 for b in AES.new(CORE_KEY, AES.MODE_ECB).encrypt(_pkcs7(RAW_KEY)))
    meta_block = b""
    if with_meta:
        info = {"musicName": title, "artist": artists or [[artist, 7]], "album": album,
                "duration": 1500, "bitrate": 999000, "format": "flac",
                "musicId": music_id, "albumId": album_id}
        text = "music:" + json.dumps(info, ensure_ascii=False)
        encrypted = AES.new(META_KEY, AES.MODE_ECB).encrypt(_pkcs7(text.encode("utf-8")))
        meta_block = bytes(b ^ 0x63 for b in ncm.META_PREFIX + base64.b64encode(encrypted))

    box = _independent_box(RAW_KEY[17:])
    table = bytes(box[(box[j] + box[(box[j] + j) & 0xFF]) & 0xFF] for j in range(256))
    encrypted_audio = bytes(b ^ table[(i + 1) & 0xFF] for i, b in enumerate(payload))

    image = (cover or b"") if with_cover else b""
    stream = io.BytesIO()
    stream.write(ncm.MAGIC + b"\x01\x00")
    stream.write(struct.pack("<I", len(key_block)))
    stream.write(key_block)
    stream.write(struct.pack("<I", len(meta_block)))
    stream.write(meta_block)
    stream.write(b"\x00" * 4)  # CRC32
    stream.write(b"\x01")  # 封面版本
    stream.write(struct.pack("<I", len(image) + padding))
    stream.write(struct.pack("<I", len(image)))
    stream.write(image)
    stream.write(b"\x00" * padding)
    stream.write(encrypted_audio)
    return stream.getvalue()


def _make_flac(path):
    command = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "flac", str(path)]
    subprocess.run(command, check=True, capture_output=True)
    return path.read_bytes()


class NcmFormat(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()

    def write_ncm(self, payload, name="歌曲.ncm", **kwargs):
        path = self.site / name
        path.write_bytes(_make_ncm(payload, **kwargs))
        return path

    def test_real_file_magic_is_uppercase(self):
        # 真实网易云文件头是大写 CTENFDAM；曾误写成小写导致所有真实文件被当成非 NCM。
        path = self.site / "真实文件.ncm"
        path.write_bytes(b"CTENFDAM" + _make_ncm(b"fLaC" + b"\x00" * 32)[8:])
        info = ncm.parse_ncm(path)
        self.assertEqual(info.track.title, "测试歌曲")
        with path.open("rb") as stream:
            self.assertEqual(stream.read(8), b"CTENFDAM")

    def test_parse_reads_metadata_cover_and_audio_offset(self):
        payload = b"fLaC" + b"\x00" * 128
        path = self.write_ncm(payload, cover=COVER, padding=7400)
        info = ncm.parse_ncm(path)
        self.assertEqual((info.track.title, info.track.artist, info.track.album), ("测试歌曲", "测试歌手", "测试专辑"))
        self.assertEqual(info.track.duration_ms, 1500)
        self.assertEqual(info.cover, COVER)
        self.assertEqual(len(info.key_box), 256)
        self.assertEqual(info.audio_offset, path.stat().st_size - len(payload))

    def test_decrypt_is_byte_exact_for_flac_payload(self):
        payload = b"fLaC" + bytes(range(256)) * 3
        path = self.write_ncm(payload)
        output = ncm.decrypt(path, self.site / "restored", tag=False)
        self.assertEqual(output.suffix, ".flac")
        self.assertEqual(output.read_bytes(), payload)

    def test_decrypt_skips_new_format_cover_frame_padding(self):
        # 2025 年后的 NCM 常见 image_len=0、封面帧带约 7 KB 填充；错位会让文件头变成噪声。
        payload = b"ID3\x04\x00\x00" + b"\x00" * 200
        path = self.write_ncm(payload, cover=b"", padding=7421)
        output = ncm.decrypt(path, self.site / "restored", tag=False)
        self.assertEqual(output.suffix, ".mp3")
        self.assertEqual(output.read_bytes(), payload)

    def test_decrypt_without_metadata_still_recovers_audio(self):
        payload = b"fLaC" + b"\x11" * 64
        path = self.write_ncm(payload, with_meta=False, with_cover=False)
        self.assertEqual(ncm.decrypt(path, self.site / "restored", tag=False).read_bytes(), payload)

    def test_decrypt_writes_tags_and_cover(self):
        payload = _make_flac(self.site / "source.flac")
        path = self.write_ncm(payload, cover=COVER)
        output = ncm.decrypt(path, self.site / "restored")
        tags = FLAC(output)
        self.assertEqual(tags["title"], ["测试歌曲"])
        self.assertEqual(tags["artist"], ["测试歌手"])
        self.assertEqual(tags["album"], ["测试专辑"])
        self.assertEqual(len(tags.pictures), 1)
        self.assertEqual(tags.pictures[0].data, COVER)
        self.assertEqual(output.read_bytes()[:4], b"fLaC")

    def test_convert_for_ipod_keeps_mp3_and_converts_flac_to_alac(self):
        flac = _make_flac(self.site / "source.flac")
        mp3_path = self.site / "原样.mp3"
        subprocess.run([get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "sine=frequency=330:duration=1", "-c:a", "libmp3lame",
                        str(mp3_path)], check=True, capture_output=True)
        outputs = self.site / "输出"
        outputs.mkdir()
        for source, payload, expected in ((self.site / "无损.ncm", flac, ".m4a"),
                                          (self.site / "有损.ncm", mp3_path.read_bytes(), ".mp3")):
            source.write_bytes(_make_ncm(payload))
            result = ncm.convert_for_ipod(source, outputs)
            self.assertEqual(result.suffix, expected)
            self.assertEqual(result.parent, outputs)
        alac = source_audio(outputs / "无损.m4a")
        self.assertEqual(alac.info.codec.lower(), "alac")
        self.assertEqual(alac.info.channels, 1)
        self.assertGreater(alac.info.length, 0.9)
        self.assertEqual(MP4(outputs / "无损.m4a")["\u00a9nam"], ["测试歌曲"])
        self.assertGreater(MP3(outputs / "有损.mp3").info.length, 0.9)

    def test_convert_ogg_payload_to_aac(self):
        ogg = self.site / "source.ogg"
        subprocess.run([get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "libvorbis",
                        str(ogg)], check=True, capture_output=True)
        source = self.site / "电台.ncm"
        source.write_bytes(_make_ncm(ogg.read_bytes()))
        output_dir = self.site / "输出"
        output_dir.mkdir()
        result = ncm.convert_for_ipod(source, output_dir)
        self.assertEqual(result.suffix, ".m4a")
        self.assertEqual(source_audio(result).info.codec.lower(), "mp4a.40.2")

    def test_detect_audio_suffix_covers_supported_headers(self):
        cases = {b"ID3\x03": ".mp3", b"\xff\xfb\x90\x00": ".mp3", b"fLaC": ".flac",
                 b"\x00\x00\x00\x18ftypM4A ": ".m4a", b"OggS": ".ogg", b"RIFF\x00\x00\x00\x00WAVE": ".wav"}
        for head, suffix in cases.items():
            with self.subTest(head=head[:4]):
                self.assertEqual(ncm.detect_audio_suffix(head), suffix)
        with self.assertRaises(ncm.NcmError):
            ncm.detect_audio_suffix(b"NOPE")

    def test_rejects_non_ncm_file(self):
        path = self.site / "普通.flac"
        path.write_bytes(b"fLaC" + b"\x00" * 40)
        with self.assertRaisesRegex(ncm.NcmError, "不是网易云音乐"):
            ncm.decrypt(path, self.site / "out")

    def test_prepare_import_expands_ncm_and_keeps_other_files(self):
        source = self.write_ncm(b"fLaC" + b"\x00" * 64, name="新歌.ncm", with_cover=False)
        other = self.site / "普通.mp3"
        other.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 32)
        prepared, errors = ncm.prepare_import([self.site, other], cancelled=lambda: False)
        self.assertEqual(errors, [])
        self.assertEqual(len(prepared), 3)  # 目录本身、普通 MP3、NCM 解密副本
        cached = [p for p in prepared if p.suffix == ".flac"]
        self.assertEqual(len(cached), 1)
        self.assertTrue(cached[0].is_file())
        self.assertEqual(cached[0].read_bytes(), b"fLaC" + b"\x00" * 64)
        self.assertTrue(cached[0].is_relative_to(ncm.cache_dir()))
        again, _ = ncm.prepare_import([source], cancelled=lambda: False)
        self.assertEqual(again, cached)  # 同一文件复用缓存，不重复解密
        cached[0].unlink()

    def test_prepared_ncm_is_read_as_a_normal_import_song(self):
        from music_import import scan_inputs

        payload = _make_flac(self.site / "source.flac")
        source = self.write_ncm(payload, name="无损.ncm", cover=COVER)
        self.addCleanup(lambda: ncm.cleanup_cache(0))
        prepared, errors = ncm.prepare_import([source], cancelled=lambda: False)
        self.assertEqual(errors, [])
        songs, scan_errors = scan_inputs(prepared, {}, lambda _: None, lambda: False)
        self.assertEqual(scan_errors, [])
        self.assertEqual(len(songs), 1)
        self.assertEqual((songs[0].title, songs[0].artist, songs[0].album), ("测试歌曲", "测试歌手", "测试专辑"))
        self.assertEqual(songs[0].mode, "alac")  # 无损音源默认走 ALAC，与手动导入普通 FLAC 一致
        self.assertIsNotNone(songs[0].cover)

    def test_cleanup_cache_only_removes_old_files(self):
        import os
        import time

        folder = ncm.cache_dir()
        folder.mkdir(parents=True, exist_ok=True)
        fresh, stale = folder / "fresh.flac", folder / "stale.flac"
        fresh.write_bytes(b"f")
        stale.write_bytes(b"old-data")
        past = time.time() - 40 * 86400
        os.utime(stale, (past, past))
        count, size = ncm.cleanup_cache(30)
        self.assertGreaterEqual(count, 1)
        self.assertGreaterEqual(size, len(b"old-data"))
        self.assertTrue(fresh.exists())
        fresh.unlink()
        self.assertFalse(stale.exists())


class NcmTagEnrichment(unittest.TestCase):
    """歌手拆分、音轨号补全与写入标签的测试。"""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()

    def test_decode_splits_artists_and_reads_ids(self):
        payload = b"fLaC" + b"\x00" * 32
        path = self.site / "合作.ncm"
        path.write_bytes(_make_ncm(payload, artists=[["Levi", 1], ["Victor Perry", 2]],
                                   music_id=1316562031, album_id=73471163))
        info = ncm.parse_ncm(path)
        self.assertEqual(info.track.artist, "Levi/Victor Perry")
        self.assertEqual(info.track.album_artist, "Levi")
        self.assertEqual(info.track.music_id, 1316562031)
        self.assertEqual(info.track.album_id, 73471163)

    def test_ids_are_parsed_from_string_values(self):
        # 真实 NCM 的 musicId/albumId 是十进制字符串，不是整数。
        text = "music:" + json.dumps({"musicName": "X", "musicId": "12345", "albumId": "678"})
        raw = ncm.META_PREFIX + base64.b64encode(
            AES.new(META_KEY, AES.MODE_ECB).encrypt(_pkcs7(text.encode("utf-8"))))
        track = ncm._decode_track(raw)
        self.assertEqual((track.music_id, track.album_id), (12345, 678))

    def test_enrich_from_numbers_uses_cache(self):
        track = ncm.NcmTrack(title="测试", music_id=12345)
        numbers = {"12345": {"no": 7, "disc": 2}}
        result = ncm.enrich_track(track, numbers=numbers)
        self.assertEqual((result.track_number, result.disc_number), (7, 2))
        # 传了 numbers 就不应再联网
        self.assertEqual(ncm.enrich_track(ncm.NcmTrack(), numbers=numbers).track_number, 0)

    def test_write_tags_includes_album_artist_and_track_number(self):
        flac = self.site / "song.flac"
        flac.write_bytes(_make_flac(flac))
        track = ncm.NcmTrack(title="歌名", artist="Levi/Victor Perry", album="Moonlight",
                             album_artist="Levi", track_number=3, disc_number=1)
        self.assertTrue(ncm.write_tags(flac, track))
        audio = FLAC(flac)
        self.assertEqual(audio["albumartist"], ["Levi"])
        self.assertEqual(audio["tracknumber"], ["3"])
        self.assertEqual(audio["discnumber"], ["1"])

    def test_alac_conversion_keeps_album_artist_and_track_number(self):
        source = self.site / "无损.ncm"
        source.write_bytes(_make_ncm(_make_flac(self.site / "s.flac"), artists=[["主歌手", 1], ["客串", 2]],
                                     music_id=999, cover=COVER))
        numbers = {"999": {"no": 5, "disc": 0}}
        output = self.site / "out"
        result = ncm.convert_for_ipod(source, output, enrich=True, numbers=numbers)
        self.assertEqual(result.suffix, ".m4a")
        audio = MP4(result)
        self.assertEqual(audio.get("aART"), ["主歌手"])
        self.assertEqual(audio.get("©ART"), ["主歌手/客串"])
        self.assertEqual(audio.get("trkn"), [(5, 0)])

    def test_album_artist_falls_back_to_artist(self):
        values = ncm._tag_values(ncm.NcmTrack(artist="独唱歌手", album="专辑"))
        self.assertEqual(values["albumartist"], "独唱歌手")
        self.assertNotIn("tracknumber", values)


class NcmCatalog(unittest.TestCase):
    """音轨号查询模块的缓存与批量逻辑（不联网）。"""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()

    def test_cache_roundtrip_and_number_for(self):
        import ncm_catalog

        cache = {"123": {"no": 2, "disc": 1}}
        path = self.site / "numbers.json"
        original = ncm_catalog.cache_path
        ncm_catalog.cache_path = lambda: path
        self.addCleanup(lambda: setattr(ncm_catalog, "cache_path", original))
        ncm_catalog.save_cache(cache)
        self.assertEqual(ncm_catalog.load_cache(), cache)
        self.assertEqual(ncm_catalog.number_for(123, cache=cache), (2, 1))
        self.assertEqual(ncm_catalog.number_for(0, cache=cache), (0, 0))


if __name__ == "__main__":
    unittest.main()
