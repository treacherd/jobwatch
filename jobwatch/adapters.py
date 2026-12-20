"""One adapter per hiring platform.

Each platform has a public, no-login feed of a company's open jobs. An adapter
turns that feed into a list of Listing records in one common shape, and can
fetch the full description of a single advert when needed.

All network access goes through http_get/http_post, which space requests out
per host so the monitor stays polite and avoids rate limits.
"""
from __future__ import annotations

import html
import http.client
import json
import os
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import quote, urlparse

USER_AGENT = "jobwatch/0.1 (personal job-market research)"
TIMEOUT = 30
# Minimum seconds between requests to the same host. Workable blocks
# bursts (seen after ~60 quick calls), so it gets a longer gap. Adzuna's
# free key has per-minute limits it doesn't publish; 3 s keeps under 20 a minute.
# Network Scientific's robots.txt asks for 300 s (Crawl-delay: 300).
# jobs.thermofisher.com drops connections when requests come 0.5 s apart
# ("EOF occurred in violation of protocol") but answers every time at 4 s
# (tested 2026-12-02).
# The other careers sites get 2 s: since 2026-12-03 every new advert's page is
# opened there (sources with locations = "all"), a few hundred a day, and these
# sites are now the only route to those companies, so they must not be pushed
# into blocking us as Workday did.
HOST_DELAY = {"apply.workable.com": 2.0, "api.adzuna.com": 3.0,
              "www.networkscientificrecruitment.com": 300.0,
              "jobs.thermofisher.com": 4.0,
              "careers.astrazeneca.com": 2.0, "careers.unilever.com": 2.0,
              "jobs.gsk.com": 2.0, "careers.roche.com": 2.0, "jobs.sanofi.com": 2.0,
              "www.novartis.com": 2.0, "jobs.danaher.com": 2.0,
              "www.jobs.ac.uk": 2.0}
DEFAULT_DELAY = 0.5

_last_request: dict[str, float] = {}


MACOS_ROOTS = "/System/Library/Keychains/SystemRootCertificates.keychain"


def _ssl_context() -> ssl.SSLContext:
    """Certificate checking always stays on. Python from the python.org macOS
    installer starts with no trusted certificates, so fall back to the
    system's own list if Python's is empty.

    On macOS, also trust the operating system's own root certificates.
    /etc/ssl/cert.pem lags behind them: on 2026-12-02 it lacked the Sectigo
    root that careers.astrazeneca.com needs, which macOS has."""
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca", 0) == 0:
        for path in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.exists(path):
                ctx.load_verify_locations(cafile=path)
                break
    if os.path.exists(MACOS_ROOTS):
        try:
            pem = subprocess.run(["security", "find-certificate", "-a", "-p", MACOS_ROOTS],
                                 capture_output=True, text=True, timeout=30, check=True).stdout
            ctx.load_verify_locations(cadata=pem)
        except (OSError, subprocess.SubprocessError, ssl.SSLError):
            pass   # keep the list we already have
    return ctx


SSL_CONTEXT = _ssl_context()


class FetchError(Exception):
    """A request that still failed after its retries. status is the HTTP
    code if the server answered (404 or 410 means the page is gone), or
    None if it never did (timeout, dropped connection)."""
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class Listing:
    ext_id: str                 # the platform's own ID for the advert
    title: str
    location: str
    url: str
    posted: str | None = None   # ISO date if known
    department: str | None = None
    employment_type: str | None = None
    description: str | None = None   # plain text, if the list feed includes it
    compensation: str | None = None
    company: str | None = None  # only needed for aggregators like Adzuna
    raw: dict = field(default_factory=dict)


# ---------------------------------------------------------------- helpers

def _wait(url: str) -> None:
    host = urlparse(url).netloc
    gap = HOST_DELAY.get(host, DEFAULT_DELAY)
    elapsed = time.monotonic() - _last_request.get(host, 0)
    if elapsed < gap:
        time.sleep(gap - elapsed)
    _last_request[host] = time.monotonic()


def _ascii_url(url: str) -> str:
    """Percent-encode letters outside plain ASCII, as a browser does
    (Thermo Fisher's advert URLs contain German, Japanese, Lithuanian...
    titles). Existing %xx escapes and URL punctuation are left alone."""
    from urllib.parse import quote
    return url if url.isascii() else quote(url, safe=":/?#[]@!$&'()*+,;=%~")


