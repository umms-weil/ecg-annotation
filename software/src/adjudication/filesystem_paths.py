"""
Filesystem path conversion for Windows long-path support.

Keep ordinary paths in application state, UI messages, and saved metadata.
Convert paths with filesystem_path() immediately before filesystem operations.

Windows conversions:
    C:\\folder\\file.csv
        -> \\\\?\\C:\\folder\\file.csv

    \\\\server\\share\\folder\\file.csv
        -> \\\\?\\UNC\\server\\share\\folder\\file.csv

macOS and Linux paths are returned unchanged.

Extended-length paths do not bypass permissions, authentication, or individual
filesystem filename-length limits.
"""

from __future__ import annotations

import ntpath
import os

from typing import Union


PathInput = Union[str, os.PathLike[str]]

WINDOWS_EXTENDED_PREFIX: str = "\\\\?\\"
WINDOWS_EXTENDED_UNC_PREFIX: str = "\\\\?\\UNC\\"
WINDOWS_DEVICE_PREFIX: str = "\\\\.\\"


def _path_text(path: PathInput) -> str:
    """
    Convert a path-like input into validated text.

    Parameters
    ----------
    path : str or os.PathLike[str]
        Input filesystem path.

    Returns
    -------
    str
        Path text without trimming meaningful filename whitespace.

    Raises
    ------
    ValueError
        If the path is empty or contains a null character.

    TypeError
        If the input produces bytes instead of text.
    """
    text = os.fspath(path)

    if not isinstance(text, str):
        raise TypeError("Filesystem paths must be strings, not bytes.")

    if not text:
        raise ValueError("Filesystem path cannot be empty.")

    if "\x00" in text:
        raise ValueError("Filesystem path contains a null character.")

    return text


def windows_extended_path(
    path: PathInput,
    *,
    base_directory: str | None = None,
) -> str:
    """
    Convert a Windows path to an absolute extended-length filesystem path.

    Parameters
    ----------
    path : str or os.PathLike[str]
        Windows local, mapped-drive, UNC, or already-prefixed path.

    base_directory : str or None
        Absolute Windows directory used to resolve a relative input.
        Required for relative inputs when testing on a non-Windows system.

    Returns
    -------
    str
        Absolute path using the Windows extended-length prefix.

    Raises
    ------
    ValueError
        If the path is invalid, uses device syntax, or cannot be resolved
        unambiguously.

    Notes
    -----
    This function performs lexical normalization only. It does not inspect
    the filesystem or expand mapped drives into UNC paths.

    Already-prefixed paths are preserved unchanged.
    """
    text = _path_text(path)

    if text.startswith(WINDOWS_DEVICE_PREFIX):
        raise ValueError(
            "Windows device paths are not supported by this file utility."
        )

    if text.startswith(WINDOWS_EXTENDED_PREFIX):
        return text

    # Normalize separators and dot components before adding the extended prefix.
    text = text.replace("/", "\\")
    drive, tail = ntpath.splitdrive(text)

    if drive and not tail.startswith("\\"):
        # C:folder depends on a separate current directory for that drive.
        # Do not silently reinterpret it as C:\\folder.
        raise ValueError(
            "Drive-relative paths are unsupported. "
            "Use an absolute path such as C:\\folder."
        )

    if not drive:
        if base_directory is None:
            if os.name != "nt":
                raise ValueError(
                    "Relative Windows paths require an absolute "
                    "base_directory when used outside Windows."
                )

            base_directory = os.getcwd()

        base = _path_text(base_directory).replace("/", "\\")
        base_drive, base_tail = ntpath.splitdrive(base)

        if not base_drive or not base_tail.startswith("\\"):
            raise ValueError(
                "base_directory must be an absolute Windows directory."
            )

        if text.startswith("\\"):
            # Root-relative path uses the base directory's drive/share.
            text = base_drive + text
        else:
            text = ntpath.join(base, text)

    normalized = ntpath.normpath(text)
    drive, tail = ntpath.splitdrive(normalized)

    if normalized.startswith("\\\\"):
        # Require a UNC server and share, not merely a server name.
        parts = drive[2:].split("\\")

        if len(parts) != 2 or not all(parts):
            raise ValueError(
                "A UNC path must include both a server and a share."
            )

        return WINDOWS_EXTENDED_UNC_PREFIX + normalized[2:]

    if (
        len(drive) != 2
        or drive[1] != ":"
        or not tail.startswith("\\")
    ):
        raise ValueError("Expected an absolute Windows drive or UNC path.")

    return WINDOWS_EXTENDED_PREFIX + normalized


def filesystem_path(path: PathInput) -> str:
    """
    Return the path to pass directly to a filesystem operation.

    Windows paths receive extended-length handling. macOS/Linux paths are
    returned unchanged.

    Examples
    --------
    Use with:
        open(filesystem_path(path), "rb")
        os.stat(filesystem_path(path))
        os.scandir(filesystem_path(directory))

    Do not replace the ordinary path stored in application records with this
    operation-specific representation.
    """
    text = _path_text(path)

    if os.name == "nt":
        return windows_extended_path(text)

    return text


def display_path(path: PathInput) -> str:
    """
    Remove a Windows extended prefix for display or stored metadata.

    This is a lexical conversion and does not access the filesystem.
    Non-prefixed paths are returned unchanged.
    """
    text = _path_text(path)

    if text.upper().startswith(WINDOWS_EXTENDED_UNC_PREFIX.upper()):
        return "\\\\" + text[len(WINDOWS_EXTENDED_UNC_PREFIX):]

    if text.startswith(WINDOWS_EXTENDED_PREFIX):
        return text[len(WINDOWS_EXTENDED_PREFIX):]

    return text