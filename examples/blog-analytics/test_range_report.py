from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from range_report import report_html


class RangeReportTest(unittest.TestCase):
    def test_invalid_utf8_in_goaccess_output_keeps_report_available(self):
        def generate_report(command, **kwargs):
            Path(command[-1]).write_bytes(
                b'<html><head></head><body><div class="wrap-general">'
                + '正常请求'.encode('utf-8')
                + b'\xff</div></body></html>'
            )

        with TemporaryDirectory() as folder:
            snapshot = Path(folder) / 'range.log'
            snapshot.write_text(
                '2026-01-01 2026-01-01 Asia/Shanghai\n'
                '2026-01-01\t报告记录\n',
                encoding='utf-8',
            )
            with patch('render.subprocess.run', side_effect=generate_report):
                html, status = report_html(snapshot, 'C', {})

        self.assertEqual(status, 200)
        self.assertIn('正常请求\ufffd', html)
        self.assertIn('data-preset="7"', html)
