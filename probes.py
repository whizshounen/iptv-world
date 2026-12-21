"""Bounded HTTP stream probes. A success means recognizable media bytes, not
that a player can decrypt or play the entire stream. No publication policy here.
"""

import http.client
import ipaddress
import math
import re
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timezone
from typing import NamedTuple
from urllib.parse import urldefrag, urljoin, urlsplit

UA_VLC = "VLC/3.0.20 LibVLC/3.0.20"
UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36")

TIMEOUT = 8
_PROBE_WINDOW = 18  # Stop starting requests after this elapsed time across all UAs.
_MANIFEST_LIMIT = 128 * 1024
_MAX_READ = 1_000_000  # Only the scoped video audit requests more than a probe prefix.
_MEDIA_LIMIT = 16 * 1024
_INITIAL_LIMIT = 4096
_REQUESTS_PER_UA = 16
_MAX_UAS = 3
_OPENSSL = shutil.which('openssl')
_NETWORK_ERRORS = (OSError, ValueError, http.client.HTTPException)


def safe_probe_url(url):
    """Accept HTTP(S) public-looking targets; no DNS or publication-policy checks."""
    if not isinstance(url, str) or not url.isascii() or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme not in ("http", "https") or not host or parts.username is not None or parts.port == 0:
            return False
        if not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]{1,5})?", parts.netloc):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            host = host.removesuffix(".")
            if parts.netloc.startswith("[") or "." not in host or host.endswith((
                ".localhost", ".local", ".localdomain", ".lan", ".internal", ".home.arpa",
            )):
                return False
            if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")):
                return False
            # libc accepts legacy octal/hex and shortened IPv4 literals too.
            try:
                socket.inet_aton(host)
            except OSError:
                return True
            return False
        if isinstance(address, ipaddress.IPv6Address):
            if address.is_site_local:
                return False
            address = address.ipv4_mapped or address
        return address.is_global and not (address.is_multicast or address.is_reserved)
    except ValueError:
        return False


def _resolve(base, uri):
    try:
        if not uri or uri.startswith("#") or re.search(r"[\s\x00-\x1f\x7f\\]", uri):
            return None
        result = urldefrag(urljoin(base, uri)).url
        return result if safe_probe_url(result) else None
    except ValueError:
        return None


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib's automatic redirect handler drains redirect bodies. Don't do
        # that; close each response and check the next target before opening it.
        return None


_SSL_CONTEXT = ssl.create_default_context()
_OPENER = urllib.request.build_opener(
    _NoRedirects(), urllib.request.HTTPSHandler(context=_SSL_CONTEXT)
)
_MAX_REDIRECTS = 4
_REDIRECT_STATUS = {301, 302, 303, 307, 308}


def _check_referrer(referrer):
    if referrer is not None and (not safe_probe_url(referrer) or len(referrer) > 8192):
        raise ValueError("invalid probe referrer")


def request_bytes(url, ua, limit=4096, *, referrer=None):
    """Return (body prefix, final URL, Content-Type), or raise a sanitized error."""
    return _request_range(url, ua, limit, referrer=referrer)


def _open_response(url, headers, deadline):
    seen = set()
    for _ in range(_MAX_REDIRECTS + 1):
        if url in seen:
            break
        seen.add(url)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("probe request timed out")
        req = urllib.request.Request(url, headers=headers)
        try:
            return _OPENER.open(req, timeout=remaining)
        except urllib.error.HTTPError as exc:
            with exc:
                if exc.code not in _REDIRECT_STATUS:
                    raise
                next_url = _resolve(url, exc.headers.get("Location", "") or exc.headers.get("URI", ""))
            if not next_url:
                raise OSError("invalid probe redirect")
            url = next_url
    raise OSError("probe redirect limit exceeded")


