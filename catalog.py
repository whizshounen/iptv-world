"""Ingest IPTV-Org metadata and public stream candidates."""
import re
from datetime import date
from urllib.parse import parse_qsl, urlsplit

from probes import safe_probe_url

INDEX = 'https://iptv-org.github.io/iptv/index.m3u'
API = 'https://iptv-org.github.io/api/'
ASTRO_SOURCE = 'https://raw.githubusercontent.com/adg-cloud/astro/main/astro.m3u'
# Direct, anonymous HLS, checked by decoding the video. MYTV's free channel
# catalog: https://co3y6iwoio.tenbytecdn.com/api/v1/public/channels
# AWANI is a separately verified feed, not a documented first-party endpoint:
# https://github.com/iptv-org/iptv/issues/9802
MY_PUBLIC = [
    ('AstroAwani.my', 'Astro Awani', 'Astro', 'Malay / English',
     'https://d2idp3hzkhjpih.cloudfront.net/out/v1/4b85d9c2bf97413eb0c9fd875599b837/index.m3u8'),
    ('BernamaTV.my', 'Bernama TV', 'Bernama', '',
     'https://cuwf8jayq1.tenbytecdn.com/live/bernama/playlist.m3u8'),
    ('SukanPlus.my', 'Sukan+', 'RTM', '',
     'https://0pnspbp7iq.tenbytecdn.com/live/sukanrtm/playlist.m3u8'),
    ('TVAlHijrah.my', 'TV AlHijrah', 'TV AlHijrah', '',
     'https://cuwf8jayq1.tenbytecdn.com/live/tvalhijrah/playlist.m3u8'),
    ('BorneoTV.my', 'Borneo TV', 'Borneo TV', '',
     'https://cuwf8jayq1.tenbytecdn.com/live/borneotv/playlist.m3u8'),
    ('MySports.my', 'MySports', 'MYTV', '',
     'https://cuwf8jayq1.tenbytecdn.com/live/mysport/playlist.m3u8'),
    ('SiaraTV.my', 'Siara TV', 'Siara TV', '',
     'https://cuwf8jayq1.tenbytecdn.com/live/siaratv/playlist.m3u8'),
    ('TVIKIM.my', 'TV IKIM', 'IKIM', '',
     'https://cuwf8jayq1.tenbytecdn.com/live/tvikim/playlist.m3u8'),
    # https://mediaselangor.com/livetv
    ('SelangorTV.my', 'SelangorTV', 'Media Selangor', '',
     'https://dedm91s0p00ib.cloudfront.net/smil:selangor/playlist.m3u8?id=1'),
    # https://www.tvsinspire.my/en/watch/tvsplus — distinct from TVS channel 122.
    ('TVSPlus.my', 'TVS+', 'TVS', '',
     'https://d2eiz814z6ai4n.cloudfront.net/smil:tvsplus/playlist.m3u8?id=111'),
]
# RTMKlik's live FAST channels. The official player supplies the HLS URLs via
# https://rtm-cav.glueapi.io/prod/content-asset-view-cache?idContent=24100
MY_PUBLIC += [
    (f'RTM{ident}.my', name, 'RTM', '',
     f'https://d1sq2slp9afh7o.cloudfront.net/smil:{slug}/playlist.m3u8?id={content_id}')
    for ident, name, slug, content_id in (
        ('Apetito', 'Apetito', 'apetito', 24100),
        ('Aura', 'Aura (RTM)', 'aura', 24102),
        ('Fitrah', 'Fitrah', 'fitrah', 24103),
        ('JR', 'JR.', 'jr', 24104),
        ('Lead', 'Lead', 'lead', 24101),
        ('Roll', 'Roll', 'roll', 24095),
        ('Snap', 'Snap', 'snap', 24099),
    )
]
# sooka (Astro) free FAST channels. Public DASH manifests on MediaTailor,
# without login or DRM. https://sooka.my/guide and adg-cloud/astro.
SOOKA_FAST = 'https://b27a6dd8a86c3e4ba93fbae22aaaac64.pmqrop.channel-assembly.mediatailor.ap-southeast-1.amazonaws.com/v1/channel/FAST_{}/dash.mpd'
MY_PUBLIC += [
    (ident, name, 'Astro', language, SOOKA_FAST.format(number))
    for ident, name, language, number in (
        ('SookaJomNgaji.my', 'Jom Ngaji', 'Malay', 6),
        ('SookaFilemMantap.my', 'Filem Mantap', 'Malay', 2),
        ('SookaDramaHebat.my', 'Drama Hebat', 'Malay', 1),
        ('SookaDramaHotpot.my', 'Drama Hotpot', 'Chinese', 4),
        ('SookaLawakSentral.my', 'Lawak Sentral', 'Malay', 3),
        ('SookaTravelandTaste.my', 'Travel & Taste', '', 5),
        ('SookaLifestyle.my', 'sooka Lifestyle', '', 10),
        ('SookaLocal.my', 'sooka Local', 'Malay', 9),
        ('SookaAsian.my', 'sooka Asian', '', 8),
        ('SookaMovies.my', 'sooka Movies', '', 11),
    )
]
# Explicit removals must not return from cached history or the upstream index.
MY_CHANNEL_EXCLUSIONS = {'mytvfreemovies.my'}
MY_PUBLIC_REFERRERS = {'TVSPlus.my': 'https://tvs-player.glueapi.io/'}
MY_PUBLIC_MIRRORS = {
    'SelangorTV.my': ('https://cuwf8jayq1.tenbytecdn.com/live/selangortv/playlist.m3u8',),
}
# Expected programming, not a claim about every program or audio track.
ASTRO_LANGUAGES = {'astro193.my': 'Malay', 'astro316.my': 'Malay', 'astro301.my': 'Malay',
                   'astro400.my': 'Indonesian', 'astro401.my': 'Indonesian', 'astro158.my': 'Chinese'}
