"""Archive the full crawler dumps published by Bitcoin seeder operators.

Downloads each ``seeds.txt.gz`` crawler dump, the JSON API snapshots
(Blockchair, btcnodes.io), the dated bitnod.es CSV, and every KIT
dossier from its directory index that is not archived yet; stores them
unmodified (raw preservation, JSON/CSV gzipped) under
``data/dumps/<source>/YYYY-MM-DD.<ext>`` (UTC date), and appends a
manifest line with URL, size and SHA-256 for later citation/integrity.

Idempotent per day: sources that already have today's file are skipped,
so a rerun after a partial failure only fetches what is missing.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from seeds import API_SOURCES, CRAWLER_DUMPS, DATED_SOURCES, INDEXED_SOURCES

DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "dumps"
USER_AGENT = "bitcoin-seeder-data-collector (research archive)"
TIMEOUT = 120


def fetch(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.status, resp.read()


def resolve_dated(name: str, meta: dict) -> tuple[str, str] | None:
    """Return (url, date) for the newest available dated file, or None."""
    today = datetime.now(timezone.utc).date()
    have = archived_dates(name)
    for offset in range(meta["lookback_days"] + 1):
        date = (today - timedelta(days=offset)).isoformat()
        if date in have:
            return None  # newest available file already archived
        url = meta["url_template"].format(date=date)
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30):
                return url, date
        except urllib.error.HTTPError:
            continue
    return None


def archived_dates(name: str) -> set[str]:
    """Dates already archived for a source, per manifest and local files.

    CI checkouts hold no dump files (they live as release assets), so the
    manifest is the record of what was archived.
    """
    dates = set()
    manifest_path = DATA_DIR / "manifest.jsonl"
    if manifest_path.exists():
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if entry["source"] == name and entry.get("ok"):
                dates.add(Path(entry["file"]).name.split(".")[0])
    if (DATA_DIR / name).is_dir():
        dates.update(p.name.split(".")[0] for p in (DATA_DIR / name).iterdir())
    return dates


def resolve_indexed(name: str, meta: dict) -> list[tuple[str, str]]:
    """Scrape the directory index, return (url, date) of each missing file.

    The pattern's first group must capture the file's YYYYMMDD date. The
    operator publishes some days late, so every date on the index since the
    first archived one that is not archived yet is returned; with nothing
    archived, only the newest. Warns when the newest file is stale.
    """
    _, body = fetch(meta["index_url"])
    files = {}
    index = body.decode("utf-8", "replace")
    for m in re.finditer(meta["file_pattern"], index):
        date = datetime.strptime(m.group(1), "%Y%m%d").date().isoformat()
        files[date] = max(files.get(date, ""), m.group(0))
    if not files:
        return []
    newest = max(files)
    age = (datetime.now(timezone.utc).date()
           - datetime.fromisoformat(newest).date()).days
    if age > 2:
        print(f"::warning::{name}: newest file on the index is {age} days "
              f"old ({newest})")
    have = archived_dates(name)
    start = min(have, default=newest)
    return [(meta["index_url"] + files[d], d)
            for d in sorted(files) if d >= start and d not in have]


def main() -> int:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    manifest_path = DATA_DIR / "manifest.jsonl"
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # (name, url, filename, gzip the body before storing?)
    targets = []
    for name, meta in CRAWLER_DUMPS.items():
        targets.append((name, meta["url"], f"{day}.txt.gz", False))
    for name, meta in API_SOURCES.items():
        targets.append((name, meta["url"], f"{day}.json.gz", True))
    for name, meta in DATED_SOURCES.items():
        resolved = resolve_dated(name, meta)
        if resolved is None:
            print(f"{name}: no new dated file available, skipping")
            continue
        url, date = resolved
        targets.append((name, url, f"{date}.{meta['kind']}.gz", True))
    for name, meta in INDEXED_SOURCES.items():
        try:
            resolved = resolve_indexed(name, meta)
        except Exception as exc:
            print(f"{name}: index scrape failed ({exc})", file=sys.stderr)
            continue
        if not resolved:
            print(f"{name}: no new indexed file available, skipping")
        for url, date in resolved:
            targets.append((name, url, f"{date}.{meta['kind']}.gz", True))

    failures = 0
    for name, url, filename, needs_gzip in targets:
        outdir = DATA_DIR / name
        outfile = outdir / filename
        if filename.split(".")[0] in archived_dates(name):
            print(f"{name}: {outfile.name} already archived, skipping")
            continue

        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "date": day,
            "source": name,
            "url": url,
        }
        try:
            status, body = fetch(url)
        except Exception as exc:
            failures += 1
            entry.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            print(f"{name}: FAILED ({entry['error']})", file=sys.stderr)
        else:
            if needs_gzip:
                body = gzip.compress(body, mtime=0)
            outdir.mkdir(parents=True, exist_ok=True)
            outfile.write_bytes(body)
            entry.update({
                "ok": True,
                "http_status": status,
                "file": str(outfile.relative_to(DATA_DIR.parent.parent)),
                "bytes": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            })
            print(f"{name}: {len(body)} bytes -> {outfile}")

        with manifest_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")

    # Partial failures must not fail the run: whatever was fetched is
    # committed, and the manifest records what is missing.
    return 0 if failures < len(targets) else 1


if __name__ == "__main__":
    sys.exit(main())
