"""Structured project-local cards for locations, scenes, and props.

``worlds.json`` is a portable creative artifact.  Version 1 has four
top-level collections::

    {
      "version": 1,
      "locations": [...],
      "scenes": [...],
      "props": [...],
      "continuity_rules": [...],
      "updated_utc": "..."
    }

Cards own descriptive world-building data and the ordered IDs of reference
image candidates associated with that card.  The existing
``asset_manifest.json`` remains the sole owner of candidate disposition and
provenance.  This module therefore derives reference lifecycle state from the
two artifacts instead of copying selection/rejection state into worlds.json.

Every mutation takes the project lock, optionally enforces an optimistic
project revision, and uses an atomic sibling write.  No credentials, provider
execution state, or machine-specific absolute paths belong in this artifact.
"""

from __future__ import annotations

import copy
import csv
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from mythoframe.media import load_asset_manifest, set_asset_status
from mythoframe.storage import (
    assert_project_revision,
    atomic_write_text,
    project_lock,
)


WORLDS_FILE = "worlds.json"
WORLDS_VERSION = 1
WORLD_CARD_TYPES = ("location", "scene", "prop")
WORLD_COLLECTIONS = ("locations", "scenes", "props")
WORLD_REFERENCE_STATUSES = ("generated", "selected", "needs_review", "rejected")

_TYPE_TO_COLLECTION = {
    "location": "locations",
    "locations": "locations",
    "scene": "scenes",
    "scenes": "scenes",
    "prop": "props",
    "props": "props",
}
_COLLECTION_TO_TYPE = {
    "locations": "location",
    "scenes": "scene",
    "props": "prop",
}
_SAFE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_SAFE_CANDIDATE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")

_COMMON_TEXT_FIELDS = (
    "id",
    "name",
    "description",
    "continuity_notes",
    "reference_prompt",
    "negative_prompt",
    "updated_utc",
)
_TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "locations": _COMMON_TEXT_FIELDS
    + (
        "geography",
        "architecture",
        "time_of_day",
        "weather",
        "lighting",
        "atmosphere",
        "scale",
    ),
    "scenes": _COMMON_TEXT_FIELDS
    + (
        "location_id",
        "story_purpose",
        "time_of_day",
        "weather",
        "lighting",
    ),
    "props": _COMMON_TEXT_FIELDS
    + (
        "appearance",
        "scale",
        "condition",
        "handling_notes",
    ),
}
_STRING_LIST_FIELDS: dict[str, tuple[str, ...]] = {
    "locations": ("palette", "set_dressing", "reference_candidate_ids"),
    "scenes": (
        "cast_character_ids",
        "prop_ids",
        "reference_candidate_ids",
    ),
    "props": (
        "materials",
        "palette",
        "owner_character_ids",
        "reference_candidate_ids",
    ),
}
_INTEGER_LIST_FIELDS: dict[str, tuple[str, ...]] = {
    "locations": (),
    "scenes": ("shot_numbers",),
    "props": (),
}


def default_worlds() -> dict[str, Any]:
    """Return a fresh version-1 worlds model."""

    return {
        "version": WORLDS_VERSION,
        "locations": [],
        "scenes": [],
        "props": [],
        "continuity_rules": [],
        "updated_utc": "",
    }


def load_worlds(project_path: Path) -> dict[str, Any]:
    """Load and strictly normalize the optional worlds artifact."""

    path = project_path / WORLDS_FILE
    if not path.exists():
        return default_worlds()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    return _normalize_model(value, project_path=project_path)


def validate_worlds_model(
    value: object,
    *,
    project_path: Path | None = None,
) -> list[str]:
    """Return validation problems for a serialized worlds model."""

    try:
        _normalize_model(value, project_path=project_path)
    except (OSError, ValueError) as exc:
        return [str(exc)]
    return []


