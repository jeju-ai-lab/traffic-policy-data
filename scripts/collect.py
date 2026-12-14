#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""법제처 국가법령정보 공동활용 Open API 수집기.

config/targets.json 의 검색어·조문 목록으로 법령 조문, 자치법규, 판례, 법령해석례,
행정규칙을 받아 docs/data/auto.json 으로 저장한다. 결과 형식은 교통정책 지원플랫폼의
'자동 대조 결과 불러오기'가 받는 형식(schema: jeju-policy-autocheck)이다.

인증값(OC)은 환경변수 LAW_OC 로만 받는다. 주소에 OC가 들어가므로 주소는 출력하지 않는다.
표준 라이브러리만 사용한다.
"""
import datetime
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config", "targets.json")
OUT_DIR = os.path.join(ROOT, "docs", "data")
OUT = os.path.join(OUT_DIR, "auto.json")
META = os.path.join(OUT_DIR, "meta.json")
STATE = os.path.join(ROOT, "state", "law_hash.json")

BASE = "https://www.law.go.kr/DRF/"
PAUSE = 0.1           # 호출 사이 쉬는 시간(초)
WORKERS = 2           # 동시에 보내는 호출 수(법제처 서버에 부담을 주지 않도록 작게 유지)
ORD_MAX_PAGES = 10    # 자치법규 검색어 하나당 최대 1,000건
CASE_MAX = 8          # 판례: 검색어 하나당 건수
EXPC_MAX = 5          # 해석례: 검색어 하나당 건수
GUIDE_MAX = 40        # 행정규칙: 검색어 하나당 건수

calls = 0
errors = []
shapes_shown = set()
lock = threading.Lock()
T0 = time.time()


def log(msg):
    print(msg, flush=True)


def stamp():
    return "(%d초 경과)" % (time.time() - T0)


def pmap(fn, items):
    """여러 건을 동시에 호출하되 결과 순서는 입력 순서대로 돌려준다."""
    items = list(items)
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        return dict(zip(items, ex.map(fn, items)))


# ---------------------------------------------------------------- 호출
def call(endpoint, params, label):
    """API를 호출해 JSON(dict)을 돌려준다. 실패하면 None."""
    global calls
    oc = os.environ.get("LAW_OC", "").strip()
    q = dict(params)
    q["OC"] = oc
    q["type"] = "JSON"
    url = BASE + endpoint + "?" + urllib.parse.urlencode(q)
    last = ""
    for attempt in range(3):
        try:
            with lock:
                calls += 1
            req = urllib.request.Request(url, headers={"User-Agent": "traffic-policy-data collector"})
            with urllib.request.urlopen(req, timeout=40) as r:
                raw = r.read()
            time.sleep(PAUSE)
            text = raw.decode("utf-8", "replace").strip()
            if not text.startswith("{") and not text.startswith("["):
                last = "JSON이 아닌 응답(%d바이트)" % len(raw)
                time.sleep(1.5 * (attempt + 1))
                continue
            return json.loads(text)
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
        except Exception as e:  # 연결 실패, 시간 초과, JSON 오류 등
            last = type(e).__name__
        time.sleep(1.5 * (attempt + 1))
    with lock:
        errors.append("%s: %s" % (label, last))
    return None


# ---------------------------------------------------------------- 응답 해석 도구
def norm_key(k):
    return re.sub(r"[\s_]", "", str(k))


def get(d, *names):
    """필드명 후보 중 먼저 맞는 값을 문자열로 돌려준다(공백·밑줄 차이는 무시)."""
    if not isinstance(d, dict):
        return ""
    table = {norm_key(k): v for k, v in d.items()}
    for n in names:
        v = table.get(norm_key(n))
        if v not in (None, "", [], {}):
            return flat(v).strip()
    return ""


def flat(v):
    """문자열·목록·중첩 목록을 한 문자열로."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "\n".join(x for x in (flat(i) for i in v) if x)
    if isinstance(v, dict):
        return "\n".join(x for x in (flat(i) for i in v.values()) if x)
    return str(v)


def as_list(v):
    if v is None or v == "":
        return []
    return v if isinstance(v, list) else [v]


