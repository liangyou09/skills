from decimal import Decimal
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cut_sheet
from concat_tracks import independently_decodable


class OpenGopTests(unittest.TestCase):
    def test_ts_key_packets_without_headers_use_the_original_decoder_start(self):
        executable = cut_sheet.ffmpeg_executable()
        with TemporaryDirectory() as scratch:
            folder = Path(scratch)
            master = folder / "master.mkv"
            ffmpeg = [executable, "-nostdin", "-v", "error"]
            subprocess.run(ffmpeg + [
                "-f", "lavfi", "-i", "testsrc2=s=96x64:r=12:d=4", "-c:v", "libx264",
                "-x264-params", "open-gop=1:bframes=3:b-adapt=0:scenecut=0:keyint=12:min-keyint=12",
                str(master),
            ], capture_output=True, check=True)
            subprocess.run(ffmpeg + [
                "-i", str(master), "-map", "0:v", "-c", "copy", "-f", "segment",
                "-segment_time", "1", "-reset_timestamps", "0", str(folder / "part-%d.ts"),
            ], capture_output=True, check=True)
            parts = sorted(folder.glob("part-*.ts"))
            self.assertEqual(len(parts), 4)
            self.assertEqual([independently_decodable(executable, part.as_posix(), 0, ()) for part in parts],
                             [True, False, False, False])

            manifest = folder / "split.ffconcat"
            entries = "".join(f"file {part.name}\nduration 1\n" for part in parts)
            manifest.write_text("ffconcat version 1.0\n" + entries, encoding="ascii")
            times = list(map(Decimal, ["3.5", "0.5", "1", "1.125", "1.5", "2.5", "3.5"]))
            expected = cut_sheet.sample_frames(executable, master, 0, times)
            with patch.object(cut_sheet, "frame_timeline", wraps=cut_sheet.frame_timeline) as timelines, \
                 patch.object(cut_sheet, "read_thumbnails", wraps=cut_sheet.read_thumbnails) as pictures:
                actual = cut_sheet.sample_frames(executable, manifest, 0, times)
            self.assertEqual((timelines.call_count, pictures.call_count), (1, 1))
            for time, (image, pts), (original, expected_pts) in zip(times, actual, expected):
                with self.subTest(time=time):
                    self.assertEqual(pts, expected_pts)
                    self.assertEqual(image.size, original.size)
                    self.assertTrue(image.tobytes() == original.tobytes())
