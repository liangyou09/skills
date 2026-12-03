from fractions import Fraction
import math
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from PIL import ImageChops

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cut_sheet


class ConcatRotationTests(unittest.TestCase):
    def test_virtual_tracks_keep_their_display_matrices_across_cuts(self):
        exe = cut_sheet.ffmpeg_executable()
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            plain = folder / "plain.mp4"
            subprocess.run([exe, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=s=96x64:r=4:d=1", *(["-map", "0:v"] * 4),
                            "-c:v", "libx264", "-bf", "0", "-movflags", "faststart", str(plain)],
                           capture_output=True, check=True)
            # Set different track matrices directly so older FFmpeg builds can
            # exercise mirrors as well as quarter-turns without -display_rotation.
            marked = folder / "marked.mp4"
            data = bytearray(plain.read_bytes())
            pos = 0
            angle = math.radians(31)
            matrices = [(0, -1, 1, 0), (-1, 0, 0, 1), (-1, 0, 0, -1),
                        (math.cos(angle), -math.sin(angle), math.sin(angle), math.cos(angle))]
            for matrix in matrices:
                pos = data.index(b"tkhd", pos) + 4
                offset = pos + (52 if data[pos] else 40)
                a, b, c, d = (round(value * 65536) for value in matrix)
                struct.pack_into(">9i", data, offset, a, b, 0, c, d, 0, 0, 0, 1 << 30)
            marked.write_bytes(data)
            sei = folder / "frames.mp4"
            subprocess.run([exe, "-nostdin", "-v", "error", "-i", str(plain), "-map", "0:v",
                            "-c:v", "copy", "-bsf:v:0", "h264_metadata=display_orientation=insert:rotate=90",
                            str(sei)], capture_output=True, check=True)
            times = [Fraction(1, 4), Fraction(5, 4)]
            requests = [cut_sheet.FrameRequest(i, t, t, None) for i, t in enumerate(times)]
            playlist = folder / "shots.ffconcat"
            cases = [(plain, marked, range(4)), (marked, plain, range(4)), (plain, sei, (0,))]
            for first, second, tracks in cases:
                playlist.write_text(f"ffconcat version 1.0\nfile {first.name}\nfile {second.name}\n", encoding="ascii")
                for track in tracks:
                    with self.subTest(first=first.name, second=second.name, track=track):
                        # Run FFmpeg on the real concat input, retaining its native autorotation.
                        native = [None] * len(times)
                        source = [exe, "-nostdin", "-hide_banner", "-copyts", "-i", playlist.as_posix()]
                        cut_sheet.sample_source(source, requests, track, None, times, native)
                        actual = cut_sheet.sample_frames(exe, playlist, track, times)
                        for (image, pts), (expected, native_pts) in zip(actual, native):
                            self.assertEqual(pts, native_pts)
                            self.assertEqual(image.size, expected.size)
                            self.assertIsNone(ImageChops.difference(image, expected).getbbox())