def find_root(obj):
    """totalCnt 가 들어 있는 사전을 찾는다."""
    if isinstance(obj, dict):
        if any(norm_key(k).lower() == "totalcnt" for k in obj):
            return obj
        for v in obj.values():
            r = find_root(v)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_root(v)
            if r is not None:
                return r
    return None


def items_of(obj, id_hint, label):
    """목록 조회 응답에서 (전체건수, 항목 목록)을 꺼낸다. 결과가 1건이면 사전 하나로 오기도 한다."""
    root = find_root(obj)
    if root is None:
        if label not in shapes_shown:
            shapes_shown.add(label)
            log("  [형식 확인 필요] %s 응답 최상위 키: %s" % (label, list(obj)[:8] if isinstance(obj, dict) else type(obj).__name__))
        return 0, []
    total = 0
    for k, v in root.items():
        if norm_key(k).lower() == "totalcnt":
            try:
                total = int(str(v).strip() or 0)
            except ValueError:
                total = 0
    found = []
    for k, v in root.items():
        if isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
            found = v
            break
        if isinstance(v, dict) and any(id_hint in norm_key(x) for x in v):
            found = [v]
            break
    if label not in shapes_shown:
        shapes_shown.add(label)
        log("  [형식] %s: 전체 %d건, 항목 필드 %s" % (label, total, list(found[0])[:14] if found else "없음"))
    return total, found


def find_key(obj, name):
    """중첩 구조에서 이름이 name 인 값을 처음 만나는 대로 돌려준다."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if norm_key(k) == name:
                return v
        for v in obj.values():
            r = find_key(v, name)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, name)
            if r is not None:
                return r
    return None


def ymd(s):
    """20240704, 2024.07.04, 2024. 7. 4. → 2024-07-04"""
    p = re.findall(r"\d+", str(s or ""))
    if len(p) == 1 and len(p[0]) == 8:
        return "%s-%s-%s" % (p[0][:4], p[0][4:6], p[0][6:])
    if len(p) >= 3 and len(p[0]) == 4:
        return "%s-%02d-%02d" % (p[0], int(p[1]), int(p[2]))
    return ""


def kdate(iso):
    """2024-07-04 → 2024. 7. 4."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
    return "%s. %d. %d." % (m.group(1), int(m.group(2)), int(m.group(3))) if m else ""


def squash(s):
    return re.sub(r"[\s·ㆍ‧・]", "", str(s or ""))


# ---------------------------------------------------------------- 1. 법령 조문
def article_no(unit):
    n = get(unit, "조문번호")
    if not n or not re.sub(r"\D", "", n):
        return ""
    n = str(int(re.sub(r"\D", "", n)))
    b = re.sub(r"\D", "", get(unit, "조문가지번호"))
    return "제%s조" % n + ("의%d" % int(b) if b and int(b) > 0 else "")


def article_text(unit):
    parts = [get(unit, "조문내용")]
    for hang in as_list(find_child(unit, "항")):
        if not isinstance(hang, dict):
            parts.append(flat(hang))
            continue
        parts.append(get(hang, "항내용"))
        for ho in as_list(find_child(hang, "호")):
            if not isinstance(ho, dict):
                parts.append(flat(ho))
                continue
            parts.append(get(ho, "호내용"))
            for mok in as_list(find_child(ho, "목")):
                parts.append(get(mok, "목내용") if isinstance(mok, dict) else flat(mok))
    lines = []
    for p in parts:
        for ln in str(p or "").split("\n"):
            ln = re.sub(r"[ \t　]+", " ", ln).strip()
            if ln:
                lines.append(ln)
    return "\n".join(lines)


def find_child(d, name):
    if not isinstance(d, dict):
        return None
    for k, v in d.items():
        if norm_key(k) == name:
            return v
    return None


# 옛 법령명 → 현재 법령명. config/targets.json 의 lawAliases 에 적으면 여기에 더해진다.
ALIASES = {
    "지방자치분권 및 지역균형발전에 관한 특별법": "지방자치분권 및 균형성장에 관한 특별법",  # 2026년 제명 변경
}


