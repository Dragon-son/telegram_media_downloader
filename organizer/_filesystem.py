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

    @staticmethod
    def _file_signature(info):
        return (info.st_dev, info.st_ino, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns)

    def _assert_root_binding(self):
        """Reject a root pathname replaced after this SecureFS was opened."""
        current = open_absolute_dir(self.root)
        try:
            original_info = os.fstat(self.fd)
            current_info = os.fstat(current)
            if (original_info.st_dev, original_info.st_ino) != (current_info.st_dev, current_info.st_ino):
                raise OrganizerError("Managed filesystem root was replaced")
        finally:
            os.close(current)

    def _open_dir_with_signature(self, relative=""):
        """Open a no-follow directory chain and record every directory inode."""
        if relative:
            validate_relative(relative, internal=True)
        self._assert_root_binding()
        fd = os.dup(self.fd)
        try:
            info = os.fstat(fd)
            signature = [(info.st_dev, info.st_ino)]
            for component in relative.split("/") if relative else []:
                before = os.stat(component, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(before.st_mode):
                    raise OrganizerError("Managed parent is not a directory")
                child = None
                try:
                    child = os.open(component, DIR_FLAGS, dir_fd=fd)
                    opened = os.fstat(child)
                    after = os.stat(component, dir_fd=fd, follow_symlinks=False)
                    identity = (before.st_dev, before.st_ino)
                    if (not stat.S_ISDIR(opened.st_mode) or
                            identity != (opened.st_dev, opened.st_ino) or
                            identity != (after.st_dev, after.st_ino)):
                        raise OrganizerError("Managed parent changed while opening")
                except BaseException:
                    if child is not None:
                        os.close(child)
                    raise
                os.close(fd)
                fd = child
                signature.append(identity)
            self._assert_root_binding()
            return fd, tuple(signature)
        except BaseException:
            os.close(fd)
            raise

    def _current_parent_signature(self, relative):
        parent = relative.rpartition("/")[0]
        fd, signature = self._open_dir_with_signature(parent)
        os.close(fd)
        return signature

    def directory_signature(self, relative=""):
        """Return a no-follow inode chain for a currently bound directory."""
        fd, signature = self._open_dir_with_signature(relative)
        os.close(fd)
        return signature

    def read_bytes_checked(self, relative, limit):
        """Read one regular file while binding its no-follow parent chain.

        The returned parent/file signatures can be supplied to
        ``replace_bytes_checked`` to reject a pathname or inode swapped between
        validation and atomic replacement.
        """
        validate_relative(relative, internal=True)
        if type(limit) is not int or limit < 0:
            raise OrganizerError("Invalid managed file read limit")
        parent, _, name = relative.rpartition("/")
        parent_fd, parent_signature = self._open_dir_with_signature(parent)
        source = None
        try:
            before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
                raise OrganizerError("Invalid or oversized managed file")
            source = os.open(name, FILE_FLAGS, dir_fd=parent_fd)
            opened = os.fstat(source)
            if (not stat.S_ISREG(opened.st_mode) or
                    self._file_signature(opened) != self._file_signature(before)):
                raise OrganizerError("Managed file changed while opening")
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
            after = os.fstat(source)
            named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if (self._file_signature(before) != self._file_signature(after) or
                    self._file_signature(before) != self._file_signature(named)):
                raise OrganizerError("Managed file changed during read")
            if self._current_parent_signature(relative) != parent_signature:
                raise OrganizerError("Managed parent changed during read")
            return b"".join(chunks), parent_signature, self._file_signature(before)
        finally:
            if source is not None:
                os.close(source)
            os.close(parent_fd)

    def replace_bytes_checked(self, relative, data, *, expected_parent_signature,
                              expected_file_signature, temporary_directory):
        """Replace a checked target using only journal-managed private staging.

        Never create unpublished bytes alongside public sidecars: a hard exit
        bypasses finally. The caller owns this transaction's staging tree and
        keeps it until index-directed rollback/roll-forward has completed.
        """
        validate_relative(relative, internal=True)
        if type(data) is not bytes:
            raise OrganizerError("Managed replacement data must be bytes")
        if (not isinstance(temporary_directory, str) or not re.fullmatch(
                r"\.organizer/staging/[0-9a-f]{32}/writes", temporary_directory)):
            raise OrganizerError("Managed replacement requires transaction staging")
        parent, _, name = relative.rpartition("/")
        parent_fd, parent_signature = self._open_dir_with_signature(parent)
        temporary = ".write-" + uuid.uuid4().hex
        temporary_fd = None
        temporary_created = False
        target_fd = None
        try:
            if parent_signature != expected_parent_signature:
                raise OrganizerError("Managed parent was replaced before update")
            before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if (not stat.S_ISREG(before.st_mode) or
                    self._file_signature(before) != expected_file_signature):
                raise OrganizerError("Managed file was replaced before update")
            check_fd = os.open(name, FILE_FLAGS, dir_fd=parent_fd)
            try:
                opened = os.fstat(check_fd)
                if (not stat.S_ISREG(opened.st_mode) or
                        self._file_signature(opened) != expected_file_signature):
                    raise OrganizerError("Managed file was replaced before update")
            finally:
                os.close(check_fd)

            temporary_fd, temporary_signature = self._open_dir_with_signature(temporary_directory)
            if os.fstat(temporary_fd).st_dev != os.fstat(parent_fd).st_dev:
                raise OrganizerError("Managed replacement staging is on a different filesystem")
            target_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                                os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=temporary_fd)
            temporary_created = True
            os.fchmod(target_fd, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(target_fd, view)
                if written <= 0:
                    raise OSError("Managed file replacement made no write progress")
                view = view[written:]
            os.fsync(target_fd)
            staged_signature = self._file_signature(os.fstat(target_fd))
            os.close(target_fd)
            target_fd = None

            current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            staged = os.stat(temporary, dir_fd=temporary_fd, follow_symlinks=False)
            if (not stat.S_ISREG(staged.st_mode) or
                    self._file_signature(staged) != staged_signature or
                    staged.st_uid != os.geteuid() or staged.st_nlink != 1 or
                    stat.S_IMODE(staged.st_mode) != 0o600 or
                    self.directory_signature(temporary_directory) != temporary_signature):
                raise OrganizerError("Managed replacement staging changed before atomic replacement")
            if (not stat.S_ISREG(current.st_mode) or
                    self._file_signature(current) != expected_file_signature or
                    self._current_parent_signature(relative) != expected_parent_signature):
                raise OrganizerError("Managed path changed before atomic replacement")
            os.replace(temporary, name, src_dir_fd=temporary_fd, dst_dir_fd=parent_fd)
            os.fsync(temporary_fd)
            os.fsync(parent_fd)
            if self._current_parent_signature(relative) != expected_parent_signature:
                raise OrganizerError("Managed parent changed during atomic replacement")
        finally:
            if target_fd is not None:
                os.close(target_fd)
            if temporary_fd is not None:
                try:
                    if temporary_created:
                        try:
                            os.unlink(temporary, dir_fd=temporary_fd)
                        except FileNotFoundError:
                            pass
                finally:
                    os.close(temporary_fd)
            os.close(parent_fd)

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
                # NAS default ACLs can ignore the requested creation mode.
                # Recovery deliberately accepts only private mode-0600 writes.
                os.fchmod(target, 0o600)
                view = memoryview(data)
                while view:
                    written = os.write(target, view)
                    if written <= 0:
                        raise OSError("Managed file write made no write progress")
                    view = view[written:]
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
