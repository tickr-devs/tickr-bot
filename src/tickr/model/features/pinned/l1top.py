# Layer 1 feature table, held-name top-up (contract research-topup-v15-contract.md): the row rule and the per-minute places of the top-up rows.
# ROWS. The table code's rows (the CANDIDATE rows: in a list in the session's signal window, from that first minute to the session's flatten, minutes with a bar,
#   at least 2 minutes before the flatten) stay as they are. A stock-day with at least one candidate row also gets a row in EVERY later minute up to the last
#   minute before the day's flatten that is at least 2 minutes before its flatten, in every session, with or without a bar. A minute between two sessions
#   (09:28-09:34, 15:50-16:00) belongs to the NEXT session: its flatten and its session code. A top-up row may be the last minute before its flatten
#   (09:27, 15:49, 19:54: decisions at 09:28, 15:50 and 19:55, kept for position and forced-exit handling); a CANDIDATE row keeps the table code's cut
#   (at least 2 minutes before its flatten), so the candidate rows are unchanged.
#   On a thinned day the top-up rows are kept only in the buckets the settings name (l1feat, topup_buckets; the l1pack bucket formula); candidate rows always.
# PLACES AMONG THE ROWS OF A MINUTE (kr_ tick places, nw_rk, the sector median sx_): a candidate row keeps its value from the candidate rows alone (the table
#   without top-up rows: the values are unchanged); a top-up row is placed among the candidate rows of its minute PLUS ITSELF, which is what a live system that
#   holds the stock computes (its candidates of the minute and the held name). Nothing here reads a later minute.
import numpy as np, pandas as pd


def topup(R, FL, SS, SESS, NM):
    """R (stocks x minutes) = the candidate rule before the 2-minute cut, FL / SS = flatten and session code of the minutes inside a session's span (0 outside).
    -> (rows, flatten, session, candidate): rows = candidate rows plus the top-up rows, flatten / session of every minute by the next flatten after it."""
    q = np.arange(NM); FL2 = np.zeros(NM, np.int64); SS2 = np.zeros(NM, np.int64)
    for s in range(len(SESS) - 1, -1, -1):
        fl = int(SESS[s][2]); FL2[q < fl] = fl; SS2[q < fl] = s
    inside = np.asarray(FL) > 0
    if not ((FL2[inside] == np.asarray(FL)[inside]).all() and (SS2[inside] == np.asarray(SS)[inside]).all()): raise SystemExit('REFUSED: topup_session_map: a minute inside a session maps to another flatten')
    okc = (FL2 > 0) & (q <= FL2 - 2); okt = (FL2 > 0) & (q <= FL2 - 1)
    cand = R & okc[None, :]; anyc = cand.any(axis=1); first = cand.argmax(axis=1)
    rows = anyc[:, None] & (q[None, :] >= first[:, None]) & okt[None, :]
    return rows, FL2, SS2, cand


def place(v, minute, cand):
    """pct place (pandas rank, method average, NaN stays NaN) of v among the rows of the same minute: candidate rows among candidate rows; a top-up row among
    the candidate rows of its minute and itself."""
    v = np.asarray(v, np.float64); minute = np.asarray(minute); cand = np.asarray(cand).astype(bool); out = np.full(len(v), np.nan)
    ci = np.flatnonzero(cand)
    out[ci] = pd.Series(v[ci]).groupby(minute[ci]).rank(pct=True).values
    ti = np.flatnonzero(~cand & ~np.isnan(v))
    if len(ti):
        cm = minute[ci]; cv = v[ci]; good = ~np.isnan(cv); cm = cm[good]; cv = cv[good]; o = np.lexsort((cv, cm)); cm = cm[o]; cv = cv[o]
        tm = minute[ti]
        for mm in np.unique(tm):
            a0, a1 = np.searchsorted(cm, mm, 'left'), np.searchsorted(cm, mm, 'right'); a = cv[a0:a1]; sel = ti[tm == mm]; x = v[sel]
            if not len(a): continue   # no candidate of the minute has a value: the place is missing
            lt = np.searchsorted(a, x, 'left'); eq = np.searchsorted(a, x, 'right') - lt
            out[sel] = (lt + (eq + 2) / 2.0) / (len(a) + 1)   # average rank of the tie block that includes the row itself, over the count with itself
    return out


