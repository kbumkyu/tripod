#!/usr/bin/env python3
"""TRIPOD 단계 판정과 텔레그램 발송. 표준 라이브러리만 사용. 대시보드 틀은 page.html.
  python3 tripod.py --build site        계산해서 site/index.html과 message.json 만들기
  python3 tripod.py --send message.json  텔레그램 발송
  python3 tripod.py --history 30         최근 30거래일 판정
환경변수: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID(둘 다 절대 출력하지 않는다), DASHBOARD_URL.

규칙에 적혀 있지 않아 정한 해석:
  1년=252, 2년=504, 3년=756, 4년=1008 거래일. 비상 차단기의 '고점'은 낙폭과 같은 252거래일 최고 종가.
  'VIX 20거래일 최고가'는 종가 기준(이렇게 해야 연 3.5번 변경, Core -36.8%/Base -31.4%로 캡쳐 수치와 맞는다. 장중 고가면 연 4.1번). 금리가 아직 발표되지 않은 날은 직전 발표값.
"""
import bisect, csv, io, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
V2_START = date(2026, 12, 31)
MULT = {"TRIPOD": 3.0, "BIPOD": 2.25, "MONOPOD": 1.5, "NOPOD": 0.0}
ORDER = ["TRIPOD", "BIPOD", "MONOPOD", "NOPOD"]
GRADES = ("Max", "Core", "Base")
_c2 = [("QLD", 60), ("SSO", 40)]
_b2 = [("QNDX", 30), ("QLD", 30), ("SPYM", 20), ("SSO", 20)]
_one = [("QNDX", 60), ("SPYM", 40)]
_half = [("QQQ", 50), ("QLD", 50)]
_cash1, _cash2 = [("현금", 100)], [("SGOV", 100)]
# 프로젝트 지침의 구성표. 순서는 Max, Core, Base
MIX = {"1.0": {"TRIPOD": ([("TQQQ", 100)], [("QLD", 50), ("TQQQ", 50)], [("QLD", 100)]),
               "BIPOD": (_half, _half, [("QQQ", 100)]), "MONOPOD": (_half, _half, [("QQQ", 100)]),
               "NOPOD": (_cash1,) * 3},
       "2.0": {"TRIPOD": ([("TQQQ", 60), ("UPRO", 40)], _c2, _b2),
               "BIPOD": ([("TQQQ", 45), ("UPRO", 30), ("SGOV", 25)], _c2, _b2),
               "MONOPOD": ([("TQQQ", 30), ("UPRO", 20), ("SGOV", 50)], _one, _one),
               "NOPOD": (_cash2,) * 3}}
# ISA에서 쓸 국내 ETF. 3배(TQQQ, UPRO)는 국내에 없다
ISA = {"QLD": "418660", "SSO": "225040(환헤지)", "QNDX": "133690", "QQQ": "133690", "SPYM": "360750", "SGOV": "0046A0"}

# ---------- 미국 휴장일 ----------
def _nth(y, m, wd, n):
    d = date(y, m, 1); d += timedelta((wd - d.weekday()) % 7)
    return d + timedelta(7 * (n - 1))
def _last(y, m, wd):
    d = date(y, m + 1, 1) - timedelta(1)
    return d - timedelta((d.weekday() - wd) % 7)
def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = divmod(b, 4); g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4); l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mo, da = divmod(h + l - 7 * m + 114, 31)
    return date(y, mo, da + 1)
def holidays(y):
    def obs(d): return d - timedelta(1) if d.weekday() == 5 else d + timedelta(1) if d.weekday() == 6 else d
    ny = date(y, 1, 1)
    out = {_nth(y, 1, 0, 3), _nth(y, 2, 0, 3), _easter(y) - timedelta(2), _last(y, 5, 0),
           obs(date(y, 6, 19)), obs(date(y, 7, 4)), _nth(y, 9, 0, 1), _nth(y, 11, 3, 4), obs(date(y, 12, 25))}
    if ny.weekday() != 5: out.add(obs(ny))   # 토요일 새해는 대체 휴장 없음
    return out
def is_session(d): return d.weekday() < 5 and d not in holidays(d.year)
def next_session(d):
    d += timedelta(1)
    while not is_session(d): d += timedelta(1)
    return d
