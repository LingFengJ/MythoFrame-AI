"""Frame-exact picture edits and independent, measured native dialogue lanes.

This finishing contract validates media provenance and timing. It never turns
an automatic technical pass into creative acceptance or platform approval.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class EditorialIssue:
    severity: str
    code: str
    item: str
    detail: str


def confined_media(project: Path, relative: str) -> Path:
    root = project.resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"Editorial source is missing or outside project: {relative}")
    return path


def speech_trim_bounds(words: list[dict[str, Any]], fps: int = 24,
                       lead: float = .24, tail: float = .18) -> tuple[int, int]:
    """Propose bounds around observed words; editorial acceptance is separate."""
    import math
    if not words or fps < 1:
        raise ValueError("Measured words and a positive frame rate are required")
    first = min(float(word['start']) for word in words)
    last = max(float(word['end']) for word in words)
    if first < 0 or last <= first:
        raise ValueError("Invalid measured speech interval")
    return max(0, math.floor((first-lead)*fps)), math.ceil((last+tail)*fps)


def evaluate_editorial_plan(project: Path, plan: Mapping[str, Any]) -> dict[str, Any]:
    """Validate frozen sources, picture ranges, speech retention and J/L cuts."""
    fps = int(plan.get('fps', 24))
    if not 1 <= fps <= 120:
        raise ValueError("Unsupported editorial frame rate")
    sources = plan.get('sources', {})
    if not isinstance(sources, dict) or not sources:
        raise ValueError("An editorial plan needs frozen media sources")
    issues: list[EditorialIssue] = []
    for key, spec in sources.items():
        path = confined_media(project, spec['path'])
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != spec.get('sha256'):
            issues.append(EditorialIssue('error', 'source_changed', key, 'Selected media hash differs from reviewed source'))
        if type(spec.get('frames')) is not int or spec['frames'] < 1:
            raise ValueError(f"Source {key} needs a measured positive frame count")
    picture = plan.get('picture', [])
    if not picture:
        raise ValueError("An editorial plan needs picture segments")
    cursor = 0
    spans = []
    labels = set()
    for index, segment in enumerate(picture):
        source = segment.get('source')
        first, end = segment.get('in_frame'), segment.get('out_frame')
        label = str(segment.get('id', index))
        if label in labels:
            raise ValueError(f"Picture IDs must be unique: {label}")
        labels.add(label)
        if source not in sources or type(first) is not int or type(end) is not int or not 0 <= first < end <= sources[source]['frames']:
            raise ValueError(f"Invalid picture range: {label}")
        length = end-first
        if not segment.get('cut_reason'):
            issues.append(EditorialIssue('warning', 'unmotivated_cut', label, 'Describe the action, evidence or reaction that motivates this cut'))
        spans.append({'id':label, 'source':source, 'start_frame':cursor,
                      'end_frame':cursor+length, 'in_frame':first, 'out_frame':end})
        cursor += length
    body_frames = cursor
    endcard = int(plan.get('endcard_frames', 0))
    if endcard < 0:
        raise ValueError("End-card duration cannot be negative")
    total = body_frames+endcard
    speech_intervals = []
    for index, track in enumerate(plan.get('native_audio', [])):
        source = track.get('source'); label = str(track.get('id',index))
        start = track.get('start_frame')
        pieces = track.get('ranges', [])
        if source not in sources or type(start) is not int or start < 0 or not pieces:
            raise ValueError(f"Invalid native-audio lane: {label}")
        audio_length = 0
        for first, end in pieces:
            if type(first) is not int or type(end) is not int or not 0 <= first < end <= sources[source]['frames']:
                raise ValueError(f"Audio exceeds selected source: {label}")
            audio_length += end-first
        if start+audio_length > total:
            issues.append(EditorialIssue('error','audio_outside_timeline',label,'Native audio exceeds output duration'))
        for word in track.get('measured_words', []):
            a, b = float(word['start'])*fps, float(word['end'])*fps
            if not any(first <= a+.05*fps and end >= b-.05*fps for first,end in pieces):
                issues.append(EditorialIssue('error','speech_amputated',label,
                                             f"Cut removes measured word: {word.get('word','?')}"))
            preceding = 0
            for first, end in pieces:
                if first <= a+.05*fps and end >= b-.05*fps:
                    speech_intervals.append((start+preceding+max(0,a-first),
                                             start+preceding+min(end-first,b-first),label))
                    break
                preceding += end-first
        bound = track.get('picture_id')
        if bound:
            span = next((s for s in spans if s['id']==bound), None)
            if span is None:
                raise ValueError(f"Unknown picture binding: {bound}")
            delta = start-span['start_frame']
            if delta and not track.get('offset_reason'):
                issues.append(EditorialIssue('error','unexplained_sound_bridge',label,'J/L cut needs an explicit reason'))
            if track.get('visible_speaker') and delta:
                issues.append(EditorialIssue('error','visible_lip_sync_offset',label,'Keep visible speech aligned; use a deliberate offscreen insert instead'))
        for visible_id in track.get('visible_bindings', []):
            span = next((s for s in spans if s['id']==visible_id),None)
            if span is None or span['source'] != source:
                raise ValueError(f"Visible speech needs its own source picture: {visible_id}")
            preceding = 0
            aligned = False
            for first,end in pieces:
                if first <= span['in_frame'] < end:
                    aligned = (span['out_frame'] <= end and
                               span['start_frame']==start+preceding+span['in_frame']-first)
                    break
                preceding += end-first
            if not aligned:
                issues.append(EditorialIssue('error','visible_lip_sync_offset',visible_id,'Picture and native word timing are shifted at a visible speaking face'))
    for index, (a,b,label) in enumerate(speech_intervals):
        for c,d,other in speech_intervals[index+1:]:
            if label != other and min(b,d)-max(a,c) > .05*fps:
                issues.append(EditorialIssue('error','overlapping_dialogue',label,
                                             f'Measured speech overlaps {other}; revise the sound bridge'))
    durations = [(s['end_frame']-s['start_frame'])/fps for s in spans]
    if len(durations)>=6 and max(durations)-min(durations)<.15:
        issues.append(EditorialIssue('warning','uniform_clip_grid','picture','Provider clip length is dominating editorial rhythm'))
    return {'version':1,'fps':fps,'body_frames':body_frames,'total_frames':total,
            'duration_seconds':total/fps,'picture_spans':spans,
            'technical_pass':not any(i.severity=='error' for i in issues),
            'issues':[vars(i) for i in issues], 'creative_acceptance':False,
            'human_listening_verified':False, 'platform_approved':False}


def scoped_motion_contract(visible_subject: str, action: str, endpoint: str,
                           offscreen_speaker: str = '') -> str:
    """Keep unseen cast/costume descriptions out of environment/prop prompts."""
    if not all(value.strip() for value in (visible_subject, action, endpoint)):
        raise ValueError("Visible subject, single action and observed endpoint are required")
    result = (f"Locked source composition. Visible in this shot ONLY: {visible_subject.strip()}. "
              f"One action: {action.strip()}. End state: {endpoint.strip()}. "
              "Preserve source geometry and style. Do not introduce unseen cast, a second figure, duplicate objects or a new viewpoint.")
    if offscreen_speaker:
        result += f" Audio-only speaker: {offscreen_speaker.strip()}; no visible speaking person is added."
    return result
