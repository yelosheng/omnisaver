"""Tests for XHS direct HTTP SSR metadata extraction and MCP fallback."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from services.xhs_service import XHSService


SAMPLE_HTML = """<!doctype html>
<html><head></head><body>
<script>window.__INITIAL_STATE__={"AiNoteDetailStore":{"noteDetailMap":new Map([])},"extra":undefined,"arr":[undefined,1],"note":{"noteDetailMap":{"6b048d890000000014011400":{"note":{"noteId":"6b048d890000000014011400","title":"Test Video","desc":"Body text","type":"normal","time":1795460489000,"ipLocation":"美国","user":{"userId":"u123","nickname":"Author","avatar":""},"interactInfo":{"likedCount":"10","collectedCount":"5","commentCount":"2"},"imageList":[]}}}}}</script>
</body></html>
"""


class TestXHSHttpFetch(unittest.TestCase):
    def test_extract_initial_state_note_handles_js_literals(self):
        note = XHSService._extract_initial_state_note(SAMPLE_HTML, '6b048d890000000014011400')
        self.assertIsNotNone(note)
        self.assertEqual(note['title'], 'Test Video')
        self.assertEqual(note['user']['nickname'], 'Author')

    def test_extract_initial_state_note_returns_none_when_missing(self):
        self.assertIsNone(XHSService._extract_initial_state_note('<html></html>', 'abc'))
        self.assertIsNone(XHSService._extract_initial_state_note(SAMPLE_HTML, 'other_id'))

    def test_get_post_via_http_success(self):
        mock_resp = MagicMock(status_code=200, text=SAMPLE_HTML)
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = XHSService(base_path=tmpdir, create_date_folders=False)
            with patch('services.xhs_service.requests.get', return_value=mock_resp):
                data = svc._get_post_via_http(
                    'https://www.xiaohongshu.com/explore/6b048d890000000014011400?xsec_token=tok',
                    '6b048d890000000014011400',
                )
        self.assertIsNotNone(data)
        self.assertEqual(data['data']['note']['title'], 'Test Video')

    def test_save_post_prefers_http_and_skips_mcp(self):
        mock_resp = MagicMock(status_code=200, text=SAMPLE_HTML)
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = XHSService(base_path=tmpdir, create_date_folders=False)
            with patch('services.xhs_service.requests.get', return_value=mock_resp), \
                 patch.object(svc, '_check_login_status') as mock_login, \
                 patch.object(svc, '_get_post') as mock_mcp:
                result = svc.save_post(
                    'https://www.xiaohongshu.com/explore/6b048d890000000014011400?xsec_token=tok'
                )
            mock_login.assert_not_called()
            mock_mcp.assert_not_called()
            self.assertEqual(result['feed_id'], '6b048d890000000014011400')
            self.assertEqual(result['title'], 'Test Video')
            self.assertTrue((Path(result['save_path']) / 'metadata.json').exists())

    def test_save_post_falls_back_to_mcp_when_http_returns_none(self):
        mcp_data = {
            'data': {
                'note': {
                    'noteId': '6b048d890000000014011400',
                    'title': 'MCP Title',
                    'desc': 'MCP Desc',
                    'type': 'normal',
                    'user': {'userId': 'u1', 'nickname': 'McpUser', 'avatar': ''},
                    'interactInfo': {},
                    'imageList': [],
                }
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = XHSService(base_path=tmpdir, create_date_folders=False)
            with patch.object(svc, '_get_post_via_http', return_value=None), \
                 patch.object(svc, '_check_login_status', return_value=(True, 'ok')) as mock_login, \
                 patch.object(svc, '_get_post', return_value=mcp_data) as mock_mcp:
                result = svc.save_post(
                    'https://www.xiaohongshu.com/explore/6b048d890000000014011400?xsec_token=tok'
                )
            mock_login.assert_called_once()
            mock_mcp.assert_called_once_with('6b048d890000000014011400', 'tok')
            self.assertEqual(result['title'], 'MCP Title')


if __name__ == '__main__':
    unittest.main()
