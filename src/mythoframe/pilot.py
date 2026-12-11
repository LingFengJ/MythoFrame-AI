"""Pilot project scaffolding."""

from __future__ import annotations

import csv
import json
from io import StringIO
from pathlib import Path

from mythoframe.project import ProjectSpec, init_project, project_dir
from mythoframe.schemas import CSV_REQUIRED_HEADERS
from mythoframe.storage import atomic_write_text, project_lock


PILOT_TITLE = "Pilot Scene: The Last Lantern"
PILOT_RUNTIME = "12-20 seconds"


def init_pilot_project(root: Path, slug: str = "pilot-scene", force: bool = False) -> Path:
    spec = ProjectSpec(
        slug=slug,
        title=PILOT_TITLE,
        aspect_ratio="16:9",
        runtime=PILOT_RUNTIME,
        source_type="original_test_scene",
    )
    init_project(root, spec, force=force)
    path = project_dir(root, slug)

    with project_lock(path):
        _write_source_brief(path, force=force)
        _write_project_bible(path, slug, force=force)
        _write_pilot_planning(path, force=force)
    return path


def _write_source_brief(path: Path, force: bool) -> None:
    target = path / "source_brief.md"
    if target.exists() and not force and "to_be_determined" not in target.read_text(encoding="utf-8"):
        return

    atomic_write_text(
        target,
        """# Pilot Scene: The Last Lantern Source Brief

## Source

- Source type: original_test_scene
- Rights status: original_project_test_material
- Source title: The Last Lantern
- Source excerpt or scene summary: A young courier reaches a ruined sky bridge at dusk carrying the last lit lantern in the city. A silent shadow follows from below. The courier must decide whether to use the lantern to reveal the safe path forward or send it floating into the fog as a signal for others.

## Target

- Aspect ratio: 16:9
- Runtime: 12-20 seconds
- Language: English
- Audience: general fantasy animation audience
- Visual style: cinematic fantasy animation, painterly realism, moody dusk light
- Emotional tone: quiet tension turning into hope

## Creative Constraints

- Must include: lantern light, broken sky bridge, fog, a moment of hesitation, hopeful final image
- Must avoid: explicit violence, complex crowd scenes, more than two speaking characters
- Character consistency notes: one main courier character; optional shadow presence should remain abstract
- Sound direction: wind through broken stone, distant city bells, soft lantern flame, restrained hopeful music
""",
    )


def _write_project_bible(path: Path, slug: str, force: bool) -> None:
    target = path / "project_bible.json"
    if not target.exists():
        return
    bible = json.loads(target.read_text(encoding="utf-8"))
    if not force and bible.get("project", {}).get("status") != "planning":
        return

    bible["project"].update(
        {
            "slug": slug,
            "title": PILOT_TITLE,
            "aspect_ratio": "16:9",
            "runtime": PILOT_RUNTIME,
            "source_type": "original_test_scene",
            "status": "pilot_seeded",
        }
    )
    bible["creative_direction"].update(
        {
            "visual_style": "cinematic fantasy animation, painterly realism",
            "tone": "quiet tension turning into hope",
            "language": "English",
            "rights_status": "original_project_test_material",
        }
    )
    bible["source"] = {
        "title": "The Last Lantern",
        "creator": "MythoFrame original test scene",
        "rights_status": "original_project_test_material",
        "license": "Original material created for this local project",
        "reference_url": "",
        "notes": "No copyrighted source adaptation or third-party private upload is required.",
    }
    atomic_write_text(target, json.dumps(bible, ensure_ascii=False, indent=2) + "\n")