def save_worlds(
    project_path: Path,
    model: Mapping[str, Any],
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Atomically replace the complete worlds model after strict validation."""

    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        normalized = _normalize_model(model, project_path=project_path)
        normalized["updated_utc"] = _utc_stamp()
        return _persist(project_path, normalized)


def list_world_cards(project_path: Path, card_type: str) -> list[dict[str, Any]]:
    """Return detached cards of one type, sorted by stable ID."""

    collection = _collection(card_type)
    return copy.deepcopy(load_worlds(project_path)[collection])


def get_world_card(
    project_path: Path,
    card_type: str,
    card_id: str,
) -> dict[str, Any]:
    """Return one detached world card or raise when it does not exist."""

    collection = _collection(card_type)
    safe_id = _id(card_id, "card_id")
    model = load_worlds(project_path)
    card = _find_card(model, collection, safe_id)
    if card is None:
        raise ValueError(f"Unknown {_COLLECTION_TO_TYPE[collection]} card: {safe_id}")
    return copy.deepcopy(card)


def create_world_card(
    project_path: Path,
    card_type: str,
    card: Mapping[str, Any],
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Create a card; IDs are stable and duplicates are rejected."""

    collection = _collection(card_type)
    proposed = _normalize_card(collection, card)
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_worlds(project_path)
        if _find_card(model, collection, proposed["id"]) is not None:
            raise ValueError(
                f"{_COLLECTION_TO_TYPE[collection].title()} card already exists: "
                f"{proposed['id']}"
            )
        proposed["updated_utc"] = _utc_stamp()
        model[collection].append(proposed)
        model[collection].sort(key=lambda item: item["id"])
        model["updated_utc"] = proposed["updated_utc"]
        return _persist(project_path, model)


def update_world_card(
    project_path: Path,
    card_type: str,
    card_id: str,
    changes: Mapping[str, Any],
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Patch a card without allowing its stable ID to be renamed."""

    collection = _collection(card_type)
    safe_id = _id(card_id, "card_id")
    if not isinstance(changes, Mapping):
        raise ValueError("World card changes must be an object.")
    if "id" in changes and str(changes["id"]) != safe_id:
        raise ValueError("World card IDs are immutable; create a new card instead.")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_worlds(project_path)
        current = _find_card(model, collection, safe_id)
        if current is None:
            raise ValueError(f"Unknown {_COLLECTION_TO_TYPE[collection]} card: {safe_id}")
        proposed = _normalize_card(collection, {**current, **dict(changes), "id": safe_id})
        proposed["updated_utc"] = _utc_stamp()
        model[collection] = [
            proposed if item["id"] == safe_id else item for item in model[collection]
        ]
        model["updated_utc"] = proposed["updated_utc"]
        return _persist(project_path, model)


def upsert_world_card(
    project_path: Path,
    card_type: str,
    card: Mapping[str, Any],
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Create or fully replace a card in one revision-protected operation."""

    collection = _collection(card_type)
    proposed = _normalize_card(collection, card)
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_worlds(project_path)
        timestamp = _utc_stamp()
        proposed["updated_utc"] = timestamp
        existing = _find_card(model, collection, proposed["id"])
        if existing is None:
            model[collection].append(proposed)
        else:
            model[collection] = [
                proposed if item["id"] == proposed["id"] else item
                for item in model[collection]
            ]
        model[collection].sort(key=lambda item: item["id"])
        model["updated_utc"] = timestamp
        return _persist(project_path, model)


def delete_world_card(
    project_path: Path,
    card_type: str,
    card_id: str,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Delete an unreferenced card without deleting any media files."""

    collection = _collection(card_type)
    safe_id = _id(card_id, "card_id")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_worlds(project_path)
        card = _find_card(model, collection, safe_id)
        if card is None:
            raise ValueError(f"Unknown {_COLLECTION_TO_TYPE[collection]} card: {safe_id}")
        if card["reference_candidate_ids"]:
            raise ValueError(
                f"Unlink reference candidates before deleting {collection[:-1]} {safe_id}."
            )
        if collection == "locations":
            dependents = [
                item["id"] for item in model["scenes"] if item["location_id"] == safe_id
            ]
            if dependents:
                raise ValueError(
                    f"Location {safe_id} is used by scenes: {', '.join(dependents)}"
                )
        if collection == "props":
            dependents = [
                item["id"] for item in model["scenes"] if safe_id in item["prop_ids"]
            ]
            if dependents:
                raise ValueError(f"Prop {safe_id} is used by scenes: {', '.join(dependents)}")
        model[collection] = [item for item in model[collection] if item["id"] != safe_id]
        model["updated_utc"] = _utc_stamp()
        return _persist(project_path, model)


def world_reference_entity(card_type: str, card_id: str) -> str:
    """Return the manifest entity key reserved for one world's reference slot."""

    collection = _collection(card_type)
    safe_id = _id(card_id, "card_id")
    return f"world-{_COLLECTION_TO_TYPE[collection]}-{safe_id}"


def link_world_reference(
    project_path: Path,
    card_type: str,
    card_id: str,
    candidate_id: str,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Link an imported manifest reference candidate to a world card."""

    collection = _collection(card_type)
    safe_id = _id(card_id, "card_id")
    safe_candidate_id = _candidate_id(candidate_id)
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_worlds(project_path)
        card = _find_card(model, collection, safe_id)
        if card is None:
            raise ValueError(f"Unknown {_COLLECTION_TO_TYPE[collection]} card: {safe_id}")
        candidate = _require_reference_candidate(
            project_path,
            collection,
            safe_id,
            safe_candidate_id,
        )
        for other_collection in WORLD_COLLECTIONS:
            for other in model[other_collection]:
                if (
                    candidate["candidate_id"] in other["reference_candidate_ids"]
                    and not (other_collection == collection and other["id"] == safe_id)
                ):
                    raise ValueError(
                        f"Reference candidate {safe_candidate_id} is already linked to "
                        f"{other_collection[:-1]} {other['id']}."
                    )
        if safe_candidate_id not in card["reference_candidate_ids"]:
            card["reference_candidate_ids"].append(safe_candidate_id)
        timestamp = _utc_stamp()
        card["updated_utc"] = timestamp
        model["updated_utc"] = timestamp
        return _persist(project_path, model)


def unlink_world_reference(
    project_path: Path,
    card_type: str,
    card_id: str,
    candidate_id: str,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Unlink a non-selected reference without deleting its manifest/file history."""

    collection = _collection(card_type)
    safe_id = _id(card_id, "card_id")
    safe_candidate_id = _candidate_id(candidate_id)
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_worlds(project_path)
        card = _find_card(model, collection, safe_id)
        if card is None:
            raise ValueError(f"Unknown {_COLLECTION_TO_TYPE[collection]} card: {safe_id}")
        if safe_candidate_id not in card["reference_candidate_ids"]:
            raise ValueError(f"Reference candidate is not linked to this card: {safe_candidate_id}")
        candidate = _require_reference_candidate(
            project_path,
            collection,
            safe_id,
            safe_candidate_id,
        )
        if candidate.get("status") == "selected":
            raise ValueError("Change the selected reference status before unlinking it.")
        card["reference_candidate_ids"] = [
            value for value in card["reference_candidate_ids"] if value != safe_candidate_id
        ]
        timestamp = _utc_stamp()
        card["updated_utc"] = timestamp
        model["updated_utc"] = timestamp
        return _persist(project_path, model)


def set_world_reference_status(
    project_path: Path,
    card_type: str,
    card_id: str,
    candidate_id: str,
    *,
    status: str,
    notes: str = "",
    sibling_status: str | None = None,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Set manifest-owned reference status after checking card ownership."""

    collection = _collection(card_type)
    safe_id = _id(card_id, "card_id")
    safe_candidate_id = _candidate_id(candidate_id)
    if status not in WORLD_REFERENCE_STATUSES:
        raise ValueError(
            "World reference status must be one of: "
            + ", ".join(WORLD_REFERENCE_STATUSES)
        )
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_worlds(project_path)
        card = _find_card(model, collection, safe_id)
        if card is None:
            raise ValueError(f"Unknown {_COLLECTION_TO_TYPE[collection]} card: {safe_id}")
        if safe_candidate_id not in card["reference_candidate_ids"]:
            raise ValueError(f"Reference candidate is not linked to this card: {safe_candidate_id}")
        _require_reference_candidate(
            project_path,
            collection,
            safe_id,
            safe_candidate_id,
        )
        set_asset_status(
            project_path,
            safe_candidate_id,
            status=status,
            notes=notes,
            sibling_status=sibling_status,
        )
        return world_reference_lifecycle(project_path, collection, safe_id)


def world_reference_lifecycle(
    project_path: Path,
    card_type: str,
    card_id: str,
) -> dict[str, Any]:
    """Derive review/readiness facts from worlds.json plus the asset manifest."""

    collection = _collection(card_type)
    safe_id = _id(card_id, "card_id")
    model = load_worlds(project_path)
    card = _find_card(model, collection, safe_id)
    if card is None:
        raise ValueError(f"Unknown {_COLLECTION_TO_TYPE[collection]} card: {safe_id}")
    linked = set(card["reference_candidate_ids"])
    entity = world_reference_entity(collection, safe_id)
    candidates: list[dict[str, Any]] = []
    for candidate in load_asset_manifest(project_path).get("candidates", []):
        if candidate.get("asset_type") != "reference" or candidate.get("entity") != entity:
            continue
        file_exists, path_safe = _candidate_file_facts(
            project_path,
            str(candidate.get("path") or ""),
        )
        candidates.append(
            {
                "candidate_id": str(candidate.get("candidate_id") or ""),
                "status": str(candidate.get("status") or ""),
                "path": str(candidate.get("path") or ""),
                "version": int(candidate.get("version") or 1),
                "provider": str(candidate.get("provider") or ""),
                "model": str(
                    (candidate.get("provenance") or {}).get("model")
                    if isinstance(candidate.get("provenance"), dict)
                    else ""
                ),
                "linked": str(candidate.get("candidate_id") or "") in linked,
                "path_safe": path_safe,
                "file_exists": file_exists,
            }
        )
    candidates.sort(key=lambda item: (item["version"], item["candidate_id"]))
    blockers: list[dict[str, str]] = []
    selected = [item for item in candidates if item["status"] == "selected"]
    if not selected:
        blockers.append(
            {"code": "reference_not_selected", "message": "Select a reference image."}
        )
    if len(selected) > 1:
        blockers.append(
            {
                "code": "multiple_selected_references",
                "message": "Only one reference may be selected for this card.",
            }
        )
    for item in selected:
        if not item["linked"]:
            blockers.append(
                {
                    "code": "selected_reference_unlinked",
                    "message": f"Selected reference is not linked: {item['candidate_id']}",
                }
            )
        if not item["path_safe"]:
            blockers.append(
                {
                    "code": "selected_reference_path_unsafe",
                    "message": f"Selected reference path is unsafe: {item['path']}",
                }
            )
        elif not item["file_exists"]:
            blockers.append(
                {
                    "code": "selected_reference_file_missing",
                    "message": f"Selected reference file is missing: {item['path']}",
                }
            )
    linked_ids = {item["candidate_id"] for item in candidates if item["linked"]}
    for missing_id in sorted(linked - linked_ids):
        blockers.append(
            {
                "code": "linked_reference_missing",
                "message": f"Linked reference candidate is missing: {missing_id}",
            }
        )
    return {
        "card_type": _COLLECTION_TO_TYPE[collection],
        "card_id": safe_id,
        "entity": entity,
        "reference_candidate_ids": list(card["reference_candidate_ids"]),
        "selected_candidate_id": selected[0]["candidate_id"] if len(selected) == 1 else "",
        "candidates": candidates,
        "ready": not blockers,
        "blockers": blockers,
    }


def _persist(project_path: Path, model: Mapping[str, Any]) -> dict[str, Any]:
    normalized = _normalize_model(model, project_path=project_path)
    atomic_write_text(
        project_path / WORLDS_FILE,
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
    )
    return normalized


def _normalize_model(
    value: object,
    *,
    project_path: Path | None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("worlds.json must contain a JSON object.")
    allowed = {"version", *WORLD_COLLECTIONS, "continuity_rules", "updated_utc"}
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ValueError(f"Unknown worlds.json fields: {', '.join(unknown)}")
    if value.get("version") != WORLDS_VERSION:
        raise ValueError(f"worlds.json version must be {WORLDS_VERSION}.")

    model = default_worlds()
    for collection in WORLD_COLLECTIONS:
        raw_cards = value.get(collection)
        if not isinstance(raw_cards, list):
            raise ValueError(f"worlds.json `{collection}` must be a list.")
        if len(raw_cards) > 200:
            raise ValueError(f"worlds.json `{collection}` exceeds 200 cards.")
        cards = [_normalize_card(collection, card) for card in raw_cards]
        ids = [card["id"] for card in cards]
        if len(ids) != len(set(ids)):
            duplicate = next(value for value in ids if ids.count(value) > 1)
            raise ValueError(f"Duplicate {collection[:-1]} id: {duplicate}")
        model[collection] = sorted(cards, key=lambda card: card["id"])
    model["continuity_rules"] = _string_list(
        value.get("continuity_rules"),
        "continuity_rules",
        item_limit=2_000,
    )
    model["updated_utc"] = _text(value.get("updated_utc", ""), "updated_utc", 64)
    _validate_cross_references(model, project_path=project_path)
    return model


def _normalize_card(collection: str, value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"Each {collection[:-1]} card must be an object.")
    allowed = {
        *_TEXT_FIELDS[collection],
        *_STRING_LIST_FIELDS[collection],
        *_INTEGER_LIST_FIELDS[collection],
    }
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        label = str(value.get("id") or collection[:-1])
        raise ValueError(f"Unknown fields for {collection[:-1]} {label}: {', '.join(unknown)}")
    card: dict[str, Any] = {}
    for field in _TEXT_FIELDS[collection]:
        limit = 200 if field in {"id", "name", "location_id"} else 10_000
        if field == "updated_utc":
            limit = 64
        card[field] = _text(value.get(field, ""), f"{collection[:-1]}.{field}", limit)
    card["id"] = _id(card["id"], f"{collection[:-1]}.id")
    if not card["name"]:
        raise ValueError(f"{collection[:-1]} {card['id']} requires a name.")
    for field in _STRING_LIST_FIELDS[collection]:
        item_limit = 200 if field.endswith("_ids") or field == "reference_candidate_ids" else 2_000
        card[field] = _string_list(
            value.get(field, []),
            f"{collection[:-1]}.{field}",
            item_limit=item_limit,
        )
        if field.endswith("_ids"):
            for item in card[field]:
                if field == "reference_candidate_ids":
                    _candidate_id(item)
                else:
                    _id(item, f"{collection[:-1]}.{field}")
    for field in _INTEGER_LIST_FIELDS[collection]:
        card[field] = _positive_integer_list(
            value.get(field, []),
            f"{collection[:-1]}.{field}",
        )
    return card


def _validate_cross_references(
    model: dict[str, Any],
    *,
    project_path: Path | None,
) -> None:
    location_ids = {card["id"] for card in model["locations"]}
    prop_ids = {card["id"] for card in model["props"]}
    character_ids = _known_character_ids(project_path) if project_path is not None else None
    shot_numbers = _known_shot_numbers(project_path) if project_path is not None else None

    for scene in model["scenes"]:
        if scene["location_id"] and scene["location_id"] not in location_ids:
            raise ValueError(
                f"Scene {scene['id']} references unknown location: {scene['location_id']}"
            )
        unknown_props = sorted(set(scene["prop_ids"]) - prop_ids)
        if unknown_props:
            raise ValueError(
                f"Scene {scene['id']} references unknown props: {', '.join(unknown_props)}"
            )
        if character_ids is not None:
            unknown_characters = sorted(set(scene["cast_character_ids"]) - character_ids)
            if unknown_characters:
                raise ValueError(
                    f"Scene {scene['id']} references unknown characters: "
                    + ", ".join(unknown_characters)
                )
        if shot_numbers is not None:
            unknown_shots = sorted(set(scene["shot_numbers"]) - shot_numbers)
            if unknown_shots:
                raise ValueError(
                    f"Scene {scene['id']} references unknown shots: "
                    + ", ".join(str(value) for value in unknown_shots)
                )

    if character_ids is not None:
        for prop in model["props"]:
            unknown_characters = sorted(set(prop["owner_character_ids"]) - character_ids)
            if unknown_characters:
                raise ValueError(
                    f"Prop {prop['id']} references unknown characters: "
                    + ", ".join(unknown_characters)
                )

    linked: dict[str, str] = {}
    all_reference_ids: list[tuple[str, str, str]] = []
    for collection in WORLD_COLLECTIONS:
        for card in model[collection]:
            owner = f"{collection[:-1]} {card['id']}"
            for candidate_id in card["reference_candidate_ids"]:
                if candidate_id in linked:
                    raise ValueError(
                        f"Reference candidate {candidate_id} is linked to both "
                        f"{linked[candidate_id]} and {owner}."
                    )
                linked[candidate_id] = owner
                all_reference_ids.append((collection, card["id"], candidate_id))
    if project_path is not None and all_reference_ids:
        try:
            manifest = load_asset_manifest(project_path)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"Cannot validate world references: {exc}") from exc
        candidates = {
            str(candidate.get("candidate_id") or ""): candidate
            for candidate in manifest.get("candidates", [])
            if isinstance(candidate, dict)
        }
        for collection, card_id, candidate_id in all_reference_ids:
            candidate = candidates.get(candidate_id)
            if candidate is None:
                raise ValueError(
                    f"{collection[:-1].title()} {card_id} references unknown asset "
                    f"candidate: {candidate_id}"
                )
            _assert_candidate_ownership(collection, card_id, candidate)


def _require_reference_candidate(
    project_path: Path,
    collection: str,
    card_id: str,
    candidate_id: str,
) -> dict[str, Any]:
    candidate = next(
        (
            item
            for item in load_asset_manifest(project_path).get("candidates", [])
            if isinstance(item, dict) and item.get("candidate_id") == candidate_id
        ),
        None,
    )
    if candidate is None:
        raise ValueError(f"Unknown asset candidate: {candidate_id}")
    _assert_candidate_ownership(collection, card_id, candidate)
    return candidate


def _assert_candidate_ownership(
    collection: str,
    card_id: str,
    candidate: Mapping[str, Any],
) -> None:
    candidate_id = str(candidate.get("candidate_id") or "")
    if candidate.get("asset_type") != "reference":
        raise ValueError(f"World candidate must be a reference image: {candidate_id}")
    expected_entity = world_reference_entity(collection, card_id)
    if candidate.get("entity") != expected_entity:
        raise ValueError(
            f"Reference candidate {candidate_id} belongs to entity "
            f"{candidate.get('entity') or '<none>'}; expected {expected_entity}."
        )


def _known_character_ids(project_path: Path | None) -> set[str]:
    if project_path is None:
        return set()
    path = project_path / "characters.json"
    if not path.exists():
        return set()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Cannot validate world character links: {exc}") from exc
    characters = value.get("characters", []) if isinstance(value, dict) else []
    return {
        str(item.get("id") or "")
        for item in characters
        if isinstance(item, dict) and item.get("id")
    }


def _known_shot_numbers(project_path: Path | None) -> set[int]:
    if project_path is None:
        return set()
    path = project_path / "shot_table.csv"
    if not path.exists():
        return set()
    known: set[int] = set()
    with path.open("r", encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            raw = str(row.get("shot_number") or "").strip()
            if not raw:
                continue
            try:
                known.add(int(raw))
            except ValueError:
                continue
    return known


def _find_card(
    model: Mapping[str, Any],
    collection: str,
    card_id: str,
) -> dict[str, Any] | None:
    return next((card for card in model[collection] if card["id"] == card_id), None)


def _collection(card_type: str) -> str:
    value = str(card_type or "").strip().lower()
    collection = _TYPE_TO_COLLECTION.get(value)
    if collection is None:
        raise ValueError("World card type must be location, scene, or prop.")
    return collection


def _id(value: object, field: str) -> str:
    text = _text(value, field, 64)
    if not _SAFE_ID.fullmatch(text):
        raise ValueError(
            f"{field} must use lowercase letters, numbers, hyphens, or underscores."
        )
    return text


def _candidate_id(value: object) -> str:
    text = _text(value, "candidate_id", 200)
    if not _SAFE_CANDIDATE_ID.fullmatch(text):
        raise ValueError("candidate_id contains unsupported characters.")
    return text


def _text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    text = value.strip()
    if len(text) > limit:
        raise ValueError(f"{field} exceeds {limit} characters.")
    return text


def _string_list(value: object, field: str, *, item_limit: int) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a string list.")
    if len(value) > 100:
        raise ValueError(f"{field} exceeds 100 entries.")
    result: list[str] = []
    for item in value:
        text = _text(item, field, item_limit)
        if not text:
            raise ValueError(f"{field} cannot contain blank entries.")
        if text in result:
            raise ValueError(f"{field} cannot contain duplicate entries: {text}")
        result.append(text)
    return result


def _positive_integer_list(value: object, field: str) -> list[int]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an integer list.")
    if len(value) > 999:
        raise ValueError(f"{field} exceeds 999 entries.")
    result: list[int] = []
    for item in value:
        if isinstance(item, bool):
            raise ValueError(f"{field} must contain positive integers.")
        try:
            number = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must contain positive integers.") from exc
        if number < 1 or str(number) != str(item):
            raise ValueError(f"{field} must contain positive integers.")
        if number in result:
            raise ValueError(f"{field} cannot contain duplicate entries: {number}")
        result.append(number)
    return sorted(result)


def _candidate_file_facts(project_path: Path, relative: str) -> tuple[bool, bool]:
    normalized = relative.replace("\\", "/").strip()
    pure = PurePosixPath(normalized)
    if not normalized or pure.is_absolute() or ".." in pure.parts:
        return False, False
    target = (project_path / Path(*pure.parts)).resolve()
    try:
        target.relative_to(project_path.resolve())
    except ValueError:
        return False, False
    return target.is_file(), True


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