def fetch_law(name):
    """법령 하나의 조문 전체를 {조문번호: 본문} 으로 돌려준다. 못 찾으면 None.

    이름이 바뀐 법령은 현재 이름으로 찾되, 결과는 플랫폼이 인용하는 옛 이름 그대로 돌려준다.
    """
    law = ALIASES.get(name, name)
    res = call("lawSearch.do", {"target": "law", "query": law, "display": 100}, "법령 검색 " + law)
    total, items = items_of(res, "법령일련번호", "법령 목록") if res else (0, [])
    hit = None
    for it in items:
        if squash(get(it, "법령명한글", "법령명_한글", "법령명")) == squash(law):
            hit = it
            break
    mst = get(hit, "법령일련번호") if hit else ""
    if not mst:
        names = [get(it, "법령명한글", "법령명_한글", "법령명") for it in items[:6]]
        log("  법령 못 찾음: %s (검색 결과 %d건, 후보: %s)" % (law, total, " / ".join(names) or "없음"))
        return None
    body = call("lawService.do", {"target": "law", "MST": mst}, "법령 본문 " + law)
    units = as_list(find_key(body, "조문단위")) if body else []
    arts = {}
    for u in units:
        if not isinstance(u, dict):
            continue
        if get(u, "조문여부") and get(u, "조문여부") != "조문":
            continue  # 편·장·절 제목은 건너뜀
        no = article_no(u)
        if no and no not in arts:
            arts[no] = article_text(u)
    return arts


def collect_laws(keys):
    """'법령명|제N조' 목록 → (조문 본문 사전, 찾지 못한 목록)"""
    by_law = {}
    for k in keys:
        law, _, no = k.partition("|")
        by_law.setdefault(law, []).append(no)
    got = pmap(fetch_law, sorted(by_law))
    texts, missing = {}, []
    for law, nos in sorted(by_law.items()):
        arts = got.get(law)
        for no in nos:
            if arts is None:
                missing.append({"law": law, "no": no, "msg": "법령을 찾지 못함"})
            elif arts.get(no):
                texts[law + "|" + no] = arts[no]
            else:
                missing.append({"law": law, "no": no, "msg": "조문을 찾지 못함(삭제·이동 가능)"})
    return texts, missing