def _request_range(url, ua, limit, span=None, *, referrer=None):
    if not safe_probe_url(url):
        raise ValueError("invalid probe URL")
    if not isinstance(limit, int) or not 1 <= limit <= _MAX_READ:
        raise ValueError("invalid probe byte limit")
    if not isinstance(ua, str) or not ua or len(ua) > 1024 or not ua.isascii() or re.search(r"[\x00-\x1f\x7f]", ua):
        raise ValueError("invalid probe user agent")
    _check_referrer(referrer)
    start = 0 if span is None else span[0]
    end = start + limit - 1 if span is None else min(start + limit - 1, span[1])
    deadline = time.monotonic() + TIMEOUT
    headers = {"User-Agent": ua, "Range": f"bytes={start}-{end}", "Accept": "*/*",
               "Accept-Encoding": "identity", "Connection": "close"}
    if referrer is not None:
        headers["Referer"] = urldefrag(referrer).url
    try:
        with _open_response(urldefrag(url).url, headers, deadline) as response:
            final_url = response.geturl()
            if response.status not in (200, 206) or not safe_probe_url(final_url):
                raise OSError("invalid probe response")
            if start and response.status != 206:
                raise OSError("range not honored")
            if response.status == 206:
                content_range = response.headers.get("Content-Range", "")
                match = re.fullmatch(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20}|\*)", content_range, re.I)
                if (not match or int(match[1]) != start or not start <= int(match[2]) <= end
                        or (match[3] != "*" and int(match[2]) >= int(match[3]))):
                    raise OSError("unexpected response range")
                end = int(match[2])
            body = bytearray()
            while len(body) < end - start + 1:
                if time.monotonic() >= deadline:
                    raise TimeoutError("probe read timed out")
                chunk = response.read1(end - start + 1 - len(body))
                if not chunk:
                    break
                body.extend(chunk)
            return bytes(body), final_url, response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise OSError(f"probe HTTP status {exc.code}") from None
    except _NETWORK_ERRORS:
        raise OSError("probe request failed") from None


def _mpeg_ts(body):
    for stride, offset in ((188, 0), (192, 4), (204, 0)):
        if len(body) < offset + 2 * stride + 4:
            continue
        has_payload = False
        for pos in range(offset, offset + 3 * stride, stride):
            flags = body[pos + 3] & 0x30
            if body[pos] != 0x47 or not flags:
                break
            if flags & 0x20 and (pos + 4 >= len(body) or
                                (flags == 0x20 and body[pos + 4] != 183) or
                                (flags == 0x30 and body[pos + 4] > 182)):
                break
            pid = ((body[pos + 1] & 31) << 8) | body[pos + 2]
            has_payload |= pid != 0x1FFF and bool(flags & 0x10)
        else:
            if has_payload:
                return True
    return False


def _boxes(body, start, end):
    """Yield type and payload bounds for aligned boxes, including a last partial box."""
    while start + 8 <= end:
        size = int.from_bytes(body[start:start + 4], "big")
        tag = body[start + 4:start + 8]
        header = 8
        if size == 1:
            header = 16
            if start + header > end:
                break
            size = int.from_bytes(body[start + 8:start + 16], "big")
        elif size == 0:
            size = end - start
        if size < header:
            break
        yield tag, start + header, start + size
        start += size


def _iso_media(body):
    file_type = fragment = False
    for tag, data, end in _boxes(body, 0, len(body)):
        if tag == b"mdat":
            return (file_type or fragment) and min(len(body), end) - data >= 8
        if end > len(body):
            break
        if tag == b"ftyp":
            file_type = (end - data >= 8 and (end - data) % 4 == 0
                         and all(32 <= char <= 126 for char in body[data:data + 4]))
        elif tag == b"moof":
            mfhd = traf = False
            for child, lo, hi in _boxes(body, data, end):
                if hi > end:
                    break
                mfhd |= child == b"mfhd" and hi - lo == 8 and body[lo:lo + 4] == b"\0" * 4
                if child == b"traf":
                    leaves = {(kind, last - first >= 8) for kind, first, last in _boxes(body, lo, hi) if last <= hi}
                    traf |= (b"tfhd", True) in leaves and (b"trun", True) in leaves
            fragment = mfhd and traf
    return False


