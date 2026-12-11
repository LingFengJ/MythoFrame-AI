"""Stable bindings between accepted native audio and planned script/sound rows."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any


NATIVE_AUDIO_BINDING_VERSION = 1
_MUTABLE_DELIVERY_FIELDS = frozenset({"status", "audio_asset"})


def native_audio_bindings(
    voice_rows: Sequence[Mapping[str, Any]],
    sound_rows: Sequence[Mapping[str, Any]],
    *,
    shot_number: int,
    line_ids: Sequence[int],
    cue_ids: Sequence[str],
) -> dict[str, Any]:
    """Hash the exact immutable content of every accepted line and cue.

    Delivery fields are deliberately excluded because acceptance itself changes
    ``status`` and ``audio_asset``. Any later script, speaker, timing, style, cue,
    or shot reassignment changes the corresponding hash and invalidates release.
    """

    return {
        "version": NATIVE_AUDIO_BINDING_VERSION,
        "shot_number": int(shot_number),
        "voice_lines": _bindings_for_ids(
            voice_rows,
            id_field="line_id",
            identifiers=[str(value) for value in line_ids],
            shot_number=shot_number,
        ),
        "sound_cues": _bindings_for_ids(
            sound_rows,
            id_field="cue_id",
            identifiers=[str(value).strip() for value in cue_ids],
            shot_number=shot_number,
        ),
    }


def shot_audio_plan_bindings(
    voice_rows: Sequence[Mapping[str, Any]],
    sound_rows: Sequence[Mapping[str, Any]],
    *,
    shot_number: int,
) -> dict[str, Any]:
    """Fingerprint every planned row, independent of its delivery method."""

    line_ids = [
        str(row.get("line_id") or "").strip()
        for row in voice_rows
        if _row_belongs_to_shot(row, shot_number)
        and str(row.get("line_id") or "").strip()
    ]
    cue_ids = [
        str(row.get("cue_id") or "").strip()
        for row in sound_rows
        if _row_belongs_to_shot(row, shot_number)
        and str(row.get("cue_id") or "").strip()
    ]
    return {
        "version": NATIVE_AUDIO_BINDING_VERSION,
        "shot_number": int(shot_number),
        "voice_lines": _bindings_for_ids(
            voice_rows,
            id_field="line_id",
            identifiers=line_ids,
            shot_number=shot_number,
        ),
        "sound_cues": _bindings_for_ids(
            sound_rows,
            id_field="cue_id",
            identifiers=cue_ids,
            shot_number=shot_number,
        ),
    }


def native_audio_bindings_match(
    review: Mapping[str, Any],
    voice_rows: Sequence[Mapping[str, Any]],
    sound_rows: Sequence[Mapping[str, Any]],
    *,
    shot_number: int,
) -> bool:
    recorded = review.get("bindings")
    recorded_plan = review.get("shot_plan_bindings")
    if not isinstance(recorded, Mapping) or not isinstance(recorded_plan, Mapping):
        return False
    raw_lines = review.get("linked_line_ids")
    raw_cues = review.get("linked_cue_ids")
    if not isinstance(raw_lines, list) or not isinstance(raw_cues, list):
        return False
    try:
        line_ids = [int(value) for value in raw_lines]
    except (TypeError, ValueError):
        return False
    cue_ids = [str(value).strip() for value in raw_cues]
    try:
        current_plan = shot_audio_plan_bindings(
            voice_rows,
            sound_rows,
            shot_number=shot_number,
        )
    except ValueError:
        return False
    if dict(recorded_plan) != current_plan:
        return False
    line_statuses = {
        int(str(row.get("line_id") or "").strip()): str(row.get("status") or "").strip().casefold()
        for row in voice_rows
        if _row_belongs_to_shot(row, shot_number)
        and str(row.get("line_id") or "").strip().isdigit()
    }
    cue_statuses = {
        str(row.get("cue_id") or "").strip(): str(row.get("status") or "").strip().casefold()
        for row in sound_rows
        if _row_belongs_to_shot(row, shot_number)
        and str(row.get("cue_id") or "").strip()
    }
    if any(line_statuses.get(value) != "native_audio_accepted" for value in line_ids):
        return False
    if any(cue_statuses.get(value) != "native_audio_accepted" for value in cue_ids):
        return False
    if any(
        status in {"", "pending", "native_audio_accepted"} and line_id not in set(line_ids)
        for line_id, status in line_statuses.items()
    ):
        return False
    if any(
        status in {"", "pending", "native_audio_accepted"} and cue_id not in set(cue_ids)
        for cue_id, status in cue_statuses.items()
    ):
        return False
    try:
        current = native_audio_bindings(
            voice_rows,
            sound_rows,
            shot_number=shot_number,
            line_ids=line_ids,
            cue_ids=cue_ids,
        )
    except ValueError:
        return False
    return dict(recorded) == current


def _bindings_for_ids(
    rows: Sequence[Mapping[str, Any]],
    *,
    id_field: str,
    identifiers: Sequence[str],
    shot_number: int,
) -> list[dict[str, str]]:
    by_id: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        identifier = str(row.get(id_field) or "").strip()
        try:
            row_shot = int(str(row.get("shot_number") or "").strip())
        except ValueError:
            continue
        if identifier and row_shot == shot_number:
            by_id[identifier] = row
    result: list[dict[str, str]] = []
    for identifier in sorted(identifiers, key=_identifier_sort_key):
        row = by_id.get(identifier)
        if row is None:
            raise ValueError(f"Missing {id_field} {identifier} for Shot {shot_number}.")
        fields = {
            str(key): str(value or "").strip()
            for key, value in row.items()
            if str(key) not in _MUTABLE_DELIVERY_FIELDS
        }
        canonical = json.dumps(
            {"kind": id_field, "fields": fields},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        result.append(
            {
                "id": identifier,
                "sha256": hashlib.sha256(canonical).hexdigest(),
            }
        )
    return result


def _identifier_sort_key(value: str) -> tuple[int, int | str]:
    try:
        return (0, int(value))
    except ValueError:
        return (1, value)


def _row_belongs_to_shot(row: Mapping[str, Any], shot_number: int) -> bool:
    try:
        return int(str(row.get("shot_number") or "").strip()) == shot_number
    except ValueError:
        return False
