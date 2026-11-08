#!/usr/bin/env python3
"""Download Church piano-accompaniment MP3s listed in a hymns file (idempotent)."""
import re
import sys
import urllib.request
from pathlib import Path

UA = "Mozilla/5.0"  # the site serves a stub page to non-browser agents
ASSET = re.compile(r'"assetType":"AUDIO_ACCOMPANIMENT","distributionUrl":"([^"]+)"')


def accompaniment_url(html: str) -> str | None:
    """Return the AUDIO_ACCOMPANIMENT distributionUrl; file names and hosts vary, so match by assetType."""
    m = ASSET.search(html)
    return m.group(1) if m else None


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def main(list_path: Path, dest: Path) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    for line in list_path.read_text().splitlines():
        page = line.strip()
        if not page or page.startswith("#"):
            continue
        try:
            mp3 = accompaniment_url(_get(page).decode("utf-8", "replace"))
            if not mp3:
                print(f"no accompaniment on {page}", file=sys.stderr)
                continue
            target = dest / mp3.rsplit("/", 1)[-1]
            if target.exists():
                continue
            tmp = target.with_suffix(".part")
            tmp.write_bytes(_get(mp3))
            tmp.rename(target)  # atomic, so a partial download never counts as present
            target.chmod(0o644)
            print(f"fetched {target.name}")
        except Exception as e:
            print(f"failed {page}: {e}", file=sys.stderr)
    return 0 if any(dest.glob("*.mp3")) else 1


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: fetch-hymns.py HYMNS_LIST DEST_DIR")
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
