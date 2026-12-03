"""Inspect the physical video tracks used by a concat manifest."""
import math
import os
import re
import struct
import subprocess


DISPLAY_MATRIX = re.compile(rb"^\s*(?:display ?matrix):\s*rotation of\b", re.I)


def concat_display_filter(executable, path, options, stream_index, header_log):
    """Read the selected concat track's static display transform, including mirroring."""
    output = header_log.partition(b"Output #0,")[2]
    if not any(DISPLAY_MATRIX.match(line) for line in output.splitlines()):
        return ""
    # FFmpeg prints only the rotation angle. It can describe a mirror and a half-turn
    # identically. A zero-frame MP4 carries the complete 3x3 track matrix, without
    # requiring ffprobe or retaining any of the source packets.
    command = [executable, "-nostdin", "-v", "error", *options, "-noautorotate", "-i", path,
               "-map", f"0:{stream_index}", "-vf", "scale=16:16", "-pix_fmt", "yuv420p",
               "-c:v", "mpeg4", "-frames:v", "0", "-movflags", "empty_moov", "-f", "mp4", "pipe:1"]
    data = subprocess.run(command, check=True, capture_output=True).stdout
    track = data.find(b"tkhd") + 4
    if track < 4 or len(data) < track + 1 or data[track] not in (0, 1):
        raise ValueError("Could not read the selected concat track's display matrix.")
    offset = track + (52 if data[track] else 40)
    a, b, _, c, d, *_ = struct.unpack_from(">9i", data, offset)
    sx, sy = math.hypot(a, c), math.hypot(b, d)
    if not sx or not sy:
        raise ValueError("Invalid display matrix on selected concat track.")
    degrees = math.degrees(math.atan2(b / sy, a / sx))
    theta = int(math.copysign(math.floor(abs(degrees) + 0.5), degrees)) % 360
    if theta == 90:
        return "transpose=cclock_flip," if c > 0 else "transpose=clock,"
    if theta == 270:
        return "transpose=clock_flip," if c < 0 else "transpose=cclock,"
    if theta in (0, 180):
        return ("hflip," if a < 0 else "") + ("vflip," if d < 0 else "")
    return f"rotate={theta}*PI/180,"


def independently_decodable(executable, path, stream_index, options):
    """Check whether the selected track can start a fresh decoder at this member."""
    source = [executable, "-nostdin", "-v", "error", "-threads", "1", *options,
              "-i", path, "-map", f"0:{stream_index}"]
    copied = subprocess.run(source + ["-c", "copy", "-copyinkf", "-frames:v", "2", "-f", "framecrc", "-"],
                            capture_output=True)
    packets = re.findall(rb"^0,[^\r\n]+", copied.stdout, re.MULTILINE)
    if copied.returncode or not packets:
        return False

    def key_packet(packet):
        flags = re.search(rb", F=0x([0-9a-fA-F]+)", packet)
        return flags is None or bool(int(flags[1], 16) & 1)

    if not key_packet(packets[0]):
        return False
    if len(packets) == 2 and not key_packet(packets[1]):
        # Open GOPs can decode their key picture alone but lose leading B pictures.
        # A reset segment can clamp those earlier PTS to the same tick as the key.
        key_pts, next_pts = (int(packet.split(b",", 3)[2]) for packet in packets)
        if key_pts != -(1 << 63) and next_pts <= key_pts:
            return False
    # A TS key packet may still rely on parameter sets from a preceding file.
    # Confirm that a strict decoder actually emits a picture on a fresh input.
    decoded = subprocess.run(source + ["-xerror", "-c:v", "wrapped_avframe", "-frames:v", "1", "-f", "framecrc", "-"],
                             capture_output=True)
    return decoded.returncode == 0 and bool(re.search(rb"^0,", decoded.stdout, re.MULTILINE))


def _declared_ids(declaration):
    ids = []
    for line in declaration.splitlines():
        fields = line.split()
        if fields[0] == b"stream":
            ids.append(0)  # AVStream's default ID when no exact_stream_id is specified.
        elif fields[0] == b"exact_stream_id":
            token = fields[1]
            base = 8 if re.fullmatch(rb"[+-]?0[0-7]+", token) else 0
            ids[-1] = int(token, base)
    return ids


def _mapped_indices(executable, path, selector):
    # Let this demuxer resolve its own AVStream IDs, including IDs absent from its header text.
    command = [executable, "-nostdin", "-hide_banner", "-loglevel", "info", "-i", os.fspath(path),
               "-map", selector, "-c", "copy", "-t", "0", "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True)
    log = re.sub(rb"\x1b\[[0-9;]*m", b"", result.stderr)
    if result.returncode:
        raise ValueError(f"Cannot resolve source stream {selector} in {path}.")
    return [int(index) for index in re.findall(rb"^\s*Stream #0:(\d+)[^\r\n]*? -> #0:\d+\b", log, re.M)]


def source_stream_index(executable, path, declarations, virtual_index):
    """Return the physical absolute stream index, or raise ValueError on an ambiguous mapping."""
    layers = [_declared_ids(declaration) for declaration in declarations]
    index = virtual_index
    for depth, ids in enumerate(layers):
        if not ids:
            continue  # Undeclared streams match their children by index.
        if not 0 <= index < len(ids) or ids.count(ids[index]) != 1:
            raise ValueError("Cannot uniquely identify the selected concat stream.")
        wanted = ids[index]
        if depth + 1 == len(layers):
            matches = _mapped_indices(executable, path, f"0:i:{wanted}")
        elif layers[depth + 1]:
            matches = [i for i, stream_id in enumerate(layers[depth + 1]) if stream_id == wanted]
        else:
            # An implicit concat preserves order but gives *all* its virtual streams ID zero.
            # An enclosing exact-ID declaration can identify one track only for a sole child.
            if wanted != 0:
                raise ValueError("Selected stream ID is absent from the nested concat.")
            declared = next((layer for layer in layers[depth + 2:] if layer), None)
            count = len(declared) if declared is not None else len(_mapped_indices(executable, path, "0"))
            matches = [0] if count == 1 else []
        if len(matches) != 1:
            raise ValueError("Cannot uniquely match the selected concat stream to a source track.")
        index = matches[0]
    return index
