"""Run with /usr/bin/python3 tests/test_encode_preflight.py from the project."""
import base64
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import encode


class Effects(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.sub = Path("subs")
        self.sub.mkdir()
        self.png = self.sub / "测试 图(1).png"
        Image.new("RGB", (6, 4), "red").save(self.png)

    def check(self, tags, *, header="", renderer="vsfm"):
        ass = self.sub / "test.ass"
        ass.write_text(header + "\n[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,X,,0,0,0,,{"
                       + tags + "}a,b\n", encoding="utf-8-sig")
        return encode.inspect_ass_subtitle(str(ass), renderer)

    def test_all_layers_and_cache(self):
        tags = "".join(fr"\{i}img({self.png.name},0,0,20)" for i in range(1, 8))
        with patch.object(encode, "_check_png", wraps=encode._check_png) as decode:
            result = self.check(tags)
            self.assertEqual(decode.call_count, 1)
        self.assertEqual(result[0][0], "info")
        self.assertIn("6×4", result[0][1])
        for i in range(1, 8):
            self.assertIn(fr"\{i}img", result[0][1])

    def test_absolute_and_fallback(self):
        self.assertEqual(self.check(fr"\5img({self.png.absolute()})")[0][0], "info")
        if not shutil.which("ffmpeg"):
            self.skipTest("FFmpeg fallback requires ffmpeg")
        with patch.dict(sys.modules, {"PIL": None}):
            self.assertEqual(self.check(fr"\6img({self.png.name})")[0][0], "info")

    def test_unusable(self):
        for file, data in [("empty.png", b""), ("short.png", self.png.read_bytes()[:32]),
                           ("wrong.png", b"not png")]:
            (self.sub / file).write_bytes(data)
        (self.sub / "folder").mkdir()
        (self.sub / "broken").symlink_to("missing")
        os.mkfifo(self.sub / "pipe")
        Image.new("RGBA", (2, 2)).save(self.sub / "blank.png")
        for ref in ["missing", "empty.png", "short.png", "wrong.png", "folder", "pipe",
                    "broken", "blank.png", r"C:\temp\a.png", r"dir\a.png",
                    '"quoted.png"', "~/a.png", "https://example.invalid/a.png"]:
            with self.subTest(ref=ref):
                result = self.check(fr"\7img({ref})")
                self.assertEqual(result[0][0], "warn")
                self.assertIn("第 3 行", result[0][1])

    def test_shadow(self):
        Path(self.png.name).write_bytes(self.png.read_bytes())
        self.assertIn("遮蔽", self.check(fr"\1img({self.png.name})")[0][1])
        self.png.unlink()
        self.assertIn("仅在工作目录", self.check(fr"\1img({self.png.name})")[0][1])

    def test_ignored(self):
        self.assertEqual(self.check(r"\clip(m 0 0 l 1 2)\path(m 1 1 l 3 4)\imgscale(2)",
            header=r"""[Script Info]
Title: \6img(bad.png)
[Events]
Comment: 0,0,1,X,,0,0,0,,{\4img(bad.png)\1vc&HFF&}
Dialogue: 0,0,1,X,,0,0,0,,example \1img(foo.png)"""), [])

    def test_malformed(self):
        for tag in [r"\0img(x)", r"\8img(x)", r"\1IMG(x)", r"\img(x)",
                    r"\2img()", r"\3img(a.png", r"\4img", r"\6img(a,b.png)"]:
            with self.subTest(tag=tag):
                self.assertEqual(self.check(tag)[0][0], "warn")

    def test_animation_and_libass(self):
        self.assertIn("动画", self.check(fr"\t(0,500,\1img({self.png.name}))")[0][1])
        self.assertIn("libass", self.check(fr"\glow4\3img({self.png.name})", renderer="libass")[0][1])

    def test_libass_never_probes_images(self):
        with patch.object(encode, "_check_image_ref") as check_ref, \
                patch.object(encode, "_embedded_images") as images:
            result = self.check(r"\1img(C:\fnfolder\missing.png)\3vc&HFF&\path(mask.png)\2IMG()",
                                renderer="libass")
            check_ref.assert_not_called()
            images.assert_not_called()
        self.assertEqual(len(result), 1)
        level, message = result[0]
        self.assertEqual(level, "warn")
        headline, original = message.splitlines()
        for tag in [r"\1img", r"\3vc", r"\path", r"\2IMG"]:
            self.assertIn(tag, headline)
        self.assertIn("libass", headline)
        self.assertIn("第 3 行", headline)
        self.assertIn("Dialogue:", original)
        self.assertIn("missing.png", original)

    def test_all_occurrences(self):
        header = ("[Events]\n" +
                  r"Dialogue: 0,0,1,X,,0,0,0,,{\1img(missing.png)}第一行" + "\n" +
                  r"Comment: 0,0,1,X,,0,0,0,,{\1img(missing.png)}注释")
        for renderer in ("vsfm", "libass"):
            with patch.object(encode, "_check_image_ref", wraps=encode._check_image_ref) as probe:
                result = self.check(r"\1img(missing.png)", header=header, renderer=renderer)
                self.assertEqual(probe.call_count, int(renderer == "vsfm"))
            self.assertEqual(len(result), 2)
            for (level, message), no in zip(result, [2, 5]):
                self.assertEqual(level, "warn")
                self.assertIn(f"第 {no} 行", message)
                self.assertTrue(message.endswith((self.sub / "test.ass").read_text("utf-8-sig").splitlines()[no-1]))

    def test_partial_embedded_and_system_fonts(self):
        header = """[Fonts]
fontname: Missing.ttf
!!!!

[V4+ Styles]
Format: Fontname, Name, Fontsize
Style: @Embedded,One,12
Style: Missing,Two,12
Style: System,Three,12"""
        def names(tool, *args):
            if tool == "fc-list":
                return {"system"}
            self.assertEqual(tool, "fc-scan")
            self.assertEqual(Path(args[-1]).read_bytes(), b"\0\0\0")
            return {"embedded"}
        for renderer in ("vsfm", "libass"):
            with patch.object(encode, "_font_names", side_effect=names):
                result = self.check(r"\fnEMBEDDED\fnMissing\fn@Other", header=header, renderer=renderer)
            self.assertEqual(len(result), 3)
            self.assertIn("第 8 行", result[0][1])
            self.assertIn("Style: Missing,Two,12", result[0][1])
            for level, message in result[1:]:
                self.assertEqual(level, "warn")
                self.assertIn("第 11 行", message)
                self.assertIn(r"Dialogue:", message)

    def test_empty_and_broken_fonts(self):
        with patch.object(encode, "_font_names", return_value={"system"}):
            for renderer in ("vsfm", "libass"):
                result = self.check(r"\fnAbsent", header="[Fonts]", renderer=renderer)
                self.assertIn("缺少字体", result[0][1])
                result = self.check(r"\fnAbsent", header="[Fonts]\nfontname: Absent.ttf\n!",
                                    renderer=renderer)
                self.assertEqual(len(result), 2)
                self.assertIn("第 2 行", result[0][1])
                self.assertIn("fontname: Absent.ttf", result[0][1])
                self.assertIn("缺少字体", result[1][1])

    def test_unavailable_fontconfig(self):
        with patch.object(encode, "_font_names", side_effect=FileNotFoundError("fc-list")):
            result = self.check(r"\fnSomeFont")
        self.assertIn("无法核验系统字体", result[0][1])
        self.assertIn("Dialogue:", result[0][1])

    def test_warning_details(self):
        messages = [f"第 {i} 行 样式\n    Style: test{i}" for i in range(10)]
        with patch.object(encode, "pick", side_effect=[2, 0]), \
                patch.object(encode.subprocess, "run") as pager:
            self.assertFalse(encode._confirm_warnings(messages))
            for message in messages:
                self.assertIn(message, pager.call_args.kwargs["input"])

    def test_encoding_and_safe_output(self):
        ass = self.sub / "broken.ass"
        for bom in (b"", b"\xef\xbb\xbf"):
            ass.write_bytes(bom + b"[Events]\r\nDialogue: 0,0,1,X,,0,0,0,,bad\xff\x1b[2J\n")
            result = encode.inspect_ass_subtitle(str(ass))
            self.assertEqual(len(result), 1)
            self.assertIn("第 2 行", result[0][1])
            self.assertIn("Dialogue:", result[0][1])
            self.assertNotIn("\x1b", result[0][1])

    def test_graphics(self):
        tr = bytes.maketrans(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/",
                             bytes(range(33, 97)))
        data = base64.b64encode(self.png.read_bytes()).rstrip(b"=").translate(tr).decode()
        header = "[Graphics]\nfilename: a.png\n"
        self.assertIn("内嵌 PNG", self.check(r"\4img(a.png)", header=header + data)[0][1])
        self.assertEqual(self.check(r"\4img(a.png)", header=header + "bad")[0][0], "warn")

    def test_invalid_file_tags(self):
        for tag in [r"\fnC:\font.ttf", r"\fnfont.otf", r"\clip(mask.png)", r"\path(mask.svg)"]:
            with self.subTest(tag=tag):
                self.assertEqual(self.check(tag)[0][0], "warn")
        result = self.check(fr"\2img(C:\work\{self.png.name})")
        self.assertIn("字幕目录已有", result[0][1])

    def test_check_cli(self):
        self.check(fr"\5img({self.png.name})")
        with patch.object(encode, "detect_vs_env", return_value={"available": True}):
            os.chdir(self.sub)
            self.assertEqual(encode.check_subtitles([]), 0)
            Path(self.png.name).unlink()
            self.assertEqual(encode.check_subtitles(["test.ass"]), 1)

    def test_queue(self):
        issues = self.check(r"\1img(missing.png)")
        task = dict(subtitle=str(self.sub / "test.ass"), renderer="vsfm", accepted_warnings=[])
        with patch.object(encode, "_encode_one_vsfm", return_value=0) as run:
            self.assertEqual(encode.encode_one(task), 1)
            run.assert_not_called()
            task["accepted_warnings"] = [issues[0][1]]
            self.assertEqual(encode.encode_one(task), 0)
            run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
