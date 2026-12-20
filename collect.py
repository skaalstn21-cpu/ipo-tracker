"""공모주 오버행·수요예측 수집기.

38커뮤니케이션(일정·수요예측·시세)과 아이피오스탁(주주별 보호예수)을 읽어
docs/data.json 을 만든다. GitHub Actions에서 매일 실행된다.
"""
import hashlib, json, os, re, sys, time, datetime as dt, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import holidays

ROOT = Path(__file__).parent
OUT = ROOT / "docs" / "data.json"
PROFILES = ROOT / "profiles.json"       # 직접 쓴 기업 소개. 없는 종목은 출처의 첫 문장을 쓴다
KST = dt.timezone(dt.timedelta(hours=9))
TODAY = dt.datetime.now(KST).date()
WINDOW_DAYS = 190            # 새로 편입할 상장 종목: 상장 후 약 6개월 이내 (6개월 락업까지 추적)
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
W38 = "http://www.38.co.kr/html/fund/"
IPS = "http://www.ipostock.co.kr/"
CACHE = os.environ.get("IPO_CACHE")     # 개발용: 받은 페이지를 재사용할 폴더
WORKERS = 4                             # 상대 사이트에 부담을 주지 않도록 동시 접속은 4개까지


# ---------- 공통 ----------
def fetch(url, tries=3):
    f = Path(CACHE) / hashlib.md5(url.encode()).hexdigest() if CACHE else None
    if f and f.exists():
        b = f.read_bytes()
    else:
        for i in range(tries):
            try:
                b = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read()
                time.sleep(0.3)
                break
            except Exception as e:
                if i == tries - 1:
                    raise
                print("재시도", url, e, file=sys.stderr)
                time.sleep(3 * (i + 1))
        if f:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b)
    return b.decode("utf-8" if b"charset=utf-8" in b[:3000].lower() else "cp949", "replace")


