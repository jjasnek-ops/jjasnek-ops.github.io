import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error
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
                expected = 1 if status == 'online' else 0
                self.assertEqual(len(sync.select_sites(self.queue, self.registry)), expected)
        self.assertEqual(sync.select_sites(self.queue, []), [])

    def test_new_online_sites_without_queue_entries(self):
        self.queue['sites'] = []
        self.assertEqual(sync.select_sites(self.queue, self.registry), self.registry)
        for status in ('offline', 'archived', 'unknown', None):
            with self.subTest(status=status):
                self.registry[0]['status'] = status
                self.assertEqual(sync.select_sites(self.queue, self.registry), [])

    def test_queue_non_online_overrides_registry(self):
        for status in ('offline', 'archived', 'unknown', None):
            with self.subTest(status=status):
                self.queue['sites'][0].update(domain='www.example.org', status=status)
                self.assertEqual(sync.select_sites(self.queue, self.registry), [])

    def test_patchmanual_excluded_from_independent_sites(self):
        self.registry.append({'domain': 'www.patchmanual.com', 'status': 'online'})
        self.assertEqual(sync.select_sites(self.queue, self.registry), self.registry[:1])
        self.assertEqual(len(self.catalog()['entries']), 3)

    def test_short_term_socialbar_excluded_from_public_catalog(self):
        self.registry[0]['monetization_track'] = 'long_term_adsense'
        self.registry.append({'domain': 'stealananimepackguide.wiki', 'status': 'online',
                              'monetization_track': 'short_term_socialbar'})
        self.queue['sites'].append({'domain': 'stealananimepackguide.wiki', 'tier': 'S'})
        self.assertEqual(sync.select_sites(self.queue, self.registry), self.registry[:1])
        with mock.patch.object(sync, 'inspect_site', side_effect=self.inspect) as inspect:
            catalog = sync.build_catalog(self.games, self.queue, self.registry, inspect)
        self.assertNotIn(mock.call('stealananimepackguide.wiki'), inspect.call_args_list)
        for content in sync.render_files(catalog).values():
            self.assertNotIn('stealananimepackguide.wiki', content)

    def inspect_sitemaps(self, sources):
        def fetch(url):
            value = sources[url]
            if isinstance(value, Exception):
                raise value
            return value, url
        with mock.patch.object(sync, 'fetch', side_effect=fetch) as fetched:
            result = sync.inspect_site('example.org')
        return result, fetched

    def test_urlset_metadata_and_page_locations(self):
        result, _ = self.inspect_sitemaps({
            'https://example.org/': '<meta name="description" content="Public guide">Roblox',
            'https://example.org/sitemap.xml': '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.org/guide/</loc></url></urlset>'})
        self.assertEqual(result['description'], 'Public guide')
        self.assertTrue(result['roblox'])
        self.assertEqual(result['locations'], ['https://example.org/guide/'])

    def test_sitemapindex_fetches_children_and_deduplicates_pages(self):
        result, fetched = self.inspect_sitemaps({
            'https://example.org/': '',
            'https://example.org/sitemap.xml': '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>https://www.example.org/pages.xml</loc></sitemap><sitemap><loc>https://example.org/nested.xml</loc></sitemap></sitemapindex>',
            'https://www.example.org/pages.xml': '<urlset><url><loc>https://www.example.org/guide/</loc></url></urlset>',
            'https://example.org/nested.xml': '<sitemapindex><sitemap><loc>https://www.example.org/pages.xml</loc></sitemap><sitemap><loc>https://example.org/more.xml</loc></sitemap></sitemapindex>',
            'https://example.org/more.xml': '<urlset><url><loc>https://www.example.org/guide/</loc></url><url><loc>https://example.org/codes/</loc></url></urlset>'})
        self.assertEqual(result['locations'], ['https://example.org/codes/', 'https://www.example.org/guide/'])
        self.assertEqual(fetched.call_count, 5)

    def test_sitemap_404_falls_back_to_sitemap_index(self):
        for document, children in (
                ('<urlset><url><loc>https://example.org/guide/</loc></url></urlset>', {}),
                ('<sitemapindex><sitemap><loc>https://example.org/pages.xml</loc></sitemap></sitemapindex>',
                 {'https://example.org/pages.xml': '<urlset><url><loc>https://example.org/guide/</loc></url></urlset>'})):
            with self.subTest(document=document):
                result, fetched = self.inspect_sitemaps({
                    'https://example.org/': '',
                    'https://example.org/sitemap.xml': urllib.error.HTTPError('https://example.org/sitemap.xml', 404, 'Not found', {}, None),
                    'https://example.org/sitemap-index.xml': document, **children})
                self.assertEqual(result['locations'], ['https://example.org/guide/'])
                self.assertIn(mock.call('https://example.org/sitemap-index.xml'), fetched.call_args_list)

    def test_sitemap_failures_do_not_trigger_fallback(self):
        for failure in (urllib.error.HTTPError('https://example.org/sitemap.xml', 503, 'Unavailable', {}, None),
                        OSError('unavailable')):
            with self.subTest(failure=type(failure).__name__), self.assertRaises(OSError):
                self.inspect_sitemaps({'https://example.org/': '', 'https://example.org/sitemap.xml': failure})

    def test_sitemap_children_fail_closed(self):
        for child in (OSError('unavailable'), '<html/>', '<broken'):
            with self.subTest(child=child), self.assertRaises((OSError, ValueError, ET.ParseError)):
                self.inspect_sitemaps({
                    'https://example.org/': '',
                    'https://example.org/sitemap.xml': '<sitemapindex><sitemap><loc>https://example.org/pages.xml</loc></sitemap></sitemapindex>',
                    'https://example.org/pages.xml': child})

    def test_sitemap_urls_must_be_public_and_same_domain(self):
        for kind, row in (('urlset', 'url'), ('sitemapindex', 'sitemap')):
            for location in ('https://other.org/pages.xml', 'http://example.org/',
                             'https://example.org/?key=value', 'https://example.org/' + 'root/private'):
                with self.subTest(kind=kind, location=location), self.assertRaises(ValueError):
                    self.inspect_sitemaps({
                        'https://example.org/': '',
                        'https://example.org/sitemap.xml': f'<{kind}><{row}><loc>{location}</loc></{row}></{kind}>'})

    def test_cyclic_sitemap_index_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Cyclic'):
            self.inspect_sitemaps({
                'https://example.org/': '',
                'https://example.org/sitemap.xml': '<sitemapindex><sitemap><loc>https://example.org/sitemap.xml</loc></sitemap></sitemapindex>'})

    def test_main_source_failure_preserves_existing_public_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reports = root / '2026-12-21'
            reports.mkdir()
            (reports / 'retention-queue.json').write_text(json.dumps(self.queue))
            (root / 'games.json').write_text(json.dumps(self.games))
            (root / 'sites.json').write_text(json.dumps(self.registry))
            for name in sync.PUBLIC_FILES:
                (root / name).write_text('existing public output')
            argv = ['sync_catalog.py', '--games', str(root / 'games.json'), '--reports', folder,
                    '--sites', str(root / 'sites.json'), '--output', folder]
            with mock.patch('sys.argv', argv), mock.patch.object(sync, 'fetch', side_effect=OSError('unavailable')):
                with self.assertRaises(OSError):
                    sync.main()
            for name in sync.PUBLIC_FILES:
                self.assertEqual((root / name).read_text(), 'existing public output')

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

    def test_sample_and_offline_games_excluded(self):
        for field in ({'sample': True}, {'status': 'offline'}):
            self.games[0].update(field)
            self.assertEqual(len(self.catalog()['entries']), 2)
            self.games[0] = {**self.games[0], 'sample': False, 'status': 'online'}

    def test_individual_game_missing_from_sitemap_excluded(self):
        expected = self.catalog()
        self.games.insert(0, {**self.games[0], 'name': 'Hollow Knight', 'slug': 'hollow-knight',
                              'status': 'online'})
        catalog = self.catalog()
        self.assertEqual(catalog, expected)
        for content in sync.render_files(catalog).values():
            self.assertNotIn('Hollow Knight', content)
            self.assertNotIn('games/hollow-knight/', content)

    def test_all_online_games_missing_from_sitemap_fails_closed(self):
        self.games.append({**self.games[0], 'name': 'Hollow Knight', 'slug': 'hollow-knight',
                           'status': 'online'})

        def no_published_games(domain):
            metadata = self.inspect(domain)
            if domain == 'www.patchmanual.com':
                metadata['locations'] = [url for url in metadata['locations'] if '/games/' not in url]
                metadata['platforms'] = {}
            return metadata

        with self.assertRaisesRegex(ValueError, '^Game section is not in the published sitemap$'):
            sync.build_catalog(self.games, self.queue, self.registry, no_published_games)

    def test_invalid_unpublished_game_slug_rejected(self):
        self.games.insert(0, {**self.games[0], 'slug': '../hollow-knight'})
        with self.assertRaisesRegex(ValueError, '^Invalid game slug$'):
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
