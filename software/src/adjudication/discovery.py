"""
Discovery and readiness classification of source annotator CSV files.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Optional
import os
import stat

from software.src.adjudication.filesystem_paths import display_path, filesystem_path

from .config import (
    ANNOTATION_FILENAME_PREFIX,
    ANNOTATION_USERS,
    ANNOTATOR_ALIASES,
    COMPLETE_FILENAME_SUFFIX,
    REQUIRED_ANNOTATOR_COUNT,
    InputReadinessStatus,
)
from .exceptions import (
    AdjudicationError,
    AdjudicationPathError,
    DuplicateInputError,
    InvalidAnnotationError,
    MissingInputError,
)
from .models import SourceAnnotationFile
from .paths import validate_filename_component
from .utilities import (
    _perf_log,
    clean_string,
)

# =============================================================================
# Filesystem helpers
# =============================================================================

def _ordinary_absolute_path(path: str | Path) -> Path:
    """
    Return an ordinary absolute path without resolving filesystem links.

    Lexical normalization preserves mapped-drive letters on Windows.
    Extended-length prefixes are applied only during filesystem operations.
    """
    text = display_path(path)

    return Path(
        os.path.abspath(
            os.path.expanduser(text)
        )
    )


def _stat_if_present(path: Path) -> Optional[os.stat_result]:
    """
    Return file metadata, or None when the path genuinely does not exist.

    Permission, authentication, and other filesystem errors are propagated.
    They must not be silently classified as missing annotations.
    """
    try:
        return os.stat(filesystem_path(path))
    except FileNotFoundError:
        return None
    except OSError as exc:
        print(
            "[ADJ-DISCOVERY] Filesystem check failed:",
            f"display_path={str(path)!r}",
            f"filesystem_path={filesystem_path(path)!r}",
            f"errno={exc.errno!r}",
            f"winerror={getattr(exc, 'winerror', None)!r}",
            f"error={exc!r}",
        )
        raise


def _is_directory(path: Path) -> bool:
    """Check directory metadata using a filesystem-safe path."""
    metadata = _stat_if_present(path)

    return (
        metadata is not None
        and stat.S_ISDIR(metadata.st_mode)
    )


def _is_regular_file(path: Path) -> bool:
    """Check file metadata using a filesystem-safe path."""
    metadata = _stat_if_present(path)

    return (
        metadata is not None
        and stat.S_ISREG(metadata.st_mode)
    )


def _annotation_candidates(
    user_directory: str | Path,
    subject: Any,
    file_tag: Any,
    username: Any,
    *,
    complete: bool,
) -> list[Path]:
    """
    Find source filenames using extended-path-aware directory inspection.

    Exact filenames retain priority. The existing constrained fallback rules
    remain unchanged.
    """
    user_path = _ordinary_absolute_path(user_directory)

    if not _is_directory(user_path):
        return []

    partial_name, complete_name = build_source_annotation_filenames(
        subject=subject,
        file_tag=file_tag,
        username=username,
    )

    expected_name = complete_name if complete else partial_name
    expected_path = user_path / expected_name

    if _is_regular_file(expected_path):
        return [expected_path]

    subject_name = validate_filename_component(subject, "subject")
    waveform_tag = validate_filename_component(file_tag, "file_tag")
    annotator_name = validate_filename_component(
        username,
        "annotator username",
    )

    required_suffix = (
        f"_{annotator_name}{COMPLETE_FILENAME_SUFFIX}.csv"
        if complete
        else f"_{annotator_name}.csv"
    )

    candidates: list[Path] = []

    # Directory entries use filesystem-safe paths internally. Return ordinary
    # paths constructed from their names rather than entry.path.
    with os.scandir(filesystem_path(user_path)) as entries:
        for entry in entries:
            filename = entry.name

            if not filename.startswith(f"{ANNOTATION_FILENAME_PREFIX}_"):
                continue

            if not filename.endswith(".csv"):
                continue

            if not complete and filename.endswith(
                f"{COMPLETE_FILENAME_SUFFIX}.csv"
            ):
                continue

            if (
                waveform_tag not in filename
                or subject_name not in filename
                or not filename.endswith(required_suffix)
            ):
                continue

            if entry.is_file():
                candidates.append(user_path / filename)

    return sorted(candidates, key=lambda path: path.name)

# =============================================================================
# Source annotation discovery
# =============================================================================

def get_file_modified_at_iso(path: str | Path) -> str:
    """
    Return a source file's modification time as ISO-8601 UTC.

    Filesystem inspection uses extended Windows paths when required.
    """
    metadata = os.stat(
        filesystem_path(_ordinary_absolute_path(path))
    )

    return (
        datetime.fromtimestamp(
            metadata.st_mtime,
            tz=timezone.utc,
        )
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )

def build_source_annotation_filenames(
    subject: Any,
    file_tag: Any,
    username: Any,
) -> tuple[str, str]:
    """
    Build the expected partial and complete source annotation filenames.

    Parameters
    ----------
    subject : Any
        Subject identifier used in the annotation filename.

    file_tag : Any
        Waveform-record identifier.

    username : Any
        Configured source annotator username.

    Returns
    -------
    tuple[str, str]
        ``(partial_filename, complete_filename)``.

    Examples
    --------
    Partial file:

    ``annotations_001234567_waveform_tag_user.csv``

    Completed file:

    ``annotations_001234567_waveform_tag_user_COMPLETE.csv``
    """
    subject_name = validate_filename_component(
        subject,
        "subject",
    )
    waveform_file_tag = validate_filename_component(
        file_tag,
        "file_tag",
    )
    annotator_name = validate_filename_component(
        username,
        "annotator username",
    )

    filename_base = (
        f"{ANNOTATION_FILENAME_PREFIX}_"
        f"{subject_name}_"
        f"{waveform_file_tag}_"
        f"{annotator_name}"
    )

    partial_filename = f"{filename_base}.csv"

    complete_filename = (
        f"{filename_base}"
        f"{COMPLETE_FILENAME_SUFFIX}.csv"
    )

    return (
        partial_filename,
        complete_filename,
    )


def normalize_source_annotators(
    annotators: Optional[list[str]] = None,
) -> list[str]:
    """
    Validate and normalize the configured source annotator list.

    Parameters
    ----------
    annotators : list[str] or None
        Optional source-user override. When omitted, ``ANNOTATION_USERS`` is
        used.

    Returns
    -------
    list[str]
        Ordered source usernames. Their order determines the stable assignment
        to Annotator A and Annotator B.

    Raises
    ------
    MissingInputError
        If the number of configured annotators does not equal
        ``REQUIRED_ANNOTATOR_COUNT``.

    DuplicateInputError
        If the same annotator appears more than once.

    AdjudicationPathError
        If an annotator name is blank or unsafe for use as a folder component.
    """
    configured_users = (
        ANNOTATION_USERS
        if annotators is None
        else annotators
    )

    normalized_users = [
        validate_filename_component(
            username,
            "annotator username",
        )
        for username in configured_users
    ]

    if len(normalized_users) != REQUIRED_ANNOTATOR_COUNT:
        raise MissingInputError(
            "Adjudication currently requires exactly "
            f"{REQUIRED_ANNOTATOR_COUNT} configured annotators, "
            f"but {len(normalized_users)} were provided."
        )

    if len(set(normalized_users)) != len(normalized_users):
        raise DuplicateInputError(
            "Configured source annotators must be unique: "
            f"{normalized_users}"
        )

    if len(ANNOTATOR_ALIASES) < len(normalized_users):
        raise AdjudicationError(
            "Not enough reviewer-facing annotator aliases are configured."
        )

    return normalized_users


def find_complete_annotation_candidates(
    user_directory: str | Path,
    subject: Any,
    file_tag: Any,
    username: Any,
) -> list[Path]:
    """
    Find completed source annotations in one configured user folder.

    Exact contract filenames are preferred. Returned paths use ordinary
    notation for metadata and display.
    """
    return _annotation_candidates(
        user_directory=user_directory,
        subject=subject,
        file_tag=file_tag,
        username=username,
        complete=True,
    )


def find_partial_annotation_candidates(
    user_directory: str | Path,
    subject: Any,
    file_tag: Any,
    username: Any,
) -> list[Path]:
    """
    Find partial annotations for incomplete-input reporting.

    Partial files are not accepted as normal adjudication inputs.
    """
    return _annotation_candidates(
        user_directory=user_directory,
        subject=subject,
        file_tag=file_tag,
        username=username,
        complete=False,
    )

def make_source_annotation_file(
    username: str,
    alias: str,
    path: Path,
    *,
    complete: bool,
    readiness_status: InputReadinessStatus,
    readiness_message: str,
) -> SourceAnnotationFile:
    """
    Build source metadata while retaining an ordinary absolute path.

    Missing files receive zero size and an empty modification timestamp.
    Filesystem access failures are propagated rather than reported as missing.
    """
    ordinary_path = _ordinary_absolute_path(path)
    metadata = _stat_if_present(ordinary_path)

    if metadata is not None and stat.S_ISREG(metadata.st_mode):
        size_bytes = int(metadata.st_size)
        modified_at = (
            datetime.fromtimestamp(
                metadata.st_mtime,
                tz=timezone.utc,
            )
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )
    else:
        size_bytes = 0
        modified_at = ""

    return SourceAnnotationFile(
        username=username,
        alias=alias,
        path=ordinary_path,
        size_bytes=size_bytes,
        modified_at=modified_at,
        complete=complete,
        readiness_status=readiness_status,
        readiness_message=readiness_message,
    )

def discover_source_annotation_files(
    record_output_path: str | Path,
    subject: Any,
    file_tag: Any,
    *,
    annotators: Optional[list[str]] = None,
) -> list[SourceAnnotationFile]:
    """
    Discover adjudication source files with timing and error diagnostics.

    Parameters
    ----------
    record_output_path : str or pathlib.Path
        Waveform-record output directory containing the configured user
        folders.

    subject : Any
        Subject identifier expected in annotation filenames.

    file_tag : Any
        Waveform record identifier expected in annotation filenames.

    annotators : list[str] or None
        Optional ordered source-user override. The order determines assignment
        to Annotator A and Annotator B.

    Returns
    -------
    list[SourceAnnotationFile]
        One discovery result per configured annotator, including missing,
        incomplete, duplicate, and ready states.

    Raises
    ------
    AdjudicationPathError
        If the record output path or participant configuration is invalid.
    """
    start_time = perf_counter()

    result: list[SourceAnnotationFile] = []

    try:
        result = _discover_source_annotation_files_impl(
            record_output_path=record_output_path,
            subject=subject,
            file_tag=file_tag,
            annotators=annotators,
        )

        return result

    except Exception as exc:
        print(
            "[ADJUDICATION] "
            "discover_source_annotation_files failed:",
            type(exc).__name__,
            exc,
        )
        raise

    finally:
        status_summary = {
            status.value: sum(
                source.readiness_status == status
                for source in result
            )
            for status in InputReadinessStatus
        }

        _perf_log(
            "discover_source_annotation_files",
            perf_counter() - start_time,
            sources=len(result),
            statuses=status_summary,
            file_tag=clean_string(file_tag),
        )


def _discover_source_annotation_files_impl(
    record_output_path: str | Path,
    subject: Any,
    file_tag: Any,
    *,
    annotators: Optional[list[str]] = None,
) -> list[SourceAnnotationFile]:
    """
    Discover two configured source inputs using filesystem-safe operations.

    Missing or partial inputs produce readiness results. Access and other
    filesystem failures propagate to the timed wrapper and UI error handling.
    """
    if not clean_string(record_output_path):
        raise AdjudicationPathError(
            "record_output_path cannot be blank."
        )

    record_output = _ordinary_absolute_path(record_output_path)

    if not _is_directory(record_output):
        raise AdjudicationPathError(
            "Waveform record output directory does not exist: "
            f"{record_output}"
        )

    source_users = normalize_source_annotators(annotators)
    discovered_sources: list[SourceAnnotationFile] = []

    for index, username in enumerate(source_users):
        alias = ANNOTATOR_ALIASES[index]
        user_directory = record_output / username

        _, complete_name = build_source_annotation_filenames(
            subject=subject,
            file_tag=file_tag,
            username=username,
        )
        expected_complete_path = user_directory / complete_name

        if not _is_directory(user_directory):
            discovered_sources.append(
                make_source_annotation_file(
                    username=username,
                    alias=alias,
                    path=expected_complete_path,
                    complete=False,
                    readiness_status=InputReadinessStatus.MISSING,
                    readiness_message=(
                        "Configured annotator folder does not exist."
                    ),
                )
            )
            continue

        completed = find_complete_annotation_candidates(
            user_directory,
            subject,
            file_tag,
            username,
        )

        if completed:
            duplicate = len(completed) > 1

            discovered_sources.append(
                make_source_annotation_file(
                    username=username,
                    alias=alias,
                    path=completed[0],
                    complete=True,
                    readiness_status=(
                        InputReadinessStatus.DUPLICATE
                        if duplicate
                        else InputReadinessStatus.READY
                    ),
                    readiness_message=(
                        "Multiple completed annotation files were found: "
                        + ", ".join(path.name for path in completed)
                        if duplicate
                        else "Completed annotation input is ready."
                    ),
                )
            )
            continue

        partial = find_partial_annotation_candidates(
            user_directory,
            subject,
            file_tag,
            username,
        )

        discovered_sources.append(
            make_source_annotation_file(
                username=username,
                alias=alias,
                path=partial[0] if partial else expected_complete_path,
                complete=False,
                readiness_status=(
                    InputReadinessStatus.INCOMPLETE
                    if partial
                    else InputReadinessStatus.MISSING
                ),
                readiness_message=(
                    "A partial annotation exists, but no completed "
                    "annotation file was found."
                    if partial
                    else "No annotation file was found for this waveform."
                ),
            )
        )

    return discovered_sources

def require_ready_source_annotation_files(
    sources: list[SourceAnnotationFile],
) -> tuple[SourceAnnotationFile, SourceAnnotationFile]:
    """
    Require exactly two ready source annotation inputs.

    Parameters
    ----------
    sources : list[SourceAnnotationFile]
        Results returned by ``discover_source_annotation_files``.

    Returns
    -------
    tuple[SourceAnnotationFile, SourceAnnotationFile]
        Ready source files assigned to Annotator A and Annotator B.

    Raises
    ------
    MissingInputError
        If a source is missing or incomplete.

    DuplicateInputError
        If a source has duplicate completed files.

    InvalidAnnotationError
        If a source is marked invalid.

    AdjudicationError
        If the source list has an unexpected size or state.
    """
    start_time = perf_counter()

    try:
        return _require_ready_source_annotation_files_impl(
            sources=sources,
        )

    except Exception as exc:
        print(
            "[ADJUDICATION] "
            "require_ready_source_annotation_files failed:",
            type(exc).__name__,
            exc,
        )
        raise

    finally:
        _perf_log(
            "require_ready_source_annotation_files",
            perf_counter() - start_time,
            sources=len(sources),
        )


def _require_ready_source_annotation_files_impl(
    sources: list[SourceAnnotationFile],
) -> tuple[SourceAnnotationFile, SourceAnnotationFile]:
    """
    Require two ready source inputs using extended-path-aware file checks.
    """
    if len(sources) != REQUIRED_ANNOTATOR_COUNT:
        raise AdjudicationError(
            f"Expected {REQUIRED_ANNOTATOR_COUNT} source results; "
            f"received {len(sources)}."
        )

    for source in sources:
        status = source.readiness_status

        if status in {
            InputReadinessStatus.MISSING,
            InputReadinessStatus.INCOMPLETE,
        }:
            raise MissingInputError(
                f"{source.alias} ({source.username}) is {status.value}: "
                f"{source.readiness_message} "
                f"Expected path: {source.path}"
            )

        if status == InputReadinessStatus.DUPLICATE:
            raise DuplicateInputError(
                f"{source.alias} has duplicate inputs: "
                f"{source.readiness_message}"
            )

        if status == InputReadinessStatus.INVALID:
            raise InvalidAnnotationError(
                f"{source.alias} is invalid: {source.readiness_message}"
            )

        if status != InputReadinessStatus.READY:
            raise AdjudicationError(
                f"{source.alias} has unsupported status: {status.value}"
            )

        if not _is_regular_file(source.path):
            raise MissingInputError(
                f"Ready source file no longer exists: {source.path}"
            )

        if not source.complete:
            raise MissingInputError(
                f"Ready source is not marked complete: {source.path}"
            )

    source_a, source_b = sources

    if source_a.alias != ANNOTATOR_ALIASES[0]:
        raise AdjudicationError(
            "The first source is not assigned to Annotator A."
        )

    if source_b.alias != ANNOTATOR_ALIASES[1]:
        raise AdjudicationError(
            "The second source is not assigned to Annotator B."
        )

    return source_a, source_b
