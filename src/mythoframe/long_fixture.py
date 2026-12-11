"""Deterministic, account-free 72-second planning fixture."""

from __future__ import annotations

import csv
import json
from io import StringIO
from pathlib import Path

from mythoframe.medium_fixture import (
    _NEGATIVE_PROMPT,
    _SHOT_BLUEPRINTS,
    _shot_row,
    init_medium_sequence_fixture,
)
from mythoframe.project import project_dir
from mythoframe.schemas import CSV_REQUIRED_HEADERS
from mythoframe.storage import atomic_write_text, project_lock
from mythoframe.timeline import write_draft_edit_plan


LONG_FIXTURE_TITLE = "Long Fixture: The Beacon Relay"
LONG_FIXTURE_RUNTIME = "72 seconds"
LONG_FIXTURE_RUNTIME_SECONDS = 72.0
LONG_FIXTURE_SHOTS = tuple(range(1, 19))

_EXTENDED_BLUEPRINTS = (
    {
        "shot_number": 11,
        "camera_movement": "slow rack focus",
        "framing": "medium through beacon glass",
        "visual_description": "The Keeper notices one answering light falter beyond the nearest rooftops.",
        "motion": "Rack focus once from the turning lens to the single distant light as it dims.",
        "music": "warm chord thins to one held note",
        "sound_effects": "even mechanism, softened wind",
    },
    {
        "shot_number": 12,
        "camera_movement": "measured pan right",
        "framing": "medium profile",
        "visual_description": "The Keeper turns the alignment ring toward the weak reply without moving the lens housing.",
        "motion": "Pan with one careful quarter turn of the alignment ring, then hold.",
        "music": "single low pulse",
        "sound_effects": "brass ratchet, tower wind",
    },
    {
        "shot_number": 13,
        "camera_movement": "locked",
        "framing": "close insert",
        "visual_description": "Three engraved notches align and the amber beam narrows into a brighter relay signal.",
        "motion": "Keep the frame stable while the three notches align and the beam tightens once.",
        "music": "two-note motif returns quietly",
        "sound_effects": "alignment click, glass resonance",
    },
    {
        "shot_number": 14,
        "camera_movement": "slow push",
        "framing": "tight medium",
        "visual_description": "The Keeper watches the distant signal strengthen and whispers, 'There you are.'",
        "motion": "Push in slightly as the Keeper exhales, speaks once, and keeps both hands still.",
        "dialogue": "There you are.",
        "music": "motif warms",
        "sound_effects": "quiet wind, even mechanism",
    },
    {
        "shot_number": 15,
        "camera_movement": "wide lateral drift",
        "framing": "wide city relay",
        "visual_description": "The restored light passes from tower to tower across the fogbound city.",
        "motion": "Drift laterally while five distant lights answer in a single left-to-right chain.",
        "music": "restrained strings widen",
        "sound_effects": "five distant bells",
    },
    {
        "shot_number": 16,
        "camera_movement": "gentle half orbit",
        "framing": "medium heroic",
        "visual_description": "The Keeper secures the housing and checks the same ember lens through one final rotation.",
        "motion": "Orbit halfway as the housing closes, one latch seats, and the lens completes a turn.",
        "music": "warm sustained chord",
        "sound_effects": "brass latch, smooth bearing",
    },
    {
        "shot_number": 17,
        "camera_movement": "slow pull through arch",
        "framing": "wide silhouette",
        "visual_description": "The Keeper steps back beneath the stair arch while the beacon continues without assistance.",
        "motion": "Pull back as the Keeper takes two steps and stops beneath the fixed stair arch.",
        "music": "two-note resolve",
        "sound_effects": "footsteps, softened wind",
    },
    {
        "shot_number": 18,
        "camera_movement": "ascending crane",
        "framing": "extreme wide closing",
        "visual_description": "Above the tower, an unbroken amber relay now spans the blue fog to the horizon.",
        "motion": "Ascend slowly; keep the tower fixed while the coherent beam and relay lights hold.",
        "music": "quiet hopeful release",
        "sound_effects": "steady wind, distant answer bells",
    },
)


