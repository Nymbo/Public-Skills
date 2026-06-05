from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
import wave
from pathlib import Path


FALLBACK_VOICES = [
    "af_alloy", "af_aoede", "af_bella", "af_heart", "af_jessica", "af_kore",
    "af_nicole", "af_nova", "af_river", "af_sarah", "af_sky",
    "am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam", "am_michael",
    "am_onyx", "am_puck", "am_santa",
    "bf_alice", "bf_emma", "bf_isabella", "bf_lily",
    "bm_daniel", "bm_fable", "bm_george", "bm_lewis",
    "ef_dora", "em_alex", "em_santa", "ff_siwis",
    "hf_alpha", "hf_beta", "hm_omega", "hm_psi",
    "if_sara", "im_nicola",
    "jf_alpha", "jf_gongitsune", "jf_nezumi", "jf_tebukuro", "jm_kumo",
    "pf_dora", "pm_alex", "pm_santa",
    "zf_xiaobei", "zf_xiaoni", "zf_xiaoxiao", "zf_xiaoyi",
    "zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang",
]


def list_voices() -> list[str]:
    try:
        from huggingface_hub import list_repo_files

        files = list_repo_files("hexgrad/Kokoro-82M")
        voices = [
            file.replace("voices/", "").replace(".pt", "")
            for file in files
            if file.endswith(".pt") and file.startswith("voices/")
        ]
        return sorted(voices) if voices else FALLBACK_VOICES
    except Exception:
        return FALLBACK_VOICES


def read_text(args: argparse.Namespace) -> str:
    if args.text_file:
        return Path(args.text_file).read_text(encoding="utf-8")
    return args.text or ""


def choose_device() -> str:
    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            return "cuda"
    except Exception:
        pass
    return "cpu"


def write_wav(path: Path, audio, sample_rate: int = 24000) -> None:
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    audio_int16 = (audio * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(audio_int16.tobytes())


def generate(args: argparse.Namespace) -> dict:
    text = read_text(args).strip()
    if not text:
        raise SystemExit("Error: provide --text or --text-file.")

    try:
        import numpy as np
        from kokoro import KModel, KPipeline  # type: ignore
    except Exception as exc:
        raise SystemExit(
            "Error: Kokoro dependencies are missing. Install with: "
            "python -m pip install kokoro numpy soundfile huggingface_hub"
        ) from exc

    device = choose_device()
    model = KModel(repo_id=args.repo_id).to(device).eval()
    pipeline = KPipeline(lang_code=args.lang_code, model=False, repo_id=args.repo_id)
    try:
        pipeline.g2p.lexicon.golds["kokoro"] = "k'Ok@rO"
    except Exception:
        pass

    pack = pipeline.load_voice(args.voice)
    segments = list(pipeline(text, args.voice, args.speed))
    if not segments:
        raise SystemExit("Error: no audio was generated.")

    audio_segments = []
    for index, (_text_chunk, ps, _metadata) in enumerate(segments, start=1):
        ref_s = pack[len(ps) - 1]
        try:
            audio = model(ps, ref_s, float(args.speed))
            audio_segments.append(audio.detach().cpu().numpy())
        except Exception as exc:
            raise SystemExit(f"Error generating segment {index}: {exc}") from exc

    final_audio = audio_segments[0] if len(audio_segments) == 1 else np.concatenate(audio_segments, axis=0)
    out = Path(args.out) if args.out else Path.cwd() / f"speech_{uuid.uuid4().hex[:8]}.wav"
    write_wav(out, final_audio, sample_rate=24000)
    return {
        "status": "ok",
        "path": str(out.resolve()),
        "voice": args.voice,
        "speed": args.speed,
        "device": device,
        "segments": len(segments),
        "duration_sec": round(len(final_audio) / 24000, 3),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate Kokoro-82M speech audio.")
    sub = parser.add_subparsers(dest="command", required=True)

    voices = sub.add_parser("voices", help="List available Kokoro voice ids.")
    voices.add_argument("--json", action="store_true", help="Emit JSON instead of one voice per line.")

    gen = sub.add_parser("generate", help="Generate a WAV file from text.")
    gen.add_argument("--text", help="Text to synthesize.")
    gen.add_argument("--text-file", help="UTF-8 text file to synthesize.")
    gen.add_argument("--out", help="Output WAV path.")
    gen.add_argument("--voice", default="af_sky", help="Kokoro voice id. Default: af_sky.")
    gen.add_argument("--speed", type=float, default=1.25, help="Speech speed multiplier. Default: 1.25.")
    gen.add_argument("--repo-id", default="hexgrad/Kokoro-82M", help="Kokoro model repo id.")
    gen.add_argument("--lang-code", default="a", help="Kokoro language code. Default: a.")
    return parser


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "voices":
        voices = list_voices()
        if args.json:
            print(json.dumps({"voices": voices}, ensure_ascii=False, indent=2))
        else:
            print("\n".join(voices))
        return 0
    result = generate(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
