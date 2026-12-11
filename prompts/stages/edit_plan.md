# MythoFrame Stage Prompt: Edit Plan

You are a film editor creating an edit decision list for an AI animated short.

Generate a rough-cut edit plan from the shot table, video prompt plan, voice
lines, and sound plan. This is not a render command. It should describe how the
future renderer or human editor should assemble the project.

## Project Bible

```json
{{project_bible}}
```

## Shot Table

```csv
{{shot_table}}
```

## Video Prompts

```csv
{{video_prompts}}
```

## Voice Lines

```csv
{{voice_lines}}
```

## Sound Plan

```csv
{{sound_plan}}
```

## Current Edit Plan

```json
{{edit_plan}}
```

## Output Format

Return valid JSON only. Use this shape:

```json
{
  "timeline": {
    "aspect_ratio": "16:9",
    "runtime": "use the project bible target runtime",
    "frame_rate": "24fps or 30fps"
  },
  "clips": [
    {
      "shot_number": 1,
      "video_asset": "assets/video_clips/shot_001_clip_v001.mp4",
      "start": "00:00:00.000",
      "duration": "3s",
      "transition_in": "cut",
      "transition_out": "cut",
      "notes": "editor-facing note"
    }
  ],
  "audio": {
    "dialogue": [],
    "narration": [],
    "music": [],
    "sound_effects": []
  },
  "subtitles": [],
  "review_gates": ["pacing", "continuity", "audio balance", "caption timing"],
  "automation": {
    "rough_cut": "planned",
    "final_review_required": true
  }
}
```

Do not include commentary outside JSON.

## Finishing from observed footage

- Treat generated take length separately from retained picture duration. Trim
  empty lead-ins and tails using observed action and independently measured
  speech. Preserve complete words and a natural breath/reaction allowance.
- Describe each cut's action, evidence, or emotional reason in `notes`. Do not
  use a uniform clip-duration grid or default dissolves as a pacing solution.
- Picture and audio may have different boundaries. For a J/L cut, describe the
  offscreen voice continuation/start and its timing in audio entries and notes.
  Keep native source time aligned whenever the speaking mouth is visible.
  Reject accidental overlaps between retained words from different speakers.
- Use genuine prop-transfer and evidence coverage. Never claim a freeze frame,
  duplicated loop, subtitle, or planned storyboard is observed moving action.
- Retain source hashes and measured frame/word ranges in a finishing sidecar.
  If source bytes change, invalidate the corresponding review and rebuild.
- Continue restrained ambience/music across cuts, duck below dialogue, and
  measure the completed mix. Sound effects follow actual visible contact.
- Technical checks, creative acceptance, human listening, and platform approval
  are separate gates. Do not turn an automatic pass into a release approval.
