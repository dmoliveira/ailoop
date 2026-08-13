from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .models import LoopState, utc_now
from .paths import (
    ensure_dir,
    events_file,
    lock_file,
    mutation_lock_file,
    raw_loop_dir,
    retired_file,
    state_file,
    validate_loop_id,
)


class StateLockIntegrityError(OSError):
    """Raised when a state lock path cannot be trusted safely."""


class StateEventIntegrityError(OSError):
    """Raised when an event journal path cannot be trusted safely."""


class StateRetirementIntegrityError(OSError):
    """Raised when a retirement marker path cannot be trusted safely."""


@dataclass(slots=True)
class _OpenedStateLock:
    path: Path
    name: str
    root_descriptor: int
    directory_descriptor: int
    descriptor: int


@dataclass(slots=True)
class _OpenedEventJournal:
    path: Path
    loop_id: str
    root_descriptor: int
    loop_descriptor: int
    descriptor: int


@dataclass(slots=True)
class _OpenedRetirementMarker:
    path: Path
    root_descriptor: int
    directory_descriptor: int
    descriptor: int


_MAX_RETIREMENT_RECORD_BYTES = 64 * 1024


def _fsync_directory(path: Path) -> None:
    try:
        directory_fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(directory_fd)
    except OSError:
        pass
    finally:
        os.close(directory_fd)


