from __future__ import annotations

import argparse
from dataclasses import replace
import json
import sys
import tempfile
from pathlib import Path

# Ensure scripts/ directory is importable regardless of CWD
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adapters import ADAPTER_BY_NAME, select_adapter
from common import FetchOptions, UnavailablePageError, compress_audio_to_speech_mp3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch video metadata and subtitle/audio using site-specific adapters."
    )
    parser.add_argument("url", help="Video URL (Bilibili, YouTube, or any yt-dlp supported URL)")
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Directory to write temporary subtitle/audio files (defaults to a new temp dir)",
    )
    parser.add_argument(
        "--force-audio",
        action="store_true",
        help="Skip subtitle extraction and always download audio",
    )
    parser.add_argument("--cookies", default=None, help="Path to Netscape cookies.txt")
    parser.add_argument(
        "--cookies-from-browser",
        default=None,
        help="Browser name for cookie extraction (e.g. chrome, edge, firefox)",
    )
    parser.add_argument("--proxy", default=None, help="Optional HTTP/SOCKS proxy URL")
    parser.add_argument(
        "--site",
        default=None,
        choices=list(ADAPTER_BY_NAME.keys()),
        help="Force a specific site adapter instead of auto-detecting",
    )
    parser.add_argument(
        "--lang",
        default="zh-Hans,zh-CN,zh,en",
        help="Comma-separated preferred subtitle languages",
    )
    parser.add_argument(
        "--no-compress",
        action="store_true",
        help="Keep original downloaded audio instead of compressing to 16kHz mono 24kbps MP3",
    )
    parser.add_argument(
        "--audio-bitrate",
        default="24k",
        help="Target MP3 bitrate when compressing speech audio (default: 24k)",
    )
    return parser


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args()

    out_dir = args.out_dir or tempfile.mkdtemp(prefix="video_summarizer_")
    opts = FetchOptions(
        out_dir=out_dir,
        force_audio=args.force_audio,
        cookies=args.cookies,
        cookies_from_browser=args.cookies_from_browser,
        proxy=args.proxy,
        lang=[x.strip() for x in args.lang.split(",") if x.strip()],
        compress_audio=not args.no_compress,
        audio_bitrate=args.audio_bitrate,
    )

    adapter = select_adapter(args.url, args.site)
    fallback_warnings: list[str] = []

    try:
        result = adapter.fetch(args.url, opts)
    except Exception as exc:
        if isinstance(exc, UnavailablePageError) or adapter.name == "generic" or args.site:
            print(
                json.dumps({"error": str(exc), "adapter": adapter.name}, ensure_ascii=False, indent=2),
                file=sys.stderr,
            )
            return 1
        fallback_warnings.append(f"Adapter '{adapter.name}' failed ({exc}); retried with generic yt-dlp.")
        fallback_opts = (
            replace(opts, proxy="")
            if adapter.name == "bilibili" and opts.proxy is None
            else opts
        )
        try:
            result = ADAPTER_BY_NAME["generic"].fetch(args.url, fallback_opts)
            result.warnings = fallback_warnings + result.warnings
        except Exception as fallback_exc:
            print(
                json.dumps(
                    {
                        "error": str(fallback_exc),
                        "primary_error": str(exc),
                        "adapter": adapter.name,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                file=sys.stderr,
            )
            return 1

    if result.content_type == "audio" and result.audio_path:
        audio_path = Path(result.audio_path)
        if audio_path.exists():
            orig_size = audio_path.stat().st_size
            result.audio_original_size_bytes = orig_size
            if opts.compress_audio:
                final_path, orig_size, new_size, compressed, comp_warnings = compress_audio_to_speech_mp3(
                    audio_path,
                    bitrate=opts.audio_bitrate,
                )
                result.audio_path = str(final_path)
                result.audio_original_size_bytes = orig_size
                result.audio_size_bytes = new_size
                result.audio_compressed = compressed
                result.warnings.extend(comp_warnings)
            else:
                result.audio_size_bytes = orig_size
                result.audio_compressed = False

    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
