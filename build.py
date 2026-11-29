#!/usr/bin/env python3
"""
IPTV world playlist builder with self-healing.

Pipeline:  fetch sources -> normalize -> pool candidates per channel
           -> probe in parallel (multi-UA fallback) -> keep alive
           -> merge into one M3U -> publish

Self-heal comes from two things:
  1. state.json keeps EVERY candidate URL ever seen for a channel, so a dead
     primary is replaced by the next working mirror on the following run.
  2. Re-running rebuilds from scratch against live sources; nothing is frozen.
"""
import gzip, json, os, re, ssl, sys, time, unicodedata
import concurrent.futures as cf
import urllib.request, urllib.error
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, "state.json.gz")
STATE_VERSION = 3   # bump = discard old channel keys
OUT = os.path.join(ROOT, "dist")
TIMEOUT = 8
EPG_TIMEOUT = 12
THREADS = int(os.environ.get("THREADS", "200"))

SSLCTX = ssl.create_default_context()
SSLCTX.check_hostname = False
SSLCTX.verify_mode = ssl.CERT_NONE

UA_VLC = "VLC/3.0.20 LibVLC/3.0.20"
UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36")
OK_STATUS = {200, 206, 301, 302, 303, 307, 308}

# ---------------------------------------------------------------- sources
SOURCES = [
    # priority 0 = preferred when the same channel exists in several sources
    dict(name="adg-astro", prio=0, group_default="Astro MY", refresh=True,
         url="https://raw.githubusercontent.com/adg-cloud/astro/main/astro.m3u"),
    dict(name="iptv9mirror", prio=1, group_default="Malaysia", refresh=True,
         url="https://raw.githubusercontent.com/mirrorlink-dev/iptv9mirror/main/iptv9mirror"),
    dict(name="astx", prio=2, group_default="Malaysia", refresh=True,
         url="https://raw.githubusercontent.com/cheapiptv/ASTX/main/090922"),
    dict(name="izamsyah-astro", prio=1, group_default="Astro MY", refresh=True,
         url="https://raw.githubusercontent.com/izamsyah/astro-test/main/ASTRO%20MALAYSIA"),
    dict(name="izamsyah-my", prio=2, group_default="Malaysia", refresh=True,
         url="https://raw.githubusercontent.com/izamsyah/astro-test/main/Malaysia%20channel"),
    dict(name="iptv-org", prio=3, group_default="Undefined", refresh=True,
         url="https://iptv-org.github.io/iptv/index.m3u"),
    # previous build = memory of the last heal (keeps all surviving mirrors)
    dict(name="prev", prio=2, group_default=None, refresh=True,
         url="file://" + (os.path.join(ROOT, "prev.m3u")
                           if os.path.exists(os.path.join(ROOT, "prev.m3u"))
                           else os.path.join(OUT, "world.m3u"))),
]

ATTR = re.compile(r'([\w-]+)="([^"]*)"')

