"""논문 목록 내보내기: BibTeX(.bib)와 RIS(.ris). Zotero·Mendeley·EndNote가 바로 읽는다.

입력은 openalex.parse_work 가 만든 행(제목, 저자, 날짜, 학회/저널, 출판사, 유형, 링크, 초록).
외부 라이브러리 없이 문자열만 만든다. 초록이 없는 예전 저장본 행도 그대로 받는다.
"""
from __future__ import annotations

import re
import unicodedata

BIB_TYPE = {"article": "article", "review": "article", "conference-paper": "inproceedings", "preprint": "misc"}
BIB_VENUE = {"article": "journal", "inproceedings": "booktitle", "misc": "howpublished"}
RIS_TYPE = {"article": "JOUR", "review": "JOUR", "conference-paper": "CPAPER", "preprint": "UNPB"}
_BIB_SPECIAL = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "&": r"\&", "%": r"\%",
                "$": r"\$", "#": r"\#", "_": r"\_", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}


def doi(link: str) -> str:
    """'https://doi.org/10.1109/x' → '10.1109/x'. DOI 링크가 아니면 빈 문자열."""
    m = re.match(r"^https?://(dx\.)?doi\.org/(10\..+)$", link or "", re.I)
    return m.group(2) if m else ""


def _one_line(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _bib_escape(s: str) -> str:
    return "".join(_BIB_SPECIAL.get(ch, ch) for ch in _one_line(s))


def _ascii_word(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower())


def _bib_key(r: dict, used: set[str]) -> str:
    """'melodia2026open' 꼴. 겹치면 a, b, … 를 붙인다."""
    last = _ascii_word((r["authors"][0].split() or [""])[-1]) if r.get("authors") else ""
    year = (r.get("date") or "")[:4]
    words = [w for w in (_ascii_word(t) for t in (r.get("title") or "").split())
             if w and w not in {"a", "an", "the", "on", "of", "for", "and", "in", "to", "with", "towards", "toward"}]
    base = (last or "paper") + year + (words[0] if words else "")
    key, i = base, 0
    while key in used:
        key = base + chr(ord("a") + i) if i < 26 else f"{base}{i}"
        i += 1
    used.add(key)
    return key


def bibtex(rows: list[dict]) -> str:
    used: set[str] = set()
    entries = []
    for r in rows:
        kind = BIB_TYPE.get(r.get("type", ""), "misc")
        fields = [("title", r.get("title")), ("author", " and ".join(r.get("authors") or [])),
                  (BIB_VENUE[kind], r.get("venue")), ("year", (r.get("date") or "")[:4]),
                  ("publisher", r.get("publisher")), ("doi", doi(r.get("link", ""))), ("url", r.get("link")),
                  ("abstract", r.get("abstract"))]
        if kind == "misc" and r.get("type") == "preprint":
            fields.append(("note", "Preprint"))
        body = ",\n".join(f"  {k} = {{{v if k in ('url', 'doi') else _bib_escape(v)}}}"
                          for k, v in fields if _one_line(v))
        entries.append(f"@{kind}{{{_bib_key(r, used)},\n{body}\n}}")
    return "\n\n".join(entries) + "\n"


def ris(rows: list[dict]) -> str:
    """RIS: 'TAG  - value' 한 줄씩, 항목은 'ER  - '로 끝. 줄바꿈은 CRLF(EndNote 호환)."""
    lines = []
    for r in rows:
        lines.append(f"TY  - {RIS_TYPE.get(r.get('type', ''), 'GEN')}")
        lines += [f"AU  - {_one_line(a)}" for a in r.get("authors") or [] if _one_line(a)]
        date = r.get("date") or ""
        for tag, value in (("TI", r.get("title")), ("T2", r.get("venue")), ("PY", date[:4]),
                           ("DA", date.replace("-", "/")), ("PB", r.get("publisher")),
                           ("DO", doi(r.get("link", ""))), ("UR", r.get("link")), ("AB", r.get("abstract"))):
            if _one_line(value):
                lines.append(f"{tag}  - {_one_line(value)}")
        lines.append("ER  - ")
        lines.append("")
    return "\r\n".join(lines)
