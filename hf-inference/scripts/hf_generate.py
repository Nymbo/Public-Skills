from __future__ import annotations

import argparse
import json
import os
import random
import sys
import uuid
from pathlib import Path
from typing import Any


DEFAULT_PROVIDERS = ["auto", "replicate", "fal-ai"]
DEFAULT_IMAGE_MODEL = "Tongyi-MAI/Z-Image-Turbo"
DEFAULT_VIDEO_MODEL = "Wan-AI/Wan2.2-T2V-A14B"
DEFAULT_NEGATIVE = (
    "(deformed, distorted, disfigured), poorly drawn, bad anatomy, wrong anatomy, "
    "extra limb, missing limb, floating limbs, mutated hands and fingers, blurry, "
    "misspellings, typos"
)


def token() -> str | None:
    return os.getenv("HF_READ_TOKEN") or os.getenv("HF_TOKEN")


def hf_error_message(message: str, model_id: str, context: str) -> str:
    lowered = message.lower()
    if "404" in message:
        return f"{context} failed: model not found or unavailable: {model_id}. Check the id and token access."
    if "503" in message:
        return f"{context} failed: the model is warming up. Please try again shortly."
    if "401" in message or "403" in message:
        return f"{context} failed: set HF_READ_TOKEN or HF_TOKEN with access to {model_id}."
    if any(pattern in lowered for pattern in ("api_key", "hf auth login", "unauthorized", "forbidden")):
        return f"{context} failed: set HF_READ_TOKEN or HF_TOKEN with access to {model_id}."
    return f"{context} failed: {message}"


def providers(value: str | None) -> list[str]:
    if not value:
        return DEFAULT_PROVIDERS
    chosen = [item.strip() for item in value.split(",") if item.strip()]
    return chosen or DEFAULT_PROVIDERS