# Curated broadcast-network classifiers. Only explicit network names/aliases are
# promoted; unrecognized stations keep their source genre group instead of being
# guessed into a potentially wrong brand. Order matters: specific brands first.
BRAND_RULES = [
    ("Al Jazeera", r"\bal\s*jazeera\b"), ("Al Arabiya", r"\bal\s*arabiya\b"),
    ("National Geographic", r"\b(?:national\s+geographic|nat\s*geo)\b"),
    ("Cartoon Network", r"\bcartoon\s+network\b"), ("Food Network", r"\bfood\s+network\b"),
    ("Animal Planet", r"\banimal\s+planet\b"), ("Comedy Central", r"\bcomedy\s+central\b"),
    ("France 24", r"\bfrance\s*24\b"), ("TV5MONDE", r"\btv5\s*monde\b"),
    ("Nickelodeon", r"\bnick(?:elodeon)?(?:\s+jr)?\b"),
    ("Warner Bros.", r"\bwarner\s*(?:bros?\.?|tv|channel)\b"),
    ("Discovery", r"\bdiscovery(?:\s+(?:channel|science|turbo|world|family))?\b"),
    ("Disney", r"\bdisney(?:\s+(?:channel|junior|xd))?\b"),
    ("ESPN", r"\bespn(?:\s*\d+|\s+deportes)?\b"), ("beIN SPORTS", r"\bbein\s*sports?\b"),
    ("Fox Sports", r"\bfox\s*sports?\b"), ("Sky", r"\bsky\s+(?:news|sports?|cinema|showtime|one|atlantic)\b"),
    ("HBO", r"\bhbo(?:\s+(?:2|family|signature|hits|mundi|pop))?\b"),
    ("National Geographic", r"\bnatgeo\b"), ("Paramount", r"\bparamount(?:\s*\+|\s+network)?\b"),
    ("Nickelodeon", r"\bnick(?:elodeon)?\b"), ("Sony", r"\bsony(?:\s+(?:one|max|pix|wah|sabon))?\b"),
    ("CNN", r"\bcnn(?:\s+(?:international|en\s+espanol|prima))?\b"),
    ("BBC", r"\bbbc(?:\s+(?:news|world|america|two|three|four|earth|entertainment))?\b"),
    ("Fox", r"\bfox(?:\s+(?:news|business))?\b"), ("MTV", r"\bmtv(?:\s+(?:live|hits|music))?\b"),
    ("CNBC", r"\bcnbc\b"), ("Bloomberg", r"\bbloomberg\b"), ("MSNBC", r"\bmsnbc\b"),
    ("Euronews", r"\beuronews\b"), ("Deutsche Welle", r"\b(?:dw|deutsche\s+welle)\b"),
    ("NHK", r"\bnhk\b"), ("CCTV", r"\bcctv\b"), ("CGTN", r"\bcgtn\b"),
    ("Al Jazeera", r"\baj\s*\+?\b"), ("RT", r"\brt\s+(?:news|documentary)\b"),
    ("TRT", r"\btrt\s*(?:world|1|2|haber|avaz)?\b"), ("Astro", r"\bastro\b"),
    ("Eurosport", r"\beurosport\b"), ("DAZN", r"\bdazn\b"), ("Sky", r"\bsky\b"),
    ("Zee", r"\bzee(?:\s+(?:tv|cinema|news|business))?\b"),
    ("Colors", r"\bcolors?(?:\s+(?:tv|cineplex|infinity))?\b"),
    ("Star", r"\bstar\s+(?:sports?|plus|gold|movies?|vijay|maa)\b"),
    ("Sun TV", r"\bsun\s*(?:tv|music|news|life|movies?)\b"),
    ("AXN", r"\baxn\b"), ("AMC", r"\bamc(?:\s+networks?)?\b"),
    ("Showtime", r"\bshowtime\b"), ("Cinemax", r"\bcinemax\b"), ("Starz", r"\bstarz\b"),
    ("TLC", r"\btlc\b"), ("HGTV", r"\bhgtv\b"), ("History", r"\bhistory(?:\s+channel)?\b"),
    ("Lifetime", r"\blifetime\b"), ("Hallmark", r"\bhallmark\b"),
    ("Telemundo", r"\btelemundo\b"), ("Univision", r"\bunivision\b"),
    ("TVB", r"\btvb\b"), ("Rai", r"\brai\s*\d*\b"), ("Globo", r"\bglobo\b"),
    ("Univision", r"\btelevisa\b"), ("TNT", r"\btnt\b"), ("TBS", r"\btbs\b"),
    ("National Geographic", r"\bnationalgeo\b"),
]
BRAND_RULES = [(brand, re.compile(pattern, re.I)) for brand, pattern in BRAND_RULES]


def brand_for(name, tvg_id=""):
    text = f"{name} {tvg_id}".casefold()
    for brand, pattern in BRAND_RULES:
        if pattern.search(text):
            return brand
    return ""


def norm_line(l):
    """adg-cloud uses ### prefixes to stop players auto-parsing."""
    if l.startswith("###"):
        body = l[3:]
        return body if body.lower().startswith("http") else "#" + body
    return l


def fetch(url):
    if url.startswith("file://"):
        p = url[7:]
        if not os.path.exists(p):
            return ""
        return open(p, encoding="utf-8", errors="ignore").read()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA_BROWSER})
        with urllib.request.urlopen(req, timeout=45, context=SSLCTX) as r:
            return r.read().decode("utf-8", "ignore")
    except Exception as e:
        print(f"  !! fetch failed {url}: {e}", file=sys.stderr)
        return ""