def _request(url: str, data: bytes | None = None, headers: dict | None = None) -> bytes:
    url = _ascii_url(url)
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, application/xml, */*"}
    hdrs.update(headers or {})
    last_err, status = None, None
    for attempt in range(3):
        _wait(url)
        req = urllib.request.Request(url, data=data, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=SSL_CONTEXT) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last_err, status = f"HTTP {e.code}", e.code
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(5 * (attempt + 1))
                continue
            break
        # OSError covers timeouts, resets and SSL errors raised while reading
        # the body; HTTPException covers a body cut off part way
        # (IncompleteRead, seen on jobs.thermofisher.com). Uncaught, these
        # failed the whole source instead of being retried.
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", e)
            last_err, status = str(reason) or type(e).__name__, None
            if isinstance(reason, ssl.SSLCertVerificationError):
                break   # a certificate problem won't fix itself on retry
            # Other SSL errors are worth retrying: jobs.thermofisher.com
            # sometimes drops the connection mid-handshake ("EOF occurred in
            # violation of protocol") and answers normally a moment later.
            time.sleep(5 * (attempt + 1))
    raise FetchError(f"{last_err} for {url}", status)


def http_get_json(url: str):
    return json.loads(_request(url))


def http_post_json(url: str, payload: dict):
    body = json.dumps(payload).encode()
    return json.loads(_request(url, body, {"Content-Type": "application/json"}))


class _TextExtractor(HTMLParser):
    BREAKS = {"p", "br", "li", "div", "h1", "h2", "h3", "h4", "h5", "tr", "ul", "ol"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BREAKS:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(s: str | None) -> str | None:
    if not s:
        return None
    p = _TextExtractor()
    p.feed(html.unescape(s) if "&lt;" in s else s)
    text = "".join(p.parts)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def _iso_from_ms(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return None


def _iso_date(s) -> str | None:
    return s[:10] if isinstance(s, str) and len(s) >= 10 else None


def _join(*parts) -> str:
    seen, out = set(), []
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return " | ".join(out)


def _place(*parts) -> str:
    """One location from its parts (city, region, country), joined with ", ".
    The parts must stay together: given to _join as separate locations, a bare
    "Cambridge" or "Manchester" looks British even when the country is the US.
    A part that repeats one already included is skipped."""
    seen, out = set(), []
    for p in parts:
        p = str(p).strip() if p else ""
        if p and p.lower() not in seen:
            out.append(p)
            seen.update(s.strip().lower() for s in p.split(","))
    return ", ".join(out)


# ---------------------------------------------------------------- Greenhouse

def greenhouse_list(slug: str) -> list[Listing]:
    j = http_get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    out = []
    for x in j.get("jobs", []):
        offices = [o.get("name") for o in x.get("offices", []) or []]
        out.append(Listing(
            ext_id=str(x["id"]),
            title=x.get("title", ""),
            location=_join((x.get("location") or {}).get("name"), *offices),
            url=x.get("absolute_url", ""),
            posted=_iso_date(x.get("first_published") or x.get("updated_at")),
            department=", ".join(d.get("name", "") for d in x.get("departments", []) or []) or None,
            raw=x,
        ))
    return out


def greenhouse_detail(slug: str, job: Listing) -> tuple[str | None, str | None]:
    x = http_get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job.ext_id}")
    return html_to_text(x.get("content")), None


# ---------------------------------------------------------------- Lever

def lever_list(slug: str) -> list[Listing]:
    j = None
    for host in ("api.lever.co", "api.eu.lever.co"):
        try:
            j = http_get_json(f"https://{host}/v0/postings/{slug}?mode=json")
            if isinstance(j, list):
                break
        except FetchError:
            continue
    if not isinstance(j, list):
        raise FetchError(f"no Lever board for {slug}")
    out = []
    for x in j:
        c = x.get("categories", {}) or {}
        lists = "\n\n".join(f"{l.get('text','')}\n{html_to_text(l.get('content')) or ''}" for l in x.get("lists", []) or [])
        desc = "\n\n".join(filter(None, [x.get("descriptionPlain"), lists, x.get("additionalPlain")]))
        sal = x.get("salaryRange") or {}
        # "country" belongs to the main location, so it is attached to that one.
        main = c.get("location")
        others = [l for l in c.get("allLocations") or [] if l != main]
        out.append(Listing(
            ext_id=x["id"],
            title=x.get("text", ""),
            location=_join(_place(main, (x.get("country") or "").upper()), *others),
            url=x.get("hostedUrl", ""),
            posted=_iso_from_ms(x.get("createdAt")),
            department=c.get("team"),
            employment_type=c.get("commitment"),
            description=desc or None,
            compensation=f"{sal.get('min')}-{sal.get('max')} {sal.get('currency','')} {sal.get('interval','')}".strip() if sal else None,
            raw=x,
        ))
    return out


# ---------------------------------------------------------------- Ashby

def ashby_list(slug: str) -> list[Listing]:
    j = http_get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
    out = []
    for x in j.get("jobs", []):
        addr = ((x.get("address") or {}).get("postalAddress") or {})
        # The postal address is the main location's, so it is attached to that one.
        main = _place(x.get("location"), addr.get("addressLocality"),
                      addr.get("addressRegion"), addr.get("addressCountry"))
        locs = [main] + [s.get("location") for s in x.get("secondaryLocations", []) or []]
        comp = (x.get("compensation") or {}).get("compensationTierSummary")
        # Ashby sends the advert text twice, as HTML and as plain text. Only the
        # plain text is used, so the HTML copy isn't saved when plain text exists
        # (about half of each record; dropped from older records on 2026-12-04).
        raw = {k: v for k, v in x.items() if k != "descriptionHtml"} if x.get("descriptionPlain") else x
        out.append(Listing(
            ext_id=x["id"],
            title=x.get("title", ""),
            location=_join(*locs, "Remote" if x.get("isRemote") else None),
            url=x.get("jobUrl", ""),
            posted=_iso_date(x.get("publishedAt")),
            department=x.get("department") or x.get("team"),
            employment_type=x.get("employmentType"),
            description=x.get("descriptionPlain") or html_to_text(x.get("descriptionHtml")),
            compensation=comp,
            raw=raw,
        ))
    return out


# ---------------------------------------------------------------- Workable

def workable_list(slug: str) -> list[Listing]:
    j = http_get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    out = []
    for x in j.get("jobs", []):
        locs = [_place(x.get("city"), x.get("state"), x.get("country"))]
        for l in x.get("locations", []) or []:
            locs.append(_place(l.get("city"), l.get("region"), l.get("country")))
        out.append(Listing(
            ext_id=x.get("shortcode") or x.get("code") or x.get("url"),
            title=x.get("title", ""),
            location=_join(*locs, "Remote" if x.get("telecommuting") else None),
            url=x.get("url") or x.get("shortlink") or "",
            posted=_iso_date(x.get("published_on") or x.get("created_at")),
            department=x.get("department"),
            employment_type=x.get("employment_type"),
            raw=x,
        ))
    return out


def workable_detail(slug: str, job: Listing) -> tuple[str | None, str | None]:
    x = http_get_json(f"https://apply.workable.com/api/v2/accounts/{slug}/jobs/{job.ext_id}")
    parts = [html_to_text(x.get(k)) for k in ("description", "requirements", "benefits")]
    return "\n\n".join(p for p in parts if p) or None, None


# ---------------------------------------------------------------- SmartRecruiters

# A slug may carry a filter after "?", e.g. "Eurofins?country=gb", for very
# large employers where only one country matters. It is passed to the API.

def smartrecruiters_list(slug: str) -> list[Listing]:
    slug, _, query = slug.partition("?")
    extra = f"&{query}" if query else ""
    out, offset, total = [], 0, None
    while True:
        j = http_get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}{extra}")
        total = j.get("totalFound", 0) if total is None else total
        for x in j.get("content", []):
            l = x.get("location", {}) or {}
            out.append(Listing(
                ext_id=str(x["id"]),
                title=x.get("name", ""),
                location=_join(l.get("fullLocation") or _place(
                                   l.get("city"), l.get("region"), (l.get("country") or "").upper()),
                               "Remote" if l.get("remote") else None),
                url=f"https://jobs.smartrecruiters.com/{slug}/{x['id']}",
                posted=_iso_date(x.get("releasedDate")),
                department=(x.get("department") or {}).get("label"),
                employment_type=(x.get("typeOfEmployment") or {}).get("label"),
                raw=x,
            ))
        offset += 100
        if offset >= total or offset >= 3000 or not j.get("content"):
            break
    return out


def smartrecruiters_detail(slug: str, job: Listing) -> tuple[str | None, str | None]:
    slug = slug.partition("?")[0]
    x = http_get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{job.ext_id}")
    sec = ((x.get("jobAd") or {}).get("sections") or {})
    parts = [html_to_text((sec.get(k) or {}).get("text"))
             for k in ("jobDescription", "qualifications", "additionalInformation")]
    return "\n\n".join(p for p in parts if p) or None, None


# ---------------------------------------------------------------- Personio

def personio_list(slug: str) -> list[Listing]:
    for tld in ("de", "com"):
        base = f"https://{slug}.jobs.personio.{tld}"
        try:
            body = _request(f"{base}/xml")
        except FetchError:
            continue
        if b"<workzag-jobs" not in body:
            continue
        root = ET.fromstring(body)
        out = []
        for p in root.findall("position"):
            offices = [p.findtext("office")] + [o.text for o in p.findall("additionalOffices/office")]
            desc = "\n\n".join(
                f"{d.findtext('name') or ''}\n{html_to_text(d.findtext('value')) or ''}"
                for d in p.findall("jobDescriptions/jobDescription")
            )
            pid = p.findtext("id")
            out.append(Listing(
                ext_id=pid,
                title=p.findtext("name") or "",
                location=_join(*offices),
                url=f"{base}/job/{pid}",
                posted=_iso_date(p.findtext("createdAt")),
                department=p.findtext("department"),
                employment_type=_join(p.findtext("employmentType"), p.findtext("schedule")) or None,
                description=desc.strip() or None,
                raw={c.tag: c.text for c in p if len(c) == 0},
            ))
        return out
    raise FetchError(f"no Personio board for {slug}")


# ---------------------------------------------------------------- Teamtailor

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def teamtailor_list(slug: str) -> list[Listing]:
    # A slug containing a dot is a custom careers domain.
    base = f"https://{slug}" if "." in slug else f"https://{slug}.teamtailor.com"
    root = ET.fromstring(_request(f"{base}/jobs.rss"))
    out = []
    for item in root.iter("item"):
        fields, locs = {}, []
        for el in item.iter():
            name = _local(el.tag)
            if name in ("city", "country", "name") and el.text:
                locs.append(el.text.strip())
            elif len(el) == 0 and el.text and name not in fields:
                fields[name] = el.text.strip()
        pub = fields.get("pubDate")
        try:
            posted = datetime.strptime(pub[:25].strip(), "%a, %d %b %Y %H:%M:%S").date().isoformat() if pub else None
        except ValueError:
            posted = None
        out.append(Listing(
            ext_id=fields.get("guid") or fields.get("link", ""),
            title=fields.get("title", ""),
            location=_join(*locs),
            url=fields.get("link", ""),
            posted=posted,
            description=html_to_text(fields.get("description")),
            raw=fields,
        ))
    return out


# ---------------------------------------------------------------- Workday

def _workday_parts(slug: str):
    tenant, wd, site = slug.split("/")
    return f"https://{tenant}.{wd}.myworkdayjobs.com", tenant, site


def _workday_posted(text: str | None) -> str | None:
    """Turn 'Posted 3 Days Ago' into an approximate ISO date."""
    if not text:
        return None
    today = datetime.now(timezone.utc).date()
    t = text.lower()
    if "today" in t:
        return today.isoformat()
    if "yesterday" in t:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+?\s+days?", t)
    if m and "+" not in t:
        return (today - timedelta(days=int(m.group(1)))).isoformat()
    return None   # "30+ Days Ago" is too vague to date


def workday_list(slug: str, search: list[str] | None = None) -> list[Listing]:
    host, tenant, site = _workday_parts(slug)
    api = f"{host}/wday/cxs/{tenant}/{site}/jobs"
    found: dict[str, Listing] = {}
    for term in (search or [""]):
        offset, total = 0, None
        while True:
            j = http_post_json(api, {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": term})
            if total is None:
                total = j.get("total", 0)  # only reliable on the first page
            posts = j.get("jobPostings", []) or []
            for x in posts:
                path = x.get("externalPath")
                if not path or path in found:
                    continue
                found[path] = Listing(
                    ext_id=path,
                    title=x.get("title", ""),
                    location=x.get("locationsText", "") or "",
                    url=f"{host}/{site}{path}",
                    posted=_workday_posted(x.get("postedOn")),
                    raw=x,
                )
            offset += 20
            if not posts or offset >= total or offset >= 4000:
                break
    return list(found.values())


def workday_detail(slug: str, job: Listing) -> tuple[str | None, str | None]:
    """Returns (description, full location). Workday lists can hide places
    behind '2 Locations', so the detail call also fills in the location."""
    host, tenant, site = _workday_parts(slug)
    j = http_get_json(f"{host}/wday/cxs/{tenant}/{site}{job.ext_id}")
    info = j.get("jobPostingInfo", {}) or {}
    loc = _join(info.get("location"), *(info.get("additionalLocations") or []),
                (info.get("country") or {}).get("descriptor"))
    if info.get("startDate"):
        job.posted = _iso_date(info["startDate"])
    if info.get("timeType"):
        job.employment_type = info["timeType"]
    return html_to_text(info.get("jobDescription")), loc or None


# ---------------------------------------------------------------- iCIMS
# Public job search pages, server-rendered HTML (no JSON feed). The slug is the
# portal name, e.g. "internationalcareers-waters" for
# https://internationalcareers-waters.icims.com. Hub portals such as
# worldwidecareers-bruker link out to the company's other portals, so the
# ext_id includes the portal: "uscareers-bruker/20037".

def _strip_tags(s: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())


def _get_html(url: str) -> str:
    return _request(url, headers={"Accept": "text/html,application/xhtml+xml,*/*"}).decode("utf-8", "replace")


