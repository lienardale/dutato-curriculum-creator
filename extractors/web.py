"""
Web URL extractor — fetches a URL and extracts article content
using trafilatura for clean text extraction.

Content is extracted as markdown (``include_formatting=True``): headings
arrive as ``#``/``##``/``###`` lines, bullet lists as ``- `` items, tables as
pipe rows and code as fenced blocks, so section splitting keys off real
headings and lists survive into the chunks. Two trafilatura 2.0 quirks are
worked around: inline markup inside ``<li>`` items is flattened before
extraction (``_flatten_list_items``, otherwise bullets merge or lose their
marker), and a bold span or inline code that breaks its sentence across lines
is rejoined afterwards (``_repair_inline_formatting``).

``extract_html(html, url)`` is the network-free seam: everything after the
fetch (text, metadata, section split, image download) happens there, so it can
be exercised on a stored page. ``extract_web`` fetches and then delegates to it.

Supports optional multi-page crawling for documentation sites where
the entry page is a table of contents linking to subpages.
"""

import re
from collections import deque
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import urlopen, Request


# ---------------------------------------------------------------------------
# Path-prefix computation
# ---------------------------------------------------------------------------

def _compute_path_prefix(url: str) -> str:
    """Derive a path prefix from the entry URL for scoping link-following.

    Examples:
        /docs/current/tutorial.html  ->  /docs/current/tutorial
        /docs/current/               ->  /docs/current/
        /guide                       ->  /guide
    """
    parsed = urlparse(url)
    path = parsed.path

    if path.endswith("/"):
        return path

    # Strip extension to get the stem prefix
    stem = Path(path).stem          # "tutorial" from "tutorial.html"
    parent = str(Path(path).parent) # "/docs/current"
    if parent == "/":
        return f"/{stem}"
    return f"{parent}/{stem}"


# ---------------------------------------------------------------------------
# Link extraction & filtering
# ---------------------------------------------------------------------------

def _extract_links_from_html(
    html: str,
    source_url: str,
    path_prefix: str,
    include_paths: list[str] | None = None,
) -> list[str]:
    """Extract and filter links from raw HTML.

    Returns only same-origin links whose path starts with *path_prefix*
    OR with any of the additional *include_paths* (if provided),
    excluding the entry URL itself and fragment-only anchors.
    """
    from courlan import extract_links as courlan_extract

    all_links = courlan_extract(
        html,
        url=source_url,
        no_filter=True,
        with_nav=True,
    )

    parsed_source = urlparse(source_url)
    source_origin = f"{parsed_source.scheme}://{parsed_source.netloc}"
    # Normalize entry URL (strip fragment)
    entry_normalized = f"{source_origin}{parsed_source.path}"

    allowed_prefixes = [path_prefix, *(include_paths or [])]

    filtered: list[str] = []
    for link in all_links:
        parsed = urlparse(link)
        # Same origin only
        if f"{parsed.scheme}://{parsed.netloc}" != source_origin:
            continue
        # Must match entry path prefix or one of the include paths
        if not any(parsed.path.startswith(p) for p in allowed_prefixes):
            continue
        # Normalize (strip fragment)
        normalized = f"{source_origin}{parsed.path}"
        if normalized == entry_normalized:
            continue
        filtered.append(normalized)

    return sorted(set(filtered))


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

