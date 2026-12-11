"""Deterministic, account-free planning fixture for a medium sequence.

The fixture deliberately stops at canonical project artifacts: it makes no
network calls, requires no provider account, and does not manufacture media or
claim that placeholder assets exist.  Its ten four-second shots are a stable
M6-sized target for later local demo generation and edit rehearsal.
"""

from __future__ import annotations

import csv
import json
from io import StringIO
from pathlib import Path

from mythoframe.project import ProjectSpec, init_project, project_dir
from mythoframe.schemas import CSV_REQUIRED_HEADERS
from mythoframe.storage import atomic_write_text, project_lock
from mythoframe.timeline import write_draft_edit_plan


MEDIUM_FIXTURE_TITLE = "Medium Fixture: The Beacon Keeper"
MEDIUM_FIXTURE_RUNTIME = "40 seconds"
MEDIUM_FIXTURE_RUNTIME_SECONDS = 40.0
MEDIUM_FIXTURE_SHOTS = tuple(range(1, 11))
MEDIUM_FIXTURE_SOUND_LAYERS = ("ambience", "music", "sfx")

_STYLE_LOCK = (
    "painterly cinematic fantasy animation, graphic shapes, weathered pale stone, "
    "deep indigo night, restrained amber beacon light, 16:9"
)
_CHARACTER_LOCK = (
    "same solitary Beacon Keeper, warm brown skin, short black curls, narrow face, "
    "rust-red scarf, charcoal work coat, brass lens tool at belt"
)
_ENVIRONMENT_LOCK = (
    "same circular Windward Signal Tower lantern room, cracked arched windows, "
    "central brass beacon mechanism, distant fogbound city"
)
_NEGATIVE_PROMPT = (
    "different character identity or age, costume change, extra people, second location, "
    "daylight, modern technology, ornate clutter, unreadable machinery, text, logo, "
    "watermark, photorealism, malformed hands"
)

