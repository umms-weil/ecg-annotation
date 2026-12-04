"""
Tests for Windows extended-length paths and unchanged POSIX behavior.

All filesystem writes use pytest temporary directories.
"""

from __future__ import annotations

import os

from pathlib import Path

import pytest

from software.src.adjudication.filesystem_paths import (
    display_path,
    filesystem_path,
    windows_extended_path,
)


# =============================================================================
# Cross-platform lexical conversion tests
# =============================================================================

def test_absolute_drive_path() -> None:
    """Local drive paths receive the extended prefix."""
    assert windows_extended_path(
        r"C:\folder\annotations.csv"
    ) == r"\\?\C:\folder\annotations.csv"


def test_mapped_drive_is_not_expanded_to_unc() -> None:
    """Mapped-drive conversion preserves the selected drive letter."""
    assert windows_extended_path(
        r"U:\projects\annotations.csv"
    ) == r"\\?\U:\projects\annotations.csv"


def test_unc_path() -> None:
    """UNC paths use the extended UNC prefix."""
    assert windows_extended_path(
        r"\\server\share\folder\annotations.csv"
    ) == r"\\?\UNC\server\share\folder\annotations.csv"


def test_normalizes_before_prefixing() -> None:
    """Normalize mixed separators and dot components before conversion."""
    assert windows_extended_path(
        "U:/projects/review/../annotations.csv"
    ) == r"\\?\U:\projects\annotations.csv"


def test_relative_path_with_explicit_base() -> None:
    """Relative paths resolve lexically against an absolute Windows base."""
    assert windows_extended_path(
        r"output\annotations.csv",
        base_directory=r"U:\projects",
    ) == r"\\?\U:\projects\output\annotations.csv"


def test_root_relative_path_with_explicit_base() -> None:
    """A root-relative input retains the base drive."""
    assert windows_extended_path(
        r"\output\annotations.csv",
        base_directory=r"U:\projects",
    ) == r"\\?\U:\output\annotations.csv"


@pytest.mark.parametrize(
    "path",
    [
        r"\\?\C:\folder\annotations.csv",
        r"\\?\UNC\server\share\annotations.csv",
    ],
)
def test_already_prefixed_path_is_preserved(path: str) -> None:
    """Repeated conversion must not add another prefix."""
    assert windows_extended_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "C:\\folder\\bad\x00name.csv",
        r"C:relative.csv",
        r"\\server",
        r"\\.\PhysicalDrive0",
    ],
)
def test_invalid_windows_paths_are_rejected(path: str) -> None:
    """Reject inputs that cannot safely identify an ordinary file path."""
    with pytest.raises(ValueError):
        windows_extended_path(path)


def test_display_unc_path() -> None:
    """Stored/display paths do not retain the extended UNC prefix."""
    assert display_path(
        r"\\?\UNC\server\share\annotations.csv"
    ) == r"\\server\share\annotations.csv"


def test_display_drive_path() -> None:
    """Stored/display drive paths retain their normal representation."""
    assert display_path(
        r"\\?\U:\projects\annotations.csv"
    ) == r"U:\projects\annotations.csv"


@pytest.mark.skipif(os.name == "nt", reason="POSIX-specific behavior")
def test_posix_path_is_unchanged() -> None:
    """Do not alter macOS/Linux paths."""
    path = "/Volumes/example/projects/annotations.csv"

    assert filesystem_path(path) == path


# =============================================================================
# Windows filesystem integration
# =============================================================================

@pytest.mark.skipif(os.name != "nt", reason="Requires Windows filesystem APIs")
def test_windows_long_path_file_operations(tmp_path: Path) -> None:
    """
    Exercise creation, reading, listing, replacement, and deletion beyond 260
    characters using extended-length paths.

    This does not alter Windows settings or test Turbo authentication.
    """
    directory = tmp_path

    while len(str(directory / "annotations_COMPLETE.csv")) < 320:
        directory = directory / ("synthetic_segment_" + "x" * 24)

    os.makedirs(filesystem_path(directory), exist_ok=True)

    csv_path = directory / "annotations_COMPLETE.csv"
    temporary_path = directory / "replacement.tmp"

    assert len(str(csv_path)) > 260

    content = b"user,start,end\nsynthetic,1700000000.0,1700000010.0\n"

    with open(filesystem_path(csv_path), "wb") as handle:
        handle.write(content)

    assert os.stat(filesystem_path(csv_path)).st_size == len(content)

    with open(filesystem_path(csv_path), "rb") as handle:
        assert handle.read() == content

    with os.scandir(filesystem_path(directory)) as entries:
        assert csv_path.name in {
            entry.name
            for entry in entries
        }

    with open(filesystem_path(temporary_path), "wb") as handle:
        handle.write(content + b"\n")

    os.replace(
        filesystem_path(temporary_path),
        filesystem_path(csv_path),
    )

    with open(filesystem_path(csv_path), "rb") as handle:
        assert handle.read() == content + b"\n"

    os.unlink(filesystem_path(csv_path))