def parse(text, src):
    """Generic tolerant M3U parser -> list of entry dicts."""
    lines = [norm_line(l.strip()) for l in text.replace("\r", "").split("\n")]
    entries, pending = [], None
    for l in lines:
        if not l:
            continue
        if l.startswith("#EXTINF"):
            if pending:
                entries.append(pending)
            attrs = dict(ATTR.findall(l))
            name = l.rsplit(",", 1)[-1].strip() if "," in l else ""
            pending = dict(
                name=name,
                tvg_id=attrs.get("tvg-id", "").strip(),
                logo=attrs.get("tvg-logo", "") or attrs.get("tvg-name", ""),
                group=attrs.get("group-title", "").strip(),
                src=src, opts=[], url=None)
            if pending["logo"] and not pending["logo"].startswith("http"):
                pending["logo"] = ""
        elif l.startswith("#EXTVLCOPT") or l.startswith("#KODIPROP") or l.startswith("#EXTGRP"):
            if pending:
                if l.startswith("#EXTGRP:"):
                    pending["group"] = l.split(":", 1)[1].strip() or pending["group"]
                else:
                    pending["opts"].append(l)
        elif l.startswith("#"):
            continue
        elif re.match(r'^(https?|rtmp|rtsp|udp|rtp)://', l, re.I):
            if pending:
                pending["url"] = l
                entries.append(pending)
                pending = None
    if pending:
        entries.append(pending)
    return [e for e in entries if e.get("url") and e.get("name")]


def safe_candidate_url(url, source=""):
    """Do not republish credential-bearing URLs. One supplied source exposes
    a shared IPTV username/password in every URL; public output/state must not
    preserve that access material."""
    try:
        p = urlsplit(url)
        if p.username or p.password:
            return False
        if p.hostname and p.hostname.lower() == "103.196.177.230":
            return False
    except Exception:
        return False
    return source != "adg-roch"


def chan_key(e):
    """Channel identity.

    tvg-id alone is not safe: adg-cloud/astro repeats tvg-id="100.astro" on every
    channel that sits on LCN 100 (XiLele, Scream, Heroes...), so keying on it
    silently merged ~230 distinct channels into 22. Name is the primary signal,
    tvg-id only refines it; both must match to merge.
    """
    n = unicodedata.normalize("NFKD", e["name"].lower())
    n = re.sub(r"[^a-z0-9]+", "", n)
    if not n:
        n = unicodedata.normalize("NFKD", (e.get("tvg_id") or "").lower())
        n = re.sub(r"[^a-z0-9]+", "", n)
    tid = (e.get("tvg_id") or "").split("@")[0].strip().lower()
    if not tid or tid in ("-", "none", "null", "0"):
        return "nm:" + n
    return f"{n}|{tid}"


