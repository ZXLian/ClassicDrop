"""把歌单整理数据渲染成一份自包含的 HTML 报告（图表与清单一体）。

读取 playlist_export 下由 organize_playlist.py 生成的数据，输出 playlist_report.html。
"""

from __future__ import annotations

import html
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXPORT = ROOT / "playlist_export"


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def bar_chart(items, *, limit: int = 15, unit: str = "首") -> str:
    top = items[:limit]
    if not top:
        return "<p>无数据</p>"
    peak = max(value for _, value in top) or 1
    rows = []
    for label, value in top:
        width = max(2, round(value / peak * 100))
        rows.append(
            f'<div class="bar-row"><span class="bar-label">{esc(label)}</span>'
            f'<span class="bar-track"><span class="bar-fill" style="width:{width}%"></span></span>'
            f'<span class="bar-value">{value} {unit}</span></div>'
        )
    return "\n".join(rows)


def build() -> None:
    playlist_id = sys.argv[1] if len(sys.argv) > 1 else "18428963"
    data = json.loads((EXPORT / f"playlist_{playlist_id}.json").read_text(encoding="utf-8"))
    catalog = json.loads((EXPORT / f"catalog_{playlist_id}.json").read_text(encoding="utf-8"))
    rows = data["songs"]

    # 按专辑歌手分组
    by_artist: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_artist[row["album_artist"] or row["artist"] or "未知歌手"].append(row)
    grouped = sorted(by_artist.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    # 专辑收录数分布
    album_size = defaultdict(int)
    for album in catalog["albums"]:
        album_size[album["count"]] += 1
    album_dist = [(f"{size} 首/张", count) for size, count in sorted(album_size.items())]

    multi_rows = [row for row in rows if "/" in row["artist"]]
    no_number = [row for row in rows if not row["no"]]
    duplicates = catalog["duplicates"]

    # 分组清单
    group_html = []
    for artist, songs in grouped:
        items = []
        for song in sorted(songs, key=lambda s: (s["album"], s["no"], s["title"])):
            no = f'{song["no"]:02d}' if song["no"] else "--"
            items.append(
                f'<li><span class="trk-no">{no}</span><span class="trk-title">{esc(song["title"])}</span>'
                f'<span class="trk-album">{esc(song["album"])}</span>'
                f'<span class="trk-artist">{esc(song["artist"])}</span></li>'
            )
        group_html.append(
            f'<details class="artist-group"><summary><span class="artist-name">{esc(artist)}</span>'
            f'<span class="artist-count">{len(songs)} 首</span></summary><ul class="track-list">'
            + "".join(items) + "</ul></details>"
        )

    dup_html = "".join(
        f'<li>{esc(label)} <span class="badge">×{len(ids)}</span></li>'
        for label, ids in duplicates.items()
    )
    multi_html = "".join(
        f'<li>{esc(row["artist"])} → 专辑歌手 <b>{esc(row["album_artist"])}</b>　— {esc(row["title"])}</li>'
        for row in multi_rows[:12]
    )
    nonum_html = "".join(
        f'<li>{esc(row["title"])} — {esc(row["artist"])}</li>' for row in no_number[:12]
    )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(catalog['name'])} · 歌单整理报告</title>