def _icims_fields(card: str) -> dict[str, str]:
    """Collect the labelled fields of one result row. iCIMS uses two layouts:
    header spans (<span class="field-label">Job Locations</span><span>...)
    and a <dt>label</dt><dd>value</dd> list."""
    fields = {}
    for label, value in re.findall(
            r'field-label">([^<]+)</span>\s*<span[^>]*>(.*?)</span>', card, re.S):
        fields[label.strip()] = _strip_tags(value)
    for label, value in re.findall(r"<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", card, re.S):
        fields[_strip_tags(label)] = _strip_tags(value)
    return fields


def icims_list(slug: str) -> list[Listing]:
    base = f"https://{slug}.icims.com"
    found: dict[str, Listing] = {}
    page, pages = 0, 1
    while page < pages and page < 60:   # 60 pages x 20 = 1200 adverts at most
        text = _get_html(f"{base}/jobs/search?ss=1&in_iframe=1&pr={page}")
        m = re.search(r"Page \d+ of (\d+)", text)
        if m:
            pages = int(m.group(1))
        cards = text.split('class="iCIMS_JobCardItem"')[1:]
        if not cards:
            break
        for card in cards:
            a = re.search(r'href="(https?://([\w-]+)\.icims\.com/jobs/(\d+)/[^"?]*)', card)
            h = re.search(r"<h3[^>]*>(.*?)</h3>", card, re.S)
            if not a or not h:
                continue
            url, portal, num = html.unescape(a.group(1)), a.group(2), a.group(3)
            ext_id = f"{portal}/{num}"
            if ext_id in found:
                continue
            f = _icims_fields(card)
            places = []
            for key in ("Job Locations", "Additional Locations"):
                places += [p.strip() for p in f.get(key, "").split("|") if p.strip()]
            country = next((v for k, v in f.items() if "Country" in k and v), None)
            if country:
                places.append(country)
            posted = None
            pd = re.search(r'Posted Date</span>\s*<span title="(\d+)/(\d+)/(\d{4})', card)
            if pd:
                posted = f"{pd.group(3)}-{int(pd.group(1)):02d}-{int(pd.group(2)):02d}"
            found[ext_id] = Listing(
                ext_id=ext_id,
                title=_strip_tags(h.group(1)),
                location=" | ".join(dict.fromkeys(places)),
                url=url,
                posted=posted,
                department=f.get("Job Family") or f.get("Job Function") or f.get("Category"),
                employment_type=_join(f.get("Full Time/Part Time"), f.get("Type")) or None,
                raw={"portal": portal, "fields": f},
            )
        page += 1
    return list(found.values())


