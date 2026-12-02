# IPTV World

A self-healing M3U catalog of public streams, with **one group per country** in the world playlist. Import it into an IPTV player such as VLC or IPTVnator:

```text
https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/world.m3u
```

The world playlist lists countries and their channels A–Z. M3U groups are flat; a player cannot infer nested folders from a `Country > Brand` label. For the **brand view**, import a country playlist instead: [Australia](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/au.m3u), [Malaysia](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/my.m3u), [United Kingdom](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/uk.m3u), [United States](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/us.m3u). These sort by brand, then channel name, with unclassified broadcasters last. Players may apply their own sorting.

- [Country and brand index](dist/index.json): country playlist paths and brand counts.
- [Health report](dist/stats.json): last successful check, coverage, probe counts, failovers and playback audit.
- [Malaysia playlist](https://raw.githubusercontent.com/whizshounen/iptv-world/main/dist/by-country/my.m3u): Astro and public Malaysian channels, including verified feeds from [RTMKlik](https://rtmklik.rtm.gov.my/) and [MYTV / Mana-Mana](https://mana2.my/). Astro relays carry a `[Subscription]` label; unreliable PPV slots are excluded. A language label describes the station's usual programming, not every broadcast. The [Malaysia coverage audit](docs/malaysia-coverage.md) records missing stations and official viewing options without putting web pages in the M3U.
- Country means the broadcaster's home country or territory in the upstream catalog, not where a stream can be watched. Channels without a known network appear under `Other broadcasters`. Distinct regional, language and timeshift feeds stay separate; technical SD/HD variants compete for one slot.

## How it heals

1. Refresh the public [IPTV-Org index](https://iptv-org.github.io/iptv/index.m3u), its metadata, and the Astro portion of the repo's original [Astro source](https://github.com/adg-cloud/astro). Multiple links for the same Astro channel become mirrors, not duplicate menu entries. The published playlist is never imported as a source.
2. Probe HLS/DASH through to recognizable media segments, or check the bytes of a direct stream. An HTTP 200, a manifest alone, subtitles on a protected DASH presentation, and unverified ciphertext are not enough. Standard HLS AES-128 is supported only if the playlist supplies an anonymous key and the decrypted segment contains real media. Preserve supported User-Agent and Referer options used to verify playback.
   - Restored Astro relays and the additional Malaysian feeds also need a live HLS playlist, decodable moving video, and an audio track. The build checks for offline or preview slates and blocks specific routes found carrying the wrong station. Sampling cannot guarantee the programme, language, or channel identity remains unchanged all day.
3. Keep a working primary to avoid unnecessary churn. If it fails, switch to a verified mirror. A bounded state pool retains known candidates across upstream outages and revisits unresponsive hosts with rotating samples. Each probe has a request, byte and elapsed-time budget; concurrency is also capped per host.
4. Recheck a random sample of the selected playback profiles. If fewer than 90% pass, the new catalog is empty, global coverage falls below 78% of the prior release, or a country with at least 30 feeds falls below 55%, keep the last release and mark the run failed. Check the [Actions run](https://github.com/whizshounen/iptv-world/actions/workflows/self-heal.yml) for the hold reason.

GitHub Actions targets a three-hour cadence. Scheduled runs can be delayed by GitHub. A successful run publishes the complete release in a normal Git commit; a failed or stale run cannot overwrite it.

## Scope

No account URLs, DRM license directives, or whole third-party bundles are published. Only catalog-backed streams and the scoped entries from the original Astro source are eligible for the M3U. We do not bypass login, regional restrictions or DRM. A stream checked from the runner may still be geo-blocked locally, off air, encrypted or incompatible with a particular player. Media signature checks are not a full decode or a guarantee of stream rights or uptime.

The old genre view and generated `by-group/` files are replaced by `by-country/`; the `dist/world.m3u` URL is unchanged.

## Run and test

```bash
python3 -m unittest discover -s tests -v
python3 build.py --root /tmp/iptv-preview --threads 120
python3 verify.py /tmp/iptv-preview/dist/world.m3u 100
```

Requires Python 3.12+ and no Python packages. Install FFmpeg (with `ffprobe`) and Tesseract with English data for the Malaysian content audit. Install OpenSSL to verify HLS with standard AES-128 transport encryption; otherwise those candidates are skipped. `--root` keeps the preview's candidate state and outputs apart from the checkout. Run without it to rebuild `dist/` and `state.json.gz` locally. The tests cover primary failure, cached mirror failover during upstream loss, rejection of a bad release, and recovery after the outage.
