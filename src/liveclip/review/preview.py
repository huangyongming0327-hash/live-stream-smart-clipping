"""Low-resource, browser-compatible review preview proxy generation."""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator
from uuid import uuid4

from liveclip.media import FFmpegPaths, MediaProbe, probe_media, resolve_ffmpeg_paths
from liveclip.media.errors import ProcessExecutionError
from liveclip.media.process_runner import ProcessResult, run_process

from .schema import ReviewError, ReviewInputs, sha256_file


PREVIEW_VERSION = "v3"
CACHE_PARENT_NAME = ".review_preview"
CACHE_MARKER_NAME = ".liveclip-preview-cache"
CACHE_MARKER_CONTENT = f"liveclip-review-preview\n{PREVIEW_VERSION}\n".encode("ascii")
CACHE_RECEIPT_SUFFIX = ".liveclip-owner.json"
MAX_PREVIEW_WIDTH = 1280
MAX_PREVIEW_HEIGHT = 720
MAX_DURATION_MISMATCH_MS = 1_000
MAX_START_TIME_SECONDS = 0.05
PREVIEW_FILTER = (
    "scale=w='min(1280,iw)':h='min(720,ih)':"
    "force_original_aspect_ratio=decrease:force_divisible_by=2:out_range=tv,"
    "format=yuv420p,setparams=range=limited,"
    "setsar=1,setpts=PTS-STARTPTS"
)


@dataclass(frozen=True, slots=True)
class PreviewFileIdentity:
    """Stable object identity plus the validated byte snapshot."""

    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    content_sha256: str

    @property
    def owner_key(self) -> tuple[int, int]:
        return self.device, self.inode


@dataclass(frozen=True, slots=True)
class PreviewResult:
    path: Path
    cached: bool
    elapsed_seconds: float
    width: int
    height: int
    file_size_bytes: int
    identity: PreviewFileIdentity


@dataclass(frozen=True, slots=True)
class _OwnedCacheRecord:
    output_identity: PreviewFileIdentity
    receipt_identity: PreviewFileIdentity
    content_matches_receipt: bool


ProcessFunction = Callable[..., ProcessResult]
ProbeFunction = Callable[..., MediaProbe]


if os.name == "nt":
    import msvcrt
    from ctypes import wintypes

    _GENERIC_READ = 0x80000000
    _DELETE = 0x00010000
    _FILE_READ_ATTRIBUTES = 0x00000080
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_DIRECTORY = 0x00000010
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
    _FILE_RENAME_INFO_CLASS = 3
    _FILE_DISPOSITION_INFO_CLASS = 4
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _FileRenameInfoHeader(ctypes.Structure):
        _fields_ = [
            ("ReplaceIfExists", ctypes.c_ubyte),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    class _FileDispositionInfo(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOL)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_file = _kernel32.CreateFileW
    _create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL
    _get_file_information = _kernel32.GetFileInformationByHandle
    _get_file_information.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    ]
    _get_file_information.restype = wintypes.BOOL
    _set_file_information = _kernel32.SetFileInformationByHandle
    _set_file_information.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _set_file_information.restype = wintypes.BOOL


def _is_reparse_point(details: os.stat_result) -> bool:
    attributes = getattr(details, "st_file_attributes", 0)
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & flag)


def _lstat(path: Path) -> os.stat_result:
    try:
        return path.lstat()
    except OSError:
        raise ReviewError("兼容预览缓存路径无法安全读取。") from None


def _require_plain_directory(path: Path) -> os.stat_result:
    details = _lstat(path)
    if _is_reparse_point(details) or not stat.S_ISDIR(details.st_mode):
        raise ReviewError("兼容预览缓存目录必须是本地普通目录。")
    return details


def _require_plain_file_stat(details: os.stat_result) -> None:
    if _is_reparse_point(details) or not stat.S_ISREG(details.st_mode):
        raise ReviewError("兼容预览缓存文件类型不安全。")


def _owner_key(details: os.stat_result) -> tuple[int, int]:
    return int(details.st_dev), int(details.st_ino)


def _controlled_root(inputs: ReviewInputs) -> Path:
    try:
        root = inputs.analysis_path.parent.resolve(strict=True)
    except OSError:
        raise ReviewError("审核工作目录无法安全解析。") from None
    _require_plain_directory(root)
    return root


def _win_handle_value(handle: object) -> int:
    value = handle if isinstance(handle, int) else getattr(handle, "value", None)
    if value is None:
        return 0
    return int(value)


