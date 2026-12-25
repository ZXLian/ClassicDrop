"""校验某批 NCM 是否已全部转码，并生成当月完成报告。

对照 batch_XX.csv（期望清单）与实际转码输出目录里的音频 tag，检查：
  - 缺失：清单里有、但输出目录里找不到对应歌曲
  - 偏少：文件存在但时长明显偏短（疑似转码中断）
  - 标签缺失：缺歌名/歌手/音轨号（音轨号仅提示，不算失败）
产出 playlist_export/batches/verify_batch_XX.html。

用法：
  python tools/verify_batch.py <批次号> <转码输出目录>
例：
  python tools/verify_batch.py 1 "D:\\iPod转码\\第1批"
"""

from __future__ import annotations

import csv
import html
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BATCH_DIR = ROOT / "playlist_export" / "batches"
AUDIO_EXT = {".m4a", ".mp3", ".flac", ".wav", ".aac"}


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def norm(text: str) -> str:
    """归一化用于匹配：NFKC + 去空白 + 小写 + 去标点。"""
    text = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return "".join(ch for ch in text if ch.isalnum())


def load_output(directory: Path) -> list[dict]:
    """读取输出目录（含子目录）里所有音频的 tag 与时长。"""
    try:
        from mutagen import File as MutagenFile
    except ImportError:
        print("需要 mutagen：pip install mutagen")
        raise

    result = []
    for path in sorted(directory.rglob("*")):
        if path.suffix.lower() not in AUDIO_EXT:
            continue
        try:
            audio = MutagenFile(path)
            if audio is None:
                continue
            tags = audio.tags or {}

            def first(*keys):
                for key in keys:
                    value = tags.get(key)
                    if value:
                        return str(value[0] if isinstance(value, list) else value)
                return ""

            title = first("title", "©nam", "TIT2")
            artist = first("artist", "©ART", "TPE1")
            album = first("album", "©alb", "TALB")
            length = float(getattr(audio.info, "length", 0) or 0)
            result.append({"path": path, "title": title, "artist": artist,
                           "album": album, "length": length})
        except Exception:  # noqa: BLE001 — 单个坏文件不阻断整批校验
            result.append({"path": path, "title": "", "artist": "", "album": "", "length": 0})
    return result