def icims_detail(slug: str, job: Listing) -> tuple[str | None, str | None]:
    text = _get_html(job.url + "?in_iframe=1")
    i = text.find("iCIMS_JobContent")
    if i < 0:
        return None, None
    body = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", text[i:])
    return html_to_text("<div " + body)[:20000], None


# ---------------------------------------------------------------- Breezy HR
# https://<slug>.breezy.hr/json lists every published position.

def _name(v):
    """Breezy fields are sometimes text, sometimes {"name": ...}."""
    return v.get("name") if isinstance(v, dict) else v


def breezy_list(slug: str) -> list[Listing]:
    # Field layout not yet checked against a live advert (CatSci had none on
    # 2026-11-10), so every field is read defensively.
    out = []
    for x in http_get_json(f"https://{slug}.breezy.hr/json") or []:
        loc = x.get("location") or {}
        if not isinstance(loc, dict):
            loc = {"name": str(loc)}
        place = _join(_place(_name(loc.get("name")), _name(loc.get("city")), _name(loc.get("country"))),
                      "Remote" if loc.get("is_remote") else None)
        out.append(Listing(
            ext_id=str(x.get("id") or x.get("friendly_id") or x.get("url")),
            title=x.get("name", ""),
            location=place,
            url=x.get("url", ""),
            posted=_iso_date(x.get("published_date")),
            department=_name(x.get("department")),
            employment_type=_name(x.get("type")),
            compensation=_name(x.get("salary")) or None,
            raw=x,
        ))
    return out


# ---------------------------------------------------------------- Pinpoint
# https://<slug>.pinpointhq.com/postings.json includes the full advert text.

def pinpoint_list(slug: str) -> list[Listing]:
    out = []
    for x in (http_get_json(f"https://{slug}.pinpointhq.com/postings.json") or {}).get("data", []):
        loc = x.get("location") or {}
        place = _join(_place(loc.get("city"), loc.get("province"), loc.get("name")),
                      x.get("workplace_type_text"))
        parts = [x.get(k) for k in ("description", "key_responsibilities",
                                    "skills_knowledge_expertise", "benefits")]
        pay = None
        if x.get("compensation_visible") and (x.get("compensation_minimum") or x.get("compensation_maximum")):
            pay = (f"{x.get('compensation_minimum') or '?'}-{x.get('compensation_maximum') or '?'} "
                   f"{x.get('compensation_currency') or ''} {x.get('compensation_frequency') or ''}").strip()
        out.append(Listing(
            ext_id=str(x.get("id")),
            title=x.get("title", ""),
            location=place,
            url=x.get("url", ""),
            department=((x.get("job") or {}).get("department") or {}).get("name"),
            employment_type=x.get("employment_type_text"),
            description=html_to_text("\n".join(p for p in parts if p)),
            compensation=pay,
            raw=x,
        ))
    return out


# ---------------------------------------------------------------- careers page
# For companies with no hiring platform feed: read their own careers page.
# The slug is the page URL; the source entry in sources.toml says how to find
# the adverts on it:
#   link        regex: hrefs that are job adverts (optional if section is set)
#   id          regex with one group: the advert's ID within the href (optional;
#               the full URL is used otherwise)
#   section     [start, end] text markers: only look between them. If the start
#               marker is missing the page has changed, and that is an error,
#               not "no jobs".
#   title_strip regex removed from link text (e.g. a "View role" button label)
#   location    where the jobs are, if the page doesn't say per advert
#   title_location  regex with one group: a location written in the title,
#               e.g. '\(([^)]*?) based\)' for "Engineer (Brazil based)". Used
#               instead of `location` when it matches.
# Card mode, for pages where each advert is a block whose link text is just
# "Apply" and the real title sits elsewhere in the block:
#   card        text that starts each advert block
#   card_title  regex with one group: the title inside a block
#   card_location  regex with one group: the location inside a block (optional)

