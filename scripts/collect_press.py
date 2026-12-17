#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""보도자료 수집기.

- 제주특별자치도 보도자료, 제주자치경찰단 교통 공지, 국토교통부 보도자료 RSS
  (최근 글 일부만 내어 주므로 매일 받아 쌓는다)
- 공공데이터포털 '지방정부 공공문서 통합정보' API (제목 검색)

config/press.json 의 쟁점별 검색어가 제목에 들어 있는 것만 docs/data/press.json 에 쌓는다.
제목·기관·날짜·원문 주소만 저장하고 본문은 저장하지 않는다.
공공데이터포털 인증키는 환경변수 DATA_GO_KR_KEY 로만 받는다(주소는 출력하지 않음).
"""
import datetime
import email.utils
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config", "press.json")
OUT = os.path.join(ROOT, "docs", "data", "press.json")

API = "https://apis.data.go.kr/B551982/lpd/doc_info"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
KEEP_DAYS = 730        # 2년 지난 보도자료는 목록에서 뺀다
API_PAGES = 3          # 검색어 하나당 최대 300건
# 낱말이 다른 말 속에 우연히 들어가는 경우(주택시장·평택시 속의 '택시')를 걸러 낸다
NOISE = ["주택시장", "주택시세", "평택시"]

errors = []
calls = 0


def log(msg):
    print(msg, flush=True)


def squash(s):
    return re.sub(r"[\s·ㆍ‧・\-]", "", str(s or ""))


def clean_title(t):
    """&middot; 같은 표기를 글자로 바꾸고, '보도자료(…)' 처럼 감싼 제목은 안쪽만 남긴다."""
    t = re.sub(r"\s+", " ", html.unescape(html.unescape(str(t or "")))).strip()
    m = re.match(r"^보도자료\s*(?:제공)?\s*\((.+)\)$", t)
    return m.group(1).strip() if m else t


def kst_today():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).date()


def match(title, kw):
    """제목에 검색어의 낱말이 모두 들어 있는지."""
    t = squash(title)
    for n in NOISE:
        t = t.replace(n, "")
    t = t.lower()
    words = [squash(w).lower() for w in kw.split()]
    return bool(words) and all(w in t for w in words)


def issues_for(title, cfg):
    """제목에 맞는 쟁점 목록과, 처음 맞은 검색어."""
    hit, first = [], ""
    for iid, c in cfg["issues"].items():
        for kw in c.get("kw", []):
            if match(title, kw):
                hit.append(iid)
                first = first or kw
                break
    return hit, first


# ---------------------------------------------------------------- RSS (국토교통부·제주도·자치경찰단)
# 제주도청·자치경찰단 RSS는 누리집 담당 부서의 동의를 받아 연계한다(2026-12-16 확인).
FEEDS = [
    {"src": "제주특별자치도", "area": "제주특별자치도", "url": "https://www.jeju.go.kr/news/bodo/list.htm?act=rss"},
    {"src": "제주자치경찰단", "area": "제주자치경찰단", "url": "https://www.jjpolice.go.kr/jjpolice/notice/traffic.htm?act=rss"},
    {"src": "국토교통부", "area": "국토교통부", "url": "https://www.molit.go.kr/dev/board/board_rss.jsp?rss_id=NEWS"},
]


def rss_date(block):
    """dc:date, pubDate 등에서 날짜(YYYY-MM-DD)를 꺼낸다."""
    for name in ("dc:date", "pubDate", "date", "updated", "published"):
        m = re.search(r"<%s[^>]*>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</%s>" % (name, name), block, re.S)
        if not m:
            continue
        v = m.group(1).strip()
        n = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", v)
        if n:
            return "%s-%02d-%02d" % (n.group(1), int(n.group(2)), int(n.group(3)))
        try:
            d = email.utils.parsedate_to_datetime(v)
            if d.tzinfo:
                d = d.astimezone(datetime.timezone(datetime.timedelta(hours=9)))
            return d.date().isoformat()
        except Exception:
            pass
    return ""


def fetch_feed(feed, cfg):
    """RSS 하나를 받아 (쟁점에 해당하는 글 목록, 받은 글 수)를 돌려준다."""
    out = []
    try:
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        req = urllib.request.Request(feed["url"], headers={"User-Agent": UA, "Accept": "*/*", "Accept-Language": "ko-KR,ko;q=0.9"})
        with op.open(req, timeout=40) as r:
            raw = r.read()
    except Exception as e:
        errors.append("%s RSS: %s %s" % (feed["src"], type(e).__name__, str(e)[:60]))
        return out, 0
    enc = re.search(rb"encoding=[\"']([\w-]+)", raw[:200])
    xml = raw.decode(enc.group(1).decode() if enc else "utf-8", "replace")
    items = re.findall(r"<item[ >].*?</item>", xml, re.S)
    if not items:
        log("  %s: 글이 없습니다(응답 %d바이트, 시작 부분: %s)" % (feed["src"], len(raw), re.sub(r"\s+", " ", xml[:80])))

    def tag(block, name):
        m = re.search(r"<%s[^>]*>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</%s>" % (name, name), block, re.S)
        return html.unescape(m.group(1)).strip() if m else ""

    host = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(feed["url"]))
    for b in items:
        title = clean_title(tag(b, "title"))
        link = tag(b, "link").strip()
        if link.startswith("/"):
            link = host + link
        if feed["src"] == "국토교통부":
            mid = re.search(r"[?&]id=(\d+)", link)
            link = "https://www.molit.go.kr/USR/NEWS/m_71/dtl.jsp?id=" + mid.group(1) if mid else ""
        if not title or not link.startswith("http"):
            continue
        hit, kw = issues_for(title, cfg)
        if not hit:
            continue
        out.append({"src": feed["src"], "area": feed["area"], "dept": tag(b, "author") or tag(b, "dc:creator"),
                    "title": title, "url": link, "date": rss_date(b), "issues": hit, "kw": kw})
    return out, len(items)


# ---------------------------------------------------------------- 지방정부 공공문서 API
def api_call(key, **params):
    global calls
    q = {"serviceKey": key, "type": "JSON", "pageNo": 1, "numOfRows": 100}
    q.update(params)
    last = ""
    for attempt in range(3):
        calls += 1
        try:
            with urllib.request.urlopen(API + "?" + urllib.parse.urlencode(q), timeout=45) as r:
                text = r.read().decode("utf-8", "replace")
            if text.lstrip().startswith("{"):
                d = json.loads(text)
                body = d.get("body") or {}
                items = body.get("items") or {}
                items = items.get("item") if isinstance(items, dict) else items
                if isinstance(items, dict):
                    items = [items]
                return int(body.get("totalCount") or 0), items or []
            last = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))[:80]
            if "LIMITED" in text or "EXCEEDS" in text:
                break  # 하루 호출 한도 초과: 더 부르지 않는다
        except Exception as e:
            last = type(e).__name__
        time.sleep(3 + 3 * attempt)
    errors.append("지자체 API '%s': %s" % (params.get("docTtl", ""), last))
    return None, []


def fetch_local(cfg, key):
    out, seen = [], set()
    # 검색어마다 가장 긴 낱말 하나로 제목 검색을 하고, 받은 뒤 전체 낱말로 다시 걸러 낸다
    terms = []
    for c in cfg["issues"].values():
        for kw in c.get("kw", []):
            w = max(kw.split(), key=len)
            if w not in terms:
                terms.append(w)
    limited = False
    for w in terms:
        if limited:
            break
        for page in range(1, API_PAGES + 1):
            total, items = api_call(key, docTtl=w, pageNo=page)
            if total is None:
                if errors and ("LIMITED" in errors[-1] or "EXCEEDS" in errors[-1]):
                    limited = True
                break
            for it in items:
                url = str(it.get("orgnlUrl") or "").strip()
                title = clean_title(it.get("docTtl"))
                if not url or not title or url in seen or str(it.get("delYn") or "N") == "Y":
                    continue
                hit, kw = issues_for(title, cfg)
                if not hit:
                    continue
                seen.add(url)
                d = re.sub(r"\D", "", str(it.get("pstgDt") or ""))[:8]
                out.append({"src": "지자체", "area": str(it.get("lclgvNm") or ""), "dept": str(it.get("tkcgDeptNm") or ""),
                            "title": title, "url": url,
                            "date": "%s-%s-%s" % (d[:4], d[4:6], d[6:8]) if len(d) == 8 else "",
                            "issues": hit, "kw": kw})
            if not items or page * 100 >= total:
                break
            time.sleep(0.5)
        time.sleep(0.5)
    return out, len(terms)


# ---------------------------------------------------------------- 실행
def main():
    with open(CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)
    today = kst_today()
    try:
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f).get("items", [])
    except (OSError, ValueError):
        old = []

    log("1/2 보도자료 RSS")
    molit = []
    for feed in FEEDS:
        got, n_feed = fetch_feed(feed, cfg)
        molit += got
        log("  %s: 받은 글 %d건 중 교통 쟁점 해당 %d건" % (feed["src"], n_feed, len(got)))

    key = os.environ.get("DATA_GO_KR_KEY", "").strip()
    local = []
    if key:
        log("2/2 지방정부 공공문서 API")
        local, n_terms = fetch_local(cfg, key)
        log("  검색어 %d개, 해당 %d건 (호출 %d회)" % (n_terms, len(local), calls))
    else:
        log("2/2 DATA_GO_KR_KEY 가 없어 지자체 보도자료는 건너뜁니다.")

    for e in errors[:15]:
        log("  실패: " + e)

    # 이전 수집분에 더해 쌓는다(같은 주소는 새 것으로 교체). 쟁점 분류는 현재 검색어 기준으로 다시 매긴다.
    by_url = {}
    for it in old:
        it["title"] = clean_title(it.get("title"))
        hit, kw = issues_for(it["title"], cfg)
        if hit and it.get("url"):
            it["issues"], it["kw"] = hit, kw
            by_url[it["url"]] = it
    known = set(by_url)
    for it in molit + local:
        by_url[it["url"]] = it
    cutoff = (today - datetime.timedelta(days=KEEP_DAYS)).isoformat()
    items = [it for it in by_url.values() if not it.get("date") or it["date"] >= cutoff]
    items.sort(key=lambda x: (x.get("date", ""), x.get("url", "")), reverse=True)

    if not molit and not local and errors:
        log("새로 받은 것이 없고 실패가 있어 저장하지 않습니다.")
        return 1

    per_issue = {}
    for it in items:
        for iid in it["issues"]:
            per_issue[iid] = per_issue.get(iid, 0) + 1
    data = {
        "schema": "jeju-policy-press",
        "updatedAt": today.isoformat(),
        "source": "제주특별자치도·제주자치경찰단·국토교통부 RSS · 공공데이터포털 지방정부 공공문서 통합정보",
        "counts": {"total": len(items), "jeju": sum(1 for i in items if i["src"].startswith("제주")),
                   "molit": sum(1 for i in items if i["src"] == "국토교통부"),
                   "local": sum(1 for i in items if i["src"] == "지자체"),
                   "areas": len(set(i["area"] for i in items if i["src"] == "지자체")), "perIssue": per_issue},
        "items": items,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    log("저장 완료: 모두 %d건 (이번에 새로 %d건 / 제주 %d · 국토교통부 %d · 타 지자체 %d건, %d곳)" % (
        len(items), sum(1 for i in items if i["url"] not in known), data["counts"]["jeju"], data["counts"]["molit"],
        data["counts"]["local"], data["counts"]["areas"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
