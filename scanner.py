#!/usr/bin/env python3
"""Scanner 5: independent Kraken Futures scanner. No orders are ever placed."""
from __future__ import annotations
import argparse, json, logging, math, os, time
from contextlib import contextmanager
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
BASE="https://futures.kraken.com"; INSTRUMENTS=f"{BASE}/derivatives/api/v3/instruments"; TICKERS=f"{BASE}/derivatives/api/v3/tickers"; CHARTS=f"{BASE}/api/charts/v1"
STATE_PATH=Path(os.getenv("STATE_PATH","state.json")); STATE_KEY="scanner5_v1"; STATE_LOCK_PATH=STATE_PATH.with_suffix(STATE_PATH.suffix+".lock"); REPORT_TZ=ZoneInfo("Asia/Tehran")
INTERVALS={"1m":60000,"5m":300000,"15m":900000,"30m":1800000,"1h":3600000,"4h":14400000,"1d":86400000}; CANDLE_LIMIT=500; IMPULSE_LENGTH=34; IMPULSE_SIGNAL_LENGTH=9; RSI_LENGTH=14
LOG=logging.getLogger("scanner5"); SESSION=requests.Session()
SESSION.headers.update({"User-Agent":"Scanner5-Kraken-Futures/1.0","Accept":"application/json"})
@dataclass(frozen=True)
class Candle:
    time:int; open:float; high:float; low:float; close:float; volume:float=0.0
def api(url,params=None):
    last=None
    for attempt in range(4):
        try:
            r=SESSION.get(url,params=params,timeout=25);r.raise_for_status();d=r.json()
            if isinstance(d,dict) and d.get("error"):raise RuntimeError(str(d["error"]))
            return d
        except Exception as e:last=e;time.sleep(.7*(attempt+1))
    raise RuntimeError(f"Kraken request failed: {url}: {last}")
def get_instruments():
    rows=api(INSTRUMENTS).get("instruments",[]);accepted={"futures_inverse","futures_vanilla","flexible_futures"}
    out=[str(x.get("symbol","")).upper() for x in rows if str(x.get("symbol","")) and str(x.get("type","")).lower() in accepted and x.get("tradeable") is not False and x.get("suspended") is not True]
    if not out:raise RuntimeError("Kraken returned no tradable Futures instruments")
    return sorted(set(out))
def get_tickers(symbol=None):
    params={"symbol":str(symbol).upper()} if symbol else None
    return {
        str(x.get("symbol","")).upper():x
        for x in api(TICKERS,params).get("tickers",[])
        if x.get("symbol")
    }
def fetch_candles(symbol,tf):
    interval=INTERVALS[tf];now=int(time.time()*1000);payload=api(f"{CHARTS}/trade/{symbol}/{tf}",{"count":CANDLE_LIMIT});unique={}
    for row in payload.get("candles",[]):
        try:
            stamp=int(float(row["time"]));stamp=stamp*1000 if stamp<10**12 else stamp
            c=Candle(stamp,float(row["open"]),float(row["high"]),float(row["low"]),float(row["close"]),float(row.get("volume",0) or 0))
            if not all(math.isfinite(v) for v in (c.open,c.high,c.low,c.close,c.volume)):continue
            if c.high<max(c.open,c.close,c.low) or c.low>min(c.open,c.close,c.high):continue
            if c.time+interval<=now:unique[c.time]=c
        except (KeyError,TypeError,ValueError,OverflowError):continue
    return [unique[k] for k in sorted(unique)]
def ema(values,period):
    out=[None]*len(values)
    if not values or period<1:return out
    a=2/(period+1);prev=float(values[0]);out[0]=prev
    for i in range(1,len(values)):prev=float(values[i])*a+prev*(1-a);out[i]=prev
    return out
def sma(values,period):
    out=[None]*len(values)
    for i in range(period-1,len(values)):
        w=values[i-period+1:i+1]
        if all(v is not None for v in w):out[i]=sum(float(v) for v in w)/period
    return out
def rsi(closes,length=RSI_LENGTH):
    out=[None]*len(closes)
    if len(closes)<=length:return out
    ch=[closes[i]-closes[i-1] for i in range(1,len(closes))];g=[max(x,0) for x in ch];l=[max(-x,0) for x in ch]
    ag=sum(g[:length])/length;al=sum(l[:length])/length;out[length]=50.0 if ag==0 and al==0 else 100.0 if al==0 else 100-100/(1+ag/al)
    for i in range(length+1,len(closes)):
        ag=(ag*(length-1)+g[i-1])/length;al=(al*(length-1)+l[i-1])/length;out[i]=50.0 if ag==0 and al==0 else 100.0 if al==0 else 100-100/(1+ag/al)
    return out
def smma(values,length):
    out=[None]*len(values)
    if len(values)<length:return out
    prev=sum(values[:length])/length;out[length-1]=prev
    for i in range(length,len(values)):prev=(prev*(length-1)+values[i])/length;out[i]=prev
    return out
def zlema(values,length):
    """Zero-lag EMA: EMA of the source advanced by its half-period lag."""
    if not values or length < 1:
        return [None] * len(values)
    lag = max(0, (length - 1) // 2)
    advanced = [
        float(values[i]) + (float(values[i]) - (float(values[i-lag]) if i >= lag else 0.0))
        for i in range(len(values))
    ]
    return ema(advanced, length)
def impulse(candles):
    if not candles:return [],[]
    src=[(c.high+c.low+c.close)/3 for c in candles];hi=smma([c.high for c in candles],IMPULSE_LENGTH);lo=smma([c.low for c in candles],IMPULSE_LENGTH);mi=zlema(src,IMPULSE_LENGTH);md=[]
    for i,v in enumerate(mi):
        if v is None or hi[i] is None or lo[i] is None:md.append(None)
        elif v>hi[i]:md.append(v-hi[i])
        elif v<lo[i]:md.append(v-lo[i])
        else:md.append(0.0)
    return md,sma(md,IMPULSE_SIGNAL_LENGTH)
def last_closed_cross(candles):
    md,sg=impulse(candles)
    for i in range(len(candles)-1,0,-1):
        if None in (md[i],sg[i],md[i-1],sg[i-1]):continue
        p=float(md[i-1])-float(sg[i-1]);c=float(md[i])-float(sg[i])
        if p<=0<c:return {"direction":"BUY","time":candles[i].time,"index":i}
        if p>=0>c:return {"direction":"SELL","time":candles[i].time,"index":i}
    return None
@contextmanager
def _state_lock():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE_LOCK_PATH, "a+", encoding="utf-8") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_state_document_unlocked():
    try:
        data=json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data,dict) else {}
    except Exception:
        return {}


def _write_state_document_unlocked(data):
    tmp=STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    tmp.replace(STATE_PATH)


def read_state_document():
    with _state_lock():
        return _read_state_document_unlocked()


def update_state_document(mutator):
    with _state_lock():
        data=_read_state_document_unlocked()
        state=data.get(STATE_KEY,{})
        if not isinstance(state,dict):
            state={}
        updated=mutator(dict(state))
        if not isinstance(updated,dict):
            raise TypeError("state mutator must return a dictionary")
        data[STATE_KEY]=updated
        _write_state_document_unlocked(data)
        return updated


def load_state():
    data=read_state_document()
    state=data.get(STATE_KEY,{})
    return state if isinstance(state,dict) else {}