class _LinkExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.headings: list[str] = []
        self._href, self._buf, self._h = None, [], None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._buf = dict(attrs).get("href"), []
        elif tag in ("h2", "h3", "h4"):
            self._h = []

    def handle_data(self, data):
        if self._href is not None:
            self._buf.append(data)
        if self._h is not None:
            self._h.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(" ".join(self._buf).split())))
            self._href = None
        elif tag in ("h2", "h3", "h4") and self._h is not None:
            t = " ".join(" ".join(self._h).split())
            if t:
                self.headings.append(t)
            self._h = None


def page_list(url: str, src: dict) -> list[Listing]:
    from urllib.parse import urljoin
    text = _get_html(url)
    section = src.get("section")
    if section:
        start = text.find(section[0])
        if start < 0:
            raise FetchError(f"section marker {section[0]!r} not found; the page layout has changed")
        end = text.find(section[1], start) if len(section) > 1 else -1
        text = text[start:end if end > 0 else None]
    link_rx = re.compile(src["link"]) if src.get("link") else None
    id_rx = re.compile(src["id"]) if src.get("id") else None
    strip_rx = re.compile(src["title_strip"]) if src.get("title_strip") else None
    location = src.get("location", "")

    found: dict[str, Listing] = {}
    if src.get("card"):
        title_rx = re.compile(src["card_title"], re.S)
        loc_rx = re.compile(src["card_location"], re.S) if src.get("card_location") else None
        for block in text.split(src["card"])[1:]:
            t = title_rx.search(block)
            hrefs = [h for h in re.findall(r'href="([^"]+)"', block)
                     if not link_rx or link_rx.search(html.unescape(h))]
            if not t or (link_rx and not hrefs):   # no advert link: not a job card
                continue
            title = _strip_tags(t.group(1))
            full = urljoin(url, html.unescape(hrefs[0])) if hrefs else url
            m = id_rx.search(full) if id_rx else None
            ext_id = m.group(1) if m else (full if hrefs else title)
            lm = loc_rx.search(block) if loc_rx else None
            loc = _strip_tags(lm.group(1)) if lm else ""
            loc = " | ".join(x for x in (loc, location) if x)
            found.setdefault(ext_id, Listing(ext_id=ext_id, title=title, location=loc, url=full,
                                             raw={"title": title, "location": loc}))
        return list(found.values())

    p = _LinkExtractor()
    p.feed(text)
    for href, title in p.links:
        if not href or href.startswith(("#", "mailto:", "tel:")):
            continue
        if link_rx and not link_rx.search(href):
            continue
        full = urljoin(url, href)
        if strip_rx:
            title = strip_rx.sub("", title).strip()
        if not title:
            continue
        m = id_rx.search(full) if id_rx else None
        ext_id = m.group(1) if m else full
        loc = location
        if src.get("title_location"):
            tl = re.search(src["title_location"], title)
            loc = tl.group(1).strip() if tl else location
        found.setdefault(ext_id, Listing(ext_id=ext_id, title=title, location=loc,
                                         url=full, raw={"href": href, "text": title}))
    # A vacancies box with headings but no links: treat each heading as an advert
    if section and not link_rx and not found:
        for h in p.headings:
            found.setdefault(h, Listing(ext_id=h, title=h, location=location, url=url,
                                        raw={"heading": h}))
    return list(found.values())


def page_detail(url: str, job: Listing) -> tuple[str | None, str | None]:
    if job.url == url:   # heading-only advert: there is no page of its own
        return None, None
    if urlparse(job.url).path.lower().endswith(".pdf"):   # can't be read as a page
        return None, None
    text = _get_html(job.url)
    text = re.sub(r"(?is)<(script|style|nav|header|footer)\b.*?</\1>", "", text)
    return html_to_text(text)[:20000], None


# ---------------------------------------------------------------- sitemap
# Some recruitment agencies have no job feed but list every live advert in
# their sitemap: the XML file a site publishes for search engines and other
# automated readers. The advert's URL gives its ID and title. The place is
# only on the advert's own page, so run.py fetches that page once, and only
# for adverts whose title matches a keyword.
#
# sources.toml settings: slug = the sitemap URL (or a sitemap index, whose
# sitemaps are all read); link = pattern an advert URL
# must match; id = pattern whose group 1 is the advert ID; title = pattern
# whose group 1 is the title part of the URL; location_suffix (optional) is
# added to the place, e.g. "UK" for a site that gives only the town.
# location (optional): pattern whose group 1 is the place, for a site whose
# URLs end with it but whose advert pages don't state it in a readable form
# (LiCa: .../Qc-Chemist-Permanent-Cheshire). Adverts it doesn't match still
# fall back to fetching the advert page.

def _sitemap_pages(url: str) -> list[str]:
    """Every page address in a sitemap. A sitemap index (a list of further
    sitemaps, as Thermo Fisher's careers site has) is followed one level down.
    If any part fails to download, the whole source fails, so a half-read
    sitemap never makes live adverts look closed."""
    def locs(root) -> list[str]:
        return [el.text.strip() for el in root.iter() if _local(el.tag) == "loc" and el.text]

    root = ET.fromstring(_request(url))
    if _local(root.tag) != "sitemapindex":
        return locs(root)
    pages = []
    for child in locs(root):
        pages += locs(ET.fromstring(_request(child)))
    return pages


def sitemap_list(url: str, src: dict) -> list[Listing]:
    from urllib.parse import unquote

    def words(s: str) -> str:
        return " ".join(unquote(s).replace("-", " ").split())

    link_rx, id_rx, title_rx = re.compile(src["link"]), re.compile(src["id"]), re.compile(src["title"])
    loc_rx = re.compile(src["location"]) if src.get("location") else None
    found: dict[str, Listing] = {}
    for page in _sitemap_pages(url):
        m, t = id_rx.search(page), title_rx.search(page)
        if not link_rx.search(page) or not m or not t:
            continue
        title = words(t.group(1))
        title = title[:1].upper() + title[1:]
        place = loc_rx.search(page) if loc_rx else None
        location = words(place.group(1)) if place else ""
        if location and src.get("location_suffix"):
            location = f"{location}, {src['location_suffix']}"
        found.setdefault(m.group(1), Listing(ext_id=m.group(1), title=title, location=location,
                                             url=page, raw={"url": page}))
    return list(found.values())


