# IPTV World — tested streams, broadcaster groups, automatic healing

A worldwide M3U assembled from the selected public channel lists. The cloud job
rechecks streams every three hours and publishes only channels whose playlist
manifest **and a real media segment** respond. A successful HTTP status alone is
not counted as live.

## Playlists

**Broadcaster/brand groups** (load this in IPTVnator):

```
https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/world.m3u
```

Groups recognized brands as `Brand · BBC`, `Brand · Astro`, `Brand · ESPN`,
and so on. Unknown channels keep their source category rather than being
misclassified. There are also one-file-per-group playlists in `dist/by-group/`.

**Genre/category view** (preserves source tags like News, Sports, Movies):

```
https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/world-by-category.m3u
```

**Live audit stats:**

```
https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/stats.json
```

## Healing and quality checks

- Sources are refreshed every run; URLs from earlier runs are retained in the
gzipped `state.json.gz` mirror pool.
- A stream counts as live only after an HTTP response and at least one media
segment is fetched: HLS master → media playlist → segment; DASH MPD → segment;
raw media → non-error media bytes.
- Broken candidates are excluded. The next candidate for that channel is
promoted automatically. A later recovery can be recognized because old
candidates are persisted.
- The build checks all candidate URLs in parallel, with provider-specific UA
fallbacks and host-level circuit breakers.
- A random audit can be run with `python3 verify.py dist/world.m3u 100`.
- GitHub Actions runs every three hours and on builder/workflow changes. It
folds its own generated commits so playlist history does not grow forever.

## Sources

Current inputs include `iptv-org`'s worldwide playlist and public channel
lists from the four named community repositories. A separate file in one repo
contained shared access credentials, so that file is deliberately excluded from
the public build/state. These lists are not guarantees of channel rights or
regional availability. Geo-blocking and provider-side changes can
still prevent playback from a particular viewer's location.

## Run locally

```bash
THREADS=250 python3 build.py
python3 verify.py dist/world.m3u 100
```

The playlist reports the number confirmed from the GitHub runner's network;
that may differ from what works on a viewer's ISP or in their country.