def save_state(candidate):
    if not isinstance(candidate,dict):
        raise TypeError("Scanner 5 state must be a dictionary")
    with _state_lock():
        data=_read_state_document_unlocked()
        latest=data.get(STATE_KEY,{})
        if not isinstance(latest,dict):
            latest={}
        merged=dict(candidate)

        # A concurrent Telegram removal must survive a scan that started earlier.
        excluded=set(candidate.get("excluded_symbols",[])) | set(latest.get("excluded_symbols",[]))
        merged["excluded_symbols"]=sorted(str(x).upper() for x in excluded)
        exclusion_times=dict(candidate.get("excluded_symbols_at_ms",{}))
        exclusion_times.update(latest.get("excluded_symbols_at_ms",{}))
        merged["excluded_symbols_at_ms"]=exclusion_times

        # Preserve per-basket/per-direction removals across concurrent state saves.
        basket_exclusions={}
        for source in (candidate,latest):
            source_map=source.get("basket_exclusions",{})
            if not isinstance(source_map,dict):
                continue
            for basket_name,directions in source_map.items():
                if not isinstance(directions,dict):
                    continue
                target=basket_exclusions.setdefault(str(basket_name),{})
                for direction,symbols in directions.items():
                    if isinstance(symbols,(list,tuple,set)):
                        target.setdefault(str(direction),set()).update(
                            str(symbol).upper() for symbol in symbols
                        )
        merged["basket_exclusions"]={
            basket_name:{
                direction:sorted(symbols)
                for direction,symbols in directions.items()
            }
            for basket_name,directions in basket_exclusions.items()
        }

        # A removal callback racing the end of a scan must suppress any signal
        # emitted after that symbol was explicitly removed from the basket.
        history=merged.get("daily_signal_history",[])
        if isinstance(history,list):
            kept=[]
            for item in history:
                try:
                    removed_at=int(exclusion_times.get(str(item.get("symbol","")).upper(),0) or 0)
                    signal_at=int(item.get("signal_time_ms",0) or 0)
                    if removed_at and signal_at>=removed_at:
                        continue
                except Exception:
                    pass
                kept.append(item)
            merged["daily_signal_history"]=kept
        pending=merged.get("pending_signal_report",[])
        if isinstance(pending,list):
            merged["pending_signal_report"]=[
                item for item in pending
                if int(item.get("signal_time_ms",0) or 0) <
                   int(exclusion_times.get(str(item.get("symbol","")).upper(),0) or 0)
                or not int(exclusion_times.get(str(item.get("symbol","")).upper(),0) or 0)
            ]

        # A clear-today action must remove only that Tehran calendar day,
        # including signals produced by an in-flight scan before the clear.
        clear_map={}
        for source in (candidate,latest):
            source_map=source.get("daily_history_clear_at_ms_by_date",{})
            if isinstance(source_map,dict):
                for day,stamp in source_map.items():
                    try:
                        clear_map[str(day)]=max(clear_map.get(str(day),0),int(stamp))
                    except Exception:
                        continue
            legacy_clear=int(source.get("daily_history_clear_at_ms",0) or 0)
            if legacy_clear:
                legacy_day=datetime.fromtimestamp(
                    legacy_clear/1000,tz=timezone.utc
                ).astimezone(REPORT_TZ).date().isoformat()
                clear_map[legacy_day]=max(clear_map.get(legacy_day,0),legacy_clear)
        merged["daily_history_clear_at_ms_by_date"]=clear_map
        merged["daily_history_clear_at_ms"]=max(
            int(candidate.get("daily_history_clear_at_ms",0) or 0),
            int(latest.get("daily_history_clear_at_ms",0) or 0),
        )

        def before_or_after_day_clear(item):
            try:
                stamp=int(item.get("signal_time_ms",0) or 0)
                day=datetime.fromtimestamp(stamp/1000,tz=timezone.utc).astimezone(REPORT_TZ).date().isoformat()
                clear_at=int(clear_map.get(day,0) or 0)
                return not clear_at or stamp>clear_at
            except Exception:
                return True

        history=merged.get("daily_signal_history",[])
        if isinstance(history,list):
            merged["daily_signal_history"]=[item for item in history if before_or_after_day_clear(item)]
        pending=merged.get("pending_signal_report",[])
        if isinstance(pending,list):
            kept_pending=[item for item in pending if before_or_after_day_clear(item)]
            if kept_pending:
                merged["pending_signal_report"]=kept_pending
            else:
                merged.pop("pending_signal_report",None)

        merged["emitted_cross_keys"]=list(dict.fromkeys(
            list(latest.get("emitted_cross_keys",[]))+list(candidate.get("emitted_cross_keys",[]))
        ))[-5000:]

        entries=merged.get("basket_entries",{})
        if not isinstance(entries,dict):
            entries={}
        for symbol in merged["excluded_symbols"]:
            entries.pop(symbol,None)
        merged["basket_entries"]=entries
        merged["last_basket"]=[
            item for item in merged.get("last_basket",[])
            if str(item.get("symbol","")).upper() not in set(merged["excluded_symbols"])
        ]
        last_baskets=merged.get("last_baskets")
        if isinstance(last_baskets,dict):
            for basket_name in ("movers","adx_er"):
                last_baskets[basket_name]=[
                    item for item in last_baskets.get(basket_name,[])
                    if str(item.get("symbol","")).upper() not in set(merged["excluded_symbols"])
                ]
            merged["last_baskets"]=last_baskets
        data[STATE_KEY]=merged
        _write_state_document_unlocked(data)
        return merged
def send_text(message, reply_markup=None):
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip();chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not token or not chat:
        LOG.warning("Telegram credentials are missing");return False
    # Telegram text messages are limited to 4096 characters. Split at line
    # boundaries so a broad Futures scan cannot lose its report to one 400.
    chunks=[];current=""
    for line in str(message).splitlines() or [""]:
        pieces=[line[i:i+3500] for i in range(0,len(line),3500)] or [""]
        for piece in pieces:
            candidate=piece if not current else current+"\n"+piece
            if len(candidate)>3800 and current:
                chunks.append(current);current=piece
            else:current=candidate
    if current:chunks.append(current)
    for index,chunk in enumerate(chunks,1):
        try:
            payload={"chat_id":chat,"text":chunk,"disable_web_page_preview":True}
            if reply_markup and index==len(chunks):
                payload["reply_markup"]=json.dumps(reply_markup,ensure_ascii=False)
            response=SESSION.post(f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload,timeout=60)
            response.raise_for_status()
            if not response.json().get("ok"):raise RuntimeError("Telegram sendMessage returned ok=false")
        except Exception as exc:
            LOG.warning("Telegram report chunk %d/%d failed: %s",index,len(chunks),exc)
            return False
    return True

def fmt_price(v):
    try:
        value=float(v)
        return f"{value:.10g}" if math.isfinite(value) and value>0 else "N/A"
    except Exception:return "N/A"

def last_trade_price(ticker):
    """Return only the latest traded price; never substitute mark/index price."""
    for key in ("last","lastPrice"):
        try:
            value=float(ticker.get(key))
            if math.isfinite(value) and value>0:
                return value
        except (TypeError,ValueError):
            continue
    return None


def ticker_price(ticker):
    value=last_trade_price(ticker)
    if value is not None:
        return value
    try:
        value=float(ticker.get("markPrice"))
        return value if math.isfinite(value) and value>0 else None
    except (TypeError,ValueError):
        return None
def latest_confirmed_smc_box(candles_15m):
    """Return the newest closed/confirmed 15m SMC order block (internal or swing)."""
    if len(candles_15m)<202:
        return None
    from scanner5_display import (
        _smc_build_order_blocks, SMC_INTERNAL_LENGTH, SMC_SWING_LENGTH
    )
    boxes=[]
    boxes.extend(_smc_build_order_blocks(
        candles_15m, SMC_INTERNAL_LENGTH, "internal", return_latest=True))
    boxes.extend(_smc_build_order_blocks(
        candles_15m, SMC_SWING_LENGTH, "swing", return_latest=True))
    confirmed=[(kind,ob) for kind,ob in boxes
               if 0<=ob.created_index<len(candles_15m)]
    if not confirmed:
        return None
    kind,ob=max(confirmed,key=lambda pair:pair[1].created_index)
    return {"bias":int(ob.bias),"kind":kind,
            "created_time":int(candles_15m[ob.created_index].time)}