ATTR = re.compile(r'([\w-]+)="([^"]*)"')
EXTINF = re.compile(r'^#EXTINF:(?:(?:"[^"]*")|[^",])*,(.*)$')
ID = re.compile(r'^[\w+.-]+\.[A-Za-z]{2}$')
TECHNICAL = re.compile(r'(?:sd|hd|fhd|uhd|4k|8k|\d{3,4}[pi])', re.I)
GENERIC = {'independent', 'infomercials', 'religious', 'weather', 'news', 'educational', 'confess'}
# The official RTMKlik lineup identifies these otherwise-unlabelled stations.
# https://rtmklik.rtm.gov.my/live/tv/tv1
OTHER_BRAND = 'Other broadcasters'
NETWORK_OVERRIDES = dict.fromkeys(('beritartm.my', 'okey.my', 'tv1.my', 'tv2.my'), 'RTM')
BRAND_ALIASES = {
    ('AU', 'abc television'): 'ABC',
    ('AU', 'australian broadcasting corporation'): 'ABC',
}
OWNER_BRANDS = {
    'AMC Networks Inc.': 'AMC Networks', 'Ho Chi Minh City Television Station': 'HTV',
    'IRIB': 'IRIB', 'MBC Group': 'MBC', 'Persiana Media Group': 'Persiana',
    'Stingray Group Inc.': 'Stingray', 'Televiziunea Română': 'TVR', 'Vietnam Television': 'VTV',
}
BRANDS = [(label, re.compile(pattern, re.I)) for label, pattern in (
    ('Al Jazeera', r'al\s*jazeera\b|aj\+'), ('Al Arabiya', r'al\s*arabiya\b'),
    ('Astro', r'astro\b'), ('BBC', r'bbc\b'), ('Bloomberg', r'bloomberg\b'),
    ('Cartoon Network', r'cartoon\s+network\b'), ('CCTV', r'cctv\b'),
    ('CGTN', r'cgtn\b|china global television network\b'), ('CNBC', r'cnbc\b'),
    ('CNN', r'cnn\b'), ('Colors', r'colors (?:cineplex|infinity|kannada|marathi|mena|rishtey|super|tamil|tv)\b'),
    ('Deutsche Welle', r'deutsche welle\b|dw(?:\s|$)'),
    ('Discovery', r'discovery(?: channel| science| turbo| world| family| life)?$|discovery (?:channel|science|turbo|world|family|life)\b'),
    ('Disney', r'disney\b'), ('ESPN', r'espn(?:\b|\d)'), ('Euronews', r'euronews\b'),
    ('Fox Sports', r'fox sports?\b'), ('Fox', r'fox(?: news\b| business\b| \(|$)'),
    ('France 24', r'france\s*24\b'),
    ('HBO', r'hbo\b'), ('Mediacorp', r'mediacorp\b'),
    ('MTV', r'mtv\b'), ('National Geographic', r'national geographic\b|nat\s*geo\b'),
    ('NHK', r'nhk\b'), ('Nickelodeon', r'nickelodeon\b|nick(?: jr\b|toons\b|music\b|$)'),
    ('PBS', r'pbs\b'), ('Rai', r'rai(?:\b|\d)'), ('Sky', r'sky (?:news|sports?|cinema|one|atlantic)\b'),
    ('Telemundo', r'telemundo\b'), ('TRT', r'trt(?:\b|\d)'), ('TV5MONDE', r'tv5\s*monde\b'),
    ('TVB', r'tvb\b'), ('Univision', r'univision\b'), ('Zee', r'zee\b'),
    ('beIN SPORTS', r'bein\s*sports?\b'),
)]


