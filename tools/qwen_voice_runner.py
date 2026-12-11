"""Owned offline Qwen3-TTS subprocess. Request/outputs are workspace-confined."""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mythoframe.local_runtime import confined_workspace_path
from mythoframe.storage import atomic_write_text


def checked(path):
    return confined_workspace_path(ROOT, *Path(path).absolute().relative_to(ROOT).parts)


def main():
    request_path = checked(sys.argv[1])
    if request_path.stat().st_size > 128 * 1024:
        raise ValueError("Voice request exceeds limit")
    request = json.loads(request_path.read_text(encoding="utf-8"))
    output = checked(request_path.parent)
    lines = request.get("lines", [])
    if not isinstance(lines, list) or not 1 <= len(lines) <= 30:
        raise ValueError("Expected 1–30 frozen voice lines")
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      NUMBA_CACHE_DIR=str(checked(ROOT / ".tools/qwen3-voice/numba-cache")))
    packages = checked(ROOT / ".tools/qwen3-voice/packages")
    sys.path.insert(0, str(packages))
    import torch
    import soundfile as sf
    from qwen_tts import Qwen3TTSModel
    started = time.monotonic()
    model = Qwen3TTSModel.from_pretrained(str(checked(ROOT / ".tools/qwen3-voice/model")),
        device_map="cuda:0", dtype=torch.bfloat16, attn_implementation="sdpa", local_files_only=True)
    supported = set(model.get_supported_speakers())
    results = []
    for index, line in enumerate(lines):
        speaker = str(line["voice"])
        if speaker.lower() not in {str(s).lower() for s in supported}:
            raise ValueError("Unsupported fixed voice")
        text = str(line["text"]).strip()
        if not text or len(text) > 500:
            raise ValueError("Each preview line must contain 1–500 characters")
        line_id = int(line["line_id"])
        if line_id < 1:
            raise ValueError("Invalid line id")
        torch.manual_seed(int(line.get("seed", 42)))
        t = time.monotonic()
        wavs, sr = model.generate_custom_voice(text=text, language="Chinese", speaker=speaker,
            instruct=str(line.get("instruct") or "自然、清晰，情绪克制，只说台词。"),
            max_new_tokens=2048, do_sample=True, temperature=0.9, top_p=1.0, top_k=50)
        wav = checked(output / f"line-{line_id:04d}.wav")
        sf.write(str(wav), wavs[0], sr, subtype="PCM_16")
        results.append(dict(line_id=line_id, file=wav.name, sha256=hashlib.sha256(wav.read_bytes()).hexdigest(), sample_rate=sr, seconds=round(time.monotonic()-t, 2),
                            duration=len(wavs[0])/sr, voice=speaker))
        atomic_write_text(checked(output / "runner-status.json"), json.dumps(dict(phase="running", completed=index+1,
                          total=len(lines), results=results), ensure_ascii=False, indent=2)+"\n")
    result = dict(phase="succeeded", model="Qwen3-TTS-12Hz-1.7B-CustomVoice", results=results,
                  elapsed_seconds=round(time.monotonic()-started, 2), peak_gpu_mib=round(torch.cuda.max_memory_allocated()/1024**2))
    atomic_write_text(checked(output / "runner-status.json"), json.dumps(result, ensure_ascii=False, indent=2)+"\n")


if __name__ == "__main__":
    main()
