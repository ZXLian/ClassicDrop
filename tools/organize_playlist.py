"""网易云歌单整理：拉取歌单全量元数据，导出清单并生成音轨号缓存。

只读取公开元数据（歌名/歌手/专辑/音轨号），不下载音频、不需要登录。
产出：
  - <输出目录>/playlist_<id>.csv        全量清单（Excel 可直接打开）
  - <输出目录>/playlist_<id>.json       全量结构化数据
  - <输出目录>/catalog_extra.json       歌手/专辑分组与统计
  - system.DATA/NcmSongNumbers.json      音轨号缓存（合并写入，供转码直接命中）

用法：
  python tools/organize_playlist.py [歌单ID] [输出目录]
默认歌单 ID 18428963，默认输出目录为当前目录下的 playlist_export。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ncm_catalog  # noqa: E402

API_PLAYLIST = "https://music.163.com/api/v6/playlist/detail?id={pid}&n=1"
API_SONG = "https://music.163.com/api/song/detail?ids={ids}"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"}
BATCH = 100
DEFAULT_ID = "18428963"


def _get(url: str, *, retries: int = 3):
    from urllib.request import Request, urlopen

    last = None
    for attempt in range(retries):
        try:
            request = Request(url, headers=HEADERS)
            with urlopen(request, timeout=25) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 — 网络抖动重试
            last = exc
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"请求失败：{url[:80]}…（{last}）")


def track_ids(playlist_id: str) -> tuple[str, list[int]]:
    data = _get(API_PLAYLIST.format(pid=playlist_id))
    playlist = data["playlist"]
    ids = [int(item["id"]) for item in playlist.get("trackIds", []) if item.get("id")]
    return playlist.get("name", ""), ids


def song_details(ids: list[int], report) -> tuple[list[dict], list[int]]:
    songs: list[dict] = []
    missing: list[int] = []
    total = len(ids)
    for start in range(0, total, BATCH):
        batch = ids[start:start + BATCH]
        query = urllib.parse.quote(json.dumps(batch, separators=(",", ":")))
        payload = _get(API_SONG.format(ids=query))
        found = {int(song["id"]): song for song in payload.get("songs") or [] if song.get("id")}
        for song_id in batch:
            if song_id in found:
                songs.append(found[song_id])
            else:
                missing.append(song_id)
        report(start + len(batch), total, len(found))
        if start + BATCH < total:
            time.sleep(0.2)
    # 按歌单顺序排列
    order = {song_id: index for index, song_id in enumerate(ids)}
    songs.sort(key=lambda song: order.get(int(song["id"]), 0))
    return songs, missing


def main() -> None:
    playlist_id = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_ID
    out_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).resolve().parent.parent / "playlist_export"
    out_dir.mkdir(parents=True, exist_ok=True)

    name, ids = track_ids(playlist_id)
    print(f"歌单：{name}（{playlist_id}），共 {len(ids)} 首")

    def report(done: int, total: int, found: int) -> None:
        print(f"  拉取 {done}/{total}（本批命中 {found}）", flush=True)

    songs, missing = song_details(ids, report)
    print(f"命中 {len(songs)} 首，未找到/下架 {len(missing)} 首")

    def artists(song: dict) -> list[str]:
        return [str(a.get("name", "")).strip() for a in song.get("artists") or []
                if str(a.get("name", "")).strip()]

    rows = []
    for index, song in enumerate(songs, 1):
        names = artists(song)
        album = song.get("album") or {}
        album_artist = str((album.get("artist") or {}).get("name", "")).strip()
        number = song.get("no")
        disc = song.get("disc")
        rows.append({
            "pos": index,
            "music_id": int(song["id"]),
            "title": str(song.get("name", "")).strip(),
            "artist": "/".join(names),
            "album_artist": album_artist or (names[0] if names else ""),
            "album": str(album.get("name", "")).strip(),
            "album_id": int(album["id"]) if str(album.get("id", "")).isdigit() else 0,
            "no": int(number) if isinstance(number, (int, float)) and number > 0 else 0,
            "disc": int(disc) if isinstance(disc, (int, float)) and disc > 0 else 0,
            "duration_ms": int(song.get("duration")) if isinstance(song.get("duration"), (int, float)) else 0,
        })

    # JSON 全量数据
    data_path = out_dir / f"playlist_{playlist_id}.json"
    data_path.write_text(json.dumps({"name": name, "id": playlist_id,
                                     "songs": rows, "missing_ids": missing},
                                    ensure_ascii=False, indent=2), encoding="utf-8")

    # CSV（utf-8-sig，Excel 中文不乱码）
    csv_path = out_dir / f"playlist_{playlist_id}.csv"
    import csv
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["序号", "musicId", "歌名", "歌手", "专辑歌手", "专辑", "albumId",
                         "音轨号", "碟号", "时长(秒)"])
        for row in rows:
            writer.writerow([row["pos"], row["music_id"], row["title"], row["artist"],
                             row["album_artist"], row["album"], row["album_id"],
                             row["no"], row["disc"], round(row["duration_ms"] / 1000, 1)])

    # 合并写入音轨号缓存（转码时直接命中，不再逐首联网查）
    cache = ncm_catalog.load_cache()
    added = 0
    for row in rows:
        key = str(row["music_id"])
        entry = {}
        if row["no"]:
            entry["no"] = row["no"]
        if row["disc"]:
            entry["disc"] = row["disc"]
        if entry and key not in cache:
            cache[key] = entry
            added += 1
    ncm_catalog.save_cache(cache)
    print(f"音轨号缓存新增 {added} 首，累计 {len(cache)} 首 → {ncm_catalog.cache_path()}")

    # 统计与分组
    artist_counter = Counter()
    album_groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    multi_artist: list[dict] = []
    duplicate: dict[tuple[str, str], list[int]] = defaultdict(list)
    for row in rows:
        for artist in set(row["artist"].split("/")):
            if artist:
                artist_counter[artist] += 1
        album_groups[(row["album_artist"], row["album"])].append(row)
        if "/" in row["artist"]:
            multi_artist.append(row)
        duplicate[(row["title"].lower(), row["album_artist"])].append(row["music_id"])

    catalog = {
        "name": name,
        "id": playlist_id,
        "total": len(rows),
        "missing": len(missing),
        "artist_count": len(artist_counter),
        "album_count": len(album_groups),
        "top_artists": artist_counter.most_common(60),
        "multi_artist_count": len(multi_artist),
        "duplicates": {f"{title} — {artist}": ids_
                       for (title, artist), ids_ in duplicate.items() if len(ids_) > 1},
        "albums": [
            {"artist": artist, "album": album, "count": len(items),
             "tracks": [{"no": item["no"], "title": item["title"]} for item in items]}
            for (artist, album), items in sorted(
                album_groups.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1]))
        ],
    }
    catalog_path = out_dir / f"catalog_{playlist_id}.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"歌手 {catalog['artist_count']} 位，专辑 {catalog['album_count']} 张，"
          f"多歌手 {catalog['multi_artist_count']} 首，重复 {len(catalog['duplicates'])} 组")
    print(f"清单：{csv_path}")
    print(f"统计：{catalog_path}")


if __name__ == "__main__":
    main()
