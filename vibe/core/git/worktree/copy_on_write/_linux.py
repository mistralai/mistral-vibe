"""Linux copy-on-write backend (Btrfs subvolume snapshots and FICLONE reflinks).

- Btrfs: keeps the template in a subvolume and snapshots it in O(1) with
  `BTRFS_IOC_SNAP_CREATE_V2`, then reflinks the index with `FICLONE`.
- XFS, Btrfs fallback, bcachefs, OCFS2, ZFS 2.2+: reflinks the template tree
  via `cp -R -P --preserve=mode,timestamps --reflink=always` when GNU `cp` is
  available, falling back to a single-threaded Python `FICLONE` walk that
  preserves permissions and timestamps.
"""

from __future__ import annotations

from contextlib import suppress
import ctypes
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
from uuid import uuid4

from vibe.core.git.worktree.copy_on_write._backend import CopyOnWriteStrategy

_FICLONE = 0x40049409
_BTRFS_SUPER_MAGIC = 0x9123683E
_BTRFS_SUBVOL_INO = 256
_BTRFS_IOC_SNAP_DESTROY = 0x5000940F
_BTRFS_IOC_SNAP_CREATE_V2 = 0x50009417
_BTRFS_IOC_SUBVOL_CREATE_V2 = 0x50009418
_BTRFS_VOL_ARGS_SIZE = 4096
_BTRFS_VOL_ARGS_V2_NAME_OFFSET = 56
_BTRFS_VOL_ARGS_V2_NAME_MAX = 4039
_BTRFS_VOL_ARGS_NAME_OFFSET = 8
_BTRFS_VOL_ARGS_NAME_MAX = 4087


def _ioctl_ficlone(dest_fd: int, src_fd: int) -> None:
    import fcntl

    ficlone = getattr(fcntl, "FICLONE", _FICLONE)
    fcntl.ioctl(dest_fd, ficlone, src_fd)


def _clone_file(source: Path, destination: Path) -> None:
    open_ro = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    src_fd = os.open(source, open_ro)
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Not a regular file: {source}")
        dst_fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            _ioctl_ficlone(dst_fd, src_fd)
            os.fchmod(dst_fd, stat.S_IMODE(st.st_mode))
            os.utime(dst_fd, ns=(st.st_atime_ns, st.st_mtime_ns))
        except BaseException:
            os.close(dst_fd)
            with suppress(OSError):
                destination.unlink()
            raise
        os.close(dst_fd)
    finally:
        os.close(src_fd)


def _clone_index(template_index: Path, target_index: Path) -> None:
    try:
        _clone_file(template_index, target_index)
    except OSError:
        shutil.copyfile(template_index, target_index)
    with suppress(OSError):
        os.utime(target_index, None)


def _chmod_tree_writable(root: Path) -> None:
    stack = [root]
    while stack:
        current = stack.pop()
        with suppress(OSError):
            os.chmod(current, 0o700)
        with suppress(OSError), os.scandir(current) as listing:
            for child in listing:
                if child.is_dir(follow_symlinks=False):
                    stack.append(Path(child.path))


def _clear_target_entries(target: Path) -> None:
    for entry in list(target.iterdir()):
        if entry.name == ".git":
            continue
        if entry.is_dir() and not entry.is_symlink():
            try:
                shutil.rmtree(entry)
            except PermissionError:
                _chmod_tree_writable(entry)
                shutil.rmtree(entry)
        else:
            entry.unlink()