def _win_open_handle(
    path: Path,
    *,
    desired_access: int,
    share_mode: int,
    flags: int,
) -> int:
    handle = _create_file(  # type: ignore[name-defined]
        str(path), desired_access, share_mode, None, _OPEN_EXISTING, flags, None  # type: ignore[name-defined]
    )
    value = _win_handle_value(handle)
    if value in (0, _INVALID_HANDLE_VALUE):  # type: ignore[name-defined]
        error = ctypes.get_last_error()
        raise OSError(error, os.strerror(error), str(path))
    return value


def _win_information(handle: int) -> object:
    information = _ByHandleFileInformation()  # type: ignore[name-defined]
    if not _get_file_information(  # type: ignore[name-defined]
        wintypes.HANDLE(handle), ctypes.byref(information)  # type: ignore[name-defined]
    ):
        error = ctypes.get_last_error()
        raise OSError(error, os.strerror(error))
    return information


@dataclass(slots=True)
class _DirectoryLock:
    path: Path
    path_identity: tuple[int, int]
    handle: int
    windows: bool

    def verify(self) -> None:
        details = _require_plain_directory(self.path)
        if _owner_key(details) != self.path_identity:
            raise ReviewError("兼容预览缓存目录身份发生变化。")

    def close(self) -> None:
        if self.windows:
            _close_handle(wintypes.HANDLE(self.handle))  # type: ignore[name-defined]
        else:
            os.close(self.handle)


@contextmanager
def _locked_directory(path: Path) -> Iterator[_DirectoryLock]:
    _require_plain_directory(path)
    if os.name == "nt":
        handle = 0
        try:
            handle = _win_open_handle(
                path,
                desired_access=_FILE_READ_ATTRIBUTES,  # type: ignore[name-defined]
                share_mode=_FILE_SHARE_READ | _FILE_SHARE_WRITE,  # type: ignore[name-defined]
                flags=_FILE_FLAG_BACKUP_SEMANTICS  # type: ignore[name-defined]
                | _FILE_FLAG_OPEN_REPARSE_POINT,  # type: ignore[name-defined]
            )
            information = _win_information(handle)
            attributes = int(information.dwFileAttributes)
            if (
                attributes & _FILE_ATTRIBUTE_REPARSE_POINT  # type: ignore[name-defined]
                or not attributes & _FILE_ATTRIBUTE_DIRECTORY  # type: ignore[name-defined]
            ):
                raise ReviewError("兼容预览缓存目录必须是本地普通目录。")
            details = _require_plain_directory(path)
            lock = _DirectoryLock(path, _owner_key(details), handle, True)
            lock.verify()
        except Exception:
            if handle:
                _close_handle(wintypes.HANDLE(handle))  # type: ignore[name-defined]
            raise
    else:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            handle = os.open(path, flags)
            details = os.fstat(handle)
            if not stat.S_ISDIR(details.st_mode):
                raise ReviewError("兼容预览缓存目录必须是本地普通目录。")
            lock = _DirectoryLock(path, _owner_key(details), handle, False)
            lock.verify()
        except OSError:
            raise ReviewError("兼容预览缓存目录无法安全锁定。") from None
    try:
        yield lock
    finally:
        lock.close()


@contextmanager
def _open_locked_plain_file(
    path: Path,
    *,
    allow_external_reopen: bool = False,
) -> Iterator[BinaryIO]:
    if os.name == "nt":
        raw_handle = 0
        try:
            raw_handle = _win_open_handle(
                path,
                desired_access=_GENERIC_READ,  # type: ignore[name-defined]
                share_mode=(
                    _FILE_SHARE_READ  # type: ignore[name-defined]
                    | (
                        _FILE_SHARE_WRITE  # type: ignore[name-defined]
                        | _FILE_SHARE_DELETE  # type: ignore[name-defined]
                        if allow_external_reopen
                        else 0
                    )
                ),
                flags=_FILE_FLAG_OPEN_REPARSE_POINT  # type: ignore[name-defined]
                | _FILE_FLAG_SEQUENTIAL_SCAN,  # type: ignore[name-defined]
            )
            information = _win_information(raw_handle)
            attributes = int(information.dwFileAttributes)
            if (
                attributes & _FILE_ATTRIBUTE_REPARSE_POINT  # type: ignore[name-defined]
                or attributes & _FILE_ATTRIBUTE_DIRECTORY  # type: ignore[name-defined]
            ):
                raise ReviewError("兼容预览缓存文件类型不安全。")
            descriptor = msvcrt.open_osfhandle(  # type: ignore[name-defined]
                raw_handle, os.O_RDONLY | getattr(os, "O_BINARY", 0)
            )
            raw_handle = 0
            handle = os.fdopen(descriptor, "rb")
        except ReviewError:
            if raw_handle:
                _close_handle(wintypes.HANDLE(raw_handle))  # type: ignore[name-defined]
            raise
        except OSError:
            if raw_handle:
                _close_handle(wintypes.HANDLE(raw_handle))  # type: ignore[name-defined]
            raise ReviewError("兼容预览缓存文件无法安全打开。") from None
    else:
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            handle = os.fdopen(descriptor, "rb")
        except OSError:
            raise ReviewError("兼容预览缓存文件无法安全打开。") from None
    try:
        details = os.fstat(handle.fileno())
        _require_plain_file_stat(details)
        yield handle
    finally:
        handle.close()