def market_metrics(symbol,ticker):
    """Closed-candle 1h metrics: rolling 24h change, last completed hour, and RSI(14)."""
    try:
        candles=fetch_candles(symbol,"1h")
        closes=[c.close for c in candles]
        rsi_values_now=rsi(closes)
        current=ticker_price(ticker) or (closes[-1] if closes else None)
        daily=((closes[-1]/closes[-25])-1.0)*100.0 if len(closes)>=25 and closes[-25] else None
        hourly=((closes[-1]/closes[-2])-1.0)*100.0 if len(closes)>=2 and closes[-2] else None
        rsi_now=float(rsi_values_now[-1]) if rsi_values_now and rsi_values_now[-1] is not None else None
        return {"candles":candles,"daily_change":daily,"hourly_change":hourly,
                "rsi_1h":rsi_now,"price":current}
    except Exception as exc:
        LOG.warning("Market metrics unavailable for %s: %s",symbol,exc)
        return {"candles":[],"daily_change":None,"hourly_change":None,"rsi_1h":None,"price":ticker_price(ticker)}

def fmt_change(value):
    return f"{float(value):+.2f}%" if value is not None and math.isfinite(float(value)) else "N/A"

def market_metrics_text(symbol,ticker):
    metrics=market_metrics(symbol,ticker)
    rsi_text=f"{metrics['rsi_1h']:.1f}" if metrics["rsi_1h"] is not None else "N/A"
    return (f"روزانه {fmt_change(metrics['daily_change'])} | "
            f"ساعتی {fmt_change(metrics['hourly_change'])} | RSI 1H {rsi_text}")

def context_text(symbol,ticker):
    metrics=market_metrics(symbol,ticker)
    cs=metrics["candles"]
    phase=analyze_hourly_market_phase(cs)
    cross_status=""
    if symbol=="PF_XBTUSD":
        cross=last_closed_cross(cs)
        if cross:
            age=max(0,(len(cs)-1)-cross["index"])
            elapsed=max(0,int(time.time()*1000)-(int(cross["time"])+INTERVALS["1h"]))
            validity="در پنجره پنج‌ساعته" if elapsed<5*60*60*1000 else "خارج از پنجره"
            cross_status=(f" | تقاطع آخر Impulse MACD 1H: جهت {cross['direction']} | "
                          f"کندل‌های عبوری از تقاطع: {age} ({validity})")
        else:
            cross_status=" | تقاطع آخر Impulse MACD 1H: یافت نشد"
    return f"{symbol}: {compact_hourly_market_label(phase)} | {market_metrics_text(symbol,ticker)}{cross_status}"
ADX_LENGTH=14
rsi_values = rsi

def rolling_extreme(values: list[float], length: int, highest: bool) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    fn = max if highest else min
    for i in range(length - 1, len(values)):
        out[i] = fn(values[i - length + 1:i + 1])
    return out

def adx_values(candles: list[Candle], length: int = ADX_LENGTH) -> list[float | None]:
    """Calculate standard Wilder ADX from the supplied candle timeframe."""
    n = len(candles)
    result: list[float | None] = [None] * n
    if n < (2 * length):
        return result

    plus_dm: list[float] = [0.0] * n
    minus_dm: list[float] = [0.0] * n
    true_range: list[float] = [0.0] * n
    for i in range(1, n):
        up_move = candles[i].high - candles[i - 1].high
        down_move = candles[i - 1].low - candles[i].low
        plus_dm[i] = up_move if up_move > down_move and up_move > 0 else 0.0
        minus_dm[i] = down_move if down_move > up_move and down_move > 0 else 0.0
        true_range[i] = max(
            candles[i].high - candles[i].low,
            abs(candles[i].high - candles[i - 1].close),
            abs(candles[i].low - candles[i - 1].close),
        )

    smoothed_tr: list[float | None] = [None] * n
    smoothed_plus: list[float | None] = [None] * n
    smoothed_minus: list[float | None] = [None] * n
    first = length
    smoothed_tr[first] = sum(true_range[1:first + 1])
    smoothed_plus[first] = sum(plus_dm[1:first + 1])
    smoothed_minus[first] = sum(minus_dm[1:first + 1])
    for i in range(first + 1, n):
        smoothed_tr[i] = float(smoothed_tr[i - 1]) - float(smoothed_tr[i - 1]) / length + true_range[i]
        smoothed_plus[i] = float(smoothed_plus[i - 1]) - float(smoothed_plus[i - 1]) / length + plus_dm[i]
        smoothed_minus[i] = float(smoothed_minus[i - 1]) - float(smoothed_minus[i - 1]) / length + minus_dm[i]

    dx: list[float | None] = [None] * n
    for i in range(first, n):
        tr = smoothed_tr[i]
        if tr is None:
            continue
        if tr == 0:
            dx[i] = 0.0
            continue
        pdi = 100.0 * float(smoothed_plus[i]) / tr
        mdi = 100.0 * float(smoothed_minus[i]) / tr
        denominator = pdi + mdi
        dx[i] = 100.0 * abs(pdi - mdi) / denominator if denominator else 0.0

    seed_index = 2 * length - 1
    if seed_index >= n or any(v is None for v in dx[first:seed_index + 1]):
        return result
    result[seed_index] = sum(float(v) for v in dx[first:seed_index + 1]) / length
    for i in range(seed_index + 1, n):
        if dx[i] is not None and result[i - 1] is not None:
            result[i] = ((float(result[i - 1]) * (length - 1)) + float(dx[i])) / length
    return result

