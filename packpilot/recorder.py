"""Local NVR. Sources run independently of each other and of the management API."""

import contextlib
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from urllib.parse import unquote, urlsplit

from . import demo_media
from .catalog import Catalog


class MediaError(RuntimeError):
    """A source or output error with a credential-free operator message."""


def local_sample(root, uri):
    parsed = urlsplit(uri)
    inputs = (Path(root) / "inputs").resolve()
    relative = Path(unquote(parsed.path))
    filename = (inputs / relative).resolve()
    if (
        parsed.scheme != "file"
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or relative.is_absolute()
        or ".." in relative.parts
        or not filename.is_relative_to(inputs)
    ):
        raise ValueError("文件来源限于 inputs 内的相对路径")
    if not filename.is_file():
        raise ValueError("样片文件不存在")
    formats = {
        ".mp4": "mov",
        ".mov": "mov",
        ".m4v": "mov",
        ".webm": "matroska",
        ".mkv": "matroska",
    }
    if filename.suffix.lower() not in formats:
        raise ValueError("样片支持 MP4、MOV、M4V、WebM 或 MKV")
    return filename, formats[filename.suffix.lower()]


def ffmpeg_binary():
    configured = os.environ.get("PACKPILOT_FFMPEG")
    binary = shutil.which(configured or "ffmpeg")
    if not binary and not configured:
        local = (
            Path(__file__).resolve().parent.parent
            / ".packpilot-tools"
            / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        )
        binary = shutil.which(str(local))
    if not binary and not configured:
        try:
            import imageio_ffmpeg

            binary = imageio_ffmpeg.get_ffmpeg_exe()
        except (ImportError, RuntimeError):
            pass
    if not binary:
        raise MediaError("此视频源需要 FFmpeg；请设置 PACKPILOT_FFMPEG 或安装 ffmpeg")
    return binary


def _boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    while start < end:
        if start + 8 > end:
            raise MediaError("媒体片段不完整")
        size, name = struct.unpack_from(">I4s", data, start)
        if size < 8 or start + size > end:
            raise MediaError("媒体片段尺寸无效")
        yield name, start + 8, start + size
        start += size


def _fragment_timing(moof):
    """Normalize one independently decodable GOP and return its decode time and duration.

    The writer emits one video track with a 1000Hz timescale, no B-frames and
    relative offsets. ISO BMFF can carry durations per sample or in the track header.
    """
    normalized = bytearray(moof)
    decode_time = None
    durations = []
    default = 0
    for kind, begin, end in _boxes(normalized, 8):
        if kind != b"traf":
            continue
        for key, pos, limit in _boxes(normalized, begin, end):
            flags = int.from_bytes(normalized[pos + 1 : pos + 4])
            if key == b"tfhd" and flags & 8:
                cursor = pos + 8 + 8 * bool(flags & 1) + 4 * bool(flags & 2)
                default = struct.unpack_from(">I", normalized, cursor)[0]
            elif key == b"tfdt":
                width = 8 if normalized[pos] == 1 else 4
                decode_time = int.from_bytes(normalized[pos + 4 : pos + 4 + width])
                normalized[pos + 4 : pos + 4 + width] = bytes(width)
            elif key == b"trun":
                samples = struct.unpack_from(">I", normalized, pos + 4)[0]
                if samples > 100_000:
                    raise MediaError("媒体片段采样数异常")
                cursor = pos + 8 + 4 * bool(flags & 1) + 4 * bool(flags & 4)
                stride = 4 * sum(
                    bool(flags & flag) for flag in (0x100, 0x200, 0x400, 0x800)
                )
                if cursor + samples * stride > limit:
                    raise MediaError("媒体采样信息不完整")
                for _ in range(samples):
                    durations.append(
                        struct.unpack_from(">I", normalized, cursor)[0]
                        if flags & 0x100
                        else default
                    )
                    cursor += stride
    if decode_time is None or not durations or min(durations) <= 0:
        raise MediaError("缺少录像时长信息")
    return normalized, decode_time, sum(durations)