def _job_posting(text: str) -> dict | None:
    """The schema.org JobPosting record that many sites embed for Google's
    job search, if the page has one."""
    # Jobtrain pages write the type HTML-escaped,
    # as "application/ld&#x2B;json".
    for m in re.finditer(r'(?is)<script[^>]*application/ld(?:\+|&#x2B;|&#43;)json[^>]*>(.*?)</script>', text):
        try:
            # strict=False: some Radancy pages (Unilever, 2026-12-03) leave raw
            # tabs or newlines inside the description text, which strict JSON
            # refuses, and the whole record was being skipped.
            d = json.loads(m.group(1), strict=False)
        except ValueError:
            continue
        items = d.get("@graph", [d]) if isinstance(d, dict) else d if isinstance(d, list) else []
        for it in items:
            if isinstance(it, dict) and it.get("@type") == "JobPosting":
                return it
    return None


def _flat(v) -> str:
    """'FULL_TIME', ['FULL_TIME'] and [['CONTRACTOR']] all become plain text."""
    if isinstance(v, list):
        return ", ".join(x for x in (_flat(i) for i in v) if x)
    return str(v).strip() if v else ""


# A careers site's JobPosting gives an office address even for a home-based
# role, so "remote" has to be found elsewhere: schema.org's jobLocationType,
# the field Phenom sites keep on the page ("remote": "Fully Remote" against
# "Fully Onsite" or "Onsite"; GSK calls it "remoteType"), or failing those
# the title. On Phenom pages the advert's own value comes first, after the
# search-filter labels ("Remote type"), and other adverts' values follow.
_PHENOM_REMOTE = re.compile(r'"(?:remote|remoteType)"\s*:\s*"([^"]*)"')
_REMOTE_WORDS = re.compile(r"remote|home[- ]based|work from home", re.I)


def _says_remote(jp: dict, text: str, title: str) -> bool:
    if "TELECOMMUTE" in _flat(jp.get("jobLocationType")).upper():
        return True
    values = [v for v in _PHENOM_REMOTE.findall(text)
              if v.lower() not in ("remote type", "search in remote type")]
    if values:
        return values[0].strip().lower() in ("remote", "fully remote", "remote only", "100% remote")
    return bool(_REMOTE_WORDS.search(title or ""))


# The location line at the top of a Radancy advert page: Sanofi's
# <span class="job-location job-info">A<br>B</span>, AstraZeneca's
# <span class="job-locations"><span>A</span></span>. It ends where the next
# field (Job ID, salary) or the header block begins.
_RADANCY_LOCATION = re.compile(
    r'(?s)<span class="job-locations?(?:\s[^"]*)?">(.*?)(?=<span class="job-|</div>)')


def _radancy_places(text: str) -> list[str]:
    """Places from the top of a Radancy page (AstraZeneca, Sanofi). Their
    JobPosting leaves jobLocation out when the advert names only a country
    ("Portugal", "China"), but the page still shows it (seen 2026-12-03).
    Only this one line is read: the same page lists other adverts' places
    further down, under other class names."""
    m = _RADANCY_LOCATION.search(text)
    if not m:
        return []
    parts = re.split(r"<br\s*/?>|</span>", m.group(1))
    return [p for p in ((html_to_text(x) or "").strip() for x in parts) if p]


def _phenom_job(text: str) -> dict | None:
    """The advert record that Phenom sites (Thermo Fisher, GSK, Roche, Danaher)
    keep in the page's phApp.ddo variable. A brand-new advert's JobPosting
    block can still be empty while this is already filled in (Thermo Fisher,
    2026-12-03)."""
    i = text.find("phApp.ddo")
    j = text.find("{", i) if i >= 0 else -1
    if j < 0:
        return None
    try:
        ddo, _ = json.JSONDecoder(strict=False).raw_decode(text, j)
    except ValueError:
        return None
    jd = ddo.get("jobDetail") if isinstance(ddo, dict) else None
    rec = ((jd or {}).get("data") or {}).get("job") if isinstance(jd, dict) else None
    return rec if isinstance(rec, dict) and rec.get("title") else None


def sitemap_detail(url: str, job: Listing) -> tuple[str | None, str | None]:
    text = _get_html(job.url)
    jp = _job_posting(text)
    ph = None if jp else _phenom_job(text)
    if jp:
        places = []
        locs = jp.get("jobLocation") or []
        for loc in locs if isinstance(locs, list) else [locs]:
            a = (loc or {}).get("address") or {}
            if isinstance(a, str):
                places.append(a.strip())
                continue
            country = a.get("addressCountry")
            if isinstance(country, dict):
                country = country.get("name")
            places.append(_place(a.get("addressLocality"), a.get("addressRegion"), country))
        if not any(places):
            places = _radancy_places(text)
        posted, emp_type, desc = jp.get("datePosted"), jp.get("employmentType"), jp.get("description")
    elif ph:
        places = [_place(loc.get("city"), loc.get("state"), loc.get("country"))
                  for loc in ph.get("multi_location") or [] if isinstance(loc, dict)]
        if not any(places) and ph.get("location"):
            places = [str(ph["location"]).strip()]
        posted, emp_type, desc = ph.get("postedDate"), ph.get("type"), ph.get("description")
    if jp or ph:
        places = [p for p in places if p]
        if _says_remote(jp or {}, text, job.title):
            places = [p if _REMOTE_WORDS.search(p) else f"Remote, {p}" for p in places] or ["Remote"]
        job.posted = _iso_date(posted) or job.posted
        job.employment_type = _flat(emp_type) or job.employment_type
        return html_to_text(desc), _join(*places) or None
    # Sites built with Next.js carry the advert as JSON in __NEXT_DATA__.
    m = re.search(r'(?s)<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', text)
    if m:
        p = (json.loads(m.group(1)).get("props", {}).get("pageProps", {}).get("page")) or {}
        if isinstance(p, dict) and p.get("description"):
            job.posted = _iso_date(p.get("published_at")) or job.posted
            return html_to_text(p["description"]), (p.get("location") or "").strip() or None
    # Last resort: the page's visible text. Forms are dropped too (search
    # filters, job alerts, enquiry boxes), so that e.g. LiCa's sector menu
    # ("Quality Assurance / Regulatory") doesn't count as a skill in every
    # advert; unless that leaves almost nothing, as on sites that wrap the
    # whole page in one form.
    text = re.sub(r"(?is)<(script|style|nav|header|footer)\b.*?</\1>", "", text)
    body = html_to_text(re.sub(r"(?is)<form\b.*?</form>", "", text))
    if len(body) < 500:
        body = html_to_text(text)
    return body[:20000], None