# ---------------------------------------------------------------- probing
def request_bytes(url, ua, limit=4096):
    """Fetch a bounded range; return (body, final_url, content_type)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": ua, "Range": f"bytes=0-{limit - 1}",
        "Accept": "*/*", "Connection": "close"})
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=SSLCTX) as r:
        if r.status not in OK_STATUS:
            raise RuntimeError(f"HTTP {r.status}")
        return r.read(limit), r.geturl(), r.headers.get("Content-Type", "")


def media_payload(body, ctype):
    """Reject HTML/login/JSON error bodies and empty responses."""
    if len(body) < 128:
        return False
    start = body[:512].lstrip().lower()
    if start.startswith((b"<!doctype html", b"<html", b"{\"error", b"{\"message")):
        return False
    if "text/html" in ctype.lower() or "application/json" in ctype.lower():
        return False
    return True


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _children(node, tag):
    return [x for x in list(node) if _local(x.tag) == tag]


def dash_segment_urls(body, final_url):
    """Extract likely live media-segment URLs from an MPD (SegmentTemplate,
    SegmentList and BaseURL). Return a short ordered candidate list."""
    root = ET.fromstring(body)
    periods = _children(root, "Period")
    if not periods:
        periods = [root]
    for period in periods:
        period_base = next((x.text.strip() for x in _children(period, "BaseURL") if x.text), "")
        purl = urljoin(final_url, period_base) if period_base else final_url
        for adapt in _children(period, "AdaptationSet"):
            adapt_base = next((x.text.strip() for x in _children(adapt, "BaseURL") if x.text), "")
            aurl = urljoin(purl, adapt_base) if adapt_base else purl
            reps = _children(adapt, "Representation") or [adapt]
            for rep in reps:
                rep_base = next((x.text.strip() for x in _children(rep, "BaseURL") if x.text), "")
                rurl = urljoin(aurl, rep_base) if rep_base else aurl
                templates = _children(rep, "SegmentTemplate") or _children(adapt, "SegmentTemplate") or _children(period, "SegmentTemplate")
                if templates:
                    t = templates[0]
                    media = t.attrib.get("media")
                    if not media:
                        continue
                    rid = rep.attrib.get("id", "")
                    bw = rep.attrib.get("bandwidth", "")
                    start = int(t.attrib.get("startNumber", "1"))
                    timeline = next(iter(_children(t, "SegmentTimeline")), None)
                    times = [0]
                    if timeline is not None:
                        ss = _children(timeline, "S")
                        if ss:
                            last = ss[-1]
                            tm = int(last.attrib.get("t", "0"))
                            rep_count = int(last.attrib.get("r", "0"))
                            times = [tm]
                            if rep_count > 0:
                                start += rep_count
                    else:
                        duration = int(t.attrib.get("duration", "0"))
                        times = [0, duration] if duration else [0]
                    for number, tm in ((start, times[0]), (max(1, start - 1), times[0])):
                        u = re.sub(r"\$RepresentationID\$", rid, media)
                        u = re.sub(r"\$Bandwidth\$", bw, u)
                        u = re.sub(r"\$Number(?:%0(\d+)d)?\$", lambda m: str(number).zfill(int(m.group(1) or 0)), u)
                        u = re.sub(r"\$Time\$", str(tm), u).replace("$$", "$")
                        yield urljoin(rurl, u)
                seglists = _children(rep, "SegmentList") or _children(adapt, "SegmentList") or _children(period, "SegmentList")
                if seglists:
                    for su in _children(seglists[0], "SegmentURL")[:2]:
                        media = su.attrib.get("media")
                        if media:
                            yield urljoin(rurl, media)
                if rep_base and not templates and not seglists:
                    yield rurl


def validate_url(url, uas):
    """Do not trust a manifest's 200 alone. For HLS/DASH, fetch a media
    segment too; for raw streams, validate non-error media bytes."""
    last = "unavailable"
    for ua in uas:
        try:
            body, final, ctype = request_bytes(url, ua)
            text = body[:8192].decode("utf-8", "replace")
            stripped = text.lstrip()
            # HLS: resolve master -> media playlist -> real segment.
            if stripped.startswith("#EXTM3U") or "mpegurl" in ctype.lower():
                # Some provider master manifests contain long signed subtitle
                # URLs before the video variants; re-fetch a larger range only
                # when the initial bounded read did not include any media URI.
                if not any(x.strip() and not x.lstrip().startswith("#")
                           for x in text.splitlines()):
                    body, final, ctype = request_bytes(url, ua, 65536)
                    text = body.decode("utf-8", "replace")
                lines = [x.strip() for x in text.splitlines() if x.strip()]
                next_uri = None
                for i, line in enumerate(lines[:-1]):
                    if line.startswith("#EXT-X-STREAM-INF"):
                        next_uri = lines[i + 1]
                        break
                if next_uri:
                    vbody, vfinal, _ = request_bytes(urljoin(final, next_uri), ua)
                    vtext = vbody.decode("utf-8", "replace")
                    lines = [x.strip() for x in vtext.splitlines() if x.strip()]
                    final = vfinal
                segments = [x for x in lines if not x.startswith("#")]
                if not segments:
                    last = "empty HLS playlist"
                    continue
                # Try first two segments, tolerating a stale edge segment.
                for seg in segments[:2]:
                    try:
                        b, _, ct = request_bytes(urljoin(final, seg), ua, 2048)
                        if media_payload(b, ct):
                            return True, "hls-segment"
                    except Exception as ex:
                        last = str(ex)
                last = "HLS segments unavailable"
                continue
            # DASH: parse MPD and fetch a segment, not just the XML manifest.
            if "<mpd" in stripped[:600].lower() or "dash" in ctype.lower() or url.lower().split("?")[0].endswith(".mpd"):
                try:
                    segments = list(dash_segment_urls(body, final))
                except Exception as ex:
                    last = f"invalid MPD: {ex}"
                    continue
                for seg in segments[:4]:
                    try:
                        b, _, ct = request_bytes(seg, ua, 2048)
                        if media_payload(b, ct):
                            return True, "dash-segment"
                    except Exception as ex:
                        last = str(ex)
                last = last if last != "unavailable" else "DASH segments unavailable"
                continue
            if media_payload(body, ctype):
                return True, "raw-media"
            last = "non-media response"
        except Exception as ex:
            last = str(ex)
    return False, last


def check(item):
    url, uas = item
    ok, reason = validate_url(url, uas)
    return url, ok, reason, 0.0


def uas_for(entry):
    uas = []
    for o in entry.get("opts", []):
        m = re.search(r'-user-agent=(.+)', o)
        if m and "--" not in o:
            uas.append(m.group(1).strip())
    for u in (UA_VLC, UA_BROWSER):
        if u not in uas:
            uas.append(u)
    return uas[:3]


def epg_is_valid(url):
    """Keep only XMLTV-looking EPG feeds; a 404 in url-tvg creates noisy
    guide failures in players even when the video streams are healthy."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA_BROWSER,
                                                    "Range": "bytes=0-4095"})
        with urllib.request.urlopen(req, timeout=EPG_TIMEOUT, context=SSLCTX) as r:
            if r.status not in OK_STATUS:
                return False
            data = r.read(4096)
        if data.startswith(bytes.fromhex("1f8b")): 
            return True
        start = data.lstrip().lower()
        return start.startswith((b"<?xml", b"<tv", b"<epg"))
    except Exception as e:
        print(f"  [epg] skip {url}: {e}", flush=True)
        return False


