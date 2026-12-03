"""Resolve requested times in local ffconcat edits before decoding video frames."""
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import os
from operator import ge, gt
from pathlib import Path
import re
import shlex

from concat_clock import measured_duration, probe_clock


def is_concat_script(path):
    # The concat demuxer auto-detects its signature, independently of the extension.
    if path.is_file():
        with path.open("rb") as source:
            return source.read(20) == b"ffconcat version 1.0"
    return False


def edit_time(value):
    # FFmpeg duration fields have microsecond precision, including HH:MM:SS fractions.
    sign = -1 if value.startswith("-") else 1
    value = value.lstrip("+-")
    unit = re.search(r"(us|ms|s)$", value)
    scale = {"us": 1, "ms": 1000, "s": 1000000}[unit[0] if unit else "s"]
    fields = (value[:unit.start()] if unit else value).split(":")
    seconds = Fraction(0)
    for field in fields:
        seconds = seconds * 60 + Fraction(field)
    return Fraction(sign * int(seconds * scale), 1000000)


@dataclass
class Edit:
    source: Path
    inpoint: Fraction = None
    outpoint: Fraction = None
    duration: Fraction = None


@dataclass
class Manifest:
    entries: list
    streams: bytes


@dataclass(frozen=True)
class PacketEdit:
    source: Path
    inpoint: Fraction
    outpoint: Fraction
    streams: tuple
    route: tuple
    start: Fraction
    visible_end: Fraction
    packet_start: Fraction
    standalone_origin: Fraction
    native_scene: bool


class UnknownDuration(ValueError):
    """The demuxer cannot locate the next member on a packet clock."""


def stream_offset(seconds, base):
    """Match av_rescale_q's nearest-tick rounding, with ties away from zero."""
    ticks = seconds / base
    rounded = int(abs(ticks) + Fraction(1, 2))
    return (-rounded if ticks < 0 else rounded) * base


def read_edits(path):
    edits = []
    streams = []
    with path.open("rb") as manifest:
        for line in manifest:
            words = line.split(None, 1)
            if not words or words[0].startswith(b"#"):
                continue
            key = words[0]
            if key == b"file":
                # FFmpeg has already validated the manifest. Its default safe mode accepts
                # portable relative names, which may still have quoting or escaped letters.
                lexer = shlex.shlex(os.fsdecode(words[1]), posix=True)
                lexer.whitespace_split = True
                lexer.commenters = ""
                token = next(lexer)
                if not re.fullmatch(r"(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*", token):
                    raise ValueError(f"Cannot resolve local concat file {token!r} in {path.name}")
                edits.append(Edit(path.parent / token))
            elif key in {b"duration", b"inpoint", b"outpoint"}:
                setattr(edits[-1], key.decode("ascii"), edit_time(words[1].split()[0].decode("ascii")))
            elif key in {b"stream", b"exact_stream_id", b"stream_meta", b"stream_codec", b"stream_extradata"}:
                streams.append(line.rstrip(b"\r\n") + b"\n")
            elif key not in {b"ffconcat", b"file_packet_meta", b"file_packet_metadata", b"chapter"}:
                raise ValueError(f"Cannot resolve concat directive {os.fsdecode(key)!r} in {path.name}")
    return Manifest(edits, b"".join(streams))


def first_source(path):
    parents = set()
    streams = ()
    while is_concat_script(path):
        if path in parents:
            raise ValueError(f"Recursive concat manifest: {path}")
        parents.add(path)
        manifest = read_edits(path)
        if not manifest.entries:
            raise ValueError(f"No files in concat manifest: {path}")
        if manifest.streams or streams:
            streams += (manifest.streams,)
        path = manifest.entries[0].source
    return path, streams


