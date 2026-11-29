"""OpenAlex 조회 계층: 요청 간격·재시도, 디스크 캐시(실패 시 저장본 사용), 결과 정리.

저장본 위치
- cache/       실행 중에 받은 결과 (git에 올리지 않음)
- seed_cache/  발표용으로 미리 받아 git에 함께 올리는 결과 (클라우드 재시작에도 남음)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

import requests

BASE = "https://api.openalex.org"
ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "cache"
SEED_DIR = ROOT / "seed_cache"
MIN_INTERVAL = 1.5   # 실시간 요청 사이 최소 간격(초)
MAX_RETRY = 2        # 저장본이 없을 때 429 재시도 횟수
MAX_WAIT = 30        # 429 때 한 번에 기다리는 최대 시간(초)
WORK_TYPES = "article|preprint|conference-paper|review"
SKIP_TYPES = {"dataset", "paratext", "erratum", "retraction", "peer-review", "other", "supplementary-materials"}
SELECT = ("id,display_name,publication_date,authorships,primary_location,doi,cited_by_count,type,"
          "abstract_inverted_index,open_access,best_oa_location")
# 정렬: date = 최신순(기본, 캐시 키 그대로), cited = 인용 많은 순
SORTS = {"date": "publication_date:desc", "cited": "cited_by_count:desc"}


class FetchError(RuntimeError):
    pass


def _fname(cache_key: str) -> str:
    return hashlib.sha1(cache_key.encode("utf-8")).hexdigest()[:20] + ".json"


def _read(f: Path):
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    except (OSError, ValueError):
        return None


class OpenAlex:
    def __init__(self, api_key: str | None = None, offline: bool = False, ttl_hours: float = 12,
                 patient: bool = False, write_dir: Path | None = None, copy_hits: bool = False):
        """patient=False(앱): 저장본이 있으면 429 때 기다리지 않고 바로 저장본을 씀.
        patient=True(prefetch): 저장본이 있어도 재시도하며 끝까지 새로 받으려 함.
        copy_hits=True(prefetch → seed): 저장본을 그대로 쓸 때도 write_dir에 복사해 둠."""
        self.api_key = api_key
        self.offline = offline
        self.ttl = dt.timedelta(hours=ttl_hours)
        self.patient = patient
        self.write_dir = write_dir or CACHE_DIR
        self.copy_hits = copy_hits
        self._last = 0.0
        self._blocked = False  # 한 번 429를 맞으면, 이후 요청은 저장본이 있는 한 바로 저장본 사용

    def _cached(self, cache_key: str):
        """cache/와 seed_cache/ 중 더 최근 것."""
        found = [c for c in (_read(d / _fname(cache_key)) for d in (CACHE_DIR, SEED_DIR)) if c]
        return max(found, key=lambda c: c["saved_at"]) if found else None

    def get(self, path: str, params: dict, cache_key: str, optional: bool = False):
        """(data, meta) 반환. meta["source"]: live | cache | stale(실시간 실패 후 저장본).

        optional=True: 화면에서 골랐을 때만 부르는 조회(예: 인용 많은 순). 앱에서는 기다리지 않는다 —
        재시도 없이 한 번만 묻고, 이번 실행에서 이미 429를 맞았으면 묻지도 않고 바로 실패한다."""
        cached = self._cached(cache_key)
        if cached:
            age = dt.datetime.now() - dt.datetime.fromisoformat(cached["saved_at"])
            if self.offline or age < self.ttl:
                if self.copy_hits:
                    self._write(cache_key, path, params, cached["data"], cached["saved_at"])
                return cached["data"], {"source": "cache", "saved_at": cached["saved_at"]}
        if self.offline:
            raise FetchError("Offline mode is on and there is no saved result for this search.")
        if cached and self._blocked and not self.patient:
            return cached["data"], {"source": "stale", "saved_at": cached["saved_at"], "error": "429"}
        quick = optional and not self.patient
        if quick and self._blocked:
            raise FetchError("OpenAlex is busy right now (rate limit). Please try again in a minute.")
        try:
            data = self._live(path, params, 0 if quick else (MAX_RETRY if (self.patient or not cached) else 0))
        except Exception as e:  # 네트워크 오류, 429, 5xx
            if cached:
                return cached["data"], {"source": "stale", "saved_at": cached["saved_at"], "error": str(e)}
            raise FetchError(str(e)) from e
        saved_at = dt.datetime.now().isoformat(timespec="seconds")
        self._write(cache_key, path, params, data, saved_at)
        return data, {"source": "live", "saved_at": saved_at}

    def _write(self, cache_key, path, params, data, saved_at) -> None:
        self.write_dir.mkdir(parents=True, exist_ok=True)
        (self.write_dir / _fname(cache_key)).write_text(
            json.dumps({"saved_at": saved_at, "key": cache_key, "path": path, "params": params, "data": data},
                       ensure_ascii=False), encoding="utf-8")

    def _live(self, path: str, params: dict, retries: int):
        q = dict(params)
        if self.api_key:
            q["api_key"] = self.api_key
        for attempt in range(retries + 1):
            wait = MIN_INTERVAL - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            r = requests.get(f"{BASE}/{path}", params=q, timeout=15)
            if r.status_code == 429:
                if attempt < retries:
                    time.sleep(min(float(r.headers.get("Retry-After", 5)), MAX_WAIT))
                    continue
                self._blocked = True
                raise FetchError("OpenAlex is busy right now (rate limit). Please try again in a minute.")
            r.raise_for_status()
            return r.json()
        raise FetchError("OpenAlex request failed.")


# ---------- 필터 조립 ----------

def kw_filters(groups) -> list[str]:
    """groups: [(동의어, ...), ...] → 그룹끼리 AND, 그룹 안은 OR."""
    return ["title_and_abstract.search:" + "|".join(f'"{t}"' for t in g) for g in groups]


def window(days: int) -> list[str]:
    today = dt.date.today()
    return [f"from_publication_date:{today - dt.timedelta(days=days)}", f"to_publication_date:{today}"]


def gkey(groups) -> str:
    return " & ".join("|".join(t.lower() for t in g) for g in groups)


@dataclass(frozen=True)
class Scope:
    """키워드 검색을 좁히는 선택 조건. 둘 다 비어 있으면 필터·캐시 키가 예전과 똑같다.

    subfields: OpenAlex 세부 분야 id(예: "1705" = Computer Networks and Communications).
               논문에 붙은 분야(최대 3개) 중 하나라도 맞으면 통과(topics.subfield.id, 그 안은 OR).
    exclude:   제목·초록에 이 단어가 하나라도 있으면 제외. OpenAlex 부정 검색은 한 단어만 확실히 동작한다.
    """
    subfields: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.subfields or self.exclude)

    def filters(self) -> list[str]:
        out = []
        if self.subfields:
            out.append("topics.subfield.id:" + "|".join(self.subfields))
        if self.exclude:
            out.append("title_and_abstract.search:!" + "|".join(self.exclude))
        return out

    def key(self) -> str:
        """캐시 키 꼬리. 조건이 없으면 빈 문자열이라 기존 저장본(seed_cache)을 그대로 쓴다."""
        if not self:
            return ""
        return f"|f:{','.join(sorted(self.subfields))}|x:{','.join(sorted(t.lower() for t in self.exclude))}"


NO_SCOPE = Scope()


# ---------- 결과 정리 ----------

def clean(s: str | None) -> str:
    return (s or "").replace("‐", "-").replace("‑", "-").strip()


def norm_name(s: str) -> str:
    return re.sub(r"[^a-z]", "", clean(s).lower())


# 초록 앞의 꼬리표만 뗀다: 'Abstract: …', 'ABSTRACT—…', 'Abstract We …', 'AbstractWe …'.
# 'Abstractive …', 'Abstraction …', 'Abstract interpretation is …'(소문자로 이어짐)은 그대로 둔다.
_ABSTRACT_LABEL = re.compile(r"^(?i:abstract)(?:\s*[:.\-–—]\s*|\s+(?=[A-Z0-9])|(?=[A-Z]))")


def abstract_text(inv: dict | None) -> str:
    """OpenAlex 초록(단어 → 위치 목록)을 문장으로 되돌린다(자르지 않음). 없으면 빈 문자열(예전 저장본·초록 없는 논문)."""
    if not isinstance(inv, dict) or not inv:
        return ""
    words = sorted((p, w) for w, ps in inv.items() for p in (ps or []) if isinstance(p, int))
    text = re.sub(r"\s+", " ", " ".join(w for _, w in words)).strip()
    return clean(_ABSTRACT_LABEL.sub("", text))


def clip(text: str, limit: int) -> str:
    """화면용으로 limit 글자 안에서 단어 경계에서 자르고 ' …'를 붙인다. 내보내기에는 원문 전체를 쓴다."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + " …"