# Browser-like user agent for the urllib fallback: some hosts (github.com)
# reject trafilatura's default user agent and generic bot strings.
_FETCH_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def _fetch_page(url: str) -> str | None:
    """Fetch *url* with a decoding-safe fallback.

    trafilatura.fetch_url advertises zstd/brotli when those packages are
    importable but can return the still-compressed body undecoded (seen with
    zstd on c4model.com — response starts with the zstd magic 0x28B52FFD).
    When the result doesn't look like markup, or trafilatura's fetcher fails
    outright (UA-blocked hosts such as github.com), refetch via urllib with a
    browser user agent, restricted to gzip/identity encoding.
    """
    import re
    import trafilatura

    downloaded = trafilatura.fetch_url(url)
    if downloaded and re.search(
        r"(?i)<(!doctype|html|head|body|meta|title|div|article|main|section|p[ >])",
        downloaded[:4000],
    ):
        return downloaded

    import gzip
    import urllib.request

    req = urllib.request.Request(url, headers={
        "User-Agent": _FETCH_USER_AGENT,
        "Accept-Encoding": "gzip",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            charset = resp.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, errors="replace")
    except Exception:
        return downloaded or None


# ---------------------------------------------------------------------------
# Multi-page crawl
# ---------------------------------------------------------------------------

def _crawl_subpages(
    entry_url: str,
    entry_html: str,
    *,
    max_pages: int = 50,
    max_depth: int = 1,
    max_tokens: int = 200_000,
    include_paths: list[str] | None = None,
) -> tuple[list[dict], str]:
    """BFS crawl of subpages linked from the entry page.

    Returns (sections_list, limited_by) where *limited_by* is one of
    "none", "max_pages", "max_depth", "max_tokens", or "exhausted".
    """
    path_prefix = _compute_path_prefix(entry_url)
    seed_links = _extract_links_from_html(
        entry_html, entry_url, path_prefix, include_paths=include_paths,
    )

    if not seed_links:
        return [], "none"

    # BFS state
    queue: deque[tuple[str, int]] = deque()  # (url, depth)
    for link in seed_links:
        queue.append((link, 1))

    visited: set[str] = {urlparse(entry_url).path}
    sections: list[dict] = []
    pages_fetched = 0
    total_tokens = 0
    limited_by = "exhausted"

    while queue:
        url, depth = queue.popleft()

        # Normalize for dedup
        normalized = urlparse(url).path
        if normalized in visited:
            continue
        visited.add(normalized)

        # Check limits
        if pages_fetched >= max_pages:
            limited_by = "max_pages"
            break
        if depth > max_depth:
            continue  # skip this URL but keep draining queue at valid depths
        if total_tokens >= max_tokens:
            limited_by = "max_tokens"
            break

        # Fetch & extract
        downloaded = _fetch_page(url)
        if not downloaded:
            continue

        text = _extract_markdown(downloaded)
        if not text:
            continue

        pages_fetched += 1

        page_title, _ = _extract_metadata(downloaded, url)
        if not page_title:
            slug = urlparse(url).path.split("/")[-1]
            page_title = slug.replace("-", " ").replace(".html", "").title()

        # Split into sections and shift depth
        page_sections = _split_into_sections(text, page_title)
        for sec in page_sections:
            sec["depth"] = min(sec["depth"] + 1, 2)
            sec["metadata"]["source_url"] = url

        # Insert a chapter heading for this subpage
        sections.append({
            "title": page_title,
            "content": "",
            "depth": 0,
            "metadata": {"source_url": url},
        })
        sections.extend(page_sections)

        token_count = sum(len(s["content"].split()) for s in page_sections)
        total_tokens += token_count

        if total_tokens >= max_tokens:
            limited_by = "max_tokens"
            break

        # If depth allows, discover more links from this subpage
        if depth < max_depth:
            sub_links = _extract_links_from_html(
                downloaded, url, path_prefix, include_paths=include_paths,
            )
            for sub_link in sub_links:
                if urlparse(sub_link).path not in visited:
                    queue.append((sub_link, depth + 1))

    return sections, limited_by


# ---------------------------------------------------------------------------
# Image extraction from HTML
# ---------------------------------------------------------------------------

class _ImgTagParser(HTMLParser):
    """Extract <img> src and alt attributes from HTML."""

    def __init__(self):
        super().__init__()
        self.images: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            attr_dict = dict(attrs)
            src = attr_dict.get("src", "")
            if src:
                self.images.append({
                    "src": src,
                    "alt": attr_dict.get("alt", ""),
                })


def _download_image(
    url: str,
    images_dir: Path,
    img_id: str,
) -> dict | None:
    """Download an image URL and return a registry entry, or None on failure."""
    try:
        req = Request(url, headers={"User-Agent": "DuTaTo-Extractor/1.0"})
        with urlopen(req, timeout=10) as resp:
            content_type = resp.headers.get("Content-Type", "image/png")
            if "image" not in content_type:
                return None
            data = resp.read(10 * 1024 * 1024)  # 10MB max
            if len(data) < 5120:  # Skip icons/spacers
                return None

            ext = content_type.split("/")[-1].split(";")[0].replace("jpeg", "jpg")
            if ext not in ("png", "jpg", "gif", "webp", "svg+xml"):
                ext = "png"
            ext = ext.replace("svg+xml", "svg")
            filename = f"{img_id}.{ext}"
            filepath = images_dir / filename
            filepath.write_bytes(data)

            return {
                "id": img_id,
                "local_path": f"images/{filename}",
                "mime_type": content_type.split(";")[0],
                "size_bytes": len(data),
                "width": 0,
                "height": 0,
            }
    except Exception:
        return None


def _extract_web_images(
    html: str,
    source_url: str,
    images_dir: str,
) -> list[dict]:
    """Extract images from HTML, download them, and return registry entries."""
    out = Path(images_dir)
    out.mkdir(parents=True, exist_ok=True)

    parser = _ImgTagParser()
    parser.feed(html)

    source_origin = urlparse(source_url)
    registry: list[dict] = []
    seen_srcs: set[str] = set()

    for idx, img in enumerate(parser.images):
        src = img["src"]
        # Skip data URIs
        if src.startswith("data:"):
            continue
        # Resolve relative URLs
        abs_url = urljoin(source_url, src)
        if abs_url in seen_srcs:
            continue
        seen_srcs.add(abs_url)

        img_id = f"web_img{idx}"
        entry = _download_image(abs_url, out, img_id)
        if entry:
            entry["alt_text"] = img.get("alt", "")
            registry.append(entry)

    return registry


# ---------------------------------------------------------------------------
# trafilatura wrappers
# ---------------------------------------------------------------------------

# Inline / wrapper tags flattened inside <li> before extraction (see
# _flatten_list_items). Block tags other than <p>/<div> are left alone.
_LI_INLINE_TAGS = (
    "a|abbr|b|cite|code|div|em|i|kbd|mark|p|q|small|span|strong|sub|sup|tt|u|var"
)
_LI_ITEM_RE = re.compile(r"(<li\b[^>]*>)((?:(?!<li\b|</li>).)*)(</li>)", re.S | re.I)
_LI_INLINE_RE = re.compile(rf"</?(?:{_LI_INLINE_TAGS})\b[^>]*>", re.I)


def _flatten_list_items(html: str) -> str:
    """Strip inline markup inside ``<li>`` items so every bullet survives.

    trafilatura 2.0 renders an item whose text contains a child element
    (``<b>``, ``<code>``, ``<a>`` ...) as "- lead / **child**tail" on two lines
    and glues the NEXT item onto that line, and an item wrapped in ``<p>``
    loses its ``- `` marker altogether. Flattening the item to plain text
    trades bold/code marks inside bullets for intact list structure.
    """
    def flatten(m: re.Match) -> str:
        return m.group(1) + _LI_INLINE_RE.sub("", m.group(2)) + m.group(3)

    return _LI_ITEM_RE.sub(flatten, html)


# A number, a closing bracket or a one-letter variable, then a raised number or letter.
_EXPONENT_RE = re.compile(
    r"(?:(?<=[\d)])|(?<=\b[A-Za-z]))<sup\b[^>]*>\s*([-+\u2212]?(?:\d+|[A-Za-z]))\s*</sup>", re.I)


def _write_exponents(html: str) -> str:
    """Write ``2<sup>10</sup>`` as ``2^10``: without its tags it would read 210.

    The French ordinal ``2<sup>e</sup>`` is left alone.
    """
    return _EXPONENT_RE.sub(lambda m: m[0] if m[1] == "e" else f"^{m[1]}", html)


def _extract_markdown(html: str) -> str | None:
    """Main-content extraction as markdown-formatted text.

    ``include_formatting=True`` keeps headings (``#``), bullets (``- ``), bold /
    italic / inline code, tables and fenced code; ``include_links=False`` drops
    link targets but keeps their text (trafilatura 2.0.0 option names).
    """
    import trafilatura

    text = trafilatura.extract(
        _flatten_list_items(_write_exponents(html)),
        include_formatting=True,
        include_tables=True,
        include_links=False,
        include_comments=False,
        favor_precision=True,
    )
    return _repair_inline_formatting(text) if text else None


_FENCED_BLOCK_RE = re.compile(r"^```.*?^```[ \t]*$", re.S | re.M)
_INLINE_REPAIRS = (
    # footnote references such as <sup>\[9\]</sup> -> drop
    (re.compile(r"(?<!`)<sup>\\?\[[^<`\n]*\]</sup>"), ""),
    # other raised, lowered or underlined text -> keep the text only
    (re.compile(r"(?<!`)<(sup|sub|u)>([^<`\n]*)</\1>"), r"\2"),
    # bold span pushed to a new line right after prose -> rejoin
    (re.compile(r"(?<=\S)[ \t]*\n(\*\*[^*\n]+\*\*)"), r" \1"),
    # closing bold/code delimiter glued to the next word -> add the space back
    # (every span is matched, so the text between two spans is never taken for one)
    (re.compile(r"(\*\*[^*\n]+\*\*|`[^`\n]+`)(\w?)"),
     lambda m: f"{m[1]} {m[2]}" if m[2] else m[1]),
    # inline code pushed to its own line after prose -> rejoin
    (re.compile(r"(?<=\S)[ \t]*\n(`[^`\n]+`)"), r" \1"),
    # paragraph break right after inline code when the sentence continues
    (re.compile(r"(`[^`\n]+`)[ \t]*\n\n(?=[a-z,.;:)])"), r"\1 "),
)


def _repair_inline_formatting(text: str) -> str:
    """Undo the line breaks trafilatura 2.0 inserts around inline formatting.

    Observed artifacts: a bold span starts a new line and is glued to the word
    after it ("see a / **coarse-grained**API." on two lines), and an inline
    code span ends its paragraph ("with `f()`" / blank line / "and more").
    Both cut sentences in half, which the chunker would then treat as
    paragraph boundaries. Fenced code blocks are left untouched.
    """
    pieces: list[str] = []
    pos = 0
    for fence in _FENCED_BLOCK_RE.finditer(text):
        pieces.append(_repair_prose(text[pos:fence.start()]))
        pieces.append(fence.group(0))
        pos = fence.end()
    pieces.append(_repair_prose(text[pos:]))
    return "".join(pieces)


def _repair_prose(text: str) -> str:
    for pattern, replacement in _INLINE_REPAIRS:
        text = pattern.sub(replacement, text)
    return text


def _extract_metadata(html: str, url: str) -> tuple[str, str]:
    """(title, author) from the page metadata; empty strings when absent."""
    import trafilatura

    try:
        meta = trafilatura.extract_metadata(html, default_url=url)
    except Exception:
        return "", ""
    if meta is None:
        return "", ""
    return (meta.title or "").strip(), (meta.author or "").strip()


# ---------------------------------------------------------------------------
# Main extraction entry points
# ---------------------------------------------------------------------------

def extract_html(
    html: str,
    url: str,
    *,
    images_dir: str | None = None,
) -> dict:
    """
    Extract the content of one already-fetched page (no network, unless
    *images_dir* asks for image downloads).

    Args:
        html: The page markup.
        url: The page URL (used for metadata, image resolution and ``source_path``).
        images_dir: If provided, download images to this directory.

    Returns the unified intermediate dict for a single page (no crawl keys).
    """
    text = _extract_markdown(html)
    if not text:
        raise RuntimeError(f"No extractable content at: {url}")

    # Extract images from the HTML
    image_registry: list[dict] = []
    if images_dir:
        image_registry = _extract_web_images(html, url, images_dir)

    title, author = _extract_metadata(html, url)
    if not title:
        parsed = urlparse(url)
        title = parsed.netloc + parsed.path

    # Split entry page text into sections
    sections = _split_into_sections(text, title)

    # Distribute images across sections (best-effort by order)
    if image_registry and sections:
        per_section = max(1, len(image_registry) // len(sections))
        img_iter = iter(image_registry)
        for sec in sections:
            sec_images = []
            for _ in range(per_section):
                img = next(img_iter, None)
                if img:
                    sec_images.append({
                        "id": img["id"],
                        "local_path": img["local_path"],
                        "alt_text": img.get("alt_text", ""),
                        "context": f"url:{url}",
                    })
            if sec_images:
                sec["images"] = sec_images
        remaining = list(img_iter)
        if remaining and sections:
            sections[-1].setdefault("images", []).extend(
                {"id": img["id"], "local_path": img["local_path"],
                 "alt_text": img.get("alt_text", ""), "context": f"url:{url}"}
                for img in remaining
            )

    total_tokens = sum(len(s["content"].split()) for s in sections if s["content"])

    result: dict = {
        "source_type": "url",
        "source_path": url,
        "title": title,
        "author": author,
        "sections": sections,
        "metadata": {
            "total_sections": len(sections),
            "total_tokens": total_tokens,
            "total_images": len(image_registry),
            "url": url,
        },
    }
    if image_registry:
        result["images"] = image_registry
    return result


def extract_web(
    source: str,
    *,
    crawl: bool = False,
    max_pages: int = 50,
    max_depth: int = 1,
    max_tokens: int = 200_000,
    images_dir: str | None = None,
    include_paths: list[str] | None = None,
) -> dict:
    """
    Extract content from a URL.

    Args:
        source: The URL to extract.
        crawl: If True, follow links from the entry page to extract
               subpages (useful for documentation TOC pages).
        max_pages: Maximum number of subpages to crawl.
        max_depth: Maximum link-following depth (1 = direct links only).
        max_tokens: Stop crawling when accumulated tokens exceed this.
        images_dir: If provided, download images to this directory.
        include_paths: Extra same-origin URL path prefixes to follow
            during crawl, in addition to the entry URL's path prefix.
            Useful for category-index pages that link outside the
            index's own path (e.g. /categories/foo/ → /blog/*).
    """
    downloaded = _fetch_page(source)
    if not downloaded:
        raise RuntimeError(f"Failed to fetch URL: {source}")

    result = extract_html(downloaded, source, images_dir=images_dir)
    if not crawl:
        return result

    sections = result["sections"]
    pages_crawled = 1
    sub_sections, crawl_limited_by = _crawl_subpages(
        source,
        downloaded,
        max_pages=max_pages,
        max_depth=max_depth,
        max_tokens=max_tokens,
        include_paths=include_paths,
    )
    if sub_sections:
        sections.extend(sub_sections)
        pages_crawled += sum(
            1 for s in sub_sections
            if s["depth"] == 0 and not s["content"]
        )

    result["metadata"]["total_sections"] = len(sections)
    result["metadata"]["total_tokens"] = sum(
        len(s["content"].split()) for s in sections if s["content"]
    )
    result["metadata"]["pages_crawled"] = pages_crawled
    result["metadata"]["crawl_limited_by"] = crawl_limited_by
    return result


# ---------------------------------------------------------------------------
# Section splitting
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")


def _find_headings(text: str) -> list[tuple[int, int, int, str]]:
    """(start_offset, end_offset, level, title) of every ``#``..``###`` heading
    line outside fenced code blocks (a ``# comment`` inside a fence is code)."""
    headings: list[tuple[int, int, int, str]] = []
    offset = 0
    in_fence = False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence:
            m = _HEADING_RE.match(line)
            if m:
                headings.append((offset, offset + len(line), len(m.group(1)), m.group(2).strip()))
        offset += len(line) + 1
    return headings


def _split_into_sections(text: str, fallback_title: str) -> list[dict]:
    """Split extracted markdown into sections at ``#``..``###`` headings.

    Heading depth maps to section depth (``#`` = 0, ``##`` = 1, ``###`` = 2);
    deeper headings, bullets, tables and fenced code stay inside the content.
    Without any heading the text is grouped into ~5-paragraph sections.
    """
    matches = _find_headings(text)

    if not matches:
        # No headings — try splitting by double newlines into chunks
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        if len(paragraphs) <= 3:
            return [{
                "title": fallback_title,
                "content": text.strip(),
                "depth": 0,
                "metadata": {},
            }]

        # Group paragraphs into sections of ~5
        sections = []
        for i in range(0, len(paragraphs), 5):
            chunk = paragraphs[i:i + 5]
            # Use first line of first paragraph as title
            first_line = chunk[0].split("\n")[0][:80]
            sections.append({
                "title": first_line,
                "content": "\n\n".join(chunk),
                "depth": 0,
                "metadata": {},
            })
        return sections

    # Split by headings
    sections = []

    # Text before the first heading
    preamble = text[:matches[0][0]].strip()
    if preamble:
        sections.append({
            "title": fallback_title,
            "content": preamble,
            "depth": 0,
            "metadata": {},
        })

    for i, (_, heading_end, level, heading) in enumerate(matches):
        depth = level - 1  # # = 0, ## = 1, ### = 2

        # Content extends to the next heading or end of text
        end = matches[i + 1][0] if i + 1 < len(matches) else len(text)
        content = text[heading_end:end].strip()

        sections.append({
            "title": heading,
            "content": content,
            "depth": depth,
            "metadata": {},
        })

    return sections


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(
        description="Extract content from a web URL",
    )
    parser.add_argument("url", help="URL to extract")
    parser.add_argument("-o", "--output-dir", help="Save extracted JSON to this directory")
    parser.add_argument(
        "--crawl", action="store_true",
        help="Follow links from entry page to extract subpages",
    )
    parser.add_argument("--max-pages", type=int, default=50, help="Max subpages to crawl (default: 50)")
    parser.add_argument("--max-depth", type=int, default=1, help="Max link-following depth (default: 1)")
    parser.add_argument("--max-tokens", type=int, default=200_000, help="Token budget for crawling (default: 200000)")
    parser.add_argument(
        "--include-paths", action="append", default=None,
        help="Extra URL path prefix to follow during crawl (repeatable, e.g. --include-paths /blog/). "
             "In addition to the entry URL's own path prefix.",
    )
    args = parser.parse_args()

    from extractors import extract_source
    result = extract_source(
        args.url,
        args.output_dir,
        crawl=args.crawl,
        max_pages=args.max_pages,
        max_depth=args.max_depth,
        max_tokens=args.max_tokens,
        include_paths=args.include_paths,
    )
    if not args.output_dir:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        meta = result["metadata"]
        msg = f"Extracted {meta['total_sections']} sections from {args.url}"
        if args.crawl and "pages_crawled" in meta:
            msg += f" ({meta['pages_crawled']} pages, limited by: {meta['crawl_limited_by']})"
        print(msg)
