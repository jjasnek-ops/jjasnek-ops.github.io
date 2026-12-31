#!/usr/bin/env python3
"""Build a public game directory from configured catalogs and public websites.

Private input locations belong in environment variables or local Git config,
never in this source tree. Only explicitly selected public fields are rendered.
"""
import argparse
import concurrent.futures
import datetime as dt
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BASE = "https://jjasnek-ops.github.io/"
HUB = "https://www.patchmanual.com/"
PUBLIC_FILES = ("index.html", "catalog.json", "README.md", "sitemap.xml", "robots.txt")
CATEGORIES = ("Featured Hub: PatchManual", "Roblox Guides", "PC / Indie Guides", "Interactive Tools")
TOOLS = (
    ("Blox Fruits Mastery Calculator", "blox-fruits-mastery-calculator"),
    ("Fisch Catch Profit Calculator", "fisch-catch-profit-calculator"),
    ("Grow a Garden Crop Calculator", "grow-a-garden-crop-calculator"),
)


def public_text(value):
    value = " ".join(str(value).split())
    forbidden = (r"/(?:root|home|etc|var|srv)/", r"\b\d{1,3}(?:\.\d{1,3}){3}\b",
                 r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", r"\b(?:gh[pousr]_|github_" + r"pat_)",
                 r"-----BEGIN", r"\b(?:token|secret|password)\s*[:=]", "p" + "ub-")
    if any(re.search(pattern, value, re.I) for pattern in forbidden):
        raise ValueError("Input contains a non-public field")
    return value


def domain_name(value):
    name = str(value).lower().removeprefix("www.")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}", name):
        raise ValueError("Invalid public domain")
    return name


def public_url(value, domain):
    parts = urllib.parse.urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.port not in (None, 443) or parts.query or parts.fragment
            or domain_name(parts.hostname) != domain_name(domain)):
        raise ValueError("URL must stay on its public HTTPS domain")
    public_text(value)
    return value


def iso_date(value):
    return dt.date.fromisoformat(str(value)[:10]).isoformat()


def latest_queue(reports):
    candidates = []
    for path in Path(reports).glob("*/retention-queue.json"):
        try:
            date = dt.date.fromisoformat(path.parent.name)
        except ValueError:
            continue
        candidates.append((date, path))
    if not candidates:
        raise ValueError("No dated retention catalog found")
    return max(candidates, key=lambda pair: pair[0])[1]


def select_sites(queue, registry):
    """Use all online registry sites, respecting explicit queue exclusions."""
    excluded = {domain_name(row["domain"]) for row in queue["sites"]
                if "status" in row and row["status"] != "online"}
    selected = {domain_name(site["domain"]): site for site in registry
                if site.get("status") == "online"
                and site.get("monetization_track") != "short_term_socialbar"
                and domain_name(site["domain"]) not in excluded | {"patchmanual.com"}}
    return [selected[key] for key in sorted(selected)]


class PageMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.description = ""
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("name", "").lower() == "description":
            self.description = attrs.get("content", "")
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "OpenGameDirectory/1.0"})
    with urllib.request.urlopen(request, timeout=20) as response:
        if response.status != 200:
            raise ValueError("Public source did not return HTTP 200")
        public_url(response.url, urllib.parse.urlsplit(url).hostname)
        return response.read(4_000_000).decode("utf-8"), response.url