def free_copy(w: dict) -> tuple[str, str]:
    """무료로 읽을 수 있는 원문 (url, "pdf" | "page"). 없거나 http(s) 주소가 아니면 ("", "")."""
    best = w.get("best_oa_location") or {}
    url = best.get("pdf_url") or (w.get("open_access") or {}).get("oa_url") or best.get("landing_page_url") or ""
    if not re.match(r"https?://", url, re.I):
        return "", ""
    pdf = url == best.get("pdf_url") or re.search(r"\.pdf($|\?)|/pdf/", url, re.I)
    return url, ("pdf" if pdf else "page")


def parse_work(w: dict) -> dict:
    loc = w.get("primary_location") or {}
    src = loc.get("source") or {}
    free_url, free_kind = free_copy(w)
    return {
        "id": w["id"].rsplit("/", 1)[-1],
        "title": clean(w.get("display_name")) or "(untitled)",
        "date": w.get("publication_date") or "",
        "authors": [clean(a["author"]["display_name"]) for a in w.get("authorships", [])],
        "venue": clean(src.get("display_name")),
        "publisher": clean(src.get("host_organization_name")),
        "type": w.get("type") or "",
        "cited": w.get("cited_by_count") or 0,
        "link": w.get("doi") or loc.get("landing_page_url") or w["id"],
        "abstract": abstract_text(w.get("abstract_inverted_index")),
        "free_url": free_url,
        "free_kind": free_kind,
    }