<style>
  :root {{
    --bg: #f5f6f8; --card: #ffffff; --ink: #1f2430; --muted: #6b7280;
    --line: #e5e7eb; --accent: #c0392b; --accent2: #2c6e8f; --soft: #f0f3f6;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--bg); color: var(--ink);
    font: 14px/1.65 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; }}
  .wrap {{ max-width: 1080px; margin: 0 auto; padding: 32px 20px 64px; }}
  h1 {{ font-size: 28px; margin: 0 0 6px; }}
  h2 {{ font-size: 19px; margin: 36px 0 14px; padding-left: 11px;
    border-left: 4px solid var(--accent); }}
  .sub {{ color: var(--muted); margin-bottom: 24px; }}
  .stats {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; }}
  .stat {{ background: var(--card); border: 1px solid var(--line); border-radius: 12px;
    padding: 18px 20px; }}
  .stat b {{ display: block; font-size: 30px; color: var(--accent); line-height: 1.2; }}
  .stat span {{ color: var(--muted); font-size: 13px; }}
  .card {{ background: var(--card); border: 1px solid var(--line); border-radius: 12px;
    padding: 20px 22px; margin-top: 16px; }}
  .cols {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
  .bar-row {{ display: flex; align-items: center; gap: 10px; margin: 7px 0; }}
  .bar-label {{ width: 118px; flex: none; text-align: right; color: var(--ink);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .bar-track {{ flex: 1; background: var(--soft); border-radius: 6px; height: 15px; overflow: hidden; }}
  .bar-fill {{ display: block; height: 100%; background: linear-gradient(90deg, var(--accent2), #4a9fc0);
    border-radius: 6px; }}
  .bar-value {{ width: 62px; flex: none; color: var(--muted); font-size: 12px; }}
  .insight {{ background: #fff8f0; border: 1px solid #f0d9b5; border-radius: 12px;
    padding: 18px 22px; margin-top: 16px; }}
  .insight b {{ color: var(--accent); }}
  ul {{ margin: 8px 0 0; padding-left: 20px; }}
  li {{ margin: 4px 0; }}
  .badge {{ background: var(--soft); color: var(--accent2); border-radius: 10px;
    padding: 1px 8px; font-size: 12px; }}
  .toolbar {{ display: flex; gap: 10px; align-items: center; margin: 14px 0; }}
  #search {{ flex: 1; padding: 10px 14px; border: 1px solid var(--line);
    border-radius: 8px; font-size: 14px; }}
  .artist-group {{ border: 1px solid var(--line); border-radius: 10px; margin: 8px 0;
    background: var(--card); }}
  .artist-group summary {{ cursor: pointer; padding: 11px 16px; display: flex;
    justify-content: space-between; font-weight: 600; }}
  .artist-count {{ color: var(--accent2); font-size: 13px; }}
  .track-list {{ list-style: none; margin: 0; padding: 0 16px 12px; }}
  .track-list li {{ display: grid; grid-template-columns: 34px 2fr 1.6fr 1.4fr;
    gap: 8px; padding: 5px 0; border-top: 1px solid var(--line); font-size: 13px; }}
  .trk-no {{ color: var(--muted); }}
  .trk-album, .trk-artist {{ color: var(--muted); font-size: 12px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .steps {{ counter-reset: step; padding-left: 0; list-style: none; }}
  .steps li {{ position: relative; padding: 10px 0 10px 44px; border-bottom: 1px solid var(--line); }}
  .steps li::before {{ counter-increment: step; content: counter(step);
    position: absolute; left: 0; top: 10px; width: 28px; height: 28px; border-radius: 50%;
    background: var(--accent2); color: #fff; text-align: center; line-height: 28px; font-weight: 600; }}
  code {{ background: var(--soft); padding: 2px 6px; border-radius: 5px; font-size: 12px; }}
  @media (max-width: 720px) {{ .stats, .cols {{ grid-template-columns: 1fr; }}
    .track-list li {{ grid-template-columns: 28px 1fr; }} }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{esc(catalog['name'])}</h1>
  <div class="sub">歌单 ID {esc(playlist_id)} · 整理报告 · 生成于本地，未下载任何音频、未连接 iPod</div>

  <div class="stats">
    <div class="stat"><b>{catalog['total']}</b><span>首歌曲</span></div>
    <div class="stat"><b>{catalog['artist_count']}</b><span>位歌手</span></div>
    <div class="stat"><b>{catalog['album_count']}</b><span>张专辑</span></div>
    <div class="stat"><b>{catalog['missing']}</b><span>首下架/缺失</span></div>
  </div>

  <div class="insight">
    <b>一句话结论：</b>这是"我喜欢的音乐"式散装歌单——{catalog['album_count']} 张专辑里
    {album_size.get(1, 0)} 张只收了 1 首歌（占 {round(album_size.get(1, 0) / max(catalog['album_count'], 1) * 100)}%），
    只有 15 张专辑收录 3 首以上。所以<b>按专辑整理意义不大，应以「歌手」为主线</b>：
    iPod 里按歌手浏览时最干净，专辑信息随曲目标注即可。音轨号已写入转码缓存，
    转码后专辑内顺序也能正确。
  </div>

  <h2>歌手分布（收录最多的 15 位）</h2>
  <div class="card">{bar_chart(catalog['top_artists'], limit=15)}</div>

  <h2>专辑收录数分布</h2>
  <div class="card">{bar_chart(album_dist, limit=8, unit='张')}</div>

  <h2>需要留意的异常项</h2>
  <div class="cols">
    <div class="card">
      <b>重复歌曲 · {len(duplicates)} 组</b>
      <div class="sub" style="margin:4px 0 0">同名同歌手，多为不同现场版/重制版，建议听后决定保留哪版。</div>
      <ul>{dup_html or '<li>无</li>'}</ul>
    </div>
    <div class="card">
      <b>多歌手合作 · {catalog['multi_artist_count']} 首</b>
      <div class="sub" style="margin:4px 0 0">转码时歌手写完整串，专辑歌手取第一位（示例如下），iPod 归类更清爽。</div>
      <ul>{multi_html or '<li>无</li>'}</ul>
    </div>
  </div>
  <div class="card">
    <b>缺少音轨号 · {len(no_number)} 首</b>
    <div class="sub" style="margin:4px 0 0">网易云接口本身未给音轨号，转码后这些歌在专辑内按添加顺序排列，不影响播放。</div>
    <ul>{nonum_html or '<li>无</li>'}</ul>
  </div>

  <h2>按歌手归类的完整清单（{len(grouped)} 位）</h2>
  <div class="toolbar"><input id="search" placeholder="输入歌名 / 歌手 / 专辑过滤，可继续输入关键词缩小范围…"></div>
  <div id="groups">{''.join(group_html)}</div>

  <h2>落地步骤</h2>
  <div class="card">
    <ol class="steps">
      <li>在网易云客户端把歌单整批下载到本地，会员歌曲会落成 <code>.ncm</code>（放哪个目录都行）。</li>
      <li>打开 ClassicDrop →「工具与备份 → NCM 转码…」，选定这些 <code>.ncm</code> 的目录，输出到新文件夹，保持「补全音轨号」勾选。<b>音轨号已本地缓存，这 2962 首无需逐首联网查</b>，转码离线完成。</li>
      <li>转码完成后先在电脑上抽查几首：确认 <code>.m4a</code> 的歌手、专辑、封面、音轨号正确（可用播放器或属性查看）。</li>
      <li>再走正常「添加歌曲 / 导入文件夹」流程导入 iPod。iPod 里按歌手浏览即可看到本报告中的归类效果。</li>
      <li>建议先拿 10–20 首试点（含多歌手、同专辑多首），确认 iPod 上显示符合预期，再批量处理全部。</li>
    </ol>
  </div>
</div>
<script>
  const search = document.getElementById('search');
  const groups = [...document.querySelectorAll('.artist-group')];
  search.addEventListener('input', () => {{
    const q = search.value.trim().toLowerCase().split(/\\s+/).filter(Boolean);
    for (const g of groups) {{
      const artist = g.querySelector('.artist-name').textContent.toLowerCase();
      const items = [...g.querySelectorAll('.track-list li')];
      let shown = 0;
      for (const li of items) {{
        const text = li.textContent.toLowerCase();
        const ok = q.every(t => artist.includes(t) || text.includes(t));
        li.style.display = ok ? '' : 'none';
        if (ok) shown++;
      }}
      const artistOk = q.every(t => artist.includes(t));
      g.style.display = (shown > 0 || artistOk) ? '' : 'none';
      if (shown > 0 && q.length) g.open = true;
      if (!q.length) {{ g.open = false; for (const li of items) li.style.display = ''; }}
    }}
  }});
</script>
</body>
</html>"""

    out = EXPORT / "playlist_report.html"
    out.write_text(doc, encoding="utf-8")
    print(f"报告已生成：{out}")


if __name__ == "__main__":
    build()