def inspect_site(domain):
    body, url = fetch("https://" + domain + "/")
    parser = PageMetadata()
    parser.feed(body)
    locations = []
    visited, active = set(), set()

    def read_sitemap(sitemap_url, document=None):
        public_url(sitemap_url, domain)
        if sitemap_url in active:
            raise ValueError("Cyclic public sitemap index")
        if sitemap_url in visited:
            return
        active.add(sitemap_url)
        if document is None:
            document, _ = fetch(sitemap_url)
        root = ET.fromstring(document)
        kind = root.tag.rsplit("}", 1)[-1]
        if kind not in ("urlset", "sitemapindex"):
            raise ValueError("Expected a public page sitemap or sitemap index")
        row_tag = "url" if kind == "urlset" else "sitemap"
        for row in root:
            if row.tag.rsplit("}", 1)[-1] != row_tag:
                continue
            for node in row:
                if node.tag.rsplit("}", 1)[-1] != "loc" or not node.text:
                    continue
                location = public_url(node.text.strip(), domain)
                if kind == "sitemapindex":
                    read_sitemap(location)
                else:
                    locations.append(location)
        active.remove(sitemap_url)
        visited.add(sitemap_url)

    sitemap_url = urllib.parse.urljoin(url, "/sitemap.xml")
    try:
        sitemap, _ = fetch(sitemap_url)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        sitemap_url = urllib.parse.urljoin(url, "/sitemap-index.xml")
        sitemap, _ = fetch(sitemap_url)
    read_sitemap(sitemap_url, sitemap)
    platforms = {}
    if domain_name(domain) == "patchmanual.com":
        game_urls = [location for location in locations
                     if re.fullmatch(r"/games/[a-z0-9-]+/", urllib.parse.urlsplit(location).path)]

        def classify(game_url):
            overview = game_url + "overview/"
            game_body, _ = fetch(overview if overview in locations else game_url)
            game_parser = PageMetadata()
            game_parser.feed(game_body)
            roblox = any((urllib.parse.urlsplit(link).hostname or "").removeprefix("www.") == "roblox.com"
                         for link in game_parser.links)
            return game_url, "Roblox Guides" if roblox else "PC / Indie Guides"

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            platforms = dict(executor.map(classify, game_urls))
    return {"url": url, "description": public_text(parser.description)[:300],
            "roblox": bool(re.search(r"\broblox\b", body, re.I)),
            "locations": sorted(set(locations)), "platforms": platforms}


def resource(label, url):
    return {"label": label, "url": url}