def tidy(rows: list[dict], exclude_zenodo: bool = True, order: str = "date") -> list[dict]:
    """제목 중복 제거(정식 출판본 우선), Zenodo·데이터셋 등 제외, 최신순(order="cited"면 인용 많은 순)."""
    def is_zenodo(r):
        return "zenodo" in r["venue"].lower() or "zenodo" in r["link"].lower()

    rows = [r for r in rows if r["type"] not in SKIP_TYPES]
    if exclude_zenodo:
        rows = [r for r in rows if not is_zenodo(r)]
    seen, out = set(), []
    for r in sorted(rows, key=is_zenodo):  # Zenodo가 아닌 쪽을 먼저 채택
        k = re.sub(r"[^a-z0-9]", "", r["title"].lower())
        if k and k not in seen:
            seen.add(k)
            out.append(r)
    if order == "cited":
        return sorted(out, key=lambda r: (r["cited"], r["date"]), reverse=True)
    return sorted(out, key=lambda r: r["date"], reverse=True)


# ---------- 조회 함수 ----------

def recent_works(client: OpenAlex, groups, days: int, n: int, scope: Scope = NO_SCOPE, sort: str = "date"):
    """sort="date"면 캐시 키가 예전과 같아 기존 저장본(seed_cache)을 그대로 쓴다."""
    filt = kw_filters(groups) + scope.filters() + window(days) + [f"type:{WORK_TYPES}"]
    params = {"filter": ",".join(filt), "sort": SORTS[sort],
              "per-page": min(50, n * 2 + 5), "select": SELECT}
    key = f"recent|{gkey(groups)}|{days}|{n}{scope.key()}"
    if sort == "date":
        data, meta = client.get("works", params, key)
    else:  # 화면에서 골랐을 때만 부르는 조회: 기다리지 않는다
        data, meta = client.get("works", params, f"{key}|s:{sort}", optional=True)
    rows = tidy([parse_work(w) for w in data["results"]], order=sort)[:n]
    return rows, data["meta"]["count"], meta


def subfield_mix(client: OpenAlex, groups, days: int = 365, top: int = 6):
    """키워드에 맞는 최근 논문이 주로 어느 세부 분야인지. share = 대표 분야(primary topic)가 그것인 논문 비율.

    대표 분야는 논문당 하나라 share 합이 1을 넘지 않는다. 걸러낼 때는 붙은 분야 전부를 보므로(Scope)
    실제로 남는 논문은 이 비율보다 조금 많다.
    """
    filt = kw_filters(groups) + window(days) + [f"type:{WORK_TYPES}"]
    params = {"filter": ",".join(filt), "group_by": "primary_topic.subfield.id"}
    data, meta = client.get("works", params, f"mix|{gkey(groups)}|{days}")
    total = data["meta"]["count"]
    fields = [{"id": str(g["key"]).rsplit("/", 1)[-1], "name": clean(g["key_display_name"]), "count": g["count"],
               "share": g["count"] / total if total else 0.0}
              for g in data["group_by"] if g.get("key") and str(g["key"]).rsplit("/", 1)[-1].isdigit()]
    fields.sort(key=lambda f: f["count"], reverse=True)
    return {"total": total, "days": days, "fields": fields[:top]}, meta


