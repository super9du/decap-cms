from hashlib import sha256
import unittest

from render import LOG_PATTERN, report_line


class ReferrerTest(unittest.TestCase):
    def line(self, value, index=None):
        text = f'site.test 192.0.2.1 - - [26/Dec/2026:04:00:00 +0800] "GET / HTTP/2.0" 200 123 "{value}" "Browser"'
        return report_line(LOG_PATTERN.fullmatch(text), 'site.test', index or {}, {})

    def test_old_records_and_recovery(self):
        old = self.line('-')
        self.assertIn('"-" "Browser"', old)
        key = sha256(old.rstrip().encode()).hexdigest()
        self.assertEqual(self.line('-', {key: 'https://site.test/posts/'}), self.line('https://site.test/posts/'))

    def test_sensitive_fields(self):
        self.assertEqual(self.line('https://site.test/posts/?token=private#anchor'), self.line('https://site.test/posts/'))
        for invalid in ('https://user:password@site.test/', 'file:///secret', 'invalid'):
            self.assertEqual(self.line(invalid), self.line('-'))
