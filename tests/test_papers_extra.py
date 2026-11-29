"""Abstracts and free PDFs, most-cited sort, this year in trends, BibTeX/RIS export. No network."""
import datetime as dt

from core import cite, query
from core import openalex as oa

WORK = {
    "id": "https://openalex.org/W1", "display_name": "Open RAN scheduling & 5G_x", "publication_date": "2026-11-02",
    "authorships": [{"author": {"display_name": "Tommaso Melodia"}}, {"author": {"display_name": "Ana Müller"}}],
    "primary_location": {"source": {"display_name": "IEEE JSAC", "host_organization_name": "IEEE"}},
    "doi": "https://doi.org/10.1109/JSAC.2026.1", "cited_by_count": 4, "type": "article",
    "abstract_inverted_index": {"Abstract:": [0], "We": [1], "study": [2], "O-RAN.": [3, 5], "Then": [4]},
    "open_access": {"is_oa": True, "oa_url": "https://arxiv.org/abs/2611.1"},
    "best_oa_location": {"pdf_url": "https://arxiv.org/pdf/2611.1", "landing_page_url": "https://arxiv.org/abs/2611.1"},
}
OLD_CACHED = {  # saved before abstracts and open access were requested
    "id": "https://openalex.org/W2", "display_name": "Old", "publication_date": "2026-10-01", "type": "preprint",
    "authorships": [], "primary_location": None, "doi": None, "cited_by_count": 9,
}


def test_parse_work_rebuilds_abstract_and_finds_free_pdf():
    r = oa.parse_work(WORK)
    assert r["abstract"] == "We study O-RAN. Then O-RAN."           # word order restored, 'Abstract:' dropped
    assert (r["free_url"], r["free_kind"]) == ("https://arxiv.org/pdf/2611.1", "pdf")


def test_free_copy_without_pdf_is_a_page_and_closed_papers_have_none():
    page = dict(WORK, best_oa_location={"landing_page_url": "https://repo.org/x"},
                open_access={"is_oa": True, "oa_url": "https://repo.org/x"})
    assert oa.free_copy(page) == ("https://repo.org/x", "page")
    assert oa.free_copy(dict(WORK, best_oa_location=None, open_access={"is_oa": False, "oa_url": None})) == ("", "")


def test_old_saved_results_still_parse():
    r = oa.parse_work(OLD_CACHED)
    assert r["abstract"] == "" and r["free_url"] == "" and r["link"] == "https://openalex.org/W2"


def test_long_abstract_is_cut_at_a_word():
    inv = {f"w{i}": [i] for i in range(2000)}
    text = oa.abstract_text(inv, limit=50)
    assert len(text) <= 52 and text.endswith(" …") and not text[:-2].endswith(" ")


class WorksClient:
    def __init__(self, results):
        self.results, self.params, self.key = results, None, None

    def get(self, path, params, cache_key):
        self.params, self.key = params, cache_key
        return {"results": self.results, "meta": {"count": 123}}, {"source": "live", "saved_at": "2026-11-29T00:00:00"}


def test_most_cited_asks_openalex_by_citations_and_keeps_that_order():
    works = [dict(OLD_CACHED, id="https://openalex.org/W3", display_name="B", cited_by_count=50, type="article"),
             dict(OLD_CACHED, id="https://openalex.org/W4", display_name="A", cited_by_count=80, type="article",
                  publication_date="2025-12-30")]
    client = WorksClient(works)
    out = query.cited_papers(client, [("O-RAN",)])
    assert client.params["sort"] == "cited_by_count:desc"
    assert client.key.endswith("|s:cited") and "|365|" in client.key
    assert [r["cited"] for r in out["rows"]] == [80, 50] and out["total"] == 123 and out["days"] == 365


def test_newest_keeps_the_old_cache_key_so_seed_cache_still_works():
    client = WorksClient([])
    oa.recent_works(client, [("O-RAN", "Open RAN")], 30, 10)
    assert client.key == "recent|o-ran|open ran|30|10" and client.params["sort"] == "publication_date:desc"
    assert "abstract_inverted_index" in client.params["select"]


class TrendClient:
    def __init__(self, counts):
        self.counts = counts

    def get(self, path, params, cache_key):
        meta = {"source": "live", "saved_at": "2026-11-29T00:00:00"}
        if params["group_by"] == "publication_year":
            return {"group_by": [{"key": str(y), "count": n} for y, n in self.counts.items()]}, meta
        year = int(params["filter"].rsplit("publication_year:", 1)[1])
        return {"group_by": [{"key_display_name": "edge AI", "count": year - 2015}]}, meta


def test_trend_years_roll_with_the_calendar():
    assert query.trend_years(dt.date(2026, 11, 29)) == (2020, 2026)
    assert query.trend_years(dt.date(2027, 1, 2)) == (2021, 2027)


def test_trend_includes_this_year_but_growth_stops_at_last_full_year():
    counts = {y: 100 * (y - 2019) for y in range(2020, 2027)}
    counts[2026] = 50                                   # this year is not over
    t = query.trend(TrendClient(counts), groups=[("O-RAN",)], today=dt.date(2026, 11, 29))
    assert t["years"] == (2020, 2026) and t["partial"] == 2026 and 2026 in t["freqs"]
    assert (t["growth_from"], t["growth_to"]) == (2020, 2025) and t["growth"] == 6.0


def test_trend_over_past_years_is_complete():
    counts = {y: 10 for y in range(2020, 2026)}
    t = query.trend(TrendClient(counts), groups=[("O-RAN",)], years=(2020, 2025), today=dt.date(2026, 11, 29))
    assert t["partial"] is None and t["growth_to"] == 2025


ROWS = [oa.parse_work(WORK), oa.parse_work(OLD_CACHED),
        oa.parse_work(dict(WORK, id="https://openalex.org/W5", type="conference-paper", doi=None,
                           primary_location={"landing_page_url": "https://conf.org/p",
                                             "source": {"display_name": "IEEE INFOCOM"}}))]


def test_bibtex_types_keys_doi_and_escaping():
    bib = cite.bibtex(ROWS)
    assert bib.count("@article{") == 1 and bib.count("@misc{") == 1 and bib.count("@inproceedings{") == 1
    assert "@article{melodia2026open," in bib and "@inproceedings{melodia2026opena," in bib   # same base → 'a'
    assert "doi = {10.1109/JSAC.2026.1}" in bib and "url = {https://doi.org/10.1109/JSAC.2026.1}" in bib
    assert r"title = {Open RAN scheduling \& 5G\_x}" in bib
    assert "author = {Tommaso Melodia and Ana Müller}" in bib and "journal = {IEEE JSAC}" in bib
    assert "booktitle = {IEEE INFOCOM}" in bib and "note = {Preprint}" in bib
    assert "abstract = {We study O-RAN. Then O-RAN.}" in bib


def test_ris_has_one_record_per_paper_with_crlf():
    text = cite.ris(ROWS)
    assert text.count("TY  - ") == 3 and text.count("ER  - ") == 3 and "\r\n" in text
    first = text.split("ER  - ")[0].splitlines()
    assert first[0] == "TY  - JOUR" and "AU  - Tommaso Melodia" in first and "AU  - Ana Müller" in first
    assert "DO  - 10.1109/JSAC.2026.1" in first and "DA  - 2026/11/02" in first and "PY  - 2026" in first
    assert "TY  - UNPB" in text and "TY  - CPAPER" in text


def test_doi_only_from_doi_links():
    assert cite.doi("https://doi.org/10.48550/arXiv.2611.1") == "10.48550/arXiv.2611.1"
    assert cite.doi("https://openalex.org/W2") == ""
