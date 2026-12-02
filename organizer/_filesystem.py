"""Descriptor-relative, no-follow filesystem operations for managed archives."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import uuid

from .errors import OrganizerError

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
MAX_MANAGED_JSON_BYTES = 16 * 1024 * 1024


def validate_relative(value, *, internal=False):
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 2048:
        raise OrganizerError("Output path must be a bounded relative path")
    parts = value.split("/")
    if len(parts) > 12:
        raise OrganizerError("Output path is too deep")
    for part in parts:
        if part in {"", ".", ".."} or len(part.encode("utf-8")) > 240 or part.rstrip(" .") != part or re.search(r'[<>:"\\|?*\x00-\x1f\x7f]', part):
            raise OrganizerError("Unsafe relative output path")
        if not internal and part.startswith(".organizer"):
            raise OrganizerError("Reserved organizer output path")
    return value


def absolute_path(path):
    raw = os.fspath(path)
    if not isinstance(raw, str) or "\x00" in raw or ".." in Path(raw).parts:
        raise OrganizerError("Unsafe filesystem root/source path")
    return os.path.abspath(raw)


def open_absolute_dir(path, create=False):
    absolute = absolute_path(path)
    fd = os.open("/", DIR_FLAGS)
    try:
        for component in Path(absolute).parts[1:]:
            if create:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(component, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


class SourceFile:
    def __init__(self, path, expected_size=None, reused=False):
        self.path = absolute_path(path)
        self.name = os.path.basename(self.path)
        if self.name.lower().endswith((".part", ".partial", ".tmp", ".download", ".crdownload")):
            raise OrganizerError("Incomplete temporary media file")
        self.parent_fd = open_absolute_dir(os.path.dirname(self.path))
        try:
            self.fd = os.open(self.name, FILE_FLAGS, dir_fd=self.parent_fd)
            self.before = os.fstat(self.fd)
            if not stat.S_ISREG(self.before.st_mode) or self.before.st_size <= 0:
                raise OrganizerError("Media must be a nonempty regular file")
            if expected_size is not None and self.before.st_size != expected_size:
                raise OrganizerError("Media is incomplete: declared size does not match")
            self.reused = reused
        except BaseException:
            if hasattr(self, "fd"):
                os.close(self.fd)
            os.close(self.parent_fd)
            raise

    def unchanged(self):
        now = os.fstat(self.fd)
        if (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns) != (self.before.st_dev, self.before.st_ino, self.before.st_size, self.before.st_mtime_ns):
            raise OrganizerError("Source media changed during archive preparation")

    def close(self):
        os.close(self.fd)
        os.close(self.parent_fd)


class SecureFS:
    def __init__(self, root, create=True):
        self.root = absolute_path(root)
        self.fd = open_absolute_dir(self.root, create=create)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        os.close(self.fd)

    def open_dir(self, relative="", create=False):
        if relative:
            validate_relative(relative, internal=True)
        fd = os.dup(self.fd)
        try:
            for component in relative.split("/") if relative else []:
                if create:
                    try:
                        os.mkdir(component, mode=0o700, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                child = os.open(component, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def parent(self, relative, create=False):
        validate_relative(relative, internal=True)
        folder, _, basename = relative.rpartition("/")
        fd = self.open_dir(folder, create=create)
        try:
            yield fd, basename
        finally:
            os.close(fd)

    def mkdir(self, relative):
        os.close(self.open_dir(relative, create=True))

    def exists(self, relative):
        try:
            with self.parent(relative) as (fd, name):
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    def assert_directory(self, relative):
        os.close(self.open_dir(relative))

    def read_bytes(self, relative, limit=16 * 1024 * 1024):
        with self.parent(relative) as (fd, name):
            source = os.open(name, FILE_FLAGS, dir_fd=fd)
        try:
            info = os.fstat(source)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise OrganizerError("Invalid or oversized managed file")
            chunks = []
            length = 0
            while True:
                chunk = os.read(source, min(65536, limit + 1 - length))
                if not chunk:
                    break
                chunks.append(chunk)
                length += len(chunk)
                if length > limit:
                    raise OrganizerError("Managed file exceeded read limit")
            return b"".join(chunks)
        finally:
            os.close(source)

    def read_json(self, relative, default=None):
        try:
            return json.loads(self.read_bytes(relative))
        except FileNotFoundError:
            return default
        except (UnicodeError, ValueError) as error:
            raise OrganizerError("Invalid managed JSON") from error

    def write_bytes(self, relative, data):
        with self.parent(relative, create=True) as (fd, name):
            temporary = ".write-" + uuid.uuid4().hex
            target = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(target, view):]
                os.fsync(target)
                os.close(target)
                target = None
                # Replacing a symlink never follows it, but reject one rather
                # than silently removing a suspicious managed pathname.
                try:
                    existing = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing and not stat.S_ISREG(existing.st_mode):
                    raise OrganizerError("Refusing non-regular managed target")
                os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            finally:
                if target is not None:
                    os.close(target)
                try:
                    os.unlink(temporary, dir_fd=fd)
                except FileNotFoundError:
                    pass

    def write_json(self, relative, value):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
        # Never commit state that the bounded reader cannot read next time.
        # In particular, an overflowing archive index must trigger rollback.
        if len(data) > MAX_MANAGED_JSON_BYTES:
            raise OrganizerError("Managed JSON/index capacity exceeded (16 MiB); existing archives are unchanged")
        self.write_bytes(relative, data)

    def rename(self, source, target):
        with self.parent(source) as (src_fd, src_name), self.parent(target, create=True) as (dst_fd, dst_name):
            # Source and target are known managed directories. No symlink is
            # followed even if a local user replaces a name concurrently.
            src = os.stat(src_name, dir_fd=src_fd, follow_symlinks=False)
            if not stat.S_ISDIR(src.st_mode):
                raise OrganizerError("Refusing to publish a non-directory")
            try:
                os.stat(dst_name, dir_fd=dst_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise OrganizerError("Publish target unexpectedly exists")
            os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
            os.fsync(src_fd)
            os.fsync(dst_fd)

    def unlink(self, relative):
        with self.parent(relative) as (fd, name):
            try:
                os.unlink(name, dir_fd=fd)
                os.fsync(fd)
            except FileNotFoundError:
                pass

    def remove_tree(self, relative):
        with self.parent(relative) as (parent_fd, name):
            try:
                info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not stat.S_ISDIR(info.st_mode):
                os.unlink(name, dir_fd=parent_fd)
                return
            fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
            try:
                self._empty_directory(fd)
            finally:
                os.close(fd)
            os.rmdir(name, dir_fd=parent_fd)
            os.fsync(parent_fd)

    def _empty_directory(self, fd):
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    child = os.open(entry.name, DIR_FLAGS, dir_fd=fd)
                    try:
                        self._empty_directory(child)
                    finally:
                        os.close(child)
                    os.rmdir(entry.name, dir_fd=fd)
                else:
                    os.unlink(entry.name, dir_fd=fd)

    def prune_parents(self, directory):
        parent = directory.rpartition("/")[0]
        while parent:
            try:
                with self.parent(parent) as (fd, name):
                    os.rmdir(name, dir_fd=fd)
            except OSError:
                return
            parent = parent.rpartition("/")[0]

    def list_names(self, relative):
        fd = self.open_dir(relative)
        try:
            return sorted(os.listdir(fd))
        finally:
            os.close(fd)

    @contextmanager
    def lock(self, relative):
        with self.parent(relative, create=True) as (fd, name):
            lock_fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        try:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                raise OrganizerError("Invalid managed lock")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(lock_fd)

    def transfer(self, source, relative):
        source.unchanged()
        with self.parent(relative, create=True) as (fd, name):
            linked = False
            try:
                os.link(source.name, name, src_dir_fd=source.parent_fd, dst_dir_fd=fd, follow_symlinks=False)
                linked = True
            except OSError:
                # EXDEV, filesystem policy or hardlink protection: copy the
                # already opened descriptor, never rename/move the source.
                pass
            if linked:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (source.before.st_dev, source.before.st_ino):
                    os.unlink(name, dir_fd=fd)
                    raise OrganizerError("Source pathname changed while hardlinking")
                os.fsync(source.fd)
            else:
                target = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
                try:
                    os.lseek(source.fd, 0, os.SEEK_SET)
                    remaining = source.before.st_size
                    while remaining:
                        chunk = os.read(source.fd, min(1024 * 1024, remaining))
                        if not chunk:
                            raise OrganizerError("Source was truncated during copy")
                        remaining -= len(chunk)
                        view = memoryview(chunk)
                        while view:
                            view = view[os.write(target, view):]
                    os.fsync(target)
                finally:
                    os.close(target)
            source.unchanged()
            os.fsync(fd)
        return "reused" if source.reused else ("hardlink" if linked else "copy")
