"""把歌单拆成每月 ≤300 首的下载批次，并生成进度跟踪页。

输入 playlist_export/playlist_<id>.json（由 organize_playlist.py 产出）。
产出：
  - playlist_export/batches/batch_01.csv …      每批一张清单（Excel 可打开）
  - playlist_export/batches/batch_plan.html      进度跟踪页（本地勾选，localStorage 保存）

分批规则：先按专辑歌手聚类（同一歌手的歌尽量在同一批），去掉重复，再顺序装箱。
进度状态只有本地浏览器保存，不联网、不碰 iPod。
"""

from __future__ import annotations

import html
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXPORT = ROOT / "playlist_export"
BATCH_DIR = EXPORT / "batches"
BATCH_SIZE = 300
DEFAULT_ID = "18428963"


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def normalize(title: str) -> str:
    return "".join(ch for ch in title.lower() if ch.isalnum())


def build_batches(rows: list[dict]) -> tuple[list[list[dict]], list[dict]]:
    """去重 + 按歌手聚类装箱，返回 (批次列表, 被去重的重复项)。"""
    seen: dict[tuple[str, str], dict] = {}
    dupes: list[dict] = []
    unique: list[dict] = []
    for row in rows:
        key = (normalize(row["title"]), normalize(row["album_artist"]))
        if key in seen:
            dupes.append(row)
        else:
            seen[key] = row
            unique.append(row)

    # 按歌手分组，保持歌单内原始顺序
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in unique:
        groups[row["album_artist"] or row["artist"] or "未知歌手"].append(row)

    # 大歌手整组优先，随后按组大小降序装箱；单组超过 300 时拆分
    ordered = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    batches: list[list[dict]] = []
    current: list[dict] = []

    def flush() -> None:
        nonlocal current
        if current:
            batches.append(current)
            current = []

    for artist, songs in ordered:
        # 整组装入同一批；只有加入整组会超出配额时才收尾，尽量用满每月 300 首
        if current and len(current) + len(songs) > BATCH_SIZE:
            flush()
        current.extend(songs)
    flush()
    return batches, dupes


def write_csv(batch: list[dict], index: int) -> Path:
    import csv

    path = BATCH_DIR / f"batch_{index:02d}.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["批内序号", "musicId", "歌名", "歌手", "专辑歌手", "专辑", "音轨号", "碟号"])
        for i, row in enumerate(batch, 1):
            writer.writerow([i, row["music_id"], row["title"], row["artist"],
                             row["album_artist"], row["album"], row["no"], row["disc"]])
    return path


def render_html(batches: list[list[dict]], dupes: list[dict], name: str, playlist_id: str) -> Path:
    all_songs = [song for batch in batches for song in batch]
    total = len(all_songs)

    batch_cards = []
    for index, batch in enumerate(batches, 1):
        rows_html = []
        for song in batch:
            mid = song["music_id"]
            rows_html.append(
                f'<tr data-mid="{mid}">'
                f'<td class="chk"><input type="checkbox" data-stage="dl" data-mid="{mid}" title="已下载"></td>'
                f'<td class="chk"><input type="checkbox" data-stage="cv" data-mid="{mid}" title="已转码"></td>'
                f'<td class="chk"><input type="checkbox" data-stage="im" data-mid="{mid}" title="已导入"></td>'
                f'<td class="t">{esc(song["title"])}</td>'
                f'<td class="a">{esc(song["artist"])}</td>'
                f'<td class="a">{esc(song["album"])}</td>'
                f'<td class="n">{song["no"] or "-"}</td>'
                f'</tr>'
            )
        batch_cards.append(
            f'<details class="batch" {"open" if index == 1 else ""}>'
            f'<summary><span class="bname">第 {index:02d} 批</span>'
            f'<span class="bcnt">{len(batch)} 首</span>'
            f'<span class="bprog" id="bp{index}">0 / {len(batch)} 已转码</span></summary>'
            f'<div class="hint">下载清单见同目录 <code>batch_{index:02d}.csv</code>；'
            f'勾选只存在本浏览器，换电脑不会同步。</div>'
            f'<table class="songs"><thead><tr><th>下</th><th>转</th><th>导</th><th>歌名</th>'
            f'<th>歌手</th><th>专辑</th><th>轨</th></tr></thead><tbody>'
            + "".join(rows_html) + "</tbody></table></details>"
        )

    dupe_html = "".join(
        f'<li>{esc(r["title"])} — {esc(r["album_artist"])}</li>' for r in dupes
    )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(name)} · 分批下载计划</title>