def strip(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>|&nbsp;", " ", s)).strip()


def lines(t):
    t = re.sub(r"(?s)<script.*?</script>|<style.*?</style>|<!--.*?-->", "", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"(?i)</t[dh]>", "|", t)
    t = re.sub(r"(?i)</tr>|<br ?/?>", "\n", t)
    t = re.sub(r"<[^>]+>|&nbsp;", " ", t)
    out = []
    for l in t.split("\n"):
        c = [re.sub(r"\s+", " ", x).strip() for x in l.split("|")]
        if any(c):
            out.append(c)
    return out


def num(s):
    m = re.search(r"-?[\d,]+(?:\.\d+)?", s or "")
    if not m:
        return None
    v = float(m[0].replace(",", ""))
    return int(v) if v == int(v) else v


def iso(s):
    m = re.search(r"(\d{4})[./](\d{1,2})[./](\d{1,2})", s or "")
    return dt.date(*map(int, m.groups())).isoformat() if m else None


def norm(n):
    return re.sub(r"\(구\..*?\)|\(주\)|㈜|\s|\.+$", "", n)


# ---------- 거래일 ----------
_HOL = holidays.country_holidays("KR", years=range(TODAY.year - 1, TODAY.year + 5))


def is_trading(d):
    if d.weekday() >= 5 or d in _HOL or (d.month, d.day) == (5, 1):
        return False
    last = dt.date(d.year, 12, 31)          # 연말 휴장일 = 그 해 마지막 평일
    while last.weekday() >= 5 or last in _HOL:
        last -= dt.timedelta(1)
    return d != last


def next_trading(d):
    while not is_trading(d):
        d += dt.timedelta(1)
    return d


def add_period(d, n, unit):
    if unit == "일":
        return d + dt.timedelta(n)
    y, m = divmod(d.year * 12 + d.month - 1 + n * (12 if unit == "년" else 1), 12)
    for day in (d.day, 30, 29, 28):
        try:
            return dt.date(y, m + 1, day)
        except ValueError:
            pass


# ---------- 38커뮤니케이션 ----------
def list38(o, pages):
    with ThreadPoolExecutor(WORKERS) as ex:
        texts = list(ex.map(lambda p: fetch(f"{W38}index.htm?o={o}&page={p}"), range(1, pages + 1)))
    for t in texts:
        for r in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", t):
            m = re.search(r"no=(\d+)", r)
            c = [strip(x) for x in re.findall(r"(?s)<td[^>]*>(.*?)</td>", r)]
            if m and len(c) >= 7:
                yield m[1], c


def about(txt):
    """출처의 사업현황에서 첫 문장만 짧게 뽑는다. 직접 쓴 소개가 없는 새 종목에 쓴다."""
    m = re.search(r"1\. ?사업 ?(?:현황|의 ?개요|개요)[ |\-]*", txt)
    if not m:
        return None
    t = re.split(r"(?<=다)\. |2\. ?매출", txt[m.end():m.end() + 900].replace("|", " "))[0]
    t = re.sub(r"\([^()]*\)", "", t)
    t = re.sub(r"^\s*(?:당사는|사는|동사는)\s*", "", re.sub(r"\s+", " ", t)).strip(" .-")
    if len(t) < 15:
        return None
    return t + "." if len(t) <= 120 else t[:117].rsplit(" ", 1)[0] + "…"


def price_dist(txt, band):
    """가격대별 신청수량. 사이트 표기가 제각각이라 라벨 속 가격을 밴드와 비교해 분류한다."""
    i = txt.find("단순경쟁")
    i = txt.find("비율(%) |", i) if i > 0 else -1
    if i < 0 or not band:
        return None
    seg = txt[i + len("비율(%) |"):i + 1500]
    j = seg.find("| 합계 |")
    if j < 0:
        return None
    lo, hi = band
    out = dict.fromkeys(("미제시", "상단초과", "상단", "밴드내", "하단", "하단미만", "기타"), 0)
    for lab, qty in re.findall(r"([^|]+) \| (?:[\d,]+|-) \| ([\d,]+|-) \| (?:[\d.,]+ ?%|-) ?(?=\||$)", seg[:j + 1]):
        ps = [num(p) for p in re.findall(r"[\d,]{3,}(?= ?원)", lab)]
        if "미제시" in lab: k = "미제시"
        elif len(ps) >= 2: k = "밴드내"
        elif not ps: k = "기타"
        elif "초과" in lab: k = "상단초과" if ps[0] >= hi else "밴드내"
        elif "미만" in lab: k = "하단미만" if ps[0] <= lo else "밴드내"
        elif ps[0] >= hi: k = "상단"
        elif ps[0] == lo: k = "하단"
        else: k = "하단미만" if ps[0] < lo else "밴드내"
        out[k] += num(qty) or 0
    return out if sum(out.values()) else None


def detail38(no):
    t = fetch(f"{W38}?o=v&no={no}")
    flat = [x for row in lines(t) for x in row if x]
    d = {}

    def after(label, k=1, start=0):
        for i in range(start, len(flat)):
            if flat[i] == label:
                return flat[i + k] if i + k < len(flat) else None

    d["market"], d["code"], d["sector"] = after("시장구분"), after("종목코드"), after("업종")
    d["lead"] = after("주간사")
    band = re.findall(r"[\d,]{3,}", after("희망공모가액") or "")
    if len(band) >= 2:
        d["band"] = [num(band[0]), num(band[1])]
    d["price"] = num(after("확정공모가"))
    d["offer_shares"] = num(after("총공모주식수"))
    d["retail_comp"] = num(after("청약경쟁률"))
    for k, lab in (("forecast", "수요예측일"), ("subscribe", "공모청약일")):
        s = after(lab) or ""
        ds = re.findall(r"\d{4}\.\d{2}\.\d{2}", s)
        if ds:
            d[k] = [iso(ds[0]), iso(ds[-1])]
    d["listing"] = iso(after("상장일"))
    d["inst_comp"] = num(after("기관경쟁률"))

    # 의무보유확약 신청수량
    txt = " | ".join(flat)
    com = {}
    i = txt.find("신청수량(단위:주)")
    if i > 0:
        seg = txt[i:i + 500]
        for lab in ("6개월", "3개월", "1개월", "15일"):
            m = re.search(lab + r" 확약 \| ([\d,]+)", seg)
            if m:
                com[lab] = num(m[1])
        m = re.search(r"합계 \| ([\d,]+)", seg)
        if m and com:
            d["commit_applied"] = {"by": com, "total": num(m[1])}
    # 참여건수 / 총 신청수량 / 가격분포
    m = re.search(r"단순경쟁 (?:률 )?(?:\| )?.*?([\d,]+) \| ([\d,]+) \| ([\d,.]+) ?: ?1", txt)
    if m:
        d["inst_n"], d["inst_qty"] = num(m[1]), num(m[2])
        d["inst_comp"] = num(m[3])
    d["about"] = about(txt)
    d["dist"] = price_dist(txt, d.get("band"))
    return d


# ---------- 아이피오스탁: 보호예수 ----------
def find_ips(name):
    key = norm(name)
    t = fetch(IPS + "sub05/company01.asp?str2=" + urllib.parse.quote(key))
    for h, a in re.findall(r'(?s)<a[^>]*href="?([^">]*view_pg[^">]*)"?[^>]*>(.*?)</a>', t):
        c, raw = re.search(r"code=(\w+)", h), re.sub(r"<[^>]+>|\s+", "", a)
        if c and raw and (norm(raw) == key or (raw.endswith("..") and key.startswith(raw.rstrip(".")))):
            return c[1]


def parse_period(text, holder):
    """보호예수 기간 표기 → {n, unit} / {until} / {from, n, unit} / {} (해석 불가)"""
    m = re.search(r"취득일\((\d{2})\.(\d{1,2})\.(\d{1,2})\)후 ?(\d+) ?(개월|년|일)", text)
    if m:
        base = dt.date(2000 + int(m[1]), int(m[2]), int(m[3]))
        return {"until": add_period(base, int(m[4]), m[5]).isoformat()}
    m = re.search(r"(상장|예탁)후 ?(\d+) ?(개월|년|일)", text)
    if m:
        r = {"n": int(m[2]), "unit": m[3]}
        if m[1] == "예탁":
            r["approx"] = True       # 예탁일 기준이라 상장일 기준과 며칠 차이날 수 있음
        return r
    if iso(text):
        return {"until": iso(text)}
    m = re.search(r"확약분\((\d+)\)", holder)
    if m:
        return {"n": int(m[1]), "unit": "일" if int(m[1]) >= 15 else "개월"}
    if "의무취득" in holder:          # 인수업무규정 제9조제14항: 6개월 의무보유
        return {"n": 6, "unit": "개월"}
    return {}


def lockups(code):
    """주주별 보유·보호예수 표 → {total, rows:[{holder, shares, n, unit, kind}]}"""
    rows, total, sect, tot_lock, tot_free = [], None, None, None, None
    for c in lines(fetch(f"{IPS}view_pg/view_02.asp?code={code}")):
        j = " ".join(c)
        if "공모후 상장주식수" in j:
            total = next((num(x) for x in c if re.search(r"[\d,]+ ?주", x)), None)
            break
        if "보호예수 물량합계" in j:
            tot_lock = next((num(x) for x in c if re.search(r"[\d,]+ ?주", x)), None); sect = None; continue
        if "유통가능 주식합계" in j:
            tot_free = next((num(x) for x in c if re.search(r"[\d,]+ ?주", x)), None); sect = None; continue
        if c[0].startswith("매도금지"):
            sect = "lock"
        elif c[0] == "유통가능":
            sect = "free"
        if not sect:
            continue
        idx = next((i for i, x in enumerate(c) if re.fullmatch(r"[\d,]+ ?주", x)), None)
        if idx is None:
            continue
        holder = next((x for x in c[:idx][::-1] if x and x not in ("매도금지", "유통가능", "보호예수")), "")
        sh = num(c[idx]) + (num(c[idx + 1]) or 0 if idx + 1 < len(c) else 0)   # 보통주+우선주
        row = {"holder": holder, "shares": sh}
        if sect == "lock":
            row.update(parse_period(" ".join(c[idx + 1:]), holder))
            row["kind"] = ("확약" if "확약" in holder else "최대주주" if "최대주주" in holder
                           else "주관사" if "주선인" in holder or "주관" in holder
                           else "우리사주" if "우리사주" in holder else "기존주주")
        else:
            row["kind"] = ("기관배정" if "기관" in holder else "일반배정" if "일반" in holder
                           else "우리사주" if "우리사주" in holder else "기존주주")
        row["lock"] = sect == "lock"
        rows.append(row)
    if not total or not rows:
        return None
    return {"total": total, "lock_sum": tot_lock, "free_sum": tot_free, "rows": rows}


# ---------- 계산 ----------
def compute(x):
    """오버행 일정·비율과 수요예측 지표를 계산해 x에 채운다."""
    lk, warn = x.get("lock"), []
    x.pop("overhang", None)
    if lk:
        T = lk["total"]
        locked = [r for r in lk["rows"] if r["lock"]]
        free = [r for r in lk["rows"] if not r["lock"]]
        sl, sf = sum(r["shares"] for r in locked), sum(r["shares"] for r in free)
        if abs(sl + sf - T) > T * 0.002:
            warn.append(f"락업+유통 합계({sl + sf:,}주)가 상장주식수({T:,}주)와 다름")
        listing = dt.date.fromisoformat(x["listing"]) if x.get("listing") else None
        groups, unknown = {}, 0
        for r in locked:
            if "until" in r:
                key = ("until", r["until"])
            elif "n" in r:
                key = ("일", r["n"]) if r["unit"] == "일" else ("개월", r["n"] * (12 if r["unit"] == "년" else 1))
            else:
                unknown += r["shares"]
                continue
            g = groups.setdefault(key, {"shares": 0, "by": {}, "approx": False})
            g["shares"] += r["shares"]
            g["approx"] |= bool(r.get("approx"))
            g["by"][r["kind"]] = g["by"].get(r["kind"], 0) + r["shares"]
        ref = listing or TODAY

        def end(k):
            return dt.date.fromisoformat(k[1]) if k[0] == "until" else add_period(ref, k[1], k[0])

        ev, cum = [], sf
        for k in sorted(groups, key=end):
            g = groups[k]
            e = {"label": "지정일" if k[0] == "until" else f"{k[1]}{k[0]}", "shares": g["shares"],
                 "pct": round(g["shares"] / T * 100, 2),
                 "vs_float": round(g["shares"] / cum * 100, 1) if cum else None, "by": g["by"]}
            if g["approx"]:
                e["approx"] = True
            cum += g["shares"]
            e["cum"], e["cum_pct"] = cum, round(cum / T * 100, 2)
            if listing or k[0] == "until":
                e["date"], e["trade_date"] = end(k).isoformat(), next_trading(end(k)).isoformat()
            ev.append(e)
        if unknown:
            warn.append(f"해제일을 알 수 없는 보호예수 {unknown:,}주({unknown / T * 100:.2f}%)는 일정에서 제외")
        kinds = {}
        for r in free:
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + r["shares"]
        x["overhang"] = {"total": T, "free": sf, "free_pct": round(sf / T * 100, 2), "free_by": kinds, "unknown": unknown, "events": ev}
        com = sum(r["shares"] for r in locked if r["kind"] == "확약")
        inst = kinds.get("기관배정", 0)
        x["commit_alloc_pct"] = round(com / (com + inst) * 100, 1) if x.get("price") and com + inst else None
    # 수요예측 지표
    ca, q = x.get("commit_applied"), x.get("inst_qty")
    x["commit_applied_pct"] = round(ca["total"] / q * 100, 2) if ca and q else None
    if x.get("dist"):
        s = sum(x["dist"].values())
        if q and abs(s - q) > q * 0.005:
            warn.append("가격분포 합계가 총 신청수량과 달라 상단 비율은 참고용")
        x["top_pct"] = round((x["dist"]["상단"] + x["dist"]["상단초과"] + x["dist"]["미제시"]) / s * 100, 1)
        x["below_pct"] = round(x["dist"]["하단미만"] / s * 100, 1)
    else:
        x["top_pct"] = x["below_pct"] = None
    if x.get("price") and x.get("band"):
        lo, hi = x["band"]
        p = x["price"]
        x["band_pos"] = "상단 초과" if p > hi else "상단" if p == hi else "하단 미만" if p < lo else "하단" if p == lo else "밴드 내"
    # 기관 선호도: 자체 기준 100점 (경쟁률 30 + 상단 이상 신청 30 + 확약 신청 25 + 공모가 위치 15)
    x["score"] = x["grade"] = None
    if x.get("inst_comp") and x["top_pct"] is not None and x.get("band_pos"):
        parts = {"경쟁률": min(x["inst_comp"] / 1200, 1) * 30, "상단신청": x["top_pct"] / 100 * 30,
                 "확약": min((x["commit_applied_pct"] or 0) / 20, 1) * 25,
                 "공모가": {"상단 초과": 15, "상단": 15, "밴드 내": 8, "하단": 4, "하단 미만": 0}[x["band_pos"]]}
        x["score_parts"] = {k: round(v, 1) for k, v in parts.items()}
        s = x["score"] = round(sum(parts.values()))
        x["grade"] = "매우 높음" if s >= 80 else "높음" if s >= 60 else "보통" if s >= 40 else "낮음"
    x["warn"] = warn


def main():
    old = {}
    if OUT.exists():
        old = {i["no"]: i for i in json.loads(OUT.read_text(encoding="utf-8"))["items"]}
    start = TODAY - dt.timedelta(WINDOW_DAYS)
    items, errors = {}, []

    for no, c in list38("nw", 8):                      # 신규상장(시세 포함)
        if len(c) != 10 or "스팩" in c[0] or not iso(c[1]):
            continue
        if iso(c[1]) < start.isoformat() and no not in old:
            continue
        x = old.get(no, {"no": no})
        x.update(name=re.sub(r"\(구\..*?\)", "", c[0]).strip(), listing=iso(c[1]))
        listed = iso(c[1]) <= TODAY.isoformat()
        x["listed"] = listed
        if listed:
            x["now"], x["open"], x["close1"] = num(c[2]), num(c[6]), num(c[8])
            x["asof"] = TODAY.isoformat()
        items[no] = x
    if not items:
        raise SystemExit("38 신규상장 목록을 읽지 못했습니다. 페이지 구조가 바뀌었거나 접속이 막혔을 수 있습니다.")
    for no, c in list38("k", 1):                       # 청약 예정
        ds = re.findall(r"(\d{4}\.\d{2}\.\d{2})", c[1])
        if no in items or "스팩" in c[0] or not ds or iso(ds[0]) < TODAY.isoformat():
            continue
        x = old.get(no, {"no": no})
        x.update(name=re.sub(r"\(구\..*?\)", "", c[0]).strip(), listed=False)
        items[no] = x
    for no, x in old.items():                          # 창을 벗어난 과거 기록은 보존
        if no not in items and x.get("listed"):
            items[no] = x

    profiles = json.loads(PROFILES.read_text(encoding="utf-8")) if PROFILES.exists() else {}

    def work(x):
        recent = not x.get("listed") or (TODAY - dt.date.fromisoformat(x["listing"])).days <= 14
        try:
            if recent or "inst_comp" not in x:
                d = detail38(x["no"])
                d["listing"] = x.get("listing") or d.get("listing")
                x.update({k: v for k, v in d.items() if v is not None or k not in x})
            if recent or not x.get("lock"):
                x["ips"] = x.get("ips") or find_ips(x["name"])
                if x["ips"]:
                    x["lock"] = lockups(x["ips"]) or x.get("lock")
        except Exception as e:
            errors.append(f"{x['name']}: {e}")
        x["profile"] = profiles.get(x["no"])
        compute(x)
        if not x.get("lock"):
            x["warn"].append("보호예수 자료 없음")

    with ThreadPoolExecutor(WORKERS) as ex:
        list(ex.map(work, items.values()))

    data = {"updated": dt.datetime.now(KST).isoformat(timespec="minutes"), "errors": errors,
            "items": sorted(items.values(), key=lambda i: i.get("listing") or "9999", reverse=True)}
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(items)}종목 저장, 오류 {len(errors)}건", *errors, sep="\n")


if __name__ == "__main__":
    main()