# ---------------------------------------------------------------- Jobtrain
# A UK recruitment system used by universities and NHS trusts; the slug is
# the site's address.
# Its search page fills itself from /Home/_JobCard, which returns plain HTML
# cards, 12 at a time; "Skip" pages through them. Each card holds the title,
# place, salary, faculty, division, school, contract type and duration. The
# advert page holds a schema.org JobPosting record with the text and date.

JOBTRAIN_PAGE = 12


def _jobtrain_field(card: str, cls: str) -> str | None:
    m = re.search(rf'(?s)<p class="jobdetailsitem {cls}">(.*?)</p>', card)
    if not m:
        return None
    v = _strip_tags(m.group(1))
    return v.split(":", 1)[1].strip() if ":" in v else v or None


def jobtrain_list(base: str, src: dict) -> list[Listing]:
    """base is the site's address, e.g. https://www.jobs.example.ac.uk.
    src["city"], if set, is added to places that don't name it (a card may
    say only "Oxford Road"), and
    every place gets ", United Kingdom", since Jobtrain is a UK system."""
    base = base.rstrip("/")
    city = src.get("city")
    out, seen, skip, total = [], set(), 0, None
    while total is None or skip < total:
        text = _get_html(f"{base}/Home/_JobCard?Skip={skip}")
        m = re.search(r'id="totalMatchRecords" value="(\d+)"', text)
        if not m:
            raise FetchError(f"no result count in {base}/Home/_JobCard (page changed?)")
        total = int(m.group(1))
        cards = re.split(r'<div[^>]*class="card [^"]*job-card\b', text)[1:]
        if not cards:
            break
        for card in cards:
            a = re.search(r'href="(/Job/JobDetail\?JobId=(\d+))"[^>]*>(.*?)</a>', card, re.S)
            if not a or a.group(2) in seen:
                continue
            seen.add(a.group(2))
            place = _jobtrain_field(card, "location") or ""
            # Only a bare building or street gets the source's city: a place
            # that already names its county ("..., Cumbria") is left alone.
            if city and city.lower() not in place.lower() and "," not in place:
                place = f"{place}, {city}" if place and place != "-" else city
            fields = {k: _jobtrain_field(card, k) for k in
                      ("salary", "department", "division", "school", "employmenttype",
                       "hours", "duration")}
            out.append(Listing(
                ext_id=a.group(2),
                title=_strip_tags(a.group(3)),
                location=_place(place, "United Kingdom"),
                url=f"{base}{html.unescape(a.group(1))}",
                department=" / ".join(v for v in (fields["division"], fields["school"],
                                                  fields["department"]) if v) or None,
                employment_type=_join(fields["employmenttype"], fields["duration"]) or None,
                compensation=fields["salary"],
                raw={k: v for k, v in fields.items() if v},
            ))
        skip += JOBTRAIN_PAGE
    return out


def jobtrain_detail(base: str, job: Listing) -> tuple[str | None, str | None]:
    """The advert's text and posting date, from its JobPosting record. The
    closing date, which academic posts are run to, goes at the top of the
    text. The place is the card's, which is more exact than the record's; it
    is returned anyway, because run.fetch_detail only saves the posting date
    along with a place."""
    text = _get_html(job.url)
    jp = _job_posting(text)
    if not jp:
        raise FetchError(f"no JobPosting record in {job.url} (page changed?)")
    job.posted = _iso_date(jp.get("datePosted")) or job.posted
    desc = html_to_text(html.unescape(jp.get("description") or "")) or ""
    closes = _iso_date(jp.get("validThrough"))
    if closes:
        desc = f"Closing date: {closes}\n\n{desc}"
    return desc or None, job.location


# ---------------------------------------------------------------- jobs.ac.uk
# The UK academic jobs board, which covers every university and research
# institute in a region at once (each university runs a different
# recruitment system). Its terms allow
# copying "for your own personal use", and robots.txt allows search pages.
# The search page is plain HTML, 25 adverts a page; startIndex counts adverts
# from 1. Several locationFacet values in one search return nothing, so each
# region is searched separately (an unknown region name returns 0, not the
# whole board). Each card holds the title, department, employer, place,
# salary and closing date; the advert page holds a JobPosting record.

JOBSACUK_PAGE = 25


def _jobsacuk_card(card: str, label: str) -> str | None:
    m = re.search(rf'(?s)<(?:div|strong)[^>]*>\s*{label}:?\s*(?:</strong>)?(.*?)</div>', card)
    return _strip_tags(m.group(1)) or None if m else None