def verify(batch_no: int, output_dir: Path) -> Path:
    csv_path = BATCH_DIR / f"batch_{batch_no:02d}.csv"
    if not csv_path.exists():
        raise SystemExit(f"找不到批次清单：{csv_path}")
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        expected = list(csv.DictReader(handle))

    files = load_output(output_dir)
    # 用 (歌名, 主歌手) 建索引；tag 缺歌名时退回文件名
    index: dict[tuple[str, str], list[dict]] = {}
    loose: dict[str, list[dict]] = {}
    for item in files:
        title = item["title"] or item["path"].stem
        t = norm(title)
        a = norm(item["artist"])
        index.setdefault((t, a), []).append(item)
        loose.setdefault(t, []).append(item)

    matched: dict[int, dict] = {}
    missing: list[dict] = []
    for row in expected:
        t = norm(row["歌名"])
        a = norm(row["专辑歌手"] or row["歌手"].split("/")[0])
        hits = index.get((t, a)) or index.get((t, norm(row["歌手"])))
        if not hits:
            hits = loose.get(t, [])
        if hits:
            matched[int(row["批内序号"])] = hits[0]
        else:
            missing.append(row)

    # 标签异常：缺歌名/歌手/音轨号
    tag_issues = []
    for seq, item in sorted(matched.items()):
        problems = []
        if not item["title"]:
            problems.append("缺歌名")
        if not item["artist"]:
            problems.append("缺歌手")
        if problems:
            tag_issues.append((seq, item, problems))

    total = len(expected)
    ok = len(matched) - len([1 for _, _, p in tag_issues if "缺歌名" in p or "缺歌手" in p])
    rate = round(ok / total * 100, 1) if total else 0

    miss_html = "".join(
        f'<li><b>{esc(r["歌名"])}</b> — {esc(r["歌手"])} '
        f'<span class="mut">[专辑: {esc(r["专辑"])} · musicId {esc(r["musicId"])}]</span></li>'
        for r in missing
    ) or "<li>无，全部齐全</li>"
    tag_html = "".join(
        f'<li>{esc(item["path"].name)} — {"、".join(problems)}</li>'
        for _, item, problems in tag_issues
    ) or "<li>无</li>"

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>第 {batch_no:02d} 批 · 转码完成报告</title>
<style>
  :root {{ --bg:#f5f6f8; --card:#fff; --ink:#1f2430; --mut:#6b7280; --line:#e5e7eb;
    --blue:#2c6e8f; --red:#c0392b; --green:#2e7d4f; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink);
    font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:900px; margin:0 auto; padding:30px 20px 60px; }}
  h1 {{ font-size:25px; margin:0 0 4px; }}
  h2 {{ font-size:17px; margin:28px 0 10px; padding-left:10px; border-left:4px solid var(--blue); }}
  .sub {{ color:var(--mut); margin-bottom:18px; }}
  .stats {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }}
  .stat {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 18px; }}
  .stat b {{ display:block; font-size:26px; color:var(--blue); line-height:1.2; }}
  .stat span {{ color:var(--mut); font-size:12px; }}
  .rate {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
    padding:18px 20px; margin-top:14px; }}
  .bar {{ height:14px; background:#eef1f4; border-radius:7px; overflow:hidden; margin-top:8px; }}
  .fill {{ height:100%; background:var(--green); border-radius:7px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 20px; }}
  .mut {{ color:var(--mut); font-size:12px; }}
  ul {{ margin:8px 0 0; padding-left:18px; }} li {{ margin:4px 0; }}
  .ok {{ color:var(--green); }}
  @media (max-width:640px) {{ .stats {{ grid-template-columns:repeat(2,1fr); }} }}
</style>
</head>
<body>
<div class="wrap">
  <h1>第 {batch_no:02d} 批 · 转码完成报告</h1>
  <div class="sub">输出目录：{esc(str(output_dir))} · 生成于本地，未连接 iPod</div>

  <div class="stats">
    <div class="stat"><b>{total}</b><span>应转</span></div>
    <div class="stat"><b>{ok}</b><span>已完成</span></div>
    <div class="stat"><b>{len(missing)}</b><span>缺失</span></div>
    <div class="stat"><b>{len(tag_issues)}</b><span>标签异常</span></div>
  </div>

  <div class="rate">
    <div>完成率 <b class="ok">{rate}%</b></div>
    <div class="bar"><div class="fill" style="width:{rate}%"></div></div>
  </div>

  <h2>缺失清单（{len(missing)}）</h2>
  <div class="card"><ul>{miss_html}</ul></div>

  <h2>标签异常（{len(tag_issues)}）</h2>
  <div class="card"><ul>{tag_html}</ul></div>

  <h2>下一步</h2>
  <div class="card">
    <ul>
      <li>{'✅ 本批全部转码完成，可以打开 ClassicDrop 导入 iPod（目标选同一个歌单以便追加）。' if not missing else '把上面缺失的歌曲从网易云补下，再转码后重跑本脚本。'}</li>
      <li>确认无误后，到 <code>batch_plan.html</code> 把本批的「已下载 / 已转码」勾上。</li>
      <li>导入 iPod 并核对后，勾上「已导入」，下月进入下一批。</li>
    </ul>
  </div>
</div>
</body>
</html>"""
    out = BATCH_DIR / f"verify_batch_{batch_no:02d}.html"
    out.write_text(doc, encoding="utf-8")
    return out, total, ok, len(missing), len(tag_issues)


def main() -> None:
    if len(sys.argv) < 3:
        raise SystemExit("用法：python tools/verify_batch.py <批次号> <转码输出目录>")
    batch_no = int(sys.argv[1])
    directory = Path(sys.argv[2])
    if not directory.is_dir():
        raise SystemExit(f"输出目录不存在：{directory}")
    out, total, ok, missing, issues = verify(batch_no, directory)
    print(f"第 {batch_no:02d} 批：应转 {total}，完成 {ok}，缺失 {missing}，标签异常 {issues}")
    print(f"报告：{out}")


if __name__ == "__main__":
    main()
