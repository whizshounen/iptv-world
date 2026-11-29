#!/usr/bin/env python3
"""Independent random audit of the same end-to-end manifest/segment contract.
Usage: python3 verify.py dist/world.m3u 100
"""
import concurrent.futures as cf
import hashlib, random, sys, time
import build


def main(path, count):
    entries = build.parse(open(path, encoding="utf-8", errors="ignore").read(), "audit")
    digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
    random.seed(int(digest[:16], 16))
    sample = random.sample(entries, min(count, len(entries)))
    started = time.time()

    def test(e):
        ok, result = build.validate_url(e["url"], build.uas_for(e))
        return e["name"], ok, result

    results = []
    with cf.ThreadPoolExecutor(max_workers=80) as pool:
        results.extend(pool.map(test, sample))
    passed = [r for r in results if r[1]]
    failed = [r for r in results if not r[1]]
    print(f"deep audit: {len(passed)}/{len(results)} confirmed media ({len(passed)/max(1,len(results)):.1%})")
    print(f"elapsed: {time.time()-started:.1f}s")
    print("pass types:", {x: sum(1 for r in passed if r[2] == x) for x in sorted({r[2] for r in passed})})
    print("failures (name / reason):")
    for name, _, reason in failed[:40]:
        print(f"  {name[:52]:52s} {reason[:100]}")
    return 0 if len(passed) >= len(results) * 0.90 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "dist/world.m3u",
                  int(sys.argv[2]) if len(sys.argv) > 2 else 100))
