"""网易云音乐 .ncm 文件的离线解密，以及面向 iPod 的无损转换。

NCM 文件把音频流用文件自带的密钥加密，密钥与元数据都内嵌在文件里，解密不需要账号或网络。
本模块只读取本地文件并把结果写到用户指定的电脑目录，不接触已连接的 iPod。

公开入口：
    parse_ncm(path)              解析文件结构（密钥块、元数据、封面、音频偏移）
    decrypt(path, target)        还原内嵌的原始音频（FLAC / MP3 / M4A / WAV / OGG）
    convert_for_ipod(path, dir)  智能无损转换为 iPod 可直接导入的格式
    prepare_import(paths)        把导入流程中的 .ncm 预处理为解密缓存
    cleanup_cache()              清理解密缓存
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from Crypto.Cipher import AES
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, TALB, TIT2, TPE1, TPE2, TPOS, TRCK
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE

import diagnostics
import system
from progress import check, share

MAGIC = b"CTENFDAM"
CORE_KEY = bytes.fromhex("687A4852416D736F356B496E62617857")
META_KEY = bytes.fromhex("2331346C6A6B5F215C5D2630553C2728")
META_PREFIX = b"163 key(Don't modify):"
CHUNK = 0x8000
MAX_HEADER_FIELD = 64 * 1024 * 1024
CACHE_DIR_NAME = "NcmCache"

# 解密后常见的内嵌格式；iPod 原厂固件可直接播放 MP3 与 AAC/M4A，无损需要 ALAC。
IPOD_NATIVE = (".mp3", ".m4a")
IPOD_LOSSLESS = (".flac", ".wav")


class NcmError(ValueError):
    """NCM 文件损坏、格式变化或无法解密。"""


@dataclass(frozen=True)
class NcmTrack:
    """从 NCM 元数据里读出的歌曲信息。"""

    title: str = ""
    artist: str = ""
    album: str = ""
    duration_ms: int = 0
    bitrate: int = 0
    format: str = ""
    album_artist: str = ""
    track_number: int = 0
    disc_number: int = 0
    music_id: int = 0
    album_id: int = 0


@dataclass(frozen=True)
class NcmSource:
    """一次解析的结果，包含音频流起点和还原出的 256 字节 S 盒。"""

    path: Path
    track: NcmTrack
    cover: bytes | None
    audio_offset: int
    key_box: bytes


def _read_u32(stream) -> int:
    raw = stream.read(4)
    if len(raw) != 4:
        raise NcmError("NCM 文件在长度字段处意外结束。")
    return int.from_bytes(raw, "little")


def _aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    """AES-128-ECB 解密并去掉 PKCS#7；填充异常时保留原文，兼容 ncmdump 的宽松做法。"""
    if len(data) % 16:
        raise NcmError("NCM 密钥或元数据块长度不是 AES 分组的整数倍。")
    plain = AES.new(key, AES.MODE_ECB).decrypt(data)
    if not plain:
        return plain
    pad = plain[-1]
    if 1 <= pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
        return plain[:-pad]
    return plain


def _build_key_box(key: bytes) -> bytes:
    """按 ncmdump 的 KSA 变体生成 256 字节 S 盒。"""
    if not key:
        raise NcmError("NCM 密钥为空。")
    box = list(range(256))
    last = 0
    for i in range(256):
        swap = box[i]
        c = (swap + last + key[i % len(key)]) & 0xFF
        box[i] = box[c]
        box[c] = swap
        last = c
    return bytes(box)


def _key_table(box: bytes) -> bytes:
    """流密钥每 256 字节循环一次，第 offset 字节用表项 (offset + 1) & 0xff。"""
    return bytes(box[(box[j] + box[(box[j] + j) & 0xFF]) & 0xFF] for j in range(256))