<style>
  :root {{ --bg:#f5f6f8; --card:#fff; --ink:#1f2430; --mut:#6b7280; --line:#e5e7eb;
    --red:#c0392b; --blue:#2c6e8f; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink);
    font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:1040px; margin:0 auto; padding:30px 20px 70px; }}
  h1 {{ font-size:26px; margin:0 0 4px; }}
  h2 {{ font-size:18px; margin:30px 0 12px; padding-left:10px; border-left:4px solid var(--red); }}
  .sub {{ color:var(--mut); margin-bottom:18px; }}
  .stats {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }}
  .stat {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 18px; }}
  .stat b {{ display:block; font-size:26px; color:var(--blue); line-height:1.2; }}
  .stat span {{ color:var(--mut); font-size:12px; }}
  .insight {{ background:#fff8f0; border:1px solid #f0d9b5; border-radius:12px;
    padding:16px 20px; margin:16px 0; }}
  .insight b {{ color:var(--red); }}
  .toolbar {{ display:flex; gap:10px; margin:14px 0; }}
  #search {{ flex:1; padding:9px 13px; border:1px solid var(--line); border-radius:8px; }}
  .batch {{ background:var(--card); border:1px solid var(--line); border-radius:10px; margin:8px 0; }}
  .batch summary {{ cursor:pointer; padding:11px 15px; display:flex; gap:14px; align-items:center; }}
  .bname {{ font-weight:600; }}
  .bcnt {{ color:var(--mut); }}
  .bprog {{ margin-left:auto; color:var(--blue); font-size:13px; }}
  .hint {{ padding:0 15px 10px; color:var(--mut); font-size:12px; }}
  code {{ background:#f0f3f6; padding:1px 5px; border-radius:4px; }}
  table.songs {{ width:100%; border-collapse:collapse; font-size:13px; }}
  .songs th {{ position:sticky; top:0; background:#fafbfc; text-align:left; padding:7px 8px;
    border-top:1px solid var(--line); color:var(--mut); font-weight:500; }}
  .songs td {{ padding:6px 8px; border-top:1px solid var(--line); }}
  td.chk, .songs th:nth-child(-n+3) {{ width:32px; text-align:center; }}
  td.t {{ min-width:180px; }}
  td.a {{ color:var(--mut); font-size:12px; max-width:170px; overflow:hidden;
    text-overflow:ellipsis; white-space:nowrap; }}
  td.n {{ width:32px; color:var(--mut); text-align:center; }}
  tr.done td.t {{ color:#9aa1ac; text-decoration:line-through; }}
  ul {{ margin:6px 0 0; padding-left:18px; }}
  @media (max-width:700px) {{ .stats {{ grid-template-columns:repeat(2,1fr); }}
    td.a {{ display:none; }} }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{esc(name)} · 分批下载计划</h1>
  <div class="sub">歌单 {esc(playlist_id)} · {total} 首（去重后）· {len(batches)} 批 · 每月配额 300 首</div>

  <div class="stats">
    <div class="stat"><b id="s1">0</b><span>已下载</span></div>
    <div class="stat"><b id="s2">0</b><span>已转码</span></div>
    <div class="stat"><b id="s3">0</b><span>已导入 iPod</span></div>
    <div class="stat"><b>{total}</b><span>目标总数</span></div>
  </div>

  <div class="insight">
    <b>怎么用：</b>每月按第 1 批清单去网易云客户端下载（配额 300 首）→ 用 ClassicDrop「NCM 转码…」转成 m4a →
    导入 iPod → 回来勾选这三个状态。<b>转码后就是普通文件，永久保留</b>，勾选进度只存本浏览器。
    同一歌手的歌已尽量放在同一批，方便按歌手整理。
  </div>

  <h2>进度与清单</h2>
  <div class="toolbar"><input id="search" placeholder="输入歌名 / 歌手 / 专辑过滤…"></div>
  <div id="batches">{''.join(batch_cards)}</div>

  <h2>去重说明 · {len(dupes)} 首</h2>
  <div class="card" style="background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 20px">
    <div class="sub" style="margin:0 0 6px">以下同名同歌手版本已合并，仅保留歌单中靠前的一版，不占下载配额：</div>
    <ul>{dupe_html or '<li>无</li>'}</ul>
  </div>
</div>
<script>
(function() {{
  const KEY = 'classicdrop_batch_{playlist_id}';
  let state = {{}};
  try {{ state = JSON.parse(localStorage.getItem(KEY) || '{{}}') || {{}}; }} catch (e) {{ state = {{}}; }}
  const boxes = [...document.querySelectorAll('input[data-stage]')];
  function paint() {{
    let dl = 0, cv = 0, im = 0;
    const byMid = {{}};
    for (const b of boxes) {{
      const mid = b.dataset.mid;
      byMid[mid] = byMid[mid] || {{}};
      byMid[mid][b.dataset.stage] = b.checked;
      if (b.dataset.stage === 'dl' && b.checked) dl++;
      if (b.dataset.stage === 'cv' && b.checked) cv++;
      if (b.dataset.stage === 'im' && b.checked) im++;
    }}
    document.getElementById('s1').textContent = dl;
    document.getElementById('s2').textContent = cv;
    document.getElementById('s3').textContent = im;
    for (const mid in byMid) {{
      const tr = document.querySelector('tr[data-mid="' + mid + '"]');
      if (tr) tr.classList.toggle('done', !!byMid[mid]['im']);
    }}
    document.querySelectorAll('.batch').forEach((batch, i) => {{
      const rows = [...batch.querySelectorAll('tr[data-mid]')];
      let n = 0;
      for (const tr of rows) {{
        const s = byMid[tr.dataset.mid] || {{}};
        if (s['cv']) n++;
      }}
      const label = document.getElementById('bp' + (i + 1));
      if (label) label.textContent = n + ' / ' + rows.length + ' 已转码';
    }});
    localStorage.setItem(KEY, JSON.stringify(state));
  }}
  for (const b of boxes) {{
    const k = b.dataset.stage + ':' + b.dataset.mid;
    b.checked = !!state[k];
    b.addEventListener('change', () => {{ state[k] = b.checked; paint(); }});
  }}
  paint();
  const search = document.getElementById('search');
  search.addEventListener('input', () => {{
    const q = search.value.trim().toLowerCase().split(/\\s+/).filter(Boolean);
    document.querySelectorAll('tr[data-mid]').forEach(tr => {{
      const text = tr.textContent.toLowerCase();
      tr.style.display = q.every(t => text.includes(t)) ? '' : 'none';
    }});
  }});
}})();
</script>
</body>
</html>"""
    out = BATCH_DIR / "batch_plan.html"
    out.write_text(doc, encoding="utf-8")
    return out


def main() -> None:
    playlist_id = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_ID
    data = json.loads((EXPORT / f"playlist_{playlist_id}.json").read_text(encoding="utf-8"))
    BATCH_DIR.mkdir(parents=True, exist_ok=True)

    batches, dupes = build_batches(data["songs"])
    for index, batch in enumerate(batches, 1):
        write_csv(batch, index)
    page = render_html(batches, dupes, data["name"], playlist_id)

    print(f"去重 {len(dupes)} 首，实际 {sum(len(b) for b in batches)} 首，分 {len(batches)} 批")
    for index, batch in enumerate(batches, 1):
        print(f"  第 {index:02d} 批：{len(batch)} 首")
    print(f"进度页：{page}")


if __name__ == "__main__":
    main()
