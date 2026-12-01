import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import updates

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
LIST = '<html><span>War Era 0.29.0-beta.1</span><a href="/en/articles/v0-29-0-abc">x</a>' \
       '<a href="/en/articles/a-players-guide-to-fishing-123">y</a><a href="/en/articles/v0-29-0-abc">x</a></html>'
ART = ('<html><head><title>v0.29.0 | War Era</title></head><body><script>{"createdAt":"2026-12-01T10:00:00.000Z"}</script>'
       '<p>v0.29.0 notvatou December 1, 2026 official Break Room level 2 now costs 40 steel. '
       'Light ammo damage is up. Leaders will lead. Open the app</p></body></html>')


class UpdateWatcher(unittest.TestCase):
    def test_reads_new_update_posts_once_and_tags_goods(self):
        calls = []
        def fetcher(url):
            calls.append(url)
            return LIST if url == updates.LIST_URL else ART
        with tempfile.TemporaryDirectory() as tmp:
            updates.write_updates(Path(tmp, 'pub'), Path(tmp, 'arch'), NOW, fetcher, pause=0)
            feed = json.loads(Path(tmp, 'pub', 'updates.json').read_text())
            self.assertEqual(feed['version'], '0.29.0-beta.1')
            self.assertEqual(len(feed['articles']), 1)          # the guide is not an update
            a = feed['articles'][0]
            self.assertEqual((a['kind'], a['version'], a['published_at'][:10]), ('release', '0.29.0', '2026-12-01'))
            self.assertIn('40 steel', a['goods']['steel'])
            self.assertIn('lightAmmo', a['goods'])
            self.assertNotIn('ammo', a['goods'])               # light ammo is not plain ammo
            self.assertNotIn('lead', a['goods'])               # "will lead" is a verb
            n = len(calls)
            updates.write_updates(Path(tmp, 'pub'), Path(tmp, 'arch'), NOW + timedelta(minutes=10), fetcher, pause=0)
            self.assertEqual(len(calls), n)                    # within the hour: no request at all
            updates.write_updates(Path(tmp, 'pub'), Path(tmp, 'arch'), NOW + timedelta(hours=1), fetcher, pause=0)
            self.assertEqual(len(calls), n + 1)                # an hour on: the list only, the article is known

    def test_a_dead_site_keeps_the_last_list(self):
        def down(url):
            raise OSError('unreachable')
        with tempfile.TemporaryDirectory() as tmp:
            updates.write_updates(Path(tmp, 'pub'), Path(tmp, 'arch'), NOW, down, pause=0)
            feed = json.loads(Path(tmp, 'pub', 'updates.json').read_text())
            self.assertEqual(feed['articles'], [])


if __name__ == '__main__':
    unittest.main()
