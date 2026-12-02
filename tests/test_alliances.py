import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import alliances

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


class Alliances(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pub, self.arch = Path(self.tmp.name) / 'pub', Path(self.tmp.name) / 'arch'
        self.calls, self.fetches = [], []

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, proc, params):
        self.calls.append(proc)
        if proc == 'country.getAllCountries':
            return [{'_id': 'uk', 'allianceId': 'a1', 'code': 'gb'}, {'_id': 'fr', 'allianceId': 'a1', 'code': 'fr'}, {'_id': 'de', 'code': 'de'}]
        return {'name': 'Pact', 'avatarUrl': 'https://media.example/a1-1.png'}

    def fetch(self, url):
        self.fetches.append(url)
        return b'PNG'

    def test_logo_copied_and_served_once_a_day(self):
        alliances.write_alliances(self.call, self.pub, self.arch, NOW, fetch=self.fetch)
        feed = json.loads((self.pub / 'alliances.json').read_text())
        self.assertEqual(feed['alliances']['a1'], {'name': 'Pact', 'countries': ['fr', 'uk'], 'logo': 'alliances/a1.png'})
        self.assertEqual((self.pub / 'alliances' / 'a1.png').read_bytes(), b'PNG')
        alliances.write_alliances(self.call, self.pub, self.arch, NOW + timedelta(hours=2), fetch=self.fetch)
        self.assertEqual(len(self.calls), 2)                      # not asked again within the day
        alliances.write_alliances(self.call, self.pub, self.arch, NOW + timedelta(days=1), fetch=self.fetch)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.fetches), 4)                    # logo + 3 flags once; nothing again
        self.assertEqual(sorted(f.name for f in (self.pub / 'flags').iterdir()), ['de.svg', 'fr.svg', 'gb.svg'])

    def test_failed_download_does_not_fail(self):
        def bad(url):
            raise OSError('down')
        alliances.write_alliances(self.call, self.pub, self.arch, NOW, fetch=bad)
        feed = json.loads((self.pub / 'alliances.json').read_text())
        self.assertIsNone(feed['alliances']['a1']['logo'])


if __name__ == '__main__':
    unittest.main()