@contextmanager
def _open_publish_file(path: Path) -> Iterator[BinaryIO]:
    """Open one exact file object for non-replacing rename or exact deletion."""

    if os.name == "nt":
        raw_handle = 0
        try:
            raw_handle = _win_open_handle(
                path,
                desired_access=_GENERIC_READ | _DELETE,  # type: ignore[name-defined]
                share_mode=_FILE_SHARE_READ,  # type: ignore[name-defined]
                flags=_FILE_FLAG_OPEN_REPARSE_POINT  # type: ignore[name-defined]
                | _FILE_FLAG_SEQUENTIAL_SCAN,  # type: ignore[name-defined]
            )
            information = _win_information(raw_handle)
            attributes = int(information.dwFileAttributes)
            if (
                attributes & _FILE_ATTRIBUTE_REPARSE_POINT  # type: ignore[name-defined]
                or attributes & _FILE_ATTRIBUTE_DIRECTORY  # type: ignore[name-defined]
            ):
                raise ReviewError("兼容预览缓存文件类型不安全。")
            descriptor = msvcrt.open_osfhandle(  # type: ignore[name-defined]
                raw_handle, os.O_RDONLY | getattr(os, "O_BINARY", 0)
            )
            raw_handle = 0
            handle = os.fdopen(descriptor, "rb")
        except ReviewError:
            if raw_handle:
                _close_handle(wintypes.HANDLE(raw_handle))  # type: ignore[name-defined]
            raise
        except OSError:
            if raw_handle:
                _close_handle(wintypes.HANDLE(raw_handle))  # type: ignore[name-defined]
            raise ReviewError("兼容预览缓存文件无法取得发布租约。") from None
    else:
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            handle = os.fdopen(descriptor, "rb")
        except OSError:
            raise ReviewError("兼容预览缓存文件无法取得发布租约。") from None
    try:
        details = os.fstat(handle.fileno())
        _require_plain_file_stat(details)
        yield handle
    finally:
        handle.close()


def _preview_identity(handle: BinaryIO, *, calculate_hash: bool) -> PreviewFileIdentity:
    before = os.fstat(handle.fileno())
    _require_plain_file_stat(before)
    digest = ""
    if calculate_hash:
        position = handle.tell()
        handle.seek(0)
        hasher = hashlib.sha256()
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
        digest = hasher.hexdigest()
        handle.seek(position)
    after = os.fstat(handle.fileno())
    if (
        _owner_key(before) != _owner_key(after)
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or before.st_ctime_ns != after.st_ctime_ns
    ):
        raise ReviewError("兼容预览缓存文件在校验期间发生变化。")
    return PreviewFileIdentity(
        device=int(after.st_dev),
        inode=int(after.st_ino),
        size=int(after.st_size),
        mtime_ns=int(after.st_mtime_ns),
        ctime_ns=int(after.st_ctime_ns),
        content_sha256=digest,
    )


def _verify_path_snapshot(
    path: Path,
    handle: BinaryIO,
    expected: PreviewFileIdentity,
) -> None:
    current = _preview_identity(handle, calculate_hash=True)
    details = _lstat(path)
    _require_plain_file_stat(details)
    if current != expected or _owner_key(details) != expected.owner_key:
        raise ReviewError("兼容预览缓存文件在校验期间发生变化。")


@dataclass(slots=True)
class _CacheLease:
    root: Path
    parent: Path
    directory: Path
    marker: BinaryIO
    locks: tuple[_DirectoryLock, ...]

    def verify(self) -> None:
        for lock in self.locks:
            lock.verify()
        self.marker.seek(0)
        if self.marker.read(len(CACHE_MARKER_CONTENT) + 1) != CACHE_MARKER_CONTENT:
            raise ReviewError("兼容预览缓存目录所有权标记无效。")