def _author_profile(a: dict) -> dict:
    """동명이인 구별용: 주 연구 주제 2개, 그 분야, 활동 연도, ORCID 여부. 예전 저장본에는 없을 수 있다."""
    topics = a.get("topics") or []
    years = sorted(c["year"] for c in (a.get("counts_by_year") or []) if c.get("works_count"))
    return {"topics": [clean(t.get("display_name")) for t in topics[:2] if t.get("display_name")],
            "field": clean(((topics[0].get("subfield") or {}).get("display_name")) if topics else ""),
            "years": (years[0], years[-1]) if years else None, "orcid": bool(a.get("orcid"))}


def author_caption(c: dict) -> str:
    """후보 한 줄 설명: '501 papers · Software-Defined Networks and 5G (Computer Networks…) · active 2003–2026 · ORCID'."""
    bits = [f'{c.get("works", 0):,} papers']
    if c.get("topics"):
        bits.append(c["topics"][0] + (f' ({c["field"]})' if c.get("field") else ""))
    if c.get("years"):
        y0, y1 = c["years"]
        bits.append(f"active {y0}–{y1}" if y0 != y1 else f"active {y1}")
    if c.get("orcid"):
        bits.append("ORCID")
    return " · ".join(bits)


def find_authors(client: OpenAlex, name: str, n: int = 6):
    params = {"search": name, "per-page": n,
              "select": "id,display_name,works_count,cited_by_count,last_known_institutions,topics,counts_by_year,orcid"}
    data, meta = client.get("authors", params, f"authors|{name.strip().lower()}|{n}")
    cands = []
    for a in data["results"]:
        inst = ", ".join(i.get("display_name", "") for i in (a.get("last_known_institutions") or []))
        cands.append({"id": a["id"].rsplit("/", 1)[-1], "name": clean(a["display_name"]),
                      "inst": inst or "Affiliation unknown", "works": a.get("works_count") or 0,
                      "cited": a.get("cited_by_count") or 0, **_author_profile(a)})
    return cands, meta


def author_works(client: OpenAlex, author_ids, days: int, n: int):
    ids = sorted(author_ids)
    filt = ["author.id:" + "|".join(ids)] + window(days)
    params = {"filter": ",".join(filt), "sort": "publication_date:desc",
              "per-page": min(50, n * 2 + 5), "select": SELECT}
    data, meta = client.get("works", params, f"author|{','.join(ids)}|{days}|{n}")
    rows = tidy([parse_work(w) for w in data["results"]])[:n]
    return rows, data["meta"]["count"], meta


def _trend_base(groups=None, author_ids=None, scope: Scope = NO_SCOPE) -> tuple[list[str], str]:
    if author_ids:
        ids = sorted(author_ids)
        return ["author.id:" + "|".join(ids)], "a:" + ",".join(ids)
    return kw_filters(groups) + scope.filters() + [f"type:{WORK_TYPES}"], "k:" + gkey(groups) + scope.key()


def year_counts(client: OpenAlex, y0: int, y1: int, groups=None, author_ids=None, scope: Scope = NO_SCOPE):
    base, key = _trend_base(groups, author_ids, scope)
    params = {"filter": ",".join(base + [f"publication_year:{y0}-{y1}"]), "group_by": "publication_year"}
    data, meta = client.get("works", params, f"years|{key}|{y0}-{y1}")
    counts = {y: 0 for y in range(y0, y1 + 1)}
    for g in data["group_by"]:
        if str(g["key"]).isdigit() and int(g["key"]) in counts:
            counts[int(g["key"])] = g["count"]
    return counts, meta


def year_keywords(client: OpenAlex, year: int, groups=None, author_ids=None, scope: Scope = NO_SCOPE):
    base, key = _trend_base(groups, author_ids, scope)
    params = {"filter": ",".join(base + [f"publication_year:{year}"]), "group_by": "keywords.id"}
    data, meta = client.get("works", params, f"kw|{key}|{year}")
    return {clean(g["key_display_name"]): g["count"] for g in data["group_by"]}, meta