def locate_frames(executable, root, times, validate, base, *, measure, has_video_packet, prefix_queries=None,
                  natural_floors=None):
    """Map requests to member PTS, carrying the preceding edits needed for decoder preroll."""
    @lru_cache(None)
    def edits(path):
        if not is_concat_script(path):
            return None
        validate(path)
        return read_edits(path)

    @lru_cache(None)
    def clock(path):
        if not path.is_file():
            raise FileNotFoundError(f"Missing concat source: {path}")
        return probe_clock(executable, path)

    @lru_cache(None)
    def natural_duration(path):
        _, duration, demuxer = clock(path)
        if duration is None and not measure:
            raise UnknownDuration(f"No declared duration for {path.name}")
        # These raw demuxers have AVFMT_NOTIMESTAMPS. Scanning the elementary
        # stream to EOF cannot reveal where the concat demuxer places a later edit.
        if duration is None and demuxer not in {b"h264", b"hevc"}:
            duration = measured_duration(executable, path)
        return duration

    def bounds(edit, need_length, parents, through=None, before=False):
        children = edits(edit.source)
        origin = edit.inpoint
        if origin is None:
            origin = Fraction(0) if children is not None else clock(edit.source)[0]
        length = edit.duration
        if length is None and edit.outpoint is not None:
            length = edit.outpoint - origin
        if length is None and need_length:
            if children is not None:
                limit = None if through is None else origin + through
                length = total_length(edit.source, parents, limit, before) - origin
            else:
                start = clock(edit.source)[0]
                natural = natural_duration(edit.source)
                if natural is None:
                    raise UnknownDuration(f"Cannot determine duration of {edit.source.name} to place the next edit.")
                length = start + natural - origin
        return origin, length

    measured_prefixes = {}

    @lru_cache(None)
    def declared_length(path):
        end = Fraction(0)
        for edit in edits(path).entries:
            if edit.duration is not None:
                end += edit.duration
            elif edit.inpoint is not None and edit.outpoint is not None:
                end += edit.outpoint - edit.inpoint
            else:
                return None
        return end

    @lru_cache(None)
    def packet_end(path):
        return measured_duration(executable, path)

    @lru_cache(None)
    def has_packet_overlap(path, parents=()):
        if path in parents:
            raise ValueError(f"Recursive concat manifest: {path}")
        entries = edits(path).entries
        if any(edit.duration is not None and edit.duration < 0 for edit in entries):
            return False  # A signed schedule explicitly rewinds the cut; keep its declared placement.
        if any(edit.duration is not None for edit in entries):
            return True
        child = entries[-1].source
        return is_concat_script(child) and has_packet_overlap(child, parents + (path,))

    def scheduled_length(path, index, start):
        entries = edits(path).entries
        duration = entries[index].duration
        if (path != root and index + 1 == len(entries) and declared_length(path) is None
                and has_packet_overlap(path)):
            leaf = entries[index].source
            if not is_concat_script(leaf) and entries[index].duration is None:
                _, natural, demuxer = clock(leaf)
                if natural is None and demuxer in {b"h264", b"hevc"}:
                    return None  # No final packet clock can be inferred from earlier timestamped media.
            # With no duration in the child's header, its enclosing demuxer places
            # the next scene at packet EOF. A final duration moves no following file
            # inside this scene and does not trim the packets that leave it.
            end = packet_end(path)
            if end is not None:
                return end - start
        return duration

    def total_length(path, parents, through=None, before=False):
        if path in parents:
            raise ValueError(f"Recursive concat manifest: {path}")
        declared = declared_length(path)
        if declared is not None:
            return declared  # Includes signed overrides without opening any media.
        entries = edits(path).entries
        count, end = measured_prefixes.get(path, (0, Fraction(0)))
        covers = ge if before else gt
        if through is not None and count and covers(end, through):
            return end
        for i in range(count, len(entries)):
            edit = entries[i]
            length = scheduled_length(path, i, end)
            if length is None:
                remaining = None if through is None else through - end
                _, length = bounds(edit, True, parents + (path,), remaining, before)
            end += length
            # A request inside this prefix can descend now, even if a later file is offline.
            # A bounded child may have supplied only a lower bound. Cache exact ends only.
            if through is not None and covers(end, through):
                return end
            measured_prefixes[path] = i + 1, end
        return end

    unplaced_boundaries = {}
    placements = {}

    def locate(path, seconds, earliest, parents, streams, route, before=False, missing_boundary=None, probes=None,
               packet_tail=False):
        reached = gt if before else ge
        manifest = edits(path)
        if manifest is None:
            if missing_boundary is not None:
                unplaced_boundaries[route] = missing_boundary
            # A one-file native stream projection normalizes its underlying file's start.
            shift = stream_offset(-clock(path)[0], base) if streams else 0
            return path, seconds + shift, earliest + shift, streams, route
        if path in parents:
            raise ValueError(f"Recursive concat manifest: {path}")
        parents = parents + (path,)
        if manifest.streams or streams:
            streams = streams + (manifest.streams,)
        start = Fraction(0)
        for index, edit in enumerate(manifest.entries):
            last = index + 1 == len(manifest.entries)
            inherited_tail = packet_tail and last
            scheduled = None if inherited_tail else scheduled_length(path, index, start)
            if scheduled is not None and reached(seconds, start + scheduled):
                length = scheduled
            else:
                try:
                    origin, length = bounds(edit, index + 1 < len(manifest.entries), parents,
                                            through=seconds - start, before=before)
                except UnknownDuration as error:
                    if not measure:
                        raise
                    # A missing boundary prevents advancing to the next edit. A frame
                    # inside the current edit can still be identified on its own clock.
                    missing_boundary = error
                    if probes is not None:
                        enclosing_streams = route[-1][2] if route else ()
                        probes.append((path, index, enclosing_streams, stream_offset(start, base), seconds))
                    origin, length = bounds(edit, False, parents)
                if inherited_tail:
                    length = None
                elif scheduled is not None:
                    length = scheduled
                if length is None or not reached(seconds, start + length):
                    if edit.outpoint is not None and reached(seconds, start + edit.outpoint - origin):
                        break
                    placements[path, index] = (start, origin)
                    shift = stream_offset(start - origin, base)
                    if (natural_floors is not None and route and edit.inpoint is None and earliest < start
                            and edits(edit.source) is None):
                        # An untrimmed file's own first picture can land half a tick before
                        # its scheduled cut. Keep all enclosing trim boundaries intact.
                        floor = max(origin, earliest - shift)
                        if floor < start - shift:
                            projection = stream_offset(-clock(edit.source)[0], base) if streams else 0
                            natural_floors[route + ((path, index, streams),)] = floor + projection
                    return locate(edit.source, seconds - shift, max(start, earliest) - shift,
                                  parents, streams, route + ((path, index, streams),), before,
                                  missing_boundary if length is None else None, probes,
                                  inherited_tail or (last and scheduled is not None and path != root
                                                     and declared_length(path) is None))
            start += length
        return None

    def packet_edits(path=root, lower=0, upper=None, offset=0, visible_end=None, parents=(), streams=(), route=(),
                     first_packet=None, packet_tail=False):
        """Walk physical files in packet order, keeping scheduling separate from packet trims."""
        if path in parents:
            raise ValueError(f"Recursive concat manifest: {path}")
        if first_packet is None:
            first_packet = []
        parents += (path,)
        manifest = edits(path)
        if manifest.streams or streams:
            streams += (manifest.streams,)
        # A contiguous prefix starting at scene time zero can retain that inner
        # clock. FFmpeg will apply the parent's offset after rounding each file.
        native_scene = bool(route and first_packet and offset != first_packet[0].standalone_origin
                            and lower == 0 and upper is None)
        start = Fraction(0)
        for i, edit in enumerate(manifest.entries):
            if upper is not None and start >= upper:
                break
            last = i + 1 == len(manifest.entries)
            inherited_tail = packet_tail and last
            scheduled = None if inherited_tail else scheduled_length(path, i, start)
            if scheduled is not None and lower > start and lower >= start + scheduled:
                start += scheduled
                continue  # A seekable parent starts beyond this entire declared edit.
            # An untrimmed physical row in the new demuxer's own clock can retain its
            # original start directive. FFmpeg then subtracts the real file start and
            # rounds that difference itself, including for files with a nonzero start.
            plain_file = (not streams and edit.inpoint is None and edit.outpoint is None
                          and lower <= start and upper is None and edits(edit.source) is None)
            native_scene = native_scene and plain_file
            same_clock = offset == first_packet[0].standalone_origin if first_packet else start == 0
            native_start = plain_file and (native_scene or same_clock)
            origin, length = (0, edit.duration) if native_start else bounds(edit, False, parents)
            if inherited_tail:
                length = None
            elif scheduled is not None:
                length = scheduled
            elif length is None and not last and edits(edit.source) is not None:
                length = declared_length(edit.source)
            # A last file can supply decoder lookahead without having an EOF clock.
            # Delay measuring an implicit duration until a subsequent file needs its start.
            end = None if length is None else start + length
            if lower > start and end is None and i + 1 < len(manifest.entries):
                _, length = bounds(edit, True, parents)
                end = start + length
            begin = max(lower, start)
            if lower <= start or end is None or begin < end:
                source_begin = origin + begin - start
                outpoint = edit.outpoint
                if upper is not None and (end is None or upper <= end):
                    limit = origin + upper - start
                    outpoint = limit if outpoint is None else min(limit, outpoint)
                if outpoint is None or source_begin < outpoint:
                    # A short parent duration can hide the remaining pictures while their
                    # packets are still required to decode a later shot.
                    limits = [v for v in (visible_end, offset + end if end is not None else None,
                                          offset + start + outpoint - origin if outpoint is not None else None)
                              if v is not None]
                    stop = min(limits) if limits else None
                    child_route = route + ((path, i, streams),)
                    # Each native concat layer adds a separately rounded offset to the packet.
                    shift = offset + stream_offset(start - origin, base)
                    if edits(edit.source) is None:
                        inpoint = source_begin if begin > start else edit.inpoint
                        seek = inpoint if inpoint is not None else origin
                        standalone_origin = shift - stream_offset(-seek, base)
                        # A one-file stream projection already subtracts its rounded seek.
                        packet_start = standalone_origin if streams else shift + seek
                        if native_start:
                            packet_start = offset + start
                        packet = PacketEdit(edit.source, inpoint, outpoint, streams, child_route,
                                            offset + begin, stop, packet_start, standalone_origin, native_scene)
                        if not first_packet:
                            first_packet.append(packet)
                        yield packet
                    else:
                        yield from packet_edits(edit.source, source_begin, outpoint, shift,
                                                stop, parents, streams, child_route, first_packet,
                                                inherited_tail or (last and scheduled is not None and path != root
                                                                   and declared_length(path) is None))
            if i + 1 < len(manifest.entries):
                if end is None:
                    _, length = bounds(edit, True, parents)
                    end = start + length
                start = end

    def next_picture(path, index, start, lower, upper, parents, streams):
        entries = edits(path).entries
        for i in range(index, len(entries)):
            edit = entries[i]
            if upper is not None and start >= upper:
                break
            scheduled = scheduled_length(path, i, start)
            if scheduled == 0:
                continue
            origin, length = bounds(edit, False, parents)
            if scheduled is not None:
                length = scheduled
            limits = [end for end in (upper, start + length if length is not None else None,
                                      start + edit.outpoint - origin if edit.outpoint is not None else None)
                      if end is not None]
            end = min(limits) if limits else None
            begin = max(start, lower)
            if end is None or begin < end:
                first = origin + begin - start
                stop = origin + end - start if end is not None else None
                child = edits(edit.source)
                if child is None:
                    if has_video_packet(edit.source, streams, first, stop):
                        return edit.source, streams
                else:
                    if edit.source in parents:
                        raise ValueError(f"Recursive concat manifest: {edit.source}")
                    layers = streams + (child.streams,) if child.streams or streams else ()
                    found = next_picture(edit.source, 0, 0, first, stop, parents + (edit.source,), layers)
                    if found:
                        return found
            if i + 1 < len(entries):
                if length is None:
                    _, length = bounds(edit, True, parents)
                start += length
        return None

    @lru_cache(None)
    def successor(route, *, visible=False):
        if route in unplaced_boundaries:
            # The decoder exhausted this candidate. Its visible frames can answer
            # earlier requests, but its last picture cannot establish the next cut.
            raise unplaced_boundaries[route]
        if not visible:
            for path, index, streams in reversed(route):
                entries = edits(path).entries
                if index + 1 < len(entries):
                    return entries[index + 1].source, streams
            return None
        upper = None
        candidates = []
        for depth, (path, index, streams) in enumerate(route):
            entries = edits(path).entries
            edit = entries[index]
            start, origin = placements[path, index]
            if index + 1 < len(entries):
                candidates.append((depth, upper))
            scheduled = scheduled_length(path, index, start)
            limits = [stop for stop in (upper, start + scheduled if scheduled is not None else None,
                                        start + edit.outpoint - origin if edit.outpoint is not None else None)
                      if stop is not None]
            # These are edit boundaries. Only packet timestamps are rounded to stream ticks.
            upper = min(limits) - start + origin if limits else None
        for depth, upper in reversed(candidates):
            path, index, streams = route[depth]
            start, _ = placements[path, index]
            parents = tuple(step[0] for step in route[:depth + 1])
            limit = upper - start if upper is not None else None
            _, length = bounds(edits(path).entries[index], True, parents, through=limit, before=True)
            begin = start + length
            found = next_picture(path, index + 1, begin, begin, upper, parents, streams)
            if found:
                return found
        return None

    def previous_frame(route, boundary, trim_precedes_video):
        """Find the outgoing picture at an uninterrupted join where audio leads the video."""
        if boundary <= 0:
            return None
        prior = locate(root, boundary, Fraction(0), (), (), (), before=True)
        if prior is None:
            return None

        def preserves_video_start(step):
            parent, index, streams = step
            edit = edits(parent).entries[index]
            if edit.inpoint is None:
                return True
            origin = 0 if edits(edit.source) is not None else clock(edit.source)[0]
            return (edit.inpoint == origin or edit.inpoint > origin
                    and trim_precedes_video(edit.source, streams, edit.inpoint))

        for depth, (left, right) in enumerate(zip(prior[-1], route)):
            if left != right:
                # The left-limit lookup already excludes real outpoint gaps, including
                # those inside nested lists. An outpoint at the join leaves it intact.
                if all(preserves_video_start(step) for step in route[depth:]):
                    return prior
                break
        return None

    locations = []
    for slot, t in enumerate(times):
        probes = [] if prefix_queries is not None else None
        location = locate(root, Fraction(t), Fraction(0), (), (), (), probes=probes)
        if probes and location and location[-1] in unplaced_boundaries:
            for path, index, layers, start, position in probes:
                prefix_queries.setdefault((path, index, layers, start), []).append((slot, position))
        locations.append(location)
    return locations, packet_edits, successor, previous_frame