def _decode_track(raw: bytes) -> NcmTrack:
    """元数据链：XOR 0x63 → 去 163 前缀 → Base64 → AES → 去 music:/dj: → JSON。"""
    if raw.startswith(META_PREFIX):
        raw = raw[len(META_PREFIX):]
    elif len(raw) > 22:
        raw = raw[22:]
    decoded = base64.b64decode(raw, validate=False)
    text = _aes_ecb_decrypt(META_KEY, decoded).decode("utf-8", "replace")
    if text.startswith("music:"):
        text = text[6:]
    elif text.startswith("dj:"):
        text = text[3:]
    data = json.loads(text.strip("\ufeff \t\r\n"))
    if not isinstance(data, dict):
        raise NcmError("NCM 元数据结构无效。")
    # 电台/播单类 NCM 把歌曲信息放在 mainMusic 下。
    main = data.get("mainMusic")
    if isinstance(main, dict):
        data = main
    artists = data.get("artist")
    names: list[str] = []
    if isinstance(artists, list):
        names = [str(item[0]).strip() for item in artists
                 if isinstance(item, (list, tuple)) and item and str(item[0]).strip()]
    artist = "/".join(names)
    # 网易云把合辑/多人合作的歌手合并成一个字符串，iPod 按专辑浏览时会拆不开。
    # 取第一位作专辑歌手（album artist），完整串保留在 artist，兼顾按歌手浏览。
    album_artist = names[0] if names else ""

    def number(key: str) -> int:
        value = data.get(key)
        if isinstance(value, bool):
            return 0
        if isinstance(value, (int, float)):
            return int(value)
        # 网易云把 musicId/albumId 存成十进制字符串。
        if isinstance(value, str) and value.strip().isdecimal():
            return int(value.strip())
        return 0
    return NcmTrack(title=str(data.get("musicName") or "").strip(),
                    artist=artist, album=str(data.get("album") or "").strip(),
                    duration_ms=number("duration"), bitrate=number("bitrate"),
                    format=str(data.get("format") or "").strip(),
                    album_artist=album_artist, music_id=number("musicId"), album_id=number("albumId"))


def parse_ncm(path: Path | str) -> NcmSource:
    """解析 NCM 容器，返回音频流偏移和解密所需的 S 盒。"""
    path = Path(path)
    with path.open("rb") as stream:
        if stream.read(len(MAGIC)).upper() != MAGIC:
            raise NcmError("不是网易云音乐 .ncm 文件。")
        stream.seek(2, os.SEEK_CUR)
        key_len = _read_u32(stream)
        if not 0 < key_len <= MAX_HEADER_FIELD:
            raise NcmError("NCM 密钥块长度无效。")
        raw_key = stream.read(key_len)
        if len(raw_key) != key_len:
            raise NcmError("NCM 文件不完整（密钥块被截断）。")
        key_plain = _aes_ecb_decrypt(CORE_KEY, bytes(b ^ 0x64 for b in raw_key))
        if len(key_plain) <= 17:
            raise NcmError("NCM 密钥块内容无效。")
        box = _build_key_box(key_plain[17:])

        meta_len = _read_u32(stream)
        track = NcmTrack()
        if meta_len:
            if meta_len > MAX_HEADER_FIELD:
                raise NcmError("NCM 元数据块长度无效。")
            raw_meta = stream.read(meta_len)
            if len(raw_meta) != meta_len:
                raise NcmError("NCM 文件不完整（元数据被截断）。")
            try:
                track = _decode_track(bytes(b ^ 0x63 for b in raw_meta))
            except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
                # 元数据缺失不影响音频本体，只在日志里留痕。
                diagnostics.log.warning("NCM 元数据无法解析，按文件名识别：%s（%s）", path.name, exc)

        stream.seek(4, os.SEEK_CUR)  # CRC32，不参与解密
        stream.seek(1, os.SEEK_CUR)  # 封面版本
        frame_len = _read_u32(stream)
        image_len = _read_u32(stream)
        if image_len > frame_len:
            raise NcmError("NCM 封面长度超过封面帧长度。")
        cover = None
        if image_len:
            cover = stream.read(image_len)
            if len(cover) != image_len:
                raise NcmError("NCM 文件不完整（封面被截断）。")
        # 新版 NCM 的封面帧带填充；跳过 frame_len - image_len 才是音频起点。
        stream.seek(frame_len - image_len, os.SEEK_CUR)
        offset = stream.tell()
    return NcmSource(path, track, cover, offset, box)


def detect_audio_suffix(head: bytes) -> str:
    """按解密后的文件头判断内嵌格式，不信任元数据里的 format 字段。"""
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return ".mp3"
    if head[:4] == b"fLaC":
        return ".flac"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return ".m4a"
    if head[:4] == b"OggS":
        return ".ogg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return ".wav"
    raise NcmError("解密后的音频格式无法识别，文件可能损坏或使用了新加密方式。")


