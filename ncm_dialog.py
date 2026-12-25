"""NCM 转码工具窗口：把网易云 .ncm 还原成 iPod 可导入的音频。

这个窗口只在电脑上读写文件，不枚举、不打开也不写入已连接的 iPod；
转码完成后用户可以按原有导入流程把结果传入设备。
"""

import queue
from pathlib import Path
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import diagnostics
import dialogs
import ncm
import system
import theme
from progress import Cancelled

NCM_TYPES = [("本地音频文件", "*.ncm")]


class NcmConverterDialog(tk.Toplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.withdraw()
        self.title("批量音频整理")
        self.configure(bg=theme.SURFACE)
        self.resizable(True, True)
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _: self.close())
        self.px = theme.scaler(parent)
        self.paths: list[Path] = []
        self.messages = queue.Queue()
        self.stop = Event()
        self.working = False
        self.timer = None
        self.output = tk.StringVar()
        self.overwrite = tk.BooleanVar(value=False)
        self.enrich = tk.BooleanVar(value=True)
        self.status = tk.StringVar(value="添加音频文件或文件夹后开始整理。")
        self._build()
        self.update_idletasks()
        dialogs.center_dialog(parent, self)
        self.deiconify()

    def _build(self):
        px = self.px
        body = tk.Frame(self, bg=theme.SURFACE, padx=px(20), pady=px(14))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)

        tk.Label(body, bg=theme.SURFACE, fg=theme.NAVY, font=(theme.FONT, 13, "bold"),
                 text="本地音频 → iPod 可导入格式").grid(row=0, column=0, sticky="w")
        tk.Label(body, bg=theme.SURFACE, fg=theme.FAINT, font=(theme.FONT, 9), wraplength=px(560),
                 justify="left",
                 text="无损音源（FLAC/WAV）转成 ALAC .m4a；MP3/M4A 原样保留，歌曲信息与封面一并写入。"
                      "本工具只在电脑上读写文件，不会操作已连接的 iPod。").grid(row=1, column=0, sticky="w", pady=px(4, 10))

        list_frame = tk.Frame(body, bg=theme.LINE, padx=1, pady=1)
        list_frame.grid(row=2, column=0, sticky="nsew", pady=px(0, 8))
        body.rowconfigure(2, weight=1)
        self.tree = ttk.Treeview(list_frame, columns=("file", "state"), show="headings", height=9)
        self.tree.heading("file", text="源文件")
        self.tree.heading("state", text="结果")
        self.tree.column("file", width=px(340), anchor="w")
        self.tree.column("state", width=px(200), anchor="w")
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        actions = tk.Frame(body, bg=theme.SURFACE)
        actions.grid(row=3, column=0, sticky="w", pady=px(0, 10))
        ttk.Button(actions, text="添加文件…", command=self.pick_files).pack(side="left", padx=px(0, 6))
        ttk.Button(actions, text="添加文件夹…", command=self.pick_folder).pack(side="left", padx=px(0, 6))
        ttk.Button(actions, text="移除选中", command=self.remove_selected).pack(side="left", padx=px(0, 6))
        ttk.Button(actions, text="清空", command=self.clear).pack(side="left")
        ttk.Button(actions, text="清理解密缓存…", command=self.cleanup_cache).pack(side="left", padx=px(10, 0))

        output_frame = tk.Frame(body, bg=theme.SURFACE)
        output_frame.grid(row=4, column=0, sticky="ew")
        tk.Label(output_frame, text="输出目录", bg=theme.SURFACE, fg=theme.NAVY,
                 font=(theme.FONT, 9)).pack(side="left", padx=px(0, 8))
        tk.Entry(output_frame, textvariable=self.output, font=(theme.FONT, 9),
                 bg=theme.BAR, fg=theme.NAVY, relief="flat", highlightthickness=1,
                 highlightbackground=theme.FIELD_LINE).pack(side="left", fill="x", expand=True)
        ttk.Button(output_frame, text="浏览…", command=self.pick_output).pack(side="left", padx=px(6, 0))
        ttk.Checkbutton(output_frame, text="覆盖同名文件", variable=self.overwrite).pack(side="left", padx=px(10, 0))

        options = tk.Frame(body, bg=theme.SURFACE)
        options.grid(row=5, column=0, sticky="w")
        ttk.Checkbutton(options, text="补全音轨号（联网查歌曲信息，失败自动跳过）",
                        variable=self.enrich).pack(side="left")

        footer = tk.Frame(self, bg=theme.BAR, padx=px(20), pady=px(10))
        footer.pack(fill="x")
        tk.Label(footer, textvariable=self.status, bg=theme.BAR, fg=theme.NAVY,
                 font=(theme.FONT, 9), anchor="w").pack(fill="x")
        self.progress = ttk.Progressbar(footer, mode="determinate", maximum=1)
        self.progress.pack(fill="x", pady=px(6, 8))
        buttons = tk.Frame(footer, bg=theme.BAR)
        buttons.pack(fill="x")
        self.folder_button = ttk.Button(buttons, text="打开输出目录", command=self.open_output)
        self.folder_button.pack(side="left")
        ttk.Button(buttons, text="关闭", command=self.close).pack(side="right")
        self.cancel_button = ttk.Button(buttons, text="取消", command=self.cancel, state="disabled")
        self.cancel_button.pack(side="right", padx=px(0, 6))
        self.start_button = ttk.Button(buttons, text="开始转码", command=self.start)
        self.start_button.pack(side="right", padx=px(0, 6))

    def _remember_output(self, path):
        if not self.output.get():
            self.output.set(str(path.parent / "音频整理"))

    def _add(self, paths):
        added = 0
        existing = {p for p in self.paths}
        for raw in paths:
            path = Path(raw)
            if path.is_dir():
                def walk_error(exc):
                    diagnostics.log.warning("扫描 NCM 文件夹失败：%s", exc)
                for directory, subdirs, files in path.walk(on_error=walk_error):
                    subdirs[:] = sorted((d for d in subdirs if d not in system.JUNK_DIRS
                                         and not (directory / d).is_junction()), key=str.casefold)
                    for name in sorted(files, key=str.casefold):
                        if Path(name).suffix.lower() == ".ncm":
                            added += self._add_one(directory / name, existing)
            elif path.suffix.lower() == ".ncm" and path.is_file():
                added += self._add_one(path, existing)
        if added:
            self.status.set(f"已添加 {added} 个文件，共 {len(self.paths)} 个。")
        elif paths:
            messagebox.showinfo("添加文件", "没有找到可处理的音频文件。", parent=self)

    def _add_one(self, path, existing):
        path = path.resolve()
        if path in existing:
            return 0
        existing.add(path)
        self.paths.append(path)
        self.tree.insert("", "end", values=(path.name, "待转码"))
        if len(self.paths) == 1:
            self._remember_output(path)
        return 1

    def cleanup_cache(self):
        if self.working:
            return
        count, size = ncm.cleanup_cache(30)
        messagebox.showinfo("清理解密缓存",
                            f"已清理 {count} 个超过 30 天未使用的缓存文件，释放 {size / 1024 / 1024:.1f} MB。",
                            parent=self)

    def pick_files(self):
        self._add(filedialog.askopenfilenames(parent=self, title="选择音频文件", filetypes=NCM_TYPES))

    def pick_folder(self):
        folder = filedialog.askdirectory(parent=self, title="选择包含音频文件的文件夹（含子文件夹）", mustexist=True)
        if folder:
            self._add([folder])

    def pick_output(self):
        folder = filedialog.askdirectory(parent=self, title="选择转码结果的保存目录", mustexist=False)
        if folder:
            self.output.set(folder)

    def open_output(self):
        folder = Path(self.output.get().strip()).expanduser() if self.output.get().strip() else None
        if folder is None or not folder.is_dir():
            messagebox.showinfo("输出目录", "请先选择一个已存在的输出目录。", parent=self)
            return
        system.open_folder(folder)

    def remove_selected(self):
        items = self.tree.selection()
        if not items or self.working:
            return
        for item in items:
            index = self.tree.index(item)
            self.tree.delete(item)
            self.paths.pop(index)
        self.status.set(f"剩余 {len(self.paths)} 个文件。")

    def clear(self):
        if self.working:
            return
        self.paths.clear()
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.status.set("添加音频文件或文件夹后开始整理。")

    def start(self):
        if self.working:
            return
        if not self.paths:
            messagebox.showinfo("开始转码", "请先添加音频文件。", parent=self)
            return
        folder = Path(self.output.get().strip()).expanduser() if self.output.get().strip() else None
        if folder is None:
            messagebox.showinfo("输出目录", "请选择转码结果的保存目录。", parent=self)
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("输出目录", f"无法创建输出目录：{exc}", parent=self)
            return
        self.working = True
        self.stop.clear()
        self.start_button.state(["disabled"])
        self.cancel_button.state(["!disabled"])
        self.progress.configure(maximum=len(self.paths), value=0)

        def worker():
            ok = failed = 0
            numbers = {}
            enrich = self.enrich.get()
            if enrich:
                self.messages.put(("status", "正在补全歌曲音轨号…"))
                try:
                    ids = [ncm.parse_ncm(path).track.music_id for path in self.paths]
                    numbers = ncm._numbers_cache([ncm.NcmTrack(music_id=value) for value in ids if value])
                except Exception as exc:  # noqa: BLE001 — 补全失败不影响转码
                    diagnostics.log.warning("补全音轨号失败，按无音轨号继续：%s", exc)
            for index, path in enumerate(self.paths, 1):
                if self.stop.is_set():
                    break
                def report(text, index=index):
                    self.messages.put(("progress", index, str(text)))
                try:
                    result = ncm.convert_for_ipod(path, folder, overwrite=self.overwrite.get(),
                                                  report=report, cancelled=self.stop.is_set,
                                                  enrich=enrich, numbers=numbers)
                    self.messages.put(("item", index, f"完成 → {result.name}"))
                    ok += 1
                except Cancelled:
                    self.messages.put(("item", index, "已取消"))
                    break
                except Exception as exc:  # noqa: BLE001 — 单曲失败不影响其余文件
                    failed += 1
                    diagnostics.log.warning("NCM 转码失败：%s（%s）", path.name, exc)
                    self.messages.put(("item", index, f"失败：{diagnostics.friendly_error(exc)}"))
            self.messages.put(("done", ok, failed))

        Thread(target=worker, daemon=True).start()
        self.timer = self.after(60, self.poll)

    def poll(self):
        self.timer = None
        try:
            while True:
                kind, *data = self.messages.get_nowait()
                if kind == "progress":
                    index, text = data
                    self.status.set(f"[{index}/{len(self.paths)}] {text}")
                elif kind == "status":
                    self.status.set(str(data[0]))
                elif kind == "item":
                    index, text = data
                    children = self.tree.get_children()
                    if index - 1 < len(children):
                        self.tree.set(children[index - 1], "state", text)
                    self.progress["value"] = index
                elif kind == "done":
                    ok, failed = data
                    self._finish(ok, failed)
                    return
        except queue.Empty:
            self.timer = self.after(60, self.poll)

    def _finish(self, ok, failed):
        self.working = False
        self.stop.clear()
        self.start_button.state(["!disabled"])
        self.cancel_button.state(["disabled"])
        summary = f"转码完成：成功 {ok} 个，失败 {failed} 个。"
        self.status.set(summary)
        diagnostics.log.info("NCM 批量转码：%s", summary)
        messagebox.showinfo("批量音频整理", summary, parent=self)

    def cancel(self):
        if self.working:
            self.stop.set()
            self.status.set("正在取消…")

    def close(self):
        if self.working:
            if not messagebox.askokcancel("正在转码", "转码尚未结束，取消并关闭窗口？", parent=self):
                return
            self.stop.set()
        if self.timer is not None:
            self.after_cancel(self.timer)
        self.destroy()