def build_catalog(games, queue, registry, inspect=inspect_site):
    sites = select_sites(queue, registry)
    domains = ["www.patchmanual.com"] + [domain_name(site["domain"]) for site in sites]
    # Any HTTP failure aborts the build before existing files are touched.
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        metadata = dict(zip(domains, executor.map(inspect, domains)))
    entries = []
    online_game_count = published_game_count = 0
    for game in games:
        if game.get("sample") or game.get("status", "online") != "online":
            continue
        online_game_count += 1
        slug = game["slug"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
            raise ValueError("Invalid game slug")
        url = HUB + "games/" + slug + "/"
        source = metadata["www.patchmanual.com"]
        if url not in source["locations"]:
            continue
        published_game_count += 1
        links = [resource("Game guides", url)]
        for suffix, label in (("codes/", "Code checks"), ("overview/", "Start here")):
            if url + suffix in source["locations"]:
                links.append(resource(label, url + suffix))
        platform = source["platforms"][url]
        entries.append({"name": public_text(game["name"]), "description": public_text(game["descriptions"]["en"]),
                        "updated": iso_date(game["updatedAt"]), "category": platform,
                        "publisher": "PatchManual", "url": url, "links": links})
    if online_game_count > 0 and published_game_count == 0:
        raise ValueError("Game section is not in the published sitemap")
    tools_url = HUB + "tools/"
    tool_links = [resource("Browse all tools", tools_url)] + [
        resource(label, tools_url + slug + "/") for label, slug in TOOLS
    ]
    source = metadata["www.patchmanual.com"]
    if any(link["url"] not in source["locations"] for link in tool_links):
        raise ValueError("Interactive tools are not in the published sitemap")
    entries.append({"name": "PatchManual Interactive Game Tools",
                    "description": "Plan Blox Fruits mastery, compare Fisch catch profits and estimate Grow a Garden crop values with interactive calculators and editable assumptions.",
                    "updated": iso_date(queue["requested_date"]), "category": "Interactive Tools",
                    "publisher": "PatchManual", "url": tools_url, "links": tool_links})
    for site in sites:
        domain = domain_name(site["domain"])
        source = metadata[domain]
        name = public_text(site["topic_name"])
        keywords = site.get("keywords", [])
        fallback = f"Independent {name} guides" + (": " + ", ".join(map(public_text, keywords[:3])) if keywords else ".")
        links = [resource("Visit guide hub", source["url"])]
        choices = (("/guide/", "Getting started"), ("/codes/", "Code checks"),
                   ("/platform/", "Platforms & access"), ("/mechanics/", "Game mechanics"),
                   ("/release/", "Release information"), ("/updates/", "Updates"))
        for path, label in choices:
            url = urllib.parse.urljoin(source["url"], path)
            if url in source["locations"] and len(links) < 4:
                links.append(resource(label, url))
        entries.append({"name": name, "description": source["description"] or fallback,
                        "updated": iso_date(site.get("lastUpdated") or site["launchDate"]),
                        "category": "Roblox Guides" if source["roblox"] else "PC / Indie Guides",
                        "publisher": "Independent guide", "url": source["url"], "links": links})
    entries.sort(key=lambda item: (item["publisher"] != "PatchManual", item["name"].casefold()))
    updated = max([iso_date(queue["requested_date"])] + [entry["updated"] for entry in entries])
    return {"schema_version": 1, "title": "Open Game Guides & Patch Directory", "url": BASE,
            "updated": updated, "featured_hub": {"name": "PatchManual", "url": HUB,
            "description": "Practical Roblox, Steam and indie game guides, code checks and update explainers."},
            "entries": entries}


def anchor(label, url):
    return f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">{html.escape(label)}</a>'


def render_html(catalog):
    cards = []
    for entry in catalog["entries"]:
        category = entry["category"]
        search = " ".join([entry["name"], entry["description"], entry["publisher"], category])
        featured = "true" if entry["publisher"] == "PatchManual" else "false"
        cards.append(f'''<article class="card" data-category="{html.escape(category)}" data-featured="{featured}" data-search="{html.escape(search, quote=True)}">
<div class="card-top"><span class="tag">{html.escape(category.replace(' Guides', ''))}</span><span class="publisher">{html.escape(entry['publisher'])}</span></div>
<h3>{anchor(entry['name'], entry['url'])}</h3><p>{html.escape(entry['description'])}</p>
<div class="resources">{' '.join(anchor(link['label'], link['url']) for link in entry['links'])}</div>
<p class="date">Listing updated <time datetime="{entry['updated']}">{entry['updated']}</time></p></article>''')
    return '''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Open Game Guides &amp; Patch Directory</title>
<meta name="description" content="Find practical game guides, code checks, beginner routes and patch resources for Roblox, PC and indie games. An open, searchable directory.">
<meta name="color-scheme" content="light dark"><link rel="canonical" href="https://jjasnek-ops.github.io/">
<link rel="alternate" type="application/json" href="catalog.json" title="Open game catalog">
<style>
:root{color-scheme:light dark;--bg:#f4f7f5;--surface:#fff;--text:#172a26;--muted:#50655d;--line:#d5dfd9;--accent:#07664e;--tint:#e4f3eb;--shadow:0 14px 38px #19372a08}
@media(prefers-color-scheme:dark){:root{--bg:#101a18;--surface:#172420;--text:#ecf4ef;--muted:#a9bdb2;--line:#34493f;--accent:#90e3b4;--tint:#213c30;--shadow:0 14px 38px #0002}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:1rem/1.6 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}a{color:var(--accent);text-underline-offset:.22em}a:hover{text-decoration-thickness:2px}button,input{font:inherit}button,a,input{-webkit-tap-highlight-color:transparent}:focus-visible{outline:3px solid var(--accent);outline-offset:4px}.shell{max-width:1220px;margin:auto;padding:0 2rem}.skip{position:absolute;top:-6rem;background:var(--surface);padding:1rem;z-index:5}.skip:focus{top:1rem}header{border-bottom:1px solid var(--line)}.nav{min-height:88px;display:flex;align-items:center;justify-content:space-between;gap:1.5rem;flex-wrap:wrap;padding-block:1rem}.brand{font-weight:750;letter-spacing:-.04em;font-size:1.2rem;text-decoration:none;color:var(--text);display:flex;gap:.65rem;align-items:center}.mark{font-family:monospace;color:var(--accent);padding:.15rem .5rem;background:var(--tint);border-radius:6px}.nav nav{display:flex;gap:1.5rem;font-size:.9rem}.hero{display:grid;grid-template-columns:1.5fr 1fr;gap:4rem;align-items:center;padding:5rem 0 4rem}.eyebrow{font-size:.875rem;letter-spacing:.11em;text-transform:uppercase;color:var(--accent);font-weight:650;margin:0 0 1rem}h1{font-size:clamp(2.4rem,4.5vw,4.2rem);letter-spacing:-.055em;line-height:1.1;max-width:16ch;margin:0 0 1.5rem}h1 span{color:var(--accent)}.intro{font-size:1.125rem;max-width:49ch;color:var(--muted)}.featured{border:1px solid var(--line);border-radius:18px;background:var(--surface);padding:2rem;box-shadow:var(--shadow);position:relative;overflow:hidden}.featured:before{content:"";position:absolute;inset:0 0 auto;height:5px;background:var(--accent)}.featured h2{font-size:2rem;margin:.8rem 0;letter-spacing:-.04em}.featured p{color:var(--muted)}.featured .primary{display:inline-block;background:var(--accent);color:var(--bg);border-radius:8px;padding:.65rem 1rem;text-decoration:none;font-weight:650}.featured .stamp{display:block;font-size:.875rem;margin-top:1.25rem}.directory-head{display:flex;justify-content:space-between;gap:2rem;align-items:end;margin-bottom:1.5rem}h2{font-size:1.7rem;letter-spacing:-.03em;margin:0}.directory-head p{margin:.25rem 0 0;color:var(--muted)}.search-wrap{max-width:24rem;width:100%}label{font-size:.875rem;font-weight:650;display:block;margin-bottom:.4rem}input{color:var(--text);background:var(--surface);border:1px solid var(--line);border-radius:9px;width:100%;padding:.8rem 1rem}input::placeholder{color:var(--muted)}.filters{display:flex;gap:.6rem;flex-wrap:wrap;margin:1rem 0 1.4rem}.filters button{padding:.5rem .95rem;border-radius:7px;background:var(--surface);border:1px solid var(--line);color:var(--muted);cursor:pointer;font-size:.9rem}.filters button[aria-pressed=true]{background:var(--tint);border-color:var(--accent);color:var(--accent)}.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1rem}.card{padding:1.5rem;background:var(--surface);border:1px solid var(--line);border-radius:12px;display:flex;flex-direction:column;box-shadow:var(--shadow)}.card:hover{border-color:var(--accent)}.card-top{display:flex;justify-content:space-between;gap:.6rem;align-items:center;flex-wrap:wrap}.tag{font-size:.8rem;font-weight:650;background:var(--tint);color:var(--accent);padding:.2rem .5rem;border-radius:4px}.publisher{font-size:.8rem;color:var(--muted)}h3{font-size:1.3rem;line-height:1.25;margin:1.1rem 0 .7rem;letter-spacing:-.025em}h3 a{color:var(--text);text-decoration:none}.card>p{margin:0 0 1.4rem;color:var(--muted);font-size:.95rem}.resources{display:flex;gap:.55rem 1rem;flex-wrap:wrap;margin-top:auto;font-size:.875rem}.card .date{border-top:1px solid var(--line);padding-top:1rem;margin:1.3rem 0 0;font-size:.8rem}#result-count{font-size:.875rem;color:var(--muted);margin-bottom:1rem}[hidden]{display:none!important}.empty{padding:3rem;border:1px dashed var(--line);border-radius:12px}.notes{margin:3rem 0;padding:1.6rem 0;border-top:1px solid var(--line);display:grid;grid-template-columns:1fr 1fr;gap:3rem}.notes h2{font-size:1.1rem}.notes p{color:var(--muted);font-size:.9rem}footer{border-top:1px solid var(--line);padding:1.5rem 0 2.5rem;color:var(--muted);font-size:.875rem}.footer-row{display:flex;justify-content:space-between;gap:1rem;flex-wrap:wrap}footer nav{display:flex;gap:1.5rem;flex-wrap:wrap}
@media(max-width:1000px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}.hero{gap:2rem}}@media(max-width:680px){.shell{padding-inline:1.2rem}.hero{grid-template-columns:1fr;padding:3rem 0;gap:2rem}.featured{padding:1.5rem}.directory-head{align-items:start;flex-direction:column;gap:1rem}.search-wrap{max-width:none}.grid,.notes{grid-template-columns:1fr}.notes{gap:1rem}.nav{gap:.8rem;min-height:80px}.nav nav{gap:1rem}.filters button{padding:.5rem .7rem}}
</style></head><body><a class="skip" href="#directory">Skip to the guide directory</a>
<header><div class="shell nav"><a class="brand" href="./"><span class="mark" aria-hidden="true">[g]</span>Open Game Directory</a><nav aria-label="Main"><a href="#directory">Find a guide</a><a href="catalog.json">Open catalog</a><a href="https://github.com/jjasnek-ops/jjasnek-ops.github.io">Source</a></nav></div></header>
<main class="shell"><section class="hero" aria-labelledby="hero-title"><div><p class="eyebrow">Less searching. More playing.</p><h1 id="hero-title">Open Game Guides <span>&amp; Patch Directory</span></h1><p class="intro">Find your next route, build or code check. A searchable collection of practical game resources, with direct links to the guides you need.</p></div>
<aside class="featured" aria-labelledby="featured-title"><p class="eyebrow">Featured hub</p><h2 id="featured-title">PatchManual</h2><p>Roblox adventures, co-op survival and indie games. Browse focused game guides, redemption help, update explainers and interactive calculators.</p><a class="primary" href="https://www.patchmanual.com/" target="_blank" rel="noopener">Explore PatchManual</a><span class="stamp">''' + str(sum(e['publisher'] == 'PatchManual' and e['category'] != 'Interactive Tools' for e in catalog['entries'])) + ''' game collections · Interactive tools below</span></aside></section>
<section id="directory" aria-labelledby="directory-title"><div class="directory-head"><div><h2 id="directory-title">Find your next good run</h2><p>Pick a game. Go straight to something useful.</p></div><div class="search-wrap"><label for="search">Search the directory</label><input id="search" type="search" placeholder="Try Fisch, crafting, codes…" autocomplete="off"></div></div>
<div class="filters" role="group" aria-label="Filter guides"><button type="button" data-filter="All" aria-pressed="true">All guides</button>''' + ''.join(f'<button type="button" data-filter="{html.escape(c)}" aria-pressed="false">{html.escape(c)}</button>' for c in CATEGORIES) + '''</div>
<p id="result-count" role="status" aria-live="polite">''' + str(len(cards)) + ''' guide collections and tools</p><div class="grid">''' + '\n'.join(cards) + '''</div><p class="empty" id="empty" hidden>No matching guides or tools. Try another search or clear your filters.</p>
<noscript><p>All guide collections and tools are listed above. Enable JavaScript for instant search and filters.</p></noscript></section>
<section class="notes" aria-label="About this directory"><div><h2>Useful links, openly available</h2><p>Browse without an account. The <a href="catalog.json">JSON catalog</a> is available for players and developers to reuse. This directory and its first-party guide sites share a maintainer. These are independent fan resources, unaffiliated with the game developers.</p></div><div><h2>Check the guide, then the game</h2><p>Listing dates reflect source metadata, not live gameplay verification. Codes can expire and release plans can change. Follow each guide’s source notes and use the official game or developer channels for final confirmation.</p></div></section></main>
<footer><div class="shell footer-row"><span>Open Game Directory · Catalog updated ''' + catalog['updated'] + '''</span><nav aria-label="Resources"><a href="README.md">About &amp; reuse</a><a href="sitemap.xml">Sitemap</a><a href="https://github.com/jjasnek-ops/jjasnek-ops.github.io">Contribute</a></nav></div></footer>
<script>
const search = document.querySelector('#search');
const cards = [...document.querySelectorAll('.card')];
const buttons = [...document.querySelectorAll('[data-filter]')];
let selected = 'All';
function applyFilters() {
  const words = search.value.toLocaleLowerCase().trim().split(/\\s+/).filter(Boolean);
  let count = 0;
  for (const card of cards) {
    const matchesCategory = selected === 'All' || (selected === 'Featured Hub: PatchManual' ? card.dataset.featured === 'true' : card.dataset.category === selected);
    const matchesSearch = words.every(word => card.dataset.search.toLocaleLowerCase().includes(word));
    card.hidden = !(matchesCategory && matchesSearch);
    if (!card.hidden) count++;
  }
  document.querySelector('#result-count').textContent = `${count} of ${cards.length} guide collections and tools`;
  document.querySelector('#empty').hidden = count !== 0;
}
search.addEventListener('input', applyFilters);
for (const button of buttons) button.addEventListener('click', () => {
  selected = button.dataset.filter;
  for (const item of buttons) item.setAttribute('aria-pressed', String(item === button));
  applyFilters();
});
</script></body></html>
'''


def markdown_text(value):
    return html.escape(value).replace("|", "&#124;").replace("[", "&#91;").replace("]", "&#93;")


def render_readme(catalog):
    lines = ["# Open Game Guides & Patch Directory", "",
             f"[Browse the directory]({BASE}) · [Public JSON catalog]({BASE}catalog.json)", "",
             f"Featured hub: [PatchManual]({HUB}). Practical guides, code checks and update resources.", "",
             "Independent fan resources. This directory and its first-party guide sites share a maintainer; they are not affiliated with the game developers.", "",
             "Listing dates reflect source metadata, not a promise of live gameplay verification. Codes and release information can change.", "",
             "| Game or tool | Collection | Updated | Resource links |", "| --- | --- | --- | --- |"]
    for entry in catalog["entries"]:
        links = " · ".join(f"[{markdown_text(link['label'])}]({link['url']})" for link in entry['links'])
        lines.append(f"| [{markdown_text(entry['name'])}]({entry['url']}) | {entry['category']} · {entry['publisher']} | {entry['updated']} | {links} |")
    lines.extend(["", "## Sync and reuse", "",
                  "Python 3.10+, Git, and flock are required. Configure private source locations only in local Git configuration (never commit input files or machine configuration):", "", "```sh",
                  "git config --local catalog.games SOURCE_GAMES_JSON",
                  "git config --local catalog.reports SOURCE_REPORTS_DIRECTORY",
                  "git config --local catalog.sites SOURCE_SITE_REGISTRY_JSON",
                  "bash scripts/run_sync.sh", "```", "",
                  "The generator also accepts `--games`, `--reports`, `--sites`, and `--output`, or the environment variables `GAME_CATALOG_SOURCE`, `RETENTION_REPORTS_DIR`, and `SITE_REGISTRY_SOURCE`.", "",
                  "All online registry sites are included regardless of tier, except explicit non-online queue overrides. PatchManual is featured separately as the hub, game sections and tools. Public descriptions and guide routes are read from each site's homepage and sitemap, including sitemap indexes. An unavailable source aborts generation without overwriting the existing directory. No traffic metrics or source records are published.", "",
                  "The runner locks concurrent runs, validates the generator, and commits only changed public output files. It retries an unpushed main commit on a later run. Schedule it with your preferred local scheduler; this repository creates no scheduled jobs.", "",
                  "Run `python3 -m unittest discover -s tests -v` for the unit tests. The catalog is generated deterministically; unchanged inputs produce unchanged output.", "",
                  "## License", "", "MIT License", "", "Copyright (c) 2026 jjasnek-ops", "",
                  'Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:', "",
                  "The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.", "",
                  'THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.', ""])
    return "\n".join(lines)


def render_files(catalog):
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           f'  <url><loc>{BASE}</loc><lastmod>{catalog["updated"]}</lastmod></url>\n</urlset>\n')
    return {"index.html": render_html(catalog), "catalog.json": json.dumps(catalog, indent=2, ensure_ascii=False) + "\n",
            "README.md": render_readme(catalog), "sitemap.xml": xml,
            "robots.txt": f"User-agent: *\nAllow: /\nSitemap: {BASE}sitemap.xml\n"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag, env in (("games", "GAME_CATALOG_SOURCE"), ("reports", "RETENTION_REPORTS_DIR"), ("sites", "SITE_REGISTRY_SOURCE")):
        parser.add_argument("--" + flag, default=os.environ.get(env))
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    if not all((args.games, args.reports, args.sites)):
        parser.error("Configure the three source inputs with flags or environment variables")
    games = json.loads(Path(args.games).read_text())
    queue = json.loads(latest_queue(args.reports).read_text())
    sites = json.loads(Path(args.sites).read_text())
    catalog = build_catalog(games, queue, sites)
    files = render_files(catalog)
    for content in files.values():
        public_text(content)
    args.output.mkdir(parents=True, exist_ok=True)
    changed = []
    for name, content in files.items():
        target = args.output / name
        if not target.exists() or target.read_text() != content:
            temporary = target.with_suffix(target.suffix + ".new")
            temporary.write_text(content)
            temporary.replace(target)
            changed.append(name)
    print(json.dumps({"status": "generated", "entries": len(catalog["entries"]), "changed": changed}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, ET.ParseError) as error:
        print(f"Catalog generation failed: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
