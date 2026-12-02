import base64
import io
import ssl
import subprocess
import unittest
import urllib.error
import zlib
from email.message import Message
from unittest.mock import patch

import probes


# Small prefixes of actual muxed silence (AAC in TS/ADTS/fMP4, MP3, AC-3,
# E-AC-3). Compressed inline so tests need neither ffmpeg nor fixture files.
def _fixture(encoded):
    return zlib.decompress(base64.b64decode(encoded))


TS = _fixture("eJxzdxAUYHD6oMrAeJCB4T/jfwbGPw0iHkKMbG5uuQWp6ZzBqUVlmcmpBoblNc6n/g8u4O7AIMDAsIEX7HYGxg8MWhtZNg20o4gE7gFAtzNtEAK7/SHDBwZ+ELFt9oGbA+0ywsDdkcEgOYCBoZqnjoGW9gDj9ACDX0MDqyID+43E/x99HJjj/9xh8EksSzYz1jPUMzQwYmAycOADyTDW/2GUUGAnyAQAZFlsdw==")
ADTS = _fixture("eJz7/9HHgTn+zx0Gn8SyZDNjPUM9QwMjBiYDB77/QBnG+j+MEgrsBJkAmokZJg==")
MP3 = _fixture("eJz7/zvkCAPzAQbGJQwMDAoMDCYNDAwsPo4+jr6uJnoGoYMe/Ae6P7QZzf2hoUPK/avQw3/ou3/IgKHufgAuGjdd")
AC3 = _fixture("eJzjLvcr53HQb9E8/K+05ufn5+fn25FH9ew/LMDAwMC4L3fbbSCq+Ph4NzLYU/Fx2+2ak2uzo65tRRAMI1XHFgYweKPDPRr+o+E/8nTAwx8AVVa//w==")
EAC3 = _fixture("eJzjLmfYb9R+gIGBIyHxv9W+mp+fn5+fb0cWBTSEge3nttu5QPT4eN87ZPDx8bHbuZ/Vtq7NjroGJy4ANTDXgNVv+/j4eDkyqPj4OHfbz8lIqoFEBlAD4z6w+ttABbuRwZ6Kj9tu15xEseDaFqAGhvtmYCuACu4ig3s2Fbdz96VcQ3UTSEP+bLAVQAUofngvZ5O77b5RNqqbQBrMz4KdlC9ng+KH8n45s9v5M01R3dTAgABr6rlHw380/Edw+AMACQWloQ==")
BMFF = _fixture(
    "eJyVUr1OAkEQnj1+bNRgxGhBgQkmJigBf4iFBQmNhZ3RxGhzsHeBcMuR3YGohaGksPQlfAZNbKx8Agtb38PZ5U4W"
    "NCRubvPNNzuz983MAkDOx9teW4WHAA5opF0VvYMK8RcRhgMACMSgxWFqPQ8NMPNNFpuOmuU1mLscSnhF6XbIvsaO"
    "+Wdizu3Gx/79X3YleNslIy/433Wdvxmy2+KBjE9U2O/akWfE+Ynb5YGnY1hatLs+GRklpi4t8LE/x6XnW/IW+zLI"
    "R/a7wkZAeK9QcSumS4Nwf5XEIDORClVPcaWNxHA43KLDJOF6bc1ELo30TpEntTK6+II0WYzaDNkGSgQrxihHVJZy"
    "4qpp8Szxu+l26ZhmaPFtMfBuCPMoDcbKZwfk9jnqyi6Fh3GFm3a7aUTS7fUCO2mnHSgtuvCEYWha6ppkc/mpO"
    "/Cr+6VKqVLeI/pAb9eMQ/gtu6VI78uMA7XfgaOxP6nPV52oUPQ5zig+Rqnnn9DuFO3HOCfC5G9MRAhFQUI/tcLmj"
    "0KnXFtmG/kFe1NoXfhSl1REQjaRbWO0nA9mHj9VKOMR1L8B8TJ3pQ=="
)
INIT, FRAGMENT = BMFF[:BMFF.index(b"moof") - 4], BMFF[BMFF.index(b"moof") - 4:]
HTML = b"<!DOCTYPE html><html><title>Access blocked</title></html>" + b" " * 200
HLS = "application/vnd.apple.mpegurl"
DASH = "application/dash+xml"
ORIGIN = "https://channel.test/live/"