def text(value, limit=250):
    """Single-line display text safe inside quoted M3U attributes."""
    return ' '.join(''.join(' ' if ord(c) < 32 else c for c in str(value or ''))
                    .replace('"', "'").split())[:limit]


def header(value):
    if isinstance(value, str) and len(value) <= 512 and all(32 <= ord(c) < 127 for c in value):
        return value.strip()
    return ''


def public_url(url):
    return isinstance(url, str) and len(url) <= 8192 and '"' not in url and safe_probe_url(url)


def candidate_url(url):
    if not public_url(url):
        return False
    p = urlsplit(url)
    # Do not publish common shared-account playlists or license/DRM parameters.
    # Signed, public CDN manifests can legitimately have playback query parameters.
    keys = {key.casefold() for key, _ in parse_qsl(p.query, keep_blank_values=True)}
    return (p.hostname != '103.196.177.230'
            and not re.search(r'/(?:live|movie|series)/[^/]+/[^/]+/\d+(?:\.\w+)?$', p.path, re.I)
            and not keys & {'username', 'password', 'passwd', 'license_key', 'clearkey'})


def parse(text_body):
    """M3U index parser; retain only portable, audited playback headers."""
    pending = None
    for line in text_body.splitlines():
        line = line.strip().lstrip('\ufeff')
        if line.startswith('#EXTINF:'):
            match = EXTINF.match(line)
            pending = dict(ATTR.findall(line[:match.start(1)])) if match else None
            if pending is not None:
                pending['name'] = match[1].strip()
        elif pending is not None and line.lower().startswith(('#kodiprop:inputstream.adaptive.license_',
                                                               '#kodiprop:inputstream.adaptive.drm')):
            pending['requires_license'] = True
        elif pending is not None and line.startswith('#EXTVLCOPT:http-'):
            option, _, value = line.partition('=')
            if option in ('#EXTVLCOPT:http-user-agent', '#EXTVLCOPT:http-referrer'):
                pending[option.rsplit('-', 1)[1]] = value
        elif pending is not None and line and not line.startswith('#'):
            pending['url'] = line
            yield pending
            pending = None


