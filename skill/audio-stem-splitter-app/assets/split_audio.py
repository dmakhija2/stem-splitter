#!/usr/bin/env python3.12
"""
Reference splitter used by the web app.

It downloads audio from a URL with yt-dlp, then separates it into stems with
audio-separator, writing the resulting files into  separated/<name>/ .

The web app invokes it exactly like this:

    python3.12 split_audio.py "<url>" --name <slug> --mp3 --model <model.ckpt>

The ONLY contract the web app relies on is: take a URL plus a --name, and write
the resulting stem audio files somewhere under the separated/ directory. The app
discovers them by diffing that folder, so the exact naming/layout doesn't matter.

If you already have your own tuned split_audio.py, keep yours and delete this —
this file exists only so the repository is complete and runnable on its own.

Requires: yt-dlp, audio-separator, and ffmpeg installed in the environment.
"""

import argparse
import subprocess
import tempfile
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(description="Download a URL and split it into stems.")
    ap.add_argument("url", help="Source URL (e.g. a YouTube link)")
    ap.add_argument("--name", required=True, help="Output folder name under separated/")
    ap.add_argument("--model", default="model_bs_roformer_ep_317_sdr_12.9755.ckpt",
                    help="audio-separator model filename")
    ap.add_argument("--mp3", action="store_true", help="Output MP3 instead of WAV")
    ap.add_argument("--out", default="separated", help="Base output directory")
    args = ap.parse_args()

    out_dir = Path(args.out) / args.name
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        template = str(Path(tmp) / "input.%(ext)s")
        # Download best audio and transcode to mp3 (needs ffmpeg).
        subprocess.run(
            ["yt-dlp", "-f", "bestaudio", "-x", "--audio-format", "mp3",
             "-o", template, args.url],
            check=True,
        )
        downloaded = next(Path(tmp).glob("input.*"))

        # Lazy import so `--help` works without the heavy dependency installed.
        from audio_separator.separator import Separator
        separator = Separator(
            output_dir=str(out_dir),
            output_format="MP3" if args.mp3 else "WAV",
        )
        separator.load_model(model_filename=args.model)
        separator.separate(str(downloaded))

    print(f"Done: stems written to {out_dir}")


if __name__ == "__main__":
    main()