@contextmanager
def _cache_lease(inputs: ReviewInputs, *, create: bool) -> Iterator[_CacheLease]:
    root = _controlled_root(inputs)
    parent = root / CACHE_PARENT_NAME
    versioned = parent / PREVIEW_VERSION
    marker = versioned / CACHE_MARKER_NAME

    with ExitStack() as stack:
        root_lock = stack.enter_context(_locked_directory(root))
        if not os.path.lexists(parent):
            if not create:
                raise ReviewError("兼容预览缓存尚未初始化。")
            try:
                parent.mkdir()
            except FileExistsError:
                pass
            except OSError:
                raise ReviewError("兼容预览缓存目录无法创建。") from None
        parent_lock = stack.enter_context(_locked_directory(parent))

        created_version = False
        if not os.path.lexists(versioned):
            if not create:
                raise ReviewError("兼容预览缓存尚未初始化。")
            try:
                versioned.mkdir()
                created_version = True
            except FileExistsError:
                pass
            except OSError:
                raise ReviewError("兼容预览缓存目录无法创建。") from None
        version_lock = stack.enter_context(_locked_directory(versioned))

        if created_version:
            try:
                with marker.open("xb") as handle:
                    handle.write(CACHE_MARKER_CONTENT)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                raise ReviewError("兼容预览缓存所有权标记无法创建。") from None
        if not os.path.lexists(marker):
            raise ReviewError("兼容预览缓存目录缺少所有权标记。")
        marker_handle = stack.enter_context(_open_locked_plain_file(marker))
        lease = _CacheLease(
            root,
            parent,
            versioned,
            marker_handle,
            (root_lock, parent_lock, version_lock),
        )
        lease.verify()
        yield lease


def preview_proxy_path(inputs: ReviewInputs) -> Path:
    """Return the v3 source-bound cache path under the resolved work root."""

    return (
        _controlled_root(inputs)
        / CACHE_PARENT_NAME
        / PREVIEW_VERSION
        / f"{PREVIEW_VERSION}_{inputs.video_sha256}.mp4"
    )


def _expected_output(lease: _CacheLease, inputs: ReviewInputs) -> Path:
    return lease.directory / f"{PREVIEW_VERSION}_{inputs.video_sha256}.mp4"


def _receipt_path(output: Path) -> Path:
    short_key = hashlib.sha256(output.name.encode("utf-8")).hexdigest()[:16]
    return output.with_name(f".owner-{short_key}{CACHE_RECEIPT_SUFFIX}")


def _validate_cache_name(
    path: Path,
    lease: _CacheLease,
    inputs: ReviewInputs,
    *,
    allow_temporary: bool,
) -> None:
    expected = _expected_output(lease, inputs)
    allowed = path == expected
    if allow_temporary and path.parent == lease.directory:
        prefix = f".{expected.stem}."
        suffix = ".part.mp4"
        middle = path.name[len(prefix) : -len(suffix)]
        allowed = allowed or (
            path.name.startswith(prefix)
            and path.name.endswith(suffix)
            and len(middle) == 32
            and all(character in "0123456789abcdef" for character in middle)
        )
    if not allowed:
        raise ReviewError("兼容预览缓存路径不属于当前审核任务。")


def _receipt_payload(
    output: Path,
    inputs: ReviewInputs,
    identity: PreviewFileIdentity,
) -> bytes:
    payload = {
        "schema_version": "1.0",
        "preview_version": PREVIEW_VERSION,
        "file_name": output.name,
        "video_sha256": inputs.video_sha256,
        "device": identity.device,
        "inode": identity.inode,
        "size": identity.size,
        "content_sha256": identity.content_sha256,
    }
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )


def _read_receipt(handle: BinaryIO, output: Path, inputs: ReviewInputs) -> dict[str, object]:
    handle.seek(0)
    raw = handle.read(8_193)
    if len(raw) > 8_192:
        raise ReviewError("兼容预览缓存所有权收据无效。")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ReviewError("兼容预览缓存所有权收据无效。") from None
    required = {
        "schema_version",
        "preview_version",
        "file_name",
        "video_sha256",
        "device",
        "inode",
        "size",
        "content_sha256",
    }
    if not isinstance(payload, dict) or set(payload) != required:
        raise ReviewError("兼容预览缓存所有权收据无效。")
    if (
        payload["schema_version"] != "1.0"
        or payload["preview_version"] != PREVIEW_VERSION
        or payload["file_name"] != output.name
        or payload["video_sha256"] != inputs.video_sha256
        or isinstance(payload["device"], bool)
        or not isinstance(payload["device"], int)
        or isinstance(payload["inode"], bool)
        or not isinstance(payload["inode"], int)
        or isinstance(payload["size"], bool)
        or not isinstance(payload["size"], int)
        or not isinstance(payload["content_sha256"], str)
        or len(payload["content_sha256"]) != 64
    ):
        raise ReviewError("兼容预览缓存所有权收据无效。")
    return payload