def astro_rows(body):
    """Restore the original Astro input, limited to Astro TV and its old Trekker slot."""
    body = re.sub(r'^###(?=https?://)', '', body, flags=re.M | re.I)
    body = re.sub(r'^###(?=(?:EXTINF|EXTVLCOPT|KODIPROP):)', '#', body, flags=re.M)
    for entry in parse(body):
        url = entry['url']
        if entry.get('requires_license') or not candidate_url(url):
            continue
        source_id = entry.get('tvg-id', '').casefold()
        lcn, sep, name = text(entry['name']).partition(' ')
        if not sep or not re.fullmatch(r'[0-9]{3,4}', lcn):
            continue
        name = re.sub(r'\s+Feed\s+\d+$', '', name, flags=re.I)
        access = 'Subscription'
        if source_id == 'astrofirst' and name == 'Astro First (PPV)':
            ident, name, access = f'AstroFirst{lcn}.my', f'Astro First {lcn}', 'PPV'
        elif source_id == '551.astro' and name == 'Global Trekker':
            ident = 'AstroGlobalTrekker.my'
        elif re.fullmatch(r'astro\d{1,5}', source_id) and name.startswith('Astro '):
            ident = source_id.title() + '.my'
        else:
            continue
        yield dict(id=ident, name=name, access=access, url=url, ua=entry.get('agent'),
                   referrer=entry.get('referrer'), logo=entry.get('tvg-logo', ''))


def brand_for(name, network='', owners=()):
    name, network = text(name), text(network)
    if network and network.casefold() not in GENERIC:
        # Normalize explicit names (e.g. BBC Television is part of BBC) without
        # guessing from generic keywords anywhere in a station title.
        for label, pattern in BRANDS:
            if pattern.match(network):
                return label
        return network
    for label, pattern in BRANDS:
        if pattern.match(name):
            return label
    if isinstance(owners, (list, tuple)):
        brands = {OWNER_BRANDS[owner] for owner in owners if isinstance(owner, str) and owner in OWNER_BRANDS}
        if len(brands) == 1:
            return brands.pop()
    return OTHER_BRAND


def country_brand(country, brand):
    return BRAND_ALIASES.get((country, brand.casefold()), brand)


def feed_key(channel, feed):
    if (not isinstance(channel, str) or not isinstance(feed, str)
            or not ID.fullmatch(channel) or not re.fullmatch(r'[\w+.-]{0,80}', feed)):
        return ''
    # Keep market/language/timeshift feeds separate; only collapse technical tiers.
    return channel.casefold() + ('@' + feed.casefold() if feed and not TECHNICAL.fullmatch(feed) else '')


def quality(tvg_id):
    feed = tvg_id.partition('@')[2].casefold()
    if TECHNICAL.fullmatch(feed) and feed[:-1].isdigit() and feed[-1] in 'pi':
        return int(feed[:-1])
    return {'sd': 480, 'hd': 720, 'fhd': 1080, 'uhd': 2160, '4k': 2160, '8k': 4320}.get(feed, 0)


def channels_by_id(rows, country_names, today):
    channels = {}
    for row in rows:
        ident = row.get('id') or ''
        country = row.get('country')
        if not isinstance(ident, str) or not isinstance(country, str) or not ID.fullmatch(ident) or country not in country_names:
            continue
        name = text(row.get('name'))
        if not name:
            continue
        closed = row.get('closed')
        try:
            retired = bool(closed and date.fromisoformat(closed) <= today)
        except (TypeError, ValueError):
            retired = False
        key = ident.casefold()
        channels[key] = dict(country=country, name=name,
                             brand=NETWORK_OVERRIDES.get(key) or brand_for(name, row.get('network'), row.get('owners')),
                             excluded=bool(row.get('is_nsfw') or retired))
    return channels


def index_rows(body):
    for e in parse(body):
        channel, _, feed = e.get('tvg-id', '').partition('@')
        yield channel, feed, e['url'], e.get('agent'), e.get('referrer'), e.get('tvg-logo', ''), e['name']


def stream_rows(rows):
    for e in rows:
        yield (e.get('channel') or '', e.get('feed') or '', e.get('url'),
               e.get('user_agent'), e.get('referrer'), '', '')


def playback(ua, referrer):
    return header(ua), referrer if public_url(referrer) else ''


def profile(c):
    return c['url'], c.get('ua', ''), c.get('referrer', '')


def is_http_logo(value):
    return public_url(value) and not urlsplit(value).query
