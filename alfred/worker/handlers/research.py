"""Research capabilities. Configured onto the MacBook.

This is the clearest example of a worker as a context firewall. The MacBook
reads 200 pages of datasheets and hands back 300 words of extracted figures.
Alfred never sees the 200 pages. That, not spare CPU, is why the node exists.
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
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
ALFRED_USER_AGENT = WIKIPEDIA_USER_AGENT
DDG_HTML = "https://html.duckduckgo.com/html/"
PAGE_CHARS = 12000
_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_RELEVANCE_STOPWORDS = frozenset({
    "about", "against", "between", "from", "give", "have", "into", "links",
    "look", "main", "more", "most", "over", "show", "some", "that", "their",
    "them", "there", "these", "they", "this", "what", "when", "where",
    "which", "with", "would", "your",
})


def _topic_pattern(topics: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(topic) for topic in topics)
        + r")(?:\d[\d.]*)?(?!\w)",
        re.IGNORECASE,
    )


_CODE_TOPIC_RE = _topic_pattern((
    "python", "javascript", "typescript", "java", "rust", "golang",
    "c++", "c#", "sql", "html", "css", "bash", "powershell", "error",
    "exception", "traceback", "stack trace", "api", "library", "function",
    "compile", "compiler", "bug", "npm", "pip", "git", "github", "regex",
    "asyncio", "docker", "linux",
))
_SCIENCE_TOPIC_RE = _topic_pattern((
    "paper", "papers", "study", "studies", "arxiv", "physics", "quantum",
    "neural", "machine learning", "deep learning", "theorem", "algorithm",
    "research paper",
))
_TECH_NEWS_TOPIC_RE = _topic_pattern((
    "hacker news", "startup", "startups", "tech news", "launch hn", "show hn",
))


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
    resp.raise_for_status()
    results = [
        (result["url"], html.unescape(result.get("title") or ""))
        for result in resp.json().get("results", [])[:6]
        if isinstance(result, dict) and isinstance(result.get("url"), str)
    ]
    if not results:
        raise RuntimeError("SearXNG returned no results")
    return results


def _title(markup: str) -> str:
    return " ".join(
        html.unescape(re.sub(r"<[^>]*>", "", markup)).split())


async def _duckduckgo(
    client: httpx.AsyncClient, query: str,
) -> list[tuple[str, str]]:
    """Scrape a no-key HTML results page; brittle by nature."""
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


async def _hackernews(
    client: httpx.AsyncClient, query: str,
) -> list[tuple[str, str]]:
    resp = await client.get(
        "https://hn.algolia.com/api/v1/search",
        params={"query": query},
        headers={"User-Agent": ALFRED_USER_AGENT},
    )
    resp.raise_for_status()
    results: list[tuple[str, str]] = []
    for hit in resp.json().get("hits", []):
        if not isinstance(hit, dict):
            continue
        title = hit.get("title") or hit.get("story_title")
        if not isinstance(title, str) or not title:
            continue
        url = hit.get("url")
        if not isinstance(url, str) or not url:
            object_id = hit.get("objectID")
            if not object_id:
                continue
            url = "https://news.ycombinator.com/item?id=" + str(object_id)
        results.append((url, html.unescape(title)))
        if len(results) == 5:
            break
    if not results:
        raise RuntimeError("Hacker News returned no results")
    return results


async def _stackexchange(
    client: httpx.AsyncClient, query: str,
) -> list[tuple[str, str]]:
    resp = await client.get(
        "https://api.stackexchange.com/2.3/search/advanced",
        params={
            "q": query,
            "site": "stackoverflow",
            "pagesize": 5,
            "order": "desc",
            "sort": "relevance",
        },
        headers={"User-Agent": ALFRED_USER_AGENT},
    )
    resp.raise_for_status()
    results = [
        (item["link"], html.unescape(item["title"]))
        for item in resp.json().get("items", [])[:5]
        if isinstance(item, dict)
        and isinstance(item.get("link"), str)
        and isinstance(item.get("title"), str)
    ]
    if not results:
        raise RuntimeError("Stack Exchange returned no results")
    return results


async def _github(
    client: httpx.AsyncClient, query: str,
) -> list[tuple[str, str]]:
    resp = await client.get(
        "https://api.github.com/search/repositories",
        params={"q": query, "per_page": 5},
        headers={"User-Agent": ALFRED_USER_AGENT},
    )
    resp.raise_for_status()
    results = [
        (
            item["html_url"],
            html.unescape(" ".join(
                part for part in (
                    item.get("full_name") or "",
                    item.get("description") or "",
                )
                if part
            )),
        )
        for item in resp.json().get("items", [])[:5]
        if isinstance(item, dict)
        and isinstance(item.get("html_url"), str)
        and isinstance(item.get("full_name"), str)
    ]
    if not results:
        raise RuntimeError("GitHub returned no results")
    return results


async def _arxiv(
    client: httpx.AsyncClient, query: str,
) -> list[tuple[str, str]]:
    resp = await client.get(
        "https://export.arxiv.org/api/query",
        params={"search_query": f"all:{query}", "max_results": 5},
        headers={"User-Agent": ALFRED_USER_AGENT},
    )
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    results: list[tuple[str, str]] = []
    for entry in root.findall(f"{_ATOM_NS}entry"):
        url = (entry.findtext(f"{_ATOM_NS}id") or "").strip()
        title = " ".join(
            (entry.findtext(f"{_ATOM_NS}title") or "").split())
        if not url or not title:
            continue
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        results.append((url, html.unescape(title)))
        if len(results) == 5:
            break
    if not results:
        raise RuntimeError("arXiv returned no results")
    return results


async def _wikipedia(
    client: httpx.AsyncClient, query: str,
) -> list[tuple[str, str]]:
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
    results = [
        (
            "https://en.wikipedia.org/wiki/"
            + urllib.parse.quote(result["title"].replace(" ", "_")),
            html.unescape(result["title"]),
        )
        for result in resp.json().get("query", {}).get("search", [])[:5]
        if isinstance(result, dict)
        and isinstance(result.get("title"), str)
        and result["title"]
    ]
    if not results:
        raise RuntimeError("Wikipedia returned no results")
    return results


def _query_terms(query: str) -> set[str]:
    lowered = query.lower()
    terms = {
        word for word in re.findall(r"[a-z]{4,}", query.lower())
        if word not in _RELEVANCE_STOPWORDS
    }
    terms.update(
        token for token in re.findall(r"[a-z0-9]*\d[a-z0-9]*", lowered)
        if len(token) >= 3 and token not in _RELEVANCE_STOPWORDS
    )
    return terms


def _pick_sources(query: str, has_searxng: bool) -> tuple[list[str], list[str]]:
    general = "searxng" if has_searxng else "bing"
    first_round = [general]
    if _CODE_TOPIC_RE.search(query):
        first_round.extend(["stackexchange", "github"])
    if _SCIENCE_TOPIC_RE.search(query):
        first_round.append("arxiv")
    if _TECH_NEWS_TOPIC_RE.search(query):
        first_round.append("hackernews")

    fallback_order = (
        (["bing"] if has_searxng else [])
        + ["wikipedia", "duckduckgo", "stackexchange", "github", "arxiv",
           "hackernews"]
    )
    fallback = [name for name in fallback_order if name not in first_round]
    return first_round, fallback


def _score(title: str, url: str, terms: set[str]) -> int:
    text = f"{title} {url}".lower()
    return sum(term in text for term in terms)


def _relevant(results: list[tuple[str, str]], query: str) -> list[str]:
    terms = _query_terms(query)
    minimum = min(2, len(terms))
    return [
        url for url, title in results
        if _score(title, url, terms) >= minimum
    ]


def _url_key(url: str) -> tuple[str, str, str, str]:
    parsed = urllib.parse.urlsplit(url)
    return (
        parsed.netloc.casefold(),
        parsed.path.rstrip("/"),
        parsed.query,
        parsed.fragment,
    )


def _merge_search_results(
    sources: list[tuple[str, list[tuple[str, str]]]],
    query: str,
) -> tuple[list[str], list[str]]:
    terms = _query_terms(query)
    minimum = min(2, len(terms))
    selected: dict[str, list[tuple[str, str]]] = {}
    strong_keys: set[tuple[str, str, str, str]] = set()

    for name, results in sources:
        strong = [
            result for result in results
            if _score(result[1], result[0], terms) >= minimum
        ]
        for url, _ in strong:
            strong_keys.add(_url_key(url))
        selected[name] = strong

    selected_keys = {
        _url_key(url)
        for results in selected.values()
        for url, _ in results
    }
    topped_up_keys: set[tuple[str, str, str, str]] = set()
    if len(strong_keys) < 3:
        source_order = [name for name, _ in sources]
        top_up_order = [
            name for name in ("searxng", "bing", "duckduckgo", "wikipedia")
            if name in selected
        ] + [
            name for name in source_order
            if name not in {"searxng", "bing", "duckduckgo", "wikipedia"}
        ]
        results_by_name = dict(sources)
        for name in top_up_order:
            for result in results_by_name[name]:
                url, title = result
                key = _url_key(url)
                if key in selected_keys or _score(title, url, terms) < 1:
                    continue
                selected[name].append(result)
                selected_keys.add(key)
                topped_up_keys.add(key)
                if len(strong_keys | topped_up_keys) >= 3:
                    break
            if len(strong_keys | topped_up_keys) >= 3:
                break

    owner_by_key: dict[tuple[str, str, str, str], str] = {}
    for name, _ in sources:
        for url, _ in selected[name]:
            owner_by_key.setdefault(_url_key(url), name)

    merged: list[str] = []
    owners: list[str] = []
    seen: set[tuple[str, str, str, str]] = set()
    index = 0
    while True:
        added = False
        for name, _ in sources:
            if index >= len(selected[name]):
                continue
            url, _ = selected[name][index]
            key = _url_key(url)
            if key not in seen:
                seen.add(key)
                merged.append(url)
                owners.append(owner_by_key[key])
            added = True
        if not added:
            break
        index += 1
    return merged, owners


async def _fetch_page(client: httpx.AsyncClient, url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").casefold()

    if host == "stackoverflow.com":
        match = re.match(
            r"/questions/(\d+)(?:/[^/]*)?(?:/(\d+))?(?:/|$)",
            parsed.path,
        )
        if match:
            question_id = match.group(1)
            linked_answer_id = match.group(2)
            headers = {"User-Agent": ALFRED_USER_AGENT}
            question_response = await client.get(
                f"https://api.stackexchange.com/2.3/questions/{question_id}",
                params={"site": "stackoverflow", "filter": "withbody"},
                headers=headers,
            )
            question_response.raise_for_status()
            questions = question_response.json().get("items", [])
            if not questions:
                raise RuntimeError("Stack Exchange had no such question")

            answers_response = await client.get(
                f"https://api.stackexchange.com/2.3/questions/{question_id}/answers",
                params={
                    "site": "stackoverflow",
                    "order": "desc",
                    "sort": "votes",
                    "pagesize": 3,
                    "filter": "withbody",
                },
                headers=headers,
            )
            answers_response.raise_for_status()
            answers = answers_response.json().get("items", [])[:3]
            linked_answer = None
            if linked_answer_id and not any(
                str(answer.get("answer_id")) == linked_answer_id
                for answer in answers
            ):
                linked_response = await client.get(
                    "https://api.stackexchange.com/2.3/answers/"
                    + linked_answer_id,
                    params={"site": "stackoverflow", "filter": "withbody"},
                    headers=headers,
                )
                linked_response.raise_for_status()
                linked_items = linked_response.json().get("items", [])
                if linked_items:
                    linked_answer = linked_items[0]

            question = questions[0]
            title = html.unescape(question.get("title") or "")
            question_body = _visible_text(question.get("body") or "")
            question_limit = PAGE_CHARS // 4
            if len(question_body) > question_limit:
                question_body = question_body[:question_limit] + "…"
            text = f"Question: {title}\n{question_body}"
            if linked_answer:
                text += (
                    "\n\nLinked answer "
                    f"(score {linked_answer.get('score', 0)}):\n"
                    + _visible_text(linked_answer.get("body") or "")
                )
            for answer in answers:
                if (
                    linked_answer
                    and str(answer.get("answer_id"))
                    == str(linked_answer.get("answer_id"))
                ):
                    continue
                text += (
                    f"\n\nAnswer (score {answer.get('score', 0)}):\n"
                    + _visible_text(answer.get("body") or "")
                )
            return text

    headers = (
        {"User-Agent": ALFRED_USER_AGENT}
        if host == "wikipedia.org" or host.endswith(".wikipedia.org")
        else None
    )
    response = await client.get(url, headers=headers)
    if response.status_code >= 400:
        raise RuntimeError(f"HTTP {response.status_code}")
    if "html" in response.headers.get("content-type", "html"):
        return _visible_text(response.text)
    return response.text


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
    pages: list[str] = []
    fetched: list[str] = []
    fetch_errors: list[str] = []
    attempted: set[tuple[str, str, str, str]] = set()
    async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                 headers={"User-Agent": USER_AGENT}) as fetch_client:
        async def fetch_new() -> None:
            for url in urls[:8]:
                try:
                    url_key = _url_key(url)
                except ValueError:
                    url_key = (url, "", "", "")
                if url_key in attempted:
                    continue
                if len(attempted) >= 8:
                    break
                attempted.add(url_key)
                try:
                    text = await _fetch_page(fetch_client, url)
                    pages.append(f"[{url}]\n{text[:PAGE_CHARS]}")
                    fetched.append(url)
                except Exception as exc:
                    error = f"[{url}] fetch failed: {exc}"
                    pages.append(error)
                    fetch_errors.append(error)

        if not urls:
            # Self-hosted SearXNG on the Pi: no API key, no rate limit, no quota
            # to run out of in the middle of a long research task.
            #   docker run -d -p 8888:8080 searxng/searxng
            # Search topic-matched sources first, then fill gaps one source at a time.
            query = str(task.inputs.get("query") or task.prompt)
            search_url = cfg.get("research", {}).get("searxng_url")
            async with httpx.AsyncClient(
                timeout=20, headers={"User-Agent": USER_AGENT},
                follow_redirects=True,
            ) as client:
                first_round, fallback = _pick_sources(query, bool(search_url))
                searchers = {
                    "bing": _bing,
                    "duckduckgo": _duckduckgo,
                    "wikipedia": _wikipedia,
                    "stackexchange": _stackexchange,
                    "hackernews": _hackernews,
                    "github": _github,
                    "arxiv": _arxiv,
                }
                source_results: list[tuple[str, list[tuple[str, str]]]] = []

                async def search_source(name: str) -> list[tuple[str, str]]:
                    if name == "searxng":
                        return await _searxng(client, search_url or "", query)
                    return await searchers[name](client, query)

                async def gather_sources(names: list[str]) -> None:
                    outcomes = await asyncio.gather(
                        *(search_source(name) for name in names),
                        return_exceptions=True,
                    )
                    for name, outcome in zip(names, outcomes):
                        if isinstance(outcome, BaseException):
                            errors.append(f"{name}: {outcome}")
                        else:
                            source_results.append((name, outcome))

                await gather_sources(first_round)
                if "searxng" in first_round and not any(
                    name == "searxng" and results
                    for name, results in source_results
                ):
                    await gather_sources(["bing"])
                    fallback = [name for name in fallback if name != "bing"]
                urls, owners = _merge_search_results(source_results, query)
                await fetch_new()
                for name in fallback:
                    if len(fetched) >= 3 or len(attempted) >= 8:
                        break
                    await gather_sources([name])
                    urls, owners = _merge_search_results(source_results, query)
                    await fetch_new()
                if not urls:
                    return fail(
                        task,
                        "I couldn't search the web: " + "; ".join(errors)
                        + ". Nothing was looked up.",
                    )
                contributing = set(owners[:8])
                engine = "+".join(
                    name for name, _ in source_results
                    if name in contributing)
        else:
            await fetch_new()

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
