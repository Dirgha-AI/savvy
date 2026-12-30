"""`savvy record` CLI: verify an exported session recording and render MP4."""
from __future__ import annotations

import argparse
import json
import sys

from .recording import RecordingError, render_video, verify_recording


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy record",
        description="Verify a Savvy session recording and render it to MP4.")
    sub = parser.add_subparsers(dest="verb", required=True)
    p_verify = sub.add_parser("verify", help="verify manifest chain and frame digests")
    p_video = sub.add_parser("video", help="mux the recorded frames to MP4 (needs ffmpeg)")
    for p in (p_verify, p_video):
        p.add_argument("path", help="recording directory containing manifest.json")
        p.add_argument("--json", action="store_true", help="print the result as JSON")
    p_video.add_argument("--out", required=True, help="output MP4 path")
    p_video.add_argument("--fps", type=int, default=None, help="override frame rate")
    args = parser.parse_args(argv)

    if args.verb == "verify":
        ok, message = verify_recording(args.path)
        if args.json:
            print(json.dumps({"ok": ok, "message": message}, sort_keys=True))
        else:
            print(message)
        return 0 if ok else 1
    try:
        result = render_video(args.path, args.out, fps=args.fps)
    except RecordingError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc), "code": exc.code},
                             sort_keys=True))
        else:
            print(f"savvy record: {exc} [{exc.code}]", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(f"wrote {result['out']} ({result['frames']} frames at {result['fps']} fps)")
    return 0