@contextmanager
def _open_owned_cache(
    output: Path,
    lease: _CacheLease,
    inputs: ReviewInputs,
    *,
    calculate_hash: bool,
    allow_external_reopen: bool = False,
) -> Iterator[tuple[_OwnedCacheRecord, BinaryIO] | None]:
    receipt = _receipt_path(output)
    output_exists = os.path.lexists(output)
    receipt_exists = os.path.lexists(receipt)
    if not output_exists and not receipt_exists:
        yield None
        return
    if not output_exists or not receipt_exists:
        raise ReviewError("兼容预览缓存目标存在未知或不完整文件。")
    lease.verify()
    with _open_locked_plain_file(
        output, allow_external_reopen=allow_external_reopen
    ) as output_handle:
        output_identity = _preview_identity(
            output_handle, calculate_hash=calculate_hash
        )
        with _open_locked_plain_file(receipt) as receipt_handle:
            receipt_identity = _preview_identity(
                receipt_handle, calculate_hash=False
            )
            payload = _read_receipt(receipt_handle, output, inputs)
            if (payload["device"], payload["inode"]) != output_identity.owner_key:
                raise ReviewError("兼容预览缓存文件身份与所有权收据不一致。")
            content_matches = (
                calculate_hash
                and payload["size"] == output_identity.size
                and payload["content_sha256"] == output_identity.content_sha256
            )
            record = _OwnedCacheRecord(
                output_identity,
                receipt_identity,
                content_matches,
            )
            lease.verify()
            yield record, output_handle


def _resolve_tools(paths: FFmpegPaths | None) -> FFmpegPaths:
    if paths is not None:
        return paths
    try:
        return resolve_ffmpeg_paths()
    except Exception:
        raise ReviewError("项目本地 FFmpeg/ffprobe 不可用。") from None


def _audio_filter(inputs: ReviewInputs) -> str:
    audio_start = inputs.audio_start_time_seconds or 0.0
    relative_start = audio_start - inputs.video_start_time_seconds
    duration = inputs.video_duration_ms / 1000
    filters: list[str] = ["asetpts=PTS-STARTPTS"]
    if relative_start < -0.0005:
        filters.extend(
            (f"atrim=start={-relative_start:.6f}", "asetpts=PTS-STARTPTS")
        )
    if relative_start > 0.0005:
        filters.append(f"adelay={int(round(relative_start * 1000))}:all=1")
    filters.extend((f"apad=whole_dur={duration:.3f}", f"atrim=duration={duration:.3f}"))
    return ",".join(filters)


def preview_ffmpeg_arguments(
    inputs: ReviewInputs,
    temporary_output: Path,
) -> tuple[str | Path, ...]:
    arguments: list[str | Path] = [
        "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", inputs.video_path,
        "-map", "0:v:0",
    ]
    if inputs.has_audio:
        arguments.extend(("-map", "0:a:0", "-af", _audio_filter(inputs)))
    arguments.extend((
        "-vf", PREVIEW_FILTER, "-c:v", "libx264", "-profile:v", "main",
        "-preset", "veryfast", "-crf", "29", "-pix_fmt", "yuv420p",
        "-threads", "2",
    ))
    if inputs.has_audio:
        arguments.extend(("-c:a", "aac", "-ac", "2", "-b:a", "96k"))
    arguments.extend(("-movflags", "+faststart", temporary_output))
    return tuple(arguments)


def _valid_dimensions(probe: MediaProbe, inputs: ReviewInputs) -> tuple[int, int] | None:
    if not probe.video_streams:
        return None
    width = probe.video_streams[0].width
    height = probe.video_streams[0].height
    if (
        isinstance(width, bool) or not isinstance(width, int) or width <= 0
        or isinstance(height, bool) or not isinstance(height, int) or height <= 0
        or width > min(MAX_PREVIEW_WIDTH, inputs.video_width)
        or height > min(MAX_PREVIEW_HEIGHT, inputs.video_height)
        or width % 2 or height % 2
    ):
        return None
    return width, height


