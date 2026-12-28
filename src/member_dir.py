"""
Member directory page generation for IWCB website.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urljoin, urlparse

import pystache

from src import config
from src import ssrf
from src.feeds import FeedInfo
from src.utils import (
    SessionManager,
    add_ref_param,
    make_renderer,
    read_template,
    render_and_save_html,
    serialize_jsonld,
    write_file,
)

logging.basicConfig(level=logging.INFO, format=config.LOG_FORMAT)
logger = logging.getLogger("member_dir")

session_manager = SessionManager()


MATAROA_FAVICON = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAACXBIWXMAAAsTAAALEwEAmpwYAAAAAXNSR0IArs4c6QAAAARnQU1BAACxjwv8YQUAAAEwSURBVHgB7ZVBTsMwEEX/2GolQEjkBrkBPQI5ATlKd12SLrtr78EinACOkBuQG7QSEiClzuBpWYFUTxxY1W8ZfWe+7fEfIJFInDuEgbwtyjsQlUTm3q/Oj1+58b9qOueW2apuMQC1ge28vJlcmQcwzU8KmdfdR7/M1vUOf2XgUPzSPHv5DCq46d77QmPCQMFh5+riAs0mF7JGoQwJtosyn1j7igjYUXG9enw5pQmegDW2QizkypAkaMAYvkUkZPxLGWvAd/2Au/9FHhKomvA/0RhoEQtLQI00wOifEAvReANwtkYkEs0hTdCAvGMGNhgI99ho5oKqCfdTVx0Hjrp8s/+UNWFUBrKq3nXTvtCchOxcOweEweNYolnS0ZAE1HdGMFpm36xs61D0JhKJxE++AMI7Z3YRUW4wAAAAAElFTkSuQmCC"
BEARBLOG_FAVICON = "data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%20100%20100'%3E%3Ctext%20y='.9em'%20font-size='90'%3E%F0%9F%90%BC%3C/text%3E%3C/svg%3E"

_MATAROA_FAVICON_URL = "https://mataroa.blog/static/favicon.png"
_BEARBLOG_FAVICON_URL = "https://bearblog.dev/static/favicon.png"


@dataclass
class IndieWebFeatures:
    personal_domain: bool = False
    h_card: bool = False
    webmention: bool = False
    indieauth: bool = False
    rel_me: bool = False
    opengraph: bool = False
    fediverse: str = ""


def _has_personal_domain(url: str) -> bool:
    """Check whether a URL is hosted on a personal domain.

    Args:
        url: Site URL to check.

    Returns:
        True if the URL is not on a known shared blogging platform.
    """
    return not any(
        domain in url
        for domain in [
            "bearblog.dev",
            "github.io",
            "mataroa.blog",
            "medium.com",
            "netlify.app",
            "pages.dev",
            "pikapod.net",
            "substack.com",
            "wordpress.com",
        ]
    )


def _has_h_card(soup: object) -> bool:
    """Check for an h-card element.

    Args:
        soup: Parsed page HTML.

    Returns:
        True if the page contains an element with class "h-card".
    """
    from bs4 import BeautifulSoup

    assert isinstance(soup, BeautifulSoup)
    result = soup.find(class_="h-card")
    return result is not None


def _has_webmention(soup: object, headers: dict[str, str]) -> bool:
    """Check for a webmention endpoint.

    Args:
        soup: Parsed page HTML.
        headers: Response headers of the page fetch.

    Returns:
        True if a <link rel="webmention"> tag or Link header is present.
    """
    from bs4 import BeautifulSoup

    assert isinstance(soup, BeautifulSoup)
    result = soup.find("link", rel="webmention")
    if result is not None:
        return True
    link_header = headers.get("Link", "")
    return 'rel="webmention"' in link_header


def _has_indieauth(soup: object, headers: dict[str, str]) -> bool:
    """Check for an IndieAuth authorization endpoint.

    Args:
        soup: Parsed page HTML.
        headers: Response headers of the page fetch.

    Returns:
        True if a <link rel="authorization_endpoint"> tag or Link header
        is present.
    """
    from bs4 import BeautifulSoup

    assert isinstance(soup, BeautifulSoup)
    result = soup.find("link", rel="authorization_endpoint")
    if result is not None:
        return True
    link_header = headers.get("Link", "")
    return 'rel="authorization_endpoint"' in link_header


def _has_rel_me(soup: object) -> bool:
    """Check for a rel-me link.

    Args:
        soup: Parsed page HTML.

    Returns:
        True if a <link rel="me"> tag is present.
    """
    from bs4 import BeautifulSoup

    assert isinstance(soup, BeautifulSoup)
    result = soup.find("link", rel="me")
    return result is not None


OG_PROP_RE = re.compile("og:\\w+")


def _has_opengraph(soup: object) -> bool:
    """Check for Open Graph metadata.

    Args:
        soup: Parsed page HTML.

    Returns:
        True if any og:* meta property is present.
    """
    from bs4 import BeautifulSoup

    assert isinstance(soup, BeautifulSoup)
    result = soup.find("meta", property=OG_PROP_RE)
    return result is not None


def _has_fediverse(soup: object) -> str | None:
    """Read the fediverse:creator meta tag.

    Args:
        soup: Parsed page HTML.

    Returns:
        The creator handle, or None if the tag is missing or empty.
    """
    from bs4 import BeautifulSoup

    assert isinstance(soup, BeautifulSoup)
    result = soup.find("meta", attrs={"name": "fediverse:creator"})
    if result:
        content = result.get("content")
        if content:
            return str(content)
    return None


def check_indieweb_features(
    soup: object, url: str, headers: dict[str, str]
) -> IndieWebFeatures:
    """Detect IndieWeb features for a fetched site.

    Args:
        soup: Parsed page HTML.
        url: Final URL of the fetched page.
        headers: Response headers of the page fetch.

    Returns:
        IndieWebFeatures with each detected feature set.
    """
    return IndieWebFeatures(
        personal_domain=_has_personal_domain(url),
        h_card=_has_h_card(soup),
        webmention=_has_webmention(soup, headers),
        indieauth=_has_indieauth(soup, headers),
        rel_me=_has_rel_me(soup),
        opengraph=_has_opengraph(soup),
        fediverse=_has_fediverse(soup) or "",
    )


def fetch_site_html(url: str) -> tuple[str, str, dict[str, str]] | None:
    """Fetch a website's HTML.

    Args:
        url: URL of the page to fetch.

    Returns:
        Tuple of (final URL after redirects, HTML, response headers), or
        None if the fetch failed.
    """
    try:
        response = ssrf.safe_get(
            session_manager.get(), url, timeout=config.REQUEST_TIMEOUT
        )
        response.raise_for_status()
        return response.url, response.text, dict(response.headers)
    except Exception as e:
        logger.debug(f"Failed to fetch HTML for {url}: {e}")
        return None


def get_ddg_favicon_url(site_url: str) -> str | None:
    """Get the DuckDuckGo favicon proxy URL for a website.

    Args:
        site_url: URL of the site whose favicon is wanted.

    Returns:
        Proxy URL of the site's icon, or None if DuckDuckGo has none.
    """
    domain = urlparse(site_url).netloc
    url = f"https://icons.duckduckgo.com/ip3/{domain}.ico"

    try:
        response = ssrf.safe_head(session_manager.get(), url, timeout=5)
        if response.status_code == 200:
            return url
    except Exception as e:
        logger.debug(f"Failed to check DDG favicon for {site_url}: {e}")

    return None


def get_hotlink_url(url: str) -> str | None:
    """Check if a URL allows hotlinking by making a HEAD request.
    If it does, return the final URL after redirects.

    Args:
        url: Image URL to probe.

    Returns:
        The final URL if it responds 200 to a HEAD request, else None.
    """
    if url.startswith("data:"):
        return url
    try:
        response = ssrf.safe_head(session_manager.get(), url, timeout=5)
        if response.status_code == 200 and response.encoding is None:
            return response.url
        return None
    except Exception:
        return None


def get_data_url_icons(html: str) -> list:
    """Get favicons which are formatted as data URLs from already-fetched HTML.

    Args:
        html: HTML string from the URL of the member's website

    Returns;
        List of icons that are formatted as data URLs, each element as an
        instance of the favicon.Icon class
    """
    try:
        import bs4
        import favicon
        soup = bs4.BeautifulSoup(html, "html.parser")
        data_url_icon_tags = soup.find_all(
            "link",
            rel = lambda r: "icon" in r,
            href = lambda h: h.startswith("data:image/")
        )
        icons = []
        for tag in data_url_icon_tags:
            metadata = tag["href"].split(",")[0]
            ext = metadata[11:].split(";")[0].split("+")[0]
            width, height = tag.get("sizes", "0x0").split()[-1].split("x")
            icons.append(favicon.Icon(tag["href"], int(width), int(height), ext))
        return icons
    except Exception as e:
        logging.debug("Data URL extraction failed")
        return []


def get_favicon_from_html(url: str, html: str) -> str | None:
    """Get favicon URL from source URL and already-fetched HTML, checking
    hotlink is allowed.

    Icon candidates are ranked by how close their size is to 32px; the best
    candidate that allows hotlinking wins.

    Args:
        url: URL the HTML was fetched from (used to resolve icon URLs).
        html: HTML string from the URL of the member's website

    Returns:
        URL of the first hotlinkable icon, or None if there is none.
    """
    try:
        import favicon

        icons = list(favicon.get(url))  # pyright: ignore[reportAttributeAccessIssue]
        icons.extend(get_data_url_icons(html))

        if not icons:
            return None

        def icon_score(icon: favicon.Icon) -> int:
            """Rank an icon: prefer sizes near 32px, then larger, then smaller."""
            size = icon.width or icon.height or 0
            if 16 <= size <= 64:
                return 1000 - abs(size - 32)
            elif size > 64:
                return 500 - size
            else:
                return size

        icons.sort(key=icon_score, reverse=True)

        for icon in icons:
            url = get_hotlink_url(icon.url)
            if url is not None:
                return url

        return None
    except Exception as e:
        logger.debug(f"Failed to get favicon from HTML for {url}: {e}")
        return None


def get_favicon_default(url: str) -> str | None:
    """Check for /favicon.ico at the site root.

    Args:
        url: URL of the site whose root favicon should be probed.

    Returns:
        URL of the root favicon if it exists and allows hotlinking,
        otherwise None.
    """
    try:
        icon_url = urljoin(url, "/favicon.ico")
        return get_hotlink_url(icon_url)
    except Exception as e:
        logger.debug(f"Failed to get default favicon for {url}: {e}")
    return None


def get_name_key(feed: FeedInfo) -> str:
    """Return the case-insensitive key used to deduplicate members by name.

    Args:
        feed: Feed to derive the member name from.

    Returns:
        The feed title in lower case.
    """
    return feed.title.lower()


def _members_jsonld(
    members: list[tuple[FeedInfo, str, IndieWebFeatures]],
) -> str:
    """Build the members page's schema.org JSON-LD graph.

    Args:
        members: Members in display order, as (feed, favicon URL, features).

    Returns:
        Serialized JSON-LD graph, safe to embed in a ``<script>`` tag.
    """
    site_url = config.SITE_URL
    members_url = f"{site_url}members/"
    item_list_elements: list[dict[str, object]] = []
    for position, (feed, icon_url, _features) in enumerate(members, start=1):
        person: dict[str, object] = {
            "@type": "Person",
            "name": feed.title,
            "url": feed.html_url,
        }
        # The page uses inline data-URI fallbacks for these platforms;
        # structured data gets the hosted equivalents instead.
        image = icon_url
        if "mataroa.blog" in feed.html_url:
            image = _MATAROA_FAVICON_URL
        elif "bearblog.dev" in feed.html_url:
            image = _BEARBLOG_FAVICON_URL
        if image and not image.startswith("data:"):
            person["image"] = image
        item_list_elements.append(
            {"@type": "ListItem", "position": position, "item": person}
        )

    collection_page: dict[str, object] = {
        "@type": "CollectionPage",
        "@id": f"{members_url}#members",
        "url": members_url,
        "name": "Members — IndieWebClub Bangalore",
        "description": (
            "Directory of members of the IndieWebClub Bangalore community."
        ),
        "isPartOf": {"@id": site_url},
        "about": {"@id": f"{site_url}#intro"},
        "inLanguage": "en",
        "mainEntity": {
            "@type": "ItemList",
            "numberOfItems": len(members),
            "itemListElement": item_list_elements,
        },
    }

    graph: dict[str, object] = {
        "@context": "https://schema.org",
        "@graph": [collection_page],
    }
    return serialize_jsonld(graph)


def generate_members_page(
    entry_feeds: list[FeedInfo], opml_feeds: list[FeedInfo], output_dir: Path
) -> dict[str, str]:
    """
    Generate the members directory page.

    Args:
        entry_feeds: List of FeedInfo objects that have entries.
        opml_feeds: Original ordered list of FeedInfo from the OPML file,
            used to determine the preferred URL for members with multiple feeds.
        output_dir: Path where HTML file should be written.

    Returns:
        Dict mapping home_url to fediverse:creator value.
    """
    logger.info(f"Generating members page with {len(entry_feeds)} feeds")

    # Build a priority map from the OPML order: for each member name,
    # the first feed listed in the OPML is the preferred one.
    opml_priority: dict[str, str] = {}
    for feed in opml_feeds:
        name_key = get_name_key(feed)
        if name_key not in opml_priority:
            opml_priority[name_key] = feed.html_url

    # Deduplicate feeds by member name, preferring the OPML-first URL.
    feeds_by_name: dict[str, FeedInfo] = {}
    for feed in entry_feeds:
        name_key = get_name_key(feed)
        if name_key not in feeds_by_name:
            feeds_by_name[name_key] = feed
        elif feed.html_url == opml_priority.get(name_key):
            feeds_by_name[name_key] = feed

    unique_feeds = list(feeds_by_name.values())

    favicon_cache_file = config.CACHE_DIR / "favicons.json"
    favicon_cache: dict[str, str] = {}
    if favicon_cache_file.exists():
        logger.debug("Using cache for favicons")
        with favicon_cache_file.open() as file:
            favicon_cache = json.load(file)

    indieweb_cache_file = config.CACHE_DIR / "indieweb.json"
    indieweb_cache: dict[str, IndieWebFeatures] = {}
    if indieweb_cache_file.exists():
        logger.debug("Using cache for indieweb features")
        with indieweb_cache_file.open() as file:
            indieweb_cache = json.load(file)

    def build_member(feed: FeedInfo) -> tuple[FeedInfo, str, IndieWebFeatures]:
        """Resolve the favicon and IndieWeb features for one member.

        Fetches the site HTML at most once, and reuses the favicon and
        IndieWeb caches when possible.

        Args:
            feed: Feed of the member to build.

        Returns:
            Tuple of (feed, favicon URL, detected IndieWeb features).
        """
        name_key = get_name_key(feed)
        has_favicon = name_key in favicon_cache
        has_indieweb = name_key in indieweb_cache

        site_result = None
        if not has_favicon or not has_indieweb:
            # Fetch the site HTML once for both favicon and IndieWeb checks.
            site_result = fetch_site_html(feed.html_url)

        # IndieWeb features
        if has_indieweb:
            cached = indieweb_cache[name_key]
            if isinstance(cached, dict):
                features = IndieWebFeatures(**cached)
            else:
                features = cached
        elif site_result:
            from bs4 import BeautifulSoup

            url, html, headers = site_result
            soup = BeautifulSoup(html, "html.parser")
            features = check_indieweb_features(soup, url, headers)
        else:
            features = IndieWebFeatures()

        # Favicon
        if has_favicon:
            icon_url = favicon_cache[name_key]
        elif "mataroa.blog" in feed.html_url:
            icon_url = MATAROA_FAVICON
        elif "bearblog.dev" in feed.html_url:
            icon_url = BEARBLOG_FAVICON
        else:
            icon_url = get_ddg_favicon_url(feed.html_url)
            if not icon_url and site_result:
                response_url, html, _ = site_result
                icon_url = get_favicon_from_html(response_url, html)
            if not icon_url and site_result:
                response_url, _, _ = site_result
                icon_url = get_favicon_default(response_url)
            if not icon_url:
                email_hash = hashlib.md5(feed.html_url.lower().encode()).hexdigest()
                icon_url = f"https://seccdn.libravatar.org/avatar/{email_hash}?s=80&d=identicon"
            logger.info(f"Fetched favicon for website: {feed.html_url}")

        return feed, icon_url, features

    with ThreadPoolExecutor(
        max_workers=config.MAX_WORKERS, thread_name_prefix="MemberFetcher"
    ) as executor:
        members = list(executor.map(build_member, unique_feeds))

    session_manager.close_all()
    logger.debug(f"Got favicons for {len(members)} websites")

    try:
        if random.random() <= 0.04:
            if favicon_cache_file.exists():
                favicon_cache_file.unlink()
                logger.debug("Deleted cached favicons")
            if indieweb_cache_file.exists():
                indieweb_cache_file.unlink()
                logger.debug("Deleted cached indieweb features")
        else:
            favicon_cache = {}
            indieweb_cache = {}
            for feed, icon_url, features in members:
                key = get_name_key(feed)
                favicon_cache[key] = icon_url
                indieweb_cache[key] = asdict(features)
            write_file(favicon_cache_file, json.dumps(favicon_cache))
            logger.debug("Cached favicons")
            write_file(indieweb_cache_file, json.dumps(indieweb_cache))
            logger.debug("Cached indieweb features")
    except Exception as e:
        logger.warn(f"Failed to cache data: {e}")

    members.sort(key=lambda m: get_name_key(m[0]))
    members_template = read_template("members.html")

    ctx = [
        {
            "feed": feed,
            "icon_url": icon_url,
            "html_url_utm": add_ref_param(feed.html_url),
            "has_personal_domain": features.personal_domain,
            "has_h_card": features.h_card,
            "has_webmention": features.webmention,
            "has_indieauth": features.indieauth,
            "has_rel_me": features.rel_me,
            "has_opengraph": features.opengraph,
            "has_fediverse": features.fediverse,
        }
        for (feed, icon_url, features) in members
    ]

    try:
        renderer = make_renderer()
        render_and_save_html(
            html_content=renderer.render(members_template, {"members": ctx}),
            page_url="members/",
            output_dir=output_dir / "members",
            jsonld=_members_jsonld(members),
        )
    except Exception as e:
        logger.error(f"Failed to generate members page: {e}")
        raise

    fediverse_creators: dict[str, str] = {}
    for feed, icon_url, features in members:
        if features.fediverse:
            fediverse_creators[feed.html_url] = features.fediverse

    return fediverse_creators
