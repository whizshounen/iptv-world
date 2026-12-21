import unittest
from unittest.mock import patch

import astro_quality as quality
import probes


URL = 'https://example.net/live.m3u8'


class AstroQualityTests(unittest.TestCase):
    def test_static_video_and_motion_at_the_edges_are_not_enough(self):
        black = bytes(quality.FRAME_BYTES)
        edge = bytes([255]) * (40 * quality.WIDTH) + black[40 * quality.WIDTH:]
        moving = bytes([100]) * quality.FRAME_BYTES
        self.assertFalse(quality.moving([black, black]))
        self.assertFalse(quality.moving([black, edge]))
        self.assertTrue(quality.moving([black, moving]))

    def test_vod_even_with_valid_segments_is_not_live(self):
        attempt = probes._Attempt(probes.UA_VLC, None, float('inf'))
        body = b'#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nfeature.ts\n#EXT-X-ENDLIST\n'
        with patch.object(attempt, 'manifest', return_value=(body, URL, '', 4096)):
            self.assertEqual(quality._live_segments(attempt, URL), [])

    def test_offline_slate_is_rejected_even_if_video_moves(self):
        frame1, frame2 = bytes(quality.FRAME_BYTES), bytes([200]) * quality.FRAME_BYTES
        with patch.object(quality, 'available', return_value=True), \
                patch.object(quality, '_live_segments', return_value=[(None, probes._Resource(URL), 'hls')]), \
                patch.object(probes._Attempt, 'fetch', return_value=(b'test media', URL, 'video/mp2t')), \
                patch.object(quality, '_frames', return_value=[frame1, frame2]), \
                patch.object(quality, '_text', return_value='CHANNEL IS CURRENTLY\nOFFLINE'):
            self.assertEqual(quality.verify(URL, probes.UA_VLC), (False, 'offline or preview slate'))

    def test_valid_live_motion_with_ordinary_text_qualifies(self):
        frame1, frame2 = bytes(quality.FRAME_BYTES), bytes([200]) * quality.FRAME_BYTES
        with patch.object(quality, 'available', return_value=True), \
                patch.object(quality, '_live_segments', return_value=[(None, probes._Resource(URL), 'hls')]), \
                patch.object(probes._Attempt, 'fetch', return_value=(b'test media', URL, 'video/mp2t')), \
                patch.object(quality, '_frames', return_value=[frame1, frame2]), \
                patch.object(quality, '_text', return_value='New season: preview of the next episode'):
            self.assertEqual(quality.verify(URL, probes.UA_VLC), (True, 'decoded moving television'))


if __name__ == '__main__':
    unittest.main()
