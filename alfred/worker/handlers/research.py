"""Research capabilities. Configured onto the MacBook.

This is the clearest example of a worker as a context firewall. The MacBook
reads 200 pages of datasheets and hands back 300 words of extracted figures.
Alfred never sees the 200 pages. That, not spare CPU, is why the node exists.
"""

from __future__ import annotations

import base64
import html
import json
import re
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path

# Module level on purpose. If either is missing, this whole module fails to
# import, the registry logs it, and the worker simply never advertises
# research.*. Importing inside the function instead would let a worker claim
# work it cannot do and only discover the problem afterwards.
import httpx
import pypdf

from alfred import llm
from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import fail, handler, ok, refuse

EXTRACT_SYSTEM = (
    llm.WORKER_SYSTEM
    + " Every factual claim you output must be traceable to the supplied text. "
    "If the text does not contain the answer, say so instead of inferring."
)

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36 Alfred/0.1")
WIKIPEDIA_USER_AGENT = (
    "Alfred/0.1 (personal assistant; https://github.com/Micron2005/Alfred)"
)
DDG_HTML = "https://html.duckduckgo.com/html/"
PAGE_CHARS = 12000
_RELEVANCE_STOPWORDS = frozenset({
    "about", "against", "between", "from", "give", "have", "into", "links",
    "look", "main", "more", "most", "over", "show", "some", "that", "their",
    "them", "there", "these", "they", "this", "what", "when", "where",
    "which", "with", "would", "your",
})


