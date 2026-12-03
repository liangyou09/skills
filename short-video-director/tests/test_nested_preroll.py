"""A nested scene must feed the same reference pictures as its physical cuts."""
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cut_sheet
import concat_edits


class NestedPrerollTests(unittest.TestCase):
    def assert_matches_native(self, ffmpeg, episode, times):
        requests = [cut_sheet.FrameRequest(i, t, t, None) for i, t in enumerate(times)]
        native = [None] * len(times)
        source = [ffmpeg, "-nostdin", "-v", "error", "-copyts", "-segment_time_metadata", "1",
                  "-i", episode.as_posix()]
        cut_sheet.sample_source(source, requests, 0, None, times, native, "select=concatdec_select,")
        actual = cut_sheet.sample_frames(ffmpeg, episode, 0, times)
        self.assertEqual([pts for _, pts in actual], [pts for _, pts in native])
        for (image, _), (reference, _) in zip(actual, native):
            self.assertTrue(image.tobytes() == reference.tobytes())

    def test_nested_dependent_packets_round_at_each_layer(self):
        ffmpeg = cut_sheet.ffmpeg_executable()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            command = [ffmpeg, "-nostdin", "-v", "error"]
            subprocess.run(command + [
                "-f", "lavfi", "-i", "testsrc2=s=64x48:r=24000/1001:d=2.5", "-c:v", "libx264", "-bf", "0",
                "-x264-params", "scenecut=0:keyint=80:min-keyint=80", "master.mkv",
            ], cwd=root, capture_output=True, check=True)
            subprocess.run(command + [
                "-i", "master.mkv", "-c", "copy", "-f", "segment", "-segment_time", "0.625625",
                "-break_non_keyframes", "1", "-reset_timestamps", "1", "part-%d.mkv",
            ], cwd=root, capture_output=True, check=True)
            # Fifteen frames occupy 625.625 ms; two levels each round this to 626 ms.
            times = [Fraction(t) for t in ("1.292", "1.293", "1.334", "1.335", "1.376", "1.377")]
            episode = root / "episode.ffconcat"
            for streams in ("", "stream\nexact_stream_id 0\n"):
                with self.subTest(streams=streams):
                    header = "ffconcat version 1.0\n" + streams
                    (root / "scene.ffconcat").write_text(header + "".join(
                        f"file part-{i}.mkv\nduration 0.625625\n" for i in range(3)), encoding="ascii")
                    episode.write_text(header + "file part-0.mkv\nduration 0.625625\nfile scene.ffconcat\n",
                                       encoding="ascii")
                    self.assert_matches_native(ffmpeg, episode, times)

            # Physical files in an unchanged schedule keep their own natural start,
            # even if that start is nonzero. A long declared prefix needs no clock probes.
            subprocess.run(command + ["-copyts", "-itsoffset", "2", "-i", "part-0.mkv", "-c", "copy", "intro.mkv"],
                           cwd=root, capture_output=True, check=True)
            header = "ffconcat version 1.0\n"
            # A physical first frame at 2s shifts to .625s when its negative
            # offset is exactly halfway between ticks. The containing scene then
            # shifts it to 2.625s, although the logical inner cut is at 2.6255s.
            for following in ("part-0.mkv", "part-1.mkv"):
                with self.subTest(half_tick_lookahead=following):
                    (root / "scene.ffconcat").write_text(header + "file intro.mkv\nduration 0.6255\n"
                        f"file intro.mkv\nduration 0.625625\nfile {following}\nduration 0.625625\n",
                        encoding="ascii")
                    episode.write_text(header + "file part-0.mkv\nduration 2\nfile scene.ffconcat\n",
                                       encoding="ascii")
                    self.assert_matches_native(ffmpeg, episode, list(map(Fraction, ("2.6255", "2.665", "2.666",
                                                                                     "2.667", "2.708"))))
                    # The rounded incoming PTS cannot make its picture visible before the edit.
                    outgoing = cut_sheet.sample_frames(ffmpeg, episode, 0, [Fraction("2.62525")])[0]
                    self.assertEqual(outgoing[1], Fraction("2.584"))
            intros = [root / f"intro-{i}.mkv" for i in range(36)]
            for path in intros:
                shutil.copyfile(root / "intro.mkv", path)
            (root / "scene.ffconcat").write_text(header + "".join(
                f"file {path.name}\nduration 0.625625\n" for path in intros), encoding="ascii")
            for pad in ("0", "1", "0.6254", "0.625625"):
                with self.subTest(lead=pad):
                    lead = f"file part-0.mkv\nduration {pad}\n" if Fraction(pad) else ""
                    episode.write_text(header + lead + "file scene.ffconcat\nduration 22.5225\n"
                                       "file part-0.mkv\nduration 0.625625\nfile part-1.mkv\nduration 0.625625\n",
                                       encoding="ascii")
                    with patch.object(concat_edits, "probe_clock", wraps=concat_edits.probe_clock) as probes:
                        self.assert_matches_native(ffmpeg, episode, [Fraction(pad) + Fraction("23.273125")])
                    self.assertLessEqual(probes.call_count, 2)
                    self.assertFalse({call.args[1] for call in probes.call_args_list} & set(intros))

            # MPEG-TS retains negative physical starts that Matroska can normalize.
            for i in range(2):
                subprocess.run(command + ["-copyts", "-itsoffset", "-0.2", "-i", f"part-{i}.mkv", "-c", "copy",
                    "-copyinkf", "-avoid_negative_ts", "disabled", "-mpegts_copyts", "1", "-muxdelay", "0",
                    "-muxpreload", "0", f"negative-{i}.ts"], cwd=root, capture_output=True, check=True)
            self.assertEqual(concat_edits.probe_clock(ffmpeg, root / "negative-0.ts")[0], Fraction("-0.2"))
            (root / "scene.ffconcat").write_text(header + "file negative-0.ts\nduration 0.6255\n"
                "file negative-0.ts\nduration 0.625625\nfile negative-1.ts\nduration 0.625625\n", encoding="ascii")
            episode.write_text(header + "file negative-0.ts\nduration 1\nfile scene.ffconcat\n", encoding="ascii")
            self.assert_matches_native(ffmpeg, episode, list(map(Fraction, ("1.7", "1.708", "1.709",
                                                                            "1.75", "1.79", "2.1"))))

    def test_parent_duration_moves_the_cut_but_keeps_decoder_references(self):
        ffmpeg = cut_sheet.ffmpeg_executable()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            command = [ffmpeg, "-nostdin", "-v", "error"]
            subprocess.run(command + [
                "-f", "lavfi", "-i", "testsrc2=s=64x48:r=8:d=4", "-c:v", "libx264", "-bf", "0",
                "-x264-params", "scenecut=0:keyint=48:min-keyint=48", "master.mkv",
            ], cwd=root, capture_output=True, check=True)
            subprocess.run(command + [
                "-i", "master.mkv", "-map", "0:v", "-c", "copy", "-f", "segment", "-segment_time", "1",
                "-break_non_keyframes", "1", "-reset_timestamps", "1", "part-%d.mkv",
            ], cwd=root, capture_output=True, check=True)
            scene = root / "scene.ffconcat"
            scene.write_text("ffconcat version 1.0\nfile part-0.mkv\nduration 1\nfile part-1.mkv\nduration 1\n",
                             encoding="ascii")
            relative = list(map(Decimal, ["0", "0.125", "0.375", "0.875"]))
            expected = cut_sheet.sample_frames(ffmpeg, root / "master.mkv", 0, [2 + t for t in relative])
            for cut in (Decimal("1"), Decimal("0.5")):
                with self.subTest(cut=cut):
                    episode = root / "episode.ffconcat"
                    episode.write_text(f"ffconcat version 1.0\nfile scene.ffconcat\nduration {cut}\n"
                                       "file part-2.mkv\nduration 1\n", encoding="ascii")
                    actual = cut_sheet.sample_frames(ffmpeg, episode, 0, [cut + t for t in relative])
                    for (image, pts), (original, original_pts) in zip(actual, expected):
                        self.assertEqual(pts, original_pts - 2 + Fraction(cut))
                        self.assertEqual(image.size, original.size)
                        self.assertEqual(image.tobytes(), original.tobytes())

            scene.write_text("ffconcat version 1.0\nfile part-0.mkv\nduration 1\nfile absent.mkv\nduration 1\n"
                             "file part-0.mkv\nduration 1\nfile part-1.mkv\nduration 1\n", encoding="ascii")
            episode.write_text("ffconcat version 1.0\nfile scene.ffconcat\ninpoint 2\noutpoint 4\n",
                               encoding="ascii")
            self.assert_matches_native(ffmpeg, episode, [Fraction(t) for t in ("0.25", "1.25", "1.75")])

    def test_trimmed_nested_history_matches_physical_edits(self):
        ffmpeg = cut_sheet.ffmpeg_executable()
        with TemporaryDirectory() as directory:
            folder = Path(directory)

            def run(*args):
                subprocess.run([ffmpeg, "-nostdin", "-v", "error", *args], cwd=folder,
                               capture_output=True, check=True)

            def manifest(name, text):
                path = folder / name
                path.write_text("ffconcat version 1.0\n" + text, encoding="ascii")
                return path

            run("-f", "lavfi", "-i", "testsrc2=s=64x48:r=8:d=4", "-c:v", "libx264", "-bf", "0",
                "-x264-params", "scenecut=0:keyint=12:min-keyint=12", "master.mkv")
            run("-i", "master.mkv", "-map", "0:v", "-c", "copy", "-f", "segment", "-segment_time", "1",
                "-break_non_keyframes", "1", "-reset_timestamps", "1", "part-%d.mkv")
            tail = "file part-1.mkv\nduration 1\nfile part-2.mkv\nduration 1\n"
            flat = manifest("flat.ffconcat", "file part-0.mkv\ninpoint 0.125\noutpoint 1\nduration 1\n" + tail)
            times = [Decimal(t) for t in ("0.25", "0.75", "1", "1.25", "1.5", "2.125", "2.75")]
            expected = cut_sheet.sample_frames(ffmpeg, flat, 0, times)
            for declarations in ("", "stream\nexact_stream_id 0\n"):
                with self.subTest(declarations=declarations):
                    manifest("inner.ffconcat", declarations + "file part-0.mkv\n")
                    manifest("scene.ffconcat", declarations + "file master.mkv\noutpoint 0.25\n"
                             "file inner.ffconcat\nfile master.mkv\noutpoint 0.25\n")
                    episode = manifest("episode.ffconcat", declarations + "file scene.ffconcat\n"
                                       "inpoint 0.375\noutpoint 1.25\nduration 1\n" + tail)
                    actual = cut_sheet.sample_frames(ffmpeg, episode, 0, times)
                    self.assertEqual([pts for _, pts in expected], [pts for _, pts in actual])
                    for (original, _), (picture, _) in zip(expected, actual):
                        self.assertEqual(original.size, picture.size)
                        self.assertEqual(original.tobytes(), picture.tobytes())
                    with self.assertRaisesRegex(ValueError, "No video frame"):
                        cut_sheet.sample_frames(ffmpeg, episode, 0, [Decimal("0.9375")])