def last_closed_session(now):
    now = now.astimezone(NY); d = now.date()
    if not (is_session(d) and (now.hour, now.minute) >= (16, 20)):
        d -= timedelta(1)
        while not is_session(d): d -= timedelta(1)
    return d

# ---------- 데이터 ----------
def get(url):
    for i in range(4):
        if "yahoo" in url: url = url.replace("query1.", "query2.") if i % 2 else url.replace("query2.", "query1.")   # 한쪽이 막히면 다른 쪽
        try:
            # 야후는 파이썬 기본 이름을, FRED는 임의 이름을 거절한다
            req = urllib.request.Request(url, headers={"User-Agent": "tripod-alert/1.0"} if "yahoo" in url else {})
            return urllib.request.urlopen(req, timeout=25).read().decode()
        except Exception as e:
            err = e; time.sleep(3 * (i + 1))
    raise RuntimeError(f"{urllib.parse.urlsplit(url).hostname} 데이터를 받지 못함: {err}")
def yahoo(sym):
    u = ("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(sym)
         + "?interval=1d&period1=0&period2=" + str(int(time.time()) + 86400))
    r = json.loads(get(u))["chart"]["result"][0]
    q = r["indicators"]["quote"][0]; out = {}
    for t, c, h in zip(r["timestamp"], q["close"], q["high"]):
        if c: out[datetime.fromtimestamp(t, NY).date()] = (c, h or c)
    return out
def treasury(year):
    """재무부 공식 일별 금리: FRED보다 하루 빨리 나온다."""
    u = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
         f"{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv")
    out = {"y10": {}, "y2": {}, "m3": {}}
    for r in csv.DictReader(io.StringIO(get(u))):
        d = datetime.strptime(r["Date"], "%m/%d/%Y").date()
        for k, c in (("y10", "10 Yr"), ("y2", "2 Yr"), ("m3", "3 Mo")):
            if r.get(c): out[k][d] = float(r[c])
    return out
def fred(sid):
    out = {}
    rows = csv.reader(io.StringIO(get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + sid))); next(rows)
    for d, v in rows:
        if v not in ("", "."): out[date.fromisoformat(d)] = float(v)
    if not out: raise RuntimeError("FRED " + sid + " 비어 있음")
    return out
def load():
    jobs = {"ndx": (yahoo, "^NDX"), "vix": (yahoo, "^VIX"), "y10": (fred, "DGS10"), "y2": (fred, "DGS2"),
            "m3": (fred, "DGS3MO"), "baa": (fred, "DBAA"), "tr": (treasury, datetime.now(NY).year)}
    with ThreadPoolExecutor(7) as ex:
        fs = {k: ex.submit(f, a) for k, (f, a) in jobs.items()}
    try:
        for k, v in fs.pop("tr").result().items(): fs[k].result().update(v)
    except Exception as e: print("재무부 자료 생략, FRED만 사용:", e, file=sys.stderr)
    return {k: f.result() for k, f in fs.items()}

