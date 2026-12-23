"""
量價資金流：每日「漲跌幅 × 成交量」的自動化版本，輸出 docs/flow.json 給 docs/flow.html。

同時算三種口徑，方便並排比較：
  raw    = 漲跌幅 × 成交股數          （原本手動 Excel 的算法）
  dollar = 漲跌幅 × 收盤價 × 成交股數  （換成美元，大小股票可以相加）
  rel    = 漲跌幅 × 相對成交量 × 100   （相對量 = 當日量 ÷ 前 20 日均量；每檔權重一樣）

注意：這三個都是「量價動能」指標，不是實際的資金流入流出（每筆成交都有買方和賣方）。

另外做一個「週四 vs 週五」的檢驗：統計每加入一天，累計方向被翻轉的比例。
如果週五的翻轉比例明顯高於週二～週四，「週四是假象」才有數據支持。

版本：
  flow.json      原版：flow_universe.yaml 裡沒有 extended: true 的群組
  flow_ext.json  新版：全部群組（含奢侈精品、美國債券）

用法：python src/flow.py
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parent.parent
WEEKS_DETAIL = 8      # 頁面可切換的週數
WEEKS_HISTORY = 12    # 板塊熱圖的週數
RV_WINDOW = 20        # 相對量的均量天數
DAY_NAMES = ["週一", "週二", "週三", "週四", "週五"]


CLV_HI = 0.5          # 收盤位置 ≥ 0.5 算「收高」、≤ −0.5 算「收低」
VIX_STRESS = 20       # 週四收盤 VIX 高於此值 → 該週算「壓力週」


def load_universe(extended: bool = False):
    """回傳 (ticker→板塊, 板塊順序, 群組清單)。yaml 可用 groups（有分組）或舊的 sectors（不分組）。
    extended=False 時略過標記 extended: true 的群組（原版）；True 時全部納入（新版）。"""
    cfg = yaml.safe_load((ROOT / "config" / "flow_universe.yaml").read_text(encoding="utf-8"))
    groups = cfg.get("groups") or [{"name": "", "note": "", "sectors": cfg["sectors"]}]
    sec_of, order, glist = {}, [], []
    for g in groups:
        if g.get("extended") and not extended:
            continue
        glist.append({"name": g["name"], "note": g.get("note", ""), "sectors": [s["name"] for s in g["sectors"]],
                      "extended": bool(g.get("extended"))})
        for s in g["sectors"]:
            order.append(s["name"])
            for t in s["tickers"]:
                sec_of[t] = s["name"]
    return sec_of, order, glist


def fetch(tickers, period="1y"):
    """回傳 (還原權值收盤, 成交量, 附加資料)。
    計算一律用還原權值收盤（等同 auto_adjust=True 的 Close），除息日的機械性下跌不會被算成資金流出。
    附加資料 = {"div": 每股配息, "raw": 未還原收盤, "high": 當日最高, "low": 當日最低}（皆未還原）。
    div/raw 用來標除息日，raw/high/low 用來算收盤位置；任一項抓不到就是 None，不影響主計算。"""
    import yfinance as yf
    df = yf.download(tickers, period=period, interval="1d", auto_adjust=False, actions=True,
                     progress=False, threads=True, group_by="column")
    lv0 = set(df.columns.get_level_values(0)) if isinstance(df.columns, pd.MultiIndex) else set(df.columns)

    def col(name):
        if name not in lv0:
            return None
        x = df[name].copy()
        if isinstance(x, pd.Series):
            x = x.to_frame(tickers[0])
        x.index = pd.to_datetime(x.index).tz_localize(None)
        return x

    raw_close = col("Close")
    close = col("Adj Close")
    if close is None:  # 萬一沒有 Adj Close，退回原本的還原權值抓法
        df2 = yf.download(tickers, period=period, interval="1d", auto_adjust=True,
                          progress=False, threads=True, group_by="column")
        close = df2["Close"].copy()
        if isinstance(close, pd.Series):
            close = close.to_frame(tickers[0])
        close.index = pd.to_datetime(close.index).tz_localize(None)
        raw_close = None
    vol = col("Volume")
    if vol is None:
        vol = pd.DataFrame(np.nan, index=close.index, columns=close.columns)
    close = close.dropna(how="all")
    vol = vol.reindex(close.index)
    def ri(x):
        return None if x is None else x.reindex(close.index)

    extra = {"div": ri(col("Dividends")), "raw": ri(raw_close), "high": ri(col("High")), "low": ri(col("Low"))}
    PATCHED.clear()
    try:
        PATCHED.update(patch_last_day(close, vol, extra["raw"]))
    except Exception as e:  # noqa: BLE001  補值失敗不影響主流程
        print(f"  ! 最新一天收盤價補值失敗，略過: {e}")
    return close, vol, extra


PATCHED: dict = {}   # 最新一天用即時報價補收盤價的紀錄 {"date": "YYYY-MM-DD", "tickers": [...]}


def patch_last_day(close: pd.DataFrame, vol: pd.DataFrame, raw: pd.DataFrame | None) -> dict:
    """Yahoo 的日線最後一天有時還沒定稿：成交量、高低價都有，收盤價卻是空的，
    重跑也一樣，要等 Yahoo 把那根 K 棒補完（有時拖到隔天）。
    這裡改用同一支股票的即時報價（regularMarketPrice，盤後就是當天正式收盤價）補上，
    而且只在報價時間確實落在那一天才補。被補的代號記在 PATCHED，頁面會標「暫定」。
    下一趟 Yahoo 定稿後會自動被正式資料取代。直接修改傳入的 DataFrame。"""
    import yfinance as yf
    from concurrent.futures import ThreadPoolExecutor
    from zoneinfo import ZoneInfo

    last = close.index[-1]
    need = [t for t in close.columns
            if pd.isna(close.at[last, t]) and pd.notna(vol.at[last, t]) and vol.at[last, t] > 0]
    if not need:
        return {}
    ny = ZoneInfo("America/New_York")

    why = {}

    def quote(t):
        try:
            tk = yf.Ticker(t)
            tk.history(period="5d", interval="1d", auto_adjust=False)
            m = tk.history_metadata or {}
            px, ts = m.get("regularMarketPrice"), m.get("regularMarketTime")
            if not px or not ts:
                why[t] = f"no price/time: {px!r} {ts!r}"
                return t, None
            if isinstance(ts, (int, float, str)):
                d = datetime.fromtimestamp(int(ts), ny).date()
            else:
                d = pd.Timestamp(ts).tz_convert(ny).date() if pd.Timestamp(ts).tzinfo else pd.Timestamp(ts).date()
            if d != last.date():
                why[t] = f"quote date {d} != {last.date()}"
                return t, None
            return t, float(px)
        except Exception as e:  # noqa: BLE001
            why[t] = f"{type(e).__name__}: {e}"[:200]
            return t, None

    with ThreadPoolExecutor(max_workers=4) as ex:
        got = dict(ex.map(quote, need))
    for t, w in list(why.items())[:5]:
        print(f"    {t}: {w}")
    done = []
    for t, px in got.items():
        if px is None:
            continue
        close.at[last, t] = px          # 最新一天的還原係數 = 1，還原價等於實際價
        if raw is not None and t in raw.columns:
            raw.at[last, t] = px
        done.append(t)
    print(f"  最新一天 {last.date()} 有 {len(need)} 檔沒有收盤價，用即時報價補上 {len(done)} 檔"
          + (f"；仍缺：{', '.join(sorted(set(need) - set(done)))}" if len(done) < len(need) else ""))
    return {"date": str(last.date()), "tickers": sorted(done), "still_missing": sorted(set(need) - set(done))}


def close_location(raw, high, low):
    """收盤位置 CLV = (2×收盤 − 最高 − 最低) ÷ (最高 − 最低)，範圍 −1～+1。
    +1 = 收在當天最高（買方撐到最後），−1 = 收在最低（賣方壓到最後），0 = 收在正中間（拉鋸）。
    同一天的高低收用同一個還原係數，所以未還原或還原都算得一樣。"""
    rng = high - low
    clv = (2 * raw - high - low) / rng.where(rng > 0)
    return clv.clip(-1, 1)


def _r(x, d=4):
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return None
    return round(float(x), d)


def _sign(x):
    return 0 if x is None or x == 0 or (isinstance(x, float) and math.isnan(x)) else (1 if x > 0 else -1)


def fetch_vix(period="1y"):
    import yfinance as yf
    df = yf.download("^VIX", period=period, interval="1d", auto_adjust=True, progress=False)
    c = df["Close"]
    if isinstance(c, pd.DataFrame):
        c = c.iloc[:, 0]
    c.index = pd.to_datetime(c.index).tz_localize(None)
    return c.dropna()


def compute(close: pd.DataFrame, vol: pd.DataFrame, sec_of: dict, order: list,
            groups: list | None = None, vix: pd.Series | None = None,
            exdiv: dict | None = None) -> dict:
    """exdiv：fetch() 回傳的附加資料（div/raw/high/low），可為 None。"""
    tickers = [t for t in sec_of if t in close.columns and close[t].notna().sum() > RV_WINDOW]
    missing = [t for t in sec_of if t not in tickers]
    close, vol = close[tickers], vol[tickers].astype(float)

    ret = close.pct_change()
    avgv = vol.rolling(RV_WINDOW, min_periods=10).mean().shift(1)
    rv = vol / avgv
    raw = ret * vol

    # 除息日：每股配息 > 0 的那一天。rp = 未還原的實際股價漲跌（%），只供頁面對照用
    ex = exdiv or {}

    def frame(k):
        x = ex.get(k)
        return None if x is None else x.reindex(index=close.index, columns=tickers)

    div_f = rret = None
    if frame("div") is not None and frame("raw") is not None:
        div_f = frame("div")
        rret = frame("raw").pct_change()

    # 收盤位置（盤中狀況）：需要未還原的收、高、低
    clv = None
    if all(frame(k) is not None for k in ("raw", "high", "low")):
        clv = close_location(frame("raw"), frame("high"), frame("low"))

    # 每日收盤／最高／最低：用實際股價（未還原），跟 finviz 等看盤畫面一致；抓不到未還原價時退回還原收盤
    px_c = frame("raw") if frame("raw") is not None else close
    # 量價背離（規則在 config/divergence.yaml，與 divergence.py 的紀錄共用同一套判斷）
    import divergence as dvg
    dcfg = dvg.load_cfg()
    px_h, px_l = frame("high"), frame("low")

    def day_extra(x, t):
        out = {}
        code = dvg.day_code(ret.loc[x, t] * 100, rv.loc[x, t], None if clv is None else clv.loc[x, t], dcfg)
        if code:
            out["dv"] = code
        for k, f_ in (("c", px_c), ("h", px_h), ("l", px_l)):
            if f_ is not None:
                v = _r(f_.loc[x, t], 2)
                if v is not None:
                    out[k] = v
        if clv is not None:
            c = _r(clv.loc[x, t], 2)
            if c is not None:
                out["clv"] = c
        if div_f is None:
            return out
        dv = div_f.loc[x, t]
        if dv is None or not (dv > 0):
            return out
        out.update({"div": _r(dv, 4), "rp": _r(rret.loc[x, t] * 100, 2)})
        return out
    dollar = ret * close * vol
    rel = ret * rv * 100

    idx = ret.index[1:]
    iso = idx.isocalendar()
    wkkey = [f"{y}-W{w:02d}" for y, w in zip(iso.year, iso.week)]
    days = pd.DataFrame({"date": idx, "wk": wkkey, "dow": idx.dayofweek}, index=idx)
    weeks = list(dict.fromkeys(wkkey))

    def week_block(wk):
        d = days[days.wk == wk]
        dates = list(d.index)
        thu = [x for x in dates if x.dayofweek <= 3]
        complete = any(x.dayofweek == 4 for x in dates)

        def agg(frame, ds, how="sum"):
            if not ds:
                return pd.Series(np.nan, index=frame.columns)
            sub = frame.loc[ds]
            return sub.sum(min_count=1) if how == "sum" else sub.mean()

        def cumret(ds):
            if not ds:
                return pd.Series(np.nan, index=ret.columns)
            return ((1 + ret.loc[ds]).prod(min_count=1) - 1) * 100

        T = {
            "raw4": agg(raw, thu), "raw5": agg(raw, dates),
            "dollar4": agg(dollar, thu), "dollar5": agg(dollar, dates),
            "rel4": agg(rel, thu), "rel5": agg(rel, dates),
            "ret4": cumret(thu), "ret5": cumret(dates),
        }
        def wclv(ds, t):
            """一週的成交量加權收盤位置：量大的那天權重大"""
            if clv is None or not ds:
                return None
            c, v = clv.loc[ds, t], vol.loc[ds, t]
            m = c.notna() & v.notna() & (v > 0)
            return float((c[m] * v[m]).sum() / v[m].sum()) if m.any() else None

        trows = []
        for t in tickers:
            trows.append({
                "t": t, "sec": sec_of[t],
                "close": _r(close.loc[dates[-1], t], 2),
                "days": [{"r": _r(ret.loc[x, t] * 100, 2), "v": _r(vol.loc[x, t], 0), "rv": _r(rv.loc[x, t], 2),
                          "dollar": _r(dollar.loc[x, t], 0), **day_extra(x, t)} for x in dates],
                **{k: _r(v[t], 4 if k.startswith("rel") or k.startswith("ret") else 0) for k, v in T.items()},
                "flip": _sign(T["dollar4"][t]) != _sign(T["dollar5"][t]) if complete and thu else False,
                "clv5": _r(wclv(dates, t), 2),
                "fade": dvg.week_code(list(ret.loc[dates, t] * 100), list(rv.loc[dates, t]), dcfg),
            })

        # 每日市場合計與家數
        mdays = []
        for x in dates:
            r_ = ret.loc[x]
            mdays.append({
                "date": x.strftime("%Y-%m-%d"), "dow": DAY_NAMES[x.dayofweek],
                "raw": _r(raw.loc[x].sum(), 0), "dollar": _r(dollar.loc[x].sum(), 0),
                "rel": _r(rel.loc[x].mean(), 3), "up": int((r_ > 0).sum()), "down": int((r_ < 0).sum()),
                **({} if clv is None else {"hi": int((clv.loc[x] >= CLV_HI).sum()),
                                           "lo": int((clv.loc[x] <= -CLV_HI).sum())}),
            })

        def market(ds, suffix):
            if not ds:
                return None
            cr = cumret(ds)
            dol = agg(dollar, ds)
            top = dol.abs().sort_values(ascending=False)
            tot_abs = dol.abs().sum()
            return {
                "raw": _r(agg(raw, ds).sum(), 0), "dollar": _r(dol.sum(), 0),
                "rel": _r(agg(rel, ds).mean(), 3),
                "up": int((cr > 0).sum()), "down": int((cr < 0).sum()),
                "top5": [{"t": t, "dollar": _r(dol[t], 0)} for t in top.index[:5]],
                "top5_share": _r(top.iloc[:5].sum() / tot_abs * 100, 1) if tot_abs else None,
            }

        srows = []
        for s in order:
            mem = [t for t in tickers if sec_of[t] == s]
            if not mem:
                continue
            row = {"name": s, "n": len(mem)}
            for k in ("raw4", "raw5", "dollar4", "dollar5"):
                row[k] = _r(T[k][mem].sum(), 0)
            for k in ("rel4", "rel5", "ret4", "ret5"):
                row[k] = _r(T[k][mem].mean(), 3)
            row["up5"] = int((T["ret5"][mem] > 0).sum())
            row["down5"] = int((T["ret5"][mem] < 0).sum())
            row["daily"] = [{"dollar": _r(dollar.loc[x, mem].sum(), 0), "rel": _r(rel.loc[x, mem].mean(), 3),
                             "up": int((ret.loc[x, mem] > 0).sum()), "down": int((ret.loc[x, mem] < 0).sum())}
                            for x in dates]
            srows.append(row)
        for k in ("raw5", "dollar5", "rel5"):
            ranked = sorted([r for r in srows if r[k] is not None], key=lambda r: -r[k])
            for i, r in enumerate(ranked, 1):
                r["rank_" + k] = i

        return {
            "week": wk, "complete": complete,
            "dates": [x.strftime("%Y-%m-%d") for x in dates],
            "dows": [DAY_NAMES[x.dayofweek] for x in dates],
            "market": {"thu": market(thu, "4"), "full": market(dates, "5"), "days": mdays},
            "sectors": srows, "tickers": trows,
        }

    detail = [week_block(w) for w in weeks[-WEEKS_DETAIL:]]

    # 板塊 × 週 熱圖（相對量口徑與金額口徑）
    hist = []
    for w in weeks[-WEEKS_HISTORY:]:
        ds = list(days[days.wk == w].index)
        row = {"week": w, "start": ds[0].strftime("%m/%d"), "sectors": {}}
        for s in order:
            mem = [t for t in tickers if sec_of[t] == s]
            if mem:
                row["sectors"][s] = {"rel": _r(rel.loc[ds, mem].sum().mean(), 3),
                                     "dollar": _r(dollar.loc[ds, mem].sum().sum(), 0)}
        hist.append(row)

    # 週四 vs 週五 檢驗：每加入一天，累計方向（金額口徑）被翻轉的比例
    full_weeks = []
    for w in weeks:
        ds = list(days[days.wk == w].index)
        if [x.dayofweek for x in ds] == [0, 1, 2, 3, 4]:
            full_weeks.append(ds)

    def flip_stats(series_fn, wks=None):
        flips = {d: [0, 0] for d in (1, 2, 3, 4)}
        for ds in (full_weeks if wks is None else wks):
            cum = None
            for i, x in enumerate(ds):
                v = series_fn(x)
                prev = cum
                cum = v if cum is None else cum + v
                if i >= 1:
                    for a, b in zip(np.atleast_1d(prev), np.atleast_1d(cum)):
                        if _sign(a) == 0:
                            continue
                        flips[i][1] += 1
                        flips[i][0] += int(_sign(a) != _sign(b))
        return {DAY_NAMES[d]: {"rate": _r(f[0] / f[1] * 100, 1) if f[1] else None, "n": f[1]} for d, f in flips.items()}

    sec_mem = {s: [t for t in tickers if sec_of[t] == s] for s in order}
    sec_mem = {s: m for s, m in sec_mem.items() if m}
    test = {
        "weeks": len(full_weeks),
        "first_week": full_weeks[0][0].strftime("%Y-%m-%d") if full_weeks else None,
        "ticker": flip_stats(lambda x: dollar.loc[x].fillna(0).values),
        "sector": flip_stats(lambda x: np.array([dollar.loc[x, m].sum() for m in sec_mem.values()])),
        "market": flip_stats(lambda x: dollar.loc[x].sum()),
    }

    # 依 VIX 分組：週四收盤 VIX > VIX_STRESS 為壓力週，比較兩組的週五行為
    if vix is not None and len(vix):
        def regime_stats(wks):
            if not wks:
                return None
            fri_dollar = [dollar.loc[ds[4]].sum() for ds in wks]
            fri_ret = [ret.loc[ds[4]].mean() * 100 for ds in wks]
            mt_ret = [ret.loc[ds[:4]].mean(axis=1).mean() * 100 for ds in wks]
            fri_rv = [rv.loc[ds[4]].median() for ds in wks]
            mt_rv = [rv.loc[ds[:4]].median(axis=1).mean() for ds in wks]
            return {
                "weeks": len(wks),
                "ticker": flip_stats(lambda x: dollar.loc[x].fillna(0).values, wks),
                "market": flip_stats(lambda x: dollar.loc[x].sum(), wks),
                "fri_down_share": _r(np.mean([v < 0 for v in fri_dollar]) * 100, 1),
                "fri_ret": _r(np.mean(fri_ret), 3), "monthu_ret": _r(np.mean(mt_ret), 3),
                "fri_rv": _r(np.nanmean(fri_rv), 2), "monthu_rv": _r(np.nanmean(mt_rv), 2),
            }
        vthu = {}
        for ds in full_weeks:
            v = vix[vix.index <= ds[3]]
            vthu[ds[0]] = float(v.iloc[-1]) if len(v) else None
        stress = [ds for ds in full_weeks if vthu.get(ds[0]) is not None and vthu[ds[0]] > VIX_STRESS]
        calm = [ds for ds in full_weeks if vthu.get(ds[0]) is not None and vthu[ds[0]] <= VIX_STRESS]
        test["regime"] = {"threshold": VIX_STRESS, "stress": regime_stats(stress), "calm": regime_stats(calm),
                          "vix_now": _r(vix.iloc[-1], 2)}

    return {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "asof": idx[-1].strftime("%Y-%m-%d"),
        "div_rules": dcfg, "div_types": {k: {"name": v[0], "dir": v[1], "note": v[2]} for k, v in dvg.TYPES.items()},
        "universe": len(tickers), "missing": missing,
        "sector_order": [s for s in order if s in sec_mem],
        "groups": [{**g, "sectors": [s for s in g["sectors"] if s in sec_mem]} for g in (groups or [])],
        "weeks": detail[::-1],
        "history": hist,
        "thursday_test": test,
    }


VERSIONS = [
    # (檔名, 是否納入 extended 群組, 頁面標籤)
    ("flow.json", False, "原版"),
    ("flow_ext.json", True, "新版（含核能・國防・奢侈品・美債）"),
]


def main():
    full_sec, _, _ = load_universe(extended=True)
    print(f"抓 {len(full_sec)} 檔…")
    close, vol, exdiv = fetch(list(full_sec))
    if exdiv.get("div") is None:
        print("  ! 抓不到配息資料，這次不標除息日")
    if exdiv.get("high") is None or exdiv.get("low") is None:
        print("  ! 抓不到最高／最低價，這次不算收盤位置")
    try:
        vix = fetch_vix()
    except Exception as e:  # noqa: BLE001
        print(f"  ! VIX 抓取失敗，略過分組檢驗: {e}")
        vix = None
    for fname, ext, label in VERSIONS:
        sec_of, order, groups = load_universe(extended=ext)
        cols = [t for t in sec_of if t in close.columns]
        ex = {k: (None if v is None else v[[c for c in cols if c in v.columns]]) for k, v in exdiv.items()}
        out = compute(close[cols], vol[cols], sec_of, order, groups, vix, ex)
        out["version"] = {"key": "ext" if ext else "base", "label": label}
        if PATCHED.get("tickers") or PATCHED.get("still_missing"):
            keep = set(cols)
            out["provisional"] = {"date": PATCHED["date"],
                                  "tickers": [t for t in PATCHED["tickers"] if t in keep],
                                  "still_missing": [t for t in PATCHED["still_missing"] if t in keep]}
        path = ROOT / "docs" / fname
        path.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"完成 {label} → {path}  截至 {out['asof']}，{out['universe']} 檔，缺 {out['missing']}")

    # 逆勢個股篩選＋訊號紀錄（失敗不影響上面的主頁資料）
    try:
        import contrarian
        contrarian.run(close, vol, exdiv)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"  ! 逆勢個股篩選失敗：{e}")

    # 量價背離紀錄（失敗不影響主頁資料）
    try:
        import divergence
        divergence.run(close, vol, exdiv)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"  ! 量價背離紀錄失敗：{e}")


if __name__ == "__main__":
    main()
