import gc
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import system
import app


class AppMiscUiTests(unittest.TestCase):
    """UI checks that remain after the update/feedback features were removed."""
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()
        window = self.window = app.TkinterDnD.Tk()
        def cleanup():
            try:
                for timer in window.tk.call("after", "info"):
                    try:
                        window.after_cancel(timer)
                    except (TypeError, app.tk.TclError):
                        window.tk.call("after", "cancel", timer)
            except Exception:
                pass
            if window.winfo_exists():
                window.destroy()
            gc.collect()
        self.addCleanup(cleanup)
        window.geometry("1100x700+28000+28000")
        self.ui = app.App(window)

    def settle(self, until=lambda: True):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            self.window.update()
            if not self.ui.busy and until():
                self.window.update()
                return
            time.sleep(0.01)
        self.fail("GUI operation timed out")

    def test_no_update_or_feedback_links_in_the_footer(self):
        ui = self.ui
        self.window.update()
        for name in ("support_link", "github_link", "feedback_link", "version_link", "update_dot"):
            self.assertFalse(hasattr(ui, name), name)

    def test_a_failed_operation_is_remembered_in_the_log(self):
        import diagnostics
        diagnostics.reset()
        self.addCleanup(diagnostics.reset)
        with patch.object(app.messagebox, "showerror") as shown:
            self.ui._work("测试操作", lambda report: 1 / 0, lambda result: None)
            self.settle(lambda: shown.called)
        text = shown.call_args.args[1]
        self.assertIn("division by zero", text)
        self.assertIn("运行日志", text)
        report = diagnostics.report()
        self.assertIn("division by zero", report)
        self.assertIn("ZeroDivisionError", report)

    @unittest.skipIf(system.MAC, "macOS 使用内置编码器，菜单只显示说明")
    def test_apple_encoder_menu_leaves_a_final_status_in_every_outcome(self):
        ui, enc = self.ui, app.encoders
        def run(probe, yes, installed=None):
            def install(report):
                report("正在提取 Apple 编码器组件…")
                return installed
            with patch.object(enc, "refresh"), \
                    patch.object(enc, "apple_version", return_value=probe[0]), \
                    patch.object(enc, "apple_source", return_value=probe[1]), \
                    patch.object(enc, "remove_apple") as removed, \
                    patch.object(enc, "install_apple", side_effect=install), \
                    patch.object(app.messagebox, "askyesno", return_value=yes), \
                    patch.object(app.messagebox, "showinfo") as info:
                ui.apple_encoders()
                self.settle(lambda: "正在" not in ui.status.get())
            return ui.status.get(), removed.called, info.called
        self.assertEqual(run((None, None), True, "CoreAudioToolbox 7.10.9.0"),
                         ("Apple 编码器已启用（CoreAudioToolbox 7.10.9.0）。", False, True))
        self.assertEqual(run((None, None), False)[0], "Apple 编码器未启用。")
        self.assertEqual(run(("CoreAudioToolbox 7.10.9.0", "qtfiles"), False),
                         ("Apple 编码器已启用（CoreAudioToolbox 7.10.9.0）。", False, False))
        self.assertEqual(run(("CoreAudioToolbox 7.10.9.0", "qtfiles"), True), ("已移除 Apple 编码器组件。", True, False))
        self.assertIn("来自已安装的 iTunes", run(("CoreAudioToolbox 7.10.9.0", "itunes"), False)[0])

    @unittest.skipUnless(system.MAC, "只覆盖 macOS 的内置编码器说明")
    def test_apple_encoder_menu_on_mac_shows_the_builtin_encoder_note(self):
        with patch.object(app.messagebox, "showinfo") as info:
            self.ui.apple_encoders()
        self.assertIn("内置的 Apple 编码器", info.call_args.args[1])

    def test_line_wrapping_keeps_chinese_and_words_together(self):
        def measure(text):
            return sum(2 if ord(c) > 0x2E80 else 1 for c in text)
        wrap = app.theme.wrap_lines
        self.assertEqual(wrap("· 支持 iPod nano 第 3 代和第 4 代（尚未真机验证）：见 README。", measure, 20).split("\n"),
                         ["· 支持 iPod nano 第", "  3 代和第 4 代（尚", "  未真机验证）：见", "  README。"])
        self.assertEqual(wrap("开发时没有真机，依据来自 iOpenPod 的机型资料。", measure, 20).split("\n"),
                         ["开发时没有真机，依据", "来自 iOpenPod 的机型", "资料。"])
        self.assertEqual(wrap("  · 二级 ClassicDropSetup-v1.5.2.exe 安装包", measure, 20).split("\n"),
                         ["  · 二级", "    ClassicDropSetup-v1.5.2.exe", "    安装包"])
        self.assertEqual(wrap("一行\n\n两行", measure, 20), "一行\n\n两行")


if __name__ == "__main__":
    unittest.main()
