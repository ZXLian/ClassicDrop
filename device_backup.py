"""Back up the music, videos, podcasts and audiobooks on an iPod to a folder on the computer, with its playlists.

Each file is copied as it is on the iPod and checked against it. The copy then gets the title, artist, album and
other fields the iPod shows, which may have been changed in the library only, and the iPod's artwork when the
file carries none of its own. The iPod is only read.

A backup is incremental. A manifest in the folder records which iPod file each copy came from, so a later backup
of the same iPod copies only what is new or changed. A copy is replaced only while it is exactly as this program
left it; nothing else in the folder is changed or removed, including copies of songs since deleted from the iPod.
"""

import hashlib
import io
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE

import diagnostics
import space
import system
from library import (DB, MAX_DB, MUSIC, PlaylistKind, fingerprint, inside, is_audiobook, is_managed_media,
                     is_podcast, is_video)
from native_covers import ART_DB, _readable_formats, load_cover
from progress import Cancelled, check, copied, counted
from i18n import tr, trc

LAYOUTS = {
    "tree": "按类别、艺术家和专辑分文件夹",
    "flat": "按类别平铺",
}
DEFAULT_LAYOUT = "tree"
CATEGORY_FOLDERS = {"music": "音乐", "video": "视频", "podcast": "播客", "audiobook": "有声书"}
PLAYLIST_FOLDER = "歌单"
MANIFEST = ".classicdrop-backup.json"
MANIFEST_VERSION = 1
_MP4_SUFFIXES = {".m4a", ".m4b", ".m4v", ".mp4"}
_ID3_SUFFIXES = {".mp3", ".wav"}
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SAVE_EVERY = 25  # files between manifest saves, so a cancelled or failed backup still knows what it copied
_FREE_RESERVE = 64 * 1024 * 1024


@dataclass
class BackupResult:
    folder: Path
    copied: int = 0  # new copies
    updated: int = 0  # copies replaced because the iPod file or its details changed
    skipped: int = 0  # already backed up and unchanged
    playlists: int = 0
    untagged: int = 0  # copied, but the library's details could not be written into the copy
    failed: list = field(default_factory=list)  # (title, reason)


def category(track):
    if is_podcast(track):
        return "podcast"  # video podcasts too: they belong with their show
    if is_audiobook(track):
        return "audiobook"
    if is_video(track):
        return "video"
    return "music"


def _component(text, fallback):
    """One file or folder name: characters Windows refuses replaced, trimmed, never a reserved device name."""
    name = _UNSAFE.sub("_", (text or "").strip())[:100].strip(" .")
    name = name or fallback
    if Path(name).is_reserved():
        name = "_" + name
    return name


def _numbered(track, title):
    number = track.track_number
    if not number:
        return title
    disc = track.metadata.disc_number
    if disc and track.metadata.total_discs > 1:
        return f"{disc}-{number:02d} {title}"
    return f"{number:02d} {title}"


def relative_parts(track, layout):
    """Where the copy of track goes inside the backup folder, as folder and file names."""
    suffix = Path(track.metadata.location).suffix.lower()
    kind = category(track)
    folder = trc("folder", CATEGORY_FOLDERS[kind])
    title = track.title or Path(track.metadata.location).stem
    if layout == "flat":
        return [folder, _component(" - ".join(s for s in (track.artist, title) if s), "track") + suffix]
    if kind == "music":
        artist = _component(track.album_artist or track.artist, tr("未知艺术家"))
        return [folder, artist, _component(track.album, tr("未知专辑")), _component(_numbered(track, title), "track") + suffix]
    if kind == "audiobook":
        book = " - ".join(s for s in (track.artist, track.album) if s)
        return [folder, _component(book, tr("未知有声书")), _component(_numbered(track, title), "track") + suffix]
    if kind == "podcast":
        show = track.album or track.show or track.artist
        released = track.metadata.release_date
        name = f"{time.strftime('%Y-%m-%d', time.localtime(released))} {title}" if released > 0 else title
        return [folder, _component(show, tr("未知节目")), _component(name, "episode") + suffix]
    if track.show:
        season, episode = track.season_number, track.episode_number
        name = f"S{season:02d}E{episode:02d} {title}" if season and episode else title
        return [folder, _component(track.show, tr("未知节目")), _component(name, "video") + suffix]
    return [folder, _component(title, "video") + suffix]