# ---------- 판정 ----------
def roll_mean(x, n):
    s = 0; out = []
    for i, v in enumerate(x):
        s += v
        if i >= n: s -= x[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out
def roll_ext(x, n, better):
    q = deque(); out = []
    for i, v in enumerate(x):
        while q and not better(x[q[-1]], v): q.pop()
        q.append(i)
        if q[0] <= i - n: q.popleft()
        out.append(x[q[0]])
    return out
def ffill(series, days):
    ks = sorted(series); out = []
    for d in days:
        i = bisect.bisect_right(ks, d) - 1
        out.append((series[ks[i]], ks[i]) if i >= 0 else (None, None))
    return out
def recent(flags, n):
    last = None; out = []
    for i, f in enumerate(flags):
        if f: last = i
        out.append(last is not None and i - last < n)
    return out
def trend(px, ma, up, dn):
    st = None; out = []
    for p, m in zip(px, ma):
        if m is not None:
            if p > m * up: st = True
            elif p < m * dn: st = False
            elif st is None: st = p >= m
        out.append(st)
    return out
def line_stage(above, vix10, dd_bad, alarm):
    if above: return "MONOPOD" if vix10 >= 28 or dd_bad else "TRIPOD"
    if not alarm: return "TRIPOD" if vix10 < 18 else "BIPOD"
    return "MONOPOD" if vix10 < 18 else "NOPOD"
def combine(a, b):
    avg = (MULT[a] + MULT[b]) / 2
    return next(s for s in ORDER if MULT[s] <= avg + 1e-9)

def judge(data):
    days = sorted(data["ndx"]); px = [data["ndx"][d][0] for d in days]
    # NDX 거래일에 VIX가 빠졌으면 직전 값(과거 결측 보정). 최신일 결측은 check()가 막는다.
    vx = ffill(data["vix"], days)
    first = next(i for i, v in enumerate(vx) if v[0])
    days, px, vx = days[first:], px[first:], vx[first:]
    full_px = [data["ndx"][d][0] for d in sorted(data["ndx"])]
    ma = {n: roll_mean(full_px, n)[first:] for n in (200, 250, 1008)}
    hi = roll_ext(full_px, 252, lambda a, b: a > b)[first:]
    lo = roll_ext(full_px, 60, lambda a, b: a < b)
    lo_prev = ([None] + lo)[first:first + len(px)]      # 직전 60거래일(오늘 제외)
    vclose = [v[0][0] for v in vx]; v10 = roll_mean(vclose, 10)
    vmax = roll_ext([v[0][0] for v in vx], 20, lambda a, b: a > b)
    y10, y2, m3, baa = (ffill(data[k], days) for k in ("y10", "y2", "m3", "baa"))
    dd = [p / h - 1 for p, h in zip(px, hi)]
    t200, t250 = trend(px, ma[200], 1.01, .97), trend(px, ma[250], 1.01, .97)
    t1 = trend(px, ma[250], 1.01, .95)
    bubble = recent([m is not None and p >= 2 * m for p, m in zip(px, ma[1008])], 756)
    inv = recent([a[0] is not None and b[0] is not None and a[0] < b[0] for a, b in zip(y10, y2)], 504)
    spike = recent([i >= 252 and m3[i - 252][0] is not None and round(m3[i][0] - m3[i - 252][0], 6) >= 1
                    for i in range(len(days))], 252)
    ratio = [p / m if m else None for p, m in zip(px, ma[1008])]
    gap = [a[0] - b[0] if a[0] is not None and b[0] is not None else None for a, b in zip(y10, y2)]
    rise = [m3[i][0] - m3[i - 252][0] if i >= 252 and m3[i - 252][0] is not None else None for i in range(len(days))]
    def detail(i, on):
        """경보마다 지금 값과, 판정이 보는 기간 안에서 가장 나빴던 값(날짜)."""
        def worst(v, n, pick):
            j = pick((k for k in range(max(0, i - n + 1), i + 1) if v[k] is not None), key=lambda k: v[k], default=None)
            return (None, None) if j is None else (v[j], days[j])
        rows = (("거품", ratio, 756, max), ("금리 역전", gap, 504, min), ("3개월물 급등", rise, 252, max), ("비상 차단기", dd, 252, min))
        return [dict(name=k, on=on[k], now=v[i], worst=worst(v, n, f)) for k, v, n, f in rows]
    out = []; bad = brk = re_on = False
    for i, d in enumerate(days):
        if t250[i] is None or v10[i] is None: continue
        if dd[i] < -.15: bad = True
        elif dd[i] >= -.08: bad = False
        if dd[i] <= -.25: brk = True
        elif px[i] > ma[250][i] * 1.01 and dd[i] >= -.08: brk = False
        alarms = {"거품": bubble[i], "금리 역전": inv[i], "3개월물 급등": spike[i], "비상 차단기": brk}
        al = any(alarms.values())
        s200, s250 = (line_stage(t[i], v10[i], bad, al) for t in (t200, t250))
        s = combine(s200, s250)
        if bubble[i] and s == "TRIPOD": s = "BIPOD"
        spread = baa[i][0] - y10[i][0] if baa[i][0] is not None and y10[i][0] is not None else None
        newlow = lo_prev[i] is not None and px[i] < lo_prev[i]
        if s != "NOPOD" or newlow: re_on = False
        elif not re_on:
            re_on = (vmax[i] >= 35 and vclose[i] < vmax[i] * .8 and not bubble[i]
                     and spread is not None and spread < 4)
        if re_on: s = "MONOPOD"
        if t1[i]: v1 = "TRIPOD" if v10[i] < 28 and dd[i] >= -.09 else "BIPOD"
        else: v1 = "MONOPOD" if v10[i] < 18 else "NOPOD"
        out.append(dict(date=d, stage=s if d >= V2_START else v1, v1=v1, v2=s, close=px[i],
            ma200=ma[200][i], ma250=ma[250][i], t200=t200[i], t250=t250[i], s200=s200, s250=s250,
            vix=vclose[i], vix10=v10[i], dd=dd[i], dd_bad=bad, alarms=alarms, reentry=re_on, t1=t1[i],
            spread=spread, rate_date=min(y10[i][1], y2[i][1], m3[i][1]) if y2[i][1] and m3[i][1] and y10[i][1] else None,
            detail=(lambda i=i, on=alarms: detail(i, on))))
    return out

def check(data, sess):
    for k, name in (("ndx", "나스닥100"), ("vix", "VIX")):
        if sess not in data[k]: raise RuntimeError(f"{sess} {name} 종가가 아직 없음")
    for k in ("y10", "y2", "m3", "baa"):
        if (sess - max(data[k])).days > 10: raise RuntimeError(f"금리 자료({k})가 오래됨: {max(data[k])}")

def section(ver, r, p, nxt):
    """한 버전의 판정, 변경 여부, 등급별 구성."""
    k = "v1" if ver == "1.0" else "v2"; new, old = r[k], p[k]; d = r["date"]
    L = [f"■ {ver} 규칙: {new}"]; trade = False
    if new == old: L.append("단계 변경 없음")
    else:
        L.append(f"단계 변경: {old} → {new}")
        diff = [g for g, x, y in zip(GRADES, MIX[ver][old], MIX[ver][new]) if x != y]
        if ver == "1.0" and not diff: L.append("구성은 같고 비중만 다시 맞춰요.")
        elif len(diff) < 3: L.append(f"구성이 바뀌는 것은 {', '.join(diff)}뿐이에요.")
        trade = True
    if ver == "2.0":
        if d < V2_START: L.append("미국 12/31 종가 판정부터 적용")
        elif d == V2_START: L.append("이 판정부터 2.0이 적용돼요."); trade = True
        if d.month in (1, 7) and p["date"].month != d.month:
            L.append("1월·7월 첫 거래일이라 비중을 다시 맞추는 날이에요."); trade = True
        trade = trade and d >= V2_START
    if trade: L.append(f"매매 시점: 미국 {wd(nxt)} 종가. 국내 ETF는 그 뒤 첫 한국 장(해석).")
    L += [f"{g}: " + ", ".join(f"{n} {w}%" for n, w in mix) for g, mix in zip(GRADES, MIX[ver][new])]
    return L

def wd(x): return f"{x.month}/{x.day}({'월화수목금토일'[x.weekday()]})"
def message(rows, now):
    r, p = rows[-1], rows[-2]; d = r["date"]; nxt = next_session(d)
    L = [f"[트라이팟] 2.0 {r['v2']} / 1.0 {r['v1']}", f"미국 {wd(d)} 종가 판정"]
    if (now.astimezone(ZoneInfo("Asia/Seoul")).date() - d).days != 1:
        L.append("새 미국 종가가 없어 직전 판정 그대로예요.")
    L += [""] + section("2.0", r, p, nxt) + [""] + section("1.0", r, p, nxt)
    used = {n for ver, k in (("1.0", "v1"), ("2.0", "v2")) for mix in MIX[ver][r[k]] for n, _ in mix}
    isa = [f"{n}→{c}" for n, c in ISA.items() if n in used]
    if isa: L += ["", "■ ISA용 국내 ETF", ", ".join(isa)]
    x3 = [n for n in ("TQQQ", "UPRO") if n in used]
    if x3: L.append(f"{'·'.join(x3)}(3배)는 국내 상품이 없어 ISA에서 살 수 없어요.")
    pos = lambda m: f"{(r['close'] / m - 1) * 100:+.1f}%"
    ud = lambda t: "위" if t else "아래"
    L += ["", "■ 지표", f"나스닥100 {r['close']:,.0f}",
          f"200일선 대비 {pos(r['ma200'])}, 2.0 상태 {ud(r['t200'])} ({r['s200']})",
          f"250일선 대비 {pos(r['ma250'])}, 2.0 상태 {ud(r['t250'])} ({r['s250']}), 1.0 상태 {ud(r['t1'])}",
          f"VIX10 {r['vix10']:.1f}, 고점 대비 {r['dd'] * 100:.1f}%",
          "", "■ 2.0 경보", alarm_use(r)]
    L += [f"{a['name']}: {'켜짐' if a['on'] else '꺼짐'}, 지금 {a['now']}, {a['span']} {a['worst']}({a['when']}), 기준 {a['limtxt']}" for a in alarm_view(r)]
    if r["reentry"]: L.append("재진입 예외 적용 중")
    if r["alarms"]["거품"]: L.append("거품 상한 적용 중(최고 BIPOD)")
    return "\n".join(L)

ALARM = {   # 값 표기, 기간 이름, 기준, 눈금 범위, 위험이 큰 쪽(1) 작은 쪽(-1), 기준값
    "거품": (lambda v: f"{v:.2f}배", "3년 최고", "나스닥100이 4년 평균의 2배 이상이면 켜져요. 3년 동안 유지돼요.", (.5, 2.5), 1, 2.0),
    "금리 역전": (lambda v: f"{v:+.2f}%p", "2년 최저", "10년물 금리가 2년물보다 낮아지면 켜져요. 2년 동안 유지돼요.", (-1.5, 1.5), -1, 0.0),
    "3개월물 급등": (lambda v: f"{v:+.2f}%p", "1년 최고", "3개월물 금리가 1년 새 1%p 이상 오르면 켜져요. 1년 동안 유지돼요.", (-2.0, 2.0), 1, 1.0),
    "비상 차단기": (lambda v: f"{v * 100:+.1f}%", "1년 최저", "고점 대비 −25% 이하로 마감하면 켜져요. 250일선 1% 위, 고점 대비 −8% 안으로 오면 꺼져요.", (-.40, 0.0), -1, -.25)}
def alarm_view(r):
    out = []
    for a in r["detail"]():
        f, span, rule, rng, side, lim = ALARM[a["name"]]; g = lambda v: "자료 없음" if v is None else f(v).replace("-", "−")
        w, wd_ = a["worst"]
        out.append(dict(name=a["name"], on=a["on"], now=g(a["now"]), worst=g(w), span=span, when=f"{wd_.year}.{wd_.month}.{wd_.day}" if wd_ else "",
                        rule=rule, rng=rng, side=side, lim=lim, limtxt={"거품": "2배", "금리 역전": "0%p", "3개월물 급등": "+1%p", "비상 차단기": "−25%"}[a["name"]], v=a["now"], w=w))
    return out
def alarm_use(r):
    below = [n for n, t in (("200일선", r["t200"]), ("250일선", r["t250"])) if not t]
    return f"지금 {'과 '.join(below)}이 '아래' 상태라 경보가 2.0 판정에 쓰여요." if below else "두 선 모두 '위' 상태라 지금은 거품 상한에만 쓰여요."

def reasons(ver, r):
    """그 단계가 나온 이유. 판정에 실제로 쓴 조건만 적는다."""
    v, dd = r["vix10"], r["dd"]
    if ver == "1.0":
        if r["t1"]: c = ["250일선 위", "VIX10 28 " + ("미만" if v < 28 else "이상"), "낙폭 9% " + ("안" if dd >= -.09 else "넘음")]
        else: c = ["250일선 아래", "VIX10 18 " + ("미만" if v < 18 else "이상")]
        return [", ".join(c) + f" → {r['v1']}"]
    on = [k for k, x in r["alarms"].items() if x]; out = []
    for n, t, s in (("200일선", r["t200"], r["s200"]), ("250일선", r["t250"], r["s250"])):
        if t:
            c = ["VIX10 28 " + ("미만" if v < 28 else "이상"),
                 "낙폭 15% 안" if not r["dd_bad"] else "낙폭 15% 넘음" if dd < -.15 else "낙폭 15% 넘은 뒤 회복 전"]
        else: c = [f"경보 {len(on)}개 켜짐" if on else "경보 모두 꺼짐", "VIX10 18 " + ("미만" if v < 18 else "이상")]
        out.append(f"{n} {'위' if t else '아래'}, " + ", ".join(c) + f" → {s}")
    base = combine(r["s200"], r["s250"]); avg = (MULT[r["s200"]] + MULT[r["s250"]]) / 2
    end = f"두 선 평균 {avg:g}배 → {base}"
    if r["reentry"]: end += ", 재진입 예외로 MONOPOD"
    elif base != r["v2"]: end += f", 거품 상한으로 {r['v2']}"
    return out + [end]
def todo(ver, r, p, nxt):
    if ver == "2.0" and r["date"] < V2_START: return "미국 12/31 종가 판정부터 적용돼요. 지금은 참고만 하세요."
    n = section(ver, r, p, nxt)
    if not any(x.startswith("매매 시점") for x in n): return "그대로 두기"
    why = ("2.0 적용 시작, " if ver == "2.0" and r["date"] == V2_START else
           "1월·7월 비중 맞추기, " if any("첫 거래일" in x for x in n) else "")
    return f"{why}미국 {wd(nxt)} 종가에 위 비중으로 맞추기. 국내 ETF는 그 뒤 첫 한국 장(해석)."
def next_check(d):
    """d 다음에 오는 1월·7월 첫 거래일."""
    y, m = d.year, 1
    while True:
        f = next_session(date(y, m, 1) - timedelta(1))
        if f > d: return f
        y, m = (y, 7) if m == 1 else (y + 1, 1)

def view(rows, now):
    """대시보드에 넣을 자료(dict)와 텔레그램에 보낼 짧은 판정 글(HTML)."""
    r, p = rows[-1], rows[-2]; d = r["date"]; nxt = next_session(d); v2 = d >= V2_START
    rules = []
    for ver, k in (("2.0", "v2"), ("1.0", "v1")):
        active = (ver == "2.0") == v2
        rules.append(dict(ver=ver, stage=r[k], active=active, why=reasons(ver, r), todo=todo(ver, r, p, nxt), mix=list(zip(GRADES, MIX[ver][r[k]])),
            badge="지금 기준" if active else "참고용" if v2 else "12/31 판정부터",
            change="변경 없음" if r[k] == p[k] else f"{p[k]} → {r[k]}"))
    used = {n for x in rules for _, mix in x["mix"] for n, _ in mix}
    nc = next_check(d); info = [("비중 맞춤", f"다음은 {wd(nc)} 확인, {wd(next_session(nc))} 종가에 맞춤 (2.0)")]
    code = {}
    for n, c in ISA.items():
        if n in used: code.setdefault(c, []).append(n)
    isa = [f"{'·'.join(ns)}\u00a0{c}" for c, ns in code.items()]   # 이름과 번호가 줄바꿈으로 갈라지지 않게
    if isa: info.append(("ISA 종목", ", ".join(isa)))
    x3 = [n for n in ("TQQQ", "UPRO") if n in used]
    if x3: info.append(("ISA 불가", f"{'·'.join(x3)} (국내에 3배 상품 없음)"))
    pct = lambda v: f"{v * 100:+.1f}%".replace("-", "−")
    fresh = (now.astimezone(ZoneInfo("Asia/Seoul")).date() - d).days == 1
    today = dict(date=f"미국 {wd(d)} 종가", top=[] if fresh else ["새 미국 종가가 없어 직전 판정 그대로예요."], rules=rules, info=info)
    ud = lambda t: "'위' 상태" if t else "'아래' 상태"; v = r["vix10"]
    tiles = [("250일선 대비", pct(r["close"] / r["ma250"] - 1), ud(r["t250"])), ("200일선 대비", pct(r["close"] / r["ma200"] - 1), ud(r["t200"])),
             ("52주 고점 대비", pct(r["dd"]), "15% 안" if not r["dd_bad"] else "15% 넘음" if r["dd"] < -.15 else "낙폭 회복 전"),
             ("VIX10", f"{v:.1f}", "18 미만" if v < 18 else "18~28" if v < 28 else "28 이상")]
    line = lambda x: f"<b>{x['ver']} {x['stage']}</b> ({x['change']})"
    act = next(x for x in rules if x["active"])
    cap = "\n".join([line(x) for x in rules] + ["", f"미국 {wd(d)} 종가 판정, 지금 기준은 {act['ver']}"]
                    + today["top"] + [f"할 일: {act['todo'].replace('위 비중', act['stage'] + ' 비중')}"])
    q = r["rate_date"]
    kst = ZoneInfo("Asia/Seoul"); at = now.astimezone(kst)
    due = datetime(nxt.year, nxt.month, nxt.day, 9, 0, tzinfo=kst) + timedelta(1)   # 이때까지 새 판정이 안 실리면 페이지가 스스로 알린다
    data = dict(date=today["date"], top=today["top"], rules=rules, info=info, tiles=tiles, use=alarm_use(r), alarms=alarm_view(r),
        rate=f"금리는 {wd(q)} 발표값까지 반영했어요." if q else "", due=int(due.timestamp() * 1000),
        made=f"{at.year}.{at.month}.{at.day} {at:%H:%M}(한국 시각)에 계산했어요.",
        hist=[[x["date"].isoformat(), round((x["close"] / x["ma250"] - 1) * 100, 2), round((x["close"] / x["ma200"] - 1) * 100, 2),
               round(x["dd"] * 100, 2), round(x["vix10"], 2), ORDER.index(x["v2"]), ORDER.index(x["v1"])] for x in rows[-252:]])
    return data, cap
def write_page(data, path):
    t = open(os.path.join(HERE, "page.html"), encoding="utf-8").read()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    open(path, "w", encoding="utf-8").write(t.replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")))

HERE = os.path.dirname(os.path.abspath(__file__))
def tg(method, **params):
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not tok: sys.exit("TELEGRAM_BOT_TOKEN이 등록되지 않음")
    for i in range(3):
        try:   # 주소에 토큰이 들어 있으므로 예외 내용을 그대로 출력하지 않는다
            body = urllib.parse.urlencode(params).encode()
            return json.load(urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/{method}", body, timeout=30))["result"]
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code}"
            if e.code != 429 and e.code < 500: break
        except urllib.error.URLError: err = "연결 실패"
        except Exception as e: err = type(e).__name__; break   # 이미 전달됐을 수 있어 다시 보내지 않는다
        time.sleep(5 * (i + 1))
    sys.exit(f"텔레그램 {method} 오류: {err}")
def send(text, **kw):
    """판정 글을 보낸다. DASHBOARD_URL이 있으면 버튼을 붙인다."""
    chat, url = (os.environ.get(k, "").strip() for k in ("TELEGRAM_CHAT_ID", "DASHBOARD_URL"))
    if not chat: sys.exit("TELEGRAM_CHAT_ID가 등록되지 않음")
    if url: kw["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": "대시보드 열기", "url": url}]]})
    tg("sendMessage", chat_id=chat, text=text, **kw); print("텔레그램 발송 완료")