def host_of(url):
    m = re.match(r'^[a-z]+://([^/:]+)', url, re.I)
    return m.group(1).lower() if m else url


def probe_all(jobs):
    """Two-phase probe with per-host circuit breaker.

    Phase 1 samples up to 3 urls per host. A host that answers nothing is a dead
    server, not a dead channel list, so its remaining urls are skipped instead of
    burning the whole timeout budget. Any host with >=1 hit gets fully probed.
    """
    by_host = {}
    for u in jobs:
        by_host.setdefault(host_of(u), []).append(u)
    # bigger hosts get proportionally more samples: a 5k-url host must not be
    # written off because three unlucky paths 404'd (Astro paths churn, ~10%
    # are stale at any time). Also never sample fewer than 5 for a big host.
    samples = {h: us[:max(5, len(us) // 8)] if len(us) > 5 else us
               for h, us in by_host.items()}
    print(f"[probe] {len(jobs)} urls across {len(by_host)} hosts; "
          f"sampling {sum(len(v) for v in samples.values())}", flush=True)
    alive = {}
    with cf.ThreadPoolExecutor(THREADS) as ex:
        for url, ok, code, dt in ex.map(check, [(u, jobs[u]) for us in samples.values() for u in us]):
            if ok:
                alive[url] = dt
    dead_hosts = {h for h, us in samples.items() if not any(u in alive for u in us)}
    print(f"[probe] {len(dead_hosts)} dead hosts dropped, "
          f"{sum(len(by_host[h]) for h in dead_hosts)} urls skipped", flush=True)
    rest = [u for h, us in by_host.items() if h not in dead_hosts for u in us if u not in alive]
    print(f"[probe] full probe of {len(rest)} urls, {THREADS} threads", flush=True)
    t0, done = time.time(), 0
    with cf.ThreadPoolExecutor(THREADS) as ex:
        for url, ok, code, dt in ex.map(check, [(u, jobs[u]) for u in rest]):
            if ok:
                alive[url] = dt
            done += 1
            if done % 500 == 0:
                print(f"  {done}/{len(rest)}  alive={len(alive)}  "
                      f"{time.time()-t0:.0f}s", flush=True)
    return alive


# ---------------------------------------------------------------- main
def main():
    os.makedirs(OUT, exist_ok=True)
    state = {}
    if os.path.exists(STATE):
        try:
            state = json.load(gzip.open(STATE, "rt", encoding="utf-8"))
        except Exception as e:
            print(f"  !! unreadable state: {e}", file=sys.stderr)
    elif os.path.exists(os.path.join(ROOT, "state.json")):
        state = json.load(open(os.path.join(ROOT, "state.json")))
    if state.get("version") != STATE_VERSION:
        if state:
            print("[state] schema changed, starting fresh")
        state = {}
    # Scrub legacy mirror URLs containing shared service credentials before
    # they can be re-emitted or copied to the public state archive.
    removed_sensitive = 0
    for k in list(state.get("channels", {})):
        rec = state["channels"][k]
        cands = rec.get("cands", {})
        for u in list(cands):
            if not safe_candidate_url(u, cands[u].get("src", "")):
                del cands[u]
                removed_sensitive += 1
        if not cands:
            del state["channels"][k]
    if removed_sensitive:
        print(f"[state] removed {removed_sensitive} credential-bearing candidates")
    pool, seen_epg = {}, []

    for src in SOURCES:
        print(f"[fetch] {src['name']}")
        text = fetch(src["url"])
        if not text.lstrip().startswith("#EXTM3U") and "#EXTINF" not in text:
            print(f"  !! {src['name']}: unusable payload, keeping old state")
            continue
        m = re.search(r'(?:x-tvg-url|url-tvg)="([^"]+)"', text)
        if m:
            seen_epg.append((src["prio"], m.group(1)))
        ents = parse(text, src["name"])
        print(f"  {len(ents)} entries")
        for e in ents:
            if not safe_candidate_url(e["url"], e["src"]):
                continue
            if not e["group"]:
                e["group"] = src["group_default"] or "Other"
            k = chan_key(e)
            rec = pool.setdefault(k, dict(name=e["name"], group=e["group"],
                                          category=e["group"], brand="",
                                          logo=e["logo"], tvg_id=e["tvg_id"],
                                          cands={}))
            c = rec["cands"].setdefault(e["url"], dict(src=e["src"], prio=src["prio"],
                                                       opts=e["opts"]))
            if src["prio"] < c["prio"]:
                c["prio"], c["src"], c["opts"] = src["prio"], e["src"], e["opts"]
            if not rec["logo"] and e["logo"]:
                rec["logo"] = e["logo"]
            if not rec["tvg_id"] and e["tvg_id"]:
                rec["tvg_id"] = e["tvg_id"]

    # ---- carry over healed knowledge from previous runs
    carried = 0
    for k, old in state.get("channels", {}).items():
        if k in pool:
            for u, c in old.get("cands", {}).items():
                if u not in pool[k]["cands"]:
                    pool[k]["cands"][u] = c
                    carried += 1
        else:
            pool[k] = old
    print(f"[state] carried {carried} historical candidates")

    # The IPTVnator group sidebar is driven only by group-title. Promote
    # confidently recognized broadcaster networks into explicit brand groups;
    # keep each original category for the alternate genre playlist.
    for rec in pool.values():
        category = rec.get("category") or rec.get("group") or "Other"
        if category.casefold() in ("undefined", "uncategorized", "none"):
            category = "Other"
        rec["category"] = category
        brand = brand_for(rec.get("name", ""), rec.get("tvg_id", ""))
        rec["brand"] = brand
        rec["group"] = f"Brand · {brand}" if brand else category

    jobs = {}
    for k, rec in pool.items():
        for u, c in rec["cands"].items():
            jobs[u] = uas_for(dict(opts=c.get("opts", [])))
    print(f"[probe] {len(jobs)} unique urls")
    alive = probe_all(jobs)
    print(f"[probe] done -> {len(alive)} live streams")

    # ---- build playlist
    out = []
    stats = dict(total_channels=len(pool), live_channels=0, live_urls=len(alive),
                 sources=len(SOURCES))
    epg = []
    for p, urls in seen_epg:
        for u in re.split(r',\s*', urls):
            u = u.strip()
            if u and u not in epg and not u.endswith(("pg.xml",)) and " " not in u:
                epg.append(u)
    epg = [u for u in epg if epg_is_valid(u)]
    stats["epg_sources"] = len(epg)

    recs = []
    for k, rec in pool.items():
        live = [(u, c) for u, c in rec["cands"].items() if u in alive]
        rec["live"] = [u for u, _ in live]
        if not live:
            rec["status"] = "dead"
            continue
        live.sort(key=lambda uc: (uc[1]["prio"], alive[uc[0]]))
        u, c = live[0]
        rec["status"] = "live"
        rec["backups"] = [x for x, _ in live[1:6]]
        recs.append((rec, u, c))

    # one URL must appear once: the same stream reachable under two names (or
    # two tvg-ids) otherwise shows up twice in the player's guide
    best = {}
    pre_dedupe = len(recs)
    for rec, u, c in recs:
        prev = best.get(u)
        rank = (c["prio"], rec["group"].lower() == "undefined", rec["name"].lower())
        if prev is None or rank < prev[0]:
            best[u] = (rank, (rec, u, c))
    recs = [v[1] for v in best.values()]
    stats["dupes_collapsed"] = pre_dedupe - len(recs)
    stats["live_channels"] = len(recs)
    stats["playlist_entries"] = len(recs)
    brand_channels = [rec for rec, _, _ in recs if rec.get("brand")]
    stats["brand_channels"] = len(brand_channels)
    stats["brand_groups"] = len({rec["brand"] for rec in brand_channels})

    recs.sort(key=lambda r: (r[0]["group"].lower(), r[0]["name"].lower()))
    hdr = "#EXTM3U"
    if epg:
        hdr += ' url-tvg="' + ",".join(epg[:6]) + '"'
    out.append(hdr)
    out.append('#PLAYLIST: IPTV World (self-healing) - '
               f'{stats["live_channels"]} live channels - built {time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}')
    last_group = None
    for rec, u, c in recs:
        if rec["group"] != last_group:
            last_group = rec["group"]
            out.append(f'#GROUP-MARKER group-title="{last_group}"')
        logo = rec["logo"]
        attrs = f'tvg-id="{rec["tvg_id"]}" tvg-name="{rec["name"]}"'
        if logo:
            attrs += f' tvg-logo="{logo}"'
        attrs += f' group-title="{rec["group"]}"'
        out.append(f'#EXTINF:-1 {attrs},{rec["name"]}')
        for o in c.get("opts", []):
            out.append(o)
        out.append(u)

    m3u = "\n".join(out) + "\n"
    m3u = "\n".join(l for l in m3u.split("\n") if not l.startswith("#GROUP-MARKER"))
    with open(os.path.join(OUT, "world.m3u"), "w", encoding="utf-8") as f:
        f.write(m3u)

    # Keep the source's genre/category organization as a second playlist.
    category_path = os.path.join(OUT, "world-by-category.m3u")
    with open(category_path, "w", encoding="utf-8") as f:
        f.write(hdr + "\n")
        for rec, u, c in recs:
            a = f'tvg-id="{rec["tvg_id"]}" tvg-name="{rec["name"]}"'
            if rec["logo"]:
                a += f' tvg-logo="{rec["logo"]}"'
            a += f' group-title="{rec["category"]}"'
            f.write(f'#EXTINF:-1 {a},{rec["name"]}\n')
            for o in c.get("opts", []):
                f.write(o + "\n")
            f.write(u + "\n")

    # Brand-grouped playlist split (one M3U per brand/category group).
    cats = {}
    for rec, u, c in recs:
        cats.setdefault(re.sub(r"[^A-Za-z0-9_-]+", "_", rec["group"]) or "Other", []).append((rec, u, c))
    group_dir = os.path.join(OUT, "by-group")
    os.makedirs(group_dir, exist_ok=True)
    for old in os.listdir(group_dir):
        if old.endswith(".m3u"):
            os.unlink(os.path.join(group_dir, old))
    for g, items in cats.items():
        p = os.path.join(OUT, "by-group", f"{g}.m3u")
        with open(p, "w", encoding="utf-8") as f:
            f.write(hdr + "\n")
            for rec, u, c in items:
                a = f'tvg-id="{rec["tvg_id"]}" tvg-name="{rec["name"]}"'
                if rec["logo"]:
                    a += f' tvg-logo="{rec["logo"]}"'
                a += f' group-title="{rec["group"]}"'
                f.write(f'#EXTINF:-1 {a},{rec["name"]}\n')
                for o in c.get("opts", []):
                    f.write(o + "\n")
                f.write(u + "\n")
    stats["groups"] = len(cats)

    with gzip.open(STATE, "wt", encoding="utf-8", compresslevel=6) as f:
        json.dump(dict(version=STATE_VERSION,
                       built=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                       stats=stats, channels=pool), f)
    json.dump(stats, open(os.path.join(OUT, "stats.json"), "w"), indent=2)
    print("[out]", json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