def _validate_preview_metadata(
    path: Path,
    inputs: ReviewInputs,
    *,
    paths: FFmpegPaths,
    probe_function: ProbeFunction,
) -> MediaProbe | None:
    try:
        probe = probe_function(
            path, paths=paths, require_audio=False, timeout_seconds=30.0
        )
        dimensions = _valid_dimensions(probe, inputs)
        if dimensions is None:
            return None
        video = probe.video_streams[0]
        if (
            video.codec_name != "h264" or video.pixel_format != "yuv420p"
            or video.profile != "Main" or video.start_time_seconds is None
            or abs(video.start_time_seconds) > MAX_START_TIME_SECONDS
        ):
            return None
        duration_ms = int(round(probe.duration_seconds * 1000))
        if (
            not math.isfinite(probe.duration_seconds) or probe.duration_seconds <= 0
            or abs(duration_ms - inputs.video_duration_ms) > MAX_DURATION_MISMATCH_MS
        ):
            return None
        if inputs.has_audio:
            if not probe.audio_streams or probe.audio_streams[0].codec_name != "aac":
                return None
            audio_start = probe.audio_streams[0].start_time_seconds
            if audio_start is None or abs(audio_start) > MAX_START_TIME_SECONDS:
                return None
        elif probe.audio_streams:
            return None

        width, height = dimensions
        source_ratio = inputs.video_width / inputs.video_height
        proxy_ratio = width / height
        if abs(proxy_ratio - source_ratio) / source_ratio > 0.01:
            return None
        return probe
    except Exception:
        return None


def validate_preview_proxy(
    path: Path,
    inputs: ReviewInputs,
    *,
    paths: FFmpegPaths,
    probe_function: ProbeFunction = probe_media,
) -> MediaProbe | None:
    """Return probe data only for a safe, complete proxy matching the v3 contract."""

    try:
        with _cache_lease(inputs, create=False) as lease:
            _validate_cache_name(path, lease, inputs, allow_temporary=True)
            with _open_locked_plain_file(
                path, allow_external_reopen=True
            ) as handle:
                if os.fstat(handle.fileno()).st_size <= 0:
                    return None
                identity = _preview_identity(handle, calculate_hash=True)
                probe = _validate_preview_metadata(
                    path, inputs, paths=paths, probe_function=probe_function
                )
                _verify_path_snapshot(path, handle, identity)
                return probe
    except Exception:
        return None


def _inputs_match_bound_hashes(inputs: ReviewInputs) -> bool:
    try:
        return (
            sha256_file(inputs.video_path) == inputs.video_sha256
            and sha256_file(inputs.timeline_path) == inputs.timeline_sha256
            and sha256_file(inputs.analysis_path) == inputs.analysis_sha256
        )
    except OSError:
        return False