def sector(minute, sic, chg, cand, smin):
    """(count, median) of chg among the rows of the same minute and sector (sic not NaN; count and median over non-NaN chg; median NaN under smin rows):
    candidate rows among candidate rows, exactly as the table code computes it on its rows; a top-up row among the candidate rows of its group and itself."""
    minute = np.asarray(minute); sic = np.asarray(sic, np.float64); chg = np.asarray(chg, np.float64); cand = np.asarray(cand).astype(bool); n = len(chg)
    cnt = np.full(n, np.nan); med = np.full(n, np.nan); ci = np.flatnonzero(cand)
    g = pd.DataFrame({'m': minute[ci], 's': sic[ci], 'c': chg[ci]}); gb = g[g.s == g.s].groupby(['m', 's']).c
    c_ = gb.transform('count').reindex(g.index); m_ = gb.transform('median').reindex(g.index).where(c_ >= smin)
    cnt[ci] = c_.values; med[ci] = m_.values
    ti = np.flatnonzero(~cand & ~np.isnan(sic))
    if len(ti):
        keep = ~np.isnan(sic[ci]) & ~np.isnan(chg[ci]); G = {}
        for k, x in zip(zip(minute[ci][keep].tolist(), sic[ci][keep].tolist()), chg[ci][keep].tolist()): G.setdefault(k, []).append(x)
        G = {k: np.sort(np.asarray(x)) for k, x in G.items()}; E = np.zeros(0)
        for i in ti:
            a = G.get((minute[i].item(), sic[i].item()), E); x = chg[i]
            if np.isnan(x): k = len(a); md = np.median(a) if k else np.nan
            else:
                k = len(a) + 1; p = int(np.searchsorted(a, x)); el = lambda j: a[j] if j < p else (x if j == p else a[j - 1])
                md = (el((k - 1) // 2) + el(k // 2)) / 2.0
            cnt[i] = k; med[i] = md if k >= smin else np.nan
    return cnt, med


def age(sym, minute, ev_sym, ev_minute):
    """minutes from the latest event of the same stock at or before the row's minute (events: (sym, minute) pairs) to the row's minute; NaN when none"""
    sym = np.asarray(sym).astype(str); minute = np.asarray(minute, np.int64); out = np.full(len(sym), np.nan)
    es = np.asarray(ev_sym).astype(str); em = np.asarray(ev_minute, np.int64); o = np.lexsort((em, es)); es = es[o]; em = em[o]
    for s_ in np.unique(sym):
        a0, a1 = np.searchsorted(es, s_, 'left'), np.searchsorted(es, s_, 'right'); a = em[a0:a1]; sel = np.flatnonzero(sym == s_)
        if not len(a): continue
        i = np.searchsorted(a, minute[sel], 'right') - 1; ok_ = i >= 0; out[sel[ok_]] = minute[sel[ok_]] - a[i[ok_]]
    return out


def test():
    n = [0]
    def ck(c, t):
        n[0] += 1
        if not c: raise SystemExit('l1top selftest failed: ' + t)
    SESS = np.array([[0, 320, 328], [335, 690, 710], [721, 940, 955]], np.int64); NM = 960
    R = np.zeros((3, NM), bool); FL = np.zeros(NM, np.int64); SS = np.zeros(NM, np.int64)
    for s in range(3): a, b, fl = SESS[s]; FL[a:fl] = fl; SS[a:fl] = s
    R[0, [100, 101, 327]] = True; R[1, [327]] = True; R[2, [400, 402]] = True
    rows, FL2, SS2, cand = topup(R, FL, SS, SESS, NM)
    ck(cand[0, 100] and cand[0, 101] and not cand[0, 327] and not cand[1].any(), 'a candidate minute less than 2 minutes before its flatten is no row')
    ck(rows[0, 100] and not rows[0, 99] and rows[0, 326] and rows[0, 327] and rows[0, 328] and rows[0, 334] and rows[0, 708] and rows[0, 709] and rows[0, 710] and rows[0, 720] and rows[0, 953] and rows[0, 954] and not rows[0, 955:].any(),
       'top-up from the first candidate minute to 19:54, seams and the last minute before each flatten included')
    ck(not rows[1].any(), 'a stock whose only candidate minute is cut (09:27 as a candidate) has no rows')
    ck(FL2[330] == 710 and SS2[330] == 1 and FL2[715] == 955 and SS2[715] == 2 and FL2[100] == 328 and SS2[100] == 0 and FL2[956] == 0, 'a seam minute takes the next session')
    ck(rows[2, 400] and rows[2, 401] and rows[2, 953] and not rows[2, 399], 'a regular-session start')
    ck(int(rows.sum()) == int((rows & ~cand).sum() + cand.sum()) and not (cand & ~rows).any(), 'candidate rows are rows')
    rnd = np.random.default_rng(1); m = rnd.integers(0, 5, 400); v = rnd.normal(size=400).round(1); v[rnd.random(400) < 0.1] = np.nan; c = rnd.random(400) < 0.6
    p = place(v, m, c)
    ref = pd.Series(v[c]).groupby(m[c]).rank(pct=True).values
    ck(np.array_equal(p[c], ref, equal_nan=True), 'candidate places = the table code on the candidate rows alone')
    bad = 0
    for i in np.flatnonzero(~c):
        sel = np.flatnonzero(c & (m == m[i])); vv = np.append(v[sel], v[i]); r = pd.Series(vv).rank(pct=True).values[-1]
        bad += not ((np.isnan(r) and np.isnan(p[i])) or abs(r - p[i]) < 1e-15)
    ck(bad == 0, 'a top-up place = its place among the candidate rows of the minute and itself (%d differ)' % bad)
    s = rnd.integers(0, 3, 400).astype(float); s[rnd.random(400) < 0.1] = np.nan
    cn, md = sector(m, s, v, c, 3)
    g = pd.DataFrame({'m': m[c], 's': s[c], 'c': v[c]}); gb = g[g.s == g.s].groupby(['m', 's']).c; rc = gb.transform('count').reindex(g.index); rm = gb.transform('median').reindex(g.index).where(rc >= 3)
    ck(np.array_equal(cn[c], rc.values, equal_nan=True) and np.array_equal(md[c], rm.values, equal_nan=True), 'candidate sector count and median = the table code on the candidate rows alone')
    bad = 0
    for i in np.flatnonzero(~c):
        if np.isnan(s[i]): bad += not (np.isnan(cn[i]) and np.isnan(md[i])); continue
        sel = np.flatnonzero(c & (m == m[i]) & (s == s[i])); vv = np.append(v[sel], v[i]); vv = vv[~np.isnan(vv)]; k = len(vv); e = np.median(vv) if k >= 3 else np.nan
        bad += not (cn[i] == k and ((np.isnan(e) and np.isnan(md[i])) or abs(e - md[i]) < 1e-12))
    ck(bad == 0, 'a top-up sector count and median include the row itself (%d differ)' % bad)
    e = place(np.array([1.0, np.nan, 5.0]), np.array([7, 7, 7]), np.array([0, 1, 0])); ck(np.isnan(e).all(), 'no candidate value in the minute: a top-up place is missing')
    a_ = age(['A', 'A', 'A', 'B'], [10, 12, 15, 3], ['A', 'A', 'B'], [10, 14, 9]); ck(a_[0] == 0 and a_[1] == 2 and a_[2] == 1 and np.isnan(a_[3]), 'age: minutes since the latest event at or before the minute; none = missing')
    print('l1top selftest: %d checks passed' % n[0])


if __name__ == '__main__': test()