class _Text(HTMLParser):
    """Visible text only. Raw HTML is mostly markup and script; feeding it
    to the model spends the context budget on angle brackets."""
    SKIP = {"script", "style", "noscript", "svg", "template", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            chunk = " ".join(data.split())
            if chunk:
                self.parts.append(chunk)


def _visible_text(html: str) -> str:
    parser = _Text()
    try:
        parser.feed(html)
    except Exception:
        return html
    return "\n".join(parser.parts)


async def _searxng(
    client: httpx.AsyncClient, base: str, query: str,
) -> list[tuple[str, str]]:
    resp = await client.get(base + "/search",
                            params={"q": query, "format": "json", "language": "en"})
    return [
        (result["url"], result.get("title") or "")
        for result in resp.json().get("results", [])[:6]
    ]


def _title(markup: str) -> str:
    return " ".join(
        html.unescape(re.sub(r"<[^>]*>", "", markup)).split())


async def _duckduckgo(
    client: httpx.AsyncClient, query: str,
) -> list[tuple[str, str]]:
    """No-key fallback when the household has no SearXNG. Scrapes the HTML
    results page; brittle by nature, so it fails loudly rather than quietly
    returning nothing."""
    resp = await client.get(DDG_HTML, params={"q": query})
    resp.raise_for_status()
    results: list[tuple[str, str]] = []
    anchors = re.finditer(
        r'<a\b(?=[^>]*\bclass="[^"]*\bresult__a\b[^"]*")'
        r'[^>]*\bhref="([^"]+)"[^>]*>(.*?)</a>',
        resp.text,
        re.IGNORECASE | re.DOTALL,
    )
    for match in anchors:
        href, markup = match.groups()
        href = html.unescape(href)
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
        target = qs.get("uddg", [href])[0]
        if target.startswith("http") and "duckduckgo.com" not in target:
            results.append((target, _title(markup)))
    if not results:
        if resp.status_code == 202 or "anomaly" in resp.text.casefold():
            raise RuntimeError(
                "DuckDuckGo answered with a bot check instead of results")
        raise RuntimeError("DuckDuckGo returned a page with no results")
    return results[:6]


async def _bing(client: httpx.AsyncClient, query: str) -> list[tuple[str, str]]:
    resp = await client.get(
        "https://www.bing.com/search",
        params={"q": query, "setlang": "en"},
    )
    resp.raise_for_status()
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    anchors = re.finditer(
        r'<h2\b[^>]*>\s*<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        resp.text,
        re.IGNORECASE | re.DOTALL,
    )
    for match in anchors:
        href, markup = match.groups()
        href = html.unescape(href)
        parsed = urllib.parse.urlparse(href)
        target = href
        hostname = (parsed.hostname or "").casefold()
        if hostname == "bing.com" or hostname.endswith(".bing.com"):
            wrapped = urllib.parse.parse_qs(parsed.query).get("u", [""])[0]
            if not wrapped.startswith("a1"):
                continue
            encoded = wrapped[2:]
            encoded += "=" * ((-len(encoded)) % 4)
            try:
                target = base64.urlsafe_b64decode(encoded).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                continue
        target = html.unescape(target)
        parsed_target = urllib.parse.urlparse(target)
        target_host = (parsed_target.hostname or "").casefold()
        if (
            parsed_target.scheme not in {"http", "https"}
            or not target_host
            or target_host == "bing.com"
            or target_host.endswith(".bing.com")
            or target_host == "microsoft.com"
            or target_host.endswith(".microsoft.com")
            or target in seen
        ):
            continue
        seen.add(target)
        results.append((target, _title(markup)))
        if len(results) == 6:
            break
    if not results:
        raise RuntimeError("Bing returned no results")
    return results


def _relevant(results: list[tuple[str, str]], query: str) -> list[str]:
    terms = {
        word for word in re.findall(r"[a-z]{4,}", query.lower())
        if word not in _RELEVANCE_STOPWORDS
    }
    if not terms:
        return [url for url, _ in results]
    minimum = min(2, len(terms))
    return [
        url for url, title in results
        if sum(term in f"{title} {url}".lower() for term in terms) >= minimum
    ]


async def _wikipedia(client: httpx.AsyncClient, query: str) -> list[str]:
    resp = await client.get(
        "https://en.wikipedia.org/w/api.php",
        headers={"User-Agent": WIKIPEDIA_USER_AGENT},
        params={
            "action": "query",
            "list": "search",
            "srsearch": query,
            "format": "json",
            "srlimit": 5,
        },
    )
    resp.raise_for_status()
    results = resp.json().get("query", {}).get("search", [])
    urls = [
        "https://en.wikipedia.org/wiki/"
        + urllib.parse.quote(result["title"].replace(" ", "_"))
        for result in results[:5]
        if isinstance(result, dict)
        and isinstance(result.get("title"), str)
        and result["title"]
    ]
    if not urls:
        raise RuntimeError("Wikipedia returned no results")
    return urls


@handler("research.document")
async def research_document(task: Task, cfg: dict) -> TaskResult:
    """Read local PDFs and text, return only what was asked for.

    """
    paths = [Path(p) for p in task.inputs.get("paths", [])]
    if not paths:
        return refuse(task, "no paths supplied")

    chunks: list[str] = []
    pages_read = 0
    for path in paths:
        if not path.exists():
            chunks.append(f"[missing: {path}]")
            continue
        if path.suffix.lower() == ".pdf":
            reader = pypdf.PdfReader(str(path))
            for page_no, page in enumerate(reader.pages, 1):
                text = (page.extract_text() or "").strip()
                if text:
                    chunks.append(f"[{path.name} p{page_no}]\n{text}")
                pages_read += 1
        else:
            chunks.append(f"[{path.name}]\n{path.read_text(errors='replace')}")
            pages_read += 1

    corpus = "\n\n".join(chunks)
    # Crude but honest windowing. Swap for embedding retrieval when the
    # corpus outgrows the worker's context.
    budget = int(task.inputs.get("char_budget", 60000))
    truncated = len(corpus) > budget

    answer = await llm.complete(
        f"Question: {task.prompt}\n\nSource text:\n{corpus[:budget]}\n\n"
        "Answer in under 300 words. Cite the bracketed page markers for every "
        "figure you give. List anything the sources do not settle.",
        cfg,
        system=EXTRACT_SYSTEM,
    )

    return ok(
        task,
        summary=answer,
        data={
            "pages_read": pages_read,
            "chars_read": len(corpus),
            "truncated": truncated,
            "sources": [p.name for p in paths],
        },
    )


@handler("research.web")
async def research_web(task: Task, cfg: dict) -> TaskResult:
    """Fetch and distil web sources.

    Left deliberately thin — plug in whatever search you prefer. The contract
    that matters is the return shape: findings short, every claim carrying a
    URL, unknowns stated rather than smoothed over.
    """
    urls: list[str] = task.inputs.get("urls", [])
    engine = "given urls"
    errors: list[str] = []
    if not urls:
        # Self-hosted SearXNG on the Pi: no API key, no rate limit, no quota
        # to run out of in the middle of a long research task.
        #   docker run -d -p 8888:8080 searxng/searxng
        # Without one, DuckDuckGo's HTML page is the no-key fallback.
        query = str(task.inputs.get("query") or task.prompt)
        search_url = cfg.get("research", {}).get("searxng_url")
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT},
                                     follow_redirects=True) as client:
            if search_url:
                try:
                    results = await _searxng(client, search_url, query)
                    urls = _relevant(results, query)
                    if not urls:
                        raise RuntimeError("SearXNG returned no relevant results")
                    engine = "searxng"
                except Exception as exc:
                    errors.append(f"searxng: {exc}")
            if not urls:
                try:
                    results = await _duckduckgo(client, query)
                    urls = _relevant(results, query)
                    if not urls:
                        raise RuntimeError(
                            "DuckDuckGo returned no relevant results")
                    engine = "duckduckgo"
                except Exception as exc:
                    errors.append(f"duckduckgo: {exc}")
            if not urls:
                try:
                    results = await _bing(client, query)
                    urls = _relevant(results, query)
                    if not urls:
                        raise RuntimeError("Bing returned no relevant results")
                    engine = "bing"
                except Exception as exc:
                    errors.append(f"bing: {exc}")
            if not urls:
                try:
                    urls = await _wikipedia(client, query)
                    engine = "wikipedia"
                except Exception as exc:
                    errors.append(f"wikipedia: {exc}")
        if not urls:
            return fail(
                task,
                "I couldn't search the web: " + "; ".join(errors)
                + ". Nothing was looked up.",
            )

    pages: list[str] = []
    fetched: list[str] = []
    fetch_errors: list[str] = []
    async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                 headers={"User-Agent": USER_AGENT}) as client:
        for url in urls[:8]:
            try:
                resp = await client.get(url)
                if resp.status_code >= 400:
                    error = f"[{url}] fetch failed: HTTP {resp.status_code}"
                    pages.append(error)
                    fetch_errors.append(error)
                    continue
                text = _visible_text(resp.text) if "html" in resp.headers.get(
                    "content-type", "html") else resp.text
                pages.append(f"[{url}]\n{text[:PAGE_CHARS]}")
                fetched.append(url)
            except Exception as exc:
                error = f"[{url}] fetch failed: {exc}"
                pages.append(error)
                fetch_errors.append(error)

    if not fetched:
        return fail(
            task,
            "Found results but couldn't open any of them: "
            + "; ".join(fetch_errors[:3]),
        )

    findings = await llm.complete(
        f"Question: {task.prompt}\n\nSources:\n" + "\n\n".join(pages) + "\n\n"
        "Give findings in under 300 words. Attach the source URL to every "
        "claim. For prices, plans or specs, a vendor's own page outranks any "
        "third-party page; where only third parties were read, say the figure "
        "is second-hand and may be out of date. State plainly what remains "
        "unanswered.",
        cfg,
        system=EXTRACT_SYSTEM,
    )

    notes = Path(cfg["core"]["artifact_dir"]) / task.id
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "sources.json").write_text(json.dumps(fetched, indent=2))

    return ok(
        task,
        summary=findings,
        artifacts=[(notes / "sources.json").as_uri()],
        data={
            "fetched": fetched, "requested": len(urls), "engine": engine,
            "errors": errors,
        },
    )