def _clone_tree_cp(template_path: Path, target: Path) -> bool:
    entries = [
        str(entry) for entry in sorted(template_path.iterdir()) if entry.name != ".git"
    ]
    if not entries:
        return True
    try:
        result = subprocess.run(
            [
                "cp",
                "-R",
                "-P",
                "--preserve=mode,timestamps",
                "--reflink=always",
                "-t",
                str(target),
                "--",
                *entries,
            ],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def _clone_tree(template_path: Path, target: Path) -> None:
    if _clone_tree_cp(template_path, target):
        return
    _clear_target_entries(target)
    dirs: list[tuple[Path, int, tuple[int, int]]] = []
    stack: list[tuple[Path, Path]] = [(template_path, target)]
    while stack:
        src_dir, dst_dir = stack.pop()
        with os.scandir(src_dir) as listing:
            for entry in listing:
                if src_dir == template_path and entry.name == ".git":
                    continue
                src_entry = Path(entry.path)
                dst_entry = dst_dir / entry.name
                st = entry.stat(follow_symlinks=False)
                mode = st.st_mode
                if stat.S_ISDIR(mode):
                    dst_entry.mkdir(mode=0o700, exist_ok=True)
                    dirs.append((
                        dst_entry,
                        stat.S_IMODE(mode),
                        (st.st_atime_ns, st.st_mtime_ns),
                    ))
                    stack.append((src_entry, dst_entry))
                elif stat.S_ISLNK(mode):
                    with suppress(FileNotFoundError):
                        dst_entry.unlink()
                    os.symlink(os.readlink(src_entry), dst_entry)
                    with suppress(NotImplementedError, OSError):
                        os.utime(
                            dst_entry,
                            ns=(st.st_atime_ns, st.st_mtime_ns),
                            follow_symlinks=False,
                        )
                elif stat.S_ISREG(mode):
                    with suppress(FileNotFoundError):
                        dst_entry.unlink()
                    _clone_file(src_entry, dst_entry)
                else:
                    raise OSError(f"Unsupported file type in template: {src_entry}")

    for dst_dir, mode, times in reversed(dirs):
        os.chmod(dst_dir, mode)
        with suppress(OSError):
            os.utime(dst_dir, ns=times)


def _populate_btrfs_snapshot(template_path: Path, target: Path) -> None:
    git_pointer = (target / ".git").read_bytes()
    staging = target.parent / f".cow-snap-{target.name}-{uuid4().hex}"
    backup = target.parent / f".cow-orig-{target.name}-{uuid4().hex}"
    _btrfs_create_snapshot(template_path, staging)
    swapped = False
    try:
        (staging / ".git").write_bytes(git_pointer)
        target.rename(backup)
        try:
            staging.rename(target)
            swapped = True
        except BaseException:
            backup.rename(target)
            raise
    except BaseException:
        if not swapped:
            with suppress(OSError):
                remove_tree(staging)
        raise
    with suppress(OSError):
        shutil.rmtree(backup)


def _is_btrfs_subvolume(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or st.st_ino != _BTRFS_SUBVOL_INO:
        return False
    return _filesystem_magic(path) == _BTRFS_SUPER_MAGIC


def _filesystem_magic(path: Path) -> int | None:
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        statfs = libc.statfs
        statfs.argtypes = (ctypes.c_char_p, ctypes.c_void_p)
        statfs.restype = ctypes.c_int

        class _StatFS(ctypes.Structure):
            _fields_ = (("f_type", ctypes.c_long), ("_rest", ctypes.c_byte * 256))

        buf = _StatFS()
        if statfs(os.fsencode(path), ctypes.byref(buf)) != 0:
            return None
        return int(buf.f_type)
    except (OSError, AttributeError):
        return None


def _pack_btrfs_vol_args_v2(name: str, *, src_fd: int = 0) -> bytearray:
    encoded = os.fsencode(name)
    if len(encoded) > _BTRFS_VOL_ARGS_V2_NAME_MAX:
        raise OSError(f"Btrfs subvolume name too long: {name}")
    buf = bytearray(_BTRFS_VOL_ARGS_SIZE)
    struct.pack_into("=qQQ", buf, 0, src_fd, 0, 0)
    buf[
        _BTRFS_VOL_ARGS_V2_NAME_OFFSET : _BTRFS_VOL_ARGS_V2_NAME_OFFSET + len(encoded)
    ] = encoded
    return buf


def _btrfs_create_subvolume(path: Path) -> None:
    import fcntl

    parent_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        buf = _pack_btrfs_vol_args_v2(path.name)
        fcntl.ioctl(parent_fd, _BTRFS_IOC_SUBVOL_CREATE_V2, buf, True)
    finally:
        os.close(parent_fd)


def _btrfs_create_snapshot(source: Path, destination: Path) -> None:
    import fcntl

    src_fd = os.open(source, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        parent_fd = os.open(
            destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            buf = _pack_btrfs_vol_args_v2(destination.name, src_fd=src_fd)
            fcntl.ioctl(parent_fd, _BTRFS_IOC_SNAP_CREATE_V2, buf, True)
        finally:
            os.close(parent_fd)
    finally:
        os.close(src_fd)


def _btrfs_destroy_subvolume(path: Path) -> bool:
    import fcntl

    encoded = os.fsencode(path.name)
    if len(encoded) > _BTRFS_VOL_ARGS_NAME_MAX:
        return False
    buf = bytearray(_BTRFS_VOL_ARGS_SIZE)
    buf[_BTRFS_VOL_ARGS_NAME_OFFSET : _BTRFS_VOL_ARGS_NAME_OFFSET + len(encoded)] = (
        encoded
    )
    try:
        parent_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            fcntl.ioctl(parent_fd, _BTRFS_IOC_SNAP_DESTROY, buf, True)
            return True
        finally:
            os.close(parent_fd)
    except OSError:
        return False


def _btrfs_subvolume_supported(scratch: Path) -> bool:
    if _filesystem_magic(scratch) != _BTRFS_SUPER_MAGIC:
        return False
    subvol = scratch / "subvol"
    snap = scratch / "snap"
    try:
        _btrfs_create_subvolume(subvol)
        (subvol / "probe").write_bytes(b"probe")
        _btrfs_create_snapshot(subvol, snap)
        remove_tree(snap)
        remove_tree(subvol)
    except OSError:
        with suppress(OSError):
            remove_tree(snap)
        with suppress(OSError):
            remove_tree(subvol)
        return False
    return True


class _BtrfsSubvolumeStrategy:
    def populate(
        self,
        template_path: Path,
        target: Path,
        template_index: Path,
        target_index: Path,
    ) -> None:
        if _is_btrfs_subvolume(template_path):
            _populate_btrfs_snapshot(template_path, target)
        else:
            _clone_tree(template_path, target)
        _clone_index(template_index, target_index)


class _ReflinkStrategy:
    def populate(
        self,
        template_path: Path,
        target: Path,
        template_index: Path,
        target_index: Path,
    ) -> None:
        _clone_tree(template_path, target)
        _clone_index(template_index, target_index)


_BTRFS_SUBVOLUME = _BtrfsSubvolumeStrategy()
_REFLINK = _ReflinkStrategy()


def probe(scratch: Path) -> CopyOnWriteStrategy | None:
    source = scratch / "source"
    source.write_bytes(b"probe")
    _clone_file(source, scratch / "clone")
    if _btrfs_subvolume_supported(scratch):
        return _BTRFS_SUBVOLUME
    return _REFLINK


def prepare_template(path: Path) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if _filesystem_magic(path.parent) != _BTRFS_SUPER_MAGIC:
        return
    scratch = Path(tempfile.mkdtemp(prefix=".probe-", dir=path.parent))
    try:
        if not _btrfs_subvolume_supported(scratch):
            return
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    with suppress(OSError):
        _btrfs_create_subvolume(path)


def flush_template(path: Path) -> None:
    with suppress(OSError, AttributeError):
        libc = ctypes.CDLL(None, use_errno=True)
        syncfs = libc.syncfs
        syncfs.argtypes = [ctypes.c_int]
        syncfs.restype = ctypes.c_int
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            syncfs(fd)
        finally:
            os.close(fd)


def remove_tree(path: Path) -> None:
    if _is_btrfs_subvolume(path) and _btrfs_destroy_subvolume(path):
        return
    shutil.rmtree(path)
