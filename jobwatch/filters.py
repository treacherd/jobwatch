"""Rules that decide which adverts count as 'relevant'.

Every advert from every source is stored (title, location, dates), which gives
overall hiring volume. Relevant adverts also get their full description saved,
which is what skills analysis uses. Since 2026-12-03 so do keyword matches
anywhere in the world (title matches, region doesn't), except on Workday; see
run.run_source. Relevance itself (status) is unchanged by that.

Relevant = in a target region AND the title matches a keyword.
These are deliberately broad: it is easy to narrow down later, but a
description that was never saved cannot be recovered once the advert closes.
Raw data is kept, so relevance can be recalculated with new rules at any time.
"""
import re

# Target regions: UK, Switzerland, Singapore, plus Europe-wide remote roles.
# "Cambridge" is excluded when followed by MA/Massachusetts (the US one).
# Each country's places are kept separately so that `status --place` can list
# one country; REGION joins them back together.
UK_PLACES = (
    r"united kingdom|u\.k\.|uk|england|scotland|(?<!new south )wales|great britain|gbr?|"
    r"london|cambridge(?!,? ?(ma|mass|massachusetts|us|usa)\b)|oxford|oxfordshire|"
    r"manchester|liverpool|glasgow|edinburgh|macclesfield|alderley|cheshire|"
    r"stevenage|abingdon|harwell|milton park|didcot|nottingham|bristol|cardiff|"
    r"sandwich|reading|slough|wirral|port sunlight|melbourn|royston|daresbury|"
    r"leeds|sheffield|newcastle|dundee|runcorn|cheadle|wilmslow|altrincham"
)
SWISS_PLACES = (
    r"switzerland|schweiz|suisse|svizzera|che|basel|z[uü]rich|lausanne|"
    r"geneva|gen[eè]ve|bern|zug|rotkreuz|bonaduz|domat|f[uü]llinsdorf|"
    r"kaiseraugst|visp|stein|muttenz|pratteln|schlieren|neuch[aâ]tel|"
    r"m[aä]e?nnedorf|greifensee|vernier|d[uü]bendorf|allschwil|baar|"
    r"winterthur|lugano|luzern|lucerne|epalinges"
)
SINGAPORE_PLACES = r"singapore"

REGION = re.compile(
    r"\b(" + "|".join([UK_PLACES, SWISS_PLACES, SINGAPORE_PLACES, r"emea|europe"]) + r")\b",
    re.I,
)

# Countries that `status --place` can list. "CH-Thun" or "Basel, CH" style
# codes count for Switzerland too (capital CH only, to avoid ordinary words).
PLACES = {
    "uk": re.compile(r"\b(" + UK_PLACES + r")\b", re.I),
    "switzerland": re.compile(r"(?i:\b(" + SWISS_PLACES + r")\b)|\bCH\b"),
    "singapore": re.compile(r"\b(" + SINGAPORE_PLACES + r")\b", re.I),
}


def in_place(location: str, place: str) -> bool:
    """True if any one listed location is in the named country (a PLACES key)."""
    pattern = PLACES[place]
    for part in LOCATION_SEP.split(location or ""):
        if US_MARKERS.search(part):
            continue
        if pattern.search(part):
            return True
    return False


# Title keywords: automation, chemistry, applications and lab data roles,
# plus hands-on engineering (equipment, controls, instruments, test and
# validation; added 2026-11-30, when engineering titles were being missed).
# "Site reliability engineer" is an IT job, so it is excluded.
KEYWORDS = re.compile(
    r"("
    r"automat|robot|high[- ]?throughput|\bhte\b|self[- ]driving|autonomous lab|"
    r"(controls?|equipment|(?<!site )reliability|instrument(ation)?|electrical|mechatronics?|"
    r"manufacturing|validation|qualification|commissioning|chemical|maintenance|c&i|e&i|"
    r"test|development|design|hardware|firmware|embedded|systems)\s+engineer|"
    r"control (&|and) (electrical|instrument)|control systems|\bplc\b|\bscada\b|\bdcs\b|"
    r"\bdeltav\b|\bmes\b|instrument(ation)? (specialist|technician|scientist)|"
    r"spectroscop|metrolog|\bpat\b|process analytical|"
    r"application(s)? (scientist|specialist|engineer)|field application|"
    r"product specialist|solutions? (consultant|scientist|architect)|"
    r"chemist|chemistry|synthe|cheminformatic|computational|"
    r"analytical|mass spec|chromatograph|\blc-?ms\b|\bgc-?ms\b|"
    r"lab(oratory)? (informatics|data|integration|systems)|\blims\b|\beln\b|"
    r"scientific (data|software)|scientist|"
    r"formulation|r&d|research|process (development|engineer)|technologist|materials|"
    # Academic research posts (added 2026-12-14). "Research Associate/Fellow"
    # already match "research"; these catch the other usual titles.
    # PDRA = postdoctoral research associate; KTP = Knowledge Transfer
    # Partnership, a university post placed in a company.
    r"post-?doc|post-?doctoral|fellowship|\bpdra\b|\bktp\b"
    r")",
    re.I,
)

# Signs that a location is in the US (e.g. "US - Cambridge Kendall SQ - MA",
# "Cambridge (USA)", "United States of America"). The words match in any
# case; the short codes MA and US only in capitals, so that ordinary words
# such as "us" don't count. Checked per location, so a role listed in both
# London and Boston still counts.
US_MARKERS = re.compile(
    r"(?i:united states|\busa\b|u\.s\.|massachusetts)"
    r"|(^|[\s,(-])MA($|[\s,)])|(^|\W)US(\W|$)")

# Adapters join separate locations with " | ". Greenhouse also puts several
# in one field separated by ";" (e.g. "Cambridge, MA USA; London, UK").
LOCATION_SEP = re.compile(r"[|;]")

# Workday shows "3 Locations" instead of the places, so the region is only
# known after fetching the advert itself.
MULTI_LOCATION = re.compile(r"^\s*\d+\s+locations?\s*$", re.I)


def in_region(location: str) -> bool:
    """True if any one of the listed locations is in a target region.
    Each location must hold its own country (see adapters._place), so that
    a US "Cambridge" is never checked on its own."""
    for part in LOCATION_SEP.split(location or ""):
        if US_MARKERS.search(part):
            continue
        if REGION.search(part):
            return True
    return False


def keyword_match(title: str) -> bool:
    return bool(KEYWORDS.search(title or ""))


def is_relevant(title: str, location: str) -> bool:
    return keyword_match(title) and in_region(location)