def _details(track):
    """The fields written into the copy; their change makes the next backup update the copy."""
    m = track.metadata
    return {"title": track.title, "artist": track.artist, "album": track.album, "album_artist": track.album_artist,
            "genre": track.genre, "year": track.year, "track": [track.track_number, m.total_tracks],
            "disc": [m.disc_number, m.total_discs], "show": track.show,
            "season": track.season_number, "episode": track.episode_number}


def _signature(track, layout, artwork_id, *, legacy=False):
    # Old manifests recorded only the presence of artwork and no output path.
    fields = [_details(track), layout, bool(artwork_id)] if legacy else [
        _details(track), layout, artwork_id, category(track), relative_parts(track, layout)]
    payload = json.dumps(fields, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf8")).hexdigest()


def _stamp(path):
    st = path.stat()
    return [st.st_size, st.st_mtime_ns]


# Manifest ----------------------------------------------------------------------------------------------------

def _load_manifest(directory):
    path = directory / MANIFEST
    empty = {"version": MANIFEST_VERSION, "items": {}, "playlists": {}}
    if not path.is_file():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        if (not isinstance(data, dict) or data.get("version") != MANIFEST_VERSION
                or not isinstance(data.get("items"), dict) or not isinstance(data.get("playlists"), dict)):
            raise ValueError("unrecognised")
        return data
    except (OSError, ValueError) as exc:
        aside = path.with_name(f"{MANIFEST}.{int(time.time())}.bad")
        diagnostics.log.warning("备份记录无法读取（%s），已改名为 %s，本次按首次备份处理", exc, aside.name)
        os.replace(path, aside)
        return empty


def _save_manifest(directory, manifest):
    path = directory / MANIFEST
    raw = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf8")
    out = tempfile.NamedTemporaryFile(dir=directory, prefix=".classicdrop-", suffix=".json", delete=False)
    temp = Path(out.name)
    try:
        with out:
            out.write(raw)
            out.flush()
            system.flush_to_disk(out.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _replay_checkpoints(directory, manifest):
    name = manifest.pop("pending", None)
    if not isinstance(name, str) or not re.fullmatch(r"\.classicdrop-[a-z0-9_]+\.pending", name):
        return None
    path = directory / name
    if path.is_symlink() or not path.is_file():
        return None
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break  # power lost during the last append
            try:
                changes = json.loads(line)
            except ValueError:
                changes = None
            if not isinstance(changes, dict) or not all(isinstance(v, dict) for v in changes.values()):
                raise ValueError(tr("备份增量记录无效，已保留现场：{name}", name=name))
            manifest["items"].update(changes)
    return path


@contextmanager
def _checkpoints(directory, manifest, previous, count):
    """Publish the journal name before copying and retire it only after the full manifest is durable."""
    pending = {}
    stream = None
    if count >= _SAVE_EVERY:
        stream = tempfile.NamedTemporaryFile(dir=directory, prefix=".classicdrop-", suffix=".pending", delete=False)
        try:
            _save_manifest(directory, dict(manifest, pending=Path(stream.name).name))
        except BaseException:
            stream.close()
            Path(stream.name).unlink(missing_ok=True)
            raise

    def record(key, item):
        if stream is not None:
            pending[key] = item
            if len(pending) >= _SAVE_EVERY:
                raw = json.dumps(pending, ensure_ascii=False, separators=(",", ":"))
                stream.write(raw.encode("utf8") + b"\n")
                stream.flush()
                system.flush_to_disk(stream.fileno())
                pending.clear()

    try:
        yield record
    finally:
        if stream is not None:
            stream.close()
        _save_manifest(directory, manifest)
        if stream is not None:
            Path(stream.name).unlink(missing_ok=True)
        if previous is not None:
            previous.unlink(missing_ok=True)


def _safe_entry(directory, entry):
    """The copy a manifest entry points at, or None when the entry is not one this program could have written."""
    rel = entry.get("path") if isinstance(entry, dict) else None
    if not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/") or ":" in rel or ".." in rel.split("/"):
        return None
    try:
        return inside(directory, rel)
    except (OSError, ValueError):
        return None


def _intact(path, entry):
    """Cheap scan filter only; never authorizes replacing or deleting a file."""
    try:
        return path is not None and path.is_file() and not path.is_symlink() and _stamp(path) == entry.get("file")
    except OSError:
        return False


def _owned(directory, path, entry):
    """Recheck the finished copy at the point of use. Legacy entries without a digest are never destructive."""
    try:
        if path is None or not entry.get("sha256") or _safe_entry(directory, entry) != path:
            return False
        if not path.is_file() or path.is_symlink():
            return False
        before = _stamp(path)
        return (entry.get("file", before) == before and fingerprint(path) == entry["sha256"]
                and _stamp(path) == before and not path.is_symlink())
    except OSError:
        return False


# Copying ------------------------------------------------------------------------------------------------------

def _copy_verified(source, temp, progress, cancelled):
    """Copy source over temp and check the copy against what was read. Returns the bytes copied."""
    digest = hashlib.sha256()
    written = 0
    with source.open("rb") as src, temp.open("wb") as out:
        while chunk := src.read(1024 * 1024):
            check(cancelled)
            out.write(chunk)
            digest.update(chunk)
            written += len(chunk)
            progress(written)
        out.flush()
        system.flush_to_disk(out.fileno())
    if fingerprint(temp) != digest.hexdigest():
        raise OSError(tr("备份的文件与 iPod 上的不一致。"))
    return written


def _id3_frames(track):
    m = track.metadata
    frames = [TIT2(encoding=3, text=[track.title])] if track.title else []
    for frame, value in ((TPE1, track.artist), (TALB, track.album), (TPE2, track.album_artist), (TCON, track.genre)):
        if value:
            frames.append(frame(encoding=3, text=[value]))
    if track.year:
        frames.append(TDRC(encoding=3, text=[str(track.year)]))
    if track.track_number:
        frames.append(TRCK(encoding=3, text=[f"{track.track_number}/{m.total_tracks}" if m.total_tracks
                                             else str(track.track_number)]))
    if m.disc_number:
        frames.append(TPOS(encoding=3, text=[f"{m.disc_number}/{m.total_discs}" if m.total_discs
                                             else str(m.disc_number)]))
    return frames


def retag(path, track, cover=None):
    """Write the library's details into a copy; cover() gives the iPod's artwork for a copy that has none.

    Returns False for a format whose tags are left as they are.
    """
    suffix = path.suffix.lower()
    m = track.metadata
    if suffix in _MP4_SUFFIXES:
        audio = MP4(path)
        if audio.tags is None:
            audio.add_tags()
        tags = audio.tags
        for atom, value in (("©nam", track.title), ("©ART", track.artist), ("©alb", track.album),
                            ("aART", track.album_artist), ("©gen", track.genre), ("tvsh", track.show)):
            if value:
                tags[atom] = [value]
        if track.year:
            tags["©day"] = [str(track.year)]
        if track.track_number:
            tags["trkn"] = [(min(track.track_number, 0xFFFF), min(m.total_tracks, 0xFFFF))]
        if m.disc_number:
            tags["disk"] = [(min(m.disc_number, 0xFFFF), min(m.total_discs, 0xFFFF))]
        if track.season_number:
            tags["tvsn"] = [track.season_number]
        if track.episode_number:
            tags["tves"] = [track.episode_number]
        if not tags.get("covr") and cover is not None and (art := cover()):
            tags["covr"] = [MP4Cover(art, imageformat=MP4Cover.FORMAT_PNG)]
        audio.save()
        return True
    if suffix in _ID3_SUFFIXES:
        audio = (MP3 if suffix == ".mp3" else WAVE)(path)
        if audio.tags is None:
            audio.add_tags()
        tags = audio.tags
        for frame in _id3_frames(track):
            tags.delall(frame.FrameID)
            tags.add(frame)
        if not tags.getall("APIC") and cover is not None and (art := cover()):
            tags.add(APIC(encoding=3, mime="image/png", type=3, desc="Front cover", data=art))
        if isinstance(tags, ID3) and suffix == ".mp3":
            audio.save(v2_version=3)  # what the iPod reads most reliably, as for lyrics
        else:
            audio.save()
        return True
    return False


class _Artwork:
    """The iPod's own artwork, read once and only for copies that have no picture of their own."""

    def __init__(self, device):
        self.device = device
        self.library = None
        self.by_track = {}
        self.cache = {}
        try:
            index = inside(device.root, ART_DB)
            if index.is_file() and 0 < index.stat().st_size <= MAX_DB:
                self.library = device.library.with_artwork(index.read_bytes())
                self.by_track = {t.track_id: t.artwork_id for t in self.library.snapshot.tracks if t.artwork_id}
                self.formats = _readable_formats(device)
        except Exception as exc:
            diagnostics.log.info("读取 iPod 封面库失败，备份不补封面：%s", exc)
            self.library = None

    def artwork_id(self, track):
        return self.by_track.get(track.track_id, 0)

    def png(self, track):
        art = self.artwork_id(track)
        if not art or self.library is None:
            return None
        if art not in self.cache:
            data = None
            try:
                read = self.library.artwork_read(art, self.formats, 320)
                if read:
                    image = load_cover(self.device.root, read)
                    buffer = io.BytesIO()
                    image.save(buffer, format="PNG")
                    data = buffer.getvalue()
            except Exception as exc:
                diagnostics.log.info("读取 iPod 封面失败（artwork %d）：%s", art, exc)
            self.cache[art] = data
        return self.cache[art]


def _unique(path):
    if not path.exists() and not path.is_symlink():
        return path
    for index in range(2, 10000):
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise OSError(tr("备份文件夹里同名文件过多：{name}", name=path.name))


def _remove_empty_parents(path, stop):
    folder = path.parent
    while folder != stop and folder.is_relative_to(stop):
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def _place(temp, destination, directory, old, entry):
    """Publish only over a verified copy of the same item; otherwise reserve a new name."""
    if old == destination and _owned(directory, old, entry):
        os.replace(temp, destination)
        return destination
    while True:
        target = _unique(destination)
        try:
            if system.WINDOWS:
                temp.rename(target)  # never replaces on Windows
                return target
            try:
                os.link(temp, target)  # fails when target appeared meanwhile; rename would overwrite it
            except FileExistsError:
                raise
            except OSError:  # FAT and exFAT disks have no hard links
                with target.open("xb"):
                    pass
                os.replace(temp, target)
                return target
            temp.unlink()
            return target
        except FileExistsError:
            continue


# Backup -------------------------------------------------------------------------------------------------------

def backup_device(device, directory, *, layout=DEFAULT_LAYOUT, report=lambda _: None, cancelled=None):
    """Copy what is on the iPod into directory; see the module notes. Returns a BackupResult.

    Cancelling keeps what was copied so far; the next backup continues from there.
    """
    if layout not in LAYOUTS:
        raise ValueError(tr("不支持的备份文件夹结构。"))
    directory = Path(directory).resolve(strict=True)
    if not directory.is_dir() or directory.is_relative_to(device.root):
        raise ValueError(tr("请选择电脑上的备份文件夹。"))
    if not device.synthesized_db and fingerprint(inside(device.root, device.db_relative or DB)) != device.version:
        raise ValueError(tr("曲库已改变。请刷新设备。"))
    result = BackupResult(directory)
    manifest = _load_manifest(directory)
    previous = _replay_checkpoints(directory, manifest)
    items = manifest["items"]
    artwork = _Artwork(device)
    prefix = device.backup_key + "|"

    # Decide what to copy from file sizes and times alone: the iPod is read in full only for what has changed.
    work = []
    tracks = [t for t in device.library.snapshot.tracks if is_managed_media(t) and t.metadata.location]
    for position, track in enumerate(tracks, 1):
        check(cancelled)
        if position == 1 or position % 200 == 0 or position == len(tracks):
            report(counted(tr("正在核对要备份的内容 {index}/{n}", index=position, n=len(tracks)), position, len(tracks)))
        location = track.metadata.location.replace("\\", "/")
        title = track.title or Path(location).name
        try:
            if not location.casefold().startswith(MUSIC.casefold() + "/"):
                raise ValueError(tr("这一项没有可备份的本地文件。"))
            source = inside(device.root, location)
            if not source.is_file():
                raise ValueError(tr("设备上找不到这一项的文件。"))
            key = prefix + location.casefold()
            stamp = _stamp(source)
            art = artwork.artwork_id(track)
            signature = _signature(track, layout, art)
            entry = items.get(key)
            old = _safe_entry(directory, entry) if entry else None
            intact = entry is not None and _intact(old, entry)
            if intact and entry.get("source") == stamp:
                if (not entry.get("sha256") and old == directory.joinpath(*relative_parts(track, layout))
                        and entry.get("meta") == _signature(track, layout, art, legacy=True)):
                    entry["meta"] = signature  # migrate the scan key, not ownership of the local file
                if entry.get("meta") == signature:
                    result.skipped += 1
                    continue
            work.append((track, key, source, stamp, signature, old if intact else None, entry))
        except (OSError, ValueError) as exc:
            result.failed.append((title, diagnostics.friendly_error(exc)))

    needed = sum(source_stamp[0] for _, _, _, source_stamp, _, _, _ in work)
    free = space.free_space(directory)
    if work and free is not None and free < needed + _FREE_RESERVE:
        raise space.NoSpaceError(tr("备份文件夹所在的磁盘空间不足：{folder}\n这次要复制约 {value}，该磁盘只剩 {value2}。",
                                    folder=directory, value=space.human(needed), value2=space.human(free)))

    total_bytes, done_bytes = needed, 0
    with _checkpoints(directory, manifest, previous, len(work)) as record:
        for index, (track, key, source, stamp, signature, old, entry) in enumerate(work, 1):
            check(cancelled)
            title = track.title or source.name
            text = tr("备份 {index}/{n} · {title}", index=index, n=len(work), title=title)
            report(copied(text, index, len(work), done_bytes, total_bytes))
            shown = [time.monotonic()]

            def progress(written, text=text, index=index, base=done_bytes):
                if time.monotonic() - shown[0] >= 0.25:
                    shown[0] = time.monotonic()
                    report(copied(text, index, len(work), base + written, total_bytes))

            destination = directory.joinpath(*relative_parts(track, layout))
            inside(directory, destination.parent.relative_to(directory)).mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".classicdrop-",
                                             suffix=destination.suffix, delete=False) as handle:
                temp = Path(handle.name)
            try:
                try:
                    done_bytes += _copy_verified(source, temp, progress, cancelled)
                    try:
                        tagged = retag(temp, track, lambda track=track: artwork.png(track))
                    except Exception as exc:
                        # A half-written tag must not stay in the backup: start again from the iPod's file.
                        diagnostics.log.warning("备份时写入歌曲信息失败「%s」：%s", title, exc)
                        _copy_verified(source, temp, lambda _: None, cancelled)
                        tagged = False
                    if not tagged:
                        result.untagged += 1
                    digest = fingerprint(temp)
                    os.utime(temp, ns=(stamp[1], stamp[1]))
                    placed = _place(temp, destination, directory, old, entry)
                except Cancelled:
                    raise
                except (OSError, ValueError) as exc:
                    if space.disk_full(exc):
                        raise space.NoSpaceError(tr("备份文件夹所在的磁盘空间不足：{folder}", folder=directory)) from exc
                    diagnostics.log.warning("备份「%s」失败：%s", title, exc)
                    result.failed.append((title, diagnostics.friendly_error(exc)))
                    continue
            finally:
                temp.unlink(missing_ok=True)
            if old != destination and old != placed and _owned(directory, old, entry):
                try:
                    old.unlink()  # the previous copy of this file, untouched since: it moved
                    _remove_empty_parents(old, directory)
                except OSError as exc:
                    diagnostics.log.info("未能移除旧的备份副本 %s：%s", old.name, exc)
            items[key] = {"path": placed.relative_to(directory).as_posix(), "source": stamp, "meta": signature,
                          "file": _stamp(placed), "sha256": digest, "title": title}
            record(key, items[key])
            if entry is not None:
                result.updated += 1
            else:
                result.copied += 1
        check(cancelled)
        result.playlists = _write_playlists(device, directory, manifest, prefix, report, result.failed)
    diagnostics.log.info("备份 iPod：新复制 %d，更新 %d，未变 %d，歌单 %d，失败 %d",
                         result.copied, result.updated, result.skipped, result.playlists, len(result.failed))
    return result


def _write_playlists(device, directory, manifest, prefix, report, failed):
    """One .m3u8 per playlist, pointing at the copies by relative path. Returns how many were written or kept."""
    items = manifest["items"]
    saved = manifest["playlists"]
    folder = directory / trc("folder", PLAYLIST_FOLDER)
    tracks = {t.track_id: t for t in device.library.snapshot.tracks}
    count = 0
    for playlist in device.library.snapshot.playlists:
        if playlist.kind == PlaylistKind.FOLDER or playlist.system_managed or playlist.is_phase:
            continue
        lines = ["#EXTM3U"]
        for track_id in playlist.track_ids:
            track = tracks.get(track_id)
            entry = items.get(prefix + track.metadata.location.replace("\\", "/").casefold()) if track else None
            if not entry:
                continue
            seconds = max(1, round(track.length_ms / 1000))
            shown = " - ".join(s for s in (track.artist, track.title) if s)
            lines += [f"#EXTINF:{seconds},{shown}", "../" + entry["path"]]
        if len(lines) == 1:
            continue
        report(tr("写入歌单 · {name}", name=playlist.name))
        data = ("\n".join(lines) + "\n").encode("utf8")
        digest = hashlib.sha256(data).hexdigest()
        key = prefix + playlist.name.casefold()  # playlist ids may differ each time the library is read
        entry = saved.get(key)
        old = _safe_entry(directory, entry) if entry else None
        try:
            destination = folder / (_component(playlist.name, "playlist") + ".m3u8")
            if old == destination and entry.get("sha256") == digest and _owned(directory, old, entry):
                count += 1
                continue
            inside(directory, folder.name).mkdir(exist_ok=True)
            out = tempfile.NamedTemporaryFile(dir=folder, prefix=".classicdrop-", suffix=".m3u8", delete=False)
            temp = Path(out.name)
            try:
                with out:
                    out.write(data)
                    out.flush()
                    system.flush_to_disk(out.fileno())
                placed = _place(temp, destination, directory, old, entry)
            finally:
                temp.unlink(missing_ok=True)
            if old != destination and old != placed and _owned(directory, old, entry):
                old.unlink(missing_ok=True)
            saved[key] = {"path": placed.relative_to(directory).as_posix(), "sha256": digest}
            count += 1
        except (OSError, ValueError) as exc:
            diagnostics.log.warning("写入歌单「%s」失败：%s", playlist.name, exc)
            failed.append((playlist.name, diagnostics.friendly_error(exc)))
    return count