def _adts(body, pos):
    head = body[pos:pos + 7]
    if len(head) < 7 or head[0] != 0xFF or head[1] & 0xF6 != 0xF0:
        return None
    rate = (head[2] >> 2) & 15
    length = ((head[3] & 3) << 11) | (head[4] << 3) | (head[5] >> 5)
    header_size = 7 if head[1] & 1 else 9
    if rate < 13 and length > header_size and pos + header_size <= len(body):
        return length, (rate, head[2] >> 6)
    return None


def _mp3(body, pos):
    head = body[pos:pos + 4]
    if len(head) < 4 or head[0] != 0xFF or head[1] & 0xE6 != 0xE2:
        return None  # MPEG audio sync and Layer III
    version = (head[1] >> 3) & 3
    rate_index, bitrate_index = (head[2] >> 2) & 3, head[2] >> 4
    if version == 1 or rate_index == 3 or not 1 <= bitrate_index <= 14 or head[3] & 3 == 2:
        return None
    rates = ((32000, 40000, 48000, 56000, 64000, 80000, 96000, 112000, 128000,
              160000, 192000, 224000, 256000, 320000) if version == 3 else
             (8000, 16000, 24000, 32000, 40000, 48000, 56000, 64000, 80000,
              96000, 112000, 128000, 144000, 160000))
    sample_rate = (44100, 48000, 32000)[rate_index] >> {3: 0, 2: 1, 0: 2}[version]
    size = (144 if version == 3 else 72) * rates[bitrate_index - 1] // sample_rate
    return size + ((head[2] >> 1) & 1), (version, sample_rate)


