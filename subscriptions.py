"""Refresh official subscription listings without validating or storing subscriber playback."""
import concurrent.futures as cf
from html.parser import HTMLParser
from http.client import HTTPException
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import catalog
import probes

ASTRO_LIST = 'https://biz.astro.com.my/channels'
ASTRO_WATCH = 'https://astrogo.astro.com.my/'
AWANI_WATCH = 'https://www.astroawani.com/video-terkini'
GUIDE_FILE = 'subscriptions.md'
_GUIDE_PATH = re.compile(r'/(?:content/)?channels/(Astro-[A-Za-z0-9-]+?)-(\d{1,6})/?', re.I)
_GUIDE_HOSTS = {'content.astro.com.my', 'www.astro.com.my', 'astro.com.my'}


def guide_id(url):
    if not isinstance(url, str) or not catalog.public_url(url):
        return None
    p = urlsplit(url)
    match = _GUIDE_PATH.fullmatch(p.path)
    if (p.scheme != 'https' or p.hostname not in _GUIDE_HOSTS or p.port not in (None, 443)
            or p.query or p.fragment or match is None):
        return None
    slug, channel_id = match.groups()
    # Awani has its own public watch site. Astro First entries are PPV, not
    # regular subscription channels (and multiple slots share one name).
    if slug.casefold().startswith(('astro-awani', 'astro-first')):
        return None
    return channel_id


class _Lineup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.channels = {}

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        a = dict(attrs)
        title = a.get('title') or ''
        url = a.get('href')
        if not (a.get('id') or '').startswith('channel-schedule-card-cta-') or not title.startswith('View Astro '):
            return
        if channel_id := guide_id(url):
            name = catalog.text(title.removeprefix('View '), 100)
            self.channels[channel_id] = {'id': channel_id, 'name': name, 'guide_url': url}


def parse_lineup(body):
    parser = _Lineup()
    parser.feed(body)
    parser.close()
    return list(parser.channels.values())


class _OfficialRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if newurl == ASTRO_LIST or (guide_id(newurl) and guide_id(newurl) == guide_id(req.full_url)):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None


_OPENER = build_opener(_OfficialRedirects())


def fetch_lineup():
    req = Request(ASTRO_LIST, headers={'User-Agent': probes.UA_BROWSER})
    with _OPENER.open(req, timeout=10) as response:
        body = response.read(2 * 1024 * 1024 + 1)
        if len(body) > 2 * 1024 * 1024 or response.geturl() != ASTRO_LIST:
            raise ValueError('invalid Astro lineup response')
    return parse_lineup(body.decode('utf-8', 'replace'))


def resolve_guide(entry):
    try:
        req = Request(entry['guide_url'], headers={'User-Agent': probes.UA_BROWSER})
        with _OPENER.open(req, timeout=8) as response:
            final = response.geturl()
            if (guide_id(final) == entry['id'] and response.status == 200
                    and response.headers.get_content_type() == 'text/html'):
                return final
    except (OSError, ValueError, HTTPException):
        pass
    return None


def refresh(previous, checked_at):
    """Use current official links, holding the last good directory on upstream failure."""
    old = {entry['id']: entry for entry in previous.get('channels', [])}
    try:
        lineup = fetch_lineup()
        # Reject error, partial and dramatically changed pages rather than
        # accidentally erasing a useful directory.
        if not max(5, len(old) * 0.60) <= len(lineup) <= 80:
            raise ValueError('unexpected Astro lineup size')
        def resolve(entry):
            final = resolve_guide(entry)
            saved = old.get(entry['id'], {})
            url = saved.get('guide_url')
            if not final and url != entry['guide_url'] and guide_id(url) == entry['id']:
                final = resolve_guide(saved)
            return final

        with cf.ThreadPoolExecutor(max_workers=6) as ex:
            resolved = list(ex.map(resolve, lineup))
        if sum(bool(url) for url in resolved) * 2 < len(lineup):
            raise ValueError('most Astro guide links unavailable')
        channels = []
        for row, final in zip(lineup, resolved):
            # A failed detail page does not erase the listing. Fall back to the
            # provider guide instead of sharing a broken or unchecked deep link.
            channels.append(dict(row, guide_url=final or ASTRO_LIST, guide_verified=bool(final)))
        print(f'[astro] refreshed {len(channels)} subscription listings', flush=True)
        return dict(status='current', checked_at=checked_at, channels=channels)
    except (OSError, ValueError, HTTPException) as exc:
        print(f'[astro] keeping last good directory ({type(exc).__name__})', flush=True)
        return dict(previous, status='stale' if old else 'unavailable', channels=list(old.values()))


def markdown(data, sort_key):
    lines = ['# Subscription channels', '', '## Malaysia → Astro', '',
             '**Subscription required.** Sign in at [Astro GO](' + ASTRO_WATCH +
             ') with an Astro account and an eligible package. Availability varies by plan and device.', '',
             'These are official guide links, not M3U streams. The self-heal job checks the links, '
             'not whether an account can play a channel.', '']
    if data.get('status') == 'current':
        lines += [f'Last checked: `{data["checked_at"]}`.', '']
    elif data.get('status') == 'stale':
        lines += [f'Astro’s guide could not be refreshed. Showing the last verified directory (`{data["checked_at"]}`).', '']
    else:
        lines += [f'Channel details are unavailable. See the [official Astro guide]({ASTRO_LIST}).', '']
    for entry in sorted(data.get('channels', []), key=lambda e: (sort_key(e['name']), e['id'])):
        name = re.sub(r'([\\\[\]`<>*_])', r'\\\1', entry['name'])
        if entry.get('guide_verified') and guide_id(entry['guide_url']) == entry['id']:
            lines.append(f'- **{name}** — [Channel guide]({entry["guide_url"]})')
        else:
            lines.append(f'- **{name}** — [Browse the official guide]({ASTRO_LIST})')
    lines += ['', f'**Free to watch on the web:** [Astro Awani]({AWANI_WATCH}).', '']
    return '\n'.join(lines)
