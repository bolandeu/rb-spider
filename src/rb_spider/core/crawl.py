"""Crawl a site with Crawlee and store every response in the crawl database.

Crawlee only fetches (queue, concurrency, HTTP); `scope.PageReader` reads the response and
`storage.PageWriter` persists it in batches. Choices below come from the performance prototype
(issue #3, docs/spec.md section 2):
- redirects are not followed by the HTTP client — every hop is a page of its own for SEO;
- the queue is in memory (`queue.MemoryQueue`), URLs already seen are dropped before reaching it,
  and the `frontier` table mirrors it for resuming;
- 3xx/4xx/5xx are data, not errors, so Crawlee must not retry or fail on them.

robots.txt is checked here, not by Crawlee: Crawlee always reads it as `*`, while a crawl as
Googlebot must obey the Googlebot group (and `robots = "report"` needs the verdict without
skipping the URL). Crawl-delay becomes a request-rate cap — one site per crawl, so a per-domain
throttling queue isn't needed.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import importlib.util
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from importlib.machinery import ModuleSpec
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import sqlalchemy as sa
from crawlee import ConcurrencySettings, Request
from crawlee._utils.robots import RobotsTxtFile
from crawlee.configuration import Configuration
from crawlee.crawlers import HttpCrawler, HttpCrawlingContext
from crawlee.errors import SessionError
from crawlee.events import LocalEventManager
from crawlee.http_clients import HttpClient, ImpitHttpClient
from crawlee.sessions import Session
from crawlee.storage_clients import MemoryStorageClient

from ..providers import secrets
from . import adaptive_rps, fingerprint, issues, render, sitemaps, storage
from . import settings as settings_mod
from .encoding import to_utf8
from .errors import (
    AuthRequired,
    HttpClientUnavailable,
    InvalidArguments,
    NearDuplicatesUnavailable,
    ProxyUnavailable,
    StructuredDataUnavailable,
    XPathUnavailable,
)
from .extract import Page, normalize_url
from .proxy import (
    Breaker,
    Proxies,
    change_ip_urls,
    check_proxy_answer,
    check_render_proxy,
    ip_changer,
    no_answer,
    open_proxies,
    proxy_failure,
    proxy_urls,
    why,
)
from .queue import MemoryQueue
from .render import Renderer
from .scope import PageReader, Reading, Scope, init_worker, js_changed, link_row, read_in_worker
from .settings import CrawlSettings, Settings

PROGRESS_EVERY_S = 5.0
# Parsing is half the CPU of a crawl; past this many pages it moves to worker processes. Small crawls
# (and tests) stay in one process: spawning workers costs more than it saves there.
PARSE_POOL_AFTER = 200
log = logging.getLogger(__name__)

# Crawlee warns that passing our own Configuration sets it globally as a side effect — intended
# here (one crawl per process), so the warning is noise for the user.
logging.getLogger("crawlee._service_locator").setLevel(logging.ERROR)
# A URL that never answers is data (issue internal_no_response, the error text is stored), not a
# crash: without this Crawlee prints a full traceback per such URL.
logging.getLogger("HttpCrawler").addFilter(
    lambda record: not any(noise in record.getMessage() for noise in ("reached maximum retries", "Retrying request"))
)
# An unreachable robots.txt means "no rules" (search engines treat it so, and so does RobotsGate) —
# routine for other sites' links, not something to warn about per host.
logging.getLogger("crawlee._utils.robots").setLevel(logging.ERROR)


@dataclass
class CrawlResult:
    crawl_id: int
    project: str
    start_url: str
    status: str
    pages: int
    elapsed_s: float
    proxy_down: str | None = None  # the proxy failed and the crawl went on without it (crawl.proxy_fallback = direct)


def _validate_start_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise InvalidArguments(f"Start URL must be an absolute http(s) URL, got '{url}'.")
    return normalize_url(url)


def project_for(url: str) -> str:
    """Default project name for a crawl started outside a spider project: the site's host."""
    return urlsplit(url).netloc


class RobotsGate:
    """robots.txt verdicts for the crawl's user agent, one robots.txt per host, fetched once.

    `custom` — the text to use for the site's own host instead of its real robots.txt (crawl.robots_custom).
    """

    def __init__(
        self,
        http_client: HttpClient,
        user_agent: str,
        custom: str | None = None,
        site: str = "",
        proxies: Proxies | None = None,
    ) -> None:
        self.http_client, self.user_agent = http_client, user_agent
        self.custom, self.site, self.proxies = custom, site, proxies
        self._files: dict[str, RobotsTxtFile | None] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def _file(self, url: str) -> RobotsTxtFile | None:
        host = urlsplit(url).netloc
        async with self._locks.setdefault(host, asyncio.Lock()):
            if host not in self._files:
                try:
                    if self.custom is not None and host == self.site:
                        self._files[host] = await RobotsTxtFile.from_content(url, self.custom)
                    else:
                        proxy = await self.proxies.new_proxy_info(None, None, None) if self.proxies else None
                        self._files[host] = await RobotsTxtFile.find(url, self.http_client, proxy)
                except Exception:  # unreachable robots.txt: crawl as if there were none, like search bots do
                    self._files[host] = None
            return self._files[host]

    async def allowed(self, url: str) -> bool:
        robots = await self._file(url)
        return robots is None or robots.is_allowed(url, self.user_agent)

    async def crawl_delay(self, url: str) -> int | None:
        robots = await self._file(url)
        return robots.get_crawl_delay(self.user_agent) if robots else None

    def rule(self, url: str) -> str | None:
        """The robots.txt line that decided a URL ("Disallow: /private/"), for a host already read; None if unknown.

        protego doesn't say which rule matched, so this walks its rule set the way its can_fetch does — private
        fields: on a protego change it gives up (None) rather than failing the crawl.
        """
        robots = self._files.get(urlsplit(url).netloc)
        if robots is None:
            return None
        try:
            from protego._ruleset import _quote_path

            rule_set = robots._robots._get_matching_rule_set(self.user_agent)
            quoted = _quote_path(url)
            for rule in rule_set._rules if rule_set else []:
                if rule.value.match(quoted):
                    return f"{rule.field.title()}: {rule.value._pattern}"
        except Exception:  # noqa: S110 — see the docstring
            pass
        return None