def _target_path(source: Path, target: Path, suffix: str, overwrite: bool) -> Path:
    dest = target / f"{source.stem}{suffix}" if target.is_dir() else target.with_suffix(suffix)
    if dest.exists() and not overwrite:
        raise NcmError(f"目标文件已存在：{dest.name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def _cover_mime(cover: bytes) -> str:
    return "image/png" if cover.startswith(b"\x89PNG") else "image/jpeg"


def _tag_values(track: NcmTrack) -> dict[str, str]:
    """按 iPod 能识别的字段名整理标签，空值不写（保留源文件已有信息）。"""
    values = {"title": track.title, "artist": track.artist, "album": track.album,
              "albumartist": track.album_artist or track.artist}
    if track.track_number:
        values["tracknumber"] = str(track.track_number)
    if track.disc_number:
        values["discnumber"] = str(track.disc_number)
    return {key: str(value) for key, value in values.items() if value}


def write_tags(path: Path, track: NcmTrack, cover: bytes | None = None) -> bool:
    """把 NCM 元数据与封面写进解密后的音频；失败只记日志，不影响音频本体。"""
    suffix = path.suffix.lower()
    values = _tag_values(track)
    try:
        if suffix == ".flac":
            audio = FLAC(path)
            for key, value in values.items():
                audio[key] = [value]
            if cover:
                picture = Picture()
                picture.type = 3
                picture.mime = _cover_mime(cover)
                picture.data = cover
                audio.clear_pictures()
                audio.add_picture(picture)
            audio.save()
        elif suffix == ".mp3":
            audio = MP3(path)
            if audio.tags is None:
                audio.add_tags()
            frames = {"title": TIT2, "artist": TPE1, "album": TALB,
                      "albumartist": TPE2, "tracknumber": TRCK, "discnumber": TPOS}
            for key, value in values.items():
                audio.tags.setall(frames[key].__name__, [frames[key](encoding=3, text=value)])
            if cover:
                audio.tags.setall("APIC", [APIC(encoding=3, mime=_cover_mime(cover), type=3, desc="", data=cover)])
            audio.tags.save(path)
        elif suffix == ".m4a":
            audio = MP4(path)
            atoms = {"title": "\u00a9nam", "artist": "\u00a9ART", "album": "\u00a9alb",
                     "albumartist": "aART", "tracknumber": "trkn", "discnumber": "disk"}
            for key, value in values.items():
                if key in ("tracknumber", "discnumber"):
                    audio[atoms[key]] = [(int(value), 0)]
                else:
                    audio[atoms[key]] = [value]
            if cover:
                kind = MP4Cover.FORMAT_PNG if cover.startswith(b"\x89PNG") else MP4Cover.FORMAT_JPEG
                audio["covr"] = [MP4Cover(cover, imageformat=kind)]
            audio.save()
        elif suffix == ".wav":
            audio = WAVE(path)
            if audio.tags is None:
                audio.add_tags()
            for key, value in values.items():
                audio.tags[key] = [value]
            audio.save()
        else:
            return False
    except Exception as exc:  # noqa: BLE001 — 标签失败不应丢掉已经解密成功的音频
        diagnostics.log.warning("写入 NCM 歌曲信息失败：%s（%s）", path.name, exc)
        return False
    return True


def enrich_track(track: NcmTrack, *, numbers: dict[str, dict[str, int]] | None = None) -> NcmTrack:
    """用网易云单曲元数据补全音轨号/碟号；没有 musicId 或查不到就原样返回。"""
    if not track.music_id:
        return track
    import ncm_catalog

    entry = (numbers or {}).get(str(track.music_id))
    if entry is None:
        entry = ncm_catalog.number_for(track.music_id)
        no, disc = entry
    else:
        no, disc = entry.get("no", 0), entry.get("disc", 0)
    if not no and not disc:
        return track
    return replace(track, track_number=no or track.track_number, disc_number=disc or track.disc_number)


def _numbers_cache(tracks) -> dict[str, dict[str, int]]:
    """预先批量查一批 NCM 的音轨号，避免逐首请求。"""
    import ncm_catalog

    ids = [track.music_id for track in tracks if track.music_id]
    return ncm_catalog.fetch_numbers(ids) if ids else {}


def decrypt(source: Path | str, target: Path | str, *, overwrite: bool = False, tag: bool = True,
            report=None, cancelled=None, numbers: dict[str, dict[str, int]] | None = None,
            enrich: bool = False) -> Path:
    """把 .ncm 还原为内嵌的原始音频文件，返回实际写出的路径。"""
    source = Path(source).resolve(strict=True)
    target = Path(target)
    info = parse_ncm(source)
    track = enrich_track(info.track, numbers=numbers) if enrich else info.track
    table = _key_table(info.key_box)
    with source.open("rb") as stream:
        stream.seek(info.audio_offset)
        head = stream.read(64)
        if not head:
            raise NcmError("NCM 文件没有音频数据。")
        plain_head = bytes(b ^ table[(i + 1) & 0xFF] for i, b in enumerate(head))
        suffix = detect_audio_suffix(plain_head)
        dest = _target_path(source, target, suffix, overwrite)
        total = source.stat().st_size - info.audio_offset
        done = len(head)
        with dest.open("wb") as output:
            output.write(plain_head)
            offset = len(head)
            while True:
                check(cancelled)
                chunk = stream.read(CHUNK)
                if not chunk:
                    break
                output.write(bytes(b ^ table[(offset + i + 1) & 0xFF] for i, b in enumerate(chunk)))
                offset += len(chunk)
                done += len(chunk)
                if report is not None and (offset // CHUNK) % 8 == 0:
                    report(share(f"正在解密 {source.name}", min(done, total), total))
    # 再读一次头部校验：错误密钥/错位会产生噪声，不能静默写出一个坏文件。
    with dest.open("rb") as stream:
        if detect_audio_suffix(stream.read(64)) != suffix:
            dest.unlink(missing_ok=True)
            raise NcmError("解密结果与文件头不一致，请重新下载该 NCM 文件。")
    if tag:
        write_tags(dest, track, info.cover)
    diagnostics.log.info("NCM 解密完成：%s → %s", source.name, dest.name)
    return dest


def convert_for_ipod(source: Path | str, output_dir: Path | str, *, overwrite: bool = False,
                     allow_alac: bool = True, report=None, cancelled=None,
                     enrich: bool = False, numbers: dict[str, dict[str, int]] | None = None) -> Path:
    """智能无损优先：FLAC/WAV 转 ALAC，MP3/M4A 原样保留，OGG 转 AAC。

    源音频若超过 24 位 / 48 kHz，沿用项目现有的 ALAC 兼容转换策略，由调用方在报告中说明。
    enrich=True 时会联网补全音轨号（只查元数据、不下载音频），失败自动降级为无音轨号。
    """
    from audio_convert import _convert, _ffmpeg

    source = Path(source).resolve(strict=True)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    plain = decrypt(source, output_dir, overwrite=overwrite, report=report, cancelled=cancelled,
                    enrich=enrich, numbers=numbers)
    suffix = plain.suffix.lower()
    if suffix in IPOD_NATIVE:
        return plain
    dest = output_dir / f"{plain.stem}.m4a"
    if dest.exists() and not overwrite:
        raise NcmError(f"目标文件已存在：{dest.name}")
    if suffix == ".ogg":
        # OGG 本身有损且不在项目 READERS 中：先解成 PCM WAV，再走现有 AAC 编码链。
        wav = output_dir / f".{plain.stem}.pcm.wav"
        _ffmpeg(["-n", "-i", str(plain), "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", str(wav)])
        try:
            _convert(wav, "aac", dest, allow_alac=allow_alac)
        finally:
            wav.unlink(missing_ok=True)
            plain.unlink(missing_ok=True)
        diagnostics.log.info("NCM 转换完成：%s → %s（aac，OGG 源）", source.name, dest.name)
        return dest
    if suffix in IPOD_LOSSLESS:
        mode = "aac" if not allow_alac else "alac"
        try:
            _convert(plain, mode, dest, allow_alac=allow_alac)
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        plain.unlink(missing_ok=True)
        diagnostics.log.info("NCM 转换完成：%s → %s（%s）", source.name, dest.name, mode)
        return dest
    raise NcmError(f"暂不支持转换的内嵌音频格式：{suffix}")


def cache_dir() -> Path:
    return Path(system.DATA) / CACHE_DIR_NAME


def _safe_stem(name: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return (clean or "ncm")[:80]


def _cache_key(path: Path) -> str:
    stat = path.stat()
    raw = f"{path.resolve()}\0{stat.st_size}\0{stat.st_mtime_ns}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def decrypt_cached(path: Path | str, report=None, cancelled=None,
                   numbers: dict[str, dict[str, int]] | None = None, enrich: bool = False) -> Path:
    """解密到持久缓存；同一源文件不重复解密，供导入预览和传输阶段共用。"""
    path = Path(path).resolve(strict=True)
    folder = cache_dir()
    folder.mkdir(parents=True, exist_ok=True)
    key = _cache_key(path)
    for candidate in folder.glob(f"{key}_*"):
        if candidate.is_file() and candidate.stat().st_size:
            return candidate
    staging = folder / f".{key}.tmp"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        plain = decrypt(path, staging, overwrite=True, report=report, cancelled=cancelled,
                        numbers=numbers, enrich=enrich)
        final = folder / f"{key}_{_safe_stem(path.stem)}{plain.suffix}"
        if final.exists():
            final.unlink()
        plain.replace(final)
        return final
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def prepare_import(paths, report=None, cancelled=None, *, enrich: bool = True):
    """展开导入输入中的 .ncm（包括文件夹内的），返回可直接交给 scan_inputs 的路径与错误。

    enrich=True 时批量补全音轨号（只查公开元数据、不下载音频），失败自动降级。
    """
    prepared: list[Path] = []
    errors: list[str] = []
    seen: set[Path] = set()
    numbers: dict[str, dict[str, int]] = {}

    def expand_file(path: Path):
        check(cancelled)
        if path in seen:
            return
        seen.add(path)
        try:
            prepared.append(decrypt_cached(path, report=report, cancelled=cancelled,
                                           numbers=numbers, enrich=enrich))
        except Exception as exc:  # noqa: BLE001 — 单个文件失败不阻断整批导入
            errors.append(f"{path}　{diagnostics.friendly_error(exc)}")

    def expand(path: Path):
        if path.is_dir():
            prepared.append(path)
            def walk_error(exc):
                errors.append(diagnostics.friendly_error(exc))
            for directory, subdirs, files in path.walk(on_error=walk_error):
                check(cancelled)
                subdirs[:] = sorted((d for d in subdirs if d.casefold() != "ipod_control"
                                     and d not in system.JUNK_DIRS
                                     and not (directory / d).is_junction()), key=str.casefold)
                for name in sorted(files, key=str.casefold):
                    if Path(name).suffix.lower() == ".ncm":
                        expand_file(directory / name)
        elif path.suffix.lower() == ".ncm":
            expand_file(path)
        else:
            prepared.append(path)

    collected: list[Path] = []

    def expand_for_numbers(path: Path):
        if path.is_dir():
            def walk_error(exc):
                errors.append(diagnostics.friendly_error(exc))
            for directory, subdirs, files in path.walk(on_error=walk_error):
                check(cancelled)
                subdirs[:] = sorted((d for d in subdirs if d.casefold() != "ipod_control"
                                     and d not in system.JUNK_DIRS
                                     and not (directory / d).is_junction()), key=str.casefold)
                for name in sorted(files, key=str.casefold):
                    if Path(name).suffix.lower() == ".ncm":
                        collected.append(directory / name)
        elif path.suffix.lower() == ".ncm":
            collected.append(path)

    if enrich:
        for item in paths:
            check(cancelled)
            expand_for_numbers(Path(item))
        if collected:
            ids = []
            for path in collected:
                try:
                    ids.append(parse_ncm(path).track.music_id)
                except Exception:  # noqa: BLE001 — 解析失败的文件会在展开阶段报错
                    pass
            numbers = _numbers_cache([NcmTrack(music_id=value) for value in ids if value])

    for item in paths:
        check(cancelled)
        expand(Path(item))
    return prepared, errors


def cleanup_cache(max_age_days: int = 30) -> tuple[int, int]:
    """清理久未使用的解密缓存，返回（删除文件数，释放字节数）。"""
    import time

    folder = cache_dir()
    if not folder.is_dir():
        return 0, 0
    cutoff = time.time() - max(0, max_age_days) * 86400
    count = size = 0
    for path in folder.iterdir():
        if not path.is_file():
            continue
        try:
            if path.stat().st_atime > cutoff:
                continue
            size += path.stat().st_size
            path.unlink()
            count += 1
        except OSError as exc:
            diagnostics.log.warning("清理 NCM 缓存失败：%s（%s）", path.name, exc)
    return count, size
