"""Content checks for the small set of IPTV relays listed as Astro."""
import collections
import os
import re
import shutil
import subprocess
import time

import probes

WIDTH, HEIGHT = 640, 360
FRAME_BYTES = WIDTH * HEIGHT
SEGMENT_BYTES = 1_000_000
INIT_BYTES = 256 * 1024

# Specific source/label pairs confirmed wrong by inspecting decoded footage.
# This does not block a different mirror or its use under another channel name.
WRONG_CHANNELS = {
    ('astro536.my', 'caonima.898757.xyz'),  # Now Sports, not Astro Premier League
    ('astro537.my', 'tv.cloudcdn.me'),      # Star Sports, not Astro Premier League 2
}

SLATE = re.compile(r'channel (?:is )?(?:currently )?(?:off\s*line|unavailable|under maintenance)|'
                   r'(?:this is a |watch the )?preview only|no (?:video )?signal|'
                   r'currently (?:off the air|not broadcasting)|'
                   r'service (?:not available|interruption)|we(?: are|.re) (?:currently )?offline', re.I)


def _tool(name, args, data, timeout):
    path = shutil.which(name)
    if not path:
        return b''
    try:
        result = subprocess.run([path, *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=timeout, check=False, env=dict(os.environ, OMP_THREAD_LIMIT='1'))
        return result.stdout if result.returncode == 0 else b''
    except (OSError, subprocess.SubprocessError):
        return b''


def _container(body):
    if probes._mpeg_ts(body):
        return 'mpegts'
    if len(body) > 8 and body[4:8] in (b'ftyp', b'styp', b'moov', b'sidx', b'moof', b'mdat'):
        return 'mov'
    return ''


def _stream_types(body, container):
    out = _tool('ffprobe', ['-v', 'error', '-f', container, '-protocol_whitelist', 'pipe',
                 '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', 'pipe:0'], body, 4)
    return set(re.findall(rb'\b(?:video|audio)\b', out))


def _frames(body, *, need_audio=True):
    # Decode captured MPEG-TS or fragmented MP4 bytes only. Neither FFmpeg nor
    # OCR can follow network URLs.
    container = _container(body)
    if not container:
        return []
    types = _stream_types(body, container)
    if b'video' not in types or (need_audio and b'audio' not in types):
        return []
    raw = _tool('ffmpeg', ['-nostdin', '-v', 'error', '-threads', '1', '-f', container,
                '-protocol_whitelist', 'pipe', '-i', 'pipe:0', '-map', '0:v:0', '-an',
                '-vf', f'fps=2,scale={WIDTH}:{HEIGHT},format=gray', '-frames:v', '3',
                '-threads', '1', '-f', 'rawvideo', 'pipe:1'], body, 6)
    return [raw[i:i + FRAME_BYTES] for i in range(0, len(raw) - FRAME_BYTES + 1, FRAME_BYTES)]


def _has_audio(body):
    container = _container(body)
    return bool(container) and b'audio' in _stream_types(body, container)


def _text(frame):
    pgm = f'P5\n{WIDTH} {HEIGHT}\n255\n'.encode() + frame
    return _tool('tesseract', ['stdin', 'stdout', '-l', 'eng', '--psm', '11'], pgm, 4).decode('utf-8', 'replace')


def moving(frames):
    # Ignore the top/bottom edges where clocks, chyrons and logos can animate
    # over a static background. Compare a sparse grid for central scene motion.
    positions = [y * WIDTH + x for y in range(70, 280, 8) for x in range(90, 550, 8)]
    return any(sum(abs(a[i] - b[i]) for i in positions) >= len(positions) * 3
               for a, b in zip(frames, frames[1:]))


def _live_segments(attempt, url):
    pending = collections.deque([(url, 0)])
    seen = set()
    while pending and time.monotonic() < attempt.deadline:
        uri, depth = pending.popleft()
        if uri in seen:
            continue
        seen.add(uri)
        manifest = attempt.manifest(uri)
        if manifest is None:
            continue
        body, final, _, limit = manifest
        if probes._MPD_START.search(body[:8192]):
            pairs = probes._dash_resources(body, final, live_only=True, with_init=True)
            pairs = [(init, resource, kind) for init, resource, kind in pairs
                     if not resource.encryption]
            video = [p for p in pairs if p[2] != 'audio'][:2]
            audio = [p for p in pairs if p[2] == 'audio'][:2]
            if video or audio:
                return video + audio
            continue
        lines = probes._hls_lines(body, limit)
        if not lines or any(line == '#EXT-X-ENDLIST' or line == '#EXT-X-PLAYLIST-TYPE:VOD'
                            for line in lines):
            continue
        variants, segments = probes._hls_candidates(lines, final)
        if segments and any(line.startswith('#EXT-X-TARGETDURATION:') for line in lines):
            return [(None, s, 'hls') for s in segments if not s.encryption]
        if depth < 2:
            pending.extend((v, depth + 1) for v in variants[:3])
    return []


def available():
    return all(shutil.which(tool) for tool in ('ffmpeg', 'ffprobe', 'tesseract'))


def verify(url, ua, referrer=None):
    """Require moving, decodable video with an audio track; reject slates and VOD."""
    if not available():
        return False, 'missing video audit tools'
    attempt = probes._Attempt(ua, referrer, time.monotonic() + 24)
    frames, audio = [], False
    for init, segment, media in _live_segments(attempt, url)[:4]:
        payload = attempt.fetch(segment.url, SEGMENT_BYTES, segment.span)
        if not payload:
            continue
        body = payload[0]
        if init:
            header = attempt.fetch(init, INIT_BYTES)
            if not header:
                continue
            body = header[0] + body
        if media == 'audio':
            audio = audio or _has_audio(body)
        else:
            captured = _frames(body, need_audio=(media == 'hls'))
            if captured and SLATE.search(' '.join(_text(captured[0]).split())):
                return False, 'offline or preview slate'
            frames.extend(captured)
            if media == 'hls':
                audio = True
        if len(frames) >= 2 and moving(frames) and audio:
            return True, 'decoded moving television'
    return False, 'no verified moving television'