def init_long_sequence_fixture(
    root: Path,
    slug: str = "long-beacon",
    *,
    force: bool = False,
) -> Path:
    """Create an 18-shot planning fixture without media, accounts, or network I/O."""

    existing = project_dir(root, slug)
    if not force:
        if _fixture_seeded(existing):
            return existing
        if existing.exists():
            raise FileExistsError(
                f"Project slug '{existing.name}' already exists and is not the "
                "72-second long fixture. Pass force=True to replace its canonical "
                "planning files explicitly."
            )
    path = init_medium_sequence_fixture(root, slug=slug, force=force)
    with project_lock(path):
        _write_long_files(path, slug)
        write_draft_edit_plan(path)
    return path


def _write_long_files(path: Path, slug: str) -> None:
    atomic_write_text(
        path / "source_brief.md",
        """# The Beacon Relay — Long Fixture Source Brief

## Source and rights

- Source type: original_long_fixture
- Rights status: original_project_test_material
- License: unrestricted local development and test use

## Target

- Aspect ratio: 16:9
- Runtime: 72 seconds
- Structure: eighteen four-second shots
- Constraint: one Keeper, one tower room, one ember lens, one relay event

This is an account-free workload rehearsal. It proves local orchestration,
review, rendering, recovery, and portability; it is not presented as the final
creative pilot and does not authorize any third-party upload or paid request.
""",
    )
    atomic_write_text(
        path / "adaptation.md",
        """# The Beacon Relay — 72 Second Adaptation

The Keeper repairs a failing city beacon and receives three distant answers.
When one reply falters, they realign the restored ember lens into a narrow
relay signal. The weak light strengthens, then passes across five towers to
the horizon. The Keeper secures the mechanism and finally steps away, leaving
the network of lights to continue without them.
""",
    )
    atomic_write_text(
        path / "script.md",
        """# The Beacon Relay

## INT. WINDWARD SIGNAL TOWER — NIGHT

The Beacon Keeper cleans and reseats the soot-dark ember lens, shields its
flame through a hard gust, and restores the amber beam.

**KEEPER**\x20\x20
Steady.

Three city signals answer. One falters. The Keeper realigns the same lens and
watches the weak reply strengthen.

**KEEPER**\x20\x20
There you are.

The signal passes from tower to tower. The Keeper closes the housing and
steps back. Above the city, an unbroken amber relay spans the fog.
""",
    )

    bible = json.loads((path / "project_bible.json").read_text(encoding="utf-8"))
    bible["project"].update(
        {
            "slug": slug,
            "title": LONG_FIXTURE_TITLE,
            "runtime": LONG_FIXTURE_RUNTIME,
            "source_type": "original_long_fixture",
            "status": "long_fixture_ready",
        }
    )
    bible["source"].update(
        {
            "title": "The Beacon Relay",
            "creator": "MythoFrame original long fixture",
            "rights_status": "original_project_test_material",
            "license": "Original material for unrestricted local development and tests",
            "notes": "Account-free workload fixture; no provider upload or paid generation.",
        }
    )
    atomic_write_text(
        path / "project_bible.json",
        json.dumps(bible, ensure_ascii=False, indent=2) + "\n",
    )

    characters = json.loads((path / "characters.json").read_text(encoding="utf-8"))
    characters["consistency_rules"] = [
        "Use one selected Keeper identity reference across all eighteen shots.",
        "Keep the charcoal coat, rust-red scarf, gloves, temple streak, and brass belt tool unchanged.",
        "Preserve the tower axis, window orientation, worktable, stair arch, and central beacon geometry.",
        "The ember lens progresses from sooty to clean once and is never duplicated.",
    ]
    atomic_write_text(
        path / "characters.json",
        json.dumps(characters, ensure_ascii=False, indent=2) + "\n",
    )

    shots = [_shot_row(item) for item in (*_SHOT_BLUEPRINTS, *_EXTENDED_BLUEPRINTS)]
    _write_csv(path / "shot_table.csv", "shot_table.csv", shots)
    _write_csv(
        path / "image_prompts.csv",
        "image_prompts.csv",
        [
            {
                "shot_number": shot["shot_number"],
                "candidate_id": f"long_shot_{int(shot['shot_number']):03d}_a",
                "prompt": shot["image_prompt"],
                "reference_assets": "",
                "negative_prompt": _NEGATIVE_PROMPT,
                "status": "pending",
                "selected_asset": "",
            }
            for shot in shots
        ],
    )
    _write_csv(
        path / "video_prompts.csv",
        "video_prompts.csv",
        [
            {
                "shot_number": shot["shot_number"],
                "source_image": f"assets/storyboards/shot_{int(shot['shot_number']):03d}_img_v001.png",
                "prompt": shot["video_prompt"],
                "duration": shot["duration"],
                "status": "pending",
                "selected_clip": "",
            }
            for shot in shots
        ],
    )
    _write_csv(
        path / "voice_lines.csv",
        "voice_lines.csv",
        [
            {
                "line_id": 1,
                "shot_number": 6,
                "speaker": "Keeper",
                "text": "Steady.",
                "voice_style": "quiet, close, controlled breath",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "line_id": 2,
                "shot_number": 14,
                "speaker": "Keeper",
                "text": "There you are.",
                "voice_style": "quiet recognition, warm but restrained",
                "status": "pending",
                "audio_asset": "",
            },
        ],
    )
    _write_csv(
        path / "sound_plan.csv",
        "sound_plan.csv",
        [
            {
                "cue_id": "tower_wind_bed",
                "shot_number": 1,
                "cue_type": "ambience",
                "description": "continuous high tower wind and circular room tone",
                "timing": "at 0s within shot, sustain 72s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "beacon_mechanism_bed",
                "shot_number": 1,
                "cue_type": "sfx",
                "description": "bearing strain resolving into an even mechanism",
                "timing": "at 0s within shot, sustain 72s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "relay_motif",
                "shot_number": 3,
                "cue_type": "music",
                "description": "restrained glass and strings resolving with the relay",
                "timing": "at 0s within shot, sustain 64s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "gust_impact",
                "shot_number": 5,
                "cue_type": "sfx",
                "description": "one sharp gust and strained cable response",
                "timing": "at 0.5s within shot, sustain 2.5s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "lens_ignition",
                "shot_number": 8,
                "cue_type": "sfx",
                "description": "contained flame bloom and glass chime",
                "timing": "at 1s within shot, sustain 2s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "relay_answers",
                "shot_number": 15,
                "cue_type": "sfx",
                "description": "five distant muted bells answering left to right",
                "timing": "at 0.5s within shot, sustain 3s",
                "status": "pending",
                "audio_asset": "",
            },
        ],
    )

    worlds = json.loads((path / "worlds.json").read_text(encoding="utf-8"))
    if worlds.get("scenes"):
        worlds["scenes"][0]["name"] = "The Beacon Relay"
        worlds["scenes"][0]["shot_numbers"] = list(LONG_FIXTURE_SHOTS)
        worlds["scenes"][0]["continuity_notes"] = (
            "One uninterrupted repair and relay; full beam begins in shot 8, "
            "narrow relay alignment in shot 13, and the Keeper steps away only in shot 17."
        )
    worlds["continuity_rules"] = [
        "Exactly one Keeper, one tower room, one ember lens, and one continuous night.",
        "Preserve the room axis, window orientation, indigo ambience, and restrained amber source.",
        "The full beam begins in shot 8; the narrow relay begins in shot 13.",
        "The Keeper leaves the mechanism only after securing it in shot 16.",
    ]
    atomic_write_text(
        path / "worlds.json",
        json.dumps(worlds, ensure_ascii=False, indent=2) + "\n",
    )


def _write_csv(path: Path, schema_name: str, rows: list[dict[str, object]]) -> None:
    output = StringIO()
    writer = csv.DictWriter(
        output,
        fieldnames=list(CSV_REQUIRED_HEADERS[schema_name]),
        lineterminator="\n",
    )
    writer.writeheader()
    writer.writerows(rows)
    atomic_write_text(path, output.getvalue(), newline="")


def _fixture_seeded(path: Path) -> bool:
    bible_path = path / "project_bible.json"
    shot_path = path / "shot_table.csv"
    if not bible_path.is_file() or not shot_path.is_file():
        return False
    try:
        bible = json.loads(bible_path.read_text(encoding="utf-8"))
        with shot_path.open("r", encoding="utf-8", newline="") as file:
            shots = tuple(int(row["shot_number"]) for row in csv.DictReader(file))
    except (json.JSONDecodeError, KeyError, OSError, TypeError, ValueError):
        return False
    project = bible.get("project", {}) if isinstance(bible, dict) else {}
    return (
        project.get("status") == "long_fixture_ready"
        and project.get("runtime") == LONG_FIXTURE_RUNTIME
        and shots == LONG_FIXTURE_SHOTS
    )