def _atomic_write(path: Path, payload: str) -> None:
    ensure_dir(path.parent)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        _fsync_directory(path.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        temp_path.unlink(missing_ok=True)


class StateStore:
    def __init__(self, state_root: Path):
        self.state_root = ensure_dir(Path(os.path.abspath(state_root)))

    @staticmethod
    def _effective_uid() -> int | None:
        return os.geteuid() if hasattr(os, "geteuid") else None

    @classmethod
    def _validate_lock_directory_identity(
        cls,
        descriptor: int,
        named: os.stat_result,
        path: Path,
    ) -> None:
        opened = os.fstat(descriptor)
        expected_uid = cls._effective_uid()
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(named.st_mode)
            or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
            or (expected_uid is not None and opened.st_uid != expected_uid)
            or (expected_uid is not None and named.st_uid != expected_uid)
            or opened.st_mode & 0o022
            or named.st_mode & 0o022
        ):
            raise StateLockIntegrityError(f"Unsafe state lock directory: {path}")

    def _validate_state_root(self, descriptor: int) -> None:
        try:
            named = os.stat(self.state_root, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise StateLockIntegrityError(
                f"Unsafe state lock directory identity changed: {self.state_root}"
            ) from exc
        self._validate_lock_directory_identity(descriptor, named, self.state_root)

    def _validate_lock_directory(
        self,
        root_descriptor: int,
        directory_descriptor: int,
    ) -> None:
        path = self.state_root / ".locks"
        try:
            named = os.stat(".locks", dir_fd=root_descriptor, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise StateLockIntegrityError(
                f"Unsafe state lock directory identity changed: {path}"
            ) from exc
        self._validate_lock_directory_identity(directory_descriptor, named, path)

    @classmethod
    def _validate_lock_file_identity(cls, opened: _OpenedStateLock) -> None:
        try:
            descriptor_state = os.fstat(opened.descriptor)
            named_state = os.stat(
                opened.name,
                dir_fd=opened.directory_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError as exc:
            raise StateLockIntegrityError(
                f"Unsafe state lock identity changed: {opened.path}"
            ) from exc
        expected_uid = cls._effective_uid()
        if (descriptor_state.st_dev, descriptor_state.st_ino) != (
            named_state.st_dev,
            named_state.st_ino,
        ):
            raise StateLockIntegrityError(f"Unsafe state lock identity changed: {opened.path}")
        if (
            not stat.S_ISREG(descriptor_state.st_mode)
            or not stat.S_ISREG(named_state.st_mode)
            or descriptor_state.st_nlink != 1
            or named_state.st_nlink != 1
            or (expected_uid is not None and descriptor_state.st_uid != expected_uid)
            or (expected_uid is not None and named_state.st_uid != expected_uid)
        ):
            raise StateLockIntegrityError(f"Unsafe state lock file: {opened.path}")

    @classmethod
    def _preflight_lock_file(
        cls,
        directory_descriptor: int,
        name: str,
        path: Path,
    ) -> None:
        try:
            observed = os.stat(name, dir_fd=directory_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return
        expected_uid = cls._effective_uid()
        if (
            not stat.S_ISREG(observed.st_mode)
            or observed.st_nlink != 1
            or (expected_uid is not None and observed.st_uid != expected_uid)
        ):
            raise StateLockIntegrityError(f"Unsafe state lock file: {path}")

    def _validate_open_lock(self, opened: _OpenedStateLock) -> None:
        self._validate_state_root(opened.root_descriptor)
        self._validate_lock_directory(
            opened.root_descriptor,
            opened.directory_descriptor,
        )
        self._validate_lock_file_identity(opened)

    @staticmethod
    def _close_open_lock(opened: _OpenedStateLock) -> None:
        for descriptor in (
            opened.descriptor,
            opened.directory_descriptor,
            opened.root_descriptor,
        ):
            try:
                os.close(descriptor)
            except OSError:
                pass

    @staticmethod
    def _normalize_unsafe_open(
        path: Path,
        error: OSError,
        *,
        kind: str = "path",
    ) -> None:
        if error.errno in {errno.ELOOP, errno.EISDIR, errno.ENOTDIR, errno.ENXIO}:
            raise StateLockIntegrityError(f"Unsafe state lock {kind}: {path}") from error
        raise error

    def _open_lock_file(self, path: Path) -> _OpenedStateLock:
        # Directory descriptors pin the validated namespace. The configured
        # state-root ancestry and processes sharing our effective UID remain trusted.
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        if not no_follow:
            raise StateLockIntegrityError("Secure no-follow state locking is unavailable")
        directory_flag = getattr(os, "O_DIRECTORY", 0)
        if not directory_flag:
            raise StateLockIntegrityError("Secure state lock directory opening is unavailable")
        directory_flags = os.O_RDONLY | directory_flag | no_follow | getattr(os, "O_CLOEXEC", 0)
        root_descriptor = -1
        directory_descriptor = -1
        descriptor = -1
        try:
            try:
                root_descriptor = os.open(self.state_root, directory_flags)
            except OSError as exc:
                self._normalize_unsafe_open(self.state_root, exc, kind="directory")
            self._validate_state_root(root_descriptor)
            try:
                os.mkdir(".locks", mode=0o700, dir_fd=root_descriptor)
            except FileExistsError:
                pass
            try:
                directory_descriptor = os.open(
                    ".locks",
                    directory_flags,
                    dir_fd=root_descriptor,
                )
            except OSError as exc:
                self._normalize_unsafe_open(
                    self.state_root / ".locks",
                    exc,
                    kind="directory",
                )
            self._validate_lock_directory(root_descriptor, directory_descriptor)
            os.fchmod(directory_descriptor, 0o700)

            self._preflight_lock_file(directory_descriptor, path.name, path)
            file_flags = (
                os.O_RDWR | no_follow | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
            )
            for _attempt in range(3):
                try:
                    descriptor = os.open(
                        path.name,
                        file_flags,
                        dir_fd=directory_descriptor,
                    )
                except FileNotFoundError:
                    try:
                        descriptor = os.open(
                            path.name,
                            file_flags | os.O_CREAT | os.O_EXCL,
                            0o600,
                            dir_fd=directory_descriptor,
                        )
                    except FileExistsError:
                        continue
                    except OSError as exc:
                        self._normalize_unsafe_open(path, exc)
                except OSError as exc:
                    self._normalize_unsafe_open(path, exc)
                break
            else:
                raise StateLockIntegrityError(
                    f"Unsafe state lock identity changed during creation: {path}"
                )
            opened = _OpenedStateLock(
                path=path,
                name=path.name,
                root_descriptor=root_descriptor,
                directory_descriptor=directory_descriptor,
                descriptor=descriptor,
            )
            self._validate_open_lock(opened)
            os.fchmod(descriptor, 0o600)
            return opened
        except BaseException:
            for opened_descriptor in (descriptor, directory_descriptor, root_descriptor):
                if opened_descriptor >= 0:
                    try:
                        os.close(opened_descriptor)
                    except OSError:
                        pass
            raise

    @staticmethod
    def _write_all(descriptor: int, payload: bytes, error_message: str) -> None:
        remaining = memoryview(payload)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError(errno.EIO, error_message)
            remaining = remaining[written:]

    @staticmethod
    def _retirement_directory_flags() -> int:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        directory = getattr(os, "O_DIRECTORY", 0)
        if not no_follow:
            raise StateRetirementIntegrityError(
                "Secure no-follow retirement markers are unavailable"
            )
        if not directory:
            raise StateRetirementIntegrityError(
                "Secure retirement directory opening is unavailable"
            )
        return os.O_RDONLY | directory | no_follow | getattr(os, "O_CLOEXEC", 0)

    @staticmethod
    def _retirement_file_flags() -> int:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        non_block = getattr(os, "O_NONBLOCK", 0)
        if not no_follow:
            raise StateRetirementIntegrityError(
                "Secure no-follow retirement markers are unavailable"
            )
        if not non_block:
            raise StateRetirementIntegrityError(
                "Secure nonblocking retirement marker opening is unavailable"
            )
        return no_follow | non_block | getattr(os, "O_CLOEXEC", 0)

    @classmethod
    def _validate_retirement_directory_identity(
        cls,
        descriptor: int,
        named: os.stat_result,
        path: Path,
        *,
        kind: str,
    ) -> None:
        opened = os.fstat(descriptor)
        expected_uid = cls._effective_uid()
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(named.st_mode)
            or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
            or (expected_uid is not None and opened.st_uid != expected_uid)
            or (expected_uid is not None and named.st_uid != expected_uid)
            or opened.st_mode & 0o022
            or named.st_mode & 0o022
        ):
            raise StateRetirementIntegrityError(f"Unsafe retirement {kind}: {path}")

    @classmethod
    def _validate_retirement_marker_entry(
        cls,
        observed: os.stat_result,
        path: Path,
        *,
        allowed_links: set[int] | None = None,
    ) -> None:
        expected_uid = cls._effective_uid()
        if allowed_links is None:
            allowed_links = {1}
        if (
            not stat.S_ISREG(observed.st_mode)
            or observed.st_nlink not in allowed_links
            or (expected_uid is not None and observed.st_uid != expected_uid)
            or stat.S_IMODE(observed.st_mode) != 0o600
        ):
            raise StateRetirementIntegrityError(f"Unsafe retirement marker: {path}")

    @staticmethod
    def _normalize_unsafe_retirement_open(path: Path, error: OSError, *, kind: str) -> None:
        if error.errno in {errno.ELOOP, errno.EISDIR, errno.ENOTDIR, errno.ENXIO}:
            raise StateRetirementIntegrityError(f"Unsafe retirement {kind}: {path}") from error
        raise error

    def _validate_retirement_root(self, descriptor: int) -> None:
        try:
            named = os.stat(self.state_root, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise StateRetirementIntegrityError(
                f"Unsafe retirement directory identity changed: {self.state_root}"
            ) from exc
        self._validate_retirement_directory_identity(
            descriptor,
            named,
            self.state_root,
            kind="directory",
        )

    def _validate_retirement_directory(
        self,
        root_descriptor: int,
        directory_descriptor: int,
    ) -> None:
        path = self.state_root / ".retired"
        try:
            named = os.stat(".retired", dir_fd=root_descriptor, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise StateRetirementIntegrityError(
                f"Unsafe retirement directory identity changed: {path}"
            ) from exc
        self._validate_retirement_directory_identity(
            directory_descriptor,
            named,
            path,
            kind="directory",
        )

    def _open_retirement_root(self) -> int:
        descriptor = -1
        try:
            try:
                descriptor = os.open(self.state_root, self._retirement_directory_flags())
            except OSError as exc:
                self._normalize_unsafe_retirement_open(
                    self.state_root,
                    exc,
                    kind="directory",
                )
            self._validate_retirement_root(descriptor)
            return descriptor
        except BaseException:
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            raise

    def _open_retirement_directory(
        self,
        root_descriptor: int,
        *,
        create: bool,
    ) -> tuple[int, bool] | None:
        path = self.state_root / ".retired"
        created = False
        if create:
            try:
                os.mkdir(".retired", mode=0o700, dir_fd=root_descriptor)
                created = True
            except FileExistsError:
                pass
        directory_descriptor = -1
        try:
            try:
                directory_descriptor = os.open(
                    ".retired",
                    self._retirement_directory_flags(),
                    dir_fd=root_descriptor,
                )
            except FileNotFoundError as exc:
                if create:
                    raise StateRetirementIntegrityError(
                        f"Unsafe retirement directory identity changed: {path}"
                    ) from exc
                self._validate_retirement_root(root_descriptor)
                return None
            except OSError as exc:
                self._normalize_unsafe_retirement_open(path, exc, kind="directory")
            self._validate_retirement_root(root_descriptor)
            self._validate_retirement_directory(root_descriptor, directory_descriptor)
            if created:
                os.fsync(root_descriptor)
            return directory_descriptor, created
        except BaseException:
            if directory_descriptor >= 0:
                try:
                    os.close(directory_descriptor)
                except OSError:
                    pass
            raise

    def _validate_open_retirement_marker(
        self,
        opened: _OpenedRetirementMarker,
        *,
        allowed_links: set[int] | None = None,
    ) -> None:
        try:
            descriptor_state = os.fstat(opened.descriptor)
            named_state = os.stat(
                opened.path.name,
                dir_fd=opened.directory_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError as exc:
            raise StateRetirementIntegrityError(
                f"Unsafe retirement marker identity changed: {opened.path}"
            ) from exc
        self._validate_retirement_root(opened.root_descriptor)
        self._validate_retirement_directory(
            opened.root_descriptor,
            opened.directory_descriptor,
        )
        if (descriptor_state.st_dev, descriptor_state.st_ino) != (
            named_state.st_dev,
            named_state.st_ino,
        ):
            raise StateRetirementIntegrityError(
                f"Unsafe retirement marker identity changed: {opened.path}"
            )
        self._validate_retirement_marker_entry(
            descriptor_state,
            opened.path,
            allowed_links=allowed_links,
        )
        self._validate_retirement_marker_entry(
            named_state,
            opened.path,
            allowed_links=allowed_links,
        )

    @staticmethod
    def _close_retirement_descriptors(*descriptors: int) -> None:
        for descriptor in descriptors:
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass

    @classmethod
    def _close_open_retirement_marker(
        cls,
        opened: _OpenedRetirementMarker,
        *,
        close_root: bool,
    ) -> None:
        descriptors = (opened.descriptor, opened.directory_descriptor)
        if close_root:
            descriptors += (opened.root_descriptor,)
        cls._close_retirement_descriptors(*descriptors)

    def _open_retirement_marker_in_directory(
        self,
        root_descriptor: int,
        directory_descriptor: int,
        loop_id: str,
    ) -> _OpenedRetirementMarker | None:
        validate_loop_id(loop_id)
        marker_path = retired_file(self.state_root, loop_id)
        marker_descriptor = -1
        try:
            try:
                marker_descriptor = os.open(
                    marker_path.name,
                    os.O_RDONLY | self._retirement_file_flags(),
                    dir_fd=directory_descriptor,
                )
            except FileNotFoundError:
                self._validate_retirement_root(root_descriptor)
                self._validate_retirement_directory(root_descriptor, directory_descriptor)
                return None
            except OSError as exc:
                self._normalize_unsafe_retirement_open(marker_path, exc, kind="marker")
            opened = _OpenedRetirementMarker(
                path=marker_path,
                root_descriptor=root_descriptor,
                directory_descriptor=directory_descriptor,
                descriptor=marker_descriptor,
            )
            self._validate_open_retirement_marker(opened)
            return opened
        except BaseException:
            self._close_retirement_descriptors(marker_descriptor)
            raise

    def _open_retirement_marker_from_root(
        self,
        root_descriptor: int,
        loop_id: str,
    ) -> _OpenedRetirementMarker | None:
        directory_descriptor = -1
        try:
            opened_directory = self._open_retirement_directory(root_descriptor, create=False)
            if opened_directory is None:
                return None
            directory_descriptor, _ = opened_directory
            opened = self._open_retirement_marker_in_directory(
                root_descriptor,
                directory_descriptor,
                loop_id,
            )
            if opened is None:
                self._close_retirement_descriptors(directory_descriptor)
                directory_descriptor = -1
                return None
            directory_descriptor = -1
            return opened
        except BaseException:
            self._close_retirement_descriptors(directory_descriptor)
            raise

    def _open_retirement_marker(self, loop_id: str) -> _OpenedRetirementMarker | None:
        root_descriptor = -1
        try:
            root_descriptor = self._open_retirement_root()
            opened = self._open_retirement_marker_from_root(root_descriptor, loop_id)
            if opened is None:
                self._close_retirement_descriptors(root_descriptor)
                root_descriptor = -1
                return None
            root_descriptor = -1
            return opened
        except BaseException:
            self._close_retirement_descriptors(root_descriptor)
            raise

    @staticmethod
    def _read_retirement_marker(descriptor: int, path: Path) -> bytes:
        observed = os.fstat(descriptor)
        if observed.st_size > _MAX_RETIREMENT_RECORD_BYTES:
            raise StateRetirementIntegrityError(f"Retirement marker is too large: {path}")
        chunks: list[bytes] = []
        remaining = _MAX_RETIREMENT_RECORD_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        payload = b"".join(chunks)
        if len(payload) > _MAX_RETIREMENT_RECORD_BYTES:
            raise StateRetirementIntegrityError(f"Retirement marker is too large: {path}")
        return payload

    def _unlink_owned_retirement_temporary(
        self,
        descriptor: int,
        directory_descriptor: int,
        name: str,
        path: Path,
        *,
        allowed_links: set[int],
    ) -> bool:
        try:
            descriptor_state = os.fstat(descriptor)
            named_state = os.stat(
                name,
                dir_fd=directory_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            return False
        if (descriptor_state.st_dev, descriptor_state.st_ino) != (
            named_state.st_dev,
            named_state.st_ino,
        ):
            return False
        self._validate_retirement_marker_entry(
            descriptor_state,
            path,
            allowed_links=allowed_links,
        )
        self._validate_retirement_marker_entry(
            named_state,
            path,
            allowed_links=allowed_links,
        )
        os.unlink(name, dir_fd=directory_descriptor)
        return True

    @classmethod
    def _validate_event_directory_identity(
        cls,
        descriptor: int,
        named: os.stat_result,
        path: Path,
        *,
        kind: str = "directory",
    ) -> None:
        opened = os.fstat(descriptor)
        expected_uid = cls._effective_uid()
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(named.st_mode)
            or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
            or (expected_uid is not None and opened.st_uid != expected_uid)
            or (expected_uid is not None and named.st_uid != expected_uid)
            or opened.st_mode & 0o022
            or named.st_mode & 0o022
        ):
            raise StateEventIntegrityError(f"Unsafe event journal {kind}: {path}")

    @classmethod
    def _validate_event_regular_entry(
        cls,
        observed: os.stat_result,
        path: Path,
        *,
        kind: str,
        allowed_modes: set[int] | None = None,
    ) -> None:
        expected_uid = cls._effective_uid()
        mode = stat.S_IMODE(observed.st_mode)
        if (
            not stat.S_ISREG(observed.st_mode)
            or observed.st_nlink != 1
            or (expected_uid is not None and observed.st_uid != expected_uid)
            or mode & 0o022
            or (allowed_modes is not None and mode not in allowed_modes)
        ):
            raise StateEventIntegrityError(f"Unsafe event journal {kind}: {path}")

    @staticmethod
    def _normalize_unsafe_event_open(
        path: Path,
        error: OSError,
        *,
        kind: str,
    ) -> None:
        if error.errno in {errno.ELOOP, errno.EISDIR, errno.ENOTDIR, errno.ENXIO}:
            raise StateEventIntegrityError(f"Unsafe event journal {kind}: {path}") from error
        raise error

    def _validate_event_root(self, descriptor: int) -> None:
        try:
            named = os.stat(self.state_root, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise StateEventIntegrityError(
                f"Unsafe event journal directory identity changed: {self.state_root}"
            ) from exc
        self._validate_event_directory_identity(descriptor, named, self.state_root)

    def _validate_event_loop_directory(
        self,
        root_descriptor: int,
        loop_descriptor: int,
        loop_id: str,
    ) -> None:
        path = raw_loop_dir(self.state_root, loop_id)
        try:
            named = os.stat(loop_id, dir_fd=root_descriptor, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise StateEventIntegrityError(
                f"Unsafe event journal directory identity changed: {path}"
            ) from exc
        self._validate_event_directory_identity(loop_descriptor, named, path)

    def _secure_event_is_retired(
        self,
        root_descriptor: int,
        loop_id: str,
    ) -> bool:
        opened: _OpenedRetirementMarker | None = None
        try:
            opened = self._open_retirement_marker_from_root(root_descriptor, loop_id)
        except StateRetirementIntegrityError as exc:
            raise StateEventIntegrityError(
                f"Unsafe event journal retirement: {exc}"
            ) from exc
        try:
            return opened is not None
        finally:
            if opened is not None:
                self._close_open_retirement_marker(
                    opened,
                    close_root=False,
                )

    def _secure_event_state_exists(self, loop_descriptor: int, loop_id: str) -> bool:
        path = state_file(self.state_root, loop_id)
        try:
            observed = os.stat("state.json", dir_fd=loop_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return False
        self._validate_event_regular_entry(observed, path, kind="state")
        return True

    def _preflight_event_file(self, loop_descriptor: int, path: Path) -> bool:
        try:
            observed = os.stat(path.name, dir_fd=loop_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return False
        self._validate_event_regular_entry(
            observed,
            path,
            kind="file",
            allowed_modes={0o600, 0o644},
        )
        return True

    def _validate_event_file_identity(
        self,
        opened: _OpenedEventJournal,
        *,
        allowed_modes: set[int] | None,
    ) -> None:
        try:
            descriptor_state = os.fstat(opened.descriptor)
            named_state = os.stat(
                opened.path.name,
                dir_fd=opened.loop_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError as exc:
            raise StateEventIntegrityError(
                f"Unsafe event journal identity changed: {opened.path}"
            ) from exc
        if (descriptor_state.st_dev, descriptor_state.st_ino) != (
            named_state.st_dev,
            named_state.st_ino,
        ):
            raise StateEventIntegrityError(f"Unsafe event journal identity changed: {opened.path}")
        self._validate_event_regular_entry(
            descriptor_state,
            opened.path,
            kind="file",
            allowed_modes=allowed_modes,
        )
        self._validate_event_regular_entry(
            named_state,
            opened.path,
            kind="file",
            allowed_modes=allowed_modes,
        )

    def _validate_open_event_journal(self, opened: _OpenedEventJournal) -> None:
        self._validate_event_root(opened.root_descriptor)
        self._validate_event_loop_directory(
            opened.root_descriptor,
            opened.loop_descriptor,
            opened.loop_id,
        )
        if not self._secure_event_state_exists(opened.loop_descriptor, opened.loop_id):
            raise StateEventIntegrityError(
                f"Unsafe event journal state identity changed: "
                f"{state_file(self.state_root, opened.loop_id)}"
            )
        self._validate_event_file_identity(opened, allowed_modes={0o600})

    @staticmethod
    def _close_event_descriptors(*descriptors: int) -> None:
        for descriptor in descriptors:
            try:
                os.close(descriptor)
            except OSError:
                pass

    @classmethod
    def _close_open_event_journal(cls, opened: _OpenedEventJournal) -> None:
        cls._close_event_descriptors(
            opened.descriptor,
            opened.loop_descriptor,
            opened.root_descriptor,
        )

    def _open_event_journal(
        self,
        loop_id: str,
        event: dict,
    ) -> tuple[_OpenedEventJournal, bytes] | None:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        directory_flag = getattr(os, "O_DIRECTORY", 0)
        non_block = getattr(os, "O_NONBLOCK", 0)
        if not no_follow:
            raise StateEventIntegrityError("Secure no-follow event journaling is unavailable")
        if not directory_flag:
            raise StateEventIntegrityError("Secure event journal directory opening is unavailable")
        if not non_block:
            raise StateEventIntegrityError("Secure nonblocking event journaling is unavailable")
        directory_flags = os.O_RDONLY | directory_flag | no_follow | getattr(os, "O_CLOEXEC", 0)
        root_descriptor = -1
        loop_descriptor = -1
        descriptor = -1
        try:
            try:
                root_descriptor = os.open(self.state_root, directory_flags)
            except OSError as exc:
                self._normalize_unsafe_event_open(
                    self.state_root,
                    exc,
                    kind="directory",
                )
            self._validate_event_root(root_descriptor)
            if self._secure_event_is_retired(root_descriptor, loop_id):
                self._close_event_descriptors(root_descriptor)
                return None
            try:
                loop_descriptor = os.open(
                    loop_id,
                    directory_flags,
                    dir_fd=root_descriptor,
                )
            except FileNotFoundError:
                self._close_event_descriptors(root_descriptor)
                return None
            except OSError as exc:
                self._normalize_unsafe_event_open(
                    raw_loop_dir(self.state_root, loop_id),
                    exc,
                    kind="directory",
                )
            self._validate_event_loop_directory(root_descriptor, loop_descriptor, loop_id)
            if not self._secure_event_state_exists(loop_descriptor, loop_id):
                self._close_event_descriptors(loop_descriptor, root_descriptor)
                return None

            path = events_file(self.state_root, loop_id)
            existed = self._preflight_event_file(loop_descriptor, path)
            payload = (json.dumps(event) + "\n").encode()
            file_flags = (
                os.O_WRONLY | os.O_APPEND | no_follow | non_block | getattr(os, "O_CLOEXEC", 0)
            )
            created = False
            for _attempt in range(3):
                try:
                    descriptor = os.open(
                        path.name,
                        file_flags,
                        dir_fd=loop_descriptor,
                    )
                except FileNotFoundError:
                    try:
                        descriptor = os.open(
                            path.name,
                            file_flags | os.O_CREAT | os.O_EXCL,
                            0o600,
                            dir_fd=loop_descriptor,
                        )
                        created = True
                    except FileExistsError:
                        continue
                    except OSError as exc:
                        self._normalize_unsafe_event_open(path, exc, kind="file")
                except OSError as exc:
                    self._normalize_unsafe_event_open(path, exc, kind="file")
                break
            else:
                raise StateEventIntegrityError(
                    f"Unsafe event journal identity changed during creation: {path}"
                )
            opened = _OpenedEventJournal(
                path=path,
                loop_id=loop_id,
                root_descriptor=root_descriptor,
                loop_descriptor=loop_descriptor,
                descriptor=descriptor,
            )
            self._validate_event_file_identity(
                opened,
                allowed_modes=None if created else {0o600, 0o644},
            )
            if existed and created:
                raise StateEventIntegrityError(
                    f"Unsafe event journal identity changed during creation: {path}"
                )
            os.fchmod(descriptor, 0o600)
            self._validate_open_event_journal(opened)
            return opened, payload
        except BaseException:
            for opened_descriptor in (descriptor, loop_descriptor, root_descriptor):
                if opened_descriptor >= 0:
                    try:
                        os.close(opened_descriptor)
                    except OSError:
                        pass
            raise

    @classmethod
    def _write_lock_pid(cls, descriptor: int) -> None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.ftruncate(descriptor, 0)
        cls._write_all(descriptor, str(os.getpid()).encode(), "Unable to write state lock PID")
        os.fsync(descriptor)

    def _write_unlocked(self, state: LoopState) -> None:
        state.updated_at = utc_now()
        path = state_file(self.state_root, state.loop_id)
        payload = json.dumps(state.to_dict(), indent=2)
        _atomic_write(path, payload)

    def create_if_absent(self, state: LoopState) -> None:
        validate_loop_id(state.loop_id)
        with self.acquire_mutation_lock(state.loop_id):
            if self.is_retired(state.loop_id):
                raise RuntimeError(
                    f"Loop id has been retired and cannot be reused: {state.loop_id}"
                )
            directory = raw_loop_dir(self.state_root, state.loop_id)
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise RuntimeError(f"Loop already exists: {state.loop_id}") from exc
            try:
                self._write_unlocked(state)
            except BaseException:
                shutil.rmtree(directory, ignore_errors=True)
                raise

    def load(self, loop_id: str) -> LoopState:
        validate_loop_id(loop_id)
        path = state_file(self.state_root, loop_id)
        if not path.exists():
            raise FileNotFoundError(f"Loop state not found: {loop_id}")
        return LoopState.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def list_states(self) -> list[LoopState]:
        states: list[LoopState] = []
        for child in sorted(self.state_root.iterdir()):
            if not child.is_dir():
                continue
            try:
                validate_loop_id(child.name)
            except ValueError:
                continue
            path = child / "state.json"
            if not path.exists():
                continue
            try:
                states.append(LoopState.from_dict(json.loads(path.read_text(encoding="utf-8"))))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
        return sorted(states, key=lambda item: item.updated_at, reverse=True)

    @contextmanager
    def acquire_mutation_lock(self, loop_id: str) -> Iterator[None]:
        path = mutation_lock_file(self.state_root, loop_id)
        opened = self._open_lock_file(path)
        acquired = False
        try:
            fcntl.flock(opened.descriptor, fcntl.LOCK_EX)
            acquired = True
            self._validate_open_lock(opened)
            yield
        finally:
            # The protected operation may already have committed. Preserve its
            # result or primary exception while still attempting both cleanup steps.
            if acquired:
                try:
                    fcntl.flock(opened.descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
            self._close_open_lock(opened)

    @contextmanager
    def mutate(self, loop_id: str) -> Iterator[LoopState]:
        with self.acquire_mutation_lock(loop_id):
            if self.is_retired(loop_id):
                raise RuntimeError(f"Loop has been retired: {loop_id}")
            state = self.load(loop_id)
            yield state
            if state.loop_id != loop_id:
                raise ValueError("Loop id cannot be changed during a state mutation")
            self._write_unlocked(state)

    def is_retired(self, loop_id: str) -> bool:
        opened = self._open_retirement_marker(loop_id)
        if opened is None:
            return False
        try:
            return True
        finally:
            self._close_retirement_descriptors(
                opened.descriptor,
                opened.directory_descriptor,
                opened.root_descriptor,
            )

    def retirement_record(self, loop_id: str) -> dict[str, str] | None:
        validate_loop_id(loop_id)
        opened = self._open_retirement_marker(loop_id)
        if opened is None:
            return None
        try:
            try:
                raw_payload = self._read_retirement_marker(opened.descriptor, opened.path)
                payload = json.loads(raw_payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise StateRetirementIntegrityError(
                    f"Invalid retirement marker: {opened.path}"
                ) from exc
            self._validate_open_retirement_marker(opened)
            if not isinstance(payload, dict):
                raise StateRetirementIntegrityError(f"Invalid retirement marker: {opened.path}")
            recorded_loop_id = payload.get("loop_id")
            tombstone = payload.get("tombstone")
            retired_at = payload.get("retired_at")
            if (
                not isinstance(recorded_loop_id, str)
                or recorded_loop_id != loop_id
                or not isinstance(tombstone, str)
                or not tombstone
                or Path(tombstone).name != tombstone
                or not isinstance(retired_at, str)
                or not retired_at
            ):
                raise StateRetirementIntegrityError(f"Invalid retirement marker: {opened.path}")
            return {"loop_id": recorded_loop_id, "tombstone": tombstone}
        finally:
            self._close_retirement_descriptors(
                opened.descriptor,
                opened.directory_descriptor,
                opened.root_descriptor,
            )

    def reserve_retirement(self, loop_id: str, tombstone: str) -> None:
        """Durably retire an id. The caller must hold its mutation lock."""
        validate_loop_id(loop_id)
        if not tombstone or Path(tombstone).name != tombstone:
            raise ValueError("Retirement tombstone must be a nonempty basename")
        marker_path = retired_file(self.state_root, loop_id)
        payload = json.dumps(
            {
                "loop_id": loop_id,
                "tombstone": tombstone,
                "retired_at": utc_now(),
            },
            indent=2,
        ).encode("utf-8")
        root_descriptor = -1
        directory_descriptor = -1
        temporary_descriptor = -1
        temporary_name: str | None = None
        published = False
        try:
            root_descriptor = self._open_retirement_root()
            opened_directory = self._open_retirement_directory(root_descriptor, create=True)
            if opened_directory is None:
                raise StateRetirementIntegrityError(
                    f"Unsafe retirement directory identity changed: {marker_path.parent}"
                )
            directory_descriptor, _ = opened_directory

            existing = self._open_retirement_marker_in_directory(
                root_descriptor,
                directory_descriptor,
                loop_id,
            )
            if existing is not None:
                try:
                    raise StateRetirementIntegrityError(
                        f"Retirement marker already exists: {marker_path}"
                    )
                finally:
                    self._close_open_retirement_marker(
                        existing,
                        close_root=False,
                    )

            temporary_name = f".{marker_path.name}.{secrets.token_hex(16)}.tmp"
            temporary_descriptor = os.open(
                temporary_name,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | self._retirement_file_flags(),
                0o600,
                dir_fd=directory_descriptor,
            )
            temporary_path = marker_path.with_name(temporary_name)
            self._validate_retirement_marker_entry(os.fstat(temporary_descriptor), temporary_path)
            self._write_all(
                temporary_descriptor,
                payload,
                "Unable to write retirement marker",
            )
            os.fsync(temporary_descriptor)
            self._validate_retirement_root(root_descriptor)
            self._validate_retirement_directory(root_descriptor, directory_descriptor)
            try:
                os.link(
                    temporary_name,
                    marker_path.name,
                    src_dir_fd=directory_descriptor,
                    dst_dir_fd=directory_descriptor,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                raise StateRetirementIntegrityError(
                    f"Retirement marker already exists: {marker_path}"
                ) from exc
            published = True
            linked = os.stat(
                marker_path.name,
                dir_fd=directory_descriptor,
                follow_symlinks=False,
            )
            temporary_state = os.fstat(temporary_descriptor)
            if (linked.st_dev, linked.st_ino) != (
                temporary_state.st_dev,
                temporary_state.st_ino,
            ):
                raise StateRetirementIntegrityError(
                    f"Unsafe retirement marker identity changed: {marker_path}"
                )
            self._validate_retirement_marker_entry(
                temporary_state,
                temporary_path,
                allowed_links={2},
            )
            self._validate_retirement_marker_entry(
                linked,
                marker_path,
                allowed_links={2},
            )
            if not self._unlink_owned_retirement_temporary(
                temporary_descriptor,
                directory_descriptor,
                temporary_name,
                temporary_path,
                allowed_links={2},
            ):
                raise StateRetirementIntegrityError(
                    f"Unsafe retirement marker identity changed: {marker_path}"
                )
            temporary_name = None
            self._validate_retirement_root(root_descriptor)
            self._validate_retirement_directory(root_descriptor, directory_descriptor)
            final_state = os.stat(
                marker_path.name,
                dir_fd=directory_descriptor,
                follow_symlinks=False,
            )
            descriptor_state = os.fstat(temporary_descriptor)
            if (final_state.st_dev, final_state.st_ino) != (
                descriptor_state.st_dev,
                descriptor_state.st_ino,
            ):
                raise StateRetirementIntegrityError(
                    f"Unsafe retirement marker identity changed: {marker_path}"
                )
            self._validate_retirement_marker_entry(descriptor_state, marker_path)
            self._validate_retirement_marker_entry(final_state, marker_path)
            os.fsync(directory_descriptor)
            os.fsync(root_descriptor)
        finally:
            if temporary_name is not None and directory_descriptor >= 0:
                try:
                    self._unlink_owned_retirement_temporary(
                        temporary_descriptor,
                        directory_descriptor,
                        temporary_name,
                        marker_path.with_name(temporary_name),
                        allowed_links={2} if published else {1},
                    )
                except FileNotFoundError:
                    pass
            self._close_retirement_descriptors(
                temporary_descriptor,
                directory_descriptor,
                root_descriptor,
            )

    def is_locked(self, loop_id: str) -> bool:
        path = lock_file(self.state_root, loop_id)
        opened = self._open_lock_file(path)
        acquired = False
        result: bool
        try:
            try:
                fcntl.flock(opened.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self._validate_open_lock(opened)
                result = True
            else:
                acquired = True
                self._validate_open_lock(opened)
                result = False
        except BaseException:
            if acquired:
                try:
                    fcntl.flock(opened.descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
            raise
        else:
            if acquired:
                fcntl.flock(opened.descriptor, fcntl.LOCK_UN)
            return result
        finally:
            self._close_open_lock(opened)

    def append_event(self, loop_id: str, event: dict) -> bool:
        validate_loop_id(loop_id)
        with self.acquire_mutation_lock(loop_id):
            prepared = self._open_event_journal(loop_id, event)
            if prepared is None:
                return False
            opened, payload = prepared
            try:
                self._validate_open_event_journal(opened)
                self._write_all(
                    opened.descriptor,
                    payload,
                    "Unable to write state event journal",
                )
                os.fsync(opened.descriptor)
                try:
                    os.fsync(opened.loop_descriptor)
                except OSError:
                    pass
                return True
            finally:
                self._close_open_event_journal(opened)

    @contextmanager
    def acquire_lock(self, loop_id: str) -> Iterator[None]:
        path = lock_file(self.state_root, loop_id)
        opened = self._open_lock_file(path)
        acquired = False
        try:
            try:
                fcntl.flock(opened.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                self._validate_open_lock(opened)
                raise RuntimeError(f"Loop is already active: {loop_id}") from exc
            acquired = True
            self._validate_open_lock(opened)
            self._write_lock_pid(opened.descriptor)
            yield
        finally:
            if acquired:
                try:
                    fcntl.flock(opened.descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
            self._close_open_lock(opened)
