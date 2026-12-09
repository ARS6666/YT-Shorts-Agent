"""
5-second Edge TTS health check. No video, no server, no DB.

Run with the SAME venv as uvicorn:
    .venv\\Scripts\\python check_tts.py
"""

import asyncio
import importlib.metadata
import sys
from pathlib import Path

VOICES = [
    "en-US-AndrewMultilingualNeural",
    "en-US-AndrewNeural",
    "en-US-GuyNeural",
]


async def try_voice(voice):
    import edge_tts

    out = Path(f"tts_check_{voice}.mp3")
    communicate = edge_tts.Communicate("Wait for it.", voice)
    size = 0

    with open(out, "wb") as handle:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                handle.write(chunk["data"])
                size += len(chunk["data"])

    return out, size


async def main():
    print("python   :", sys.executable)
    print("version  :", sys.version.split()[0])

    try:
        version = importlib.metadata.version("edge-tts")
    except importlib.metadata.PackageNotFoundError:
        print("edge-tts : NOT INSTALLED in this venv")
        return

    print("edge-tts :", version)

    major_minor = tuple(int(p) for p in version.split(".")[:2])
    if major_minor < (7, 3):
        print("\n  >>> OUTDATED. Versions below 7.3.0 no longer work with")
        print("  >>> Microsoft's TTS endpoint. Fix:")
        print('  >>>     pip install -U "edge-tts>=7.3.0"\n')

    ok = 0

    for voice in VOICES:
        try:
            out, size = await try_voice(voice)
            print(f"  OK    {voice:<34} {size} bytes -> {out}")
            ok += 1
        except Exception as exc:
            print(f"  FAIL  {voice:<34} {type(exc).__name__}: {exc}")

    print()

    if ok == len(VOICES):
        print("All voices work. The hook narration will work.")
    elif ok == 0:
        print("Every voice failed -> connection/library problem, not the voice.")
        print("1) upgrade edge-tts   2) check VPN/proxy/firewall   3) retry later")
    else:
        print("Some voices work -> use one of the OK voices above.")


if __name__ == "__main__":
    asyncio.run(main())