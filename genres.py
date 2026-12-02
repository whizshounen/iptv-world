"""Curated, anonymous linear TV for the English/Malay category playlists."""
import json
import re
from urllib.parse import parse_qsl, urlsplit

import catalog

GROUPS = {'movies': 'Movies', 'sports': 'Sports'}
LANGUAGES = ('English', 'Malay')
SIGNED = {'access_token', 'auth', 'auth_token', 'authorization', 'exp', 'expires', 'expiry', 'hdnea',
          'hdnts', 'jwt', 'key-pair-id', 'policy', 'session', 'session_id', 'sessionid', 'sig',
          'signature', 'token'}


def stable_stream(url):
    """Exclude account, expiring and session URLs as playlist entry points."""
    if not catalog.candidate_url(url):
        return False
    parts = urlsplit(url)
    keys = {k.casefold() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    return (parts.scheme == 'https' and not parts.fragment and not SIGNED & keys
            and not any(k.startswith('x-amz-') for k in keys)
            and not re.search(r'(?:^|/)eyJ[\w-]+\.eyJ[\w-]+\.', parts.path))


def load(path):
    """Load reviewed station identities and exact playback routes, not a third-party bundle."""
    rows = json.loads(path.read_text(encoding='utf-8'))
    pool, groups, seen_urls = {}, {}, set()
    if not isinstance(rows, list):
        raise ValueError('category sources must be a list of stations')
    for row in rows:
        try:
            ident, group, name = (row[k] for k in ('id', 'category', 'name'))
            key = catalog.feed_key(ident, '')
            names = row['languages']
            if (not key or key in pool or group not in GROUPS or not isinstance(name, str)
                    or not catalog.text(name) or not catalog.public_url(row['official'])
                    or not isinstance(names, list) or not names or not set(names) <= set(LANGUAGES)
                    or not isinstance(row['streams'], list) or not 1 <= len(row['streams']) <= 6):
                raise ValueError
            language = ' / '.join(lang for lang in LANGUAGES if lang in names)
            rec = dict(meta=dict(name=catalog.text(name), language=language), logo='', primary='', cands={})
            for rank, stream in enumerate(row['streams']):
                url = stream['url']
                if not stable_stream(url) or url in seen_urls:
                    raise ValueError
                ua, ref = catalog.playback(stream.get('agent'), stream.get('referrer'))
                if (stream.get('agent') and not ua) or (stream.get('referrer') and not ref):
                    raise ValueError
                rec['cands'][url] = dict(id=ident, url=url, ua=ua, referrer=ref, rank=rank, working_ua='')
                seen_urls.add(url)
            pool[key], groups[key] = rec, group
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError('invalid category station or duplicate playback URL: '
                             + (repr(row.get('id')) if isinstance(row, dict) else repr(row))) from exc
    return pool, groups


def seed_primaries(pool, groups, previous):
    """Reuse only previously selected URLs that are still on the curated list."""
    baseline = dict.fromkeys(GROUPS, 0)
    if previous.is_file():
        by_name = {name: group for group, name in GROUPS.items()}
        seen = set()
        for entry in catalog.parse(previous.read_text(encoding='utf-8')):
            key = entry.get('tvg-id', '').casefold()
            if key in pool and key not in seen and groups[key] == by_name.get(entry.get('group-title')):
                seen.add(key)
                baseline[groups[key]] += 1
                if entry['url'] in pool[key]['cands']:
                    pool[key]['primary'] = entry['url']
    return baseline
