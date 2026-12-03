"""Проверка ограниченного набора страниц официального сайта по robots и условиям."""

import re
from urllib.parse import urldefrag, urlsplit
from urllib.robotparser import RobotFileParser

from leadhunter.discovery.detectors import inspect_html
from leadhunter.discovery.policy import SitePolicy, origin_of
from leadhunter.models import DetectionStatus, WebsiteCheck, utc_now
from leadhunter.utils.site_http import SiteAccessError, SiteFetcher, SiteResponse, normalize_site_url, redirect_url


class WebsiteChecker:
    """Условия → robots → до трёх страниц; никаких переходов в соцсети или отправки форм."""

    def __init__(self, policy: SitePolicy, fetcher: SiteFetcher, *, max_pages: int = 3):
        if not 1 <= max_pages <= 3:
            raise ValueError("На этапе C допускается 1–3 страницы на сайт")
        self.policy = policy
        self.fetcher = fetcher
        self.max_pages = max_pages
        self._robots: dict[str, tuple[RobotFileParser, float]] = {}
        self._robots_errors: dict[str, str] = {}
        self._robots_access: dict[str, list[dict]] = {}
        self._page_cache: dict[str, tuple[SiteResponse, list[str]]] = {}
        self._domain_pages: dict[str, set[str]] = {}
        self._site_errors: dict[str, str] = {}
        self._requests = 0

    def _fetch(self, url: str, size: int, delay: float = 0) -> SiteResponse:
        if self._requests >= 12:
            raise SiteAccessError("request_budget_exceeded")
        self._requests += 1
        return self.fetcher.fetch(url, size, delay=delay)

    def _robots_for(self, url: str, result: WebsiteCheck) -> tuple[RobotFileParser, float]:
        origin = origin_of(url)
        if origin in self._robots_errors:
            result.access.extend({**item, "cached_for_run": True} for item in self._robots_access.get(origin, []))
            raise SiteAccessError(self._robots_errors[origin])
        if origin in self._robots:
            result.access.extend({**item, "cached_for_run": True} for item in self._robots_access[origin])
            return self._robots[origin]
        robots_url = origin + "/robots.txt"
        original = robots_url
        records = []
        try:
            for attempt in range(3):
                response = self._fetch(robots_url, 512 * 1024)
                record = {"kind": "robots", "url": robots_url, "status": response.status, "checked_at": response.fetched_at}
                result.access.append(record)
                records.append(record)
                if response.status in {301, 302, 303, 307, 308}:
                    target = redirect_url(robots_url, response.headers.get("Location", ""))
                    if target is None:
                        raise SiteAccessError("unsafe_robots_redirect")
                    if attempt == 2 or target == robots_url or origin_of(target) != origin:
                        raise SiteAccessError("robots_redirect_rejected")
                    robots_url = target
                    continue
                parser = RobotFileParser(original)
                if response.status in {404, 410}:
                    parser.parse(["User-agent: *", "Allow: /"])
                elif response.status == 200:
                    text = response.body.decode("utf-8-sig", errors="replace")
                    if response.content_type not in {"text/plain", ""} or text.lstrip().startswith("<"):
                        raise SiteAccessError("invalid_robots")
                    parser.parse(text.splitlines())
                else:
                    raise SiteAccessError(f"robots_http_{response.status}")
                delay = max(self.fetcher.interval, parser.crawl_delay(self.fetcher.user_agent) or 0)
                # Роботы некоторых сайтов задают дробные Crawl-delay, которые stdlib не разбирает.
                if response.status == 200:
                    advertised = [float(value) for value in re.findall(r"^\s*crawl-delay\s*:\s*(\d+(?:\.\d+)?)\s*(?:#.*)?$", text, re.I | re.M)]
                    delay = max([delay, *advertised])
                rate = parser.request_rate(self.fetcher.user_agent)
                if rate and rate.requests > 0:
                    delay = max(delay, rate.seconds / rate.requests)
                if delay > 60:
                    raise SiteAccessError("robots_delay_too_long")
                self._robots[origin] = parser, delay
                self._robots_access[origin] = records
                return parser, delay
            raise SiteAccessError("robots_redirect_limit")
        except SiteAccessError as exc:
            self._robots_errors[origin] = str(exc)
            self._robots_access[origin] = records or [{"kind": "robots", "url": robots_url, "checked_at": utc_now(), "error": str(exc)}]
            raise

    def _page(self, url: str, result: WebsiteCheck) -> tuple[SiteResponse, list[str]]:
        original_origin = origin_of(url)
        if url in self._page_cache:
            entry = self.policy.review(url)
            if entry is None:
                raise SiteAccessError("terms_not_reviewed_or_not_official")
            result.access.append({"kind": "terms", **entry, "cached_for_run": True})
            self._robots_for(url, result)
            return self._page_cache[url]
        if original_origin in self._site_errors:
            raise SiteAccessError(self._site_errors[original_origin])
        domain_pages = self._domain_pages.setdefault(urlsplit(url).hostname, set())
        if url not in domain_pages and len(domain_pages) >= self.max_pages:
            raise SiteAccessError("domain_page_budget_exceeded")
        domain_pages.add(url)
        original_url = url
        visited = []
        for attempt in range(3):
            if url in visited:
                raise SiteAccessError("redirect_loop")
            visited.append(url)
            entry = self.policy.review(url)
            if entry is None:
                raise SiteAccessError("terms_not_reviewed_or_not_official")
            result.access.append({"kind": "terms", **entry})
            robots, delay = self._robots_for(url, result)
            if not robots.can_fetch(self.fetcher.user_agent, url):
                raise SiteAccessError("robots_disallowed")
            response = self._fetch(url, 1024 * 1024, delay)
            if response.status in {301, 302, 303, 307, 308}:
                target = redirect_url(url, response.headers.get("Location", ""))
                if attempt == 2 or not target or origin_of(target) != original_origin:
                    raise SiteAccessError("page_redirect_rejected")
                url = target
                continue
            if response.status != 200:
                raise SiteAccessError(f"page_http_{response.status}")
            if response.content_type not in {"text/html", "application/xhtml+xml"}:
                raise SiteAccessError("non_html_page")
            self._page_cache[original_url] = response, visited
            return response, visited
        raise SiteAccessError("page_redirect_limit")

    def check(self, business: dict) -> WebsiteCheck:
        """Вернуть отдельное наблюдение, включая причины неизвестности и отмену."""
        raw = business.get("website")
        result = WebsiteCheck(business_id=business["id"], website_url=raw)
        if not raw:
            result.outcome, result.error = "no_website", "no_website"
            return result
        url = normalize_site_url(raw)
        if url is None:
            result.outcome, result.error = "blocked", "unsafe_url"
            return result
        result.website_url = url
        if self.policy.review(url) is None:
            result.outcome, result.error = "policy_unknown", "terms_not_reviewed_or_not_official"
            return result
        self._requests = 0
        planned = [urldefrag(url)[0]]
        seen: set[str] = set()
        complete = True
        try:
            for page_url in planned:
                if page_url in seen:
                    continue
                try:
                    response, redirects = self._page(page_url, result)
                    seen.update(redirects)
                    seen.add(response.url)
                    page_time = response.fetched_at
                    evidence, links, unavailable = inspect_html(response.body, response.url, page_time)
                    result.pages.append({"url": response.url, "requested_url": page_url, "checked_at": page_time, "status": response.status, "outcome": "unavailable" if unavailable else "checked"})
                    if unavailable:
                        raise SiteAccessError("captcha_or_javascript_required")
                    result.evidence.extend(evidence)
                    if page_url == planned[0]:
                        planned.extend(link for link in links if link not in planned and link not in seen)
                        del planned[self.max_pages:]
                except SiteAccessError as exc:
                    complete = False
                    result.pages.append({"url": page_url, "checked_at": utc_now(), "outcome": "unknown", "error": str(exc)})
                    result.error = str(exc)
                    self._site_errors[origin_of(page_url)] = str(exc)
                    for proof in result.evidence:
                        if proof["kind"] == "online_booking" and normalize_site_url(proof["target_url"]) == page_url:
                            proof.update(kind="ambiguous_booking", rule="booking_target_unavailable")
                    # При отказе/перегрузке нельзя продолжать нагрузку на этот сайт.
                    break
        except KeyboardInterrupt:
            complete = False
            result.outcome, result.error = "interrupted", "interrupted_by_user"
        result.complete = complete
        if result.outcome != "interrupted":
            result.outcome = "complete" if complete else "partial"
        kinds = {item["kind"] for item in result.evidence}
        for field, positive, ambiguous in (
            ("bot_status", "telegram_bot", "ambiguous_bot"),
            ("booking_status", "online_booking", "ambiguous_booking"),
        ):
            status = DetectionStatus.DETECTED if positive in kinds else (
                DetectionStatus.NOT_DETECTED if complete and ambiguous not in kinds else DetectionStatus.UNKNOWN
            )
            setattr(result, field, status.value)
        if complete and ("ambiguous_bot" in kinds or "ambiguous_booking" in kinds):
            result.error = "ambiguous_evidence_requires_review"
        return result
