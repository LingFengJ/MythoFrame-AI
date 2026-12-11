"""Read-only, account-independent finishing QA for one canonical sequence.

The evaluator only inspects project-local planning/edit artifacts and an
optional renderer report.  It deliberately does not render media, mutate the
project, contact a provider, or turn subjective creative judgments into
machine approvals.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mythoframe.release_readiness import release_readiness_payload
from mythoframe.renderer import (
    render_input_plan_sha256,
    render_settings_for_project,
    render_settings_identity,
    render_settings_sha256,
)


SEQUENCE_QA_VERSION = 1
SUPPORTED_TRANSITIONS = ("cut",)
SHORT_SHOT_SECONDS = 1.0
LONG_SHOT_SECONDS = 10.0
READING_WORDS_PER_MINUTE = 150.0
READING_CHARACTERS_PER_SECOND = 15.0
SUBTITLE_WARNING_CHARACTERS_PER_SECOND = 20.0
TIMING_TOLERANCE_SECONDS = 0.05

_TIMESTAMP = re.compile(r"^(\d+):(\d{2}):(\d{2})(?:\.(\d{1,3}))?$")
_SECONDS = re.compile(r"^(\d+(?:\.\d+)?)\s*s?$", re.IGNORECASE)
_CUE_OFFSET = re.compile(
    r"^\s*at\s+(\d+(?:\.\d+)?)\s*s?\b", re.IGNORECASE
)
_CUE_SUSTAIN = re.compile(
    r"\bsustain(?:\s+for)?\s+(\d+(?:\.\d+)?)\s*s?\b", re.IGNORECASE
)


@dataclass(frozen=True)
class _Interval:
    start: float
    end: float
    label: str = ""
    shot_number: int | None = None
    payload: dict[str, Any] | None = None

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass(frozen=True)
class _Clip:
    index: int
    shot_number: int
    start: float
    duration: float
    transition_in: str
    transition_out: str
    intentionally_silent: bool
    native_audio: bool
    relative_path: str
    path: Path

    @property
    def end(self) -> float:
        return self.start + self.duration


def sequence_qa_payload(
    project_path: Path,
    *,
    render_report: str | Path | None = None,
) -> dict[str, Any]:
    """Derive deterministic sequence QA findings without changing the project.

    ``render_report`` must be a project-relative path when supplied.  Without
    one, the lexicographically latest ``assets/exports/*.render.json`` report
    is inspected.  Every file read, including symlinks and report-referenced
    outputs, must resolve inside ``project_path``.
    """

    root = Path(project_path).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Project directory does not exist: {root}")

    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    facts: list[dict[str, Any]] = []

    edit_plan = _load_required_json(root, "edit_plan.json", blockers)
    shots = _load_required_csv(root, "shot_table.csv", blockers)
    sound_cues = _load_required_csv(root, "sound_plan.csv", blockers)
    voice_lines = _load_required_csv(root, "voice_lines.csv", blockers)

    clips = _clip_timeline(root, edit_plan, shots, blockers, warnings, facts)
    total_duration = clips[-1].end if clips else 0.0
    clip_by_shot = {clip.shot_number: clip for clip in clips}
    audio = _audio_intervals(edit_plan, clip_by_shot, total_duration, blockers)
    subtitles = _subtitle_checks(
        edit_plan,
        voice_lines,
        clips,
        audio,
        blockers,
        warnings,
        facts,
    )
    _ambience_checks(
        sound_cues,
        clips,
        audio,
        total_duration,
        blockers,
        warnings,
        facts,
    )

    report_path, report = _load_render_report(
        root,
        render_report,
        blockers,
        warnings,
    )
    report_current = _render_checks(
        root,
        report_path,
        report,
        edit_plan,
        clips,
        total_duration,
        bool(subtitles),
        blockers,
        warnings,
        facts,
    )
    _ducking_checks(audio, report if report_current else None, blockers, warnings, facts)

    blockers = _deduplicate(blockers)
    warnings = _deduplicate(warnings)
    human_review = _human_review_items()
    release_readiness = release_readiness_payload(
        root,
        edit_plan=edit_plan,
        technical_checks_passed=not blockers,
    )
    return {
        "version": SEQUENCE_QA_VERSION,
        "project": root.name,
        "scope": "technical_sequence_qa",
        "status": "blocked" if blockers else "needs_human_review",
        "objective_checks_passed": not blockers,
        "human_review_required": True,
        "release_readiness": release_readiness,
        "sources": {
            "edit_plan": "edit_plan.json",
            "shots": "shot_table.csv",
            "sound_plan": "sound_plan.csv",
            "voice_lines": "voice_lines.csv",
            "render_report": report_path,
        },
        "summary": {
            "blocker_count": len(blockers),
            "warning_count": len(warnings),
            "fact_count": len(facts),
            "human_review_count": len(human_review),
            "clip_count": len(clips),
            "runtime_seconds": round(total_duration, 3),
        },
        "blockers": blockers,
        "warnings": warnings,
        "facts": facts,
        "human_review": human_review,
        "policy": {
            "supported_transitions": list(SUPPORTED_TRANSITIONS),
            "pacing_outliers_seconds": {
                "shorter_than": SHORT_SHOT_SECONDS,
                "longer_than": LONG_SHOT_SECONDS,
            },
            "dialogue_estimate_words_per_minute": READING_WORDS_PER_MINUTE,
            "dialogue_estimate_characters_per_second": READING_CHARACTERS_PER_SECOND,
            "subtitle_warning_characters_per_second": (
                SUBTITLE_WARNING_CHARACTERS_PER_SECOND
            ),
        },
    }


def _load_required_json(
    root: Path, relative: str, blockers: list[dict[str, Any]]
) -> dict[str, Any]:
    try:
        path = _project_file(root, relative)
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        blockers.append(
            _finding(
                "canonical_data",
                "missing_canonical_file",
                f"Required canonical file is missing: {relative}.",
                f"Restore {relative} before running sequence QA.",
                path=relative,
            )
        )
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        blockers.append(
            _finding(
                "canonical_data",
                "invalid_canonical_json",
                f"Cannot safely read {relative}: {error}",
                f"Repair {relative} as a project-local JSON object.",
                path=relative,
            )
        )
        return {}
    if not isinstance(value, dict):
        blockers.append(
            _finding(
                "canonical_data",
                "invalid_canonical_json",
                f"{relative} must contain a JSON object.",
                f"Repair the root value in {relative}.",
                path=relative,
            )
        )
        return {}
    return value


def _load_required_csv(
    root: Path, relative: str, blockers: list[dict[str, Any]]
) -> list[dict[str, str]]:
    try:
        path = _project_file(root, relative)
        with path.open("r", encoding="utf-8", newline="") as file:
            return [
                {str(key): str(value or "").strip() for key, value in row.items()}
                for row in csv.DictReader(file)
                if any(str(value or "").strip() for value in row.values())
            ]
    except FileNotFoundError:
        blockers.append(
            _finding(
                "canonical_data",
                "missing_canonical_file",
                f"Required canonical file is missing: {relative}.",
                f"Restore {relative} before running sequence QA.",
                path=relative,
            )
        )
    except (OSError, UnicodeDecodeError, csv.Error, ValueError) as error:
        blockers.append(
            _finding(
                "canonical_data",
                "invalid_canonical_csv",
                f"Cannot safely read {relative}: {error}",
                f"Repair {relative} as project-local UTF-8 CSV.",
                path=relative,
            )
        )
    return []


def _clip_timeline(
    root: Path,
    edit_plan: dict[str, Any],
    shots: list[dict[str, str]],
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    facts: list[dict[str, Any]],
) -> list[_Clip]:
    raw_clips = edit_plan.get("clips")
    if not isinstance(raw_clips, list) or not raw_clips:
        blockers.append(
            _finding(
                "pacing",
                "edit_clips_missing",
                "edit_plan.json has no clip sequence to inspect.",
                "Build a canonical edit plan with at least one timed clip.",
            )
        )
        return []

    shot_durations: dict[int, float] = {}
    shot_order: list[int] = []
    for row in shots:
        shot = _positive_int(row.get("shot_number"))
        duration = _duration_seconds(row.get("duration"))
        if shot is not None:
            shot_order.append(shot)
            if duration is not None and duration > 0:
                shot_durations[shot] = duration

    clips: list[_Clip] = []
    seen: set[int] = set()
    expected_start = 0.0
    for index, raw in enumerate(raw_clips, start=1):
        if not isinstance(raw, dict):
            blockers.append(
                _finding(
                    "pacing",
                    "invalid_edit_clip",
                    f"Edit clip {index} is not an object.",
                    "Repair or remove the malformed clip entry.",
                    clip_index=index,
                )
            )
            continue
        shot = _positive_int(raw.get("shot_number"))
        duration = _duration_seconds(raw.get("duration"))
        if shot is None or duration is None or duration <= 0:
            blockers.append(
                _finding(
                    "pacing",
                    "invalid_clip_timing",
                    f"Edit clip {index} needs a positive shot number and duration.",
                    "Set a valid shot_number and positive duration.",
                    clip_index=index,
                )
            )
            continue
        if shot in seen:
            blockers.append(
                _finding(
                    "pacing",
                    "duplicate_edit_shot",
                    f"Shot {shot} occurs more than once in the canonical edit.",
                    "Give repeated material its own canonical shot identity or remove the duplicate.",
                    shot_number=shot,
                )
            )
        seen.add(shot)
        if shot_order and shot not in set(shot_order):
            blockers.append(
                _finding(
                    "pacing",
                    "unknown_edit_shot",
                    f"Edit clip {index} references shot {shot}, which is absent from shot_table.csv.",
                    "Add the shot to the canonical shot table or correct the edit reference.",
                    shot_number=shot,
                )
            )

        raw_start = raw.get("start")
        declared_start = _timestamp_seconds(raw_start)
        if raw_start in (None, ""):
            warnings.append(
                _finding(
                    "pacing",
                    "clip_start_missing",
                    f"Shot {shot} has no declared edit start; QA derived {expected_start:.3f}s.",
                    "Persist the cumulative start timestamp before editor handoff.",
                    shot_number=shot,
                    derived_start_seconds=round(expected_start, 3),
                )
            )
        elif declared_start is None:
            blockers.append(
                _finding(
                    "pacing",
                    "invalid_clip_start",
                    f"Shot {shot} has an invalid edit start.",
                    "Use an HH:MM:SS.mmm timestamp.",
                    shot_number=shot,
                    value=str(raw_start),
                )
            )
        elif abs(declared_start - expected_start) > TIMING_TOLERANCE_SECONDS:
            blockers.append(
                _finding(
                    "pacing",
                    "clip_start_mismatch",
                    f"Shot {shot} declares {declared_start:.3f}s but renders at {expected_start:.3f}s.",
                    "Rebuild edit starts from cumulative clip durations so captions and audio stay in sync.",
                    shot_number=shot,
                    declared_start_seconds=round(declared_start, 3),
                    rendered_start_seconds=round(expected_start, 3),
                )
            )

        transition_in = str(raw.get("transition_in") or "cut").strip().casefold()
        transition_out = str(raw.get("transition_out") or "cut").strip().casefold()
        for direction, transition in (("in", transition_in), ("out", transition_out)):
            if transition not in SUPPORTED_TRANSITIONS:
                blockers.append(
                    _finding(
                        "transitions",
                        "unsupported_transition",
                        f"Shot {shot} requests unsupported transition {direction} {transition!r}.",
                        "Use a hard cut, or implement and verify the transition in the renderer first.",
                        shot_number=shot,
                        direction=direction,
                        transition=transition,
                        supported=list(SUPPORTED_TRANSITIONS),
                    )
                )

        planned = shot_durations.get(shot)
        if planned is not None and abs(planned - duration) > TIMING_TOLERANCE_SECONDS:
            warnings.append(
                _finding(
                    "pacing",
                    "shot_duration_changed_in_edit",
                    f"Shot {shot} is {duration:.3f}s in the edit and {planned:.3f}s in the shot plan.",
                    "Confirm the editorial retime is intentional and update the shot plan if canonical timing changed.",
                    shot_number=shot,
                    edit_seconds=round(duration, 3),
                    shot_plan_seconds=round(planned, 3),
                )
            )
        if duration < SHORT_SHOT_SECONDS:
            warnings.append(
                _finding(
                    "pacing",
                    "very_short_shot",
                    f"Shot {shot} lasts only {duration:.3f}s.",
                    "Review legibility and rhythm at playback speed; retain it only if intentional.",
                    shot_number=shot,
                    duration_seconds=round(duration, 3),
                )
            )
        elif duration > LONG_SHOT_SECONDS:
            warnings.append(
                _finding(
                    "pacing",
                    "very_long_shot",
                    f"Shot {shot} lasts {duration:.3f}s.",
                    "Review whether the held action sustains attention; retain it only if intentional.",
                    shot_number=shot,
                    duration_seconds=round(duration, 3),
                )
            )

        relative_path = str(raw.get("video_asset") or "").strip().replace("\\", "/")
        try:
            clip_path = _project_file(root, relative_path, require_exists=False)
        except ValueError:
            clip_path = root / "__invalid_clip_path__"
            blockers.append(
                _finding(
                    "real_media",
                    "unsafe_clip_path",
                    f"Shot {shot}'s video path is not a safe project-relative path.",
                    "Select or import a project-local clip.",
                    shot_number=shot,
                    path=relative_path,
                )
            )
        clips.append(
            _Clip(
                index=index,
                shot_number=shot,
                start=expected_start,
                duration=duration,
                transition_in=transition_in,
                transition_out=transition_out,
                intentionally_silent=(
                    str(raw.get("sound_disposition") or "").strip().casefold()
                    == "intentionally_silent"
                ),
                native_audio=(
                    raw.get("include_native_audio") is True
                    and str(raw.get("sound_disposition") or "").strip().casefold()
                    == "native_audio_accepted"
                ),
                relative_path=relative_path,
                path=clip_path,
            )
        )
        expected_start += duration

    omitted = [shot for shot in shot_order if shot not in seen]
    if omitted:
        warnings.append(
            _finding(
                "pacing",
                "planned_shots_omitted",
                "Some planned shots are absent from the canonical edit.",
                "Confirm the omissions are intentional, then update the shot plan or edit.",
                shot_numbers=omitted,
            )
        )

    durations = [clip.duration for clip in clips]
    runtime = sum(durations)
    facts.extend(
        [
            _fact(
                "pacing",
                "pacing_summary",
                f"The edit contains {len(clips)} clips over {runtime:.3f}s.",
                clip_count=len(clips),
                runtime_seconds=round(runtime, 3),
                average_shot_seconds=round(runtime / len(clips), 3) if clips else 0.0,
                minimum_shot_seconds=round(min(durations), 3) if durations else 0.0,
                maximum_shot_seconds=round(max(durations), 3) if durations else 0.0,
                cuts_per_minute=round(max(0, len(clips) - 1) * 60 / runtime, 3)
                if runtime
                else 0.0,
            ),
            _fact(
                "transitions",
                "transition_policy",
                "The local renderer currently supports hard cuts only.",
                supported=list(SUPPORTED_TRANSITIONS),
                requested=[
                    {
                        "shot_number": clip.shot_number,
                        "in": clip.transition_in,
                        "out": clip.transition_out,
                    }
                    for clip in clips
                ],
            ),
        ]
    )
    return clips


def _audio_intervals(
    edit_plan: dict[str, Any],
    clip_by_shot: dict[int, _Clip],
    total_duration: float,
    blockers: list[dict[str, Any]],
) -> dict[str, list[_Interval]]:
    raw_audio = edit_plan.get("audio", {})
    if raw_audio is None:
        return {}
    if not isinstance(raw_audio, dict):
        blockers.append(
            _finding(
                "audio",
                "invalid_audio_plan",
                "edit_plan.json audio must be an object.",
                "Group audio entries under dialogue, narration, ambience, music, or sound_effects lists.",
            )
        )
        return {}
    result: dict[str, list[_Interval]] = {}
    for raw_group, raw_items in raw_audio.items():
        group = str(raw_group).strip().casefold()
        if raw_items is None:
            continue
        if not isinstance(raw_items, list):
            blockers.append(
                _finding(
                    "audio",
                    "invalid_audio_group",
                    f"Audio group {raw_group!r} must be a list.",
                    "Repair the canonical edit audio structure.",
                    group=str(raw_group),
                )
            )
            continue
        for index, raw in enumerate(raw_items, start=1):
            if not isinstance(raw, dict):
                blockers.append(
                    _finding(
                        "audio",
                        "invalid_audio_item",
                        f"Audio {group} item {index} is not an object.",
                        "Repair or remove the malformed audio entry.",
                        group=group,
                        item_index=index,
                    )
                )
                continue
            asset = str(raw.get("asset") or "").strip()
            if not asset:
                continue
            shot = _positive_int(raw.get("shot_number"))
            clip = clip_by_shot.get(shot or -1)
            start = _time_value(raw.get("start"))
            if start is None and clip is not None:
                start = clip.start
            duration = _duration_seconds(raw.get("duration"))
            if duration is None and clip is not None:
                duration = clip.duration
            if start is None or duration is None or duration <= 0:
                blockers.append(
                    _finding(
                        "audio",
                        "invalid_audio_timing",
                        f"Audio {group} item {index} has unresolved start or duration.",
                        "Set a valid timeline start and positive duration, or reference a valid shot.",
                        group=group,
                        item_index=index,
                    )
                )
                continue
            end = start + duration
            if start < -TIMING_TOLERANCE_SECONDS or end > total_duration + TIMING_TOLERANCE_SECONDS:
                blockers.append(
                    _finding(
                        "audio",
                        "audio_outside_timeline",
                        f"Audio {group} item {index} extends outside the {total_duration:.3f}s cut.",
                        "Trim or reposition the layer inside the picture timeline.",
                        group=group,
                        item_index=index,
                        start_seconds=round(start, 3),
                        end_seconds=round(end, 3),
                    )
                )
            result.setdefault(group, []).append(
                _Interval(
                    max(0.0, start),
                    min(total_duration, end),
                    asset,
                    shot,
                    raw,
                )
            )
    return result


def _subtitle_checks(
    edit_plan: dict[str, Any],
    voice_lines: list[dict[str, str]],
    clips: list[_Clip],
    audio: dict[str, list[_Interval]],
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    facts: list[dict[str, Any]],
) -> list[_Interval]:
    total_duration = clips[-1].end if clips else 0.0
    clip_by_shot = {clip.shot_number: clip for clip in clips}
    raw_subtitles = edit_plan.get("subtitles", [])
    if not isinstance(raw_subtitles, list):
        blockers.append(
            _finding(
                "subtitles",
                "invalid_subtitle_plan",
                "edit_plan.json subtitles must be a list.",
                "Repair the canonical subtitle cue list.",
            )
        )
        raw_subtitles = []

    subtitles: list[_Interval] = []
    for index, raw in enumerate(raw_subtitles, start=1):
        if not isinstance(raw, dict):
            blockers.append(
                _finding(
                    "subtitles",
                    "invalid_subtitle_cue",
                    f"Subtitle cue {index} is not an object.",
                    "Repair or remove the malformed subtitle cue.",
                    cue_index=index,
                )
            )
            continue
        start = _time_value(raw.get("start"))
        duration = _duration_seconds(raw.get("duration"))
        text = str(raw.get("text") or "").strip()
        shot = _positive_int(raw.get("shot_number"))
        if start is None or duration is None or duration <= 0 or not text:
            blockers.append(
                _finding(
                    "subtitles",
                    "invalid_subtitle_cue",
                    f"Subtitle cue {index} needs text, a valid start, and a positive duration.",
                    "Repair the cue timing and text.",
                    cue_index=index,
                )
            )
            continue
        cue = _Interval(start, start + duration, text, shot, raw)
        subtitles.append(cue)
        if cue.start < -TIMING_TOLERANCE_SECONDS or cue.end > total_duration + TIMING_TOLERANCE_SECONDS:
            blockers.append(
                _finding(
                    "subtitles",
                    "subtitle_outside_timeline",
                    f"Subtitle cue {index} extends outside the picture timeline.",
                    "Move or trim the cue inside the cut.",
                    cue_index=index,
                    start_seconds=round(cue.start, 3),
                    end_seconds=round(cue.end, 3),
                )
            )
        if shot is not None:
            clip = clip_by_shot.get(shot)
            if clip is None:
                blockers.append(
                    _finding(
                        "subtitles",
                        "subtitle_unknown_shot",
                        f"Subtitle cue {index} references absent shot {shot}.",
                        "Correct the shot reference or restore the clip.",
                        cue_index=index,
                        shot_number=shot,
                    )
                )
            elif (
                cue.start < clip.start - TIMING_TOLERANCE_SECONDS
                or cue.end > clip.end + TIMING_TOLERANCE_SECONDS
            ):
                blockers.append(
                    _finding(
                        "subtitles",
                        "subtitle_outside_shot",
                        f"Subtitle cue {index} is not contained by its referenced shot {shot}.",
                        "Retiming the cue or correcting shot_number will restore deterministic sync.",
                        cue_index=index,
                        shot_number=shot,
                        cue_start_seconds=round(cue.start, 3),
                        cue_end_seconds=round(cue.end, 3),
                        shot_start_seconds=round(clip.start, 3),
                        shot_end_seconds=round(clip.end, 3),
                    )
                )
        cps = _character_count(text) / duration
        if cps > SUBTITLE_WARNING_CHARACTERS_PER_SECOND:
            warnings.append(
                _finding(
                    "subtitles",
                    "subtitle_reading_rate_high",
                    f"Subtitle cue {index} runs at {cps:.1f} characters per second.",
                    "Shorten the text or lengthen its on-screen duration, then review legibility.",
                    cue_index=index,
                    characters_per_second=round(cps, 2),
                )
            )

    ordered = sorted(enumerate(subtitles, start=1), key=lambda item: item[1].start)
    prior_index: int | None = None
    prior: _Interval | None = None
    for cue_index, cue in ordered:
        if prior is not None and cue.start < prior.end - TIMING_TOLERANCE_SECONDS:
            blockers.append(
                _finding(
                    "subtitles",
                    "subtitle_overlap",
                    f"Subtitle cues {prior_index} and {cue_index} overlap.",
                    "Retiming the cues will avoid simultaneous captions.",
                    first_cue=prior_index,
                    second_cue=cue_index,
                    overlap_seconds=round(prior.end - cue.start, 3),
                )
            )
        if prior is None or cue.end > prior.end:
            prior_index, prior = cue_index, cue

    speech = [*audio.get("dialogue", []), *audio.get("narration", [])]
    reading_facts: list[dict[str, Any]] = []
    matched_subtitles: set[int] = set()
    for row in voice_lines:
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        shot = _positive_int(row.get("shot_number"))
        line_id = str(row.get("line_id") or "")
        matches = [
            (index, cue)
            for index, cue in enumerate(subtitles)
            if cue.shot_number == shot and _voice_text_matches(row, cue)
        ]
        cue = matches[0][1] if matches else None
        if matches:
            matched_subtitles.add(matches[0][0])
        else:
            blockers.append(
                _finding(
                    "subtitles",
                    "voice_line_missing_subtitle",
                    f"Voice line {line_id or '?'} has no matching subtitle in shot {shot or '?'}.",
                    "Add a timed subtitle cue with the canonical voice-line text.",
                    line_id=line_id,
                    shot_number=shot,
                )
            )
        clip = clip_by_shot.get(shot or -1)
        available = cue.duration if cue is not None else (clip.duration if clip else 0.0)
        estimated = _estimated_reading_seconds(text)
        reading_facts.append(
            {
                "line_id": line_id,
                "shot_number": shot,
                "text": text,
                "estimated_seconds": round(estimated, 3),
                "available_seconds": round(available, 3),
                "fits_estimate": available + TIMING_TOLERANCE_SECONDS >= estimated,
            }
        )
        if available and available + TIMING_TOLERANCE_SECONDS < estimated:
            warnings.append(
                _finding(
                    "dialogue",
                    "dialogue_reading_time_tight",
                    f"Voice line {line_id or '?'} estimates at {estimated:.2f}s but has {available:.2f}s.",
                    "Shorten the line, extend the cue/shot, or verify the actual performance remains intelligible.",
                    line_id=line_id,
                    shot_number=shot,
                    estimated_seconds=round(estimated, 3),
                    available_seconds=round(available, 3),
                )
            )

        matching_speech = [
            item
            for item in speech
            if item.shot_number == shot
            and _normalized_text(str((item.payload or {}).get("text") or ""))
            == _normalized_text(text)
        ]
        delivered_in_selected_clip = bool(
            clip
            and clip.native_audio
            and str(row.get("status") or "").strip().casefold()
            == "native_audio_accepted"
        )
        if (
            not matching_speech
            and not delivered_in_selected_clip
            and str(row.get("audio_asset") or "").strip()
        ):
            warnings.append(
                _finding(
                    "dialogue",
                    "voice_audio_not_mapped",
                    f"Voice line {line_id or '?'} has an asset but no matching edit audio layer.",
                    "Rebuild or update the edit plan so the selected voice asset reaches the mix.",
                    line_id=line_id,
                    shot_number=shot,
                )
            )
        elif (
            not matching_speech
            and not delivered_in_selected_clip
            and not str(row.get("audio_asset") or "").strip()
        ):
            warnings.append(
                _finding(
                    "dialogue",
                    "voice_audio_pending",
                    f"Voice line {line_id or '?'} has no selected audio asset yet.",
                    "Select or record the line before final mix review.",
                    line_id=line_id,
                    shot_number=shot,
                )
            )
        if cue is not None and matching_speech:
            layer = matching_speech[0]
            if (
                abs(cue.start - layer.start) > 0.25
                or cue.end < layer.end - 0.25
            ):
                blockers.append(
                    _finding(
                        "subtitles",
                        "subtitle_speech_window_mismatch",
                        f"Voice line {line_id or '?'} subtitle does not cover its mapped speech window.",
                        "Align the caption start and end with the dialogue/narration layer.",
                        line_id=line_id,
                        subtitle_start_seconds=round(cue.start, 3),
                        subtitle_end_seconds=round(cue.end, 3),
                        speech_start_seconds=round(layer.start, 3),
                        speech_end_seconds=round(layer.end, 3),
                    )
                )

    for index, cue in enumerate(subtitles):
        if index not in matched_subtitles and voice_lines:
            warnings.append(
                _finding(
                    "subtitles",
                    "subtitle_without_voice_source",
                    f"Subtitle cue {index + 1} does not match a canonical voice line.",
                    "Confirm it is an intentional non-dialogue caption or reconcile the canonical text.",
                    cue_index=index + 1,
                    shot_number=cue.shot_number,
                )
            )

    facts.extend(
        [
            _fact(
                "subtitles",
                "subtitle_summary",
                f"The canonical edit contains {len(subtitles)} timed subtitle cues.",
                cue_count=len(subtitles),
                non_overlapping=not any(
                    item["code"] == "subtitle_overlap" for item in blockers
                ),
                timeline_seconds=round(total_duration, 3),
            ),
            _fact(
                "dialogue",
                "dialogue_reading_time",
                f"Estimated reading time was calculated for {len(reading_facts)} voice lines.",
                method={
                    "words_per_minute": READING_WORDS_PER_MINUTE,
                    "characters_per_second": READING_CHARACTERS_PER_SECOND,
                    "minimum_seconds": 0.8,
                },
                lines=reading_facts,
            ),
        ]
    )
    return subtitles


def _ambience_checks(
    sound_cues: list[dict[str, str]],
    clips: list[_Clip],
    audio: dict[str, list[_Interval]],
    total_duration: float,
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    facts: list[dict[str, Any]],
) -> None:
    clip_by_shot = {clip.shot_number: clip for clip in clips}
    planned: list[_Interval] = []
    native_mapped: list[_Interval] = []
    planned_assets: set[str] = set()
    for row in sound_cues:
        if str(row.get("cue_type") or "").strip().casefold() != "ambience":
            continue
        status = str(row.get("status") or "").strip().casefold()
        if status in {"not_applicable", "omitted", "omitted_optional", "optional", "rejected"}:
            continue
        cue_id = str(row.get("cue_id") or "")
        shot = _positive_int(row.get("shot_number"))
        clip = clip_by_shot.get(shot or -1)
        if clip is None:
            blockers.append(
                _finding(
                    "ambience",
                    "ambience_unknown_shot",
                    f"Ambience cue {cue_id or '?'} references an absent shot.",
                    "Correct the cue's shot_number or restore the shot to the edit.",
                    cue_id=cue_id,
                    shot_number=shot,
                )
            )
            continue
        timing = str(row.get("timing") or "").strip()
        offset_match = _CUE_OFFSET.search(timing)
        sustain_match = _CUE_SUSTAIN.search(timing)
        if "at" in timing.casefold() and offset_match is None:
            blockers.append(
                _finding(
                    "ambience",
                    "invalid_ambience_timing",
                    f"Ambience cue {cue_id or '?'} has an invalid offset.",
                    "Use `at Xs within shot` with an optional `sustain Ys` duration.",
                    cue_id=cue_id,
                    timing=timing,
                )
            )
            continue
        if "sustain" in timing.casefold() and sustain_match is None:
            blockers.append(
                _finding(
                    "ambience",
                    "invalid_ambience_timing",
                    f"Ambience cue {cue_id or '?'} has an invalid sustain duration.",
                    "Use a positive `sustain Ys` duration.",
                    cue_id=cue_id,
                    timing=timing,
                )
            )
            continue
        offset = float(offset_match.group(1)) if offset_match else 0.0
        duration = (
            float(sustain_match.group(1))
            if sustain_match
            else max(0.0, clip.duration - offset)
        )
        start = clip.start + offset
        end = start + duration
        if duration <= 0 or start >= total_duration or end > total_duration + TIMING_TOLERANCE_SECONDS:
            blockers.append(
                _finding(
                    "ambience",
                    "ambience_outside_timeline",
                    f"Ambience cue {cue_id or '?'} extends outside the picture timeline.",
                    "Trim the sustain or move the cue inside the cut.",
                    cue_id=cue_id,
                    start_seconds=round(start, 3),
                    end_seconds=round(end, 3),
                )
            )
        planned.append(
            _Interval(max(0.0, start), min(total_duration, end), cue_id, shot, row)
        )
        if status == "native_audio_accepted" and clip.native_audio:
            native_mapped.append(
                _Interval(max(0.0, start), min(total_duration, end), cue_id, shot, row)
            )
        asset = str(row.get("audio_asset") or "").strip().replace("\\", "/")
        if asset:
            planned_assets.add(asset)

    mapped = [*audio.get("ambience", []), *native_mapped]
    mapped_assets = {item.label.replace("\\", "/") for item in mapped}
    missing_mappings = sorted(planned_assets - mapped_assets)
    if missing_mappings:
        warnings.append(
            _finding(
                "ambience",
                "ambience_asset_not_mapped",
                "Selected ambience assets are absent from the canonical edit mix.",
                "Rebuild the edit plan or map the selected ambience layers before rendering.",
                assets=missing_mappings,
            )
        )

    required = [
        _Interval(clip.start, clip.end, f"shot {clip.shot_number}", clip.shot_number)
        for clip in clips
        if not clip.intentionally_silent
    ]
    planned_gaps = _coverage_gaps(required, planned)
    mapped_gaps = _coverage_gaps(required, mapped)
    if planned_gaps:
        warnings.append(
            _finding(
                "ambience",
                "ambience_plan_gap",
                "The sound plan leaves non-silent picture time without ambience coverage.",
                "Add ambience, or mark the affected shots intentionally silent after listening review.",
                gaps=_ranges(planned_gaps),
            )
        )
    if mapped_gaps:
        warnings.append(
            _finding(
                "ambience",
                "ambience_mix_gap",
                "The edit mix leaves non-silent picture time without mapped ambience.",
                "Map selected ambience assets across these ranges, or approve intentional silence.",
                gaps=_ranges(mapped_gaps),
            )
        )

    required_seconds = sum(item.duration for item in _merge_intervals(required))
    planned_seconds = _covered_seconds(required, planned)
    mapped_seconds = _covered_seconds(required, mapped)
    facts.append(
        _fact(
            "ambience",
            "ambience_coverage",
            "Ambience coverage is measured only across shots not marked intentionally silent.",
            required_seconds=round(required_seconds, 3),
            planned_seconds=round(planned_seconds, 3),
            mapped_seconds=round(mapped_seconds, 3),
            planned_percent=round(100 * planned_seconds / required_seconds, 1)
            if required_seconds
            else 100.0,
            mapped_percent=round(100 * mapped_seconds / required_seconds, 1)
            if required_seconds
            else 100.0,
            planned_cue_count=len(planned),
            mapped_layer_count=len(mapped),
            native_mapped_cue_count=len(native_mapped),
            intentionally_silent_shots=[
                clip.shot_number for clip in clips if clip.intentionally_silent
            ],
        )
    )


def _load_render_report(
    root: Path,
    requested: str | Path | None,
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None]:
    selected: Path | None = None
    if requested is not None:
        raw = Path(requested)
        if raw.is_absolute():
            raise ValueError("render_report must be a project-relative path")
        selected = _project_file(root, raw.as_posix(), require_exists=False)
        if not selected.is_file():
            blockers.append(
                _finding(
                    "render",
                    "render_report_missing_file",
                    f"Requested renderer report is missing: {raw.as_posix()}.",
                    "Render the current edit or select an existing project-local report.",
                    path=raw.as_posix(),
                )
            )
            return raw.as_posix(), None
    else:
        exports = _project_file(root, "assets/exports", require_exists=False)
        candidates: list[Path] = []
        if exports.is_dir():
            for candidate in exports.glob("*.render.json"):
                try:
                    safe = _project_file(
                        root,
                        candidate.relative_to(root).as_posix(),
                        require_exists=False,
                    )
                except ValueError:
                    blockers.append(
                        _finding(
                            "render",
                            "unsafe_render_report_path",
                            "A renderer report symlink resolves outside the project.",
                            "Remove the unsafe link and keep reports under assets/exports.",
                            path=candidate.relative_to(root).as_posix(),
                        )
                    )
                    continue
                if safe.is_file():
                    candidates.append(safe)
        if candidates:
            selected = sorted(candidates, key=lambda item: item.name.casefold())[-1]
        else:
            warnings.append(
                _finding(
                    "render",
                    "render_report_missing",
                    "No project-local render report is available for output and loudness QA.",
                    "Render the current edit, then rerun sequence QA against its *.render.json report.",
                )
            )
            return None, None

    relative = selected.relative_to(root).as_posix()
    try:
        value = json.loads(selected.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        blockers.append(
            _finding(
                "render",
                "invalid_render_report",
                f"Cannot read renderer report {relative}: {error}",
                "Re-render the current edit to produce a valid report.",
                path=relative,
            )
        )
        return relative, None
    if not isinstance(value, dict):
        blockers.append(
            _finding(
                "render",
                "invalid_render_report",
                f"Renderer report {relative} is not a JSON object.",
                "Re-render the current edit to produce a valid report.",
                path=relative,
            )
        )
        return relative, None
    return relative, value


def _render_checks(
    root: Path,
    report_path: str | None,
    report: dict[str, Any] | None,
    edit_plan: dict[str, Any],
    clips: list[_Clip],
    total_duration: float,
    has_subtitles: bool,
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    facts: list[dict[str, Any]],
) -> bool:
    if report is None:
        return False
    current = True
    if report.get("status") != "complete":
        current = False
        blockers.append(
            _finding(
                "render",
                "render_incomplete",
                "The selected renderer report is not complete.",
                "Finish or rerun the render before output approval.",
                status=report.get("status"),
            )
        )
    identity = report.get("input_identity") if isinstance(report.get("input_identity"), dict) else {}
    expected_edit_hash = str(identity.get("edit_plan_sha256") or "").lower()
    actual_edit_hash = render_input_plan_sha256(edit_plan)
    reported_clips_identity = identity.get("clips", [])
    current_clip_identity = [
        {"path": clip.relative_path, "sha256": _file_sha256(clip.path)}
        for clip in clips
    ]
    reported_audio_identity = identity.get("external_audio", [])
    reported_render_settings = identity.get("render_settings", {})
    reported_render_settings_sha256 = str(identity.get("render_settings_sha256") or "").lower()
    try:
        current_render_settings = render_settings_for_project(root)
        current_render_settings_identity = render_settings_identity(current_render_settings)
        current_render_settings_sha256 = render_settings_sha256(current_render_settings)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        current_render_settings_identity = {}
        current_render_settings_sha256 = ""
    current_audio_identity: list[dict[str, str]] = []
    raw_audio = edit_plan.get("audio", {})
    if isinstance(raw_audio, dict):
        for items in raw_audio.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                relative = str(item.get("asset") or "").strip().replace("\\", "/")
                if not relative:
                    continue
                try:
                    path = _project_file(root, relative, require_exists=False)
                except ValueError:
                    current_audio_identity.append({"path": relative, "sha256": ""})
                else:
                    current_audio_identity.append({"path": relative, "sha256": _file_sha256(path)})
    if (
        int(report.get("version") or 0) < 3
        or expected_edit_hash != actual_edit_hash
        or reported_clips_identity != current_clip_identity
        or reported_audio_identity != current_audio_identity
        or reported_render_settings != current_render_settings_identity
        or reported_render_settings_sha256 != current_render_settings_sha256
    ):
        current = False
        blockers.append(
            _finding(
                "render",
                "render_input_identity_stale",
                "The renderer report is not hash-bound to the current edit plan, source bytes, and post-processing policy.",
                "Render the current edit again before approving output QA.",
                report_path=report_path,
                report_edit_plan_sha256=expected_edit_hash,
                current_edit_plan_sha256=actual_edit_hash,
                report_render_settings_sha256=reported_render_settings_sha256,
                current_render_settings_sha256=current_render_settings_sha256,
            )
        )
    timeline = report.get("timeline") if isinstance(report.get("timeline"), dict) else {}
    reported_duration = _number(timeline.get("planned_duration_seconds"))
    reported_clips = _positive_int(timeline.get("clip_count"))
    if (
        reported_duration is None
        or abs(reported_duration - total_duration) > TIMING_TOLERANCE_SECONDS
        or reported_clips != len(clips)
    ):
        current = False
        blockers.append(
            _finding(
                "render",
                "render_report_stale",
                "The renderer report does not match the current canonical edit timeline.",
                "Render the current edit again before approving output QA.",
                report_path=report_path,
                report_clip_count=reported_clips,
                current_clip_count=len(clips),
                report_duration_seconds=reported_duration,
                current_duration_seconds=round(total_duration, 3),
            )
        )

    output_relative = str(report.get("output") or "").strip().replace("\\", "/")
    output: Path | None = None
    if not output_relative:
        blockers.append(
            _finding(
                "output",
                "render_output_path_missing",
                "The renderer report does not identify its output file.",
                "Re-render to a project-local export.",
            )
        )
    else:
        try:
            output = _project_file(root, output_relative, require_exists=False)
        except ValueError:
            blockers.append(
                _finding(
                    "output",
                    "unsafe_render_output_path",
                    "The renderer report points outside the project.",
                    "Render to assets/exports and regenerate the report.",
                    path=output_relative,
                )
            )
        if output is not None and (not output.is_file() or output.stat().st_size <= 0):
            blockers.append(
                _finding(
                    "output",
                    "render_output_missing",
                    "The reported render output is missing or empty.",
                    "Re-render the current edit to a non-empty project-local file.",
                    path=output_relative,
                )
            )
        elif output is not None:
            actual_output_hash = _file_sha256(output)
            report_output_hash = str(report.get("output_sha256") or "").lower()
            manifest = _load_required_json(root, "asset_manifest.json", [])
            selected_exports = [
                item
                for item in manifest.get("candidates", [])
                if isinstance(item, dict)
                and item.get("asset_type") == "export"
                and item.get("status") == "selected"
            ]
            exact_selected = [
                item
                for item in selected_exports
                if str(item.get("path") or "").replace("\\", "/") == output_relative
                and str((item.get("media") or {}).get("sha256") or "").lower()
                == actual_output_hash
            ]
            if report_output_hash != actual_output_hash or len(exact_selected) != 1:
                current = False
                blockers.append(
                    _finding(
                        "output",
                        "render_output_identity_mismatch",
                        "The report output is not the exact hash-matching selected export.",
                        "Select the rendered export and rerun QA before human review.",
                        path=output_relative,
                        report_sha256=report_output_hash,
                        actual_sha256=actual_output_hash,
                    )
                )

    settings = report.get("settings") if isinstance(report.get("settings"), dict) else {}
    probe = report.get("output_probe") if isinstance(report.get("output_probe"), dict) else {}
    if not probe.get("probe_available"):
        warnings.append(
            _finding(
                "output",
                "output_probe_unavailable",
                "The render output was not stream-probed.",
                "Run output QA with FFprobe available before delivery.",
            )
        )
    else:
        if not probe.get("has_video"):
            blockers.append(
                _finding(
                    "output",
                    "output_video_missing",
                    "The render output has no verified video stream.",
                    "Re-render and verify the video mapping.",
                )
            )
        if not probe.get("has_audio"):
            blockers.append(
                _finding(
                    "output",
                    "output_audio_missing",
                    "The render output has no verified audio stream, including deterministic silence.",
                    "Re-render and verify the audio mapping.",
                )
            )
        width = _positive_int(settings.get("width"))
        height = _positive_int(settings.get("height"))
        if width and height and (
            _positive_int(probe.get("width")) != width
            or _positive_int(probe.get("height")) != height
        ):
            blockers.append(
                _finding(
                    "output",
                    "output_dimensions_mismatch",
                    "The probed render dimensions differ from the requested settings.",
                    "Re-render with the intended delivery dimensions.",
                    expected=f"{width}x{height}",
                    actual=f"{probe.get('width')}x{probe.get('height')}",
                )
            )
        actual_duration = _number(probe.get("duration_seconds"))
        frame_rate = _positive_int(settings.get("frame_rate")) or 24
        tolerance = max(0.15, 2 / frame_rate)
        if actual_duration is None:
            warnings.append(
                _finding(
                    "output",
                    "output_duration_unverified",
                    "The output probe has no duration measurement.",
                    "Probe the final export and compare it with the canonical timeline.",
                )
            )
        elif abs(actual_duration - total_duration) > tolerance:
            blockers.append(
                _finding(
                    "output",
                    "output_duration_mismatch",
                    "The probed output duration differs from the canonical timeline.",
                    "Re-render the current edit and check encoder duration handling.",
                    planned_seconds=round(total_duration, 3),
                    actual_seconds=round(actual_duration, 3),
                    tolerance_seconds=round(tolerance, 3),
                )
            )
        if str(probe.get("video_codec") or "").casefold() not in {"h264", "avc1"}:
            warnings.append(
                _finding(
                    "output",
                    "unexpected_video_codec",
                    "The probed output is not verified as H.264 video.",
                    "Confirm the delivery codec or re-render with the standard H.264 policy.",
                    codec=probe.get("video_codec"),
                )
            )
        if str(probe.get("audio_codec") or "").casefold() != "aac":
            warnings.append(
                _finding(
                    "output",
                    "unexpected_audio_codec",
                    "The probed output is not verified as AAC audio.",
                    "Confirm the delivery codec or re-render with the standard AAC policy.",
                    codec=probe.get("audio_codec"),
                )
            )
        sample_rate = _positive_int(probe.get("audio_sample_rate"))
        if sample_rate is not None and sample_rate != 48000:
            warnings.append(
                _finding(
                    "output",
                    "unexpected_audio_sample_rate",
                    f"The output audio sample rate is {sample_rate} Hz, not 48000 Hz.",
                    "Resample the delivery export to 48 kHz.",
                    sample_rate=sample_rate,
                )
            )

    subtitle_report = (
        report.get("subtitles") if isinstance(report.get("subtitles"), dict) else {}
    )
    if has_subtitles:
        mode = str(subtitle_report.get("requested_mode") or "none")
        if mode == "none":
            warnings.append(
                _finding(
                    "subtitles",
                    "render_omits_subtitles",
                    "The current render requested no subtitle output despite canonical cues.",
                    "Render a sidecar or burn-in version before accessibility review.",
                )
            )
        elif mode == "sidecar":
            sidecar = str(subtitle_report.get("sidecar") or "").replace("\\", "/")
            try:
                sidecar_path = _project_file(root, sidecar, require_exists=False)
            except ValueError:
                sidecar_path = None
            if sidecar_path is None or not sidecar_path.is_file() or sidecar_path.stat().st_size <= 0:
                blockers.append(
                    _finding(
                        "subtitles",
                        "subtitle_sidecar_missing",
                        "The renderer report's subtitle sidecar is missing, empty, or unsafe.",
                        "Regenerate the sidecar beside the current export.",
                        path=sidecar,
                    )
                )
        elif mode == "burn_in" and not subtitle_report.get("burned_in"):
            blockers.append(
                _finding(
                    "subtitles",
                    "subtitle_burn_in_missing",
                    "Subtitle burn-in was requested but not applied.",
                    "Fix the subtitle filter or deliver a verified sidecar instead.",
                )
            )

    audio_report = report.get("audio") if isinstance(report.get("audio"), dict) else {}
    normalization = (
        audio_report.get("normalization")
        if isinstance(audio_report.get("normalization"), dict)
        else {}
    )
    if normalization.get("filter") == "loudnorm":
        facts.append(
            _fact(
                "loudness",
                "loudness_target_configured",
                "The render applied single-pass rough-cut loudness normalization.",
                integrated_loudness_lufs=normalization.get("integrated_loudness_lufs"),
                true_peak_db=normalization.get("true_peak_db"),
                loudness_range_lu=normalization.get("loudness_range_lu"),
                mode=normalization.get("mode"),
            )
        )
    else:
        warnings.append(
            _finding(
                "loudness",
                "loudness_normalization_not_applied",
                "The renderer report does not show loudnorm on an audible final mix.",
                "Confirm intentional silence or render with normalization before final loudness review.",
                normalization=normalization,
            )
        )

    loudness_measurement = (
        audio_report.get("loudness_measurement")
        if isinstance(audio_report.get("loudness_measurement"), dict)
        else {}
    )
    measurement_status = str(loudness_measurement.get("status") or "").strip().casefold()
    explicit_non_numeric_result = measurement_status in {"no_audio", "silent"}
    if measurement_status == "measured":
        measured_lufs = _number(loudness_measurement.get("integrated_loudness_lufs"))
        measured_peak = _number(loudness_measurement.get("true_peak_db"))
    elif explicit_non_numeric_result:
        measured_lufs = None
        measured_peak = None
        facts.append(
            _fact(
                "loudness",
                (
                    "loudness_no_audio_result"
                    if measurement_status == "no_audio"
                    else "loudness_output_silent"
                ),
                (
                    "The post-render loudness scan found no audio stream."
                    if measurement_status == "no_audio"
                    else "The post-render loudness scan measured digital silence."
                ),
                status=measurement_status,
                method=loudness_measurement.get("method"),
            )
        )
    else:
        # Report v1 fixtures and imported historical reports may carry measured
        # values in the output probe. Keep accepting that shape while preferring
        # the dedicated post-render measurement for new renders.
        measured_lufs = _number(
            probe.get("integrated_loudness_lufs", probe.get("measured_loudness_lufs"))
        )
        measured_peak = _number(
            probe.get("true_peak_db", probe.get("measured_true_peak_db"))
        )
    if explicit_non_numeric_result:
        pass
    elif measured_lufs is None or measured_peak is None:
        warnings.append(
            _finding(
                "loudness",
                "loudness_measurement_missing",
                "The report records a loudness target, not measured output LUFS and true peak.",
                "Run a final loudness scan (preferably two-pass) and listen for intelligibility before delivery.",
            )
        )
    else:
        target_lufs = _number(normalization.get("integrated_loudness_lufs"))
        target_peak = _number(normalization.get("true_peak_db"))
        facts.append(
            _fact(
                "loudness",
                "loudness_output_measurement",
                "Measured output loudness is available for objective comparison.",
                integrated_loudness_lufs=measured_lufs,
                true_peak_db=measured_peak,
                method=loudness_measurement.get("method"),
            )
        )
        if target_lufs is not None and abs(measured_lufs - target_lufs) > 1.0:
            blockers.append(
                _finding(
                    "loudness",
                    "loudness_target_missed",
                    "Measured integrated loudness is more than 1 LU from the configured target.",
                    "Normalize again using measured/two-pass loudness values.",
                    target_lufs=target_lufs,
                    measured_lufs=measured_lufs,
                )
            )
        if target_peak is not None and measured_peak > target_peak + 0.1:
            blockers.append(
                _finding(
                    "loudness",
                    "true_peak_target_exceeded",
                    "Measured true peak exceeds the configured ceiling.",
                    "Lower or limit the mix and remeasure the delivery output.",
                    target_db=target_peak,
                    measured_db=measured_peak,
                )
            )

    for message in report.get("warnings", []) if isinstance(report.get("warnings"), list) else []:
        warnings.append(
            _finding(
                "render",
                "renderer_warning",
                str(message),
                "Resolve or explicitly accept this renderer warning after playback review.",
            )
        )

    facts.append(
        _fact(
            "output",
            "render_output_summary",
            "A project-local renderer report was inspected against the current edit.",
            report_path=report_path,
            output_path=output_relative,
            report_matches_edit=current,
            settings=settings,
            probe=probe,
        )
    )
    return current


def _ducking_checks(
    audio: dict[str, list[_Interval]],
    report: dict[str, Any] | None,
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    facts: list[dict[str, Any]],
) -> None:
    music = audio.get("music", [])
    speech = [*audio.get("dialogue", []), *audio.get("narration", [])]
    overlapping_music = {
        index
        for index, layer in enumerate(music)
        if any(_overlap(layer, voice) for voice in speech)
    }
    required = bool(overlapping_music)
    ducking: dict[str, Any] = {}
    if report is not None:
        audio_report = report.get("audio") if isinstance(report.get("audio"), dict) else {}
        ducking = (
            audio_report.get("music_ducking")
            if isinstance(audio_report.get("music_ducking"), dict)
            else {}
        )
    if required and report is None:
        warnings.append(
            _finding(
                "audio_balance",
                "music_ducking_unverified",
                "Mapped music overlaps mapped speech, but no current render report verifies ducking.",
                "Render the current edit and confirm the deterministic speech-triggered envelope was applied.",
                overlapping_music_layers=len(overlapping_music),
            )
        )
    elif required and (
        not ducking.get("applied")
        or (_positive_int(ducking.get("ducked_music_layer_count")) or 0)
        < len(overlapping_music)
    ):
        blockers.append(
            _finding(
                "audio_balance",
                "music_ducking_not_applied",
                "The current render does not duck every music layer that overlaps speech.",
                "Re-render with the deterministic music-ducking envelope before mix approval.",
                overlapping_music_layers=len(overlapping_music),
                report=ducking,
            )
        )
    elif not required and ducking.get("applied"):
        warnings.append(
            _finding(
                "audio_balance",
                "unexpected_music_ducking",
                "The report says music ducking was applied, but the current edit has no music/speech overlap.",
                "Confirm the report belongs to this edit and inspect audio timing.",
            )
        )
    facts.append(
        _fact(
            "audio_balance",
            "music_speech_ducking",
            (
                "Music/speech overlap requires deterministic ducking."
                if required
                else "The canonical edit has no mapped music/speech overlap requiring ducking."
            ),
            music_layer_count=len(music),
            speech_layer_count=len(speech),
            overlapping_music_layer_count=len(overlapping_music),
            ducking_required=required,
            render_verified=bool(report is not None and (not required or ducking.get("applied"))),
            renderer_policy="external dialogue and narration trigger a music volume envelope",
        )
    )


def _human_review_items() -> list[dict[str, Any]]:
    return [
        _finding(
            "pacing",
            "human_pacing_review_required",
            "Runtime metrics cannot determine whether story beats, holds, and cuts feel right.",
            "Watch the complete sequence at normal speed and approve or revise its rhythm.",
        ),
        _finding(
            "transitions",
            "human_transition_review_required",
            "A supported hard cut can still feel abrupt or mistimed.",
            "Review every cut in motion, including action and eyeline continuity.",
        ),
        _finding(
            "subtitles",
            "human_subtitle_review_required",
            "Timing math cannot verify placement, contrast, line breaks, or real reading comfort.",
            "Watch the captioned output and approve legibility and sync by ear.",
        ),
        _finding(
            "audio_balance",
            "human_mix_review_required",
            "Automation cannot judge dialogue intelligibility, ambience character, music taste, or perceptual balance.",
            "Listen on speakers and headphones and approve the full mix without clipping or masking.",
        ),
        _finding(
            "output",
            "human_output_review_required",
            "Stream probes cannot reveal visual artifacts, frozen mistakes, glitches, or creative continuity failures.",
            "Watch the exported file from start to finish before delivery approval.",
        ),
    ]


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _project_file(root: Path, relative: str, *, require_exists: bool = True) -> Path:
    raw = Path(str(relative).replace("\\", "/"))
    if raw.is_absolute() or not str(relative).strip():
        raise ValueError(f"Project path must be non-empty and relative: {relative!r}")
    target = (root / raw).resolve(strict=False)
    try:
        target.relative_to(root)
    except ValueError as error:
        raise ValueError(f"Project path escapes the project: {relative!r}") from error
    if require_exists and not target.exists():
        raise FileNotFoundError(target)
    return target


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(str(value))
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _duration_seconds(value: object) -> float | None:
    number = _number(value)
    if number is not None:
        return number
    match = _SECONDS.fullmatch(str(value or "").strip())
    return float(match.group(1)) if match else None


def _timestamp_seconds(value: object) -> float | None:
    match = _TIMESTAMP.fullmatch(str(value or "").strip())
    if not match:
        return None
    hours, minutes, seconds = (int(match.group(index)) for index in range(1, 4))
    if minutes >= 60 or seconds >= 60:
        return None
    milliseconds = (match.group(4) or "0").ljust(3, "0")
    return hours * 3600 + minutes * 60 + seconds + int(milliseconds) / 1000


def _time_value(value: object) -> float | None:
    timestamp = _timestamp_seconds(value)
    return timestamp if timestamp is not None else _duration_seconds(value)


def _estimated_reading_seconds(text: str) -> float:
    words = len(re.findall(r"\b[\w']+\b", text, flags=re.UNICODE))
    characters = _character_count(text)
    return max(
        0.8,
        words / (READING_WORDS_PER_MINUTE / 60),
        characters / READING_CHARACTERS_PER_SECOND,
    )


def _character_count(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _normalized_text(text: str) -> str:
    return " ".join(re.findall(r"[\w']+", text.casefold(), flags=re.UNICODE))


def _voice_text_matches(row: dict[str, str], cue: _Interval) -> bool:
    voice = _normalized_text(row.get("text", ""))
    caption = _normalized_text(cue.label)
    speaker = _normalized_text(row.get("speaker", ""))
    return caption == voice or bool(speaker and caption == f"{speaker} {voice}")


def _overlap(first: _Interval, second: _Interval) -> bool:
    return first.start < second.end and first.end > second.start


def _merge_intervals(items: list[_Interval]) -> list[_Interval]:
    ordered = sorted((item for item in items if item.duration > 0), key=lambda item: item.start)
    merged: list[_Interval] = []
    for item in ordered:
        if merged and item.start <= merged[-1].end + 1e-9:
            merged[-1] = _Interval(merged[-1].start, max(merged[-1].end, item.end))
        else:
            merged.append(_Interval(item.start, item.end))
    return merged


def _coverage_gaps(required: list[_Interval], coverage: list[_Interval]) -> list[_Interval]:
    gaps: list[_Interval] = []
    covered = _merge_intervals(coverage)
    for needed in _merge_intervals(required):
        cursor = needed.start
        for item in covered:
            if item.end <= cursor or item.start >= needed.end:
                continue
            if item.start > cursor:
                gaps.append(_Interval(cursor, min(item.start, needed.end)))
            cursor = max(cursor, min(item.end, needed.end))
            if cursor >= needed.end:
                break
        if cursor < needed.end:
            gaps.append(_Interval(cursor, needed.end))
    return [item for item in gaps if item.duration > TIMING_TOLERANCE_SECONDS]


def _covered_seconds(required: list[_Interval], coverage: list[_Interval]) -> float:
    return sum(item.duration for item in _merge_intervals(required)) - sum(
        item.duration for item in _coverage_gaps(required, coverage)
    )


def _ranges(items: list[_Interval]) -> list[dict[str, float]]:
    return [
        {"start_seconds": round(item.start, 3), "end_seconds": round(item.end, 3)}
        for item in items
    ]


def _finding(
    category: str,
    code: str,
    message: str,
    action: str,
    **evidence: Any,
) -> dict[str, Any]:
    return {
        "category": category,
        "code": code,
        "message": message,
        "action": action,
        "evidence": evidence,
    }


def _fact(category: str, code: str, message: str, **evidence: Any) -> dict[str, Any]:
    return {
        "category": category,
        "code": code,
        "message": message,
        "evidence": evidence,
    }


def _deduplicate(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        key = json.dumps(
            [item.get("category"), item.get("code"), item.get("evidence")],
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
