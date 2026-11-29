import unittest
import build


class BuilderTests(unittest.TestCase):
    def test_known_broadcaster_brand_groups(self):
        self.assertEqual(build.brand_for("BBC World News"), "BBC")
        self.assertEqual(build.brand_for("Astro Ria"), "Astro")
        self.assertEqual(build.brand_for("National Geographic Wild"), "National Geographic")
        self.assertEqual(build.brand_for("ESPN 2"), "ESPN")

    def test_unknown_channel_is_not_guessed(self):
        self.assertEqual(build.brand_for("Township Community Television"), "")

    def test_m3u_parser_preserves_options_and_url(self):
        source = '''#EXTM3U\n#EXTINF:-1 tvg-id="bbc" group-title="News",BBC News\n#EXTVLCOPT:http-user-agent=TestAgent\nhttps://example.test/live.m3u8\n'''
        result = build.parse(source, "test")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["group"], "News")
        self.assertEqual(result[0]["name"], "BBC News")
        self.assertEqual(result[0]["opts"], ["#EXTVLCOPT:http-user-agent=TestAgent"])

    def test_dash_template_resolves_representation_and_sequence(self):
        mpd = b'''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet>
        <SegmentTemplate media="chunk-$RepresentationID$-$Number%05d$.m4s" startNumber="42"/>
        <Representation id="video" bandwidth="800000"/>
        </AdaptationSet></Period></MPD>'''
        urls = list(build.dash_segment_urls(mpd, "https://cdn.test/channel/manifest.mpd"))
        self.assertEqual(urls[0], "https://cdn.test/channel/chunk-video-00042.m4s")

    def test_credential_urls_are_never_republished(self):
        self.assertFalse(build.safe_candidate_url("http://user:pass@example.test/live.m3u8"))
        self.assertFalse(build.safe_candidate_url("http://103.196.177.230:80/user/pass/12.m3u8", "prev"))
        self.assertFalse(build.safe_candidate_url("https://example.test/channel", "adg-roch"))
        self.assertTrue(build.safe_candidate_url("https://example.test/live.m3u8", "iptv-org"))

    def test_html_error_page_is_not_media(self):
        self.assertFalse(build.media_payload(b"<html><body>blocked</body></html>" + b" " * 200, "text/html"))


if __name__ == "__main__":
    unittest.main()