def diff_laws(texts, today):
    """지난 실행 때의 조문과 비교해 바뀐 조문을 찾는다."""
    try:
        with open(STATE, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        prev = {}
    old = prev.get("hash", {})
    log_prev = prev.get("changed", [])
    now = {k: hashlib.sha256(re.sub(r"\s+", "", v).encode("utf-8")).hexdigest()[:16] for k, v in texts.items()}
    fresh = []
    for k, h in sorted(now.items()):
        if k in old and old[k] != h:
            law, _, no = k.partition("|")
            title = re.match(r"제[\d조의]+\(([^)]*)\)", texts[k])
            fresh.append({"law": law, "no": no, "title": title.group(1) if title else "", "date": today})
    # 개정 알림은 90일 동안 유지
    cutoff = (datetime.date.fromisoformat(today) - datetime.timedelta(days=90)).isoformat()
    keep = [c for c in log_prev if c.get("date", "") >= cutoff and not any(c["law"] == f["law"] and c["no"] == f["no"] for f in fresh)]
    changed = fresh + keep
    merged = dict(old)
    merged.update(now)
    return changed, {"hash": merged, "changed": changed, "updatedAt": today}, len(fresh)


# ---------------------------------------------------------------- 2. 자치법규
STOP = {"조례", "및", "등", "에", "관한"}


def title_hit(title, area, kw):
    """자치법규명에 검색어의 낱말이 모두 들어 있는지 본다.

    법제처 검색은 비슷한 낱말까지 넓게 돌려주므로 한 번 걸러 낸다. 지자체 이름은 빼고 본다
    ('평택시'의 '택시'가 검색어 '택시'에 걸리는 것을 막기 위함).
    """
    t = squash(title)
    for part in str(area or "").split():
        t = t.replace(squash(part), "", 1)
    words = [re.sub(r"의$", "", w) for w in kw.split() if w not in STOP]
    return all(squash(w) in t for w in words if w)


def fetch_ordin(kw):
    out, seen = [], set()
    for page in range(1, ORD_MAX_PAGES + 1):
        res = call("lawSearch.do", {"target": "ordin", "query": kw, "display": 100, "page": page, "sort": "ddes"},
                   "자치법규 '%s'" % kw)
        if not res:
            break
        total, items = items_of(res, "자치법규일련번호", "자치법규 목록")
        for it in items:
            seq = get(it, "자치법규일련번호")
            title = get(it, "자치법규명")
            if not seq or not title or seq in seen:
                continue
            seen.add(seq)
            area = get(it, "지자체기관명")
            if not title_hit(title, area, kw):
                continue
            knd = get(it, "자치법규종류") or "조례"
            date = ymd(get(it, "공포일자"))
            no = get(it, "공포번호")
            no = ("제%s호" % no) if no and not no.startswith("제") else no
            out.append({
                "area": area,
                "kind": "조례" if knd == "조례" else "규칙·고시",
                "item": "관련 자치법규(자동 검색)", "title": title, "article": "",
                "level": "광역" if area and " " not in area.strip() else "기초",
                "text": "검색어 '%s' · %s · 공포 %s %s" % (kw, knd, kdate(date), no),
                "url": "https://www.law.go.kr/LSW/ordinInfoP.do?ordinSeq=%s&chrClsCd=010202" % seq,
                "date": date, "source": "자동검색",
            })
        if not items or page * 100 >= total:
            break
    return out


# ---------------------------------------------------------------- 3. 판례·해석례
def fetch_prec(kw):
    res = call("lawSearch.do", {"target": "prec", "query": kw, "search": 2, "display": CASE_MAX}, "판례 '%s'" % kw)
    total, items = items_of(res, "판례일련번호", "판례 목록") if res else (0, [])
    out = []
    for it in items[:CASE_MAX]:
        seq = get(it, "판례일련번호")
        if not seq:
            continue
        date = ymd(get(it, "선고일자"))
        out.append({"area": "", "kind": "판례", "item": "", "title": get(it, "사건명"),
                    "article": get(it, "사건번호"),
                    "text": "자동 검색 '%s' · %s · %s" % (kw, get(it, "법원명"), date),
                    "url": "https://www.law.go.kr/LSW/precInfoP.do?precSeq=%s" % seq,
                    "date": date, "source": "자동검색", "kw": kw})
    return out


def fetch_expc(kw):
    res = call("lawSearch.do", {"target": "expc", "query": kw, "display": EXPC_MAX, "sort": "ddes"}, "해석례 '%s'" % kw)
    total, items = items_of(res, "법령해석례일련번호", "해석례 목록") if res else (0, [])
    out = []
    for it in items[:EXPC_MAX]:
        seq = get(it, "법령해석례일련번호")
        if not seq:
            continue
        date = ymd(get(it, "회신일자"))
        org = get(it, "회신기관명")
        out.append({"area": "", "kind": "해석례", "item": "", "title": get(it, "안건명"),
                    "article": ("%s %s" % (org, get(it, "안건번호"))).strip(),
                    "text": "자동 검색 '%s' · %s · %s" % (kw, org, date),
                    "url": "https://www.law.go.kr/LSW/expcInfoP.do?expcSeq=%s" % seq,
                    "date": date, "source": "자동검색", "kw": kw})
    return out


# ---------------------------------------------------------------- 4. 행정규칙
BARE_KINDS = {"훈령", "예규", "고시", "공고", "지침", "기타", "규정", "규칙"}  # 기관명이 안 붙은 종류


def fetch_guides(kw):
    res = call("lawSearch.do", {"target": "admrul", "query": kw, "display": GUIDE_MAX, "sort": "ddes"}, "행정규칙 '%s'" % kw)
    total, items = items_of(res, "행정규칙일련번호", "행정규칙 목록") if res else (0, [])
    out = []
    for it in items[:GUIDE_MAX]:
        seq = get(it, "행정규칙일련번호")
        name = get(it, "행정규칙명")
        if not seq or not name:
            continue
        org = get(it, "소관부처명")
        knd = get(it, "행정규칙종류")
        no = get(it, "발령번호")
        out.append({
            "name": name,
            "kind": org + knd if (org and knd in BARE_KINDS) else knd,
            "no": ("제%s호" % no) if no and not no.startswith("제") else no,
            "date": ymd(get(it, "발령일자")),
            "efYd": kdate(ymd(get(it, "시행일자"))),
            "org": org,
            "url": "https://www.law.go.kr/LSW/admRulInfoP.do?admRulSeq=%s" % seq,
            "type": "행정규칙", "kw": kw,
        })
    return out


def uniq(seq):
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def assemble(issues, field, fetched):
    """검색어별 결과를 이슈별 기록으로 묶는다(이슈 안에서 같은 주소는 한 번만)."""
    out = []
    for iid, c in issues.items():
        seen = set()
        for kw in c.get(field, []):
            for sources in fetched:
                for row in sources.get(kw, []):
                    if row["url"] in seen:
                        continue
                    seen.add(row["url"])
                    r = {"issue": iid}
                    r.update(row)
                    out.append(r)
    return out


# ---------------------------------------------------------------- 실행
def main():
    if not os.environ.get("LAW_OC", "").strip():
        log("LAW_OC 환경변수가 없습니다.")
        return 1
    with open(CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)
    ALIASES.update(cfg.get("lawAliases", {}))
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).date().isoformat()  # 한국 날짜
    issues = cfg.get("issues", {})
    law_keys = cfg.get("laws", [])

    log("1/4 법령 조문 %d개 대조" % len(law_keys))
    texts, missing = collect_laws(law_keys)
    changed, state, n_fresh = diff_laws(texts, today)
    log("  확인 %d/%d, 이번에 바뀐 조문 %d개 %s" % (len(texts), len(law_keys), n_fresh, stamp()))

    ord_kws = uniq(kw for c in issues.values() for kw in c.get("ordKw", []))
    log("2/4 자치법규 검색 (검색어 %d개)" % len(ord_kws))
    records = assemble(issues, "ordKw", [pmap(fetch_ordin, ord_kws)])
    n_ord = len(records)
    log("  %d건 %s" % (n_ord, stamp()))

    case_kws = uniq(kw for c in issues.values() for kw in c.get("caseKw", []))
    log("3/4 판례·법령해석례 검색 (검색어 %d개)" % len(case_kws))
    records += assemble(issues, "caseKw", [pmap(fetch_prec, case_kws), pmap(fetch_expc, case_kws)])
    n_case = len(records) - n_ord
    log("  %d건 %s" % (n_case, stamp()))

    guide_kws = uniq(kw for c in issues.values() for kw in c.get("guideKw", []))
    log("4/4 행정규칙 검색 (검색어 %d개)" % len(guide_kws))
    got = pmap(fetch_guides, guide_kws)
    guides = {}
    for iid, c in issues.items():
        rows, seen = [], set()
        for kw in c.get("guideKw", []):
            for g in got.get(kw, []):
                if g["url"] not in seen:
                    seen.add(g["url"])
                    rows.append(g)
        if rows:
            guides[iid] = rows
    n_guide = sum(len(v) for v in guides.values())
    log("  %d건 %s" % (n_guide, stamp()))

    log("호출 %d회, 실패 %d회" % (calls, len(errors)))
    for e in errors[:20]:
        log("  실패: " + e)

    # 결과가 비정상이면 기존 파일을 덮어쓰지 않는다
    if law_keys and len(texts) < len(law_keys) * 0.5:
        log("법령 조문을 절반도 받지 못해 저장하지 않습니다.")
        return 1
    if n_ord == 0:
        log("자치법규가 한 건도 없어 저장하지 않습니다.")
        return 1
    if calls and len(errors) > calls * 0.2:
        log("실패한 호출이 20%를 넘어 저장하지 않습니다.")
        return 1

    renamed = [{"law": a, "to": b} for a, b in sorted(ALIASES.items()) if any(k.startswith(a + "|") for k in law_keys)]
    counts = {"laws": len(texts), "lawsTotal": len(law_keys), "ordin": n_ord, "cases": n_case, "guides": n_guide}
    data = {
        "schema": "jeju-policy-autocheck",
        "checkedAt": today,
        "source": "법제처 Open API (GitHub Actions)",
        "mode": "api",
        "lawCheck": {"total": len(law_keys), "ok": len(texts), "issues": missing, "changed": changed, "renamed": renamed},
        "records": records,
        "lawTexts": texts,
        "guides": guides,
        "counts": counts,
    }
    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    with open(META, "w", encoding="utf-8") as f:
        json.dump({"checkedAt": today, "counts": counts, "changed": changed, "missing": missing, "renamed": renamed,
                   "failedCalls": len(errors)}, f, ensure_ascii=False, indent=1)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)
    log("저장 완료: docs/data/auto.json (%d KB)" % (os.path.getsize(OUT) // 1024))
    return 0


if __name__ == "__main__":
    sys.exit(main())
