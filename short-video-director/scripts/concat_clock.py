"""Read a local file's concat clock without decoding its video or audio."""
from collections import deque
from fractions import Fraction
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


_LOG_COLOR = re.compile(rb"\x1b\[[0-9;]*m")
_OFFSET = re.compile(rb"demuxer\+ffmpeg -> .*?\boff:(-?\d+)\b")
_MEMBER = re.compile(rb"^\[(?:in#0/)?concat @ [^]]+\] file:(\d+) stream:\d+ (.+?) -> (.+)$")


def _native(path):
    path = Path(path).absolute()
    native = str(path)
    return native if os.name == "nt" and native.startswith(("\\\\?\\", "\\\\.\\")) else path.as_posix()


def media_clock(executable, path):
    """Return the absolute start and the demuxer's known duration (or None), in seconds."""
    start, duration, _ = probe_clock(executable, path)
    return start, duration


def probe_clock(executable, path):
    """Read the start, duration and input format from the same FFmpeg probe."""
    # The ordinary header rounds duration to centiseconds but reports start in microseconds.
    # Seek one millisecond before EOF to get an exact offset, including a nonzero start.
    command = [executable, "-nostdin", "-nostats", "-hide_banner", "-debug_ts", "-sseof", "-0.001",
               "-noaccurate_seek", "-i", _native(path), "-map", "0:V:0?", "-map", "0:a:0?", "-c", "copy",
               "-frames:v", "1", "-frames:a", "1", "-f", "null", "-"]
    start = None
    duration = None
    demuxer = None
    seek_failed = header_has_duration = False
    diagnostics = deque(maxlen=5)
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        try:
            for raw in process.stderr:
                line = _LOG_COLOR.sub(b"", raw).rstrip()
                diagnostics.append(line)
                if line.startswith(b"Input #0, "):
                    demuxer = line.split(b", ", 2)[1]
                if line.startswith(b"  Duration:"):
                    match = re.search(rb", start: ([-+]?\d+(?:\.\d+)?)", line)
                    start = Fraction(match[1].decode("ascii")) if match else Fraction(0)
                    header_has_duration = not line.startswith(b"  Duration: N/A")
                    if not header_has_duration:
                        break
                if (b"Cannot use -sseof" in line or b"-sseof value seeks to before start" in line
                        or b"could not seek to position" in line.lower()):
                    seek_failed = True
                offset = _OFFSET.search(line)
                if offset and start is not None:
                    value = Fraction(1000 - int(offset[1]), 1_000_000) - start
                    if not seek_failed and value > 0:
                        duration = value
                    break
        finally:
            if process.poll() is None:
                process.terminate()
    if start is None:
        message = b"\n".join(diagnostics).decode(errors="replace")
        raise ValueError(f"Could not read the media clock for {path}.\n{message}")
    if duration is None and header_has_duration:
        duration = measured_duration(executable, path, header_has_duration=True)
    return start, duration, demuxer


def measured_duration(executable, path, *, header_has_duration=False):
    """Return the exact boundary FFmpeg assigns after EOF, or None without a packet clock."""
    name = _native(path)
    if "\n" in name or "\r" in name:
        raise ValueError("A concat file directive cannot represent a newline in a filename.")
    with TemporaryDirectory(prefix="cut-clock-") as scratch:
        folder = Path(scratch)
        # This one-packet Y4M stream starts at zero and has a microsecond time base.
        # Its shifted PTS is exactly the native boundary even when a source decoder
        # drops packet metadata or the source's own stream time base is much coarser.
        marker = folder.name + ".y4m"
        (folder / marker).write_bytes(b"YUV4MPEG2 W2 H2 F1000000:1 Ip A1:1 C420jpeg\nFRAME\n" + bytes(6))
        manifest = folder / "clock.ffconcat"
        quoted = name.replace("'", "'\\''")
        manifest.write_bytes(os.fsencode(f"ffconcat version 1.0\nfile 'file:{quoted}'\nfile {marker}\n"))
        command = [executable, "-nostdin", "-nostats", "-hide_banner", "-loglevel", "debug", "-safe", "0",
                   "-protocol_whitelist", "file", "-i", _native(manifest), "-map", "0", "-c", "copy",
                   "-f", "null", "-"]
        saw_dts = reading_marker = False
        marker_open = os.fsencode(marker) + b"' for reading"
        with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
            try:
                for raw in process.stderr:
                    line = _LOG_COLOR.sub(b"", raw).rstrip()
                    if b"Impossible to open '" in line:
                        return None  # An offline nested input stopped the read before its true EOF.
                    if b" Opening '" in line and line.endswith(marker_open):
                        reading_marker = True
                    packet = _MEMBER.match(line)
                    if not packet:
                        continue
                    if packet[1] == b"0":
                        if not saw_dts:
                            saw_dts = re.search(rb"\bdts:-?\d+\b", packet[2]) is not None
                    elif reading_marker:
                        # Inner concat lists also log file:1. Only the marker belongs to this probe.
                        # Timestamp-less elementary streams can produce an internal sentinel
                        # in this field. It cannot place a subsequent edit.
                        pts = re.match(rb"pts:(-?\d+)\b", packet[3])
                        if (header_has_duration or saw_dts) and pts and int(pts[1]) >= 0:
                            return Fraction(int(pts[1]), 1_000_000)
                        return None
            finally:
                if process.poll() is None:
                    process.terminate()
    return None