def jobsacuk_list(base: str, src: dict) -> list[Listing]:
    """base is https://www.jobs.ac.uk; src["regions"] lists its location
    filter names (e.g. "west-yorkshire"); employers in
    src["skip_employers"] are left out (those watched directly, so that
    their adverts aren't counted twice)."""
    base = base.rstrip("/")
    skip = {e.lower() for e in src.get("skip_employers", [])}
    out, seen = [], set()
    for region in src["regions"]:
        start, total = 1, None
        while total is None or start <= total:
            text = _get_html(f"{base}/search/?locationFacet%5B0%5D={quote(region)}"
                             f"&pageSize={JOBSACUK_PAGE}&startIndex={start}")
            m = re.search(r'<strong class="job-count">([\d,]+)', text)
            if not m:
                raise FetchError(f"no result count for region {region} (page changed?)")
            total = int(m.group(1).replace(",", ""))
            cards = re.split(r'<div class="j-search-result__result\b', text)[1:]
            if not cards:
                break
            for card in cards:
                a = re.search(r'<a href="(/job/([A-Z0-9]+)/[^"]*)">(.*?)</a>', card, re.S)
                if not a or a.group(2) in seen:
                    continue
                emp = re.search(r'j-search-result__employer">\s*<b>(.*?)</b>', card, re.S)
                employer = _strip_tags(emp.group(1)) if emp else None
                if employer and employer.lower() in skip:
                    continue
                seen.add(a.group(2))
                dept = re.search(r'j-search-result__department">(.*?)</div>', card, re.S)
                place = re.search(r'<div>\s*Location:(.*?)</div>', card, re.S)
                closes = re.search(r'Closes</span>\s*<span[^>]*>(.*?)</span>', card, re.S)
                out.append(Listing(
                    ext_id=a.group(2),
                    title=_strip_tags(a.group(3)),
                    location=_place(_strip_tags(place.group(1)) if place else "", "United Kingdom"),
                    url=f"{base}{html.unescape(a.group(1))}",
                    department=_strip_tags(dept.group(1)) if dept else None,
                    compensation=_jobsacuk_card(card, "Salary"),
                    company=employer,
                    raw={"region": region, "employer": employer,
                         "closes": _strip_tags(closes.group(1)) if closes else None},
                ))
            start += JOBSACUK_PAGE
    return out


def jobsacuk_detail(base: str, job: Listing) -> tuple[str | None, str | None]:
    """The advert's text, posting date and contract type from its JobPosting
    record, with the closing date at the top of the text, as for Jobtrain.
    The place is the card's ("Sheffield, Hybrid"); the record marks hybrid
    posts as fully remote ("TELECOMMUTE"), so it isn't used for that."""
    text = _get_html(job.url)
    jp = _job_posting(text)
    if not jp:
        raise FetchError(f"no JobPosting record in {job.url} (page changed?)")
    job.posted = _iso_date(jp.get("datePosted")) or job.posted
    job.employment_type = _flat(jp.get("employmentType")) or job.employment_type
    desc = html_to_text(jp.get("description") or "") or ""
    closes = _iso_date(jp.get("validThrough"))
    if closes:
        desc = f"Closing date: {closes}\n\n{desc}"
    return desc or None, job.location


# ---------------------------------------------------------------- Adzuna
# An aggregator, used as a market-wide index rather than a company feed.
# Needs a developer account. As of 2026-12 a new account is a 25-call trial;
# full access (500 calls a day, 5,000 a month) is a paid plan that needs a
# card. The keys live outside the project in ~/.config/jobwatch/adzuna.json
# (see scripts/adzuna-setup.sh).

ADZUNA_API = "https://api.adzuna.com/v1/api/jobs"


def _adzuna_url(path: str, creds: dict, params: dict) -> str:
    from urllib.parse import urlencode
    q = {"app_id": creds["app_id"], "app_key": creds["app_key"], "content-type": "application/json"}
    q.update(params)
    return f"{ADZUNA_API}/{path}?{urlencode(q)}"


def adzuna_search(country: str, what: str, creds: dict, max_pages: int = 3,
                  recent_days: int = 3) -> tuple[int, float | None, list[Listing]]:
    """Returns (total matching adverts, mean salary, newest listings).
    Page 1 sorted by date gives the total count for free; further pages are
    only fetched while results are still recent."""
    out, total, mean = [], 0, None
    cutoff = (datetime.now(timezone.utc) - timedelta(days=recent_days)).date().isoformat()
    for page in range(1, max_pages + 1):
        j = http_get_json(_adzuna_url(f"{country}/search/{page}", creds, {
            "what_phrase": what, "results_per_page": 50, "sort_by": "date"}))
        if page == 1:
            total, mean = j.get("count", 0), j.get("mean")
        results = j.get("results", []) or []
        for x in results:
            lo, hi = x.get("salary_min"), x.get("salary_max")
            pay = None
            if lo or hi:
                pay = f"{lo or '?'}-{hi or '?'}" + (" (Adzuna estimate)" if str(x.get("salary_is_predicted")) == "1" else "")
            out.append(Listing(
                ext_id=str(x.get("id")),
                title=x.get("title", ""),
                location=(x.get("location") or {}).get("display_name", ""),
                url=x.get("redirect_url", ""),
                posted=_iso_date(x.get("created")),
                department=(x.get("category") or {}).get("label"),
                employment_type=_join(x.get("contract_type"), x.get("contract_time")) or None,
                description=html_to_text(x.get("description")),  # a snippet, not the full advert
                compensation=pay,
                company=(x.get("company") or {}).get("display_name"),
                raw=x,
            ))
        if len(results) < 50 or (_iso_date(results[-1].get("created")) or "") < cutoff:
            break
    return total, mean, out


def adzuna_histogram(country: str, what: str, creds: dict) -> dict:
    j = http_get_json(_adzuna_url(f"{country}/histogram", creds, {"what_phrase": what}))
    return j.get("histogram", {}) or {}


# ---------------------------------------------------------------- registry

LISTERS = {
    "greenhouse": greenhouse_list,
    "lever": lever_list,
    "ashby": ashby_list,
    "workable": workable_list,
    "smartrecruiters": smartrecruiters_list,
    "personio": personio_list,
    "teamtailor": teamtailor_list,
    "workday": workday_list,
    "icims": icims_list,
    "breezy": breezy_list,
    "pinpoint": pinpoint_list,
    "page": page_list,       # called with the source entry too; see run.py
    "sitemap": sitemap_list, # likewise
    "jobtrain": jobtrain_list, # likewise
    "jobsacuk": jobsacuk_list, # likewise
}

# Platforms whose list feed lacks the description, so it needs a second call.
DETAILERS = {
    "greenhouse": greenhouse_detail,
    "workable": workable_detail,
    "smartrecruiters": smartrecruiters_detail,
    "workday": workday_detail,
    "icims": icims_detail,
    "page": page_detail,
    "sitemap": sitemap_detail,
    "jobtrain": jobtrain_detail,
    "jobsacuk": jobsacuk_detail,
}
