#!/usr/bin/env python3
"""Recheck a sample of the playback profiles in a generated M3U."""
import argparse
import hashlib
from pathlib import Path

import build
import catalog
import probes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', nargs='?', type=Path, default=build.ROOT / 'dist/world.m3u')
    parser.add_argument('count', nargs='?', type=int, default=100)
    args = parser.parse_args()
    if args.count < 1:
        parser.error('count must be positive')
    body = args.path.read_bytes()
    entries = []
    for entry in catalog.parse(body.decode('utf-8-sig')):
        if not catalog.candidate_url(entry['url']):
            parser.error('playlist contains a disallowed stream URL')
        ua, ref = catalog.playback(entry.get('agent'), entry.get('referrer'))
        entries.append(dict(url=entry['url'], working_ua=ua or probes.UA_VLC, referrer=ref))
    try:
        build.audit(entries, hashlib.sha256(body).hexdigest(), 32, size=args.count)
    except build.HoldBuild as exc:
        print(f'[audit] {exc}')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
