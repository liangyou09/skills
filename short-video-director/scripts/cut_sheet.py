"""Extract a contact sheet at requested presentation times (seconds)."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import errno
from fractions import Fraction
from functools import lru_cache
from itertools import groupby, takewhile
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont

# The embeddable Windows runtime can omit the entry point's directory from sys.path.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from concat_edits import (UnknownDuration, first_source, is_concat_script, locate_frames,
                          read_edits)
from concat_tracks import DISPLAY_MATRIX, concat_display_filter, independently_decodable, source_stream_index


def bundled_ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return None


def ffmpeg_executable():
    executable = shutil.which("ffmpeg") or bundled_ffmpeg()
    if not executable:
        raise SystemExit("Install FFmpeg on PATH or install imageio-ffmpeg.")
    return executable


class DecoderCompatibilityError(ValueError):
    """Another FFmpeg build may be able to read this input correctly."""


class DecoderTimingError(DecoderCompatibilityError):
    """The demuxer or decoder could not supply trustworthy presentation times."""


LOG_COLOR = re.compile(rb"\x1b\[[0-9;]*m")
MOV_CONTEXT = rb"(?:mov(?:,\w+)*|in#0(?:/mov(?:,\w+)*)?)"
MOV_WARNING = re.compile(rb"^\[" + MOV_CONTEXT + rb" @ ([^\]]+)\] CTTS invalid$")
INPUT_FORMAT = re.compile(rb"^Input #0, (\S+), from ")
DISPLAY_PTS = "setpts='if(isnan(PREV_OUTPTS),PTS,max(PTS,PREV_OUTPTS))',"


def ffmpeg_input_path(path):
    native = str(path)
    if os.name == "nt" and native.startswith(("\\\\?\\", "\\\\.\\")):
        return native  # Win32 namespace prefixes require their native separators.
    return path.as_posix()


def ctts_warning_count(executable, path, limit, *, allow_unwarned=False):
    # MOV reads each track's CTTS before creating the next stream. Limit the header
    # probe to a prefix of tracks so FFmpeg attributes its own warning without a packet trace.
    if limit == 0:
        return 0
    command = [executable, "-nostdin", "-hide_banner", "-loglevel", "repeat+warning",
               "-max_streams", str(limit), "-i", ffmpeg_input_path(path), "-map", f"0:{limit - 1}",
               "-t", "0", "-c", "copy", "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True)
    lines = LOG_COLOR.sub(b"", result.stderr).splitlines()
    stopped_at_limit = re.compile(
        rb"^\[" + MOV_CONTEXT + rb" @ [^\]]+\] Number of streams exceeds max_streams parameter \(%d\)" % limit)
    limited = any(stopped_at_limit.match(line) for line in lines)
    count = sum(bool(MOV_WARNING.fullmatch(line)) for line in lines)
    # When the full header was read, the warning that triggered this probe must be present.
    if not limited and (result.returncode or (not count and not allow_unwarned)):
        raise DecoderTimingError("Could not verify the selected track's composition timestamps. Try a newer FFmpeg.")
    return count


def seconds_arg(text):
    try:
        seconds = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("Expected a time in seconds.")
    if not seconds.is_finite() or seconds < 0:
        raise argparse.ArgumentTypeError("Times must be finite and nonnegative.")
    return seconds


def packet_end_time(input_command, last_start):
    # Older showinfo filters omit duration. Use the matching packet, even with reordered B-frames.
    result = subprocess.run(input_command + ["-c:v", "copy", "-avoid_negative_ts", "disabled", "-f", "framecrc", "-"],
                            capture_output=True, check=True)
    end = last_start
    for line in result.stdout.decode("ascii").splitlines():
        if line.startswith("#tb 0:"):
            time_base = Fraction(line.split(":", 1)[1].strip())
        elif line.startswith("0,"):
            _, _, pts, duration, *_ = line.split(",")
            if int(pts) * time_base == last_start and int(duration) > 0:
                end = last_start + int(duration) * time_base
    return end


def frame_timeline(input_command, track, latest, stream_index=None, *, frame_filter="", warning_sources=None,
                   display_filter=None):
    if stream_index is not None:
        selection = ["-map", f"0:{stream_index}"]
    elif track is not None:
        selection = ["-map", f"0:V:{track}"]
    else:
        selection = []
    source = Path(input_command[input_command.index("-i") + 1])
    command = input_command + ["-loglevel", "repeat+info", "-nostats", *selection, "-an", "-sn", "-dn",
                               "-vf", frame_filter + "showinfo=checksum=0", "-c:v", "wrapped_avframe", "-f", "null", "-"]
    starts = []
    stream = time_base = None
    duration = 0
    source_format = None
    ctts_warning = False
    in_input_header = selected_header = member_matrix = False
    exit_code = 0
    diagnostics = deque(maxlen=8)
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        try:
            for line in process.stderr:
                line = LOG_COLOR.sub(b"", line)
                # Some FFmpeg autorotation diagnostics omit their final newline; the
                # following showinfo configuration then arrives without a filter prefix.
                if b"config in time_base:" in line and (stream is not None or line.startswith(b"[Parsed_showinfo_")):
                    config = re.search(rb"config in time_base:\s*(\d+/\d+),\s*frame_rate:\s*\d+/\d+\s*$", line)
                    if config:
                        time_base = Fraction(config[1].decode("ascii"))
                        last_requested_tick = Fraction(latest) / time_base
                        continue
                if not line.startswith(b"[Parsed_showinfo_"):
                    diagnostics.append(line)
                    if line.startswith(b"Input #0,"):
                        in_input_header = display_filter == ""
                        header = INPUT_FORMAT.match(line)
                        if header:
                            source_format = header[1].split(b",")[0]
                    elif in_input_header:
                        if line.startswith((b"Stream mapping:", b"Output #0,")):
                            in_input_header = False
                        elif line.lstrip().startswith(b"Stream #0:"):
                            entry = re.match(rb"\s*Stream #0:(\d+)\b", line)
                            selected_header = entry is not None and int(entry[1]) == stream_index
                        elif selected_header and DISPLAY_MATRIX.match(line):
                            member_matrix = True
                    if b"CTTS invalid" in line and MOV_WARNING.fullmatch(line.rstrip()):
                        ctts_warning = True
                    if stream is None:
                        mapping = re.match(rb"\s*Stream #0:(\d+).*? -> #0:0\b", line)
                        if mapping:
                            stream = int(mapping[1])
                    continue
                frame = re.search(rb"\bn:\s*\d+\s+pts:\s*(-?\d+)", line)
                if not frame:
                    continue
                if time_base is None:
                    raise DecoderTimingError("FFmpeg did not report the decoded frame time base.")
                # Read decoder PTS before output encoding can round or clamp it.
                tick = int(frame[1])
                if starts and tick < starts[-1]:
                    raise DecoderTimingError("Decoder returned out-of-order presentation times. Try a newer FFmpeg.")
                starts.append(tick)
                if tick > last_requested_tick:
                    break  # This frame bounds the last request, including a VFR hold.
                length = re.search(rb"\bduration:\s*(\d+)", line)
                duration = int(length[1]) if length else 0
            else:
                exit_code = process.wait()
        finally:
            if process.poll() is None:
                process.terminate()

    if ctts_warning and stream is not None:
        if warning_sources is not None:
            try:
                tracks = [(physical, source_stream_index(input_command[0], physical, layers, stream))
                          for physical, layers in warning_sources]
            except ValueError as error:
                raise DecoderTimingError(str(error)) from error
        elif source_format == b"mov":
            tracks = [(source, stream)]
        else:
            raise DecoderTimingError("Could not verify the selected track's composition timestamps. Try a newer FFmpeg.")
        for physical, index in tracks:
            through_track = ctts_warning_count(input_command[0], physical, index + 1,
                                               allow_unwarned=warning_sources is not None)
            if through_track and through_track != ctts_warning_count(input_command[0], physical, index):
                raise DecoderTimingError("FFmpeg rejected the selected track's composition timestamps. Try a newer FFmpeg.")
    if exit_code:
        message = b"".join(diagnostics).decode(errors="replace").strip() or "FFmpeg failed"
        if "unknown keyword 'option'" in message:
            raise DecoderCompatibilityError(message)
        raise ValueError(message)
    if not starts or stream is None:
        raise ValueError("No video frames found on the selected track.")
    mapped_input = input_command + ["-map", f"0:{stream}"]
    last_start = starts[-1] * time_base
    end_time = last_start
    if latest > last_start:
        end_time = last_start + duration * time_base if duration else packet_end_time(mapped_input, last_start)
    # Apply the virtual track transform on thumbnail decode. Without a static matrix
    # keep FFmpeg's normal handling of per-frame orientation (e.g. H.264 SEI).
    if display_filter or member_matrix:
        mapped_input.insert(mapped_input.index("-i"), "-noautorotate")
    return mapped_input, starts, end_time, time_base


def read_thumbnails(input_command, wanted, time_base, repeats, frame_filter=""):
    # A fixed transparent canvas lets a PNG sequence carry different display shapes across cuts.
    scale = ("scale=w='max(1,round(300*min(1,dar)))':"
             "h='max(1,round(300*min(1,1/dar)))',setsar=1,"
             "format=rgb24,format=rgba,pad=300:300:0:0:color=black@0")
    frames = {}
    sync = ["-fps_mode", "passthrough"]
    # Adjacent requested frames need only one selection expression, even for a whole shot.
    runs = []
    for selected, group in groupby(repeats, key=wanted.__contains__):
        if selected:
            runs.append(list(group))
    with TemporaryDirectory(prefix="cut-sheet-") as directory:
        for offset in range(0, len(runs), 64):
            batch = runs[offset:offset + 64]
            select = "+".join(f"between(pts,{run[0]},{run[-1]})" for run in batch)
            filters = frame_filter + f"settb={time_base},trim=end_pts={batch[-1][-1] + 1},select='{select}',{scale}"
            pattern = str(Path(directory) / f"{offset}-%d.png")
            output = ["-enc_time_base", "1:1000", "-start_number", "0", pattern]
            command = input_command + ["-vf", filters]
            try:
                subprocess.run(command + sync + output, capture_output=True, check=True)
            except subprocess.CalledProcessError as error:
                if b"Unrecognized option 'fps_mode'" not in error.stderr:
                    raise
                sync = ["-vsync", "0"]
                subprocess.run(command + sync + output, capture_output=True, check=True)
            number = 0
            for run in batch:
                for tick in run:
                    # Several decoded frames can share a PTS. The last is the displayed one.
                    number += repeats[tick]
                    path = Path(directory) / f"{offset}-{number - 1}.png"
                    with Image.open(path) as frame:
                        bounds = frame.getchannel("A").getbbox()
                        frames[tick] = frame.crop(bounds).convert("RGB")
    return frames


def concat_video_stream(executable, path, track=None, options=(), *, display=False):
    # Let the native demuxer validate all directives and choose the virtual video stream.
    selection = [] if track is None else ["-map", f"0:V:{track}"]
    command = [executable, "-nostdin", "-hide_banner", "-loglevel", "info", *options, "-i", ffmpeg_input_path(path),
               *selection, "-an", "-sn", "-dn", "-c", "copy", "-frames:v", "0", "-f", "framecrc", "-"]
    result = subprocess.run(command, capture_output=True)
    log = LOG_COLOR.sub(b"", result.stderr)
    if result.returncode:
        message = log.decode(errors="replace").strip()
        if "unknown keyword 'file_packet_meta'" in message:
            raise DecoderCompatibilityError(message)
        if b"Operation not permitted" in log and not options and is_concat_script(path):
            entries = read_edits(path).entries
            if entries and entries[0].inpoint is not None and is_concat_script(entries[0].source):
                # Some concat/raw combinations report EPERM even for a seek to zero.
                # Verify the complete manifest again in native safe mode, omitting only
                # the first input's seek for this header probe. Keep every trim for sampling.
                with ExitStack() as scratch:
                    folder = Path(scratch.enter_context(TemporaryDirectory(prefix="cut-header-")))
                    link_directory(scratch, folder / "media", path.absolute().parent)
                    lines = []
                    count = 0
                    for line in path.read_bytes().splitlines(keepends=True):
                        directive = line.split(None, 1)[:1]
                        if directive == [b"file"]:
                            name = entries[count].source.relative_to(path.parent).as_posix()
                            line = os.fsencode(f"file 'media/{name}'\n")
                            count += 1
                        elif count == 1 and directive == [b"inpoint"]:
                            continue
                        lines.append(line)
                    header = folder / "header.ffconcat"
                    header.write_bytes(b"".join(lines))
                    return concat_video_stream(executable, header, track, display=display)
        if b"Illegal seek" in log and not options and is_concat_script(path):
            # FFmpeg cannot seek into some nested lists until all durations are declared.
            # The first member still defines the virtual streams. The edit resolver handles seeking.
            leaf, streams = first_source(path)
            # Even an undeclared concat can expose different display side data than the
            # physical file. Reproduce the virtual header on builds with that behavior.
            with stream_input(leaf, streams or ((b"",) if display else ())) as (header, header_options):
                return concat_video_stream(executable, header, track, header_options, display=display)
        raise ValueError(message)
    mapping = re.search(rb"^\s*Stream #0:(\d+).*? -> #0:0\b", log, re.MULTILINE)
    clock = re.search(rb"^#tb 0:\s*(\d+/\d+)", result.stdout, re.MULTILINE)
    if not mapping or not clock:
        raise ValueError("No video stream found in the concat manifest.")
    index = int(mapping[1])
    time_base = Fraction(clock[1].decode("ascii"))
    if display:
        return index, time_base, concat_display_filter(executable, ffmpeg_input_path(path), options, index, log)
    return index, time_base


@dataclass(frozen=True)
class FrameRequest:
    slot: int
    position: Fraction  # Episode time, or its left limit for an outgoing picture.
    local: Fraction
    earliest: Fraction
    route: tuple = ()
    before: bool = False


def sample_frames(executable, path, track, times):
    source = [executable, "-nostdin", "-hide_banner", "-v", "error"]
    samples = [None] * len(times)

    def sample_input(options=(), stream_index=None, frame_filter=""):
        command = [*source, *options, "-i", ffmpeg_input_path(path)]
        requests = [FrameRequest(slot, Fraction(t), Fraction(t), None) for slot, t in enumerate(times)]
        sample_source(command, requests, track, stream_index, times, samples, frame_filter)
        return samples

    if not is_concat_script(path):
        return sample_input()
    stream_index, base, display_filter = concat_video_stream(executable, path, track, display=True)

    def check_first_file(member):
        leaf, _ = first_source(member)
        if not leaf.is_file():
            raise FileNotFoundError(f"Missing concat source: {leaf}")

    def validate(child):
        if child != path:
            try:
                concat_video_stream(executable, child)
            except ValueError:
                check_first_file(child)
                raise

    @lru_cache(None)
    def has_video_packet(member, streams, lower, upper):
        # Stream copy retains non-key packets which may require decoder history.
        index = source_stream_index(executable, member, streams, stream_index)
        command = [*source, "-copyts", "-i", ffmpeg_input_path(member), "-map", f"0:{index}", "-c", "copy",
                   "-copyinkf", "-avoid_negative_ts", "disabled", "-f", "framecrc", "-"]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            time_base = None
            saw_packet = False
            try:
                for line in process.stdout:
                    if line.startswith(b"#tb 0:"):
                        time_base = Fraction(line.split()[-1].decode("ascii"))
                    elif line.startswith(b"0,") and time_base is not None:
                        dts, pts = map(int, line.split(b",", 3)[1:3])
                        time = pts * time_base
                        if (lower is None or lower <= time) and (upper is None or time < upper):
                            return True
                        saw_packet = True
                        # Reordered packets can have an earlier PTS until DTS reaches the cut.
                        if upper is not None and dts * time_base >= upper:
                            return False
                return False if process.wait() == 0 and saw_packet else None
            finally:
                if process.poll() is None:
                    process.terminate()

    natural_floors = {}
    try:
        locations, packet_edits, successor, previous_frame = locate_frames(
            executable, path, times, validate, base, measure=False, has_video_packet=has_video_packet,
            natural_floors=natural_floors)
    except UnknownDuration:
        natural_floors.clear()
        with ExitStack() as scratch:
            prefix = unedited_prefix(path, scratch)
            if prefix == path:
                try:
                    return sample_input(("-copyts",), stream_index, DISPLAY_PTS)
                except DecoderTimingError:
                    pass  # Attribute timing warnings to the physical edit and track.
            queries = {}
            locations, packet_edits, successor, previous_frame = locate_frames(
                executable, path, times, validate, base, measure=True, prefix_queries=queries,
                has_video_packet=has_video_packet, natural_floors=natural_floors)
            initial, history = {}, {}
            prefix_requests = defaultdict(dict)
            for (member, index, layers, start), candidates in queries.items():
                candidate = prefix if (member, index) == (path, 0) else unedited_prefix(member, scratch, index)
                if candidate is None:
                    continue
                projected, options = scratch.enter_context(stream_input(candidate, layers))
                probe = [*source, *options, "-copyts", "-i", ffmpeg_input_path(projected)]
                try:
                    latest = max(position for _, position in candidates) - start
                    _, starts, end, tick = frame_timeline(probe, track, latest, stream_index, frame_filter=DISPLAY_PTS)
                except ValueError:
                    continue  # A prefix without trustworthy frames cannot establish coverage.
                for slot, member_time in candidates:
                    local = member_time - start
                    if local >= starts[0] * tick and (local <= starts[-1] * tick or local < end):
                        _, leaf_time, earliest, _, route = locations[slot]
                        position = Fraction(times[slot])
                        ancestors = takewhile(lambda step: step[0] != member, route)
                        preceding = index != 0 or any(step[1] for step in ancestors)
                        # When other edits precede a raw window, their packets may advance
                        # the estimated clock beyond their actual cut. Prefer the known cut.
                        root_requests = history if preceding else initial
                        root_requests[slot] = FrameRequest(
                            slot, position, position, position + earliest - leaf_time)
                        if index or member != path:
                            prefix_requests[member, index, layers][slot] = FrameRequest(
                                slot, position, local, local + earliest - leaf_time)
            contexts = [(path, 0, (), initial, False)]
            contexts.extend((*key, requests, False) for key, requests in prefix_requests.items())
            contexts.append((path, 0, (), history, True))
            for member, index, layers, by_slot, use_history in contexts:
                pending = [req for req in by_slot.values() if samples[req.slot] is None]
                if not pending:
                    continue
                # Retain all subsequent packets: a trailing B picture can require lookahead.
                suffix = concat_suffix(member, index, scratch) if index else member
                projected, options = scratch.enter_context(stream_input(suffix, layers))
                filters = DISPLAY_PTS
                if use_history:
                    # An earlier edit may still supply decoder references. Restrict its
                    # displayed pictures to its scheduled interval when replaying that history.
                    options = (*options, "-segment_time_metadata", "1")
                    filters = "select=concatdec_select," + filters
                command = [*source, *options, "-copyts", "-i", ffmpeg_input_path(projected)]
                try:
                    sample_source(command, pending, track, stream_index, times, samples, filters,
                                  partial=True, display_filter=display_filter if projected != path else None)
                except (ValueError, subprocess.CalledProcessError):
                    pass  # Try the next proven child, then the physical edit for any remaining slots.

    @lru_cache(None)
    def independent(member, streams):
        with stream_input(member, streams) as (probe_path, options):
            ready = independently_decodable(executable, ffmpeg_input_path(probe_path), stream_index, options)
        if not ready:
            check_first_file(member)
        return ready

    def enqueue(groups, slot, position, location, before=False):
        if location is None:
            raise ValueError(f"No video frame at {times[slot]}s")
        member, local, earliest, streams, route = location
        needs_history = any(index for _, index, _ in route) and not independent(member, streams)
        try:
            after = successor(route) if not needs_history else None
            needs_lookahead = after and not independent(*after)
        except (UnknownDuration, FileNotFoundError):
            # An unplaced or offline later edit supplies no decoder packets.
            needs_lookahead = False
        key = None if needs_history or needs_lookahead else (member, streams)
        groups[key].append(FrameRequest(slot, position, local, earliest, route, before))

    manifest = lru_cache(None)(read_edits)

    @lru_cache(None)
    def flat_input():
        return all(not is_concat_script(edit.source) for edit in manifest(path).entries)

    def decode_group(key, requests):
        with ExitStack() as scratch:
            if key is not None:
                member, streams = key
                source_path, options = scratch.enter_context(stream_input(member, streams))
                command = [*source, *options, "-copyts", "-i", ffmpeg_input_path(source_path)]
                physical = [replace(req, earliest=natural_floors.get(req.route, req.earliest)) for req in requests]
                missing = sample_source(command, physical, track, stream_index, times, samples,
                                        warning_sources=(key,), successor=successor, display_filter=display_filter)
                missing_slots = {req.slot for req in missing}
                return [req for req in requests if req.slot in missing_slots]

            # Keep one decoder running across cuts. Later packets can change which B
            # picture is displayed at a repeated PTS, even within the preceding file.
            routes = {req.route for req in requests}
            if flat_input():
                source_path, origin = path, 0
                row_ids = {}
                options = ("-segment_time_metadata", "1")
                geometry = None  # Native concat already supplies the virtual track's display matrix.
            else:
                source_path, origin, row_ids = packet_input(scratch, packet_edits(), routes, independent)
                options = ("-safe", "0", "-protocol_whitelist", "file")
                geometry = display_filter
            command = [*source, *options, "-copyts", "-i", ffmpeg_input_path(source_path)]
            warnings = set()
            for route in routes:
                parent, index, layers = route[-1]
                warnings.add((manifest(parent).entries[index].source, layers))
            floors = {req.slot: req.position + natural_floors[req.route] - req.local - origin
                      for req in requests if req.route in natural_floors and req.route in row_ids}
            requests = [replace(req, local=req.position - origin,
                                earliest=req.position + req.earliest - req.local - origin) for req in requests]
            missing = sample_source(command, requests, track, stream_index, times, samples,
                                    "select=concatdec_select," + DISPLAY_PTS, warnings, successor,
                                    display_filter=geometry, continuous=True)
            # Only the incoming file's own pictures may precede its natural join by
            # a fraction of a tick. Limit this replay by row identity after decoding,
            # so an earlier file can supply references but cannot supply a thumbnail.
            retry = defaultdict(list)
            for req in missing:
                if req.slot in floors:
                    retry[row_ids[req.route]].append(replace(req, earliest=floors[req.slot]))
            for row, candidates in retry.items():
                filters = f"metadata=mode=select:key=cut_sheet.row:value={row}," + DISPLAY_PTS
                try:
                    sample_source(command, candidates, track, stream_index, times, samples, filters,
                                  warnings, successor, partial=True, display_filter=geometry)
                except ValueError as error:
                    if str(error) != "No video frames found on the selected track.":
                        raise
            for req in missing:
                picture = samples[req.slot]
                if picture is not None and picture[1] >= origin + req.earliest:
                    samples[req.slot] = None  # Only restore the fractional interval excluded by the scheduled cut.
            return [req for req in missing if samples[req.slot] is None]

    def trim_precedes_video(member, streams, inpoint):
        return has_video_packet(member, streams, None, inpoint) is False

    groups = defaultdict(list)
    for slot, location in enumerate(locations):
        if samples[slot] is None:
            enqueue(groups, slot, Fraction(times[slot]), location)
    while groups:
        outgoing = defaultdict(list)
        for key, requests in groups.items():
            for req in decode_group(key, requests):
                # Audio can lead the first video frame. Resolve the last picture before the join.
                boundary = req.position + req.earliest - req.local
                prior = previous_frame(req.route, boundary, trim_precedes_video)
                enqueue(outgoing, req.slot, boundary, prior, before=True)
        groups = outgoing
    return samples


def concat_suffix(path, start_index, scratch):
    """Retain the native directives and packet order from a known cut to the end."""
    manifest = read_edits(path)
    folder = Path(scratch.enter_context(TemporaryDirectory(prefix="cut-suffix-")))
    link_directory(scratch, folder / "media", path.absolute().parent)
    kept = []
    index = -1
    for line in path.read_bytes().splitlines(keepends=True):
        key = line.split(None, 1)[:1]
        if key == [b"file"]:
            index += 1
            if index >= start_index:
                name = manifest.entries[index].source.relative_to(path.parent).as_posix()
                kept.append(os.fsencode(f"file 'media/{name}'\n"))
        elif index >= start_index or not key or key[0] not in {
                b"inpoint", b"outpoint", b"duration", b"file_packet_meta", b"file_packet_metadata"}:
            kept.append(line)
    suffix = folder / "suffix.ffconcat"
    suffix.write_bytes(b"".join(kept))
    return suffix


def unedited_prefix(path, scratch, start_index=0):
    """Preserve native nested clocks and stream declarations up to the first edit."""
    folder = None
    generated = 0

    def visit(member, parents):
        nonlocal folder, generated
        if not is_concat_script(member):
            return member
        if member in parents:
            raise ValueError(f"Recursive concat manifest: {member}")
        manifest = read_edits(member)
        prefix = []
        first = start_index if not parents else 0
        for edit in manifest.entries[first:]:
            if edit.inpoint is not None or edit.outpoint is not None or edit.duration is not None:
                break
            child = visit(edit.source, parents + (member,))
            if child is not None:
                prefix.append(child)
            if child != edit.source:
                break
        else:
            if first == 0:
                return member
        if not prefix:
            return None
        if folder is None:
            folder = Path(scratch.enter_context(TemporaryDirectory(prefix="cut-prefix-")))
            link_directory(scratch, folder / "media", path.absolute().parent)
        generated += 1
        destination = folder / f"prefix-{generated}.ffconcat"
        lines = []
        for child in prefix:
            name = child.name if child.parent == folder else "media/" + child.relative_to(path.parent).as_posix()
            lines.append(f"file '{name}'\n")
        destination.write_bytes(b"ffconcat version 1.0\n" + manifest.streams + os.fsencode("".join(lines)))
        return destination

    return visit(path, ())


def packet_input(scratch, edits, routes, independent):
    """Build the physical decode window when an original nested list cannot seek into its children."""
    pending = set(routes)
    rows = []
    try:
        for edit in edits:
            last = not pending and independent(edit.source, edit.streams)
            rows.append(edit)
            pending.discard(edit.route)
            if last:
                break  # Include the next decoder start so the preceding GOP drains in context.
    except FileNotFoundError:
        if pending:
            raise  # This source lies on the decode path to a requested edit.
    if pending:
        raise ValueError("Could not locate the requested video edit in the packet sequence.")
    # An independently decodable key picture can still inherit FFmpeg's timestamp
    # estimation from earlier packets. Keep the common prefix once for the whole batch.
    # The first physical input always starts at zero in a new concat demuxer.
    origin = rows[0].standalone_origin
    folder = Path(scratch.enter_context(TemporaryDirectory(prefix="cut-packets-")))
    lines = ["ffconcat version 1.0"]
    row_ids = {edit.route: i for i, edit in enumerate(rows)}

    def selection_tags(edit):
        tags = [f"file_packet_metadata lavf.concatdec.start_time={int((edit.start - origin) * 1_000_000)}",
                f"file_packet_metadata cut_sheet.row={row_ids[edit.route]}"]
        if edit.visible_end is not None:
            length = max(0, edit.visible_end - edit.start)
            tags.append(f"file_packet_metadata lavf.concatdec.duration={int(length * 1_000_000)}")
        return tags

    previous_start = None
    for i, (_, members) in enumerate(groupby(rows, key=lambda e: e.route[:-1] if e.native_scene else e.route)):
        group = list(members)
        edit = group[0]
        start = round((edit.packet_start - origin) * 1_000_000) if i else 0
        if previous_start is not None:
            lines.append(f"duration {start - previous_start}us")
        previous_start = start
        if edit.native_scene:
            scene = edit.route[-1][0]
            alias = f"media-{i}"
            link_directory(scratch, folder / alias, scene.absolute().parent)
            nested = ["ffconcat version 1.0"]
            for j, member in enumerate(group):
                if j:
                    delta = member.start - group[j - 1].start
                    nested.append(f"duration {int(delta * 1_000_000)}us")
                name = member.source.relative_to(scene.parent).as_posix()
                nested.append(f"file '{alias}/{name}'")
                nested.extend(selection_tags(member))
            child = folder / f"scene-{i}.ffconcat"
            child.write_bytes(os.fsencode("\n".join(nested) + "\n"))
            lines.append(f"file '{child.name}'")
            continue
        trim = [f"{key} {int(value * 1_000_000)}us" for key, value in
                (("inpoint", edit.inpoint), ("outpoint", edit.outpoint)) if value is not None]
        projected, _ = scratch.enter_context(stream_input(edit.source, edit.streams, nested=True, trim=trim))
        name = ffmpeg_input_path(projected.absolute()).replace("'", "'\\''")
        lines.append(f"file 'file:{name}'")
        if not edit.streams:
            lines.extend(trim)
        # These are the concat demuxer's frame-selection tags. A scheduling override
        # shifts the next input but only an actual outpoint should stop packet reads.
        lines.extend(selection_tags(edit))
    result = folder / "packets.ffconcat"
    result.write_bytes(os.fsencode("\n".join(lines) + "\n"))
    return result, origin, row_ids


@contextmanager
def stream_input(path, declarations, nested=False, trim=()):
    if not declarations:
        yield path, ()
        return
    with ExitStack() as scratch:
        folder = Path(scratch.enter_context(TemporaryDirectory(prefix="cut-streams-")))
        projected = project_streams(path, declarations, folder, scratch, nested, trim)
        yield projected, ("-safe", "0", "-protocol_whitelist", "file")


def link_directory(scratch, link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        scratch.callback(link.rmdir)
    else:
        scratch.callback(link.unlink)


def project_streams(path, declarations, folder, scratch, nested, trim=()):
    # Keep codec hints and exact_stream_id routing in FFmpeg. Each layer has a single
    # input, so packets and warnings from earlier or later edits cannot enter it.
    name = "file:" + ffmpeg_input_path(path.absolute()).replace("'", "'\\''")
    if len(declarations) > 1 or nested:
        # Nested demuxers use their own safe-filename policy. Give every generated
        # list a portable relative name while keeping the original media and its sidecars together.
        link_directory(scratch, folder / "media", path.absolute().parent)
        name = "media/" + path.name
    for index, streams in enumerate(reversed(declarations)):
        content = b"ffconcat version 1.0\n" + streams + os.fsencode(f"file '{name}'\n")
        if index == 0 and trim:
            # Seek the physical media inside the innermost projection. The generated
            # one-file wrappers may have no seekable concat index of their own.
            content += ("\n".join(trim) + "\n").encode("ascii")
        path = folder / f"tracks-{index}.ffconcat"
        path.write_bytes(content)
        name = path.name
    return path


def sample_source(source, requests, track, stream_index, times, samples, frame_filter="", warning_sources=None,
                  successor=None, *, partial=False, display_filter=None, continuous=False):
    latest = max(req.local for req in requests)
    command, starts, end, base = frame_timeline(source, track, latest, stream_index=stream_index,
                                                 frame_filter=frame_filter, warning_sources=warning_sources,
                                                 display_filter=display_filter)
    selected = []
    missing = []
    for req in requests:
        tick = req.local / base
        index = (bisect_left if req.before else bisect_right)(starts, tick) - 1
        if index < 0 and req.route:
            missing.append(req)
            continue
        # The previous picture remains displayed up to the next edit. The resolver has
        # already excluded any explicit outpoint or nested gap at the requested time.
        past_end = req.local > end if req.before else req.local >= end
        if index < 0 or (tick > starts[-1] and past_end and not (successor and successor(req.route, visible=True))):
            if partial:
                continue
            raise ValueError(f"No video frame at {times[req.slot]}s")
        chosen = starts[index]
        if req.earliest is not None and chosen * base < req.earliest:
            if partial:
                continue
            if continuous:
                # This is an earlier edit's picture. Its cut must permit a hold
                # before using it, just as when a standalone clip starts with audio.
                missing.append(req)
                continue
            raise ValueError(f"No video frame at {times[req.slot]}s")
        selected.append((req, chosen))
    if selected:
        filters = frame_filter + (display_filter or "")
        frames = read_thumbnails(command, {tick for _, tick in selected}, base, Counter(starts), filters)
        for req, chosen in selected:
            samples[req.slot] = frames[chosen], req.position + chosen * base - req.local
    return missing


def sheet_layout(count, cell_width, cell_height):
    # libjpeg limits either dimension to 65,500 pixels. Widen dense sheets before allocating them.
    max_rows = 65500 // cell_height
    max_columns = 65500 // cell_width
    if count > max_rows * max_columns:
        raise ValueError("Too many timestamps for one JPEG. Split --times across multiple output files.")
    columns = max(min(4, count, max_columns), math.ceil(count / max_rows))
    return columns, math.ceil(count / columns)


def save_new_jpeg(sheet, output):
    # Publish only a completed encoding, without replacing a concurrent writer's file.
    with TemporaryDirectory(dir=output.parent) as directory:
        ready = Path(directory) / "sheet.jpg"
        sheet.save(ready, "JPEG", quality=93)
        if os.name == "nt":
            os.rename(ready, output)  # Windows rename fails if the target exists.
        else:
            try:
                os.link(ready, output)
            except OSError as error:
                if error.errno not in {errno.EOPNOTSUPP, errno.EPERM, errno.ENOSYS}:
                    raise
                raise OSError(error.errno, "Cannot publish the JPEG atomically here. "
                              "Choose an output directory that permits hard links.", str(output)) from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--times", type=seconds_arg, nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--video-track", type=int, help="Select a non-cover video track by zero-based index.")
    args = parser.parse_args()
    if args.output.suffix.lower() not in {".jpg", ".jpeg"}:
        parser.error("Output must be a new .jpg or .jpeg file.")
    if args.output.exists():
        parser.error(f"Output exists: {args.output}")
    if args.video_track is not None and args.video_track < 0:
        parser.error("--video-track must be nonnegative.")
    executable = ffmpeg_executable()
    try:
        samples = sample_frames(executable, args.source, args.video_track, args.times)
    except DecoderCompatibilityError:
        alternative = bundled_ffmpeg()
        if not alternative or os.path.realpath(alternative) == os.path.realpath(executable):
            raise
        samples = sample_frames(alternative, args.source, args.video_track, args.times)
    labels = [(f"Req {seconds} s", f"PTS {float(pts):.6f} s")
              for seconds, (_, pts) in zip(args.times, samples)]
    font = ImageFont.load_default()
    width = max(frame.width for frame, _ in samples)
    height = max(frame.height for frame, _ in samples)
    measure = ImageDraw.Draw(Image.new("L", (1, 1)))
    label_width = max(math.ceil(measure.textlength(line, font=font)) for pair in labels for line in pair)
    cell_width = max(width, label_width + 6) + 4
    cell_height = height + 36
    columns, rows = sheet_layout(len(args.times), cell_width, cell_height)
    sheet = Image.new("RGB", (columns * cell_width, rows * cell_height), "#19191c")
    draw = ImageDraw.Draw(sheet)
    for slot, (frame, _) in enumerate(samples):
        x = slot % columns * cell_width
        y = slot // columns * cell_height
        sheet.paste(frame, (x, y))
        draw.multiline_text((x + 3, y + height + 2), "\n".join(labels[slot]), font=font, fill="white")
    save_new_jpeg(sheet, args.output)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.stderr.decode(errors="replace").strip() or "FFmpeg failed")
    except (OSError, ValueError) as error:
        raise SystemExit(str(error))
