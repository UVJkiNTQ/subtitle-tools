"""Run with python3 -m unittest discover -s tests from encode/."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import encode


class AudioMenu(unittest.TestCase):
    def test_rate_labels(self):
        for codec, bits, rate, source, target in [
            ("aac", 0, "44100", "AAC 44.1 kHz", "FLAC 24 bit 48 kHz"),
            ("aac", 0, 48000, "AAC 48 kHz", "FLAC 24 bit 48 kHz"),
            ("flac", 16, 96000, "FLAC 16 bit 96 kHz", "FLAC 24 bit 96 kHz"),
            ("alac", 16, 88200, "ALAC 16 bit 88.2 kHz", "FLAC 24 bit 88.2 kHz"),
            ("flac", 32, 44100, "FLAC 32 bit 44.1 kHz", "FLAC 32 bit 48 kHz"),
        ]:
            with self.subTest(source=source):
                notes, (copy, convert) = encode.audio_menu(
                    dict(codec=codec, bits=bits, channels=2, sample_rate=rate))
                self.assertIn(source, notes[0])
                self.assertEqual(copy, f"复制音轨（保留 {codec.upper()}）")
                self.assertEqual(convert, f"B 站 Hi-Res（{source} → {target}）")
                self.assertEqual("SOXR" in " ".join(notes), int(rate) < 48000)

    def test_no_truncation_above_flac_limit(self):
        info = dict(codec="pcm_f64le", bits=64, sample_rate=96000)
        _, options = encode.audio_menu(info)
        self.assertEqual(options, ["复制音轨（保留 PCM_F64LE）"])
        with patch.object(encode, "probe_audio_info", return_value=info):
            self.assertEqual(encode._audio_args(dict(audio="copy", video="x")), ["-c:a", "copy"])

    def test_already_eligible(self):
        for codec in ["flac", "alac", "ape", "dts", "mlp", "mp4als", "ralf",
                      "shorten", "tak", "wavpack", "wmalossless", "pcm_s24le", "pcm_bluray"]:
            for rate, bits in [(48000, 24), (96000, 24), (192000, 32)]:
                with self.subTest(codec=codec, rate=rate, bits=bits):
                    notes, options = encode.audio_menu(dict(codec=codec, sample_rate=rate, bits=bits))
                    self.assertEqual(len(options), 1)
                    self.assertIn("已满足", notes[-1])

    def test_missing_requirements(self):
        for codec, rate, bits in [("aac", 48000, 24), ("flac", 44100, 24),
                                  ("alac", 96000, 16), ("flac", 48000, 0)]:
            info = dict(codec=codec, sample_rate=rate, bits=bits)
            with self.subTest(info=info):
                _, options = encode.audio_menu(info)
                self.assertEqual(len(options), 2)
                with patch.object(encode, "probe_audio_info", return_value=info):
                    args = encode._audio_args(dict(audio="24bit", video="x"))
                self.assertEqual("-af" in args, rate < 48000)
                self.assertEqual("soxr" in " ".join(args), rate < 48000)

    def test_bit_depth_from_probe(self):
        for raw, stored, expected in [("24", 0, 24), ("N/A", 16, 16), ("N/A", 0, 0)]:
            data = dict(codec_name="flac", sample_rate="48000", sample_fmt="s32",
                        bits_per_raw_sample=raw, bits_per_sample=stored)
            with patch.object(encode.shutil, "which", return_value="ffprobe"), \
                    patch.object(encode.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 0, stdout=json.dumps({"streams": [data]}))):
                self.assertEqual(encode.probe_audio_info("x")["bits"], expected)

    def test_copy_shows_actual_codec(self):
        for codec in encode.MP4_COPY_AUDIO_OK:
            with self.subTest(codec=codec):
                _, options = encode.audio_menu(dict(codec=codec, sample_rate=48000))
                self.assertEqual(options[0], f"复制音轨（保留 {codec.upper()}）")

    def test_fallback_and_no_audio(self):
        notes, options = encode.audio_menu(dict(codec="pcm_bluray", sample_rate=96000))
        self.assertEqual(options[0], "复制音轨（自动转码为 FLAC）")
        self.assertIn("→ FLAC 24 bit 96 kHz", options[1])
        _, unknown = encode.audio_menu(dict(codec="aac", sample_rate="N/A"))
        self.assertEqual(len(unknown), 1)
        notes, options = encode.audio_menu({})
        self.assertIn("未检测到音轨", notes[0])
        self.assertEqual(len(options), 1)
        self.assertIn("源编码未知", options[0])

    def test_menu_choices_and_output(self):
        for codec, choice, audio, ext in [
            ("aac", 1, "copy", ".mp4"),
            ("aac", 2, "24bit", ".mkv"),
            ("pcm_bluray", 1, "copy", ".mkv"),
        ]:
            info = dict(codec=codec, channels=2, sample_rate="44100")
            with self.subTest(codec=codec, choice=choice), \
                    patch.object(encode, "detect_vs_env", return_value={}), \
                    patch.object(encode, "pick", side_effect=[1, choice]), \
                    patch.object(encode, "ask", return_value="23"), \
                    patch.object(encode, "probe_audio_info", return_value=info) as probe:
                task = encode.make_task("input.mp4", "")
                probe.assert_called_once_with("input.mp4")
                self.assertEqual(task["audio"], audio)
                self.assertTrue(task["output"].endswith(ext))


class Commands(unittest.TestCase):
    def test_first_pass_skips_audio_and_mp4_gets_faststart(self):
        task = dict(video="in.mkv", audio="copy", output="out.mp4",
                    subtitle="", mode="2pass", param="6M")
        with patch.object(encode, "probe_audio_info", return_value=dict(codec="aac")) as probe:
            first = encode.build_cmd(task, passno=1, passlog="log")
            probe.assert_not_called()
            second = encode.build_cmd(task, passno=2, passlog="log")
            mkv = encode.build_cmd(dict(task, output="out.mkv"))
        self.assertNotIn("-movflags", first)
        self.assertEqual(second[-3:], ["-movflags", "+faststart", "out.mp4"])
        self.assertNotIn("-movflags", mkv)

    def test_list_files_ignores_case_and_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(os.chdir, os.getcwd())
            os.chdir(tmp)
            for name in ["b.MKV", "a.mp4", ".encode_vsfm_1.ass", "c.ASS", "notes.txt"]:
                Path(name).touch()
            Path("dir.mkv").mkdir()
            self.assertEqual(encode.list_files(encode.VIDEO_EXTS), ["a.mp4", "b.MKV"])
            self.assertEqual(encode.list_files(encode.SUB_EXTS), ["c.ASS"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
class AudioOutput(unittest.TestCase):
    def test_flac_depth_and_rate(self):
        def run(cmd):
            subprocess.run(cmd[:1] + ["-v", "error", "-nostdin"] + cmd[1:], check=True)

        with tempfile.TemporaryDirectory() as tmp:
            src = str(Path(tmp) / "input.mkv")
            output = str(Path(tmp) / "out.mkv")
            audio = str(Path(tmp) / "audio.flac")
            for rate, bits, mode in [
                (44100, 16, "24bit"), (48000, 16, "24bit"), (96000, 16, "24bit"),
                (44100, 32, "24bit"), (96000, 24, "copy"), (96000, 32, "copy"),
            ]:
                with self.subTest(rate=rate, bits=bits, mode=mode):
                    run(["ffmpeg", "-y", "-f", "lavfi", "-i", "color=s=64x64:d=0.2",
                         "-f", "lavfi", "-i", f"sine=sample_rate={rate}:duration=0.2",
                         "-c:v", "libx264", "-c:a", f"pcm_s{bits}le", src])
                    task = dict(video=src, audio=mode, output=output,
                                subtitle="", mode="crf", param="23")
                    with patch.object(encode, "log"):
                        run(encode.build_cmd(task))
                        run(encode.build_audio_extract_cmd(task, audio))
                    for path in (audio, output):
                        data = subprocess.check_output([
                            "ffprobe", "-v", "error", "-select_streams", "a:0",
                            "-show_entries", "stream=codec_name,sample_rate,bits_per_raw_sample",
                            "-of", "json", path])
                        stream = json.loads(data)["streams"][0]
                        self.assertEqual(stream["codec_name"], "flac")
                        self.assertEqual(int(stream["sample_rate"]), max(rate, 48000))
                        self.assertEqual(int(stream["bits_per_raw_sample"]), max(bits, 24))


if __name__ == "__main__":
    unittest.main()