def parse_extra(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Error: --extra-json is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit("Error: --extra-json must be a JSON object.")
    return data


def output_path(path_text: str | None, suffix: str) -> Path:
    if path_text:
        path = Path(path_text)
    else:
        path = Path.cwd() / f"hf_{uuid.uuid4().hex[:8]}{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def save_video(result: object, path: Path) -> None:
    with open(path, "wb") as file:
        if isinstance(result, (bytes, bytearray)):
            file.write(result)
        elif hasattr(result, "read"):
            file.write(result.read())
        elif hasattr(result, "content"):
            file.write(result.content)  # type: ignore[attr-defined]
        elif hasattr(result, "__iter__") and not isinstance(result, (str, dict)):
            for chunk in result:  # type: ignore[assignment]
                if chunk:
                    file.write(chunk)
        else:
            raise TypeError(f"Unsupported video result type: {type(result).__name__}")


def generate_image(args: argparse.Namespace) -> dict[str, Any]:
    if not args.prompt.strip():
        raise SystemExit("Error: --prompt is required.")
    if not token():
        raise SystemExit("Error: set HF_TOKEN or HF_READ_TOKEN before generation.")

    try:
        from huggingface_hub import InferenceClient
    except Exception as exc:
        raise SystemExit("Error: install dependency with: python -m pip install huggingface_hub pillow") from exc

    seed = args.seed if args.seed != -1 else random.randint(1, 1_000_000_000)
    kwargs: dict[str, Any] = {
        "prompt": f"{args.prompt} | ultra detail, ultra elaboration, ultra quality, perfect.",
        "model": args.model_id,
        "negative_prompt": args.negative_prompt,
        "width": args.width,
        "height": args.height,
        "num_inference_steps": args.steps,
        "guidance_scale": args.cfg_scale,
        "seed": seed,
    }
    kwargs.update(parse_extra(args.extra_json))

    last_error: Exception | None = None
    for provider in providers(args.providers):
        try:
            client = InferenceClient(api_key=token(), provider=provider)
            image = client.text_to_image(**kwargs)
            out = output_path(args.out, ".png")
            image.save(out)
            return {
                "status": "ok",
                "type": "image",
                "path": str(out.resolve()),
                "model_id": args.model_id,
                "provider": provider,
                "width": args.width,
                "height": args.height,
                "seed": seed,
            }
        except Exception as exc:
            last_error = exc
    raise SystemExit(hf_error_message(str(last_error), args.model_id, "Image generation"))


def generate_video(args: argparse.Namespace) -> dict[str, Any]:
    if not args.prompt.strip():
        raise SystemExit("Error: --prompt is required.")
    if not token():
        raise SystemExit("Error: set HF_TOKEN or HF_READ_TOKEN before generation.")

    try:
        from huggingface_hub import InferenceClient
    except Exception as exc:
        raise SystemExit("Error: install dependency with: python -m pip install huggingface_hub") from exc

    seed = args.seed if args.seed != -1 else random.randint(1, 1_000_000_000)
    num_frames = int(args.duration * args.fps) if args.duration and args.fps else None
    extra_body = {
        "width": args.width,
        "height": args.height,
        "fps": args.fps,
        "duration": args.duration,
    }
    extra_body.update(parse_extra(args.extra_json))
    full_kwargs: dict[str, Any] = {
        "prompt": args.prompt,
        "model": args.model_id,
        "guidance_scale": args.cfg_scale,
        "negative_prompt": [args.negative_prompt] if args.negative_prompt else None,
        "num_frames": num_frames,
        "num_inference_steps": args.steps,
        "seed": seed,
        "extra_body": extra_body,
    }
    minimal_kwargs: dict[str, Any] = {
        "prompt": args.prompt,
        "model": args.model_id,
        "num_inference_steps": args.steps,
        "seed": seed,
    }
    attempts = [("full", full_kwargs), ("minimal", minimal_kwargs)]

    last_error: Exception | None = None
    for provider in providers(args.providers):
        for attempt_name, kwargs in attempts:
            try:
                client = InferenceClient(api_key=token(), provider=provider)
                if not hasattr(client, "text_to_video"):
                    raise RuntimeError("Installed huggingface_hub does not expose text_to_video.")
                result = client.text_to_video(**kwargs)
                out = output_path(args.out, ".mp4")
                save_video(result, out)
                return {
                    "status": "ok",
                    "type": "video",
                    "path": str(out.resolve()),
                    "model_id": args.model_id,
                    "provider": provider,
                    "attempt": attempt_name,
                    "width": args.width if attempt_name == "full" else None,
                    "height": args.height if attempt_name == "full" else None,
                    "fps": args.fps if attempt_name == "full" else None,
                    "duration": args.duration if attempt_name == "full" else None,
                    "seed": seed,
                    "bytes": out.stat().st_size,
                }
            except Exception as exc:
                last_error = exc
    raise SystemExit(hf_error_message(str(last_error), args.model_id, "Video generation"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate media with Hugging Face serverless inference.")
    sub = parser.add_subparsers(dest="command", required=True)

    image = sub.add_parser("image", help="Generate an image.")
    image.add_argument("--prompt", required=True)
    image.add_argument("--model-id", default=DEFAULT_IMAGE_MODEL)
    image.add_argument("--negative-prompt", default=DEFAULT_NEGATIVE)
    image.add_argument("--steps", type=int, default=35)
    image.add_argument("--cfg-scale", type=float, default=7.0)
    image.add_argument("--seed", type=int, default=-1)
    image.add_argument("--width", type=int, default=1024)
    image.add_argument("--height", type=int, default=1024)
    image.add_argument("--providers", default=",".join(DEFAULT_PROVIDERS))
    image.add_argument("--extra-json", help="JSON object merged into text_to_image kwargs.")
    image.add_argument("--out", help="Output PNG path.")

    video = sub.add_parser("video", help="Generate a video.")
    video.add_argument("--prompt", required=True)
    video.add_argument("--model-id", default=DEFAULT_VIDEO_MODEL)
    video.add_argument("--negative-prompt", default="")
    video.add_argument("--steps", type=int, default=25)
    video.add_argument("--cfg-scale", type=float, default=3.5)
    video.add_argument("--seed", type=int, default=-1)
    video.add_argument("--width", type=int, default=768)
    video.add_argument("--height", type=int, default=768)
    video.add_argument("--fps", type=int, default=24)
    video.add_argument("--duration", type=float, default=4.0)
    video.add_argument("--providers", default=",".join(DEFAULT_PROVIDERS))
    video.add_argument("--extra-json", help="JSON object merged into text_to_video extra_body.")
    video.add_argument("--out", help="Output MP4 path.")
    return parser


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "image":
        result = generate_image(args)
    elif args.command == "video":
        result = generate_video(args)
    else:
        parser.error("Unknown command.")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