class Parser:
    """Reads fetched pages (`scope.PageReader`), in worker processes once the crawl is big enough.

    The event loop, HTTP and database writes share one core; parsing HTML and sorting its links is
    most of a crawl's CPU, and offloading it is what lets a crawl go past ~600 URL/s. Workers
    (`crawl.parse_workers`) start lazily, on the first page past `PARSE_POOL_AFTER`.
    """

    def __init__(self, reader: PageReader, workers: int | None) -> None:
        self.reader = reader
        self.workers = min(4, max(0, (os.cpu_count() or 1) - 1)) if workers is None else workers
        self.pool: ProcessPoolExecutor | None = None
        self.parsed = 0

    async def read(
        self,
        url: str,
        status_code: int,
        headers: dict[str, str],
        body: bytes,
        *,
        check: bool,
        raw: bytes | None = None,
        js_redirect: str | None = None,
        backgrounds: list[str] | None = None,
    ) -> Reading:
        self.parsed += 1
        backgrounds = backgrounds or []
        if check or not body or not self.workers or self.parsed <= PARSE_POOL_AFTER:
            return self.reader.read(url, status_code, headers, body, check=check, raw=raw, js_redirect=js_redirect,
                                    backgrounds=backgrounds)  # fmt: skip
        if self.pool is None:
            self._hide_main()
            self.pool = ProcessPoolExecutor(self.workers, initializer=init_worker, initargs=(self.reader,))
        call = functools.partial(read_in_worker, url, status_code, headers, body, raw, js_redirect, backgrounds)
        return await asyncio.get_running_loop().run_in_executor(self.pool, call)

    def _hide_main(self) -> None:
        """Keep workers light: a spawned worker re-runs the main module, and the `spider` entry script
        imports the whole CLI (~40 MB more per worker). multiprocessing skips a main module whose spec
        is named `*.__main__` — so for the pool's lifetime the entry script gets one."""
        self._main = sys.modules["__main__"]
        self._main_spec = getattr(self._main, "__spec__", None)
        if self._main_spec is None:
            self._main.__spec__ = ModuleSpec("rb_spider.__main__", None)

    def close(self) -> None:
        if self.pool is not None:
            self.pool.shutdown(cancel_futures=True)
            self._main.__spec__ = self._main_spec


def http_client(settings: CrawlSettings) -> HttpClient:
    """`crawl.http_client`, never following redirects itself: every step is a page of its own.

    Cookies: Crawlee keeps them per session (`cookies = session`) or not at all (`none`). A custom CA (`ca_bundle`)
    only the curl client can load; impit has no such option.
    """
    cookies = settings.cookies == "session"
    if settings.http_client == "curl":
        if importlib.util.find_spec("curl_cffi") is None:
            raise HttpClientUnavailable
        from crawlee.http_clients import CurlImpersonateHttpClient

        verify: bool | str = settings.ca_bundle or settings.verify_tls
        return CurlImpersonateHttpClient(persist_cookies_per_session=cookies, allow_redirects=False,
                                         **({} if verify is True else {"verify": verify}))  # fmt: skip
    if settings.ca_bundle:
        raise InvalidArguments(
            "crawl.ca_bundle needs crawl.http_client = curl: impit can't load a custom CA "
            "(or turn certificate checks off with crawl.verify_tls = false)."
        )
    return ImpitHttpClient(persist_cookies_per_session=cookies, follow_redirects=False, verify=settings.verify_tls)


SITE_CREDENTIAL = "site"