def _write_reserved_file(path: Path, payload: bytes) -> PreviewFileIdentity:
    try:
        with path.open("xb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        raise ReviewError("兼容预览临时文件无法安全创建。") from None
    with _open_locked_plain_file(path) as handle:
        return _preview_identity(handle, calculate_hash=True)


def _win_publish_open_handle(handle: BinaryIO, destination: Path) -> None:
    raw_handle = msvcrt.get_osfhandle(handle.fileno())  # type: ignore[name-defined]
    encoded = str(destination.absolute()).encode("utf-16-le")
    offset = _FileRenameInfoHeader.FileName.offset  # type: ignore[name-defined]
    # Windows expects room for the flexible-array WCHAR terminator even though
    # FileNameLength itself excludes that terminator.
    buffer = ctypes.create_string_buffer(offset + len(encoded) + 2)
    header = ctypes.cast(
        buffer, ctypes.POINTER(_FileRenameInfoHeader)  # type: ignore[name-defined]
    ).contents
    header.ReplaceIfExists = 0
    header.RootDirectory = None
    header.FileNameLength = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
    if not _set_file_information(  # type: ignore[name-defined]
        wintypes.HANDLE(raw_handle),  # type: ignore[name-defined]
        _FILE_RENAME_INFO_CLASS,  # type: ignore[name-defined]
        buffer,
        len(buffer),
    ):
        error = ctypes.get_last_error()
        if error in (80, 183):
            raise FileExistsError(error, os.strerror(error), str(destination))
        raise OSError(error, os.strerror(error), str(destination))


def _publish_open_file(handle: BinaryIO, source: Path, destination: Path) -> None:
    if os.path.lexists(destination):
        raise FileExistsError(str(destination))
    if os.name == "nt":
        _win_publish_open_handle(handle, destination)
        return
    os.link(source, destination, follow_symlinks=False)
    os.unlink(source)


def _delete_open_file(handle: BinaryIO, path: Path) -> None:
    if os.name == "nt":
        raw_handle = msvcrt.get_osfhandle(handle.fileno())  # type: ignore[name-defined]
        disposition = _FileDispositionInfo(True)  # type: ignore[name-defined]
        if not _set_file_information(  # type: ignore[name-defined]
            wintypes.HANDLE(raw_handle),  # type: ignore[name-defined]
            _FILE_DISPOSITION_INFO_CLASS,  # type: ignore[name-defined]
            ctypes.byref(disposition),
            ctypes.sizeof(disposition),
        ):
            error = ctypes.get_last_error()
            raise OSError(error, os.strerror(error), str(path))
        return
    os.unlink(path)


def _discard_owned_file(
    path: Path,
    expected_owner: tuple[int, int],
    lease: _CacheLease,
    *,
    strict: bool,
) -> None:
    if not os.path.lexists(path):
        return
    try:
        lease.verify()
        with _open_publish_file(path) as handle:
            current = _preview_identity(handle, calculate_hash=False)
            if current.owner_key != expected_owner:
                if strict:
                    raise ReviewError("兼容预览缓存文件身份发生变化。")
                return
            _delete_open_file(handle, path)
        lease.verify()
    except ReviewError:
        if strict:
            raise
    except OSError:
        if strict:
            raise ReviewError("兼容预览缓存文件无法安全清理。") from None


def _inspect_owned_cache(
    output: Path,
    lease: _CacheLease,
    inputs: ReviewInputs,
    *,
    paths: FFmpegPaths,
    probe_function: ProbeFunction,
    validate_media: bool,
) -> tuple[_OwnedCacheRecord | None, MediaProbe | None]:
    with _open_owned_cache(
        output,
        lease,
        inputs,
        calculate_hash=True,
        allow_external_reopen=validate_media,
    ) as opened:
        if opened is None:
            return None, None
        record, _output_handle = opened
        probe = None
        if record.content_matches_receipt and validate_media:
            probe = _validate_preview_metadata(
                output,
                inputs,
                paths=paths,
                probe_function=probe_function,
            )
            _verify_path_snapshot(output, _output_handle, record.output_identity)
        return record, probe


def validate_preview_media_path(
    path: Path,
    inputs: ReviewInputs,
    *,
    expected_identity: PreviewFileIdentity | None = None,
) -> PreviewFileIdentity:
    """Return the exact owned file identity accepted for local serving."""

    with _cache_lease(inputs, create=False) as lease:
        _validate_cache_name(path, lease, inputs, allow_temporary=False)
        with _open_owned_cache(
            path, lease, inputs, calculate_hash=True
        ) as opened:
            if opened is None:
                raise ReviewError("兼容预览尚未准备好。")
            record, _handle = opened
            if not record.content_matches_receipt:
                raise ReviewError("兼容预览缓存内容发生变化。")
            if expected_identity is not None and record.output_identity != expected_identity:
                raise ReviewError("兼容预览缓存文件身份发生变化。")
            return record.output_identity


@contextmanager
def open_validated_preview_media(
    path: Path,
    inputs: ReviewInputs,
    expected_identity: PreviewFileIdentity,
) -> Iterator[BinaryIO]:
    """Open and hold the same verified file object for one HTTP response."""

    with _cache_lease(inputs, create=False) as lease:
        _validate_cache_name(path, lease, inputs, allow_temporary=False)
        with _open_owned_cache(
            path, lease, inputs, calculate_hash=False
        ) as opened:
            if opened is None:
                raise ReviewError("兼容预览尚未准备好。")
            record, handle = opened
            current = record.output_identity
            if (
                current.owner_key != expected_identity.owner_key
                or current.size != expected_identity.size
                or current.mtime_ns != expected_identity.mtime_ns
                or current.ctime_ns != expected_identity.ctime_ns
            ):
                raise ReviewError("兼容预览缓存文件身份发生变化。")
            handle.seek(0)
            yield handle


def ensure_preview_proxy(
    inputs: ReviewInputs,
    *,
    paths: FFmpegPaths | None = None,
    process_function: ProcessFunction = run_process,
    probe_function: ProbeFunction = probe_media,
    timeout_seconds: float = 14_400.0,
) -> PreviewResult:
    """Create or reuse one validated full-duration browser preview proxy."""

    resolved_paths = _resolve_tools(paths)
    if not _inputs_match_bound_hashes(inputs):
        raise ReviewError("审核输入在生成兼容预览前发生变化。")

    with _cache_lease(inputs, create=True) as lease:
        output = _expected_output(lease, inputs)
        prior_record, cached_probe = _inspect_owned_cache(
            output,
            lease,
            inputs,
            paths=resolved_paths,
            probe_function=probe_function,
            validate_media=True,
        )
        if prior_record is not None and cached_probe is not None:
            width, height = _valid_dimensions(cached_probe, inputs) or (0, 0)
            return PreviewResult(
                output,
                True,
                0.0,
                width,
                height,
                prior_record.output_identity.size,
                prior_record.output_identity,
            )

        temporary = output.with_name(f".{output.stem}.{uuid4().hex}.part.mp4")
        receipt = _receipt_path(output)
        receipt_temporary = receipt.with_name(f".{uuid4().hex}.owner.part")
        temporary_identity = _write_reserved_file(temporary, b"")
        receipt_temporary_identity: PreviewFileIdentity | None = None
        published_output_identity: PreviewFileIdentity | None = None
        published_receipt_identity: PreviewFileIdentity | None = None
        completed = False
        process_result: ProcessResult | None = None
        try:
            lease.verify()
            process_result = process_function(
                resolved_paths.ffmpeg,
                preview_ffmpeg_arguments(inputs, temporary),
                timeout_seconds=timeout_seconds,
            )

            with _open_locked_plain_file(
                temporary, allow_external_reopen=True
            ) as handle:
                generated_identity = _preview_identity(handle, calculate_hash=True)
                if generated_identity.owner_key != temporary_identity.owner_key:
                    raise ReviewError("兼容预览临时文件身份发生变化。")
                probe = _validate_preview_metadata(
                    temporary,
                    inputs,
                    paths=resolved_paths,
                    probe_function=probe_function,
                )
                if probe is None:
                    raise ReviewError("兼容预览未通过格式或时间轴校验。")
                _verify_path_snapshot(temporary, handle, generated_identity)

            if not _inputs_match_bound_hashes(inputs):
                raise ReviewError("审核输入在生成兼容预览期间发生变化。")
            lease.verify()

            current_record, _ = _inspect_owned_cache(
                output,
                lease,
                inputs,
                paths=resolved_paths,
                probe_function=probe_function,
                validate_media=False,
            )
            if prior_record is None:
                if current_record is not None:
                    raise ReviewError("兼容预览缓存目标在生成期间被其他文件占用。")
            else:
                if (
                    current_record is None
                    or current_record.output_identity.owner_key
                    != prior_record.output_identity.owner_key
                    or current_record.receipt_identity.owner_key
                    != prior_record.receipt_identity.owner_key
                ):
                    raise ReviewError("兼容预览缓存目标在生成期间发生变化。")
                _discard_owned_file(
                    output,
                    prior_record.output_identity.owner_key,
                    lease,
                    strict=True,
                )
                _discard_owned_file(
                    receipt,
                    prior_record.receipt_identity.owner_key,
                    lease,
                    strict=True,
                )

            with _open_publish_file(temporary) as output_handle:
                publish_identity = _preview_identity(
                    output_handle, calculate_hash=True
                )
                if publish_identity != generated_identity:
                    raise ReviewError("兼容预览临时文件在发布前发生变化。")
                lease.verify()
                _publish_open_file(output_handle, temporary, output)
                lease.verify()
                final_output_identity = _preview_identity(
                    output_handle, calculate_hash=True
                )
                if (
                    final_output_identity.owner_key != publish_identity.owner_key
                    or final_output_identity.size != publish_identity.size
                    or final_output_identity.content_sha256
                    != publish_identity.content_sha256
                ):
                    raise ReviewError("兼容预览发布后的文件身份发生变化。")
                published_output_identity = final_output_identity

                receipt_temporary_identity = _write_reserved_file(
                    receipt_temporary,
                    _receipt_payload(output, inputs, final_output_identity),
                )
                with _open_publish_file(receipt_temporary) as receipt_handle:
                    current_receipt_identity = _preview_identity(
                        receipt_handle, calculate_hash=True
                    )
                    if current_receipt_identity != receipt_temporary_identity:
                        raise ReviewError("兼容预览所有权收据在发布前发生变化。")
                    lease.verify()
                    _publish_open_file(receipt_handle, receipt_temporary, receipt)
                    published_receipt_identity = current_receipt_identity
                    lease.verify()

                    width, height = _valid_dimensions(probe, inputs) or (0, 0)
                    completed = True
                    return PreviewResult(
                        output,
                        False,
                        process_result.elapsed_seconds if process_result else 0.0,
                        width,
                        height,
                        final_output_identity.size,
                        final_output_identity,
                    )
        except ProcessExecutionError:
            raise ReviewError("兼容预览生成失败。") from None
        except ReviewError:
            raise
        except OSError:
            raise ReviewError("兼容预览无法安全发布。") from None
        finally:
            if not completed and published_receipt_identity is not None:
                _discard_owned_file(
                    receipt,
                    published_receipt_identity.owner_key,
                    lease,
                    strict=False,
                )
            if not completed and published_output_identity is not None:
                _discard_owned_file(
                    output,
                    published_output_identity.owner_key,
                    lease,
                    strict=False,
                )
            if receipt_temporary_identity is not None:
                _discard_owned_file(
                    receipt_temporary,
                    receipt_temporary_identity.owner_key,
                    lease,
                    strict=False,
                )
            _discard_owned_file(
                temporary,
                temporary_identity.owner_key,
                lease,
                strict=False,
            )
