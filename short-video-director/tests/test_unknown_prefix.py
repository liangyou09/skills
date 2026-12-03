"""Sampling a known prefix must not depend on the next edit's declarations."""
from fractions import Fraction
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cut_sheet


class UnknownPrefixTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.ffmpeg = cut_sheet.ffmpeg_executable()

    def video(self, name, color, *encoding, rate=4):
        path = self.root / name
        subprocess.run([self.ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        f"color={color}:s=64x48:r={rate}:d=2", *encoding, str(path)],
                       capture_output=True, check=True)
        return path

    def manifest(self, name, lines):
        path = self.root / name
        path.write_text("ffconcat version 1.0\n" + lines, encoding="ascii")
        return path

    def frames(self, path, *times):
        return cut_sheet.sample_frames(self.ffmpeg, path, 0, [Fraction(t) for t in times])

    def test_enclosing_scene_uses_its_childs_packet_eof(self):
        # B and C require earlier pictures, so this also checks reconstructed decode windows.
        command = [self.ffmpeg, "-nostdin", "-v", "error"]
        subprocess.run(command + ["-f", "lavfi", "-i", "testsrc2=s=64x48:r=4:d=6", "-c:v", "libx264",
                                  "-bf", "0", "-x264-params", "scenecut=0:keyint=80:min-keyint=80",
                                  "master.mkv"], cwd=self.root, capture_output=True, check=True)
        subprocess.run(command + ["-i", "master.mkv", "-c", "copy", "-f", "segment", "-segment_time", "2",
                                  "-break_non_keyframes", "1", "-reset_timestamps", "1", "part-%d.mkv"],
                       cwd=self.root, capture_output=True, check=True)
        times = ["4.25", "2.75", "3.75", "2.75", "0.25", "5.25"]
        for explicit in ("", "duration 2\n"):
            for duration in ("0.5", "3"):
                self.manifest("scene.ffconcat", "file part-0.mkv\n" + explicit + f"file part-1.mkv\nduration {duration}\n")
                self.manifest("wrapper.ffconcat", "file scene.ffconcat\n")
                for member in ("scene.ffconcat", "wrapper.ffconcat"):
                    with self.subTest(explicit=explicit, duration=duration, member=member):
                        episode = self.manifest("episode.ffconcat", f"file {member}\nfile part-2.mkv\n")
                        ref = self.root / "ref.mkv"
                        command = [self.ffmpeg, "-nostdin", "-v", "error", "-y", "-copyts",
                                   "-segment_time_metadata", "1", "-i", episode.as_posix(), "-vf",
                                   "select=concatdec_select", "-enc_time_base", "1:1000", "-c:v", "ffv1"]
                        native = subprocess.run(command + ["-fps_mode", "passthrough", str(ref)], capture_output=True)
                        if native.returncode and b"Unrecognized option 'fps_mode'" in native.stderr:
                            native = subprocess.run(command + ["-vsync", "0", str(ref)], capture_output=True)
                        native.check_returncode()
                        requests = times[:-1] if explicit and duration == "0.5" else times
                        for (image, pts), (native, expected) in zip(
                                self.frames(episode, *requests), self.frames(ref, *requests)):
                            self.assertEqual(pts, expected)
                            self.assertTrue(image.tobytes() == native.tobytes())

    def test_earlier_packets_can_set_outer_boundary_after_the_last_shot(self):
        self.video("red.mkv", "red", "-c:v", "ffv1")
        blue = self.video("blue.mkv", "blue", "-t", "0.5", "-c:v", "ffv1")
        green = self.video("green.mkv", "green", "-c:v", "ffv1")
        self.manifest("scene.ffconcat", "file red.mkv\nduration 0.5\nfile blue.mkv\n")
        episode = self.manifest("episode.ffconcat", "file scene.ffconcat\nfile green.mkv\n")
        held, after = self.frames(episode, "1.25", "2.25")
        ref_blue, = self.frames(blue, "0.25")
        ref_green, = self.frames(green, "0.25")
        self.assertEqual((held[1], after[1]), (Fraction("0.75"), Fraction("2.25")))
        self.assertTrue(held[0].tobytes() == ref_blue[0].tobytes())
        self.assertTrue(after[0].tobytes() == ref_green[0].tobytes())

    def test_later_edits_do_not_hide_a_timestamp_less_prefix(self):
        first = self.video("first.h264", "red", "-c:v", "libx264", "-bf", "0")
        first = first.rename(self.root / "first.bin")
        self.video("second.h264", "blue", "-c:v", "libx264", "-bf", "0")
        self.manifest("nested.ffconcat", "file first.bin\n")
        expected = self.frames(first, "0.25", "0")
        for source in ("first.bin", "nested.ffconcat"):
            for directive in ("duration 2", "inpoint 0"):
                with self.subTest(source=source, directive=directive):
                    playlist = self.manifest("episode.ffconcat",
                                             f"file {source}\nfile second.h264\n{directive}\n")
                    with patch("concat_edits.measured_duration",
                               side_effect=AssertionError("Unexpected scan of the elementary stream")):
                        actual = self.frames(playlist, "0.25", "0")
                    self.assertEqual([(pts, image.tobytes()) for image, pts in actual],
                                     [(pts, image.tobytes()) for image, pts in expected])
                    # A duration on the second edit cannot locate that edit's start.
                    with self.assertRaisesRegex(ValueError, "Cannot determine duration of first.bin"):
                        self.frames(playlist, "0.25", "4.25")

    def test_timestamped_prefix_preserves_later_trims_and_gaps(self):
        live = self.video("live.mkv", "red", "-c:v", "png", "-threads", "1", "-live", "1")
        live.rename(self.root / "live.h264")
        self.video("blue.mkv", "blue", "-c:v", "png", "-threads", "1")
        playlist = self.manifest("episode.ffconcat",
                                 "file live.h264\nfile blue.mkv\ninpoint 0.25\n"
                                 "outpoint 0.75\nduration 1\nfile live.h264\n")
        actual = self.frames(playlist, "3", "0.25", "2.25")
        self.assertEqual([pts for _, pts in actual], [Fraction(3), Fraction(1, 4), Fraction(9, 4)])
        for (image, _), channel in zip(actual, (0, 0, 2)):
            self.assertGreater(image.getpixel((30, 30))[channel], 240)
        with self.assertRaisesRegex(ValueError, "No video frame"):
            self.frames(playlist, "0.25", "2.75")

    def test_unedited_raw_prefix_keeps_its_native_second_shot(self):
        for name, color in [("first", "red"), ("second", "blue"), ("third", "green")]:
            self.video(name + ".h264", color, "-c:v", "libx264", "-bf", "0", rate=25)
        plain = "file first.h264\nfile second.h264\n"
        reference = self.manifest("plain.ffconcat", plain)
        times = ("2.25", "0.25", "2.25")
        expected = self.frames(reference, *times)
        for (image, pts), channel, tick in zip(expected, (2, 0, 2), (56, 6, 56)):
            self.assertGreater(image.getpixel((30, 30))[channel], 240)
            self.assertEqual(pts, Fraction(tick, 25))
        # Exercise an edit on the root, inside a child, and after a complete nested child.
        edited = plain + "file third.h264\nduration 2\n"
        self.manifest("scene.ffconcat", edited)
        for body in (edited, "file scene.ffconcat\n", "file plain.ffconcat\nfile third.h264\nduration 2\n"):
            with self.subTest(body=body):
                episode = self.manifest("episode.ffconcat", body)
                actual = self.frames(episode, *times)
                self.assertEqual([(p, im.tobytes()) for im, p in actual],
                                 [(p, im.tobytes()) for im, p in expected])
                with self.assertRaisesRegex(ValueError, "Cannot determine duration"):
                    self.frames(episode, "2.25", "5.25")
        # The declared scene boundary locates the third shot independently of the raw prefix.
        anchored = self.manifest("episode.ffconcat", "file plain.ffconcat\nduration 4\n"
                                 "file third.h264\noutpoint 0.5\nduration 1\nfile second.h264\n")
        third, second = self.frames(anchored, "4.25", "2.25")
        self.assertGreater(third[0].getpixel((30, 30))[1], 100)
        self.assertEqual(third[1], 4 + Fraction(6, 25))
        self.assertEqual((second[1], second[0].tobytes()), (expected[0][1], expected[0][0].tobytes()))
        with self.assertRaisesRegex(ValueError, "No video frame"):
            self.frames(anchored, "2.25", "4.75")

    def test_shortened_preceding_picture_cannot_cover_a_raw_scene(self):
        self.video("before.mkv", "red", "-c:v", "libx264", "-bf", "0", rate=25)
        for name, color in [("first", "lime"), ("second", "blue")]:
            self.video(name + ".h264", color, "-c:v", "libx264", "-bf", "0", rate=25)
        raw = "file first.h264\nfile second.h264\n"
        scene = self.manifest("scene.ffconcat", raw)
        subprocess.run([self.ffmpeg, "-nostdin", "-v", "error", "-i", scene.as_posix(), "-c:v", "libx264",
                        "-qp", "0", "-bf", "0", str(self.root / "scene.mkv")], check=True, capture_output=True)
        head = "file before.mkv\nduration 0.5\n"
        for nested, body, trim in [(True, "file scene.ffconcat\n", "inpoint 0.04\noutpoint 3.5\n"),
                                   (False, raw, "")]:
            with self.subTest(nested=nested):
                episode = self.manifest("episode.ffconcat", head + body + trim)
                reference = self.manifest("reference.ffconcat", head + "file scene.mkv\n" + trim)
                wrapped = self.manifest("wrapped.ffconcat", "file episode.ffconcat\n")
                for times in [("0.70",), ("1.70", "0.48", "2.70", "0.70", "1.70")]:
                    expected = self.frames(reference, *times)
                    for source in (episode, wrapped):
                        actual = self.frames(source, *times)
                        for (image, pts), (picture, expected_pts) in zip(actual, expected):
                            self.assertEqual(pts, expected_pts)
                            self.assertTrue(image.tobytes() == picture.tobytes())

    def test_trimmed_parent_keeps_the_complete_child_decoder_and_clock(self):
        for name, color in [("red", "red"), ("blue", "blue"), ("green", "green")]:
            self.video(name + ".h264", color, "-c:v", "libx264", "-bf", "0", rate=25)
        raw = "file red.h264\nfile blue.h264\n"
        child = self.manifest("scene.ffconcat", raw)
        expected = self.frames(child, "2.24", "0.24")
        for streams in ("", "stream\nexact_stream_id 0\n"):
            for tail in ("", "file green.h264\nduration 2\n"):
                with self.subTest(streams=streams, tail=tail):
                    self.manifest("scene.ffconcat", streams + raw + tail)
                    episode = self.manifest("episode.ffconcat", streams + "file scene.ffconcat\n"
                                            "inpoint 0.04\noutpoint 3.5\nduration 4\nfile green.h264\n")
                    blue, green, red, duplicate = self.frames(episode, "2.20", "4.24", "0.20", "2.20")
                    for (image, pts), (reference, local_pts) in zip((blue, red, duplicate),
                                                                    (expected[0], expected[1], expected[0])):
                        self.assertEqual(pts, local_pts - Fraction(1, 25))
                        self.assertEqual(image.tobytes(), reference.tobytes())
                    self.assertGreater(green[0].getpixel((30, 30))[1], 100)
                    self.assertEqual(green[1], Fraction("4.24"))
                    with self.assertRaisesRegex(ValueError, "No video frame"):
                        self.frames(episode, "2.20", "3.46")
        for durations in ("", "duration 2\n"):
            self.manifest("scene.ffconcat", "file red.h264\n" + durations + "file blue.h264\n" + durations)
            episode = self.manifest("episode.ffconcat", "file scene.ffconcat\ninpoint 0\noutpoint 3.5\n")
            (image, pts), = self.frames(episode, "2.24")
            self.assertEqual((pts, image.tobytes()), (expected[0][1], expected[0][0].tobytes()))
        unsafe = self.manifest("unsafe.ffconcat", "file scene.ffconcat\ninpoint 0\nfile ../blue.h264\n")
        with self.assertRaises(ValueError):
            self.frames(unsafe, "0.24")

    def test_unknown_nested_end_preserves_a_known_audio_tail(self):
        self.video("tail.mkv", "red", "-f", "lavfi", "-t", "2.5", "-i", "anullsrc=r=8000:cl=mono",
                   "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-bf", "0", "-c:a", "pcm_s16le")
        self.video("raw.h264", "blue", "-c:v", "libx264", "-bf", "0")
        self.manifest("scene.ffconcat", "file tail.mkv\nfile raw.h264\n")
        playlist = self.manifest("episode.ffconcat", "file scene.ffconcat\nfile tail.mkv\nduration 2\n")
        (image, pts), = self.frames(playlist, "2.25")
        self.assertEqual(pts, Fraction(7, 4))
        self.assertGreater(image.getpixel((30, 30))[0], 240)