# One deliberate motion beat per shot keeps the later video-generation target
# feasible while still exercising continuity across a real sequence length.
_SHOT_BLUEPRINTS = (
    {
        "shot_number": 1,
        "camera_movement": "slow descending crane",
        "framing": "wide establishing",
        "visual_description": "The Keeper enters the dark lantern room as the failing beacon turns above the fogbound city.",
        "motion": "Descend slowly as the Keeper crosses from the stair arch to the central beacon and stops.",
        "music": "none",
        "sound_effects": "tower wind, slow beacon bearing",
    },
    {
        "shot_number": 2,
        "camera_movement": "locked with subtle push",
        "framing": "medium over shoulder",
        "visual_description": "The Keeper studies the weak amber flame through a soot-clouded lens.",
        "motion": "Push in slightly while one hand lifts to the dirty lens and the beacon completes one slow turn.",
        "music": "single low glass note",
        "sound_effects": "mechanism rattle, wind",
    },
    {
        "shot_number": 3,
        "camera_movement": "gentle pan left",
        "framing": "medium profile",
        "visual_description": "The Keeper opens the brass housing and removes the ember lens with both hands.",
        "motion": "Pan with one clean action as the housing opens and the warm ember lens is lifted free.",
        "music": "restrained two-note pulse begins",
        "sound_effects": "brass latch, mechanism hum, wind",
    },
    {
        "shot_number": 4,
        "camera_movement": "top-down drift",
        "framing": "close worktable insert",
        "visual_description": "On the stone worktable, the Keeper wipes soot from the ember lens in one careful circle.",
        "motion": "Drift over the table while the cloth makes one complete circle and the lens glow strengthens.",
        "music": "quiet glass pulse",
        "sound_effects": "cloth on glass, wind under room tone",
    },
    {
        "shot_number": 5,
        "camera_movement": "quick restrained dolly back",
        "framing": "medium wide",
        "visual_description": "A gust bursts through a cracked arch and the exposed beacon flame bends almost dark.",
        "motion": "Dolly back once as the scarf snaps sideways and the flame folds low without extinguishing.",
        "music": "pulse suspends",
        "sound_effects": "sharp gust, window cable strain",
    },
    {
        "shot_number": 6,
        "camera_movement": "slow push in",
        "framing": "tight medium",
        "visual_description": "The Keeper shields the flame with one arm, steadies their breath, and says, 'Steady.'",
        "motion": "Push in as the Keeper forms one protective arc around the flame and holds still after speaking.",
        "dialogue": "Steady.",
        "music": "low pulse returns",
        "sound_effects": "muffled wind, breath, small flame",
    },
    {
        "shot_number": 7,
        "camera_movement": "measured half orbit",
        "framing": "medium heroic",
        "visual_description": "The Keeper reseats the clean ember lens and turns its alignment ring toward the city.",
        "motion": "Half-orbit through one action: lens seats, alignment ring turns a quarter rotation, then locks.",
        "music": "two-note motif rises",
        "sound_effects": "lens seat, brass ratchet, steady wind",
    },
    {
        "shot_number": 8,
        "camera_movement": "tilt up with beam",
        "framing": "low medium to wide",
        "visual_description": "The restored beacon ignites and sends a clean amber beam through the upper arches.",
        "motion": "Tilt up as the flame brightens once and one coherent beam sweeps into the fog.",
        "music": "motif opens into warm sustained chord",
        "sound_effects": "contained ignition, lens chime, mechanism smooths",
    },
    {
        "shot_number": 9,
        "camera_movement": "slow lateral track",
        "framing": "wide through arched window",
        "visual_description": "Across the same distant city, three small signal lights answer the beacon in sequence.",
        "motion": "Track beside the Keeper's still silhouette while three distant lights answer from left to right.",
        "music": "warm chord with three soft accents",
        "sound_effects": "three distant bells, tower wind",
    },
    {
        "shot_number": 10,
        "camera_movement": "slow pull back",
        "framing": "wide closing silhouette",
        "visual_description": "The Keeper rests beside the turning beacon as its amber beam continues over the blue fog.",
        "motion": "Pull back; the Keeper lowers both shoulders once while the beacon completes a smooth final sweep.",
        "music": "restrained hopeful resolve",
        "sound_effects": "even mechanism, softened wind",
    },
)


def init_medium_sequence_fixture(
    root: Path,
    slug: str = "medium-beacon",
    *,
    force: bool = False,
) -> Path:
    """Create the complete canonical forty-second planning fixture.

    Re-running an already seeded fixture without ``force`` is a no-op, which
    preserves any downstream candidate review or media work.  ``force`` is the
    explicit way to restore the deterministic planning baseline.
    """

    existing = project_dir(root, slug)
    if not force and _fixture_seeded(existing):
        return existing
    spec = ProjectSpec(
        slug=slug,
        title=MEDIUM_FIXTURE_TITLE,
        aspect_ratio="16:9",
        runtime=MEDIUM_FIXTURE_RUNTIME,
        source_type="original_medium_fixture",
    )
    init_project(root, spec, force=force)
    path = project_dir(root, slug)
    with project_lock(path):
        _write_fixture_files(path, path.name)
        write_draft_edit_plan(path)
    return path