def _write_pilot_planning(path: Path, *, force: bool) -> None:
    adaptation = path / "adaptation.md"
    if force or _placeholder_text(adaptation):
        atomic_write_text(
            adaptation,
            """# The Last Lantern - 15 Second Adaptation

## Scene spine

A lone courier reaches a broken sky bridge with the city's last lit lantern.
Blue fog hides the route and an abstract shadow rises below. The courier first
protects the flame, then chooses hope over fear: raising it reveals warm path
markers before the courier steps forward and leaves a beacon for others.

## Production boundary

- Five simple shots at three seconds each.
- One recurring character and one location.
- One clear motion beat per clip; no crowd, combat, or complex transformation.
- Original project material, cleared for local generation and review.
""",
        )

    script = path / "script.md"
    if force or _placeholder_text(script):
        atomic_write_text(
            script,
            """# The Last Lantern

## EXT. RUINED SKY BRIDGE - DUSK

Blue fog moves through a broken bridge above a sleeping fantasy city. A young
COURIER in a navy travel coat arrives holding a small brass lantern in the
right hand. The flame bends in the wind. A vague shadow gathers below.

The courier shields the flame, hesitates, then raises the lantern. Warm markers
appear across the stones. The courier whispers, \"For everyone still behind
me,\" steps onto the revealed path, and leaves the lantern glowing as a beacon.
""",
        )

    characters = path / "characters.json"
    if force or _empty_json_list(characters, "characters"):
        atomic_write_text(
            characters,
            json.dumps(
                {
                    "characters": [
                        {
                            "id": "courier",
                            "name": "The Courier",
                            "role": "young messenger carrying the last city lantern",
                            "age_range": "late teens to early twenties",
                            "body_type": "small athletic frame, compact triangular silhouette",
                            "face": "oval face, warm brown skin, dark attentive eyes, small scar through left eyebrow",
                            "hair": "short black curls tucked under a navy hood",
                            "costume": "weathered navy travel coat, ochre scarf, brown boots, narrow satchel strap",
                            "personality": "watchful and afraid, then quietly resolute",
                            "visual_identity": "small courier in navy and ochre, brass lantern always in the right hand",
                            "wardrobe": "navy hooded coat, ochre scarf, brown boots, cross-body satchel",
                            "continuity_notes": "Keep face, coat hem, scarf knot, satchel direction, and right-hand lantern unchanged.",
                            "reference_prompt": "16:9 character turnaround sheet, young fantasy courier, warm brown skin, short black curls under navy hood, oval face and left eyebrow scar, weathered navy travel coat, ochre scarf, brown boots, narrow cross-body satchel, holding one small brass lantern in right hand, front three-quarter side and back views, neutral grey studio background, painterly cinematic animation, consistent proportions, no text",
                            "consistency_prompt": "same young courier, warm brown skin, short black curls, left eyebrow scar, navy hooded travel coat, ochre scarf, cross-body satchel, brass lantern in right hand",
                            "negative_drift": [
                                "different face or age",
                                "long or light hair",
                                "costume or palette change",
                                "lantern in left hand",
                                "missing scarf or satchel",
                                "extra fingers, text, watermark",
                            ],
                            "reference_assets": [],
                        }
                    ],
                    "consistency_rules": [
                        "Use the selected Courier reference and locked style reference in every shot.",
                        "Lantern remains in the Courier's right hand until it is placed as the final beacon.",
                        "Keep navy, ochre, brass, blue fog, and restrained amber light consistent.",
                        "The shadow remains abstract, faceless, and secondary to the Courier.",
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )

    shots = [
        {
            "shot_number": 1,
            "duration": "3s",
            "camera_movement": "slow push-in",
            "framing": "wide establishing",
            "visual_description": "Courier enters the ruined sky bridge; lantern is the only warm point in blue fog.",
            "image_prompt": "Wide ruined sky bridge at dusk above a distant fantasy city, same young Courier at frame left in navy coat and ochre scarf, brass lantern in right hand, blue fog, amber flame, painterly cinematic animation, 16:9.",
            "video_prompt": "Slow push toward the Courier while fog crosses the bridge and the lantern flame bends once in the wind; Courier takes one cautious step and stops.",
            "dialogue": "",
            "narration": "",
            "music": "single low hopeful motif begins almost inaudibly",
            "sound_effects": "continuous high bridge wind, coat movement, soft lantern flame",
            "review_status": "draft",
        },
        {
            "shot_number": 2,
            "duration": "3s",
            "camera_movement": "locked with subtle parallax",
            "framing": "medium close-up",
            "visual_description": "Courier shields the flame and glances toward a shadow gathering below the bridge.",
            "image_prompt": "Medium close-up, same Courier shields brass lantern with left palm while holding it in right hand, worried dark eyes, navy hood and ochre scarf, abstract shadow below broken stone, blue fog and amber rim light, painterly cinematic animation, 16:9.",
            "video_prompt": "Locked camera; Courier's eyes move down, scarf lifts in wind, left hand shields the flickering flame, abstract shadow slowly enlarges below without forming a face.",
            "dialogue": "",
            "narration": "",
            "music": "low motif holds",
            "sound_effects": "wind narrows, flame crackle, distant stone creak",
            "review_status": "draft",
        },
        {
            "shot_number": 3,
            "duration": "3s",
            "camera_movement": "gentle half-orbit",
            "framing": "medium profile",
            "visual_description": "The Courier hesitates at the broken span, then turns the lantern outward.",
            "image_prompt": "Medium profile of same Courier at broken bridge edge, navy coat and ochre scarf, right-hand brass lantern held close, gap hidden by blue fog, tense posture beginning to straighten, painterly fantasy animation, amber and indigo palette, 16:9.",
            "video_prompt": "Gentle half-orbit; Courier breathes, shoulders lower, then rotates the right wrist to aim the lantern into the fog; one simple emotional change from fear to resolve.",
            "dialogue": "",
            "narration": "",
            "music": "motif rises by one note",
            "sound_effects": "breath, fabric, steady flame",
            "review_status": "draft",
        },
        {
            "shot_number": 4,
            "duration": "3s",
            "camera_movement": "tilt up with lantern",
            "framing": "medium heroic",
            "visual_description": "Courier raises the lantern; warm path markers appear through the fog.",
            "image_prompt": "Same Courier raises brass lantern overhead in right hand, navy coat and ochre scarf unchanged, warm golden markers appearing across broken bridge stones, blue fog opening, quiet heroic composition, painterly cinematic fantasy animation, 16:9.",
            "video_prompt": "Camera tilts up with one clean arm raise; lantern brightens, a line of warm markers reveals sequentially through fog, Courier whispers one short line, no extra body movement.",
            "dialogue": "For everyone still behind me.",
            "narration": "",
            "music": "hope motif opens softly",
            "sound_effects": "brief lantern flare, fog hush, distant bell",
            "review_status": "draft",
        },
        {
            "shot_number": 5,
            "duration": "3s",
            "camera_movement": "slow pull-back",
            "framing": "wide closing silhouette",
            "visual_description": "Courier steps onto the revealed route; lantern remains as a beacon behind.",
            "image_prompt": "Wide closing shot, same Courier taking one step along revealed bridge path, navy coat and ochre scarf, brass lantern placed safely on foreground stone as amber beacon, fog receding, distant city lights, painterly cinematic fantasy animation, hopeful 16:9 composition.",
            "video_prompt": "Slow pull-back; Courier places the lantern on one stone, releases it, then takes one clear step toward the warm markers while fog drifts aside; lantern stays fixed and glowing.",
            "dialogue": "",
            "narration": "",
            "music": "restrained hopeful cadence",
            "sound_effects": "boot on stone, wind softens, flame steadies",
            "review_status": "draft",
        },
    ]
    shot_table = path / "shot_table.csv"
    if force or _csv_has_no_rows(shot_table):
        atomic_write_text(
            shot_table,
            _csv_text(CSV_REQUIRED_HEADERS["shot_table.csv"], shots),
            newline="",
        )

    image_rows: list[dict[str, object]] = []
    negative = (
        "different character identity, different face or age, costume change, lantern in left hand, "
        "missing ochre scarf or satchel, extra people, photorealism, text, logo, watermark, malformed hands"
    )
    for shot in shots:
        for variant in ("a", "b"):
            image_rows.append(
                {
                    "shot_number": shot["shot_number"],
                    "candidate_id": f"shot_{int(shot['shot_number']):03d}_{variant}",
                    "prompt": shot["image_prompt"],
                    "reference_assets": "",
                    "negative_prompt": negative,
                    "status": "pending",
                    "selected_asset": "",
                }
            )
    image_prompts = path / "image_prompts.csv"
    if force or _csv_has_no_rows(image_prompts):
        atomic_write_text(
            image_prompts,
            _csv_text(CSV_REQUIRED_HEADERS["image_prompts.csv"], image_rows),
            newline="",
        )

    video_rows = [
        {
            "shot_number": shot["shot_number"],
            "source_image": f"assets/storyboards/shot_{int(shot['shot_number']):03d}_img_v001.png",
            "prompt": shot["video_prompt"],
            "duration": shot["duration"],
            "status": "pending",
            "selected_clip": "",
        }
        for shot in shots
    ]
    video_prompts = path / "video_prompts.csv"
    if force or _csv_has_no_rows(video_prompts):
        atomic_write_text(
            video_prompts,
            _csv_text(CSV_REQUIRED_HEADERS["video_prompts.csv"], video_rows),
            newline="",
        )

    voice_lines = path / "voice_lines.csv"
    if force or _csv_has_no_rows(voice_lines):
        atomic_write_text(
            voice_lines,
            _csv_text(
                CSV_REQUIRED_HEADERS["voice_lines.csv"],
                [
                    {
                        "line_id": 1,
                        "shot_number": 4,
                        "speaker": "Courier",
                        "text": "For everyone still behind me.",
                        "voice_style": "quiet, breath-held, then resolved; close and natural",
                        "status": "pending",
                        "audio_asset": "",
                    }
                ],
            ),
            newline="",
        )

    sound_plan = path / "sound_plan.csv"
    if force or _csv_has_no_rows(sound_plan):
        atomic_write_text(
            sound_plan,
            _csv_text(
                CSV_REQUIRED_HEADERS["sound_plan.csv"],
                [
                    {
                        "cue_id": "bridge_wind",
                        "shot_number": 1,
                        "cue_type": "ambience",
                        "description": "continuous high bridge wind with distant city air, no thunder",
                        "timing": "at 0s within shot, sustain 15s",
                        "status": "pending",
                        "audio_asset": "",
                    },
                    {
                        "cue_id": "lantern_flare",
                        "shot_number": 4,
                        "cue_type": "sfx",
                        "description": "short warm magical flare followed by one distant bell",
                        "timing": "at 0.5s within shot, sustain 1.5s",
                        "status": "pending",
                        "audio_asset": "",
                    },
                    {
                        "cue_id": "hope_motif",
                        "shot_number": 4,
                        "cue_type": "music",
                        "description": "restrained two-note hopeful string and glass motif",
                        "timing": "at 1s within shot, sustain 5s",
                        "status": "pending",
                        "audio_asset": "",
                    },
                ],
            ),
            newline="",
        )

    worlds = path / "worlds.json"
    if force or _empty_worlds(worlds):
        atomic_write_text(
            worlds,
            json.dumps(
                {
                    "version": 1,
                    "locations": [
                        {
                            "id": "ruined-sky-bridge",
                            "name": "Ruined Sky Bridge",
                            "description": "A broken stone crossing above a sleeping fantasy city, enclosed by blue dusk fog.",
                            "geography": "high above the city between two weathered towers",
                            "architecture": "fractured pale stone arches and narrow surviving path markers",
                            "time_of_day": "dusk",
                            "weather": "cold steady wind and drifting fog",
                            "lighting": "indigo ambient light with one restrained amber lantern source",
                            "atmosphere": "quiet danger turning into hope",
                            "scale": "vast drop with an intimate narrow crossing",
                            "palette": ["indigo", "blue-grey", "weathered stone", "restrained amber"],
                            "set_dressing": ["broken parapets", "fog", "distant city lights", "warm path markers"],
                            "continuity_notes": "Keep tower silhouettes, broken-span direction, fog density, and amber-to-indigo ratio stable across all shots.",
                            "reference_prompt": "16:9 environment concept sheet of one ruined fantasy sky bridge at dusk above a distant city, fractured pale stone, blue fog, indigo atmosphere, restrained amber lantern glow, painterly cinematic animation, no character, no text",
                            "negative_prompt": "daylight, modern city, intact bridge, crowded scene, photorealism, text, logo, watermark",
                            "reference_candidate_ids": [],
                            "updated_utc": "",
                        }
                    ],
                    "scenes": [
                        {
                            "id": "lantern-crossing",
                            "name": "The Lantern Crossing",
                            "description": "The Courier protects the final flame, reveals a route, and leaves a beacon.",
                            "location_id": "ruined-sky-bridge",
                            "story_purpose": "turn fear into a small public act of hope",
                            "time_of_day": "dusk",
                            "weather": "wind and blue fog",
                            "lighting": "cool environment with a growing amber practical",
                            "cast_character_ids": ["courier"],
                            "prop_ids": ["last-lantern"],
                            "shot_numbers": [1, 2, 3, 4, 5],
                            "continuity_notes": "Screen direction advances from the arrival side toward the revealed route; the shadow stays abstract.",
                            "reference_prompt": "",
                            "negative_prompt": "screen-direction reversal, new location, extra characters, visible monster face",
                            "reference_candidate_ids": [],
                            "updated_utc": "",
                        }
                    ],
                    "props": [
                        {
                            "id": "last-lantern",
                            "name": "The Last Lantern",
                            "description": "A small weathered brass hand lantern with a warm living flame.",
                            "appearance": "oval brass cage, dark wooden grip, amber glass, minor dents",
                            "scale": "small enough for one hand",
                            "condition": "used but carefully maintained",
                            "handling_notes": "Held in the Courier's right hand until placed on the foreground stone in Shot 5.",
                            "materials": ["aged brass", "amber glass", "dark wood"],
                            "palette": ["brass", "amber", "charcoal"],
                            "owner_character_ids": ["courier"],
                            "continuity_notes": "Keep cage shape, handle, flame color, scale, and right-hand placement stable.",
                            "reference_prompt": "prop turnaround sheet, small aged brass fantasy lantern with oval cage, amber glass and dark wooden grip, warm flame, front side and three-quarter views, neutral background, painterly cinematic animation, no text",
                            "negative_prompt": "electric lamp, oversized lantern, silver metal, blue flame, ornate redesign, text, logo",
                            "reference_candidate_ids": [],
                            "updated_utc": "",
                        }
                    ],
                    "continuity_rules": [
                        "All five shots share the Ruined Sky Bridge location lock.",
                        "The Last Lantern remains the only strong amber source until the path markers appear.",
                    ],
                    "updated_utc": "",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )


def _placeholder_text(path: Path) -> bool:
    if not path.exists():
        return True
    text = path.read_text(encoding="utf-8").strip().lower()
    return not text or "to_be_generated" in text or "to be generated" in text


def _empty_json_list(path: Path, key: str) -> bool:
    if not path.exists():
        return True
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    return isinstance(value, dict) and value.get(key) == []


def _empty_worlds(path: Path) -> bool:
    if not path.exists():
        return True
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    return isinstance(value, dict) and all(
        value.get(key) == [] for key in ("locations", "scenes", "props")
    )


def _csv_has_no_rows(path: Path) -> bool:
    if not path.exists():
        return True
    with path.open("r", encoding="utf-8", newline="") as file:
        return not any(True for _row in csv.DictReader(file))


def _csv_text(headers: tuple[str, ...], rows: list[dict[str, object]]) -> str:
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(headers), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()