def _wma(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    denom = length * (length + 1) / 2
    for i in range(length - 1, len(values)):
        window = values[i-length+1:i+1]
        out[i] = sum(v * (j + 1) for j, v in enumerate(window)) / denom
    return out

def _rolling_mean_deviation(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(length - 1, len(values)):
        window = values[i-length+1:i+1]
        mean = sum(window) / length
        out[i] = sum(abs(v - mean) for v in window) / length
    return out

def _rolling_midpoint(candles: list[Candle], length: int) -> list[float | None]:
    highs = rolling_extreme([c.high for c in candles], length, True)
    lows = rolling_extreme([c.low for c in candles], length, False)
    return [((float(h) + float(l)) / 2.0) if h is not None and l is not None else None
            for h, l in zip(highs, lows)]

def _stoch_series(candles: list[Candle], length: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(candles)
    for i in range(length - 1, len(candles)):
        highest = max(c.high for c in candles[i-length+1:i+1])
        lowest = min(c.low for c in candles[i-length+1:i+1])
        span = highest - lowest
        out[i] = None if span == 0 else 100.0 * (candles[i].close - lowest) / span
    return out

def _stoch_rsi_series(closes: list[float], rsi_length: int = 14,
                      stoch_length: int = 14) -> list[float | None]:
    rsis = rsi(closes, rsi_length)
    out: list[float | None] = [None] * len(closes)
    for i in range(len(closes)):
        if i < stoch_length - 1:
            continue
        window = rsis[i-stoch_length+1:i+1]
        if any(v is None for v in window):
            continue
        low, high = min(float(v) for v in window), max(float(v) for v in window)
        out[i] = None if high == low else 100.0 * (float(rsis[i]) - low) / (high - low)
    return out

def _dmi_series(candles: list[Candle], length: int = 14) -> tuple[list[float | None], list[float | None]]:
    n = len(candles)
    plus = [0.0] * n
    minus = [0.0] * n
    tr = [0.0] * n
    for i in range(1, n):
        up = candles[i].high - candles[i-1].high
        down = candles[i-1].low - candles[i].low
        plus[i] = up if up > down and up > 0 else 0.0
        minus[i] = down if down > up and down > 0 else 0.0
        tr[i] = max(candles[i].high-candles[i].low,
                    abs(candles[i].high-candles[i-1].close),
                    abs(candles[i].low-candles[i-1].close))
    psm: list[float | None] = [None] * n
    msm: list[float | None] = [None] * n
    tsm: list[float | None] = [None] * n
    if n > length:
        psm[length] = sum(plus[1:length+1])
        msm[length] = sum(minus[1:length+1])
        tsm[length] = sum(tr[1:length+1])
        for i in range(length+1, n):
            psm[i] = float(psm[i-1]) - float(psm[i-1])/length + plus[i]
            msm[i] = float(msm[i-1]) - float(msm[i-1])/length + minus[i]
            tsm[i] = float(tsm[i-1]) - float(tsm[i-1])/length + tr[i]
    pdi: list[float | None] = [None] * n
    mdi: list[float | None] = [None] * n
    for i in range(n):
        if tsm[i] is not None and float(tsm[i]) > 0:
            pdi[i] = 100.0 * float(psm[i]) / float(tsm[i])
            mdi[i] = 100.0 * float(msm[i]) / float(tsm[i])
    return pdi, mdi

def _rating_status(score: float | None) -> str:
    if score is None or not math.isfinite(score):
        return "N/A"
    return "BUY" if score > 0.1 else "SELL" if score < -0.1 else "NEUTRAL"

def _technical_rating_adx_value(adx_now: float, adx_previous: float,
                                 plus_di: float, minus_di: float) -> float:
    """TradingView Technical Ratings ADX(14,14): buy on rising ADX, sell on falling ADX."""
    if adx_now > 20.0 and adx_now > adx_previous and plus_di > minus_di:
        return 1.0
    if adx_now > 20.0 and adx_now < adx_previous and plus_di < minus_di:
        return -1.0
    return 0.0

def calculate_technical_rating(candles: list[Candle]) -> str:
    """Return TradingView-style Overall Technical Rating from closed OHLCV bars."""
    if len(candles) < 260:
        return "N/A"
    close = [c.close for c in candles]
    high = [c.high for c in candles]
    low = [c.low for c in candles]
    volume = [max(0.0, c.volume) for c in candles]
    price = close[-1]
    ma_ratings: list[float] = []
    other_ratings: list[float] = []

    def add_rating(target: list[float], value: float | None) -> None:
        if value is not None and math.isfinite(float(value)):
            target.append(float(value))

    # 15 Moving Average ratings: SMA/EMA 10,20,30,50,100,200 + HMA9 + VWMA20 + Ichimoku.
    for length in (10, 20, 30, 50, 100, 200):
        series = sma(close, length)
        add_rating(ma_ratings, math.copysign(1.0, price-float(series[-1])) if series[-1] is not None and price != float(series[-1]) else 0.0 if series[-1] is not None else None)
    for length in (10, 20, 30, 50, 100, 200):
        series = ema(close, length)
        add_rating(ma_ratings, math.copysign(1.0, price-float(series[-1])) if series[-1] is not None and price != float(series[-1]) else 0.0 if series[-1] is not None else None)
    wma_half = _wma(close, 4)
    wma_full = _wma(close, 9)
    hma_source = [2.0*float(a)-float(b) if a is not None and b is not None else 0.0
                  for a,b in zip(wma_half,wma_full)]
    hma = _wma(hma_source, 3)
    add_rating(ma_ratings, math.copysign(1.0, price-float(hma[-1])) if hma[-1] is not None and price != float(hma[-1]) else 0.0 if hma[-1] is not None else None)
    vwma: list[float | None] = [None] * len(close)
    for i in range(19, len(close)):
        vol_sum = sum(volume[i-19:i+1])
        if vol_sum > 0:
            vwma[i] = sum(close[j]*volume[j] for j in range(i-19,i+1))/vol_sum
    add_rating(ma_ratings, math.copysign(1.0, price-float(vwma[-1])) if vwma[-1] is not None and price != float(vwma[-1]) else 0.0 if vwma[-1] is not None else None)

    conversion = _rolling_midpoint(candles, 9)
    base = _rolling_midpoint(candles, 26)
    span_b = _rolling_midpoint(candles, 52)
    span_a: list[float | None] = [None] * len(close)
    for i in range(len(close)):
        if conversion[i] is not None and base[i] is not None:
            span_a[i] = (float(conversion[i])+float(base[i]))/2.0
    cloud_index = len(close)-1-26
    if cloud_index >= 0 and all(x[cloud_index] is not None for x in (span_a,span_b)) and all(x[-1] is not None for x in (conversion,base)):
        lead1, lead2 = float(span_a[cloud_index]), float(span_b[cloud_index])
        con, bas = float(conversion[-1]), float(base[-1])
        bull = lead1 > lead2 and bas > lead1 and con > bas and price > con
        bear = lead1 < lead2 and bas < lead1 and con < bas and price < con
        add_rating(ma_ratings, 1.0 if bull else -1.0 if bear else 0.0)

    # 11 oscillator ratings, using TradingView TechnicalRating v3 conditions.
    rsi = rsi_values(close, 14)
    if len(rsi) > 1 and rsi[-1] is not None and rsi[-2] is not None:
        add_rating(other_ratings, 1.0 if rsi[-1] < 30 and rsi[-2] < rsi[-1] else -1.0 if rsi[-1] > 70 and rsi[-2] > rsi[-1] else 0.0)

    raw_stoch = _stoch_series(candles,14)
    k_stoch = sma(raw_stoch,3)
    d_stoch = sma([float(v) if v is not None else None for v in k_stoch],3)
    if k_stoch[-1] is not None and d_stoch[-1] is not None:
        add_rating(other_ratings, 1.0 if k_stoch[-1] < 20 and d_stoch[-1] < 20 and k_stoch[-1] > d_stoch[-1] else -1.0 if k_stoch[-1] > 80 and d_stoch[-1] > 80 and k_stoch[-1] < d_stoch[-1] else 0.0)

    typical = [(h+l+c)/3.0 for h,l,c in zip(high,low,close)]
    cci_sma = sma(typical,20)
    cci_dev = _rolling_mean_deviation(typical,20)
    cci = [((typical[i]-float(cci_sma[i]))/(0.015*float(cci_dev[i])))
           if cci_sma[i] is not None and cci_dev[i] is not None and cci_dev[i] > 0 else None
           for i in range(len(close))]
    if cci[-1] is not None and cci[-2] is not None:
        add_rating(other_ratings, 1.0 if cci[-1] < -100 and cci[-1] > cci[-2] else -1.0 if cci[-1] > 100 and cci[-1] < cci[-2] else 0.0)

    adx = adx_values(candles,14)
    pdi, mdi = _dmi_series(candles,14)
    if adx[-1] is not None and adx[-2] is not None and pdi[-1] is not None and mdi[-1] is not None:
        add_rating(other_ratings, _technical_rating_adx_value(
            float(adx[-1]), float(adx[-2]), float(pdi[-1]), float(mdi[-1])
        ))

    hl2 = [(h+l)/2.0 for h,l in zip(high,low)]
    ao_fast, ao_slow = sma(hl2,5), sma(hl2,34)
    ao = [float(a)-float(b) if a is not None and b is not None else None for a,b in zip(ao_fast,ao_slow)]
    if len(ao)>=3 and all(v is not None for v in ao[-3:]):
        a0,a1,a2 = float(ao[-1]),float(ao[-2]),float(ao[-3])
        bull = (a1 <= 0 < a0) or (a0 > 0 and a1 > 0 and a0 > a1 and a2 > a1)
        bear = (a1 >= 0 > a0) or (a0 < 0 and a1 < 0 and a0 < a1 and a2 < a1)
        add_rating(other_ratings, 1.0 if bull else -1.0 if bear else 0.0)

    if len(close)>10:
        momentum_now, momentum_prev = close[-1]-close[-11], close[-2]-close[-12]
        add_rating(other_ratings, 1.0 if momentum_now > momentum_prev else -1.0 if momentum_now < momentum_prev else 0.0)

    macd_line = [float(a)-float(b) for a,b in zip(ema(close,12),ema(close,26))]
    macd_signal = ema(macd_line,9)
    if macd_signal[-1] is not None:
        add_rating(other_ratings, 1.0 if macd_line[-1] > macd_signal[-1] else -1.0 if macd_line[-1] < macd_signal[-1] else 0.0)

    stoch_rsi_raw = _stoch_rsi_series(close,14,14)
    k_srsi = sma(stoch_rsi_raw,3)
    d_srsi = sma([float(v) if v is not None else None for v in k_srsi],3)
    ema50 = ema(close,50)
    if k_srsi[-1] is not None and d_srsi[-1] is not None and ema50[-1] is not None:
        down_trend, up_trend = price < float(ema50[-1]), price > float(ema50[-1])
        add_rating(other_ratings, 1.0 if down_trend and k_srsi[-1] < 20 and d_srsi[-1] < 20 and k_srsi[-1] > d_srsi[-1] else -1.0 if up_trend and k_srsi[-1] > 80 and d_srsi[-1] > 80 and k_srsi[-1] < d_srsi[-1] else 0.0)

    wr: list[float | None] = [None] * len(close)
    for i in range(13,len(close)):
        hh=max(high[i-13:i+1]); ll=min(low[i-13:i+1])
        wr[i] = None if hh == ll else -100.0*(hh-close[i])/(hh-ll)
    if wr[-1] is not None and wr[-2] is not None:
        add_rating(other_ratings, 1.0 if wr[-1] < -80 and wr[-1] > wr[-2] else -1.0 if wr[-1] > -20 and wr[-1] < wr[-2] else 0.0)

    ema13 = ema(close,13)
    if ema13[-1] is not None and ema13[-2] is not None and ema50[-1] is not None:
        bull_power, bear_power = high[-1]-float(ema13[-1]), low[-1]-float(ema13[-1])
        bull_prev, bear_prev = high[-2]-float(ema13[-2]), low[-2]-float(ema13[-2])
        up_trend, down_trend = price > float(ema50[-1]), price < float(ema50[-1])
        add_rating(other_ratings, 1.0 if up_trend and bear_power < 0 and bear_power > bear_prev else -1.0 if down_trend and bull_power > 0 and bull_power < bull_prev else 0.0)

    bp: list[float] = []
    tr: list[float] = []
    for i,candle in enumerate(candles):
        prev_close = candles[i-1].close if i else candle.close
        bp.append(candle.close-min(candle.low,prev_close))
        tr.append(max(candle.high,candles[i-1].close if i else candle.close)-min(candle.low,candles[i-1].close if i else candle.close))
    uo = None
    if len(close)>=28:
        def ratio(length: int) -> float | None:
            den=sum(tr[-length:])
            return None if den == 0 else sum(bp[-length:])/den
        r7, r14, r28 = ratio(7), ratio(14), ratio(28)
        if r7 is not None and r14 is not None and r28 is not None:
            uo = 100.0*(4.0*r7+2.0*r14+r28)/7.0
    if uo is not None:
        add_rating(other_ratings, 1.0 if uo > 70 else -1.0 if uo < 30 else 0.0)

    ma_score = sum(ma_ratings)/len(ma_ratings) if ma_ratings else None
    other_score = sum(other_ratings)/len(other_ratings) if other_ratings else None
    if ma_score is None and other_score is None:
        return "N/A"
    total_score = ((ma_score or 0.0)+(other_score or 0.0))/2.0 if ma_score is not None and other_score is not None else (ma_score if ma_score is not None else other_score)
    return _rating_status(total_score)

def analyze_hourly_market_phase(candles: list[Candle]) -> dict[str, Any]:
    """Analyze 1H regime/phase and MACD-location for reporting and end-phase gating."""
    unavailable = {
        "regime": "نامشخص", "phase": "نامشخص",
        "trend_score": None, "range_score": None,
        "macd_event": "بدون داده کافی", "detail": "داده کافی نیست",
    }
    # fetch_candles() already removes the still-forming candle.
    if len(candles) < 80:
        return unavailable

    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    adx = adx_values(candles, 14)
    rsi = rsi_values(closes, 14)
    md, sig = impulse(candles)
    if any(v is None for v in (adx[-1], adx[-4], rsi[-1], md[-1], sig[-1])):
        return unavailable

    lookback = 20
    travel = abs(closes[-1] - closes[-1-lookback])
    path = sum(abs(closes[i] - closes[i-1])
               for i in range(len(closes)-lookback, len(closes)))
    efficiency = travel / path if path > 0 else 0.0

    widths = []
    for end_idx in range(len(closes)-50, len(closes)+1):
        window = closes[end_idx-20:end_idx]
        if len(window) == 20:
            mean = sum(window) / 20.0
            variance = sum((x-mean)**2 for x in window) / 20.0
            widths.append(4.0 * math.sqrt(variance) / mean if mean else 0.0)
    baseline = sorted(widths[:-1])[len(widths[:-1])//2] if len(widths) > 2 else None
    compressed = bool(widths and baseline is not None and widths[-1] <= baseline * 1.10)

    adx_now, adx_prior = float(adx[-1]), float(adx[-4])
    range_score = ((35 if adx_now < 20 else 0)
                   + (35 if efficiency < 0.25 else 0)
                   + (30 if compressed else 0))
    hi, lo = max(highs[-48:]), min(lows[-48:])
    location = (closes[-1]-lo)/(hi-lo) if hi > lo else 0.5
    near_high, near_low = location >= 0.80, location <= 0.20

    histogram = [
        float(a)-float(b) if a is not None and b is not None else None
        for a, b in zip(md, sig)
    ]
    cross_age = None
    cross_direction = None
    for age in range(9):
        idx = len(histogram)-1-age
        if idx <= 0 or histogram[idx] is None or histogram[idx-1] is None:
            continue
        previous, current = float(histogram[idx-1]), float(histogram[idx])
        if previous <= 0 < current:
            cross_age, cross_direction = age, "bullish"
            break
        if previous >= 0 > current:
            cross_age, cross_direction = age, "bearish"
            break

    macd_event = "بدون تقاطع تازه"
    warning = ""
    if cross_age is not None and cross_age <= 3:
        if cross_direction == "bearish" and near_high:
            macd_event = "تقاطع نزولی نزدیک سقف"
            warning = "هشدار برگشت/تضعیف صعود؛ نیازمند تأیید قیمت"
        elif cross_direction == "bullish" and near_low:
            macd_event = "تقاطع صعودی نزدیک کف"
            warning = "هشدار برگشت/تضعیف نزول؛ نیازمند تأیید قیمت"
        elif cross_direction == "bullish" and near_high:
            macd_event = "تقاطع صعودی نزدیک سقف"
            warning = "شتاب صعودی/احتمال شکست؛ نه الزاماً برگشت"
        elif cross_direction == "bearish" and near_low:
            macd_event = "تقاطع نزولی نزدیک کف"
            warning = "شتاب نزولی/احتمال شکست کف؛ نه الزاماً برگشت"

    if range_score >= 65:
        return {
            "regime": "رنج", "phase": "بازار خنثی",
            "trend_score": 100-range_score, "range_score": range_score,
            "macd_event": macd_event,
            "detail": "ADX %.1f | ER %.2f | فشردگی نوسان %s | جایگاه %.0f%%" %
                      (adx_now, efficiency, "بله" if compressed else "خیر", location*100)
                      + ((" | " + warning) if warning else ""),
        }

    e20, e50 = ema(closes, 20), ema(closes, 50)
    bull = (e20[-1] is not None and e50[-1] is not None
            and e20[-1] > e50[-1] and e20[-1] > e20[-4])
    bear = (e20[-1] is not None and e50[-1] is not None
            and e20[-1] < e50[-1] and e20[-1] < e20[-4])
    hist_tail = [float(x) for x in histogram[-4:] if x is not None]
    if len(hist_tail) < 4:
        return unavailable
    hist_rising = hist_tail[-1] > hist_tail[-2] > hist_tail[-3]
    hist_falling = hist_tail[-1] < hist_tail[-2] < hist_tail[-3]
    macd_bull = float(md[-1]) > float(sig[-1])
    macd_bear = float(md[-1]) < float(sig[-1])

    # Early trend recognition: do not wait for EMA20/EMA50 alignment or a
    # high 1h ADX reading. Require price/EMA20 structure, EMA20 slope,
    # aligned Impulse MACD, a strengthening histogram, and minimum ER.
    ema20_rising = float(e20[-1]) > float(e20[-4])
    ema20_falling = float(e20[-1]) < float(e20[-4])
    early_bull = (
        not bull and closes[-1] > float(e20[-1]) and ema20_rising
        and macd_bull and hist_rising and efficiency >= 0.25
    )
    early_bear = (
        not bear and closes[-1] < float(e20[-1]) and ema20_falling
        and macd_bear and hist_falling and efficiency >= 0.25
    )
    early_direction = "صعودی" if early_bull else "نزولی" if early_bear else None
    direction = ("صعودی" if bull and macd_bull else
                 "نزولی" if bear and macd_bear else early_direction)
    weakening = (hist_falling if direction == "صعودی" else
                 hist_rising if direction == "نزولی" else False)
    rsi_now = float(rsi[-1])

    trend_score = min(100, (30 if adx_now >= 25 else 15 if adx_now >= 20 else 0)
                      + (25 if efficiency >= 0.45 else 12 if efficiency >= 0.30 else 0)
                      + (25 if direction else 0)
                      + (20 if ((hist_rising if direction == "صعودی" else hist_falling)
                                and direction) else 0))
    if direction is None:
        phase = "گذار / نامشخص"
    elif early_direction is not None:
        phase = "ابتدای روند"
    elif cross_age is not None and cross_age <= 4 and adx_now < 25:
        phase = "ابتدای روند"
    elif adx_now >= 22 and not weakening and efficiency >= 0.30:
        phase = "میانه روند"
    elif weakening and (adx_now < adx_prior
                        or (direction == "صعودی" and (rsi_now >= 68 or near_high))
                        or (direction == "نزولی" and (rsi_now <= 32 or near_low))):
        phase = "انتهای روند / احتمال فرسودگی"
    else:
        phase = "روند در حال شکل‌گیری"

    return {
        "regime": "روند " + direction if direction else "گذار / بدون جهت معتبر",
        "phase": phase, "trend_score": trend_score, "range_score": range_score,
        "macd_event": macd_event,
        "detail": "ADX %.1f | ER %.2f | RSI %.1f | جایگاه محدوده %.0f%%" %
                  (adx_now, efficiency, rsi_now, location*100)
                  + ((" | " + warning) if warning else ""),
    }

def compact_hourly_market_label(phase: dict[str, Any] | None) -> str:
    """Return concise Persian 1h direction and phase; never expose numeric scores."""
    if not isinstance(phase, dict):
        return "نامشخص - نامشخص"
    regime = str(phase.get("regime", "نامشخص"))
    if regime == "رنج":
        return "رنج -"
    if "صعودی" in regime:
        direction = "صعودی"
    elif "نزولی" in regime:
        direction = "نزولی"
    else:
        direction = "گذار"
    phase_name = str(phase.get("phase", "نامشخص"))
    if "ابتدای روند" in phase_name:
        stage = "ابتدای روند"
    elif "میانه روند" in phase_name:
        stage = "میانه روند"
    elif "انتهای روند" in phase_name:
        stage = "انتهای روند"
    elif "شکل‌گیری" in phase_name:
        stage = "در حال شکل‌گیری"
    elif "خنثی" in phase_name:
        stage = "خنثی"
    else:
        stage = "نامشخص"
    return f"{direction} - {stage}"

def report_indicator_lines(symbol):
    timeframes=("5m","15m","30m","1h","4h","1d")
    ratings={};macd={}
    for tf in timeframes:
        try:
            cs=fetch_candles(symbol,tf)
            ratings[tf]=calculate_technical_rating(cs) if len(cs)>=260 else "N/A"
            md,sg=impulse(cs)
            macd[tf]="BUY" if md and sg and md[-1] is not None and sg[-1] is not None and md[-1]>sg[-1] else "SELL" if md and sg and md[-1] is not None and sg[-1] is not None and md[-1]<sg[-1] else "N/A"
        except Exception as exc:
            ratings[tf]="N/A";macd[tf]="N/A";LOG.warning("Report indicators unavailable for %s %s: %s",symbol,tf,exc)
    icons={"BUY":"🟢","SELL":"🔴","NEUTRAL":"⚪","N/A":"⚪"}
    return [
        "   Technical Rating: "+" | ".join(f"{tf}: {icons.get(ratings[tf], '⚪')}" for tf in timeframes),
        "   Impulse MACD: "+" | ".join(f"{tf}: {macd[tf]}" for tf in timeframes)
    ]

def build_message(signals,state,tickers,manual=False,basket=None):
    gate_active=bool(((state.get("last_filter_report") or {}).get("gate") or {}).get("active"))
    title_prefix="🟡 دروازه BTC فعال | " if gate_active else ""
    lines=[f"{title_prefix}🔷 Scanner 5 | Kraken Futures | {datetime.now(REPORT_TZ):%Y-%m-%d %H:%M:%S} Tehran",
           "","━━ BTC STATUS ━━"]
    for sym in ("PF_XBTUSD","PF_XAUTUSD"):
        try:txt=context_text(sym,tickers.get(sym,{}))
        except Exception as exc:txt=f"{sym}: وضعیت بازار در دسترس نیست ({exc})"
        if sym=="PF_XAUTUSD":lines.extend(["","━━ XAUT / GOLD STATUS ━━"])
        lines.append(txt)
        lines.extend(report_indicator_lines(sym))
    if manual:
        snapshot = state.get("last_baskets") if isinstance(state.get("last_baskets"), dict) else {}
        lifecycle = state.get("btc_scan_lifecycle") if isinstance(state.get("btc_scan_lifecycle"), dict) else {}
        basket_direction = lifecycle.get("direction") or snapshot.get("direction") or state.get("last_basket_direction")
        snapshot_direction = snapshot.get("direction")
        cross_time_ms = lifecycle.get("cross_time_ms") or snapshot.get("cross_time_ms") or state.get("last_basket_cross_time_ms")
        lines.append("جهت آخرین تقاطع بیت‌کوین و مبنای سبدها: " + str(basket_direction or "نامشخص"))
        if snapshot_direction and basket_direction and snapshot_direction != basket_direction:
            lines.append("توجه: فهرست ذخیره‌شده هنوز با جهت تقاطع جدید بازرتبه‌بندی نشده است؛ داده‌های سبد جدید کامل نیست.")
        if cross_time_ms:
            try:
                cross_dt = datetime.fromtimestamp(int(cross_time_ms)/1000, tz=timezone.utc).astimezone(REPORT_TZ)
                lines.append(f"زمان تقاطع مبنا: {cross_dt:%Y-%m-%d %H:%M:%S} تهران")
            except Exception:
                pass
        lines.extend(["","━━ DAILY SIGNAL HISTORY ━━"])
        today=datetime.now(REPORT_TZ).date()
        items=[]
        for item in state.get("daily_signal_history",[]):
            try:
                dt=datetime.fromtimestamp(int(item["signal_time_ms"])/1000,tz=timezone.utc).astimezone(REPORT_TZ)
                if dt.date()==today:items.append((dt,item))
            except Exception:
                continue
        items.sort(key=lambda pair:pair[0])
        new_engine_count=sum(1 for _,item in items if item.get("engine_version")=="scanner5-basket-pivot-v2")
        previous_engine_count=len(items)-new_engine_count
        lines.append(
            f"سیگنال‌های موتور جدید: {new_engine_count} | سوابق موتور قبلی: {previous_engine_count}"
        )
        if not items:
            lines.append("امروز هنوز سیگنالی ثبت نشده است.")
        for dt,item in items:
            symbol=item.get("symbol","N/A")
            direction=item.get("direction","")
            try:
                current=ticker_price(tickers.get(symbol,{}))
                entry=float(item["signal_price"])
                if current is None or entry<=0:
                    movement=None;mark="⚪"
                else:
                    movement=(current-entry)/entry*100*(1 if direction=="BUY" else -1)
                    mark="🟢" if movement>0 else "🔴" if movement<0 else "⚪"
            except Exception:
                current=None;movement=None;mark="⚪"
            metrics=market_metrics_text(symbol,tickers.get(symbol,{}))
            movement_text=fmt_change(movement) if movement is not None else "N/A"
            direction_icon="🟢" if direction=="BUY" else "🔴" if direction=="SELL" else "⚪"
            lines.append(
                f"{dt:%H:%M:%S} | {symbol} {direction_icon} {direction} | {metrics} | "
                f"قیمت سیگنال {fmt_price(item.get('signal_price'))} | "
                f"قیمت الان {fmt_price(current)} | نتیجه حرکت {mark} {movement_text}"
            )
        # The final section of the manual report is always the last completed
        # scan's sequential filter funnel and per-stage rejections.
        lines.extend(["","━━ LAST CYCLE FILTER RESULTS ━━"])
        fr=state.get("last_filter_report")
        lines.append(
            f"سبد رشد/افت ۶ساعته: {fr.get('mover_basket_size',0) if isinstance(fr,dict) else 0} | "
            f"سبد ADX+ER شش‌ساعته: {fr.get('adx_er_basket_size',0) if isinstance(fr,dict) else 0} | "
            f"اجتماع سبدهای مجاز: {fr.get('basket_size',0) if isinstance(fr,dict) else 0} | "
            f"قبلاً سیگنال‌شده در همین ورود: {fr.get('already_signaled_in_basket',0) if isinstance(fr,dict) else 0} | "
            f"ورودی فیلتر اول: {state.get('last_symbols_scanned',0)} | "
            f"خطاهای داده: {state.get('last_data_errors',0)} | "
            f"سیگنال‌های همان چرخه: {state.get('last_signals_count',0)}"
        )
        if isinstance(fr,dict) and fr.get("report_version") == "scanner5-four-stage-v1":
            gate=fr.get("gate",{})
            lines.append("دروازه BTC: "+("فعال" if gate.get("active") else str(gate.get("reason","نامشخص"))))
            if fr.get("market_data_refreshing"):
                lines.append(
                    f"داده‌های شش‌ساعته در حال تکمیل است؛ باقی‌مانده: {fr.get('six_hour_pending',0)} ارز؛ "
                    f"ناموفق پس از تلاش مجدد: {fr.get('six_hour_failed',0)}."
                )
            funnel=fr.get("funnel")
            labels=(
                ("macd_1h","۱) هم‌جهتی MACD یک‌ساعته خود ارز"),
                ("sqzmom_15m","۲) الگوی قله/دره چهار میله آخر SQZMOM پانزده‌دقیقه‌ای"),
                ("impulse_signal_slope_5m","۳) هم‌جهتی شیب خط سیگنال Impulse MACD پنج‌دقیقه‌ای"),
                ("impulse_pivot_1m","۴) چرخش خط سیگنال Impulse MACD یک‌دقیقه‌ای در مهلت ۳۰ دقیقه"),
            )
            if isinstance(funnel,dict):
                lines.append("فیلتر | ورودی | ردشده | خروجی")
                for key,label in labels:
                    row=funnel.get(key,{})
                    lines.append(
                        f"{label} | {row.get('entered',0)} | {row.get('rejected',0)} | {row.get('passed',0)}"
                    )
                lines.append(f"عبور از آخرین فیلتر: {fr.get('final_pass',0)}")
                lines.append("کنترل پیوستگی زنجیره: "+("سالم" if fr.get("chain_valid") else "ناسازگار"))
            else:
                lines.append("جزئیات زنجیره فیلترها در state این چرخه موجود نیست.")
        else:
            lines.append("گزارش زنجیره‌ای معتبر برای آخرین چرخه موجود نیست.")
    else:
        lines.extend(["","━━ NEW SIGNALS ━━"])
        if not signals:
            lines.append("در این چرخه سیگنال تأییدشده‌ای وجود ندارد.")
        for item in signals:
            symbol=item.get("symbol","N/A")
            direction=item.get("direction","")
            direction_icon="🟢" if direction=="BUY" else "🔴" if direction=="SELL" else "⚪"
            lines.append(f"🔵 {symbol} {direction_icon} {direction} | قیمت صدور {fmt_price(item.get('signal_price'))}")
            lines.extend(report_indicator_lines(symbol))
    return "\n".join(lines)

def update_daily_package(archive_dir,cycle_id,report_type,metadata,state):
    """Atomically merge reports and signals into the date-scoped archive package."""
    day_dir=archive_dir.parent
    package_path=day_dir/"daily-package.json"
    day=day_dir.parent.parent.name+day_dir.parent.name+day_dir.name
    report_name="manual-report.txt" if report_type=="manual" else "automatic-report.txt"

    # Manual and automatic report subprocesses can finish concurrently. Use the
    # shared state lock and merge existing package content instead of replacing it.
    with _state_lock():
        try:
            package=json.loads(package_path.read_text(encoding="utf-8"))
            if not isinstance(package,dict):
                package={}
        except Exception:
            package={}

        signals_by_key={}
        existing_signals=package.get("signals",[])
        if isinstance(existing_signals,list):
            for item in existing_signals:
                if isinstance(item,dict):
                    key=(item.get("signal_time_ms"),item.get("symbol"),item.get("direction"),item.get("signal_price"))
                    signals_by_key[key]=item
        history=state.get("daily_signal_history",[])
        if isinstance(history,list):
            for item in history:
                try:
                    dt=datetime.fromtimestamp(int(item["signal_time_ms"])/1000,tz=timezone.utc).astimezone(REPORT_TZ)
                    if dt.strftime("%Y%m%d")==day:
                        key=(item.get("signal_time_ms"),item.get("symbol"),item.get("direction"),item.get("signal_price"))
                        signals_by_key[key]=item
                except Exception:
                    continue
        day_signals=sorted(
            signals_by_key.values(),
            key=lambda item:int(item.get("signal_time_ms",0) or 0)
        )

        reports=package.get("reports",[])
        if not isinstance(reports,list):
            reports=[]
        relative_dir=archive_dir.relative_to(day_dir).as_posix()
        entry={
            "cycle_id":cycle_id,
            "report_type":report_type,
            "created_at_tehran":metadata.get("created_at_tehran"),
            "report_file":relative_dir+"/"+report_name,
            "metadata_file":relative_dir+"/metadata.json",
            "charts":[relative_dir+"/charts/"+p.name for p in sorted((archive_dir/"charts").glob("*.png"))],
        }
        reports_by_id={
            str(item.get("cycle_id")):item
            for item in reports if isinstance(item,dict) and item.get("cycle_id")
        }
        reports_by_id[cycle_id]=entry
        merged_reports=sorted(
            reports_by_id.values(),
            key=lambda item:str(item.get("created_at_tehran",""))
        )
        package={
            "date_tehran":day[:4]+"-"+day[4:6]+"-"+day[6:8],
            "updated_at_tehran":datetime.now(REPORT_TZ).isoformat(),
            "signal_count":len(day_signals),
            "signals":day_signals,
            "reports":merged_reports,
        }
        tmp=package_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(package,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        tmp.replace(package_path)

def run(manual_report=False,status_report=False):
    state=load_state()
    try:tickers=get_tickers()
    except Exception as exc:
        LOG.warning("Ticker snapshot unavailable; scanning/report continues with N/A live prices: %s",exc)
        tickers={}
    if manual_report:
        from scanner5_engine import refresh_basket_snapshot
        state = refresh_basket_snapshot(state)
        state = save_state(state)
        cycle_id=datetime.now(REPORT_TZ).strftime("%Y%m%dT%H%M%S_%f")+f"-{os.getpid()}"
        archive_dir=Path(__file__).resolve().parent/"reports"/datetime.now(REPORT_TZ).strftime("%Y/%m/%d")/cycle_id
        archive_dir.mkdir(parents=True,exist_ok=True)
        try:
            from scanner5_display import send_signal_charts
            send_signal_charts(["PF_XBTUSD","PF_XAUTUSD"],[],archive_dir=str(archive_dir))
        except Exception as e:LOG.warning("Charts unavailable for manual report; text continues: %s",e)
        report_text=build_message([],state,tickers,True)
        (archive_dir/"manual-report.txt").write_text(report_text+"\n",encoding="utf-8")
        today=datetime.now(REPORT_TZ).date()
        todays_signals=[]
        for item in state.get("daily_signal_history",[]):
            try:
                if datetime.fromtimestamp(int(item["signal_time_ms"])/1000,tz=timezone.utc).astimezone(REPORT_TZ).date()==today:
                    todays_signals.append(item)
            except Exception:
                continue
        metadata={"cycle_id":cycle_id,"report_type":"manual","created_at_tehran":datetime.now(REPORT_TZ).isoformat(),"symbols":["PF_XBTUSD","PF_XAUTUSD"],"signal_count":len(todays_signals),"signals":todays_signals}
        (archive_dir/"metadata.json").write_text(json.dumps(metadata,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        update_daily_package(archive_dir,cycle_id,"manual",metadata,state)
        return 0 if send_text(report_text) else 1

    pending=state.get("pending_signal_report")
    if isinstance(pending,list) and pending:
        if not send_text(build_message(pending,state,tickers)):
            LOG.error("Previously generated signal report is still pending Telegram delivery")
            return -1
        state.pop("pending_signal_report",None)
        state=save_state(state)

    from scanner5_engine import run_engine_cycle, ENGINE_VERSION
    try:
        state, raw_signals, basket, filter_report, gate_report = run_engine_cycle(state,tickers)
    except Exception:
        LOG.exception("New Scanner 5 engine cycle failed")
        return -1

    # Merge Telegram removals received while this scan was running before any
    # newly confirmed signal can be persisted or reported.
    latest_state=load_state()
    excluded=set(state.get("excluded_symbols",[])) | set(latest_state.get("excluded_symbols",[]))
    state["excluded_symbols"]=sorted(excluded)
    raw_signals=[item for item in raw_signals if item.get("symbol") not in excluded]
    basket=[item for item in basket if item.get("symbol") not in excluded]
    state["basket_entries"]={k:v for k,v in state.get("basket_entries",{}).items() if k not in excluded}
    state["last_basket"]=[
        item for item in state.get("last_basket", basket)
        if str(item.get("symbol","")).upper() not in excluded
    ]

    history=state.get("daily_signal_history",[])
    history=history if isinstance(history,list) else []
    keys=set(state.get("emitted_cross_keys",[]))
    signals=[]
    for raw in raw_signals:
        key=f"{raw['symbol']}|{raw['direction']}|{raw.get('basket_entered_at_ms')}|{raw.get('cross_time_ms')}|{ENGINE_VERSION}"
        if key in keys:
            continue
        item={
            "symbol":raw["symbol"],"direction":raw["direction"],
            "signal_time_ms":int(raw.get("signal_time_ms") or time.time()*1000),
            "signal_price":raw.get("signal_price"),"signal_price_last_time":raw.get("signal_price_last_time"),"cross_time_ms":raw.get("cross_time_ms"),
            "basket_entered_at_ms":raw.get("basket_entered_at_ms"),
            "btc_cross_confirmed_ms":raw.get("btc_cross_confirmed_ms"),
            "filter_trace":raw.get("filter_trace",{}),
            "engine_version":ENGINE_VERSION,"six_hour_change":raw.get("six_hour_change"),
            "adx":raw.get("adx"),"er":raw.get("er"),"adx_er_score":raw.get("adx_er_score"),
            "basket_sources":raw.get("basket_sources",[]),
        }
        signals.append(item)
        history.append(item)
        keys.add(key)

    state.update({
        "daily_signal_history":history,
        "daily_signal_history_date_tehran":datetime.now(REPORT_TZ).date().isoformat(),
        "emitted_cross_keys":list(keys)[-5000:],
        "last_filter_report":filter_report,
        "last_signals_count":len(signals),
        "last_symbols_scanned":filter_report.get("eligible_filter_input",len(basket)),
        "last_cycle_at_ms":int(time.time()*1000),
    })
    state=save_state(state)
    basket=state.get("last_basket",basket)
    exclusion_times=state.get("excluded_symbols_at_ms",{})
    filtered_signals=[]
    for item in signals:
        removed_at=int(exclusion_times.get(str(item.get("symbol","")).upper(),0) or 0)
        if not removed_at or int(item.get("signal_time_ms",0) or 0)<removed_at:
            filtered_signals.append(item)
    if len(filtered_signals)!=len(signals):
        filter_report["signals_suppressed_by_removal"]=len(signals)-len(filtered_signals)
        signals=filtered_signals
        state["last_signals_count"]=len(signals)
        state["last_filter_report"]=filter_report
        state=save_state(state)

    if signals or status_report:
        cycle_id=datetime.now(REPORT_TZ).strftime("%Y%m%dT%H%M%S_%f")+f"-{os.getpid()}"
        archive_dir=Path(__file__).resolve().parent/"reports"/datetime.now(REPORT_TZ).strftime("%Y/%m/%d")/cycle_id
        archive_dir.mkdir(parents=True,exist_ok=True)
        report_symbols=["PF_XBTUSD","PF_XAUTUSD"]+[x["symbol"] for x in signals]
        try:
            from scanner5_display import send_signal_charts
            send_signal_charts(report_symbols,signals,archive_dir=str(archive_dir))
        except Exception as e:LOG.warning("Charts unavailable; text report continues: %s",e)
        report_text=build_message(signals,state,tickers,False,basket)
        (archive_dir/"automatic-report.txt").write_text(report_text+"\n",encoding="utf-8")
        metadata={"cycle_id":cycle_id,"report_type":"automatic","created_at_tehran":datetime.now(REPORT_TZ).isoformat(),"symbols":report_symbols,"signal_count":len(signals),"signals":signals,"basket":basket,"filter_report":filter_report}
        (archive_dir/"metadata.json").write_text(json.dumps(metadata,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        update_daily_package(archive_dir,cycle_id,"automatic",metadata,state)
        if not send_text(report_text):
            if signals:
                state["pending_signal_report"]=signals
                state=save_state(state)
            LOG.error("Telegram report delivery failed; cycle will retry")
            return -1
    return len(signals)

if __name__=="__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(message)s")
    p=argparse.ArgumentParser();p.add_argument("--manual-report",action="store_true");p.add_argument("--status-report",action="store_true");a=p.parse_args()
    try:raise SystemExit(0 if run(a.manual_report,a.status_report)>=0 else 1)
    except Exception:LOG.exception("Scanner 5 cycle failed");raise SystemExit(1)
