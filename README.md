# IPTV World

A self-healing M3U catalog of public streams, with **Movies and Sports first, then one group per country** in the world playlist. Import it into an IPTV player such as VLC or IPTVnator:

```text
https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/world.m3u
```

The world playlist opens with the `Movies` and `Sports` groups, then puts `Malaysia` first and lists the remaining countries and their channels A–Z. M3U groups are flat; a player cannot infer nested folders from a `Country > Brand` label. For the **brand view**, import a country playlist instead: [Australia](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/au.m3u), [Malaysia](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/my.m3u), [United Kingdom](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/uk.m3u), [United States](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/us.m3u). These sort by brand, then channel name, with unclassified broadcasters last. Players may apply their own sorting.

- [Country and brand index](dist/index.json): country playlist paths and brand counts.
- [Health report](dist/stats.json): last successful check, coverage, probe counts, failovers and playback audit.
- [Malaysia playlist](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/my.m3u): Astro and public Malaysian channels, including verified feeds from [RTMKlik](https://rtmklik.rtm.gov.my/) and [MYTV / Mana-Mana](https://mana2.my/). Astro relays carry a `[Subscription]` label; unreliable PPV slots are excluded. A language label describes the station's usual programming, not every broadcast. The [Malaysia coverage audit](docs/malaysia-coverage.md) records missing stations and official viewing options without putting web pages in the M3U.
- Country means the broadcaster's home country or territory in the upstream catalog, not where a stream can be watched. Channels without a known network appear under `Other broadcasters`. Distinct regional, language and timeshift feeds stay separate; technical SD/HD variants compete for one slot.

## Movies and Sports — English / Malay

- [Movies + Sports](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-category/en-ms.m3u): one playlist with two groups in your player. The same two groups are also at the very top of `world.m3u`, followed by Malaysia.
- [Movies only](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-category/movies.m3u) · [Sports only](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-category/sports.m3u) · [Channel counts](dist/by-category/index.json).

These are worldwide, separately curated linear channels with English or Malay programming, not individual films, one-off matches, or a copy of World filtered by channel names. The sports lineup includes live events, highlights, replays and sports news. A language label describes the feed's usual programming; broadcasts and ads can vary, and some feeds are restricted by region.

## How it heals

1. Refresh the public [IPTV-Org index](https://iptv-org.github.io/iptv/index.m3u), its metadata, and the Astro portion of the repo's original [Astro source](https://github.com/adg-cloud/astro). Multiple links for the same Astro channel become mirrors, not duplicate menu entries. The published playlist is never imported as a source.
2. Probe HLS/DASH through to recognizable media segments, or check the bytes of a direct stream. An HTTP 200, a manifest alone, subtitles on a protected DASH presentation, and unverified ciphertext are not enough. Standard HLS AES-128 is supported only if the playlist supplies an anonymous key and the decrypted segment contains real media. Preserve supported User-Agent and Referer options used to verify playback.
   - Restored Astro relays and the additional Malaysian feeds also need a live HLS playlist or non-DRM DASH manifest, decodable moving video, and an audio track. The build checks for offline or preview slates and blocks specific routes found carrying the wrong station. Sampling cannot guarantee the programme, language, or channel identity remains unchanged all day.
3. Keep a working primary to avoid unnecessary churn. If it fails, switch to a verified mirror. A bounded state pool retains known candidates across upstream outages and revisits unresponsive hosts with rotating samples. Each probe has a request, byte and elapsed-time budget; concurrency is also capped per host.
4. Recheck a random sample of the selected playback profiles. If fewer than 90% pass, the new catalog is empty, global coverage falls below 78% of the prior release, or a country with at least 30 feeds falls below 55% of what the sources can still supply, keep the last release and mark the run failed. When the published release is more than 6 hours old the country gate is relaxed (60% floor) and the smaller healthy build is published, so a bad day cannot freeze the playlist; the next successful run compares against the new baseline. A Movies or Sports list that goes empty or falls below 55% of its prior reviewed lineup also holds the release. Check the [Actions run](https://github.com/whizshounen/iptv-world/actions/workflows/self-heal.yml) for the hold reason.
5. Re-probe the reviewed [category routes](genre-sources.json) for live HLS/DASH and real media segments. Keep one URL per station; prefer its last working URL and switch to a reviewed alternate when needed. The review list records the station, expected feed language, and a broadcaster or distributor reference.

GitHub Actions targets a three-hour cadence. Scheduled runs can be delayed by GitHub. A successful run publishes the complete release in a normal Git commit; a failed or stale run cannot overwrite it.

## Scope

No account URLs, DRM license directives, or whole third-party bundles are published. The country views use catalog-backed streams and scoped Astro entries; the category views use a separately reviewed set of broadcaster and distributor feeds. We do not bypass login, regional restrictions or DRM. A stream checked from the runner may still be geo-blocked locally, off air, encrypted or incompatible with a particular player. Media signature checks are not a full decode or a guarantee of stream rights or uptime.

Country files are under `by-country/` and category files are under `by-category/`. The `dist/world.m3u` URL and its country grouping are unchanged.

## Run and test

```bash
python3 -m unittest discover -s tests -v
python3 build.py --root /tmp/iptv-preview --threads 120
python3 verify.py /tmp/iptv-preview/dist/world.m3u 100
```

Requires Python 3.12+ and no Python packages. Install FFmpeg (with `ffprobe`) and Tesseract with English data for the Malaysian content audit. Install OpenSSL to verify HLS with standard AES-128 transport encryption; otherwise those candidates are skipped. `--root` keeps the preview's candidate state and outputs apart from the checkout. Run without it to rebuild `dist/` and `state.json.gz` locally. The tests cover primary failure, cached mirror failover during upstream loss, rejection of a bad release, and recovery after the outage.