def compute():
    now = datetime.now(NY); sess = last_closed_session(now)
    for i in range(3):
        try: data = load(); check(data, sess); break
        except RuntimeError:
            if i == 2: raise
            time.sleep(60)
    for k in ("ndx", "vix"): data[k] = {d: v for d, v in data[k].items() if d <= sess}
    return judge(data), now
def arg(name): return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None
def main():
    """--build 폴더: 계산해서 폴더/index.html과 message.json을 만든다. --send 파일: message.json을 보낸다.
    --note 글: 짧은 알림을 보낸다. --history N: 최근 N거래일 판정을 출력한다."""
    if arg("--send"):
        m = json.load(open(arg("--send"), encoding="utf-8"))
        late = "\n대시보드를 갱신하지 못해 버튼을 누르면 지난 판정이 보일 수 있어요." if os.environ.get("PAGE_OK") == "false" else ""
        return send(m["text"] + late, parse_mode="HTML")
    if arg("--note"): return send(arg("--note"))
    out = arg("--build")
    try: rows, now = compute()
    except Exception as e:
        reason = str(e) if isinstance(e, RuntimeError) else type(e).__name__
        if out:   # 실패 이유를 알림 단계에 넘긴다
            os.makedirs(out, exist_ok=True); open("fail.txt", "w", encoding="utf-8").write(reason)
        sys.exit(f"판정을 계산하지 못함: {reason}")
    if arg("--history"):
        for r in rows[-int(arg("--history")):]: print(r["date"], r["v1"], r["v2"], f"{r['close']:.0f}")
        return
    print(message(rows, now))
    if out:
        data, cap = view(rows, now); write_page(data, os.path.join(out, "index.html"))
        r = rows[-1]; json.dump(dict(text=cap, date=r["date"].isoformat(), v2=r["v2"], v1=r["v1"]), open("message.json", "w", encoding="utf-8"), ensure_ascii=False)
if __name__ == "__main__": main()