def clip_media(path, start_ms, end_ms, from_ms, to_ms):
    """Read only the requested half-open range; input may be a Catalog open file.

    Re-encode cuts on decoded frames to avoid leaking frames from an earlier
    order through a seek to the preceding keyframe.
    """
    if not start_ms <= from_ms < to_ms <= end_ms:
        raise ValueError("请求的录像时段超出授权范围")
    source = (
        contextlib.nullcontext(path) if hasattr(path, "read") else Path(path).open("rb")
    )
    with source as handle:
        data = handle.read(128 * 1024**2 + 1)
    if len(data) > 128 * 1024**2:
        raise MediaError("片段超出单次回放大小上限")
    if data.startswith(b"GIF89a"):
        return "image/gif", demo_media.clip_gif(
            data, from_ms - start_ms, to_ms - start_ms
        )
    if data[4:8] != b"ftyp":
        raise MediaError("无法解码该媒体格式")
    if start_ms == from_ms and end_ms == to_ms:
        return "video/mp4", data
    interval = f"trim=start={(from_ms - start_ms) / 1000:.3f}:end={(to_ms - start_ms) / 1000:.3f},setpts=PTS-STARTPTS"
    cmd = [
        ffmpeg_binary(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "mov",
        "-i",
        "pipe:0",
        "-map",
        "0:v:0",
        "-vf",
        interval,
        "-an",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+frag_keyframe+empty_moov+default_base_moof",
        "-f",
        "mp4",
        "pipe:1",
    ]
    try:
        result = subprocess.run(
            cmd,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=40,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError("媒体裁剪暂不可用") from exc
    if result.returncode or not any(
        kind == b"mdat" and end > pos for kind, pos, end in _boxes(result.stdout)
    ):
        raise MediaError("授权时段内未取得可读画帧")
    return "video/mp4", result.stdout


def _sync_directory(directory):
    if os.name == "posix":
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class _SourceWorker(threading.Thread):
    def __init__(self, root, catalog, source, segment_seconds, *, capture=True):
        super().__init__(name="packpilot-capture", daemon=True)
        self.root = root
        self.catalog = catalog
        self.source_id = source["id"]
        self.uri = source["uri"]
        self.segment_seconds = segment_seconds
        self.capture = capture
        self.cancel = threading.Event()
        self.process_lock = threading.Lock()
        self.process = None
        self.last_input = time.monotonic()
        self.new_file = threading.Event()
        self.capture_done = threading.Event()
        self.publication_failed = threading.Event()
        self.stage = (
            root / "spool" / hashlib.sha256(self.source_id.encode()).hexdigest()
        )

    def stop(self):
        self.stop_ms = time.time_ns() // 1_000_000
        self.cancel.set()
        with self.process_lock:
            if self.process is not None and self.process.poll() is None:
                proc = self.process
                proc.terminate()

                def force_exit():
                    with self.process_lock:
                        if self.process is proc and proc.poll() is None:
                            proc.kill()

                timer = threading.Timer(2, force_exit)
                timer.daemon = True
                timer.start()

    def health(self, state, detail):
        try:
            self.catalog.set_health(self.source_id, state, detail)
        except (sqlite3.Error, OSError):
            # The stage is durable. An unavailable catalogue must not discard
            # new segments; a stale heartbeat is reported as unknown by readers.
            pass

    def recover(self):
        self.stage.mkdir(parents=True, exist_ok=True)
        for partial in self.stage.glob("*.part"):
            partial.unlink()

    def publish_ready(self):
        """Drain durable segments in their own thread, including after a restart."""
        while True:
            self.new_file.clear()
            try:
                for ready in sorted(self.stage.iterdir()):
                    match = re.fullmatch(r"(\d+)_(\d+)\.(gif|mp4)", ready.name)
                    if match:
                        self.publish(ready, int(match[1]), int(match[2]))
                self.publication_failed.clear()
            except (ValueError, OSError, sqlite3.Error):
                self.publication_failed.set()
                if self.capture_done.wait(0.5):
                    return
                continue
            if self.capture_done.is_set() and not self.new_file.is_set():
                return
            self.new_file.wait(0.5)

    def publish(self, ready, start, end):
        self.catalog.add_segment(self.source_id, start, end, ready)
        ready.unlink()
        _sync_directory(self.stage)

    def store(self, start, end, extension, data):
        dest = self.stage / f"{start}_{end}.{extension}"
        if dest.exists():
            raise MediaError("发现待对账的录像片段")
        with tempfile.NamedTemporaryFile(
            dir=self.stage, suffix=".part", delete=False
        ) as staged:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
        os.replace(staged.name, dest)
        _sync_directory(self.stage)
        self.new_file.set()
        detail = (
            "片段已本地写入，目录待补登"
            if self.publication_failed.is_set()
            else "片段已本地写入"
        )
        self.health("recording", detail)

    def demo(self):
        if not urlsplit(self.uri).netloc:
            raise MediaError("样例源需要非空标识")
        head = demo_media.header(self.source_id)
        target_ms = round(self.segment_seconds * 1000)
        frames = bytearray(head)
        start = last = time.time_ns() // 10_000_000 * 10
        previous = demo_media.frame(last)
        tick = min(0.2, self.segment_seconds / 2)
        while True:
            stopping = self.cancel.wait(tick)
            now = time.time_ns() // 10_000_000 * 10
            delta = now - last
            if delta <= 0 or delta > max(1000, tick * 3000):
                # The wall clock jumped or the worker was suspended. Keep only
                # the intervals whose samples and duration we actually observed.
                if len(frames) > len(head):
                    self.store(start, last, "gif", frames + b";")
                start = now
                frames = bytearray(head)
            else:
                frames.extend(demo_media.timed_frame(delta // 10, previous))
                if now - start >= target_ms or stopping:
                    self.store(start, now, "gif", frames + b";")
                    frames = bytearray(head)
                    start = now
            if stopping:
                return
            last = now
            previous = demo_media.frame(now)

    def _input_options(self):
        parsed = urlsplit(self.uri)
        if parsed.scheme in {"rtsp", "rtsps"} and parsed.hostname:
            return ["-rtsp_transport", "tcp", "-timeout", "5000000", "-i", self.uri]
        if parsed.scheme == "file":
            try:
                filename, container = local_sample(self.root, self.uri)
            except ValueError as exc:
                raise MediaError(str(exc)) from exc
            return [
                "-re",
                "-stream_loop",
                "-1",
                "-protocol_whitelist",
                "file,pipe",
                "-f",
                container,
                "-i",
                str(filename),
            ]
        raise MediaError("不支持的视频源地址")

    def stream(self):
        cmd = [
            ffmpeg_binary(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-threads",
            "1",
            *self._input_options(),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-bf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-force_key_frames",
            f"expr:gte(t,n_forced*{self.segment_seconds})",
            "-fps_mode",
            "vfr",
            "-video_track_timescale",
            "1000",
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            "pipe:1",
        ]
        with self.process_lock:
            if self.cancel.is_set():
                return
            started_ms = time.time_ns() // 1_000_000
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self.process = proc
            self.last_input = time.monotonic()
        try:
            self.consume(proc.stdout, started_ms)
        finally:
            with self.process_lock:
                if proc.poll() is None:
                    proc.kill()
                proc.stdout.close()
                proc.wait()
                self.process = None
        if not self.cancel.is_set():
            raise MediaError("视频流中断或未取得可解码视频，稍后重连")

    def consume(self, pipe, started_ms):
        init = bytearray()
        moof = None
        origin = started_ms if self.uri.startswith("file:") else None
        while True:
            first = pipe.read(8)
            if not first:
                break
            if len(first) < 8:
                raise MediaError("输入流在片段内中断")
            size, kind = struct.unpack(">I4s", first)
            if not 8 <= size <= 96 * 1024**2:
                raise MediaError("输入视频块大小异常")
            payload = pipe.read(size - 8)
            if len(payload) < size - 8:
                raise MediaError("输入流在片段内中断")
            self.last_input = time.monotonic()
            if kind in (b"ftyp", b"moov"):
                init.extend(first + payload)
            elif kind == b"moof":
                moof, dts, duration = _fragment_timing(first + payload)
            elif kind == b"mdat" and moof and init:
                now = time.time_ns() // 1_000_000
                if origin is None or now - (origin + dts + duration) > 1000:
                    # Estimate receiver wall time from input cadence, excluding
                    # connection setup. Absolute device clock calibration is external.
                    origin = max(started_ms, now - dts - duration)
                if duration > self.segment_seconds * 2000 + 1500:
                    raise MediaError("片段时钟存在长跳变，等待重新取流")
                start, end = origin + dts, origin + dts + duration
                # File inputs and network probe buffers can emit several GOPs at once.
                # Pace publication to wall time and never advertise future coverage.
                if end - now > (self.segment_seconds + 3) * 1000:
                    raise MediaError("取流时钟超前，等待重新同步")
                if end > now:
                    self.cancel.wait((end - now) / 1000)
                movie = init + moof + first + payload
                if self.cancel.is_set() and end > self.stop_ms:
                    if start < self.stop_ms:
                        _, movie = clip_media(
                            io.BytesIO(movie), start, end, start, self.stop_ms
                        )
                        self.store(start, self.stop_ms, "mp4", movie)
                    return
                self.store(start, end, "mp4", movie)
                moof = None

    def run(self):
        publisher = None
        try:
            if not self.capture:
                # A source may have been disabled while the recorder was down.
                # Drain its already closed files without opening a new input stream.
                try:
                    self.recover()
                    self.capture_done.set()
                    self.publish_ready()
                except OSError:
                    self.publication_failed.set()
                if self.publication_failed.is_set():
                    self.cancel.wait(2)
                return
            while not self.cancel.is_set():
                try:
                    if publisher is None:
                        self.recover()
                        publisher = threading.Thread(
                            target=self.publish_ready,
                            name="packpilot-media-index",
                            daemon=True,
                        )
                        publisher.start()
                    self.health("unknown", "等待首个完整片段")
                    if self.uri.startswith("demo://"):
                        self.demo()
                    else:
                        self.stream()
                except (
                    OSError,
                    ValueError,
                    RuntimeError,
                    sqlite3.Error,
                    struct.error,
                ) as exc:
                    if not self.cancel.is_set():
                        detail = (
                            str(exc)
                            if isinstance(exc, MediaError)
                            else "采集或写盘失败，稍后重试"
                        )
                        self.health("offline", detail)
                        self.cancel.wait(0.75)
        finally:
            self.capture_done.set()
            self.new_file.set()
            if publisher is not None:
                publisher.join()
            self.health("offline", "录制任务已停止")

    def check_input_timeout(self):
        with self.process_lock:
            if (
                self.process is not None
                and self.process.poll() is None
                and time.monotonic() - self.last_input
                > max(12, self.segment_seconds * 2 + 5)
            ):
                self.process.kill()


@contextlib.contextmanager
def _exclusive_recorder(root):
    with (root / "recorder.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MediaError("当前数据目录已有录像服务运行") from exc
        yield


def _windows(specs):
    def minutes(value):
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("作业时间需使用 HH:MM-HH:MM")
        h, m = map(int, value.split(":"))
        return h * 60 + m

    result = []
    for spec in specs or ():
        a, sep, b = spec.partition("-")
        if not sep or a == b:
            raise ValueError("作业窗口起止时间需不同")
        result.append((minutes(a), minutes(b)))
    return result


def _on_shift(windows):
    now = datetime.now()
    current = now.hour * 60 + now.minute
    return not windows or any(
        start <= current < end if start < end else current >= start or current < end
        for start, end in windows
    )


def run_recorder(
    root, segment_seconds=4.0, *, stop_event=None, poll_interval=0.25, windows=None
):
    """Record enabled sources during local-clock windows; empty windows mean all day."""
    if not 0.25 <= segment_seconds <= 30 or not 0.01 <= poll_interval <= 10:
        raise ValueError("分段时长范围 0.25–30 秒，状态轮询范围 0.01–10 秒")
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    windows = _windows(windows)
    stop = stop_event if stop_event is not None else threading.Event()
    workers = {}
    catalog = Catalog(root)
    with _exclusive_recorder(root):
        previous = {}
        if threading.current_thread() is threading.main_thread() and stop_event is None:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, lambda *args: stop.set())
        try:
            while not stop.is_set():
                try:
                    rows = catalog.sources()
                except (OSError, sqlite3.Error):
                    stop.wait(poll_interval)
                    continue
                shift = _on_shift(windows)
                current = {s["id"]: s for s in rows}
                for key, worker in list(workers.items()):
                    source = current.get(key)
                    if (
                        not source
                        or bool(source["enabled"] and shift) != worker.capture
                        or source["uri"] != worker.uri
                        or not worker.is_alive()
                    ):
                        worker.stop()
                        worker.join()
                        del workers[key]
                    else:
                        worker.check_input_timeout()
                for source in rows:
                    key = source["id"]
                    capture = bool(source["enabled"] and shift)
                    if not capture and source["state"] != "offline":
                        catalog.set_health(
                            key, "offline", "来源已停用或处于作业时段之外"
                        )
                    if key not in workers:
                        worker = _SourceWorker(
                            root, catalog, source, segment_seconds, capture=capture
                        )
                        if capture or (
                            worker.stage.is_dir() and any(worker.stage.iterdir())
                        ):
                            workers[key] = worker
                            worker.start()
                stop.wait(poll_interval)
        finally:
            for worker in workers.values():
                worker.stop()
            for worker in workers.values():
                worker.join()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