def _ac3(body, pos):
    head = body[pos:pos + 7]
    if len(head) < 7 or head[:2] != b"\x0b\x77":
        return None
    bsid = head[5] >> 3
    rate = head[4] >> 6
    if bsid <= 10:  # AC-3: frame size code combines nominal bitrate and 44.1 kHz padding.
        code = head[4] & 63
        if code >= 38 or rate == 3:
            return None
        kbps = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256,
                320, 384, 448, 512, 576, 640)[code // 2]
        words = (2 * kbps, 320 * kbps // 147 + code % 2, 3 * kbps)[rate]
        return 2 * words, (bsid, rate)
    if 11 <= bsid <= 16 and head[2] >> 6 != 3:  # E-AC-3: frame size is explicit.
        size = 2 * (1 + ((head[2] & 7) << 8) + head[3])
        if size > 7 and (rate < 3 or (head[4] >> 4) & 3 != 3):
            return size, (bsid, rate)
    return None


def _audio(body):
    pos = 0
    while body[pos:pos + 3] == b"ID3":
        header = body[pos:pos + 10]
        if len(header) < 10 or header[3] not in (2, 3, 4) or any(x & 0x80 for x in header[6:]):
            return False
        size = sum(x << (7 * (3 - i)) for i, x in enumerate(header[6:]))
        pos += 10 + size + (10 if header[3] == 4 and header[5] & 0x10 else 0)
    for frame in (_adts, _mp3, _ac3):
        first = frame(body, pos)
        if first:
            second = frame(body, pos + first[0])
            if second and second[1] == first[1]:
                return True
    return False


def media_payload(body, ctype):
    """Check a prefix for MPEG-TS, ISO BMFF media, or framed AAC/MP3/AC-3 audio."""
    mime = (ctype or "").partition(";")[0].strip().lower()
    if mime in ("text/html", "application/xhtml+xml", "application/json") or mime.endswith("+json"):
        return False
    return _mpeg_ts(body) or _iso_media(body) or _audio(body)


class _Resource(NamedTuple):
    url: str
    span: tuple[int, int] | None = None
    encryption: tuple[str, int] | None = None


def _uint(text):
    if not re.fullmatch(r"[0-9]{1,19}", text):
        raise ValueError("invalid media integer")
    return int(text)


def _range(text):
    lo, _, hi = text.partition("-")
    start, end = _uint(lo), _uint(hi)
    if end < start:
        raise ValueError("invalid media range")
    return start, end


def _hls_lines(body, limit):
    text = body.decode("utf-8-sig", "replace")
    # At the read cap, the last URI might end halfway through a signed URL.
    if len(body) == limit and not text.endswith(("\n", "\r")):
        text = text.rpartition("\n")[0]
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    return lines[1:] if lines and lines[0] == "#EXTM3U" else None


_HLS_ATTR = re.compile(r'(?:^|,)([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_HLS_DURATION = re.compile(r"#EXTINF:[0-9]+(?:\.[0-9]+)?,")


def _hls_candidates(lines, base):
    # A master advertising a session key is out of scope for a clear stream.
    if any(line.startswith("#EXT-X-SESSION-KEY:") for line in lines):
        return [], []
    variants, audio = [], []
    segments = []
    pending = byte_range = previous = None
    gap = unsupported = False
    key_uri = key_iv = None
    sequence = 0
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = "variant"
        elif line.startswith("#EXT-X-MEDIA:"):
            attrs = dict(_HLS_ATTR.findall(line.partition(":")[2]))
            if attrs.get("TYPE") == "AUDIO":
                uri = attrs.get("URI", "")
                if uri.startswith('"') and uri.endswith('"') and (url := _resolve(base, uri[1:-1])):
                    audio.append(url)
        elif line.startswith("#EXTINF:"):
            pending = "segment" if _HLS_DURATION.match(line) else None
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                sequence = _uint(line.partition(":")[2])
            except ValueError:
                return [], []
        elif line.startswith("#EXT-X-KEY:"):
            attrs = dict(_HLS_ATTR.findall(line.partition(":")[2]))
            method = attrs.get('METHOD')
            key_uri = key_iv = None
            unsupported = method != 'NONE'
            if method == 'AES-128' and attrs.get('KEYFORMAT', '"identity"') == '"identity"':
                uri, iv = attrs.get('URI', ''), attrs.get('IV')
                if uri.startswith('"') and uri.endswith('"') and (iv is None or re.fullmatch(r'0[xX][a-fA-F0-9]{1,32}', iv)):
                    key_uri = _resolve(base, uri[1:-1])
                    key_iv = int(iv, 16) if iv else None
                    unsupported = key_uri is None
        elif line.startswith("#EXT-X-BYTERANGE:"):
            byte_range = line.partition(":")[2]
        elif line == "#EXT-X-GAP":
            gap = True
        elif not line.startswith("#"):
            url = _resolve(base, line)
            if pending == "variant" and url:
                variants.append(url)
            if pending == "segment":
                resource = None
                if url:
                    try:
                        span = None
                        if byte_range is not None:
                            length, sep, offset = byte_range.partition("@")
                            length = _uint(length)
                            if sep:
                                first = _uint(offset)
                            elif previous and previous.url == url and previous.span:
                                first = previous.span[1] + 1
                            else:
                                raise ValueError("missing HLS byte range offset")
                            if not length:
                                raise ValueError("empty HLS byte range")
                            span = first, first + length - 1
                        encryption = ((key_uri, sequence if key_iv is None else key_iv)
                                      if key_uri else None)
                        resource = _Resource(url, span, encryption)
                        if not gap and not unsupported and not (span and encryption):
                            segments.append(resource)
                    except ValueError:
                        pass
                previous = resource
                sequence += 1
            pending = byte_range = None
            gap = False
    # Keep some fallback airtime for a different variant/leaf, and try both ends
    # of a live window (the advertised edge sometimes isn't available yet).
    playlists = list(dict.fromkeys(variants))[:4]
    playlists += [url for url in dict.fromkeys(audio) if url not in playlists][:2]
    newest = list(dict.fromkeys(reversed(segments)))
    return playlists, newest[:2] + newest[-1:] if len(newest) > 2 else newest


def _children(node, name):
    return [child for child in node if child.tag.rsplit("}", 1)[-1] == name]


def _dash_bases(nodes, final_url):
    bases = [final_url]
    for node in nodes:
        local = [child.text.strip() for child in _children(node, "BaseURL") if child.text and child.text.strip()]
        if local:
            bases = list(dict.fromkeys(url for base in bases for uri in local if (url := _resolve(base, uri))))[:3]
    return bases


def _dash_address(nodes):
    mode, attrs, timeline, entries = None, {}, None, []
    for node in nodes:
        for name in ("SegmentTemplate", "SegmentList", "SegmentBase"):
            matches = _children(node, name)
            if not matches:
                continue
            if name != mode:
                mode, attrs, timeline, entries = name, {}, None, []
            description = matches[0]
            attrs.update(description.attrib)
            timeline = next(iter(_children(description, "SegmentTimeline")), timeline)
            entries = _children(description, "SegmentURL") or entries
            break
    return mode, attrs, timeline, entries


_DASH_TOKEN = re.compile(r"\$(RepresentationID|Bandwidth|Number|Time)(?:%0([1-9][0-9]?)d)?\$")


def _dash_substitute(template, rep, number, timestamp):
    values = {"RepresentationID": rep.get("id"), "Bandwidth": rep.get("bandwidth"),
              "Number": number, "Time": timestamp}
    parts = []
    pos = 0
    while (dollar := template.find("$", pos)) != -1:
        parts.append(template[pos:dollar])
        if template.startswith("$$", dollar):
            parts.append("$")
            pos = dollar + 2
            continue
        match = _DASH_TOKEN.match(template, dollar)
        if match is None or values[match[1]] is None:
            raise ValueError("unsupported DASH template token")
        width = int(match[2] or 0)
        if width > 20 or (width and match[1] == "RepresentationID"):
            raise ValueError("unsupported DASH template width")
        value = values[match[1]]
        parts.append(str(_uint(str(value))).zfill(width) if match[1] != "RepresentationID" else value)
        pos = match.end()
    return "".join(parts) + template[pos:]


_ISO_DURATION = re.compile(r"P(?:(\d{1,9})D)?(?:T(?:(\d{1,9})H)?(?:(\d{1,9})M)?(?:(\d{1,9}(?:\.\d{1,9})?)S)?)?")


def _seconds(text):
    match = _ISO_DURATION.fullmatch(text or "")
    if match and any(match.groups()):
        return sum(float(part or 0) * scale for part, scale in zip(match.groups(), (86400, 3600, 60, 1)))
    return None


def _periods(root):
    """Yield Period, presentation start, and duration (seconds if known)."""
    periods = _children(root, "Period")
    start = 0.0
    for i, period in enumerate(periods):
        explicit_start = _seconds(period.get("start"))
        if explicit_start is not None:
            start = explicit_start
        duration = _seconds(period.get("duration"))
        if duration is None and start is not None:
            end = (_seconds(periods[i + 1].get("start")) if i + 1 < len(periods)
                   else _seconds(root.get("mediaPresentationDuration")))
            if end is not None and end >= start:
                duration = end - start
        yield period, start, duration
        start = start + duration if start is not None and duration is not None else None


def _live_elapsed(root, period_start):
    if root.get("type") != "dynamic" or period_start is None:
        return None
    try:
        origin = datetime.fromisoformat(root.get("availabilityStartTime", "").replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - origin).total_seconds() - period_start)
    except (TypeError, ValueError, OverflowError):
        return None


def _dash_points(attrs, timeline, duration, elapsed):
    """Find a short tail of timeline runs without expanding repeats."""
    number = _uint(attrs.get("startNumber", "1"))
    end_number = _uint(attrs.get("endNumber", "9999999999999999999"))
    scale = _uint(attrs.get("timescale", "1"))
    offset = _uint(attrs.get("presentationTimeOffset", "0"))
    if not scale or end_number < number:
        return []
    if timeline is None:
        step = _uint(attrs.get("duration", "0"))
        # Duration-only addressing uses a simple sequence; if we know the live
        # clock, try the latest complete segment and its predecessor.
        idx = int(elapsed * scale) // step - 1 if elapsed is not None and step else 0
        if duration is not None and step:
            idx = min(idx, math.ceil(duration * scale / step) - 1)
        idx = max(0, min(end_number - number, idx))
        if idx:
            return [(number + idx, idx * step), (number + idx - 1, (idx - 1) * step)]
        if elapsed is None and step and number < end_number and (duration is None or duration * scale > step):
            return [(number, 0), (number + 1, step)]
        return [(number, 0)]

    rows = _children(timeline, "S")
    tail = deque(maxlen=2)
    tick = 0
    for i, row in enumerate(rows):
        if "t" in row.attrib:
            tick = _uint(row.get("t"))
        step = _uint(row.get("d", "0"))
        if not step:
            return []
        repeat = row.get("r", "0")
        if repeat == "-1":
            if i + 1 < len(rows):
                if "t" not in rows[i + 1].attrib:
                    return []
                end = _uint(rows[i + 1].get("t"))
                count = (end - tick + step - 1) // step
            elif duration is not None or elapsed is not None:
                ends = []
                if duration is not None:
                    ends.append((offset + math.ceil(duration * scale) - tick + step - 1) // step)
                if elapsed is not None:
                    ends.append((offset + int(elapsed * scale) - tick) // step)
                count = min(ends)
            else:
                count = 1  # Only the explicit start is known.
        else:
            count = _uint(repeat) + 1
        if count <= 0:
            break
        count = min(count, end_number - number + 1)
        for j in range(max(0, count - 2), count):
            tail.append((number + j, tick + j * step))
        number += count
        tick += count * step
        if number > end_number:
            break
    return list(reversed(tail))


def _dash_list_sources(entries, live):
    for entry in reversed(entries) if live else entries:
        try:
            span = _range(entry.attrib["mediaRange"]) if "mediaRange" in entry.attrib else None
        except ValueError:
            continue
        uri = entry.get("media", "").strip()
        if uri or span:
            yield uri, span


def _dash_kind(node):
    kind = node.get('contentType', '').casefold() or node.get('mimeType', '').split('/')[0].casefold()
    codecs = node.get('codecs', '').casefold()
    if kind in ('text', 'subtitle', 'subtitles') or codecs.startswith(('stpp', 'wvtt')):
        return 'text'
    return kind


def _dash_resources(body, final_url, *, live_only=False, with_init=False):
    if (not safe_probe_url(final_url) or len(body) > _MANIFEST_LIMIT or b"\0" in body
            or re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", body, re.I)):
        return []
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, ValueError, LookupError):
        return []
    if root.tag.rsplit("}", 1)[-1] != "MPD" or _children(root, "ContentProtection"):
        return []
    periods = list(_periods(root))
    live = root.get("type") == "dynamic"
    if live_only and not live:
        return []
    if live:
        periods.reverse()
    result, pairs = [], []
    checked = 0
    for period, period_start, duration in periods:
        if _children(period, "ContentProtection"):
            continue
        elapsed = _live_elapsed(root, period_start)
        adaptations = _children(period, 'AdaptationSet')
        has_video = any(_dash_kind(n) == 'video' for adapt in adaptations
                        for n in [adapt, *_children(adapt, 'Representation')])
        for adapt in adaptations:
            if _children(adapt, 'ContentProtection') or _dash_kind(adapt) == 'text':
                continue
            for rep in _children(adapt, 'Representation'):
                checked += 1
                if checked > 64:
                    return pairs if with_init else result
                kind = _dash_kind(rep) or _dash_kind(adapt)
                if (_children(rep, 'ContentProtection') or kind == 'text'
                        or (has_video and kind == 'audio' and not with_init)):
                    continue
                nodes = (root, period, adapt, rep)
                bases = _dash_bases(nodes, final_url)
                mode, attrs, timeline, entries = _dash_address(nodes)
                start = _uint(attrs.get("startNumber", "1"))
                try:
                    if mode == "SegmentTemplate":
                        media = attrs.get("media", "")
                        if not media:
                            continue
                        sources = [(_dash_substitute(media, rep, number, tick), None, number, tick)
                                   for number, tick in _dash_points(attrs, timeline, duration, elapsed)]
                    elif mode == "SegmentList":
                        sources = [(uri, span, start, 0) for uri, span in _dash_list_sources(entries, live)]
                    else:
                        # SegmentBase (or plain BaseURL) references a media file,
                        # not a directory; don't request init/index/license URLs.
                        sources = [("", None, start, 0)]
                except ValueError:
                    continue
                init_template = attrs.get("initialization", "") if with_init and mode == "SegmentTemplate" else ""
                selected = 0
                for uri, span, number, tick in sources:
                    before = len(result)
                    for base in bases:
                        if uri:
                            url = _resolve(base, uri)
                        else:
                            path = urlsplit(base).path
                            url = base if base != final_url and path and not path.lower().endswith(("/", ".mpd")) else None
                        if url and (resource := _Resource(url, span)) not in result:
                            result.append(resource)
                            if with_init:
                                init = None
                                if init_template:
                                    try:
                                        init = _resolve(base, _dash_substitute(init_template, rep, number, tick))
                                    except ValueError:
                                        init = None
                                pairs.append((init, resource, kind))
                            if len(result) == 24:
                                return pairs if with_init else result
                    if len(result) > before:
                        selected += 1
                        if selected == 2:
                            break
    return pairs if with_init else result


def dash_segment_urls(body, final_url):
    """Return distinct DASH media URLs in probe order (invalid/unsupported MPD: [])."""
    return list(dict.fromkeys(resource.url for resource in _dash_resources(body, final_url)))


class _Attempt:
    def __init__(self, ua, referrer, deadline):
        self.ua = ua
        self.referrer = {"referrer": referrer} if referrer is not None else {}
        self.remaining = _REQUESTS_PER_UA
        self.deadline = deadline
        self.keys = {}

    def fetch(self, url, limit, span=None):
        if not self.remaining or time.monotonic() >= self.deadline or not safe_probe_url(url):
            return None
        self.remaining -= 1
        try:
            if span is None:
                result = request_bytes(url, self.ua, limit, **self.referrer)
            else:
                result = _request_range(url, self.ua, limit, span, **self.referrer)
            if safe_probe_url(result[1]):
                return result
        except _NETWORK_ERRORS:
            pass
        return None

    def manifest(self, url, response=None):
        initial = response if response is not None else self.fetch(url, _INITIAL_LIMIT)
        if initial is None:
            return None
        if len(initial[0]) >= _INITIAL_LIMIT:
            expanded = self.fetch(initial[1], _MANIFEST_LIMIT)
            if expanded is not None:
                return (*expanded, _MANIFEST_LIMIT)
        return (*initial, _INITIAL_LIMIT)

    def media(self, resource):
        key = None
        if resource.encryption:
            if not _OPENSSL:
                return False
            url, iv = resource.encryption
            if url not in self.keys:
                result = self.fetch(url, 17)
                self.keys[url] = result[0] if result and len(result[0]) == 16 else None
            key = self.keys[url]
            if key is None:
                return False
        result = self.fetch(resource.url, _MEDIA_LIMIT, resource.span)
        if result is None:
            return False
        body, _, mime = result
        if key is not None:
            # The playlist explicitly provides an anonymous identity AES-128
            # key, as for any normal HLS player. Never request DRM licenses.
            size = len(body) // 16 * 16
            if not size:
                return False
            command = [_OPENSSL, 'enc', '-d', '-aes-128-cbc', '-nopad', '-K', key.hex(), '-iv', f'{iv:032x}']
            try:
                body = subprocess.run(command, input=body[:size], capture_output=True,
                                      check=True, timeout=2).stdout
            except (OSError, subprocess.SubprocessError):
                return False
        return media_payload(body, mime)

    def hls(self, url, response, *, live_only=False):
        pending = deque([(url, 0, response)])
        seen, tried = set(), set()
        while pending and self.remaining:
            url, depth, initial = pending.popleft()
            if url in seen:
                continue
            seen.add(url)
            manifest = self.manifest(url, initial)
            if manifest is None:
                continue
            body, final, _, limit = manifest
            seen.add(final)
            lines = _hls_lines(body, limit)
            if lines is None or (live_only and any(
                    line in ('#EXT-X-ENDLIST', '#EXT-X-PLAYLIST-TYPE:VOD') for line in lines)):
                continue
            playlists, segments = _hls_candidates(lines, final)
            if live_only and not any(line.startswith('#EXT-X-TARGETDURATION:') for line in lines):
                segments = []
            for resource in segments:
                if resource not in tried:
                    tried.add(resource)
                    if self.media(resource):
                        return True
            if depth < 3:
                pending.extend((child, depth + 1, None) for child in playlists if child not in seen)
        return False


_MPD_START = re.compile(br"<(?:[\w.-]+:)?MPD(?:\s|/?>)")


def verified_profile(url, uas, *, referrer=None, live_only=False):
    """Return (working user agent or None, stable reason), with a shared time budget."""
    if not safe_probe_url(url):
        return None, "invalid probe URL"
    try:
        _check_referrer(referrer)
    except ValueError:
        return None, "invalid probe referrer"
    last = "unavailable"
    seen = set()
    deadline = time.monotonic() + _PROBE_WINDOW
    for ua in uas:
        if time.monotonic() >= deadline:
            break
        if not isinstance(ua, str) or not ua or ua in seen:
            continue
        seen.add(ua)
        attempt = _Attempt(ua, referrer, deadline)
        response = attempt.fetch(url, _INITIAL_LIMIT)
        if response is not None:
            body, final, ctype = response
            mime = (ctype or "").partition(";")[0].strip().lower()
            if not live_only and media_payload(body, ctype):
                return ua, "raw-media"
            if _hls_lines(body, _INITIAL_LIMIT) is not None or "mpegurl" in mime:
                if attempt.hls(url, response, live_only=live_only):
                    return ua, "hls-segment"
                last = "HLS segments unavailable"
            elif (mime == "application/dash+xml" or _MPD_START.search(body[:_INITIAL_LIMIT])
                  or urlsplit(final).path.lower().endswith(".mpd")):
                manifest = attempt.manifest(url, response)
                for resource in _dash_resources(manifest[0], manifest[1], live_only=live_only)[:8]:
                    if attempt.media(resource):
                        return ua, "dash-segment"
                last = "DASH segments unavailable"
            elif not live_only and len(body) == _INITIAL_LIMIT and (body.startswith(b"ID3") or body[4:8] in (b"ftyp", b"styp", b"moof", b"sidx")):
                if attempt.media(_Resource(final)):
                    return ua, "raw-media"
                last = "non-media response"
            else:
                last = "non-media response"
        if len(seen) >= _MAX_UAS:
            break
    return None, last


def validate_url(url, uas, *, referrer=None):
    """Return (verified, reason); use verified_profile when the chosen UA is needed."""
    ua, reason = verified_profile(url, uas, referrer=referrer)
    return ua is not None, reason
