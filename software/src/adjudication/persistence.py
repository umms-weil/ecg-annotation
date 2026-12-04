"""
Persistence for draft and completed waveform adjudications.

The CSV stores final intervals.
The JSON stores comparison and resolution state.

Ordinary paths remain in metadata. Filesystem operations use extended-length
Windows paths through filesystem_path().

Source annotator files are never modified.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import tempfile
import uuid

from copy import deepcopy
from pathlib import Path
from time import perf_counter
from typing import Any, Mapping, Optional

import numpy as np
import pandas as pd

from software.src.adjudication.filesystem_paths import display_path, filesystem_path

from .config import (
    ADJUDICATION_OUTPUT_COLUMNS,
    ADJUDICATION_SCHEMA_VERSION,
    ADJUDICATION_STATE_RECORD_TYPE,
    MINIMUM_VALID_INTERVAL_SEC,
    VALID_TERMINAL_EVENT_STATUSES,
    ComparisonStatus,
    InputReadinessStatus,
)
from .discovery import (
    discover_source_annotation_files,
    require_ready_source_annotation_files,
)
from .exceptions import (
    AdjudicationError,
    InvalidAnnotationError,
    SourceFilesChangedError,
    UnsupportedSchemaError,
)
from .models import (
    AdjudicationComparisonResult,
    AdjudicationInterval,
    AnnotationInterval,
    BoundaryMatch,
    ComparisonRegion,
    SourceAnnotationFile,
    ValidationIssue,
)
from .paths import (
    ensure_adjudication_output_directory,
    get_adjudication_paths,
)
from .utilities import (
    _perf_log,
    coerce_bool,
    json_safe_value,
    utc_now_iso,
)


# =============================================================================
# Filesystem helpers
# =============================================================================

def _file_exists(path: Path) -> bool:
    """
    Check for a regular file using a filesystem-safe path.

    Only a missing path returns False. Permission and other filesystem errors
    propagate to the existing error handlers.
    """
    try:
        metadata = os.stat(filesystem_path(path))
    except FileNotFoundError:
        return False

    return stat.S_ISREG(metadata.st_mode)


def _read_bytes(path: Path) -> bytes:
    """Read bytes through a filesystem-safe path without changing the file."""
    with open(filesystem_path(path), "rb") as handle:
        return handle.read()


def _read_json(path: Path) -> dict[str, Any]:
    """Read a JSON object using the shared long-path-aware reader."""
    value = json.loads(_read_bytes(path).decode("utf-8"))

    if not isinstance(value, dict):
        raise AdjudicationError(
            f"Expected a JSON object in state file: {path}"
        )

    return value


def _copy_file(source: Path, destination: Path) -> None:
    """Copy an adjudication history file through filesystem-safe paths."""
    shutil.copy2(
        filesystem_path(source),
        filesystem_path(destination),
    )


def _unlink_if_present(path: Path) -> None:
    """Delete an adjudication output file, ignoring only a missing file."""
    try:
        os.unlink(filesystem_path(path))
    except FileNotFoundError:
        pass


def _sha256(content: bytes) -> str:
    """Return the SHA-256 fingerprint of file contents."""
    return hashlib.sha256(content).hexdigest()


# =============================================================================
# Atomic file writing
# =============================================================================

def _atomic_write_bytes(path: Path, content: bytes) -> None:
    """
    Write through a temporary file in the destination directory.

    Temporary-file creation, replacement, and cleanup all use Windows
    extended-length paths when applicable.

    Atomicity applies to one file, not the CSV/JSON pair.
    """
    descriptor, temporary_name = tempfile.mkstemp(
        # A short prefix avoids duplicating a long output filename.
        prefix=".adj_",
        suffix=".tmp",
        dir=filesystem_path(path.parent),
    )

    temporary_path = Path(temporary_name)

    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(
            filesystem_path(temporary_path),
            filesystem_path(path),
        )
    finally:
        _unlink_if_present(temporary_path)


# =============================================================================
# Draft timeline validation
# =============================================================================

def _validate_draft_intervals(
    intervals: list[AdjudicationInterval],
) -> None:
    """
    Validate draft structure while allowing unresolved/unlabeled regions.

    Existing short comparison fragments may be saved in drafts. Editing
    controls and finalization enforce their respective minimum-length rules.
    """
    if not intervals:
        raise InvalidAnnotationError("The final timeline is empty.")

    previous_end: Optional[float] = None

    for index, interval in enumerate(intervals):
        if (
            not np.isfinite(interval.start)
            or not np.isfinite(interval.end)
            or interval.end <= interval.start
        ):
            raise InvalidAnnotationError(
                f"Final interval {index + 1} has invalid boundaries."
            )

        if (
            previous_end is not None
            and abs(interval.start - previous_end) > 1e-6
        ):
            raise InvalidAnnotationError(
                f"Final interval {index + 1} is not contiguous "
                "with the previous interval."
            )

        previous_end = float(interval.end)


# =============================================================================
# Source-change detection
# =============================================================================

def _capture_source_signature(
    source: SourceAnnotationFile,
) -> dict[str, Any]:
    """
    Capture source metadata and content hash using a filesystem-safe path.

    The stored path uses ordinary notation for cross-platform metadata.
    """
    operation_path = filesystem_path(source.path)

    before = os.stat(operation_path)
    content = _read_bytes(source.path)
    after = os.stat(operation_path)

    if (
        before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        raise SourceFilesChangedError(
            f"Source annotation changed during verification: {source.path}"
        )

    return {
        "path": display_path(source.path),
        "username": source.username,
        "alias": source.alias,
        "size_bytes": int(after.st_size),
        "modified_ns": int(after.st_mtime_ns),
        "sha256": _sha256(content),
    }


def _verify_source_signature(
    signature: Mapping[str, Any],
    current_path: Optional[Path] = None,
) -> None:
    """
    Verify the source at its currently discovered path.

    New signatures use size and content hash. Legacy signatures retain
    size/modification-time verification.
    """
    path = (
        Path(current_path)
        if current_path is not None
        else Path(str(signature["path"]))
    )

    if not _file_exists(path):
        raise SourceFilesChangedError(
            f"Source annotation is missing at the current location: {path}"
        )

    metadata = os.stat(filesystem_path(path))

    if metadata.st_size != int(signature["size_bytes"]):
        raise SourceFilesChangedError(
            f"Source annotation size changed: {path}"
        )

    saved_hash = signature.get("sha256")

    if saved_hash:
        content = _read_bytes(path)
        after = os.stat(filesystem_path(path))

        if (
            metadata.st_size != after.st_size
            or metadata.st_mtime_ns != after.st_mtime_ns
        ):
            raise SourceFilesChangedError(
                f"Source annotation changed during verification: {path}"
            )

        if _sha256(content) != saved_hash:
            raise SourceFilesChangedError(
                f"Source annotation contents changed: {path}"
            )

        return

    if metadata.st_mtime_ns != int(signature["modified_ns"]):
        raise SourceFilesChangedError(
            "Source modification metadata differ from this legacy saved "
            f"session: {path}\n"
            "The session has no source-content hash. This may represent "
            "a file change or a mount-protocol timestamp difference; "
            "verification has not been bypassed."
        )


def _resolve_saved_sources(
    record: Mapping[str, Any],
    state: Mapping[str, Any],
) -> tuple[SourceAnnotationFile, SourceAnnotationFile]:
    """
    Locate and verify saved source users under the current record output path.

    Preserve the saved A/B assignment rather than using historical mount paths.
    """
    saved_sources = [state["source_a"], state["source_b"]]
    signatures = state.get("source_signatures", [])

    if len(signatures) != 2:
        raise AdjudicationError(
            "Saved state must contain two source-file signatures."
        )

    saved_users = [
        str(source["username"])
        for source in saved_sources
    ]

    discovered = discover_source_annotation_files(
        record_output_path=record["output_path"],
        subject=record["subject"],
        file_tag=record["file_tag"],
        annotators=saved_users,
    )

    source_a, source_b = require_ready_source_annotation_files(discovered)

    for saved, signature, current in zip(
        saved_sources,
        signatures,
        (source_a, source_b),
    ):
        if str(saved["alias"]) != current.alias:
            raise AdjudicationError(
                "Saved annotator alias does not match current source ordering."
            )

        if (
            signature.get("username") is not None
            and str(signature["username"]) != current.username
        ):
            raise AdjudicationError(
                "Source signature username does not match the saved annotator."
            )

        _verify_source_signature(
            signature,
            current_path=current.path,
        )

        print(
            "[ADJ] Source verified using current location:",
            current.alias,
            current.path,
        )

    return source_a, source_b


# =============================================================================
# Draft saving
# =============================================================================

def save_adjudication_draft(
    record: Mapping[str, Any],
    comparison: AdjudicationComparisonResult,
    *,
    selected_interval_index: Optional[int] = None,
    selected_region_id: Optional[str] = None,
) -> Path:
    """
    Save the final draft timeline and matching workflow-state JSON.

    Return the ordinary CSV path only after both files are verified.
    """
    started = perf_counter()

    try:
        return _save_adjudication_draft_impl(
            record,
            comparison,
            selected_interval_index=selected_interval_index,
            selected_region_id=selected_region_id,
        )
    except Exception as exc:
        print("[ADJ] Draft save failed:", type(exc).__name__, exc)
        raise
    finally:
        _perf_log(
            "save_adjudication_draft",
            perf_counter() - started,
            intervals=len(comparison.prefilled_intervals),
        )


def _save_adjudication_draft_impl(
    record: Mapping[str, Any],
    comparison: AdjudicationComparisonResult,
    *,
    selected_interval_index: Optional[int],
    selected_region_id: Optional[str],
    allow_completed: bool = False,
) -> Path:
    """Serialize and write a draft without changing source files."""
    _validate_draft_intervals(comparison.prefilled_intervals)

    paths = get_adjudication_paths(
        record_output_path=record["output_path"],
        subject=comparison.subject,
        file_tag=comparison.file_tag,
        adjudicator=comparison.adjudicator,
        source_paths=[
            comparison.source_a.path,
            comparison.source_b.path,
        ],
    )

    if _file_exists(paths.complete_csv) and not allow_completed:
        raise AdjudicationError(
            "A completed adjudication exists. "
            "Load it and explicitly reopen it before saving a draft."
        )

    ensure_adjudication_output_directory(paths)

    rows = []

    for interval in comparison.prefilled_intervals:
        row = interval.to_dict()
        row["user"] = comparison.adjudicator
        row["adjudicator"] = comparison.adjudicator
        rows.append(row)

    columns = list(ADJUDICATION_OUTPUT_COLUMNS)

    if "adjudicator" not in columns:
        columns.append("adjudicator")

    csv_bytes = (
        pd.DataFrame(rows)
        .reindex(columns=columns)
        .to_csv(index=False)
        .encode("utf-8")
    )

    state = {
        "schema_version": ADJUDICATION_SCHEMA_VERSION,
        "record_type": ADJUDICATION_STATE_RECORD_TYPE,
        "status": "draft",
        "adjudicator": comparison.adjudicator,
        "subject": comparison.subject,
        "encounter": comparison.encounter,
        "namespace": comparison.namespace,
        "file_tag": comparison.file_tag,
        "boundary_tolerance_sec": comparison.boundary_tolerance_sec,
        "created_at": comparison.created_at,
        "updated_at": utc_now_iso(),
        "csv_sha256": _sha256(csv_bytes),
        "source_a": comparison.source_a.to_dict(),
        "source_b": comparison.source_b.to_dict(),
        "source_signatures": [
            _capture_source_signature(comparison.source_a),
            _capture_source_signature(comparison.source_b),
        ],
        "annotator_a_intervals": [
            item.to_dict()
            for item in comparison.annotator_a_intervals
        ],
        "annotator_b_intervals": [
            item.to_dict()
            for item in comparison.annotator_b_intervals
        ],
        "boundary_matches": [
            item.to_dict()
            for item in comparison.boundary_matches
        ],
        "comparison_regions": [
            item.to_dict()
            for item in comparison.comparison_regions
        ],
        "validation_issues": [
            item.to_dict()
            for item in comparison.validation_issues
        ],
        "selected_interval_index": selected_interval_index,
        "selected_region_id": selected_region_id,
    }

    state_bytes = json.dumps(
        json_safe_value(state),
        indent=2,
        allow_nan=False,
    ).encode("utf-8")

    _atomic_write_bytes(paths.draft_csv, csv_bytes)
    _atomic_write_bytes(paths.state_json, state_bytes)

    if _sha256(_read_bytes(paths.draft_csv)) != state["csv_sha256"]:
        raise AdjudicationError("Draft CSV verification failed.")

    if _read_json(paths.state_json).get("csv_sha256") != state["csv_sha256"]:
        raise AdjudicationError("Draft state verification failed.")

    return paths.draft_csv


# =============================================================================
# First draft save after reopening
# =============================================================================

def save_reopened_adjudication_draft(
    record: Mapping[str, Any],
    comparison: AdjudicationComparisonResult,
    *,
    selected_interval_index: Optional[int] = None,
    selected_region_id: Optional[str] = None,
) -> Path:
    """
    Preserve the previous completion before saving the first reopened draft.

    Archive verification and draft verification must succeed before the active
    completed CSV is removed.
    """
    started = perf_counter()

    try:
        return _save_reopened_adjudication_draft_impl(
            record,
            comparison,
            selected_interval_index=selected_interval_index,
            selected_region_id=selected_region_id,
        )
    except Exception as exc:
        print("[ADJ] Reopened draft save failed:", type(exc).__name__, exc)
        raise
    finally:
        _perf_log(
            "save_reopened_adjudication_draft",
            perf_counter() - started,
        )


def _save_reopened_adjudication_draft_impl(
    record: Mapping[str, Any],
    comparison: AdjudicationComparisonResult,
    *,
    selected_interval_index: Optional[int],
    selected_region_id: Optional[str],
) -> Path:
    """Archive completed files and write reopened state using safe paths."""
    paths = get_adjudication_paths(
        record_output_path=record["output_path"],
        subject=comparison.subject,
        file_tag=comparison.file_tag,
        adjudicator=comparison.adjudicator,
        source_paths=[
            comparison.source_a.path,
            comparison.source_b.path,
        ],
    )

    if not _file_exists(paths.complete_csv) or not _file_exists(paths.state_json):
        raise AdjudicationError(
            "The completed CSV and JSON must both exist before reopening."
        )

    original_state_bytes = _read_bytes(paths.state_json)
    completed_bytes = _read_bytes(paths.complete_csv)
    original_state = json.loads(original_state_bytes)

    if (
        original_state.get("status") != "complete"
        or original_state.get("csv_sha256") != _sha256(completed_bytes)
    ):
        raise AdjudicationError(
            "The completed CSV and JSON are inconsistent."
        )

    archive_directory = (
        paths.output_directory
        / "history"
        / uuid.uuid4().hex
    )

    os.makedirs(
        filesystem_path(archive_directory),
        exist_ok=False,
    )

    archived_csv = archive_directory / paths.complete_csv.name
    archived_json = archive_directory / paths.state_json.name

    _copy_file(paths.complete_csv, archived_csv)
    _copy_file(paths.state_json, archived_json)

    if (
        _read_bytes(archived_csv) != completed_bytes
        or _read_bytes(archived_json) != original_state_bytes
    ):
        raise AdjudicationError(
            "Completed adjudication archive verification failed."
        )

    working = deepcopy(comparison)

    for interval in working.prefilled_intervals:
        interval.waveform_complete = False
        interval.terminal_event_status = ""
        interval.terminal_event_comment = ""

    try:
        draft_path = _save_adjudication_draft_impl(
            record,
            working,
            selected_interval_index=selected_interval_index,
            selected_region_id=selected_region_id,
            allow_completed=True,
        )
    except Exception:
        # Preserve the original complete CSV/JSON pairing after a failed save.
        _atomic_write_bytes(paths.state_json, original_state_bytes)
        raise

    try:
        _unlink_if_present(paths.complete_csv)
    except OSError as exc:
        print(
            "[ADJ] Draft saved; previous COMPLETE cleanup failed:",
            exc,
        )

    return draft_path


# =============================================================================
# Restoration helpers
# =============================================================================

def _restore_source(data: Mapping[str, Any]) -> SourceAnnotationFile:
    """
    Restore historical source metadata without accessing its saved path.

    Normal resume uses _resolve_saved_sources() to locate current source files.
    """
    return SourceAnnotationFile(
        username=str(data["username"]),
        alias=str(data["alias"]),
        path=Path(str(data["path"])),
        size_bytes=int(data["size_bytes"]),
        modified_at=str(data["modified_at"]),
        complete=bool(data["complete"]),
        readiness_status=InputReadinessStatus(data["readiness_status"]),
        readiness_message=str(data.get("readiness_message", "")),
    )


def _restore_region(data: Mapping[str, Any]) -> ComparisonRegion:
    """Restore a saved comparison region and explicit resolution state."""
    annotation_a = data.get("annotation_a")
    annotation_b = data.get("annotation_b")

    return ComparisonRegion(
        region_id=str(data["region_id"]),
        start=float(data["start"]),
        end=float(data["end"]),
        status=ComparisonStatus(data["status"]),
        reasons=list(data.get("reasons", [])),
        annotation_a=(
            AnnotationInterval(**annotation_a)
            if annotation_a is not None
            else None
        ),
        annotation_b=(
            AnnotationInterval(**annotation_b)
            if annotation_b is not None
            else None
        ),
        resolved=bool(data.get("resolved", False)),
        resolved_at=data.get("resolved_at"),
    )


# =============================================================================
# Draft and completed loading
# =============================================================================

def load_existing_adjudication(
    record: Mapping[str, Any],
    adjudicator: str,
) -> tuple[AdjudicationComparisonResult, dict[str, Any]]:
    """
    Restore the active CSV and state JSON using current source locations.

    The JSON status identifies the authoritative draft or completed CSV.
    Source checks and saved adjudication integrity checks remain enforced.
    """
    started = perf_counter()

    try:
        return _load_existing_adjudication_impl(record, adjudicator)
    except Exception as exc:
        print("[ADJ] Resume failed:", type(exc).__name__, exc)
        raise
    finally:
        _perf_log(
            "load_existing_adjudication",
            perf_counter() - started,
        )


def _load_existing_adjudication_impl(
    record: Mapping[str, Any],
    adjudicator: str,
) -> tuple[AdjudicationComparisonResult, dict[str, Any]]:
    """Restore saved review decisions through filesystem-safe reads."""
    paths = get_adjudication_paths(
        record_output_path=record["output_path"],
        subject=record["subject"],
        file_tag=record["file_tag"],
        adjudicator=adjudicator,
    )

    if not _file_exists(paths.state_json):
        raise AdjudicationError(
            "No companion adjudication state JSON was found."
        )

    state = _read_json(paths.state_json)

    if state.get("schema_version") != ADJUDICATION_SCHEMA_VERSION:
        raise UnsupportedSchemaError(
            f"Unsupported schema: {state.get('schema_version')}"
        )

    if state.get("record_type") != ADJUDICATION_STATE_RECORD_TYPE:
        raise AdjudicationError(
            "This is not an adjudication state file."
        )

    status = state.get("status")

    if status == "complete":
        csv_path = paths.complete_csv
    elif status == "draft":
        csv_path = paths.draft_csv
    else:
        raise AdjudicationError(
            f"Unsupported saved adjudication status: {status!r}"
        )

    if not _file_exists(csv_path):
        raise AdjudicationError(
            f"The state references a missing {status} CSV: {csv_path}"
        )

    expected = {
        "subject": str(record["subject"]),
        "encounter": str(record["encounter"]),
        "file_tag": str(record["file_tag"]),
        "adjudicator": adjudicator,
    }

    for name, value in expected.items():
        if str(state.get(name, "")) != value:
            raise AdjudicationError(
                f"Saved {name} does not match the selected record/reviewer."
            )

    csv_bytes = _read_bytes(csv_path)

    if _sha256(csv_bytes) != state.get("csv_sha256"):
        raise AdjudicationError(
            "The adjudication CSV and JSON do not match. "
            "Do not overwrite them; investigate the interrupted save "
            "or external modification."
        )

    source_a, source_b = _resolve_saved_sources(record, state)

    columns = set(ADJUDICATION_OUTPUT_COLUMNS) | {"adjudicator"}

    dataframe = pd.read_csv(
        io.BytesIO(csv_bytes),
        dtype={
            column: str
            for column in columns
            if column not in {"start", "end"}
        },
        keep_default_na=False,
        float_precision="round_trip",
    )

    missing = columns.difference(dataframe.columns)

    if missing:
        raise InvalidAnnotationError(
            f"Saved CSV is missing columns: {sorted(missing)}"
        )

    final_intervals: list[AdjudicationInterval] = []

    for row in dataframe.to_dict(orient="records"):
        row["start"] = float(row["start"])
        row["end"] = float(row["end"])
        row["waveform_complete"] = coerce_bool(row["waveform_complete"])

        if row["user"] != adjudicator or row["adjudicator"] != adjudicator:
            raise InvalidAnnotationError(
                "Saved adjudication contains another reviewer."
            )

        fields = {
            name: row[name]
            for name in AdjudicationInterval.__dataclass_fields__
        }
        final_intervals.append(AdjudicationInterval(**fields))

    _validate_draft_intervals(final_intervals)

    is_complete = status == "complete"

    if is_complete and not final_intervals[-1].waveform_complete:
        raise InvalidAnnotationError(
            "Completed adjudication lacks its final completion flag."
        )

    if not is_complete and any(
        interval.waveform_complete
        for interval in final_intervals
    ):
        raise InvalidAnnotationError(
            "Draft adjudication contains completion flags."
        )

    comparison = AdjudicationComparisonResult(
        adjudicator=adjudicator,
        subject=str(state["subject"]),
        encounter=str(state["encounter"]),
        namespace=str(state.get("namespace", "")),
        file_tag=str(state["file_tag"]),
        source_a=source_a,
        source_b=source_b,
        annotator_a_intervals=[
            AnnotationInterval(**item)
            for item in state["annotator_a_intervals"]
        ],
        annotator_b_intervals=[
            AnnotationInterval(**item)
            for item in state["annotator_b_intervals"]
        ],
        boundary_matches=[
            BoundaryMatch(**item)
            for item in state["boundary_matches"]
        ],
        comparison_regions=[
            _restore_region(item)
            for item in state["comparison_regions"]
        ],
        prefilled_intervals=final_intervals,
        validation_issues=[
            ValidationIssue(**item)
            for item in state.get("validation_issues", [])
        ],
        boundary_tolerance_sec=float(state["boundary_tolerance_sec"]),
        created_at=str(state["created_at"]),
    )

    return comparison, {
        "selected_interval_index": state.get("selected_interval_index"),
        "selected_region_id": state.get("selected_region_id"),
        "complete": is_complete,
    }


# =============================================================================
# Finalization validation
# =============================================================================

def validate_adjudication_for_finalization(
    comparison: AdjudicationComparisonResult,
    waveform_start: float,
    waveform_end: float,
) -> list[str]:
    """Return validation errors without changing the final timeline."""
    started = perf_counter()

    try:
        return _validate_adjudication_for_finalization_impl(
            comparison,
            waveform_start,
            waveform_end,
        )
    finally:
        _perf_log(
            "validate_adjudication_for_finalization",
            perf_counter() - started,
        )


def _validate_adjudication_for_finalization_impl(
    comparison: AdjudicationComparisonResult,
    waveform_start: float,
    waveform_end: float,
) -> list[str]:
    """Check coverage, interval lengths, labels, and explicit resolution."""
    errors: list[str] = []
    intervals = comparison.prefilled_intervals
    epsilon = 1e-6

    if (
        not np.isfinite(waveform_start)
        or not np.isfinite(waveform_end)
        or waveform_end <= waveform_start
    ):
        return ["The loaded waveform bounds are invalid."]

    if not intervals:
        return ["The final timeline is empty."]

    if comparison.unresolved_regions:
        errors.append(
            f"{len(comparison.unresolved_regions)} review region(s) "
            "still require Mark Resolved."
        )

    if abs(intervals[0].start - waveform_start) > epsilon:
        errors.append(
            "The final timeline does not start at the loaded waveform start."
        )

    if abs(intervals[-1].end - waveform_end) > epsilon:
        errors.append(
            "The final timeline does not end at the loaded waveform end."
        )

    previous_end: Optional[float] = None

    for index, interval in enumerate(intervals, start=1):
        prefix = f"Interval {index}:"

        if (
            not np.isfinite(interval.start)
            or not np.isfinite(interval.end)
            or interval.end <= interval.start
        ):
            errors.append(f"{prefix} invalid boundaries.")
            continue

        if interval.duration + epsilon < MINIMUM_VALID_INTERVAL_SEC:
            errors.append(
                f"{prefix} duration is below "
                f"{MINIMUM_VALID_INTERVAL_SEC:g} second(s). "
                "Adjust or merge this interval."
            )

        if (
            interval.start < waveform_start - epsilon
            or interval.end > waveform_end + epsilon
        ):
            errors.append(f"{prefix} extends outside the loaded waveform.")

        if previous_end is not None:
            delta = interval.start - previous_end

            if delta > epsilon:
                errors.append(f"{prefix} a gap precedes this interval.")
            elif delta < -epsilon:
                errors.append(f"{prefix} overlaps the previous interval.")

        previous_end = interval.end

        if interval.cpr not in {"Yes", "No", "Unable to Determine"}:
            errors.append(f"{prefix} select a CPR answer.")

        elif interval.cpr == "No":
            if not interval.rhythm_label.strip():
                errors.append(f"{prefix} select a rhythm.")

            if (
                interval.rhythm_label in {"Other", "Unable to Determine"}
                and not interval.rhythm_expl.strip()
            ):
                errors.append(f"{prefix} an explanation is required.")

        elif interval.cpr == "Unable to Determine":
            if not interval.rhythm_expl.strip():
                errors.append(f"{prefix} a CPR explanation is required.")

        if interval.cpr != "No" and interval.rhythm_label.strip():
            errors.append(
                f"{prefix} rhythm must be blank for this CPR answer."
            )

    return errors


# =============================================================================
# Completed adjudication saving
# =============================================================================

def save_completed_adjudication(
    record: Mapping[str, Any],
    comparison: AdjudicationComparisonResult,
    *,
    waveform_start: float,
    waveform_end: float,
    terminal_event_status: str,
    terminal_event_comment: str,
) -> Path:
    """
    Save verified completed output using filesystem-safe operations.

    A recovery draft is written first. Source files remain unchanged.
    """
    started = perf_counter()

    try:
        return _save_completed_adjudication_impl(
            record,
            comparison,
            waveform_start=waveform_start,
            waveform_end=waveform_end,
            terminal_event_status=terminal_event_status,
            terminal_event_comment=terminal_event_comment,
        )
    except Exception as exc:
        print("[ADJ] Finalization save failed:", type(exc).__name__, exc)
        raise
    finally:
        _perf_log(
            "save_completed_adjudication",
            perf_counter() - started,
        )


def _save_completed_adjudication_impl(
    record: Mapping[str, Any],
    comparison: AdjudicationComparisonResult,
    *,
    waveform_start: float,
    waveform_end: float,
    terminal_event_status: str,
    terminal_event_comment: str,
) -> Path:
    """Write completed output and remove the draft after verification."""
    errors = validate_adjudication_for_finalization(
        comparison,
        waveform_start,
        waveform_end,
    )

    if errors:
        raise InvalidAnnotationError("\n".join(errors))

    if terminal_event_status not in VALID_TERMINAL_EVENT_STATUSES:
        raise InvalidAnnotationError("Select a valid terminal-event status.")

    working = deepcopy(comparison)

    for interval in working.prefilled_intervals:
        interval.waveform_complete = False
        interval.terminal_event_status = ""
        interval.terminal_event_comment = ""

    save_adjudication_draft(record, working)

    paths = get_adjudication_paths(
        record_output_path=record["output_path"],
        subject=working.subject,
        file_tag=working.file_tag,
        adjudicator=working.adjudicator,
        source_paths=[working.source_a.path, working.source_b.path],
    )

    finalized_at = utc_now_iso()

    for interval in working.prefilled_intervals:
        interval.adjudication_updated_at = finalized_at

    final_interval = working.prefilled_intervals[-1]
    final_interval.waveform_complete = True
    final_interval.terminal_event_status = terminal_event_status
    final_interval.terminal_event_comment = terminal_event_comment.strip()

    rows = []

    for interval in working.prefilled_intervals:
        row = interval.to_dict()
        row["user"] = working.adjudicator
        row["adjudicator"] = working.adjudicator
        rows.append(row)

    columns = list(ADJUDICATION_OUTPUT_COLUMNS)

    if "adjudicator" not in columns:
        columns.append("adjudicator")

    csv_bytes = (
        pd.DataFrame(rows)
        .reindex(columns=columns)
        .to_csv(index=False)
        .encode("utf-8")
    )

    state = _read_json(paths.state_json)
    state["status"] = "complete"
    state["updated_at"] = finalized_at
    state["finalized_at"] = finalized_at
    state["csv_sha256"] = _sha256(csv_bytes)

    state_bytes = json.dumps(
        json_safe_value(state),
        indent=2,
        allow_nan=False,
    ).encode("utf-8")

    _atomic_write_bytes(paths.complete_csv, csv_bytes)
    _atomic_write_bytes(paths.state_json, state_bytes)

    if _sha256(_read_bytes(paths.complete_csv)) != state["csv_sha256"]:
        raise AdjudicationError("Completed CSV verification failed.")

    verified = _read_json(paths.state_json)

    if (
        verified.get("status") != "complete"
        or verified.get("csv_sha256") != state["csv_sha256"]
    ):
        raise AdjudicationError("Completed state verification failed.")

    try:
        _unlink_if_present(paths.draft_csv)
    except OSError as exc:
        print("[ADJ] Completed output saved; draft cleanup failed:", exc)

    return paths.complete_csv