def _write_fixture_files(path: Path, slug: str) -> None:
    atomic_write_text(
        path / "source_brief.md",
        """# The Beacon Keeper — Medium Fixture Source Brief

## Source and rights

- Source type: original_medium_fixture
- Rights status: original_project_test_material
- Source title: The Beacon Keeper
- License: unrestricted local development and test use

## Target

- Aspect ratio: 16:9
- Runtime: 40 seconds
- Structure: ten four-second shots
- Cast: one recurring character
- Location: one recurring signal-tower lantern room
- Audio: overlapping ambience, music, effects, and one short dialogue line

## Production boundary

The sequence is deliberately constrained for continuity: one identity, one
costume, one room, one hero prop, and one controlled motion beat per shot. No
provider account, private upload, network call, or paid generation is required
to create this planning fixture.
""",
    )
    atomic_write_text(
        path / "adaptation.md",
        """# The Beacon Keeper — 40 Second Adaptation

A solitary keeper discovers that the city's windward beacon is dying. They
remove and clean its ember lens, but a sudden gust nearly kills the exposed
flame. After a moment of deliberate stillness, the keeper shields the flame,
reseats the lens, and aligns the mechanism. The restored beam crosses the fog;
three distant signals answer. The keeper finally allows themself to rest.

The emotional turn is readable without exposition: failing duty, careful
repair, a near loss, resolve, then proof that the light reached others.
""",
    )
    atomic_write_text(
        path / "script.md",
        """# The Beacon Keeper

## INT. WINDWARD SIGNAL TOWER — NIGHT

Wind moves through cracked arches around a circular lantern room. A tired
BEACON KEEPER in a charcoal work coat and rust-red scarf approaches the weak,
turning beacon. Its ember lens is black with soot.

The keeper opens the brass housing, removes the lens, and cleans it on a stone
worktable. A hard gust hits the room. The exposed flame folds almost dark.

The keeper shields it with one arm.

**KEEPER**\x20\x20
Steady.

The flame holds. The keeper reseats the lens and locks its alignment ring. An
amber beam sweeps through the fog. Three distant city lights answer in turn.
Beside the smoothly turning beacon, the keeper exhales and rests.
""",
    )

    bible = json.loads((path / "project_bible.json").read_text(encoding="utf-8"))
    bible["project"].update(
        {
            "slug": slug,
            "title": MEDIUM_FIXTURE_TITLE,
            "aspect_ratio": "16:9",
            "runtime": MEDIUM_FIXTURE_RUNTIME,
            "source_type": "original_medium_fixture",
            "status": "medium_fixture_ready",
        }
    )
    bible["creative_direction"].update(
        {
            "visual_style": "painterly cinematic fantasy animation with graphic silhouettes",
            "tone": "patient tension resolving into connection",
            "language": "English",
            "rights_status": "original_project_test_material",
        }
    )
    bible["source"] = {
        "title": "The Beacon Keeper",
        "creator": "MythoFrame original medium fixture",
        "rights_status": "original_project_test_material",
        "license": "Original material for unrestricted local development and tests",
        "reference_url": "",
        "notes": "No copyrighted adaptation or third-party private upload is required.",
    }
    atomic_write_text(
        path / "project_bible.json",
        json.dumps(bible, ensure_ascii=False, indent=2) + "\n",
    )

    characters = {
        "characters": [
            {
                "id": "keeper",
                "name": "The Beacon Keeper",
                "role": "solitary caretaker of the windward city signal",
                "age_range": "early thirties",
                "body_type": "lean compact frame, grounded rectangular silhouette",
                "face": "narrow face, warm brown skin, dark observant eyes, straight nose",
                "hair": "short black curls with one silver streak at the right temple",
                "costume": "charcoal work coat, rust-red scarf, dark trousers, worn leather gloves",
                "personality": "precise, tired, quietly persistent",
                "visual_identity": "charcoal keeper silhouette with rust-red scarf and one temple streak",
                "wardrobe": "same charcoal coat, rust-red scarf, gloves, and brass lens tool in every shot",
                "continuity_notes": "Keep face, silver temple streak, scarf knot, coat seams, gloves, and belt tool unchanged.",
                "reference_prompt": (
                    "16:9 character turnaround sheet, solitary fantasy Beacon Keeper, early thirties, "
                    "warm brown skin, narrow face, short black curls with one silver streak at right temple, "
                    "charcoal work coat, rust-red scarf, worn leather gloves, brass lens tool at belt, "
                    "front three-quarter side and back views, neutral studio, painterly animation, no text"
                ),
                "consistency_prompt": _CHARACTER_LOCK,
                "negative_drift": [
                    "different face, age, or skin tone",
                    "missing silver temple streak",
                    "different coat or scarf color",
                    "missing gloves or brass belt tool",
                    "extra people, text, logo, watermark",
                ],
                "reference_assets": [],
            }
        ],
        "consistency_rules": [
            "Use one selected Keeper identity reference across all ten shots.",
            "Keep the charcoal coat, rust-red scarf, gloves, and brass belt tool unchanged.",
            "Maintain the tower's window orientation and central beacon geometry across coverage.",
            "Use deep indigo ambient light and a single restrained amber practical source.",
        ],
    }
    atomic_write_text(
        path / "characters.json",
        json.dumps(characters, ensure_ascii=False, indent=2) + "\n",
    )

    shots = [_shot_row(item) for item in _SHOT_BLUEPRINTS]
    _write_csv(path / "shot_table.csv", "shot_table.csv", shots)
    _write_csv(
        path / "image_prompts.csv",
        "image_prompts.csv",
        [
            {
                "shot_number": shot["shot_number"],
                "candidate_id": f"medium_shot_{int(shot['shot_number']):03d}_a",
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
                "voice_style": "quiet, close, controlled breath; no theatrical projection",
                "status": "pending",
                "audio_asset": "",
            }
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
                "description": "continuous high tower wind and quiet circular room tone",
                "timing": "at 0s within shot, sustain 40s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "beacon_mechanism_bed",
                "shot_number": 1,
                "cue_type": "sfx",
                "description": "slow strained bearing that becomes even after the repair",
                "timing": "at 0s within shot, sustain 40s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "repair_motif",
                "shot_number": 3,
                "cue_type": "music",
                "description": "restrained glass and low strings, tension opening into a warm resolve",
                "timing": "at 0s within shot, sustain 32s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "gust_impact",
                "shot_number": 5,
                "cue_type": "sfx",
                "description": "one sharp gust with a short strained window cable response",
                "timing": "at 0.5s within shot, sustain 2.5s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "lens_ignition",
                "shot_number": 8,
                "cue_type": "sfx",
                "description": "contained flame bloom followed by one clear glass chime",
                "timing": "at 1s within shot, sustain 2s",
                "status": "pending",
                "audio_asset": "",
            },
            {
                "cue_id": "answer_bells",
                "shot_number": 9,
                "cue_type": "sfx",
                "description": "three distant muted bells answering from left to right",
                "timing": "at 0.5s within shot, sustain 3s",
                "status": "pending",
                "audio_asset": "",
            },
        ],
    )

    worlds = {
        "version": 1,
        "locations": [
            {
                "id": "windward-signal-tower",
                "name": "Windward Signal Tower Lantern Room",
                "description": "One circular stone lantern room high above a fogbound fantasy city.",
                "geography": "western city ridge above the fog line",
                "architecture": "weathered circular stone chamber with four cracked arched windows",
                "time_of_day": "night",
                "weather": "steady high wind and dense blue fog outside",
                "lighting": "deep indigo ambient light with one central amber beacon practical",
                "atmosphere": "isolated, functional, weather-beaten, gradually hopeful",
                "scale": "intimate workroom framed against a vast distant city",
                "palette": ["deep indigo", "blue-grey stone", "aged brass", "restrained amber", "rust red"],
                "set_dressing": ["central brass beacon", "stone worktable", "four cracked arches", "stair arch", "coiled cable"],
                "continuity_notes": "Keep the stair arch, four-window orientation, worktable, and central beacon axis fixed in every shot.",
                "reference_prompt": f"Environment concept sheet, {_ENVIRONMENT_LOCK}, {_STYLE_LOCK}, no character, no text",
                "negative_prompt": "daylight, modern machinery, different room layout, extra floors, crowded room, text, logo, watermark",
                "reference_candidate_ids": [],
                "updated_utc": "",
            }
        ],
        "scenes": [
            {
                "id": "beacon-repair",
                "name": "The Beacon Repair",
                "description": "The Keeper repairs the failing signal and receives three distant answers.",
                "location_id": "windward-signal-tower",
                "story_purpose": "turn solitary maintenance into visible connection with the city",
                "time_of_day": "night",
                "weather": "continuous high wind outside the lantern room",
                "lighting": "indigo room with amber source growing from weak to stable",
                "cast_character_ids": ["keeper"],
                "prop_ids": ["ember-lens"],
                "shot_numbers": list(MEDIUM_FIXTURE_SHOTS),
                "continuity_notes": "All ten shots occur in one uninterrupted repair; soot clears only in shot 4 and the full beam begins only in shot 8.",
                "reference_prompt": f"Sequence layout sheet, {_ENVIRONMENT_LOCK}, {_STYLE_LOCK}, no text",
                "negative_prompt": "location change, time jump, extra character, daylight, text, logo, watermark",
                "reference_candidate_ids": [],
                "updated_utc": "",
            }
        ],
        "props": [
            {
                "id": "ember-lens",
                "name": "Ember Lens",
                "description": "A palm-wide circular brass lens assembly holding a dim magical ember.",
                "appearance": "aged brass ring, cloudy amber glass, three alignment notches, black soot before cleaning",
                "scale": "fits across both gloved palms",
                "condition": "soot-clouded in shots 1-3, clean from shot 4 onward",
                "handling_notes": "Removed with two hands, cleaned once, reseated in the same orientation, never duplicated.",
                "materials": ["aged brass", "amber glass", "black soot"],
                "palette": ["dark brass", "smoky amber", "warm gold"],
                "owner_character_ids": ["keeper"],
                "continuity_notes": "Retain three alignment notches and the same soot-to-clean progression.",
                "reference_prompt": "prop turnaround sheet, palm-wide circular ember lens, aged brass ring, amber glass, three alignment notches, soot and clean states, painterly fantasy animation, neutral background, no text",
                "negative_prompt": "different geometry, modern electric bulb, duplicated lens, ornate runes, text, logo, watermark",
                "reference_candidate_ids": [],
                "updated_utc": "",
            }
        ],
        "continuity_rules": [
            "Exactly one Keeper and one Windward Signal Tower location appear throughout.",
            "The Keeper identity, charcoal coat, rust-red scarf, gloves, and belt tool remain locked.",
            "The ember lens is sooty through shot 3, cleaned in shot 4, and clean thereafter.",
            "The beacon is weak through shot 7; the coherent beam begins in shot 8.",
            "Preserve the room axis, window orientation, indigo ambience, and restrained amber source.",
        ],
        "updated_utc": "",
    }
    atomic_write_text(
        path / "worlds.json",
        json.dumps(worlds, ensure_ascii=False, indent=2) + "\n",
    )


