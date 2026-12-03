"""From the skill directory, run: python -m unittest discover -v"""
from decimal import Decimal
import errno
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageChops

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import cut_sheet


class CutSheetTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.ffmpeg = cut_sheet.ffmpeg_executable()

    def make_video(self, name, options, raw=None):
        path = self.root / name
        subprocess.run([self.ffmpeg, "-nostdin", "-v", "error", *options, str(path)],
                       input=raw, capture_output=True, check=True)
        return path

    def sample(self, video, name, *args):
        output = self.root / name
        subprocess.run([sys.executable, str(SCRIPTS / "cut_sheet.py"), str(video), *args,
                        "--output", str(output)], capture_output=True, check=True)
        return output

    def assert_same_frames(self, manifest, reference, times, reference_track=None):
        times = [Decimal(t) for t in times]
        expected = cut_sheet.sample_frames(self.ffmpeg, reference, reference_track, times)
        actual = cut_sheet.sample_frames(self.ffmpeg, manifest, 0, times)
        self.assertEqual([pts for _, pts in actual], [pts for _, pts in expected])
        for (image, _), (original, _) in zip(actual, expected):
            self.assertEqual(image.size, original.size)
            self.assertIsNone(ImageChops.difference(image, original).getbbox())

    def render_manifest(self, manifest):
        options = [
            "-copyts", "-segment_time_metadata", "1", "-i", manifest.as_posix(),
            "-an", "-vf", "select=concatdec_select",
            "-enc_time_base", "1:1000", "-c:v", "ffv1",
        ]
        try:
            return self.make_video("render.mkv", [*options, "-fps_mode", "passthrough"])
        except subprocess.CalledProcessError as error:
            if b"Unrecognized option 'fps_mode'" not in error.stderr:
                raise
            return self.make_video("render.mkv", [*options, "-vsync", "0"])

    def test_cli_contact_sheet_matches_render_with_intro_and_partial_scene_clock(self):
        for name, color in (("a", "red"), ("b", "blue"), ("c", "green")):
            self.make_video(name + ".mkv", ["-f", "lavfi", "-i", f"color={color}:s=64x48:r=4:d=2",
                                            "-c:v", "ffv1"])
        header = "ffconcat version 1.0\n"
        scene = self.root / "scene.ffconcat"
        episode = self.root / "episode.ffconcat"
        episode.write_text(header + "file a.mkv\nduration 0.6254\nfile scene.ffconcat\nfile c.mkv\n",
                           encoding="ascii")
        times = ["4.8754", "3.3754", "0.25", "3.3754"]
        for i, duration in enumerate(("0.5", "3")):
            with self.subTest(duration=duration):
                scene.write_text(header + f"file a.mkv\nfile b.mkv\nduration {duration}\n", encoding="ascii")
                reference = self.render_manifest(episode).rename(self.root / f"reference-{i}.mkv")
                actual = self.sample(episode, f"actual-{i}.jpg", "--times", *times)
                expected = self.sample(reference, f"expected-{i}.jpg", "--times", *times)
                self.assertTrue(actual.read_bytes() == expected.read_bytes(), "Pictures or PTS labels differ")

    def test_concat_rounds_packet_offsets_in_stream_time_base(self):
        video = self.make_video("shots.avi", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=4:d=2", "-c:v", "ffv1",
        ])
        manifest = self.root / "edit.ffconcat"
        manifest.write_text(f"ffconcat version 1.0\nfile {video.name}\noutpoint 0.5\n"
                            f"file {video.name}\ninpoint 0.1\noutpoint 1.6\n", encoding="ascii")
        reference = self.render_manifest(manifest)
        episode = self.root / "episode.ffconcat"
        episode.write_text("ffconcat version 1.0\nfile edit.ffconcat\n", encoding="ascii")
        for source in (manifest, episode):
            with self.subTest(source=source.name):
                self.assert_same_frames(source, reference, ["0.94", "1.16", "1.41"])

    def test_non_keyframe_segments_keep_decoder_references(self):
        for bframes in (0, 2):
            with self.subTest(bframes=bframes):
                master = self.make_video(f"master-{bframes}.mkv", [
                    "-f", "lavfi", "-i", "testsrc2=s=64x48:r=8:d=4", "-c:v", "libx264",
                    "-bf", str(bframes), "-x264-params", "scenecut=0:keyint=12:min-keyint=12:b-adapt=0",
                ])
                self.make_video(f"part-{bframes}-%d.mkv", [
                    "-i", str(master), "-map", "0:v", "-c", "copy", "-f", "segment",
                    "-segment_time", "1", "-break_non_keyframes", "1", "-reset_timestamps", "1",
                ])
                manifest = self.root / "split.ffconcat"
                entries = "".join(f"file part-{bframes}-{i}.mkv\nduration 1\n" for i in range(4))
                manifest.write_text("ffconcat version 1.0\n" + entries, encoding="ascii")
                # Reordered packets can cross the declared edit boundary. Use the actual cut as oracle.
                reference = self.render_manifest(manifest) if bframes else master
                self.assert_same_frames(manifest, reference, ["2.125", "1.125", "1.625", "0.99", "1.99", "2.99"])

    def test_audio_across_the_cut_holds_the_outgoing_picture(self):
        for name, color, audio, delay in [("red", "red", "1", "0"), ("lead", "blue", "1.5", "0.5"),
                                           ("tail", "red", "1.5", "0"), ("blue", "blue", "1", "0")]:
            self.make_video(name + ".mkv", [
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-itsoffset", delay,
                "-f", "lavfi", "-i", f"color={color}:s=64x48:r=4:d=1", "-map", "1:v", "-map", "0:a",
                "-c:v", "libx264", "-bf", "0", "-c:a", "pcm_s16le", "-t", audio,
            ])
        manifest = self.root / "audio.ffconcat"
        times = ["1.5", "1.25", "1", "0.999", "1.25"]
        for outgoing, incoming in [("red", "lead"), ("tail", "blue")]:
            with self.subTest(outgoing=outgoing):
                manifest.write_text(f"ffconcat version 1.0\nfile {outgoing}.mkv\nfile {incoming}.mkv\n",
                                    encoding="ascii")
                reference = self.render_manifest(manifest)
                self.assert_same_frames(manifest, reference, times)
                reference.unlink()
        (self.root / "inner.ffconcat").write_text("ffconcat version 1.0\nfile lead.mkv\ninpoint 0\n",
                                                 encoding="ascii")
        manifest.write_text("ffconcat version 1.0\nfile red.mkv\nfile inner.ffconcat\n", encoding="ascii")
        held = cut_sheet.sample_frames(self.ffmpeg, manifest, 0, [Decimal("1.25")])
        self.assertEqual(held[0][1], Decimal("0.75"))
        self.assertGreater(held[0][0].getpixel((30, 30))[0], 240)
        # An inpoint inside the audio lead still leaves every video frame intact.
        flat = "file red.mkv\nfile lead.mkv\ninpoint 0.25\n"
        manifest.write_text("ffconcat version 1.0\n" + flat, encoding="ascii")
        reference = self.render_manifest(manifest)
        (self.root / "inner.ffconcat").write_text("ffconcat version 1.0\nfile lead.mkv\nduration 1.5\n",
                                                 encoding="ascii")
        for edits in [flat, "file red.mkv\nfile inner.ffconcat\ninpoint 0.25\n"]:
            manifest.write_text("ffconcat version 1.0\n" + edits, encoding="ascii")
            self.assert_same_frames(manifest, reference, ["1.125", "1.25", "1", "1.125"])
        reference.unlink()
        # A declared outpoint can coincide with or follow an uninterrupted cut.
        # The same join must work when the outgoing outpoint belongs to a nested edit.
        for outpoint, nested in [("1", False), ("2", False), ("1", True)]:
            with self.subTest(outpoint=outpoint, nested=nested):
                outgoing = f"file red.mkv\noutpoint {outpoint}\nduration 1\n"
                if nested:
                    (self.root / "out.ffconcat").write_text("ffconcat version 1.0\n" + outgoing,
                                                          encoding="ascii")
                    outgoing = "file out.ffconcat\nduration 1\n"
                manifest.write_text("ffconcat version 1.0\n" + outgoing + "file lead.mkv\n", encoding="ascii")
                reference = self.render_manifest(manifest)
                self.assert_same_frames(manifest, reference, ["1", "1.25", "1.5"])
                reference.unlink()
        # An actual gap and the absence of an earlier picture each bound the hold.
        gap = "file red.mkv\noutpoint 0.75\nduration 1\n"
        (self.root / "gap.ffconcat").write_text("ffconcat version 1.0\n" + gap, encoding="ascii")
        for edits, time in [(gap + "file lead.mkv\n", "1.25"),
                            ("file gap.ffconcat\nduration 1\nfile lead.mkv\n", "1.25"),
                            ("file lead.mkv\n", "0.25")]:
            manifest.write_text("ffconcat version 1.0\n" + edits, encoding="ascii")
            with self.assertRaisesRegex(ValueError, "No video frame"):
                cut_sheet.sample_frames(self.ffmpeg, manifest, 0, [Decimal(time)])

    def test_hidden_successor_cannot_extend_an_ended_video(self):
        shot = self.make_video("shot.mkv", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=4:d=0.5", "-c:v", "ffv1",
        ])
        self.make_video("next.mkv", ["-f", "lavfi", "-i", "color=blue:s=64x48:r=4:d=1", "-c:v", "ffv1"])
        header = "ffconcat version 1.0\n"
        (self.root / "scene.ffconcat").write_text(
            header + "file shot.mkv\nduration 2\nfile next.mkv\nduration 1\n", encoding="ascii")
        episode = self.root / "episode.ffconcat"
        (self.root / "inner.ffconcat").write_text(header + "file scene.ffconcat\n", encoding="ascii")
        for trim in ("outpoint 1.5", "outpoint 2", "duration 1.5"):
            with self.subTest(trim=trim):
                episode.write_text(header + f"file inner.ffconcat\n{trim}\n", encoding="ascii")
                self.assert_same_frames(episode, shot, ["0.25"])
                for time in ("0.75", "1.25"):
                    with self.assertRaisesRegex(ValueError, "No video frame"):
                        cut_sheet.sample_frames(self.ffmpeg, episode, 0, [Decimal(time)])
        # The legitimate next picture can belong either to the scene or to its parent.
        for tail in ("outpoint 2.25\n", "outpoint 1.5\nfile next.mkv\n"):
            episode.write_text(header + "file inner.ffconcat\n" + tail, encoding="ascii")
            reference = self.render_manifest(episode)
            self.assert_same_frames(episode, reference, ["0.75", "1.25"])
            reference.unlink()

    def test_visible_successor_uses_edit_coordinates_and_has_a_picture(self):
        self.make_video("shot.mkv", ["-f", "lavfi", "-i", "color=red:s=64x48:r=4:d=0.5", "-c:v", "ffv1"])
        self.make_video("blue.mkv", ["-f", "lavfi", "-i", "color=blue:s=64x48:r=4:d=2", "-c:v", "ffv1"])
        header = "ffconcat version 1.0\n"
        scene = self.root / "scene.ffconcat"
        episode = self.root / "episode.ffconcat"
        scene.write_text(header + "file shot.mkv\nduration 2\nfile blue.mkv\n", encoding="ascii")
        for offset in ["0.6254", "0.625625"]:
            episode.write_text(header + f"file shot.mkv\nduration {offset}\nfile scene.ffconcat\noutpoint 2\n",
                               encoding="ascii")
            with self.assertRaisesRegex(ValueError, "No video frame"):
                cut_sheet.sample_frames(self.ffmpeg, episode, 0, [Decimal(offset) + Decimal("1.25")])
        for empty in ("duration 0", "inpoint 2\noutpoint 2.5"):
            for nested in (False, True):
                body = f"file blue.mkv\n{empty}\n"
                if nested:
                    scene.write_text(header + body, encoding="ascii")
                    body = "file scene.ffconcat\nduration 0.5\n"
                cuts = header + "file shot.mkv\nduration 2\n" + body
                episode.write_text(cuts, encoding="ascii")
                with self.assertRaisesRegex(ValueError, "No video frame"):
                    cut_sheet.sample_frames(self.ffmpeg, episode, 0, [Decimal("1.25")])
                episode.write_text(cuts + "file blue.mkv\n", encoding="ascii")
                reference = self.render_manifest(episode)
                self.assert_same_frames(episode, reference, ["1.25", "2.75"])
                reference.unlink()

    def test_audio_lead_when_incoming_video_needs_decoder_history(self):
        master = self.make_video("video.mkv", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=4:d=2", "-c:v", "libx264", "-bf", "0",
            "-x264-params", "scenecut=0:keyint=80:min-keyint=80",
        ])
        self.make_video("part-%d.mkv", [
            "-i", str(master), "-map", "0:v", "-c", "copy", "-f", "segment", "-segment_time", "1",
            "-break_non_keyframes", "1", "-reset_timestamps", "1",
        ])
        for i, delay, duration in [(0, "0", "1"), (1, "0.5", "1.5")]:
            self.make_video(f"av{i}.mkv", [
                "-itsoffset", delay, "-i", str(self.root / f"part-{i}.mkv"),
                "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", duration,
                "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-copyinkf", "-c:a", "pcm_s16le",
            ])
        manifest = self.root / "episode.ffconcat"
        manifest.write_text("ffconcat version 1.0\nfile av0.mkv\nduration 1\nfile av1.mkv\n", encoding="ascii")
        reference = self.render_manifest(manifest)
        self.assert_same_frames(manifest, reference, ["1", "1.125", "1.5", "1.125"])
        manifest.write_text("ffconcat version 1.0\nfile av0.mkv\noutpoint 0.75\nduration 1\nfile av1.mkv\n",
                            encoding="ascii")
        with self.assertRaisesRegex(ValueError, "No video frame"):
            cut_sheet.sample_frames(self.ffmpeg, manifest, 0, [Decimal("1.125")])

    def test_short_b_frame_fragments_include_decoder_lookahead(self):
        master = self.make_video("master.mkv", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=10:d=2", "-c:v", "libx264", "-bf", "3",
            "-x264-params", "b-adapt=0:keyint=10:min-keyint=10:scenecut=0",
        ])
        self.make_video("p-%02d.mkv", [
            "-i", str(master), "-map", "0:v", "-c", "copy", "-f", "segment", "-segment_time", "0.2",
            "-break_non_keyframes", "1", "-reset_timestamps", "1",
        ])
        parts = sorted(self.root.glob("p-*.mkv"))
        manifest = self.root / "fragments.ffconcat"
        entries = "".join(f"file {part.name}\nduration 0.2\n" for part in parts)
        self.make_video("intro.mkv", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=10:d=1", "-c:v", "libx264", "-bf", "0",
        ])
        # Retain the initial video delay on the episode clock using an audio track starting at zero.
        options = ["-copyts", "-segment_time_metadata", "1", "-i", manifest.as_posix(),
                   "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-map", "0:v", "-map", "1:a",
                   "-vf", "select=concatdec_select", "-c:v", "ffv1", "-c:a", "pcm_s16le",
                   "-enc_time_base:v", "1:1000", "-t", "3"]
        wrapped = self.root / "episode.ffconcat"
        wrapped.write_text("ffconcat version 1.0\nfile fragments.ffconcat\n", encoding="ascii")
        for prefix, shift in [("", 0), ("file intro.mkv\nduration 1\n", 1)]:
            manifest.write_text("ffconcat version 1.0\n" + prefix + entries, encoding="ascii")
            try:
                reference = self.make_video("continuous.mkv", [*options, "-fps_mode", "passthrough"])
            except subprocess.CalledProcessError as error:
                if b"Unrecognized option 'fps_mode'" not in error.stderr:
                    raise
                reference = self.make_video("continuous.mkv", [*options, "-vsync", "0"])
            times = [str(shift + Decimal(t)) for t in ("1.225", "0.425", "1.025", "0.425")]
            for source in (manifest, wrapped):
                with self.subTest(prefix=prefix, source=source.name):
                    self.assert_same_frames(source, reference, times)
            reference.unlink()

    def test_offline_scene_does_not_hide_earlier_pictures(self):
        master = self.make_video("master.mkv", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=8:d=2", "-c:v", "libx264", "-bf", "0",
            "-x264-params", "scenecut=0:keyint=48:min-keyint=48",
        ])
        self.make_video("part-%d.mkv", [
            "-i", str(master), "-map", "0:v", "-c", "copy", "-f", "segment", "-segment_time", "1",
            "-break_non_keyframes", "1", "-reset_timestamps", "1",
        ])
        (self.root / "offline.ffconcat").write_text("ffconcat version 1.0\nfile absent.mkv\n", encoding="ascii")
        episode = self.root / "episode.ffconcat"
        for body in ("file master.mkv\nduration 2\n", "file part-0.mkv\nduration 1\nfile part-1.mkv\nduration 1\n"):
            with self.subTest(body=body):
                episode.write_text("ffconcat version 1.0\n" + body + "file offline.ffconcat\nduration 1\n",
                                   encoding="ascii")
                self.assert_same_frames(episode, master, ["1.25", "0.25"])
                with self.assertRaisesRegex((FileNotFoundError, ValueError), "absent.mkv"):
                    cut_sheet.sample_frames(self.ffmpeg, episode, 0, [Decimal("2.25")])

    def test_unmeasured_nested_scene_can_use_its_known_prefix(self):
        first = self.make_video("first.mkv", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=4:d=4", "-c:v", "ffv1",
        ])
        head = "ffconcat version 1.0\n"
        shots = self.root / "shots.ffconcat"
        shots.write_text(head + "file first.mkv\nfile missing.mkv\n", encoding="ascii")
        scene = self.root / "scene.ffconcat"
        scene.write_text(head + "file shots.ffconcat\n", encoding="ascii")
        episode = self.root / "episode.ffconcat"
        episode.write_text(head + "file scene.ffconcat\nfile first.mkv\n", encoding="ascii")
        self.assert_same_frames(episode, first, ["2.25", "0", "3.75", "2.25"])
        with self.assertRaisesRegex(FileNotFoundError, "missing.mkv"):
            cut_sheet.sample_frames(self.ffmpeg, episode, 0, [Decimal("4")])
        shots.write_text(head + "file first.mkv\noutpoint 0.5\nduration 1\nfile missing.mkv\n", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "No video frame"):
            cut_sheet.sample_frames(self.ffmpeg, episode, 0, [Decimal("0.75")])
        # Once all boundaries can be placed, the same outer edit also reaches its next scene.
        shots.write_text(head + "file first.mkv\n", encoding="ascii")
        (later, pts), = cut_sheet.sample_frames(self.ffmpeg, episode, 0, [Decimal("4.25")])
        (reference, _), = cut_sheet.sample_frames(self.ffmpeg, first, 0, [Decimal("0.25")])
        self.assertEqual(pts, Decimal("4.25"))
        self.assertIsNone(ImageChops.difference(later, reference).getbbox())
        shots.write_text(head + "file first.mkv\nduration 2\nfile first.mkv\nduration -1\n", encoding="ascii")
        (later, pts), = cut_sheet.sample_frames(self.ffmpeg, episode, 0, [Decimal("1.25")])
        self.assertEqual(pts, Decimal("1.25"))
        self.assertIsNone(ImageChops.difference(later, reference).getbbox())

    def test_repeated_edits_of_one_source_share_decoding(self):
        source = self.make_video("master.mp4", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=8:d=24", "-c:v", "libx264", "-bf", "0",
            "-video_track_timescale", "1000",
        ])
        manifest = self.root / "recut.ffconcat"
        order = list(range(12, 24)) + list(range(12))
        entries = "".join(f"file master.mp4\ninpoint {i}\noutpoint {i+1}\nduration 1\n" for i in order)
        manifest.write_text("ffconcat version 1.0\n" + entries, encoding="ascii")
        slots = list(reversed(range(24)))
        times = [i + Decimal("0.3") for i in slots]
        source_times = [order[i] + Decimal("0.3") for i in slots]
        expected = cut_sheet.sample_frames(self.ffmpeg, source, 0, source_times)
        with patch.object(cut_sheet, "frame_timeline", wraps=cut_sheet.frame_timeline) as timelines, \
             patch.object(cut_sheet, "read_thumbnails", wraps=cut_sheet.read_thumbnails) as thumbnails:
            actual = cut_sheet.sample_frames(self.ffmpeg, manifest, 0, times)
        self.assertEqual((timelines.call_count, thumbnails.call_count), (1, 1))
        for (picture, pts), (original, original_pts), i in zip(actual, expected, slots):
            self.assertEqual(pts, original_pts + i - order[i])
            self.assertEqual(picture.size, original.size)
            self.assertIsNone(ImageChops.difference(picture, original).getbbox())

    def test_open_gop_hold_matches_the_displayed_picture(self):
        master = self.make_video("master.mkv", [
            "-f", "lavfi", "-i", "testsrc2=s=96x64:r=12:d=4", "-c:v", "libx264",
            "-x264-params", "open-gop=1:bframes=3:b-adapt=0:scenecut=0:keyint=12:min-keyint=12",
        ])
        self.make_video("part-%d.mkv", [
            "-i", str(master), "-map", "0:v", "-c", "copy", "-f", "segment", "-segment_time", "1",
            "-reset_timestamps", "1",
        ])
        manifest = self.root / "cuts.ffconcat"
        entries = "".join(f"file part-{i}.mkv\nduration 1\n" for i in range(4))
        manifest.write_text("ffconcat version 1.0\n" + entries, encoding="ascii")
        self.assert_same_frames(manifest, self.render_manifest(manifest),
                                ["0.8", "0.875", "0.999", "1", "1.83", "1.999", "2", "2.084"])

    def test_live_png_segment_can_be_sampled_before_and_after_eof(self):
        for name, color in [("first.mkv", "red"), ("second.mkv", "blue")]:
            self.make_video(name, [
                "-f", "lavfi", "-i", f"color={color}:s=64x48:r=4:d=2",
                "-c:v", "png", "-threads", "1", "-live", "1",
            ])
        manifest = self.root / "live.ffconcat"
        manifest.write_text("ffconcat version 1.0\nfile first.mkv\nfile second.mkv\n", encoding="ascii")
        reference = self.render_manifest(manifest)
        for times in [["0.25"], ["2.25", "0.25"]]:
            with self.subTest(times=times), patch("concat_edits.measured_duration",
                                                  side_effect=AssertionError("Unexpected full length scan")):
                self.assert_same_frames(manifest, reference, times)
        # With a trim, the second shot actually needs the first member's EOF packet clock.
        manifest.write_text("ffconcat version 1.0\nfile first.mkv\ninpoint 0.25\nfile second.mkv\n",
                            encoding="ascii")
        samples = cut_sheet.sample_frames(self.ffmpeg, manifest, 0, [Decimal("0.25"), Decimal("1.75")])
        self.assertEqual([pts for _, pts in samples], [Decimal("0.25"), Decimal("1.75")])
        for (image, _), channel in zip(samples, [0, 2]):
            self.assertGreater(image.getpixel((30, 30))[channel], 240)

    def test_video_clock_does_not_require_32_bit_flac_decoding(self):
        # A single FLAC packet of 16 silent 32-bit samples. Older encoders silently write 24-bit
        # FLAC, but can copy the existing Ogg packet into the test container without decoding it.
        audio = Path(__file__).with_name("fixtures") / "silence-32bit.oga"
        video = self.make_video("sound.mkv", [
            "-f", "lavfi", "-i", "color=blue:s=64x48:r=4:d=1", "-i", str(audio),
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-bf", "0", "-c:a", "copy",
        ])
        manifest = self.root / "sound.ffconcat"
        manifest.write_text("ffconcat version 1.0\nfile sound.mkv\n", encoding="ascii")
        self.assert_same_frames(manifest, video, ["0.5"])

    def test_explicit_stream_id_checks_the_physical_warning_track(self):
        self.make_warning_track_cuts()
        manifest = self.root / "ids.ffconcat"
        for name, affected_track in [("first.mp4", 1), ("second.mp4", 0)]:
            original = self.root / name
            probe = subprocess.run([self.ffmpeg, "-v", "warning", "-i", str(original),
                                    "-t", "0", "-c", "copy", "-f", "null", "-"], capture_output=True, check=True)
            for source_track in range(2):
                with self.subTest(name=name, track=source_track):
                    manifest.write_text(f"ffconcat version 1.0\nstream\nexact_stream_id {source_track + 1}\n"
                                        f"file {name}\n", encoding="ascii")
                    if source_track == affected_track and b"CTTS invalid" in probe.stderr:
                        with self.assertRaises(cut_sheet.DecoderTimingError):
                            cut_sheet.sample_frames(self.ffmpeg, manifest, 0, [Decimal("0.25")])
                    else:
                        self.assert_same_frames(manifest, original, ["0.25"], reference_track=source_track)

    def test_default_and_explicit_video_tracks(self):
        video = self.make_video("tracks.mp4", [
            "-f", "lavfi", "-i", "color=red:s=64x48:r=2:d=1",
            "-f", "lavfi", "-i", "color=blue:s=96x72:r=4:d=2",
            "-map", "0:v", "-map", "1:v", "-c:v", "libx264",
            "-disposition:v:0", "0", "-disposition:v:1", "default",
        ])
        for name, args, channel in [
            ("default.jpg", ["--times", "1.75"], 2),
            ("proxy.jpg", ["--video-track", "0", "--times", "0.5"], 0),
            ("main.jpg", ["--video-track", "1", "--times", "0.5"], 2),
        ]:
            with self.subTest(name=name), Image.open(self.sample(video, name, *args)) as sheet:
                self.assertGreater(sheet.getpixel((30, 30))[channel], 240)

    def test_timeline_stops_after_the_first_later_frame(self):
        video = self.make_video("prefix.mkv", [
            "-f", "lavfi", "-i", "color=red:s=64x48:r=25:d=3", "-c:v", "ffv1",
        ])
        args = [self.ffmpeg, "-nostdin", "-i", str(video)]
        _, starts, _, base = cut_sheet.frame_timeline(args, None, Decimal("0.01"))
        self.assertEqual([tick * base for tick in starts], [0, Decimal("0.04")])

    def test_filename_and_log_color_do_not_change_frames(self):
        video = self.make_video("source.mp4", [
            "-f", "lavfi", "-i", "testsrc2=s=64x48:r=4:d=1", "-c:v", "libx264",
        ])
        args = ["--times", "0", "0.5"]
        expected = self.sample(video, "reference.jpg", *args).read_bytes()
        video = video.rename(self.root / "CTTS invalid.mp4")
        for name, settings in [("plain", {}), ("colored", {"AV_LOG_FORCE_COLOR": "1"})]:
            with self.subTest(name=name), patch.dict(os.environ, settings):
                actual = self.sample(video, name + ".jpg", *args)
                self.assertEqual(actual.read_bytes(), expected)

    def test_composition_warning_is_scoped_to_the_selected_track(self):
        video = self.make_video("mixed.mp4", [
            "-f", "lavfi", "-i", "color=red:s=64x48:r=4:d=3",
            "-f", "lavfi", "-i", "color=blue:s=64x48:r=4:d=3",
            "-map", "0:v", "-map", "1:v", "-c:v", "libx264", "-bf:v:0", "3", "-bf:v:1", "0",
            "-x264-params:v:0", "b-adapt=0", "-video_track_timescale", "1000000000",
            "-disposition:v:0", "0", "-disposition:v:1", "default",
        ])
        source = [self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-i", str(video)]
        for selection in [None, 1]:
            with self.subTest(selection=selection):
                mapped, starts, _, base = cut_sheet.frame_timeline(source, selection, Decimal("0.25"))
                self.assertEqual(mapped[-1], "0:1")
                self.assertEqual([tick * base for tick in starts], [0, Decimal("0.25"), Decimal("0.5")])

        # Some demuxer versions reject the B-track's offsets despite this being a valid MP4.
        probe = subprocess.run(source + ["-loglevel", "warning", "-map", "0:0", "-t", "0",
                                         "-c", "copy", "-f", "null", "-"], capture_output=True, check=True)
        if b"CTTS invalid" in probe.stderr:
            with self.assertRaises(cut_sheet.DecoderTimingError):
                cut_sheet.frame_timeline(source, 0, Decimal(0))
        else:
            _, starts, _, _ = cut_sheet.frame_timeline(source, 0, Decimal(0))
            self.assertEqual(starts[0], 0)

    def make_warning_track_cuts(self):
        for name, color, bframes in [("first.mp4", "blue", 0), ("second.mp4", "red", 3)]:
            self.make_video(name, [
                "-f", "lavfi", "-i", f"color={color}:s=64x48:r=4:d=3",
                "-f", "lavfi", "-i", "color=green:s=64x48:r=4:d=3",
                "-map", "0:v", "-map", "1:v", "-c:v", "libx264",
                "-bf:v:0", str(bframes), "-bf:v:1", str(3 - bframes), "-x264-params", "b-adapt=0",
                "-video_track_timescale", "1000000000",
            ])

    def test_concat_switches_warning_tracks_at_the_cut(self):
        self.make_warning_track_cuts()
        manifest = self.root / "rough.ffconcat"
        manifest.write_text("ffconcat version 1.0\nfile first.mp4\nfile first.mp4\n", encoding="ascii")
        args = ["--video-track", "0", "--times", "2.75", "3"]
        with Image.open(self.sample(manifest, "healthy-track.jpg", *args)) as sheet:
            self.assertGreater(sheet.getpixel((sheet.width // 2 + 30, 30))[2], 240)

        manifest.write_text("ffconcat version 1.0\nfile first.mp4\nfile second.mp4\n", encoding="ascii")
        with Image.open(self.sample(manifest, "before-cut.jpg", "--video-track", "0", "--times",
                                    "2.75", "2.875", "2.99999")) as before:
            cell = before.width // 3
            for slot in range(3):
                self.assertGreater(before.getpixel((slot * cell + 30, 30))[2], 240)
        output = self.root / "cut.jpg"
        cli = subprocess.run([sys.executable, str(SCRIPTS / "cut_sheet.py"), str(manifest),
                              *args, "--output", str(output)], capture_output=True)
        if cli.returncode:
            # A legacy-only installation must identify the bad timing and leave no misleading sheet.
            probe = subprocess.run([self.ffmpeg, "-v", "warning", "-i", str(self.root / "second.mp4"),
                                    "-t", "0", "-c", "copy", "-f", "null", "-"], capture_output=True, check=True)
            self.assertIn(b"CTTS invalid", probe.stderr)
            self.assertIn(b"composition timestamps", cli.stderr)
            self.assertFalse(output.exists())
            alternate = cut_sheet.bundled_ffmpeg()
            if alternate:
                alt_probe = subprocess.run([alternate, *probe.args[1:]], capture_output=True, check=True)
                self.assertIn(b"CTTS invalid", alt_probe.stderr, "A working alternate decoder should render the cut")
        else:
            with Image.open(output) as sheet:
                self.assertGreater(sheet.getpixel((30, 30))[2], 240)
                self.assertGreater(sheet.getpixel((sheet.width // 2 + 30, 30))[0], 240)

    def test_earlier_warning_only_affects_requests_in_its_segment(self):
        self.make_warning_track_cuts()
        manifest = self.root / "reverse.ffconcat"
        manifest.write_text("ffconcat version 1.0\nfile second.mp4\nduration 3\nfile first.mp4\n", encoding="ascii")
        track = ["--video-track", "0", "--times"]
        with Image.open(self.sample(manifest, "later.jpg", *track, "3", "5.5")) as sheet:
            for x in (30, sheet.width // 2 + 30):
                self.assertGreater(sheet.getpixel((x, 30))[2], 240)

        for decoder in {self.ffmpeg, cut_sheet.bundled_ffmpeg()} - {None}:
            header = subprocess.run([decoder, "-v", "warning", "-i", str(self.root / "second.mp4"),
                                     "-t", "0", "-c", "copy", "-f", "null", "-"], capture_output=True, check=True)
            if b"CTTS invalid" not in header.stderr:
                with Image.open(self.sample(manifest, "mixed.jpg", *track, "5.5", "0.25")) as sheet:
                    self.assertGreater(sheet.getpixel((30, 30))[2], 240)
                    self.assertGreater(sheet.getpixel((sheet.width // 2 + 30, 30))[0], 240)
                break
        else:
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                self.sample(manifest, "mixed.jpg", *track, "5.5", "0.25")
            self.assertIn(b"composition timestamps", failure.exception.stderr)
            self.assertFalse((self.root / "mixed.jpg").exists())

    def test_concat_respects_trimmed_frames_and_exclusive_outpoint(self):
        colors = [(255, 0, 0)] * 4 + [(0, 255, 0)] * 2 + [(0, 0, 255)] * 2
        self.make_video("shots.mp4", [
            "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "64x48",
            "-framerate", "4", "-i", "pipe:0", "-c:v", "libx264", "-g", "48",
            "-sc_threshold", "0", "-bf", "0", "-video_track_timescale", "1000",
        ], b"".join(bytes(color) * (64 * 48) for color in colors))
        manifest = self.root / "trimmed.ffconcat"

        def assert_frames(name, times, channels):
            output = self.sample(manifest, name + ".jpg", "--times", *times)
            with Image.open(output) as sheet:
                cell = sheet.width // len(channels)
                for slot, channel in enumerate(channels):
                    self.assertGreater(sheet.getpixel((slot * cell + 30, 30))[channel], 230, times[slot])

        def assert_no_frame(time):
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                self.sample(manifest, "outside.jpg", "--times", time)
            self.assertIn(b"No video frame", failure.exception.stderr)
            self.assertFalse((self.root / "outside.jpg").exists())

        trim = "file shots.mp4\ninpoint 1\noutpoint 1.8\n"
        manifest.write_text("ffconcat version 1.0\n" + trim, encoding="ascii")
        assert_frames("single", ["0", "0.75", "0.79999"], [1, 2, 2])
        for time in ["0.8", "0.9"]:
            with self.subTest(time=time):
                assert_no_frame(time)

        manifest.write_text("ffconcat version 1.0\nfile shots.mp4\noutpoint 1\n" + trim, encoding="ascii")
        assert_frames("joined", ["0.99999", "1", "1.5", "1.79999"], [0, 1, 2, 2])

        manifest.write_text("ffconcat version 1.0\nfile shots.mp4\ninpoint 1.1\noutpoint 1.8\n",
                            encoding="ascii")
        assert_no_frame("0")
        assert_frames("between-frames", ["0.15", "0.4"], [1, 2])
        manifest.write_text("ffconcat version 1.0\nfile shots.mp4\noutpoint 0.8\n"
                            "file shots.mp4\ninpoint 1.1\noutpoint 1.8\n", encoding="ascii")
        assert_no_frame("0.9")
        assert_frames("internal-gap", ["0.79999", "0.95"], [0, 1])

    def test_nested_scene_trims_match_flattened_episode(self):
        # One GOP keeps the red preroll available to both levels of the concat demuxer.
        red, green, blue = (255, 0, 0), (0, 255, 0), (0, 0, 255)
        colors = [red] * 4 + [green] * 2 + [blue] * 2
        self.make_video("shots.mp4", [
            "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "64x48",
            "-framerate", "4", "-i", "pipe:0", "-c:v", "libx264", "-g", "48",
            "-sc_threshold", "0", "-bf", "0", "-video_track_timescale", "1000",
        ], b"".join(bytes(color) * (64 * 48) for color in colors))
        header = "ffconcat version 1.0\n"
        scene = self.root / "scene.ffconcat"
        flat, episode = self.root / "flat.ffconcat", self.root / "episode.ffconcat"
        cases = [
            ("single", "", "file shots.mp4\ninpoint 1\noutpoint 2\n",
             ["0", "0.499", "0.5", "0.999"], [1, 1, 2, 2]),
            ("joined", "file shots.mp4\noutpoint 0.5\n",
             "file shots.mp4\ninpoint 1\noutpoint 1.5\nfile shots.mp4\ninpoint 1.5\noutpoint 2\n",
             ["0.499", "0.5", "1", "1.499"], [0, 1, 2, 2]),
        ]
        for name, prefix, edits, times, channels in cases:
            with self.subTest(name=name):
                scene.write_text(header + edits, encoding="ascii")
                flat.write_text(header + prefix + edits, encoding="ascii")
                episode.write_text(header + prefix + "file scene.ffconcat\n", encoding="ascii")
                reference = self.sample(flat, name + "-flat.jpg", "--times", *times)
                actual = self.sample(episode, name + "-nested.jpg", "--times", *times)
                with Image.open(reference) as expected, Image.open(actual) as sheet:
                    for slot, channel in enumerate(channels):
                        self.assertGreater(expected.getpixel((slot * (expected.width // 4) + 30, 30))[channel], 240)
                    # Compare the PTS labels at episode offsets as well as the pictures.
                    self.assertEqual(sheet.size, expected.size)
                    self.assertIsNone(ImageChops.difference(sheet, expected).getbbox())

    def make_reordered_cut(self, schedule=""):
        # When the next edit begins at 1s, one discarded packet shares the blue frame's PTS.
        colors = [(255, 0, 0)] * 8 + [(0, 255, 0)] * 24
        self.make_video("reordered.mp4", [
            "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "64x48",
            "-framerate", "8", "-i", "pipe:0", "-c:v", "libx264", "-g", "60", "-bf", "3",
            "-x264-params", "b-adapt=0:scenecut=0", "-video_track_timescale", "1000",
        ], b"".join(bytes(color) * (64 * 48) for color in colors))
        self.make_video("blue.mp4", [
            "-f", "lavfi", "-i", "color=blue:s=64x48:r=2", "-frames:v", "1",
            "-c:v", "libx264", "-bf", "0", "-video_track_timescale", "1000",
        ])
        manifest = self.root / "edit.ffconcat"
        manifest.write_text("ffconcat version 1.0\nfile reordered.mp4\noutpoint 1\n" + schedule
                            + "file blue.mp4\n", encoding="ascii")
        return manifest

    def test_trimmed_parent_preserves_nested_stream_ids(self):
        self.make_video("tracks.mp4", [
            "-f", "lavfi", "-i", "color=red:s=64x48:r=4:d=2",
            "-f", "lavfi", "-i", "color=blue:s=64x48:r=4:d=2",
            "-map", "0:v", "-map", "1:v", "-c:v", "libx264", "-bf", "0", "-video_track_timescale", "16384",
        ])
        header = "ffconcat version 1.0\n"
        (self.root / "scene.ffconcat").write_text(
            header + "stream\nexact_stream_id 2\nstream\nexact_stream_id 1\nfile tracks.mp4\noutpoint 1.5\n",
            encoding="ascii")
        episode = self.root / "episode.ffconcat"
        episode.write_text(header + "stream\nexact_stream_id 1\nstream\nexact_stream_id 2\n"
                           "file scene.ffconcat\ninpoint 0.1\noutpoint 0.9\n", encoding="ascii")
        for track, channel in [(0, 0), (1, 2)]:
            with Image.open(self.sample(episode, f"track-{track}.jpg", "--video-track", str(track),
                                        "--times", "0.1500244140625", "0.799")) as sheet:
                for x in (30, sheet.width // 2 + 30):
                    self.assertGreater(sheet.getpixel((x, 30))[channel], 240)
        # The native first frame is tick 2458/16384 after rounding the parent's inpoint.
        for time in ("0", "0.15", "0.8"):
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                self.sample(episode, "gap.jpg", "--times", time)
            self.assertIn(b"No video frame", failure.exception.stderr)

    def test_outpoint_excludes_frames_during_explicit_schedule_gap(self):
        manifest = self.make_reordered_cut("duration 1.75\n")
        with Image.open(self.sample(manifest, "sides.jpg", "--times", "0.999", "1.75")) as sheet:
            self.assertGreater(sheet.getpixel((30, 30))[0], 240)
            self.assertGreater(sheet.getpixel((sheet.width // 2 + 30, 30))[2], 240)
        for time in ("1", "1.125", "1.749"):
            with self.subTest(time=time):
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    self.sample(manifest, time + ".jpg", "--times", time)
                self.assertIn(b"No video frame", failure.exception.stderr)
                self.assertFalse((self.root / (time + ".jpg")).exists())

    def test_last_frame_uses_its_own_packet_at_shared_pts(self):
        manifest = self.make_reordered_cut()
        with Image.open(self.sample(manifest, "hold.jpg", "--times", "0.999", "1", "1.25", "1.499")) as sheet:
            for slot, channel in enumerate([0, 2, 2, 2]):
                self.assertGreater(sheet.getpixel((slot * (sheet.width // 4) + 30, 30))[channel], 240)
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            self.sample(manifest, "end.jpg", "--times", "1.5")
        self.assertIn(b"No video frame", failure.exception.stderr)

    def test_long_track_prefix_has_bounded_diagnostics(self):
        unit = self.make_video("unit.mp4", [
            "-f", "lavfi", "-i", "color=blue:s=32x32:r=25:d=4", "-c:v", "libx264", "-bf", "0",
        ])
        video = self.make_video("long.mp4", [
            "-stream_loop", "-1", "-i", str(unit),
            "-f", "lavfi", "-i", "color=red:s=32x32:r=4:d=3", "-map", "0:v", "-map", "1:v",
            "-c:v:0", "copy", "-c:v:1", "libx264", "-bf:v:1", "3", "-x264-params:v:1", "b-adapt=0",
            "-t", "3600", "-video_track_timescale", "1000000000",
        ])
        run = subprocess.run
        log_sizes = []

        def record_logs(*args, **kwargs):
            result = run(*args, **kwargs)
            log_sizes.append(len(result.stderr))
            return result

        with patch.object(subprocess, "run", side_effect=record_logs):
            self.assertEqual(cut_sheet.ctts_warning_count(self.ffmpeg, video, 1), 0)
        self.assertLess(sum(log_sizes), 16384)
        _, starts, _, base = cut_sheet.frame_timeline([self.ffmpeg, "-i", str(video)], 0, Decimal("0.02"))
        self.assertEqual([tick * base for tick in starts], [0, Decimal("0.04")])

    def test_nanosecond_timebase_and_last_frame(self):
        colors = [(255, 0, 0)] * 8 + [(0, 0, 255)] * 4
        video = self.make_video("nano.mp4", [
            "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "64x48",
            "-framerate", "4", "-i", "pipe:0", "-c:v", "libx264", "-bf", "0",
            "-video_track_timescale", "1000000000",
        ], b"".join(bytes(color) * (64 * 48) for color in colors))
        out = self.sample(video, "tail.jpg", "--times", "2.5", "1.99999", "2.99999")
        with Image.open(out) as sheet:
            cell = sheet.width // 3
            for slot, channel in enumerate([2, 0, 2]):
                self.assertGreater(sheet.getpixel((slot * cell + 30, 30))[channel], 240)

    def test_mixed_aspects_keep_their_single_frame_sizes_in_either_order(self):
        for name, source in [("wide", "color=red:s=320x180"), ("tall", "color=blue:s=180x320")]:
            self.make_video(name + ".mp4", [
                "-f", "lavfi", "-i", source + ":r=4:d=2", "-c:v", "libx264", "-bf", "0",
            ])
        (self.root / "shots.ffconcat").write_text(
            "ffconcat version 1.0\nfile wide.mp4\nfile tall.mp4\n", encoding="ascii")
        video = self.root / "mixed.mkv"
        subprocess.run([self.ffmpeg, "-nostdin", "-v", "error", "-i", "shots.ffconcat",
                        "-c:v", "copy", str(video)], cwd=self.root, capture_output=True, check=True)

        def picture_size(sheet, slot, count, channel):
            cell = sheet.width // count
            picture = sheet.crop((slot * cell, 0, (slot + 1) * cell, sheet.height - 36))
            bounds = picture.getchannel(channel).point(lambda value: 255 if value > 180 else 0).getbbox()
            self.assertIsNotNone(bounds)
            return bounds[2] - bounds[0], bounds[3] - bounds[1]

        samples = [("0.5", "R"), ("2.5", "B")]
        sizes = {}
        for time, channel in samples:
            with Image.open(self.sample(video, channel + ".jpg", "--times", time)) as single:
                sizes[time] = picture_size(single, 0, 1, channel)
        for order in [samples, samples[::-1]]:
            times = [time for time, _ in order]
            with Image.open(self.sample(video, "first-" + times[0] + ".jpg", "--times", *times)) as sheet:
                for slot, (time, channel) in enumerate(order):
                    self.assertEqual(picture_size(sheet, slot, 2, channel), sizes[time])

    def test_dense_portrait_layout(self):
        columns, rows = cut_sheet.sheet_layout(800, 173, 336)
        self.assertGreaterEqual(columns * rows, 800)
        self.assertLessEqual(rows * 336, 65500)
        self.assertEqual(cut_sheet.sheet_layout(8, 173, 336), (4, 2))
        with self.assertRaisesRegex(ValueError, "Split"):
            cut_sheet.sheet_layout(10, 60000, 60000)

    def test_packet_labels_keep_the_selected_video_track(self):
        self.make_video("shots.mp4", [
            "-f", "lavfi", "-i", "color=blue:s=64x48:r=4:d=3",
            "-f", "lavfi", "-i", "color=red:s=64x48:r=4:d=3",
            "-map", "0:v", "-map", "1:v", "-c:v", "libx264", "-bf:v:0", "0", "-bf:v:1", "3",
            "-x264-params:v:1", "b-adapt=0", "-video_track_timescale", "1000000000",
        ])
        manifest = self.root / "labelled.ffconcat"
        manifest.write_text("ffconcat version 1.0\nfile shots.mp4\nfile_packet_metadata scene=interior\n",
                            encoding="ascii")
        with Image.open(self.sample(manifest, "shot.jpg", "--video-track", "0", "--times", "2.5")) as sheet:
            self.assertGreater(sheet.getpixel((30, 30))[2], 240)
        manifest.write_text("ffconcat version 1.0\nfile shots.mp4\nfile_packet_meta scene interior\n",
                            encoding="ascii")
        # The current spelling needs a supporting decoder, which may be the bundled fallback.
        for decoder in {self.ffmpeg, cut_sheet.bundled_ffmpeg()} - {None}:
            probe = subprocess.run([decoder, "-v", "error", "-i", cut_sheet.ffmpeg_input_path(manifest),
                                    "-t", "0", "-f", "null", "-"], capture_output=True)
            if probe.returncode == 0:
                with Image.open(self.sample(manifest, "current-tag.jpg", "--times", "2.5")) as sheet:
                    self.assertGreater(sheet.getpixel((30, 30))[2], 240)
                break
        else:
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                self.sample(manifest, "unsupported-tag.jpg", "--times", "2.5")
            self.assertIn(b"unknown keyword 'file_packet_meta'", failure.exception.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows extended-length paths")
    def test_extended_path_for_decoding_and_track_probe(self):
        video = self.make_video("tracks.mp4", [
            "-f", "lavfi", "-i", "color=blue:s=64x48:r=4:d=1",
            "-map", "0:v", "-map", "0:v", "-c:v", "libx264", "-bf", "0",
        ])
        root = str(self.root.resolve())
        if not root.startswith("\\\\?\\"):
            root = "\\\\?\\UNC\\" + root[2:] if root.startswith("\\\\") else "\\\\?\\" + root
        # Keep the temporary directory's own cleanup inside the extended namespace.
        with TemporaryDirectory(dir=root) as directory:
            folder = Path(directory) / ("a" * 120) / ("b" * 120)
            folder.mkdir(parents=True)
            long_video = folder / "tracks.mp4"
            long_video.write_bytes(video.read_bytes())
            self.assertGreater(len(str(long_video)), 260)
            self.assertEqual(cut_sheet.ctts_warning_count(self.ffmpeg, long_video, 1), 0)
            with Image.open(self.sample(long_video, "long.jpg", "--times", "0.25")) as sheet:
                self.assertGreater(sheet.getpixel((30, 30))[2], 240)

    def test_failed_save_leaves_output_available_for_retry(self):
        out = self.root / "sample.jpg"

        def fail(path, *args, **kwargs):
            Path(path).write_bytes(b"partial")
            raise OSError("write failed")

        with self.assertRaises(OSError):
            cut_sheet.save_new_jpeg(Mock(save=fail), out)
        self.assertFalse(out.exists())
        with Image.new("RGB", (16, 16), "red") as image:
            cut_sheet.save_new_jpeg(image, out)
            original = out.read_bytes()
            with self.assertRaises(FileExistsError):
                cut_sheet.save_new_jpeg(image, out)
        self.assertEqual(original, out.read_bytes())

    def test_unsupported_hard_links_leave_no_partial_jpeg(self):
        output = self.root / "contact.jpg"
        with Image.new("RGB", (16, 16), "blue") as sheet:
            with patch.object(cut_sheet, "os", wraps=os) as posix:
                posix.name = "posix"
                posix.link.side_effect = OSError(errno.EOPNOTSUPP, "hard links unavailable")
                with self.assertRaisesRegex(OSError, "output directory"):
                    cut_sheet.save_new_jpeg(sheet, output)
            self.assertFalse(output.exists())
            cut_sheet.save_new_jpeg(sheet, output)
        with Image.open(output) as result:
            result.verify()


if __name__ == "__main__":
    unittest.main()