class PayloadTests(unittest.TestCase):
    def test_real_media_prefixes_even_with_generic_mime(self):
        m2ts = b"".join(b"\0\0\0\0" + TS[i:i + 188] for i in range(0, len(TS), 188))
        id3 = b"ID3\x04\x00\x00\x00\x00\x00\x04" + b"\x00" * 4
        for body in (TS, m2ts, BMFF, FRAGMENT, ADTS, id3 + ADTS, MP3, AC3, EAC3):
            with self.subTest(prefix=body[:8]):
                self.assertTrue(probes.media_payload(body, "application/octet-stream"))

    def test_no_size_or_content_type_based_false_positives(self):
        for body in (b"x" * 1900, bytes(range(256)) * 4, HTML, b'{"token":"expired"}' * 50,
                     b"\x47" + b"\0" * 187, (b"\x47" + b"\0" * 187) * 4, INIT,
                     FRAGMENT[:FRAGMENT.index(b"mdat") + 4], MP3[:100], b"ID3" + b"X" * 300):
            with self.subTest(prefix=body[:8]):
                self.assertFalse(probes.media_payload(body, "video/mp4"))
        self.assertFalse(probes.media_payload(TS, "TEXT/HTML; charset=UTF-8"))


class ManifestTests(unittest.TestCase):
    def mock_fetch(self, responses):
        def fetch(url, ua, limit, *, referrer=None):
            response = responses.get((url, ua), responses.get(url))
            if response is None:
                raise urllib.error.URLError(f"sensitive details: {url}")
            body, final, mime = response
            return body[:limit], final or url, mime

        patcher = patch.object(probes, "request_bytes", side_effect=fetch)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_nested_hls_variants_retry_and_use_redirected_media_base(self):
        root = ORIGIN + "master.m3u8"
        nested = ORIGIN + "variants/nested.m3u8"
        edge = "https://edge.test/session/"
        referrer = "https://player.test/watch?id=7"
        fetch = self.mock_fetch({
            root: (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\nunavailable.m3u8\n"
                   b"#EXT-X-STREAM-INF:BANDWIDTH=1000000\nvariants/nested.m3u8\n", None, HLS),
            nested: (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nblocked.m3u8\n"
                     b"#EXT-X-STREAM-INF:BANDWIDTH=600000\nworks.m3u8\n", None, HLS),
            ORIGIN + "variants/blocked.m3u8": (HTML, None, HLS),
            ORIGIN + "variants/works.m3u8": (
                b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:197\n"
                b'#EXT-X-MAP:URI="init.mp4"\n#EXTINF:6,\nold.m4s\n#EXTINF:6,\nempty.m4s\n'
                b"#EXTINF:6,\nfresh.m4s\n#EXTINF:6,\n#EXT-X-GAP\nmissing.m4s\n", edge + "live.m3u8", HLS),
            edge + "empty.m4s": (HTML, None, "video/mp4"),
            edge + "old.m4s": (FRAGMENT, None, "video/mp4"),
        })
        self.assertEqual(probes.validate_url(root, [probes.UA_VLC], referrer=referrer), (True, "hls-segment"))
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [
            root, ORIGIN + "unavailable.m3u8", nested, ORIGIN + "variants/blocked.m3u8",
            ORIGIN + "variants/works.m3u8", edge + "fresh.m4s", edge + "empty.m4s", edge + "old.m4s",
        ])
        self.assertTrue(all(c.kwargs == {"referrer": referrer} for c in fetch.call_args_list))

    def test_live_only_rejects_playable_vod_and_raw_media(self):
        closed = ORIGIN + 'ended.m3u8'
        vod = ORIGIN + 'vod.m3u8'
        live = ORIGIN + 'live.m3u8'
        media = ORIGIN + 'segment.ts'
        playlist = b'#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nsegment.ts\n'
        self.mock_fetch({closed: (playlist + b'#EXT-X-ENDLIST\n', None, HLS),
                         vod: (playlist + b'#EXT-X-PLAYLIST-TYPE:VOD\n', None, HLS),
                         live: (playlist, None, HLS), media: (TS, None, 'video/mp2t')})
        for url in (closed, vod, media):
            self.assertIsNotNone(probes.verified_profile(url, ['VLC'])[0])
            self.assertIsNone(probes.verified_profile(url, ['VLC'], live_only=True)[0])
        self.assertEqual(probes.verified_profile(live, ['VLC'], live_only=True), ('VLC', 'hls-segment'))

    def test_live_only_rejects_static_dash(self):
        root = ORIGIN + 'manifest.mpd'
        self.mock_fetch({root: (b'<MPD type="static"><Period><AdaptationSet contentType="video">'
                               b'<Representation id="r"><BaseURL>video.mp4</BaseURL></Representation>'
                               b'</AdaptationSet></Period></MPD>', None, DASH),
                         ORIGIN + 'video.mp4': (FRAGMENT, None, 'video/mp4')})
        self.assertEqual(probes.verified_profile(root, ['VLC']), ('VLC', 'dash-segment'))
        self.assertIsNone(probes.verified_profile(root, ['VLC'], live_only=True)[0])

    def test_hls_alternate_audio_after_video_variant_fails(self):
        root = ORIGIN + "radio.m3u8"
        fetch = self.mock_fetch({
            root: (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=512000,AUDIO=\"radio\"\nvideo.m3u8\n"
                   b'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="radio",NAME="Radio, live",URI="audio.m3u8"\n'
                   b'#EXT-X-MEDIA:TYPE=SUBTITLES,NAME="English",URI="sub.m3u8"\n', None, HLS),
            ORIGIN + "audio.m3u8": (b"#EXTM3U\n#EXTINF:5.999,\naudio-911.aac\n", None, HLS),
            ORIGIN + "audio-911.aac": (ADTS, None, "audio/aac"),
        })
        self.assertEqual(probes.validate_url(root, [probes.UA_BROWSER]), (True, "hls-segment"))
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [
            root, ORIGIN + "video.m3u8", ORIGIN + "audio.m3u8", ORIGIN + "audio-911.aac",
        ])
        self.assertTrue(all(not c.kwargs for c in fetch.call_args_list))

    def test_hls_byte_ranges_use_implied_offset_on_same_resource(self):
        root = ORIGIN + "media.m3u8"
        body = (b"#EXTM3U\n#EXTINF:6,\n#EXT-X-BYTERANGE:2000@1000\nmedia.mp4\n"
                b"#EXTINF:6,\n#EXT-X-BYTERANGE:2000\nmedia.mp4\n")
        self.mock_fetch({root: (body, None, HLS)})
        with patch.object(probes, "_request_range", return_value=(FRAGMENT, ORIGIN + "media.mp4", "video/mp4")) as fetch:
            self.assertEqual(probes.validate_url(root, ["VLC"], referrer="https://player.test/"), (True, "hls-segment"))
        self.assertEqual(fetch.call_args.args[3], (3000, 4999))
        self.assertEqual(fetch.call_args.kwargs, {"referrer": "https://player.test/"})

    def test_hls_expands_initial_prefix_but_never_probes_a_cut_off_uri(self):
        root = ORIGIN + "index.m3u8"
        head = b"#EXTM3U\n#"
        lead = head + b"x" * probes._INITIAL_LIMIT + b"\n#EXTINF:6,\n"
        broken = lead + b"a" * probes._MANIFEST_LIMIT + b".ts\n"
        fetch = self.mock_fetch({
            (root, "one"): (broken, None, HLS),
            (root, "two"): (lead + b"live-12.ts\n", None, HLS),
            ORIGIN + "live-12.ts": (TS, None, "video/mp2t"),
        })
        self.assertEqual(probes.validate_url(root, ["one", "two"]), (True, "hls-segment"))
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [root] * 4 + [ORIGIN + "live-12.ts"])

    def test_hls_rejects_mislabeled_html_and_ignores_nonpublic_children(self):
        root = ORIGIN + "master.m3u8?secret=abc"
        fetch = self.mock_fetch({
            (root, "one"): (HTML + b"\nhttps://local.test/get", None, HLS),
            (root, "two"): (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000\nhttp://127.1/media\n"
                             b"#EXT-X-STREAM-INF:BANDWIDTH=64000\nhttp://localhost/media\n", None, HLS),
        })
        self.assertEqual(probes.validate_url(root, ["one", "two"]), (False, "HLS segments unavailable"))
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [root, root])

    def test_hls_rejects_nonsegment_extinf(self):
        root = ORIGIN + "catalog.m3u"
        fetch = self.mock_fetch({root: (
            b'#EXTM3U\n#EXTINF:-1 tvg-id="station",Channel\nmedia.ts\n'
            b'#EXTINF:6\nmedia.ts\n#EXTINF:6x,\nmedia.ts\n', None, HLS,
        ), ORIGIN + "media.ts": (TS, None, "video/mp2t")})
        self.assertEqual(probes.validate_url(root, ["VLC"]), (False, "HLS segments unavailable"))
        self.assertEqual(fetch.call_count, 1)

    def test_hls_encryption_and_session_key_do_not_probe_media_or_keys(self):
        root = ORIGIN + "encrypted.m3u8"
        key = b':METHOD=SAMPLE-AES,URI="https://drm.test/license"\n'
        fetch = self.mock_fetch({
            (root, "session"): (b"#EXTM3U\n#EXT-X-SESSION-KEY" + key +
                                b"#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant.m3u8\n", None, HLS),
            (root, "segment"): (b"#EXTM3U\n#EXT-X-KEY" + key + b"#EXTINF:6,\nencrypted.m4s\n", None, HLS),
            (root, "mixed"): (b"#EXTM3U\n#EXT-X-KEY" + key + b"#EXTINF:6,\nencrypted.m4s\n"
                              b"#EXT-X-KEY:METHOD=NONE\n#EXTINF:6.0,\nclear.m4s\n#EXT-X-KEY" + key +
                              b"#EXTINF:6,\nencrypted.m4s\n", None, HLS),
            ORIGIN + "encrypted.m4s": (FRAGMENT, None, "video/mp4"),
            ORIGIN + "clear.m4s": (FRAGMENT, None, "video/mp4"),
        })
        self.assertEqual(probes.validate_url(root, ["session", "segment"]), (False, "HLS segments unavailable"))
        self.assertEqual(probes.validate_url(root, ["mixed"]), (True, "hls-segment"))
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [root, root, root, ORIGIN + "clear.m4s"])

    @unittest.skipUnless(probes._OPENSSL, 'OpenSSL is required for standard HLS AES-128')
    def test_identity_aes128_requires_public_key_and_recognizable_plaintext(self):
        root, key_url, segment = (ORIGIN + p for p in ('encrypted.m3u8', 'key', 'media.ts'))
        key = b'TV test key 1234'
        iv = 258
        cipher = subprocess.run([probes._OPENSSL, 'enc', '-e', '-aes-128-cbc', '-nopad',
                                 '-K', key.hex(), '-iv', f'{iv:032x}'],
                                input=TS[:len(TS) // 16 * 16], capture_output=True, check=True).stdout
        self.assertFalse(probes.media_payload(cipher, 'video/mp2t'))
        preamble = b'#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:258\n#EXT-X-KEY:METHOD=AES-128,URI="key"'
        media = b'\n#EXTINF:6,\nmedia.ts\n'
        self.mock_fetch({
            root: (preamble + media, None, HLS),
            (root, 'explicit'): (preamble + b',IV=0x102,KEYFORMAT="identity"' + media, None, HLS),
            (root, 'drm'): (preamble + b',KEYFORMAT="com.example.drm"' + media, None, HLS),
            key_url: (key, None, 'application/octet-stream'),
            (key_url, 'wrong'): (b'X' * 16, None, 'application/octet-stream'),
            (key_url, 'html'): (HTML, None, 'text/html'),
            segment: (cipher, None, 'video/mp2t'),
        })
        for agent in ('implicit', 'explicit'):
            self.assertEqual(probes.validate_url(root, [agent]), (True, 'hls-segment'))
        for agent in ('wrong', 'html', 'drm'):
            self.assertFalse(probes.validate_url(root, [agent])[0])

    def test_elapsed_budget_spans_variant_and_user_agent_fallback(self):
        root = ORIGIN + 'media.m3u8'
        clock = [0]

        def slow_fetch(url, *_args, **_kwargs):
            clock[0] += 10
            if url == root:
                return b'#EXTM3U\n#EXTINF:6,\nfirst.ts\n#EXTINF:6,\nlast.ts\n', root, HLS
            raise OSError('slow failed segment')

        with patch.object(probes.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(probes, 'request_bytes', side_effect=slow_fetch) as fetch:
            self.assertFalse(probes.validate_url(root, ['FirstAgent', 'SecondAgent'])[0])
        self.assertEqual([call.args[:2] for call in fetch.call_args_list],
                         [(root, 'FirstAgent'), (ORIGIN + 'last.ts', 'FirstAgent')])

    def test_hls_cyclic_master_is_only_fetched_once(self):
        root = ORIGIN + "index.m3u8"
        fetch = self.mock_fetch({root: (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nindex.m3u8\n", None, HLS)})
        self.assertFalse(probes.validate_url(root, ["one"])[0])
        self.assertEqual(fetch.call_count, 1)

    def test_hls_variant_tree_and_ua_fallback_are_bounded(self):
        def fetch(url, ua, limit):
            name = url.rsplit("/", 1)[-1]
            variants = "".join(f"#EXT-X-STREAM-INF:BANDWIDTH={i}\n{name}-{i}\n" for i in range(1, 7))
            return ("#EXTM3U\n" + variants).encode(), url, HLS

        with patch.object(probes, "request_bytes", side_effect=fetch) as calls:
            self.assertFalse(probes.validate_url(ORIGIN + "root", ["a", "b", "c", "d"])[0])
        self.assertEqual(calls.call_count, probes._REQUESTS_PER_UA * 3)
        self.assertEqual({c.args[1] for c in calls.call_args_list}, {"a", "b", "c"})

    def test_dash_inherits_base_template_and_padded_number(self):
        root = ORIGIN + "manifest.mpd"
        mpd = b'''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT12S">
            <BaseURL>https://cdn.test/asset/</BaseURL>
            <Period><BaseURL>period/</BaseURL>
              <SegmentTemplate media="chunk-$$-$RepresentationID$-$Bandwidth$-$Number%05d$.m4s"
                initialization="init-$RepresentationID$.mp4" timescale="1" duration="6"/>
              <AdaptationSet><BaseURL>audio/</BaseURL>
                <Representation id="aac" bandwidth="128000">
                  <BaseURL>main/</BaseURL><SegmentTemplate startNumber="42"/>
                </Representation>
              </AdaptationSet>
            </Period></MPD>'''
        base = "https://cdn.test/asset/period/audio/main/"
        first, second = (base + f"chunk-$-aac-128000-{i:05d}.m4s" for i in (42, 43))
        self.assertEqual(probes.dash_segment_urls(mpd, root), [first, second])
        fetch = self.mock_fetch({root: (mpd, None, DASH), first: (INIT, None, "video/mp4"),
                                 second: (FRAGMENT, None, "video/mp4")})
        self.assertEqual(probes.validate_url(root, ["VLC"]), (True, "dash-segment"))
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [root, first, second])

    def test_dash_timeline_counts_repeats_and_implicit_times(self):
        mpd = b'''<MPD><Period><AdaptationSet>
          <SegmentTemplate media="$Number%03d$-$Time%05d$.m4s" startNumber="42">
            <SegmentTimeline><S t="100" d="4" r="2"/><S d="6" r="-1"/><S t="130" d="5"/><S d="5"/></SegmentTimeline>
          </SegmentTemplate><Representation id="main"/>
        </AdaptationSet></Period></MPD>'''
        self.assertEqual(probes.dash_segment_urls(mpd, ORIGIN + "m.mpd"), [
            ORIGIN + "049-00135.m4s", ORIGIN + "048-00130.m4s",
        ])

    def test_dash_open_repeat_uses_period_end_offset_without_expanding(self):
        mpd = b'''<MPD><Period duration="PT10S"><AdaptationSet><Representation id="main">
          <SegmentTemplate media="$Number$-$Time$.m4s" startNumber="50" timescale="1000" presentationTimeOffset="9000">
            <SegmentTimeline><S t="9000" d="2000" r="-1"/></SegmentTimeline>
          </SegmentTemplate></Representation></AdaptationSet></Period></MPD>'''
        self.assertEqual(probes.dash_segment_urls(mpd, ORIGIN + "m.mpd"), [
            ORIGIN + "54-17000.m4s", ORIGIN + "53-15000.m4s",
        ])

    def test_dash_segment_list_and_direct_base_ignore_invalid_targets(self):
        mpd = b'''<MPD type="dynamic"><Period><AdaptationSet>
          <SegmentList><Initialization sourceURL="init.mp4"/>
            <SegmentURL media="a.m4s"/><SegmentURL media="http://[::1]/segment"/><SegmentURL media="b.m4s"/>
          </SegmentList><Representation id="video"><BaseURL>chunks/</BaseURL></Representation>
        </AdaptationSet><AdaptationSet><Representation id="single"><BaseURL>main.mp4</BaseURL>
          <SegmentBase indexRange="100-200"><Initialization range="0-99"/></SegmentBase>
        </Representation></AdaptationSet></Period></MPD>'''
        self.assertEqual(probes.dash_segment_urls(mpd, ORIGIN + "m.mpd"), [
            ORIGIN + "chunks/b.m4s", ORIGIN + "chunks/a.m4s", ORIGIN + "main.mp4",
        ])

    def test_dash_media_range_without_media_uses_file_base(self):
        root = ORIGIN + "manifest.mpd"
        mpd = b'''<MPD><Period><AdaptationSet><Representation id="audio"><BaseURL>radio.mp4</BaseURL>
          <SegmentList><Initialization range="0-819"/><SegmentURL mediaRange="820-4095"/></SegmentList>
          </Representation></AdaptationSet></Period></MPD>'''
        self.mock_fetch({root: (mpd, None, DASH)})
        with patch.object(probes, "_request_range", return_value=(FRAGMENT, ORIGIN + "radio.mp4", "audio/mp4")) as fetch:
            self.assertEqual(probes.validate_url(root, ["VLC"]), (True, "dash-segment"))
        self.assertEqual(fetch.call_args.args[3], (820, 4095))
        self.assertEqual(probes.dash_segment_urls(mpd, root), [ORIGIN + "radio.mp4"])

    def test_dash_skips_explicit_protection_at_each_inheritance_level(self):
        root = ORIGIN + "manifest.mpd"
        nodes = [b"<MPD>", b"<Period>", b"<AdaptationSet>", b'<Representation id="a">']
        protection = b'<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>'
        for i in range(len(nodes)):
            with self.subTest(level=nodes[i]):
                mpd = (b"".join(nodes[:i + 1]) + protection + b"".join(nodes[i + 1:]) +
                       b'<BaseURL>video.mp4</BaseURL></Representation></AdaptationSet></Period></MPD>')
                self.assertEqual(probes.dash_segment_urls(mpd, root), [])
        mixed = (b"".join(nodes) + protection + b"<BaseURL>encrypted.mp4</BaseURL></Representation>"
                 b'<Representation id="b"><BaseURL>clear.mp4</BaseURL></Representation></AdaptationSet></Period></MPD>')
        fetch = self.mock_fetch({root: (mixed, None, DASH), ORIGIN + "clear.mp4": (BMFF, None, "video/mp4")})
        self.assertEqual(probes.validate_url(root, ["VLC"]), (True, "dash-segment"))
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [root, ORIGIN + "clear.mp4"])

    def test_dash_clear_subtitles_and_audio_do_not_prove_protected_video(self):
        mpd = b'''<MPD><Period>
        <AdaptationSet contentType="video"><ContentProtection schemeIdUri="test-drm"/>
          <Representation><BaseURL>video.mp4</BaseURL></Representation></AdaptationSet>
        <AdaptationSet contentType="text">
          <Representation codecs="stpp"><BaseURL>subs.mp4</BaseURL></Representation></AdaptationSet>
        <AdaptationSet mimeType="audio/mp4">
          <Representation><BaseURL>audio.mp4</BaseURL></Representation></AdaptationSet>
        </Period></MPD>'''
        self.assertEqual(probes.dash_segment_urls(mpd, ORIGIN + 'manifest.mpd'), [])

    def test_dash_rejects_truncated_xml_dtd_and_non_mpd_xml(self):
        root = ORIGIN + "manifest.mpd"
        for body in (HTML, b"<html><MPD/></html>", b"<MPD><Period>" + b" " * probes._MANIFEST_LIMIT,
                     b'<!DOCTYPE MPD [<!ENTITY url SYSTEM "https://untrusted.test">]><MPD/>'):
            with self.subTest(prefix=body[:30]):
                self.assertEqual(probes.dash_segment_urls(body, root), [])
        fetch = self.mock_fetch({root: (HTML, None, DASH)})
        self.assertEqual(probes.validate_url(root, ["VLC"]), (False, "DASH segments unavailable"))
        self.assertEqual(fetch.call_count, 1)

    def test_raw_media_uses_ua_fallback_without_leaking_failure(self):
        root = ORIGIN + "feed?secret=abc"
        fetch = self.mock_fetch({(root, probes.UA_BROWSER): (TS, None, "video/mp2t")})
        self.assertEqual(probes.validate_url(root, [probes.UA_VLC]), (False, "unavailable"))
        self.assertEqual(probes.validate_url(root, [probes.UA_VLC, probes.UA_BROWSER]), (True, "raw-media"))
        self.assertEqual([c.args[1] for c in fetch.call_args_list], [probes.UA_VLC, probes.UA_VLC, probes.UA_BROWSER])


class _Response(io.BytesIO):
    def __init__(self, body, url, status=200, **headers):
        super().__init__(body)
        self.url, self.status, self.headers = url, status, headers

    def geturl(self):
        return self.url

    def read1(self, n=-1):
        if n <= 0:
            raise AssertionError("unbounded read")
        return super().read1(n)


def _redirect(req, location, fp=None):
    headers = Message()
    headers["Location"] = location
    return urllib.error.HTTPError(req.full_url, 302, "Redirect", headers, fp or io.BytesIO())


class RequestTests(unittest.TestCase):
    def test_bounded_get_supported_headers_and_verified_tls(self):
        url = ORIGIN + "long.ts"
        with patch.object(probes._OPENER, "open", return_value=_Response(TS, url)) as open_:
            self.assertEqual(probes.request_bytes(url, "Agent", 400), (TS[:400], url, ""))
        req = open_.call_args.args[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.get_header("Range"), "bytes=0-399")
        self.assertEqual(req.get_header("User-agent"), "Agent")
        self.assertFalse(req.has_header("Referer"))
        self.assertEqual(probes._SSL_CONTEXT.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(probes._SSL_CONTEXT.check_hostname)
        self.assertLessEqual(open_.call_args.kwargs["timeout"], probes.TIMEOUT)

    def test_redirect_does_not_read_body_and_forwards_validated_referrer(self):
        url, final = ORIGIN + "old.ts", ORIGIN + "new.ts"
        referrer = "https://player.test/watch#not-on-the-wire"
        body = io.BytesIO(b"redirect body may not end")
        with patch.object(body, "read", side_effect=AssertionError("redirect body was read")):
            def open_(req, timeout):
                self.assertEqual(req.get_header("Referer"), "https://player.test/watch")
                self.assertEqual(req.get_header("Range"), "bytes=0-399")
                if req.full_url == url:
                    raise _redirect(req, "new.ts", body)
                self.assertEqual(req.full_url, final)
                return _Response(TS, final, 206, **{"Content-Range": "bytes 0-399/752", "Content-Type": "video/mp2t"})

            with patch.object(probes._OPENER, "open", side_effect=open_) as mock:
                self.assertEqual(probes.request_bytes(url, "Agent", 400, referrer=referrer), (TS[:400], final, "video/mp2t"))
            self.assertEqual(mock.call_count, 2)
        self.assertTrue(body.closed)

    def test_nonpublic_addresses_invalid_urls_and_referrer_are_rejected(self):
        for host in ("localhost", "loopback.localhost.", "media.local", "router", "127.1", "0177.0.0.1",
                     "0x7f.0.0.1", "127.0.0.1.", "192.168.1.2", "100.64.0.1", "169.254.169.254",
                     "224.0.0.1", "[::1]", "[::ffff:10.0.0.4]", "[fe80::1]", "[fc00::5]", "[ff02::1]"):
            with self.subTest(host=host):
                self.assertFalse(probes.safe_probe_url("http://" + host + "/"))
        self.assertTrue(probes.safe_probe_url("https://8.8.8.8:443/a.ts"))
        self.assertTrue(probes.safe_probe_url("https://[2606:4700:4700::1111]/a.ts"))
        self.assertTrue(probes.safe_probe_url(ORIGIN))
        for bad_url in ("http://[2606:4700::1111]extra/path", "https://example.test:0/",
                        "https://example.test:70000/", "file:///etc/passwd", "https://%31%32%37.0.0.1/"):
            self.assertFalse(probes.safe_probe_url(bad_url))
        with patch.object(probes._OPENER, "open") as open_:
            for referrer in ("http://private/", "ftp://player.test/", "https://player.test/\r\nCookie: stolen",
                             "https://user:secret@player.test/"):
                self.assertEqual(probes.validate_url(ORIGIN, ["VLC"], referrer=referrer), (False, "invalid probe referrer"))
                with self.assertRaisesRegex(ValueError, "^invalid probe referrer$"):
                    probes.request_bytes(ORIGIN, "VLC", referrer=referrer)
            open_.assert_not_called()

    def test_nonpublic_redirect_not_opened_and_errors_are_sanitized(self):
        url = ORIGIN + "private?token=secret"
        with patch.object(probes._OPENER, "open", side_effect=lambda req, timeout: _redirect(req, "//10.4.0.1/admin")) as open_:
            with self.assertRaisesRegex(OSError, "^probe request failed$"):
                probes.request_bytes(url, "Agent")
        self.assertEqual(open_.call_count, 1)
        with patch.object(probes._OPENER, "open", side_effect=urllib.error.URLError(url)):
            self.assertEqual(probes.validate_url(url, ["Agent"]), (False, "unavailable"))

    def test_redirect_chain_has_a_fixed_limit(self):
        def redirect(req, timeout):
            raise _redirect(req, req.full_url + "x")

        with patch.object(probes._OPENER, "open", side_effect=redirect) as open_:
            with self.assertRaisesRegex(OSError, "^probe request failed$"):
                probes.request_bytes(ORIGIN, "Agent")
        self.assertEqual(open_.call_count, probes._MAX_REDIRECTS + 1)

    def test_nonzero_partial_range_requires_matching_content_range(self):
        url = ORIGIN + "media.mp4"
        for status, value in ((200, ""), (206, "bytes 0-399/4000"), (206, "bytes 100-600/4000"),
                              (206, "bytes 100-499/4000")):
            with self.subTest(status=status, value=value), patch.object(probes._OPENER, "open",
                    return_value=_Response(TS, url, status, **{"Content-Range": value})) as open_:
                if value == "bytes 100-499/4000":
                    self.assertEqual(probes._request_range(url, "Agent", 400, (100, 800))[0], TS[:400])
                    self.assertEqual(open_.call_args.args[0].get_header("Range"), "bytes=100-499")
                else:
                    with self.assertRaises(OSError):
                        probes._request_range(url, "Agent", 400, (100, 800))


if __name__ == "__main__":
    unittest.main()