def _shot_row(blueprint: dict[str, object]) -> dict[str, object]:
    visual = str(blueprint["visual_description"])
    image_prompt = f"{_STYLE_LOCK}. {_CHARACTER_LOCK}. {_ENVIRONMENT_LOCK}. Shot: {visual}"
    video_prompt = (
        f"{blueprint['motion']} Preserve {_CHARACTER_LOCK}; preserve the same tower geometry, "
        "lighting direction, prop state, and painterly style. One continuous four-second clip, "
        "stable anatomy, no cuts, no new people or objects."
    )
    return {
        "shot_number": blueprint["shot_number"],
        "duration": "4s",
        "camera_movement": blueprint["camera_movement"],
        "framing": blueprint["framing"],
        "visual_description": visual,
        "image_prompt": image_prompt,
        "video_prompt": video_prompt,
        "dialogue": blueprint.get("dialogue", ""),
        "narration": "",
        "music": blueprint["music"],
        "sound_effects": blueprint["sound_effects"],
        "review_status": "draft",
    }


def _write_csv(path: Path, schema_name: str, rows: list[dict[str, object]]) -> None:
    buffer = StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=list(CSV_REQUIRED_HEADERS[schema_name]),
        lineterminator="\n",
    )
    writer.writeheader()
    writer.writerows(rows)
    atomic_write_text(path, buffer.getvalue(), newline="")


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
        project.get("status") == "medium_fixture_ready"
        and project.get("runtime") == MEDIUM_FIXTURE_RUNTIME
        and shots == MEDIUM_FIXTURE_SHOTS
    )
