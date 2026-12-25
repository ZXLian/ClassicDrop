"""网易云单曲元数据查询：按 musicId 补全音轨号/碟号。

NCM 文件自带的元数据里没有音轨号（track/disc），但带 musicId。本模块通过
网易云公开的单曲接口批量查询，并把结果缓存在本地，避免重复请求。

只读取公开元数据，不下载音频、不需要登录；查询失败时静默降级，不影响转码。
"""

from __future__ import annotations

import json
import time
import urllib.parse
from pathlib import Path

import diagnostics
import system

API = "https://music.163.com/api/song/detail?ids={ids}"
BATCH_SIZE = 50
CACHE_NAME = "NcmSongNumbers.json"


def cache_path() -> Path:
    return Path(system.DATA) / CACHE_NAME


def load_cache() -> dict[str, dict[str, int]]:
    """读取本地缓存；损坏时按空缓存处理。"""
    path = cache_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        diagnostics.log.warning("读取音轨号缓存失败，将重新查询：%s", exc)
        return {}


def save_cache(cache: dict[str, dict[str, int]]) -> None:
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(cache, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    temp.replace(path)


def fetch_numbers(music_ids, *, cache: dict[str, dict[str, int]] | None = None,
                  save: bool = True, pause: float = 0.2) -> dict[str, dict[str, int]]:
    """批量查询 musicId → {"no": 音轨号, "disc": 碟号}，已有缓存不重复请求。

    music_ids 可以是整数或字符串；返回本次解析出的完整映射（含缓存命中项）。
    网络异常只记日志，返回空结果，由调用方按"无音轨号"继续。
    """
    from urllib.request import Request, urlopen

    wanted = sorted({str(int(value)) for value in music_ids if str(value).isdigit() and int(value) > 0})
    if not wanted:
        return {}
    cache = load_cache() if cache is None else cache
    missing = [value for value in wanted if value not in cache]
    if missing and save:
        for start in range(0, len(missing), BATCH_SIZE):
            batch = missing[start:start + BATCH_SIZE]
            query = urllib.parse.quote(json.dumps([int(value) for value in batch], separators=(",", ":")))
            url = API.format(ids=query)
            try:
                request = Request(url, headers={"User-Agent": "Mozilla/5.0",
                                                "Referer": "https://music.163.com/"})
                with urlopen(request, timeout=20) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if payload.get("code") != 200:
                    diagnostics.log.warning("查询音轨号失败：接口返回 %s", payload.get("code"))
                    break
                found = 0
                for song in payload.get("songs") or []:
                    song_id = str(song.get("id") or "")
                    if song_id not in wanted:
                        continue
                    number = song.get("no")
                    disc = song.get("disc")
                    entry = {}
                    if isinstance(number, int) and number > 0:
                        entry["no"] = number
                    if isinstance(disc, int) and disc > 0:
                        entry["disc"] = disc
                    if entry:
                        cache[song_id] = entry
                        found += 1
                diagnostics.log.info("音轨号查询：%d 首，成功 %d 首", len(batch), found)
                if start + BATCH_SIZE < len(missing) and pause > 0:
                    time.sleep(pause)
            except Exception as exc:  # noqa: BLE001 — 查不到就按无音轨号处理
                diagnostics.log.warning("查询音轨号失败（%d 首）：%s", len(batch), exc)
                break
        if save:
            try:
                save_cache(cache)
            except OSError as exc:
                diagnostics.log.warning("保存音轨号缓存失败：%s", exc)
    return {value: cache[value] for value in wanted if value in cache}


def number_for(music_id: int, *, cache: dict[str, dict[str, int]] | None = None) -> tuple[int, int]:
    """查询单首歌的音轨号/碟号；未查到返回 (0, 0)。"""
    if not music_id:
        return 0, 0
    result = fetch_numbers([music_id], cache=cache)
    entry = result.get(str(music_id), {})
    return entry.get("no", 0), entry.get("disc", 0)
