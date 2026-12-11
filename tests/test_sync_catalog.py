import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

spec = importlib.util.spec_from_file_location("sync_catalog", Path(__file__).parents[1] / "scripts" / "sync_catalog.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.games = [{"name": "Fisch", "slug": "fisch", "descriptions": {"en": "Fishing progression and rods."}, "updatedAt": "2026-12-11", "sample": False}]
        self.queue = {"requested_date": "2026-12-10", "sites": [{"domain": "example.org", "tier": "S", "traffic_evidence": {"private": "do not publish"}}]}
        self.registry = [{"domain": "example.org", "status": "online", "topic_name": "Example Game", "lastUpdated": "2026-12-09T01:00:00Z", "private": "do not publish"}]

    def inspect(self, domain):
        if domain == "www.patchmanual.com":
            return {"url": sync.HUB, "description": "Game guides", "roblox": True,
                    "platforms": {sync.HUB + "games/fisch/": "Roblox Guides"},
                    "locations": [sync.HUB + "games/fisch/", sync.HUB + "games/fisch/codes/", sync.HUB + "tools/"] +
                                 [sync.HUB + "tools/" + slug + "/" for _, slug in sync.TOOLS]}
        return {"url": "https://www.example.org/", "description": "Crafting and exploration.", "roblox": False,
                "locations": ["https://www.example.org/guide/", "https://www.example.org/platform/"]}

    def catalog(self):
        return sync.build_catalog(self.games, self.queue, self.registry, self.inspect)

    def test_only_current_eligible_online_sites(self):
        for tier, status in (("S", "online"), ("A", "online"), ("B", "online"), ("C", "online"), ("A", "offline"), ("S", "archived"), ("A", "unknown")):
            with self.subTest(tier=tier, status=status):
                self.queue['sites'][0]['tier'] = tier
                self.registry[0]['status'] = status
                expected = 1 if tier in ('S', 'A') and status == 'online' else 0
                self.assertEqual(len(sync.select_sites(self.queue, self.registry)), expected)
        self.assertEqual(sync.select_sites(self.queue, []), [])

    def test_queue_offline_overrides_registry(self):
        self.queue['sites'][0]['status'] = 'offline'
        self.assertEqual(sync.select_sites(self.queue, self.registry), [])

    def test_latest_report_uses_date_not_mtime(self):
        with tempfile.TemporaryDirectory() as folder:
            for day in ('2026-12-11', '2026-12-10', 'not-a-date'):
                path = Path(folder) / day / 'retention-queue.json'
                path.parent.mkdir()
                path.write_text('{}')
            self.assertEqual(sync.latest_queue(folder).parent.name, '2026-12-11')

    def test_missing_report_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                sync.latest_queue(folder)

    def test_published_games_and_verified_routes(self):
        catalog = self.catalog()
        self.assertEqual(len(catalog['entries']), 3)
        fisch = catalog['entries'][0]
        self.assertEqual(fisch['url'], sync.HUB + 'games/fisch/')
        self.assertEqual([link['label'] for link in fisch['links']], ['Game guides', 'Code checks'])
        tools = catalog['entries'][1]
        self.assertEqual(tools['category'], 'Interactive Tools')
        self.assertEqual(tools['url'], sync.HUB + 'tools/')
        self.assertEqual(len(tools['links']), 4)
        for link in tools['links']:
            self.assertIn(link['url'], self.inspect('www.patchmanual.com')['locations'])
            files = sync.render_files(catalog)
            for name in ('index.html', 'catalog.json', 'README.md'):
                self.assertIn(link['url'], files[name])
        self.assertEqual(catalog['entries'][2]['category'], 'PC / Indie Guides')
        for missing in tools['links']:
            def incomplete(domain):
                metadata = self.inspect(domain)
                if domain == 'www.patchmanual.com':
                    metadata['locations'].remove(missing['url'])
                return metadata
            with self.subTest(missing=missing['url']), self.assertRaises(ValueError):
                sync.build_catalog(self.games, self.queue, self.registry, incomplete)

    def test_sample_and_unpublished_games_excluded(self):
        for field in ({'sample': True}, {'status': 'offline'}):
            self.games[0].update(field)
            self.assertEqual(len(self.catalog()['entries']), 2)
            self.games[0] = {**self.games[0], 'sample': False, 'status': 'online'}
        self.games[0]['slug'] = 'not-published'
        with self.assertRaises(ValueError):
            self.catalog()

    def test_private_source_fields_not_serialized(self):
        output = json.dumps(sync.render_files(self.catalog()))
        for private in ('do not publish', 'traffic_evidence', 'retention', '"tier"'):
            self.assertNotIn(private, output)

    def test_source_failure_aborts(self):
        with mock.patch.object(sync, 'fetch', side_effect=OSError('unavailable')):
            with self.assertRaises(OSError):
                sync.build_catalog(self.games, self.queue, self.registry)

    def test_safe_html_and_follow_links(self):
        self.games[0]['name'] = '<script>bad()</script>'
        output = sync.render_html(self.catalog())
        self.assertNotIn('<script>bad()</script>', output)
        self.assertIn('&lt;script&gt;bad()&lt;/script&gt;', output)
        self.assertIn('target="_blank" rel="noopener"', output)
        self.assertNotIn('nofollow', output)

    def test_public_fields_reject_private_values(self):
        for value in ('/' + 'root/private', 'someone' + '@' + 'example.org', '192.0.' + '2.1', 'gh' + 'p_example', 'p' + 'ub-123'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                sync.public_text(value)

    def test_urls_stay_on_domain(self):
        self.assertEqual(sync.public_url('https://www.example.org/guide/', 'example.org'), 'https://www.example.org/guide/')
        for url in ('http://example.org/', 'https://other.org/', 'https://user' + '@' + 'example.org/', 'https://example.org/?key=value'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                sync.public_url(url, 'example.org')

    def test_deterministic_files_and_valid_sitemap(self):
        catalog = self.catalog()
        self.assertEqual(sync.render_files(catalog), sync.render_files(copy.deepcopy(catalog)))
        files = sync.render_files(catalog)
        self.assertEqual(set(files), set(sync.PUBLIC_FILES))
        self.assertEqual(ET.fromstring(files['sitemap.xml'])[0][0].text, sync.BASE)
        self.assertIn('Allow: /', files['robots.txt'])
        for content in files.values():
            sync.public_text(content)


if __name__ == '__main__':
    unittest.main()