def site_auth_header(settings: CrawlSettings) -> dict[str, str]:
    """`crawl.auth = basic`: the Authorization header for the site's own URLs, password from the keychain."""
    if settings.auth != "basic":
        return {}
    password = secrets.password(SITE_CREDENTIAL)
    if password is None:
        raise AuthRequired(SITE_CREDENTIAL)
    token = base64.b64encode(f"{settings.auth_user or ''}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def test_robots(settings: CrawlSettings, urls: list[str], robots_text: str | None = None) -> list[dict]:
    """Robots.txt tester: may the crawl's user agent fetch these URLs, and which line of robots.txt decides.

    `robots_text` — a robots.txt to test instead of the sites' own (an edit before it goes live).
    """
    agent = settings.robots_user_agent or settings.resolved_user_agent or "*"

    async def run() -> list[dict]:
        client = http_client(settings)
        proxies = (await open_proxies(settings, client, urls[0]))[0] if urls and robots_text is None else None
        gates: dict[str, RobotsGate] = {}
        found = []
        for url in urls:
            host = urlsplit(url).netloc
            gate = gates.setdefault(host, RobotsGate(client, agent, robots_text, host, proxies))
            allowed = await gate.allowed(url)
            found.append({"url": url, "allowed": allowed, "rule": gate.rule(url), "user_agent": agent})
        return found

    return asyncio.run(run())


def requests_per_minute(settings: CrawlSettings, crawl_delay: int | None) -> float:
    """The request-rate cap: `max_rps` and robots.txt Crawl-delay, whichever is stricter; inf — none."""
    caps = [float("inf")]
    if settings.max_rps:
        caps.append(settings.max_rps * 60)
    if crawl_delay:
        caps.append(60 / crawl_delay)
    return min(caps)


async def _run(
    start_url: str,
    writer: storage.PageWriter,
    all_settings: Settings,
    on_progress: Callable[[int], None] | None,
    resume: storage.Frontier | None = None,
    respider: bool = False,
    ask: Callable[[str], bool] | None = None,
) -> str | None:
    """`respider` — fetch only what the queue holds (the chosen URLs), admit nothing they link to.

    Returns why the proxy was dropped, if it was (crawl.proxy_fallback = direct, or `ask` said yes).
    """
    settings, found = fingerprint.apply(all_settings.crawl)  # crawl.fingerprint: its headers, for every request
    collect = all_settings.collect
    user_agent = settings.resolved_user_agent
    headers = {**settings.headers, **({"User-Agent": user_agent} if user_agent else {})}
    # list mode: the site is whatever the list is on; the listed URLs are the frontier's depth-0 entries
    listed = settings.mode == "list"
    hosts = {urlsplit(url).netloc for url, depth in resume.seen.items() if depth == 0} if listed and resume else None
    scope = Scope(start_url, settings, hosts)
    client = http_client(settings)
    proxies, proxy_down = await open_proxies(settings, client, start_url, ask)
    found = await fingerprint.prepare(settings, found, client, await proxies.exit_proxy() if proxies else None,
                                      settings.render != "never")  # fmt: skip
    robots = RobotsGate(client, settings.robots_user_agent or user_agent or "*", settings.robots_custom,
                        urlsplit(start_url).netloc, proxies)  # fmt: skip
    auth = site_auth_header(settings)
    crawl_delay = await robots.crawl_delay(start_url) if settings.robots == "respect" else None
    limiter = (
        adaptive_rps.AdaptiveRpsController(
            min_rps=settings.min_rps,
            start_rps=settings.start_rps,
            max_rps=settings.max_rps,
            target_ttfb_ms=settings.target_ttfb_ms,
            crawl_delay=crawl_delay,
        )
        if settings.adaptive_rps
        else None
    )
    if limiter is not None:
        adaptive_rps.write_telemetry(storage.db_path(), writer.crawl_id, limiter.snapshot())

    config = Configuration(log_level="WARNING")
    storage_client = MemoryStorageClient()

    def request(url: str, check: bool) -> Request:
        extra = auth if auth and scope.internal(url) else {}  # the site's password never goes to other sites
        return Request.from_url(url, headers={**headers, **extra} or None, user_data={"check": check})

    queue = MemoryQueue(request)
    # crawl.proxy_concurrency: Crawlee's pool can't change its limit mid-run, so a proxy that goes off later leaves
    # the crawl on this lower one (said in `proxy_down`)
    concurrency = settings.concurrency
    if proxies and not proxies.off:
        concurrency = min(concurrency, settings.proxy_concurrency)
    renderer = (
        Renderer(tabs=settings.render_tabs, wait_ms=settings.render_wait_ms, timeout_s=settings.timeout_s,
                 user_agent=user_agent, headers=settings.headers, browser=settings.render_browser,
                 viewport=settings.render_viewport, console=settings.render_console,
                 flatten_shadow_dom=settings.render_flatten_shadow_dom,
                 flatten_iframes=settings.render_flatten_iframes, images=settings.render_images,
                 screenshots=settings.render_screenshots, proxy=proxies.active if proxies else None, fingerprint=found,
                 allowed=robots.allowed if settings.robots == "respect" else None)
        if settings.render != "never" else None
    )  # fmt: skip
    auto = AutoRender(settings.render, settings.render_auto_sample)
    # a handler may first wait for a free browser tab: every tab busy with pages ahead of it
    render_wait_s = (settings.timeout_s + settings.render_wait_ms / 1000) * -(-concurrency // settings.render_tabs)
    crawler = HttpCrawler(
        http_client=client,
        storage_client=storage_client,
        request_manager=queue,
        configuration=config,
        event_manager=LocalEventManager(),
        concurrency_settings=ConcurrencySettings(
            min_concurrency=max(1, concurrency // 2),
            desired_concurrency=concurrency,
            max_concurrency=concurrency,
            max_tasks_per_minute=float("inf") if limiter is not None else requests_per_minute(settings, crawl_delay),
        ),
        max_requests_per_crawl=settings.max_urls,
        max_request_retries=1,
        # a proxy error is retried through another proxy of the list, and only that: the same one won't come back
        # to life in a second, a dead one is for the Breaker to spot (Crawlee's default is 10 rotations)
        max_session_rotations=len(proxies.urls) if proxies else 10,
        navigation_timeout=timedelta(seconds=settings.timeout_s),
        request_handler_timeout=timedelta(seconds=settings.timeout_s + 60 + (render_wait_s if renderer else 0)),
        ignore_http_error_status_codes=list(range(300, 600)),
        respect_robots_txt_file=False,  # RobotsGate, see the module docstring
        configure_logging=False,
        **({"proxy_configuration": proxies} if proxies else {}),
    )
    # every URL handed to the queue (mirrored in the `frontier` table); its depth is known before it's fetched
    depth_of: dict[str, int] = dict(resume.seen) if resume else {}
    parser = Parser(
        PageReader(scope, settings, collect, all_settings.rewrite, all_settings.custom), settings.parse_workers
    )
    response_ms: dict[str, int] = {}  # answered requests -> response time, until their handler stores it
    redirect_hops: dict[str, int] = {}  # redirect targets -> steps of the chain that led to them (max_redirects)
    retried: dict[str, int] = {}  # URLs asked again after a 5xx (crawl.retries_5xx), until they are stored
    adaptive_retried: dict[str, int] = {}  # URLs asked again once after adaptive hard backoff (429/502/503/504)
    adaptive_pause: dict[str, float] = {}  # backoff pause_s recorded for a URL in timed_crawl
    unanswered: dict[str, int] = {}  # URLs asked again after no response (crawl.retries_no_response)
    # Response time around the client's own request: Crawlee's navigation hooks cost ~15% of a big crawl.
    client_crawl = client.crawl
    # crawl.cookies = session: one cookie jar for the whole crawl, like a browser. Crawlee keeps cookies per session
    # of its pool, and requests get different sessions — so the client gets this one instead (the proxy was already
    # picked from Crawlee's session, rotation stays as it was); "none" — no session, no cookies.
    cookie_jar = Session() if settings.cookies == "session" else None

    # Requests through the proxy with no answer, every attempt (crawl.proxy_max_failures in a row: the Breaker's
    # check). Pages of proxy failures are held back until it's clear whose they were: the proxy works — they were the
    # sites' and are stored; it is dead — they stay in the queue, fetched again the new way or after `crawls resume`.
    breaker = Breaker(settings, client)
    proxy_stopped: str | None = None

    def store_held(held: list[tuple[Page, int, bool]]) -> None:
        for page, depth, _ in held:
            writer.add(page, depth=depth)

    # crawl.proxy_change_ip_urls: a blocked answer (403, 429…) gets the proxy a new IP and is asked again
    changer = ip_changer(settings, client, proxies, start_url)
    cookies_generation = 0

    async def new_browser_session() -> None:
        """A new IP: a fresh browser context, in the new IP's time zone (crawl.fingerprint_timezone = ip)."""
        assert renderer is not None  # noqa: S101 — called only with one
        if found and settings.fingerprint_timezone == "ip" and proxies:
            zone = await fingerprint.ip_timezone(client, await proxies.exit_proxy(), settings.timeout_s)
            if zone:
                renderer.context_options["timezone_id"] = zone
        await renderer.new_session()

    async def timed_crawl(request, *args, **kwargs):
        nonlocal cookie_jar, cookies_generation
        while True:
            if changer:
                await changer.idle()
                if cookies_generation != changer.generation:  # a new IP: a new visitor with the same fingerprint
                    cookies_generation = changer.generation
                    if cookie_jar is not None:
                        cookie_jar = Session()  # the old IP's cookies may be marked
                    if renderer:
                        await new_browser_session()
            generation = changer.generation if changer else 0
            kwargs["session"] = cookie_jar
            if limiter is not None:
                await limiter.acquire()
            sent = time.monotonic()
            result = await client_crawl(request, *args, **kwargs)
            elapsed_ms = round((time.monotonic() - sent) * 1000)
            response_ms[request.url] = elapsed_ms
            status = result.http_response.status_code
            if limiter is not None:
                retry_after = next(
                    (v for k, v in dict(result.http_response.headers).items() if k.lower() == "retry-after"), None
                )
                pause_s = limiter.record_response(status, elapsed_ms, retry_after)
                if pause_s is not None:
                    adaptive_pause[request.url] = pause_s
                    adaptive_rps.write_telemetry(storage.db_path(), writer.crawl_id, limiter.snapshot())
            if kwargs.get("proxy_info"):
                check_proxy_answer(status)
                store_held(breaker.answered(sent))
            if not (changer and kwargs.get("proxy_info") and changer.blocked(status)):
                if changer:
                    changer.answered(generation)
                return result
            if not await changer.change(generation):
                return result  # no new IP: the blocked answer is the page's

    client.crawl = timed_crawl  # ty: ignore[invalid-assignment]
    last_progress = time.monotonic()
    hsts_hosts: set[str] = set()  # hosts that answered over HTTPS with Strict-Transport-Security (respect_hsts)

    def hsts_upgrade(url: str) -> str | None:
        """The https:// URL a browser would go to instead of this http:// one, under a known HSTS policy."""
        parts = urlsplit(url)
        if not settings.respect_hsts or parts.scheme != "http" or parts.hostname not in hsts_hosts:
            return None
        return urlunsplit(parts._replace(scheme="https"))

    def write_failed() -> bool:
        """A batch couldn't be written: raised in some handler, Crawlee took it for that request's error and went on.
        Stop fetching — _run raises it after the crawler returns."""
        if writer.failed is None:
            return False
        crawler.stop(f"writing to the database failed: {writer.failed}")
        return True

    def progress() -> None:
        nonlocal last_progress
        if time.monotonic() - last_progress >= PROGRESS_EVERY_S:
            last_progress = time.monotonic()
            if limiter is not None:
                adaptive_rps.write_telemetry(storage.db_path(), writer.crawl_id, limiter.snapshot())
            if on_progress:
                on_progress(writer.count)

    # limits by depth, subdomain and path (crawl.max_urls_per_depth, max_urls_per_subdomain, path_limits): counts of
    # admitted URLs — as many entries as depths, hosts and patterns, whatever the size of the site
    path_limits = [(re.compile(pattern), limit) for pattern, limit in settings.path_limits]
    per_depth: dict[int, int] = {}
    per_host: dict[str, int] = {}
    per_path: dict[int, int] = {}

    def over_limits(url: str, depth: int, crawled: bool) -> bool:
        """Count a URL to crawl against the limits; True — one of them is full, leave it out."""
        if not crawled:
            return False
        host = urlsplit(url).netloc
        matched = [i for i, (pattern, _) in enumerate(path_limits) if pattern.search(url)]
        if settings.max_urls_per_depth is not None and per_depth.get(depth, 0) >= settings.max_urls_per_depth:
            return True
        if settings.max_urls_per_subdomain is not None and per_host.get(host, 0) >= settings.max_urls_per_subdomain:
            return True
        if any(per_path.get(i, 0) >= path_limits[i][1] for i in matched):
            return True
        per_depth[depth] = per_depth.get(depth, 0) + 1
        per_host[host] = per_host.get(host, 0) + 1
        for i in matched:
            per_path[i] = per_path.get(i, 0) + 1
        return False

    if resume:  # the limits count what the crawl already admitted
        for seen_url, seen_depth in resume.seen.items():
            if scope.crawlable(seen_url):
                over_limits(seen_url, seen_depth, True)

    async def admit(urls: list[str], depth: int, *, start: bool = False, resources: bool = False) -> None:
        """Enqueue the URLs that pass scope, limits and robots.txt; disallowed ones go to the report.

        The start URL is always crawled — it's what the user asked for; so is, in list mode, every step of
        a listed URL's redirects (to whatever host they lead). URLs to check (other sites,
        outside the start folder, and every resource: images, CSS, JS…) carry `user_data["check"]`:
        status and size only. robots.txt applies to all of them — a disallowed resource is what
        Screaming Frog calls a Blocked Resource.
        """
        if respider or (settings.max_depth is not None and depth > settings.max_depth):
            return

        def role(url: str) -> str | None:
            if start:
                return "crawl"
            found = scope.role(url)
            return "check" if resources and found else found

        roles = {u: role(u) for u in dict.fromkeys(urls) if u not in depth_of}
        new = [u for u, role in roles.items() if role]
        if settings.max_urls is not None:  # exact bound: Crawlee's own limit is overshot by requests in flight
            new = new[: max(0, settings.max_urls - len(depth_of))]
        upgraded: list[str] = []
        for url in new:
            check = roles[url] == "check"
            if not start and over_limits(url, depth, not check):
                continue
            depth_of[url] = depth
            if secure := hsts_upgrade(url):  # not fetched: recorded as the browser's own 307 to HTTPS
                writer.queued(url, depth, check)
                writer.add(_hsts_redirect(url, secure, scope), depth=depth)
                writer.add_links([link_row(url, secure, "redirect", scope.internal(secure))])
                upgraded.append(secure)
                continue
            if settings.robots == "respect" and not await robots.allowed(url):
                internal = scope.internal(url)
                if settings.robots_show_internal_blocked if internal else settings.robots_show_external_blocked:
                    writer.queued(url, depth, check)
                    writer.add(_blocked(url, robots, scope), depth=depth)  # never fetched, but part of the report
                continue
            writer.queued(url, depth, check)
            queue.push(url, check)
        if upgraded:
            await admit(upgraded, depth, resources=resources)

    @crawler.router.default_handler
    async def handle(ctx: HttpCrawlingContext) -> None:
        if write_failed():
            return
        response = ctx.http_response
        body = await response.read()
        check = bool(ctx.request.user_data.get("check"))
        pause_s = adaptive_pause.pop(ctx.request.url, None)
        if limiter is not None and pause_s is not None and adaptive_retried.get(ctx.request.url, 0) < 1:
            adaptive_retried[ctx.request.url] = 1
            response_ms.pop(ctx.request.url, None)
            queue.push_later(ctx.request.url, check, pause_s)
            return
        if response.status_code >= 500 and retried.get(ctx.request.url, 0) < settings.retries_5xx:
            retried[ctx.request.url] = retried.get(ctx.request.url, 0) + 1  # asked again later, nothing stored yet
            response_ms.pop(ctx.request.url, None)
            queue.push(ctx.request.url, check)
            return
        retried.pop(ctx.request.url, None)
        adaptive_retried.pop(ctx.request.url, None)
        unanswered.pop(ctx.request.url, None)
        if settings.max_page_size_kb is not None and len(body) > settings.max_page_size_kb * 1024:
            check = True  # too big to read: status, headers and size only
        headers = dict(response.headers)
        size = len(body)
        if _is_html(headers):  # stored and parsed as UTF-8, whatever the site's charset
            body = to_utf8(body, next((v for k, v in headers.items() if k.lower() == "content-type"), None))
        if ctx.request.url.startswith("https://") and any(k.lower() == "strict-transport-security" for k in headers):
            hsts_hosts.add(urlsplit(ctx.request.url).hostname or "")
        source, raw, js_redirect, result = body, None, None, None
        attempted = False
        if renderer and not check and response.status_code == 200 and _is_html(headers) and auto.wanted():
            attempted = True
            result = await renderer.render(ctx.request.url)
            if result is not None and not render.same_page(result.final_url, ctx.request.url):
                final = normalize_url(result.final_url)  # a script navigated away: a JavaScript redirect
                js_redirect = final if final.startswith(("http://", "https://")) else None
            elif result is not None:
                source, raw = result.html, body
        reading = await parser.read(ctx.request.url, response.status_code, headers, source, check=check, raw=raw,
                                    js_redirect=js_redirect,
                                    backgrounds=result.backgrounds if result and raw is not None else None)  # fmt: skip
        page = reading.page
        rendered = raw is not None if attempted else None
        if result is not None:
            _render_events(page, result)
            if result.screenshot and raw is not None:
                page.onpage["screenshot"] = await asyncio.to_thread(
                    _save_screenshot, writer.crawl_id, page.url, result.screenshot
                )
            if raw is not None:
                auto.seen(js_changed(page))
        page.bytes = size  # the response's size, not the rendered DOM's
        page.onpage["response_ms"] = response_ms.pop(ctx.request.url, None)
        if page.redirect_url and page.redirect_url != page.url:
            hops = redirect_hops.pop(page.url, 0) + 1
            if hops > settings.max_redirects:  # the chain is long enough: its next step is not fetched
                reading.follow = [url for url in reading.follow if url != page.redirect_url]
            elif page.redirect_url not in depth_of:
                redirect_hops[page.redirect_url] = hops
        if rendered is not None:
            page.onpage["rendered"] = rendered
        if settings.robots == "report" and not await robots.allowed(page.url):
            page.blocked = "robots_txt"  # fetched anyway, flagged as disallowed
        depth = depth_of.get(page.url, ctx.request.crawl_depth)
        writer.add(page, depth=depth, body=None if check else body, rendered=source if raw is not None else None)
        writer.add_links(reading.links)
        await admit(reading.follow, depth + 1, start=listed)
        await admit(reading.check, depth + 1, resources=True)
        progress()

    @crawler.error_handler
    async def attempt_failed(ctx, error: Exception) -> None:
        # An attempt Crawlee asks again — at the end of the queue: the Breaker counts it now, not after the last one.
        # The proxy's own refusal (a SessionError) Crawlee hands to `failed` as well, and that one counts it.
        if proxies and ctx.proxy_info and no_answer(error) and not isinstance(error, SessionError):
            await proxy_missed(proxies, ctx.request.url, ctx.proxy_info.url)

    @crawler.failed_request_handler
    async def failed(ctx, error: Exception) -> None:
        # No usable response even after the retry: timeout, refused/reset connection, bad TLS...
        if write_failed():
            return
        url = ctx.request.url
        response_ms.pop(url, None)
        adaptive_pause.pop(url, None)
        redirect_hops.pop(url, None)
        if limiter is not None:
            limiter.record_timeout()
        detail = error if str(error) or error.__cause__ is None else error.__cause__  # Crawlee's ProxyError is empty
        page = Page.no_response(url, f"{type(error).__name__}: {detail}"[:500])
        page.onpage = {"external": not scope.internal(url), "parsed": False}
        check = ctx.request.user_data.get("check", False)
        if proxies and ctx.proxy_info and no_answer(error):  # went through the proxy and got no answer
            await proxy_missed(proxies, url, ctx.proxy_info.url)
            if proxy_stopped:
                return  # stopping: it stays in the queue
            if proxies.replaced(ctx.proxy_info.url):  # sent before that proxy was dropped: again, the new way
                queue.push(url, check)
                return
            if proxy_failure(error):
                breaker.hold((page, depth_of.get(url, 0), check))
                return
            # a timeout, and the proxy isn't found dead: the site's, as without a proxy
        attempt = unanswered.get(url, 0) + 1
        if attempt <= settings.retries_no_response and not proxy_stopped:
            # A network hiccup (a lost packet, a server that came up a second late) would otherwise end a crawl at
            # its start page; the queue holds the crawl open until the URL is due again.
            unanswered[url] = attempt
            log.info("no response from %s (%s): again in %g s", url, why(error), settings.retry_pause_s * attempt)
            queue.push_later(url, check, settings.retry_pause_s * attempt)
            return
        unanswered.pop(url, None)
        writer.add(page, depth=depth_of.get(url, 0))
        progress()

    async def proxy_missed(proxies: Proxies, url: str, proxy: str) -> None:
        """An attempt at `url` through `proxy` got no answer: one more for the Breaker, and its verdict."""
        nonlocal proxy_stopped, proxy_down
        if proxy_stopped or proxies.replaced(proxy):
            return
        dead, held = await breaker.missed(url, proxy)
        if dead is None:
            store_held(held)
        elif not proxies.drop(dead, settings.proxy_fallback):
            proxy_stopped = dead
            crawler.stop(f"the proxy doesn't work: {dead}")
        else:
            if proxies.off:
                proxy_down = dead
                if concurrency < settings.concurrency:
                    proxy_down += f"; the crawl stays at {concurrency} requests at once (crawl.proxy_concurrency)"
            for page, _, check in held:
                queue.push(page.url, check)
            if renderer:
                await renderer.use_proxy(proxies.active)

    try:
        if resume and resume.seen:  # continue (or a list crawl's first run): the queue is whatever isn't done
            for url, depth, check in resume.pending:
                if settings.robots == "respect" and not await robots.allowed(url):  # a listed URL wasn't checked yet
                    writer.add(_blocked(url, robots, scope), depth=depth)
                    continue
                queue.push(url, check)
        else:
            await admit([start_url], 0, start=True)
            if all_settings.sitemaps.crawl and not listed:  # a fresh crawl: sitemaps first, their URLs one click away
                async for found in sitemaps.read(
                    start_url, all_settings.sitemaps, settings, writer, scope, proxies.active if proxies else None
                ):
                    if all_settings.sitemaps.follow:
                        await admit(found, 1)
        writer.flush()  # the start URL (and a robots verdict on it) is on disk before any fetching
        if not await queue.is_empty():
            async with renderer or contextlib.nullcontext():
                await crawler.run()
        if writer.failed is not None:
            raise writer.failed
        if proxy_stopped:
            raise ProxyUnavailable(proxy_stopped)
        store_held(breaker.release())  # the last ones before the queue ran out: not enough in a row to blame the proxy
        return proxy_down
    finally:
        if limiter is not None:
            adaptive_rps.write_telemetry(storage.db_path(), writer.crawl_id, limiter.snapshot())
        parser.close()
        await queue.drop()


class AutoRender:
    """crawl.render = auto: render the first `sample` HTML pages; if JavaScript changed none of them, stop."""

    def __init__(self, mode: str, sample: int) -> None:
        self.mode, self.sample, self.started, self.needed = mode, sample, 0, mode == "always"

    def wanted(self) -> bool:
        if self.needed or self.mode == "never":
            return self.needed
        self.started += 1
        return self.started <= self.sample

    def seen(self, changed: bool) -> None:
        if changed and not self.needed:
            log.info("render = auto: JavaScript changes pages, rendering the rest of the crawl")
            self.needed = True


def _save_screenshot(crawl_id: int, url: str, data: bytes) -> str:
    """A page's screenshot as a file named after its URL; returns the file's path."""
    folder = storage.screenshots_dir(crawl_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()[:20]}.jpg"
    path.write_bytes(data)
    return str(path)


def _render_events(page: Page, result: render.Rendered) -> None:
    """The browser's console messages and resources it couldn't load (counts on the page, rows in render_events), and
    the images it laid out (rendered_images)."""
    page.events = [(level, text, None) for level, text in result.console]
    page.events += [("blocked" if why == "robots.txt" else "failed", why, url) for url, why in result.resources]
    page.images = [(normalize_url(src), *sizes) for src, *sizes in result.images if src.startswith("http")]
    page.onpage |= {
        "js_errors": sum(level == "error" for level, _ in result.console),
        "js_warnings": sum(level == "warning" for level, _ in result.console),
        "blocked_resources": sum(why == "robots.txt" for _, why in result.resources),
    }


def _blocked(url: str, robots: RobotsGate, scope: Scope) -> Page:
    """A URL robots.txt closes: never fetched, stored with the rule that closed it."""
    page = Page.blocked_by_robots(url)
    page.onpage = {"external": not scope.internal(url), "blocked_rule": robots.rule(url)}
    return page


def _hsts_redirect(url: str, secure: str, scope: Scope) -> Page:
    page = Page(url=url, status_code=307, content_type=None, bytes=0, redirect_url=secure,
                error="HSTS Policy: не скачивался — браузер сам переходит на HTTPS")  # fmt: skip
    page.onpage = {"external": not scope.internal(url), "parsed": False}
    return page


def _is_html(headers: dict[str, str]) -> bool:
    content_type = next((v for k, v in headers.items() if k.lower() == "content-type"), "text/html")
    return "html" in content_type


def register_crawl(engine: sa.Engine, start_url: str, project: str, settings: Settings | None = None) -> int:
    """Record a new crawl with its settings; `run_crawl` does the work (now, or in a detached process)."""
    settings = settings or Settings()
    start_url = _validate_start_url(start_url)
    if settings.crawl.mode == "list":  # a profile in list mode with one URL: a list of one
        return register_list_crawl(engine, [start_url], project, settings)
    _ready(settings)
    return storage.start_crawl(engine, project, start_url, settings.model_dump(mode="json"))


def _ready(settings: Settings) -> None:
    """What a crawl needs, checked before it is registered: the proxy password and key, the browser for rendering."""
    proxy_urls(settings.crawl)
    change_ip_urls(settings.crawl)
    fingerprint.apply(settings.crawl)  # the file is there and readable
    site_auth_header(settings.crawl)  # the site's password, asked for before a crawl is registered
    http_client(settings.crawl)  # the curl client without its extra fails here, before a crawl is registered
    if settings.crawl.ca_bundle and not Path(settings.crawl.ca_bundle).is_file():
        raise InvalidArguments(f"crawl.ca_bundle: no file '{settings.crawl.ca_bundle}'.")
    if settings.crawl.render != "never":
        render.ensure_available()
        check_render_proxy(settings.crawl)
    if settings.collect.near_duplicates and importlib.util.find_spec("datasketch") is None:
        raise NearDuplicatesUnavailable
    if {"microdata", "rdfa"} & set(settings.collect.structured_data) and importlib.util.find_spec("extruct") is None:
        raise StructuredDataUnavailable
    if settings.sitemaps.crawl:
        sitemaps.ensure_available()
    if any(rule.kind == "xpath" for rule in settings.custom.extract) and importlib.util.find_spec("lxml") is None:
        raise XPathUnavailable


_URL_COLUMNS = ("url", "address", "loc", "адрес")


def _list_lines(text: str) -> list[str]:
    """The URL candidates of a list file, whatever its shape: an XML sitemap (urlset), CSV whose header names
    the URL column (url / address / loc — Screaming Frog's exports say Address), or one URL per line."""
    stripped = text.lstrip()
    if stripped.startswith("<"):
        from xml.etree import ElementTree as ET  # a local file the user chose: the stdlib parser is enough

        try:
            root = ET.fromstring(stripped)  # noqa: S314
        except ET.ParseError as exc:
            raise InvalidArguments(f"The list looks like XML but doesn't parse: {exc}.") from exc
        tag = root.tag.rsplit("}", 1)[-1]
        if tag == "sitemapindex":
            raise InvalidArguments(
                "The list is a sitemap index: give a sitemap with URLs (<urlset>), or crawl the site with "
                "--set sitemaps.crawl=true --set 'sitemaps.urls=[\"<index URL>\"]'."
            )
        return [(el.text or "").strip() for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "loc"]
    lines = stripped.splitlines()
    header = next((line for line in lines if line.strip()), "")
    delimiter = next((d for d in (",", ";", "\t") if d in header), None)
    names = [cell.strip().strip('"').lower() for cell in header.split(delimiter)] if delimiter else []
    column = next((names.index(n) for n in _URL_COLUMNS if n in names), None)
    if column is None:  # no header naming a URL column: one URL per line (a URL may have commas in it)
        return lines
    import csv

    return [row[column] for row in list(csv.reader(lines, delimiter=delimiter or ","))[1:] if len(row) > column]


def read_url_list(text: str) -> list[str]:
    """URLs of a list file — one per line (blank lines and `#` comments skipped), a CSV with a URL column, or an
    XML sitemap — duplicates dropped."""
    urls: dict[str, None] = {}
    bad: list[str] = []
    for number, line in enumerate(_list_lines(text.removeprefix("\ufeff")), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            urls[_validate_start_url(line)] = None
        except InvalidArguments:
            bad.append(f"{number}: {line[:100]}")
    if bad:
        raise InvalidArguments(f"Not absolute http(s) URLs in the list (line: text): {'; '.join(bad[:5])}"
                               + (f" and {len(bad) - 5} more" if len(bad) > 5 else ""))  # fmt: skip
    if not urls:
        raise InvalidArguments("The URL list is empty.")
    return list(urls)


def register_list_crawl(engine: sa.Engine, urls: list[str], project: str, settings: Settings | None = None) -> int:
    """Record a list-mode crawl: the listed URLs go straight into its queue (depth 0).

    From then on it is an ordinary crawl — `run_crawl`, `--detach` and resume take the queue from the
    database. Its "start URL" is the first listed one.
    """
    settings = (settings or Settings()).model_copy(deep=True)
    settings.crawl.mode = "list"
    urls = [_validate_start_url(url) for url in urls]
    _ready(settings)
    crawl_id = storage.start_crawl(engine, project, urls[0], settings.model_dump(mode="json"))
    storage.enqueue(engine, crawl_id, urls)
    return crawl_id


def run_crawl(
    engine: sa.Engine,
    crawl_id: int,
    *,
    on_progress: Callable[[int], None] | None = None,
    respider: bool = False,
    ask: Callable[[str], bool] | None = None,
) -> CrawlResult:
    """Crawl (or continue crawling) a registered crawl with its own settings, then run the checks.

    Continuing picks up the `frontier` a previous run left — after Ctrl-C, a crash or kill -9 — or a dead proxy.
    `ask` — a person to ask whether to go on without a dead proxy (see `open_proxies`).
    """
    row, snapshot = storage.get_crawl(engine, crawl_id)
    settings = Settings.model_validate(snapshot or {})
    resume = storage.load_frontier(engine, crawl_id)
    run_settings = settings
    if not respider and settings.crawl.max_urls is not None:
        stored = storage.progress(engine, crawl_id).pages
        if stored > 0:
            run_settings = settings.model_copy(deep=True)
            run_settings.crawl.max_urls = max(1, settings.crawl.max_urls - stored)
    writer = storage.PageWriter(engine, crawl_id, store_html=settings.crawl.store_html)
    storage.set_pid(engine, crawl_id, os.getpid())
    started = time.monotonic()
    status = "failed"
    proxy_down = None
    try:
        proxy_down = asyncio.run(_run(row.start_url, writer, run_settings, on_progress, resume, respider, ask))
        status = "finished"
    except KeyboardInterrupt, ProxyUnavailable:
        status = "interrupted"
        raise
    finally:
        writer.close()
        pages = storage.finish_crawl(engine, crawl_id, status)
        issues.analyze(engine, crawl_id, settings.thresholds)  # an interrupted crawl is still worth a report
    return CrawlResult(
        crawl_id, row.project, row.start_url, status, pages, round(time.monotonic() - started, 1), proxy_down
    )


def crawl_site(
    engine: sa.Engine,
    start_url: str,
    project: str,
    settings: Settings | None = None,
    *,
    on_progress: Callable[[int], None] | None = None,
) -> CrawlResult:
    """Crawl `start_url`'s site breadth-first, store every response under a new crawl, run the checks.

    The resolved settings are kept with the crawl (`spider crawls show`).
    """
    crawl_id = register_crawl(engine, start_url, project, settings)
    return run_crawl(engine, crawl_id, on_progress=on_progress)


def respider(
    engine: sa.Engine, crawl_id: int, urls: list[str], *, on_progress: Callable[[int], None] | None = None
) -> CrawlResult:
    """Re-spider selected URLs of a finished crawl: fetch them again, replace their rows and outgoing links, re-run
    the checks. Links they now have to URLs the crawl never saw are stored, not followed."""
    row, _ = storage.get_crawl(engine, crawl_id)
    if row.status == "running" and process_alive(storage.crawl_pid(engine, crawl_id)):
        raise InvalidArguments(f"Crawl #{crawl_id} is still running — see `spider status {crawl_id}`.")
    missing = storage.reset_for_respider(engine, crawl_id, [normalize_url(url) for url in urls])
    if missing:
        raise InvalidArguments(f"Not in crawl #{crawl_id}: {', '.join(missing[:5])} — re-spider re-fetches URLs the "
                               "crawl already has; crawl new ones with `spider crawl`.")  # fmt: skip
    return run_crawl(engine, crawl_id, on_progress=on_progress, respider=True)


def process_alive(pid: int | None) -> bool | None:
    """Is the process running? None when it can't be told (no pid, or Windows, where os.kill would kill)."""
    if pid is None or os.name == "nt":
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def ensure_resumable(
    engine: sa.Engine,
    crawl_id: int,
    *,
    max_urls: int | None = None,
    unlimited: bool = False,
) -> None:
    """A crawl can be continued unless it finished (without extending its limit) or its process is still at it."""
    if max_urls is not None and unlimited:
        raise InvalidArguments("Use either --max-urls or --unlimited, not both.")
    row, _ = storage.get_crawl(engine, crawl_id)
    if row.status == "running" and process_alive(storage.crawl_pid(engine, crawl_id)):
        raise InvalidArguments(f"Crawl #{crawl_id} is still running — see `spider status {crawl_id}`.")
    if row.status == "finished":
        if max_urls is None and not unlimited:
            raise InvalidArguments(
                f"Crawl #{crawl_id} has already finished — start a new one with `spider crawl` "
                "(or pass --max-urls / --unlimited to continue fetching pending URLs)."
            )
        prog = storage.progress(engine, crawl_id)
        if prog.pending == 0:
            raise InvalidArguments(f"Crawl #{crawl_id} has no pending URLs left in the queue.")
        if max_urls is not None and max_urls <= prog.pages:
            raise InvalidArguments(
                f"Crawl #{crawl_id} already has {prog.pages} pages; pass --max-urls > {prog.pages} or --unlimited."
            )


def apply_resume_limit(
    engine: sa.Engine,
    crawl_id: int,
    *,
    max_urls: int | None = None,
    unlimited: bool = False,
    adaptive_rps_flag: bool | None = None,
    assignments: list[str] | None = None,
) -> None:
    """Update saved crawl settings (e.g. `crawl.max_urls`, `crawl.adaptive_rps`, `--set ...`) on resume."""
    if max_urls is None and not unlimited and adaptive_rps_flag is None and not assignments:
        return
    _, snapshot = storage.get_crawl(engine, crawl_id)
    merged = Settings.model_validate(snapshot or {}).model_dump()
    if assignments:
        layer = settings_mod.set_layer(assignments)
        for section, values in layer.items():
            if isinstance(values, dict) and isinstance(merged.get(section), dict):
                merged[section].update(values)
    if adaptive_rps_flag is not None:
        merged["crawl"]["adaptive_rps"] = adaptive_rps_flag
    if unlimited:
        merged["crawl"]["max_urls"] = None
    elif max_urls is not None:
        merged["crawl"]["max_urls"] = max_urls
    validated = Settings.model_validate(merged)
    storage.update_crawl_settings(engine, crawl_id, validated.model_dump())


def detach(crawl_id: int) -> tuple[int, Path]:
    """Run a registered crawl in its own background process; returns its pid and log file."""
    log_path = storage.db_path().parent / "logs" / f"crawl-{crawl_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-m", "rb_spider", "--quiet", "crawls", "resume", str(crawl_id)]
    detached: dict = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
        if os.name == "nt"
        else {"start_new_session": True}
    )
    with log_path.open("ab") as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **detached)  # noqa: S603 — fixed argv
    return process.pid, log_path
