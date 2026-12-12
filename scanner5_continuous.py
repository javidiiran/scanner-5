#!/usr/bin/env python3
"""Scanner 5 Telegram controls and independent scan/report scheduler."""
from __future__ import annotations
import json, logging, os, signal, subprocess, sys, threading, time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

ROOT=Path(__file__).resolve().parent
CONTROL=ROOT/"scan_control.json"
STATE=ROOT/"state.json"
DAILY_STATE=ROOT/"daily_report_state.json"
KEY="scanner5_v1"
SCANNER=ROOT/"scanner.py"
LOG=logging.getLogger("scanner5-continuous")
SESSION_MINUTES=350
SCAN_INTERVAL_SECONDS=15
STATE_PERSIST_INTERVAL_SECONDS=300
_LAST_STATE_PUSH_AT=0.0
_LAST_BASKET_SIGNATURE=None
TEHRAN=ZoneInfo("Asia/Tehran")


def read_control():
    try:
        data=json.loads(CONTROL.read_text())
        return data if isinstance(data,dict) else {"scan_enabled":True}
    except Exception:
        return {"scan_enabled":True}


def write_control(data):
    tmp=CONTROL.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n")
    tmp.replace(CONTROL)


class TelegramControl:
    def __init__(self):
        self.token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
        self.chat=str(os.getenv("TELEGRAM_CHAT_ID","")).strip()
        self.base=f"https://api.telegram.org/bot{self.token}"
        self.enabled=bool(read_control().get("scan_enabled",True))
        self.offset=0
        self.stop=threading.Event()
        self.manual=threading.Event()
        self.status=threading.Event()
        self.status.set()
        self.state_dirty=threading.Event()
        self.thread=None

    def api(self,method,params=None):
        response=requests.post(f"{self.base}/{method}",data=params or {},timeout=35)
        response.raise_for_status()
        payload=response.json()
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram {method} returned ok=false")
        return payload

    def panel(self):
        keyboard={"inline_keyboard":[
            [{"text":"▶ START SCAN","callback_data":"s5_start"},
             {"text":"■ STOP SCAN","callback_data":"s5_stop"}],
            [{"text":"📋 MANUAL DAILY REPORT","callback_data":"s5_manual"}],
            [{"text":"📈 SHOW 6H MOVERS","callback_data":"s5_movers"}],
            [{"text":"📊 SHOW 6H ADX+ER","callback_data":"s5_adxer"}],
            [{"text":"🗑 CLEAR TODAY SIGNALS","callback_data":"s5_clear"}]
        ]}
        self.api("sendMessage",{"chat_id":self.chat,
            "text":f"Scanner 5 control panel — scan status: {'ENABLED' if self.enabled else 'DISABLED'}",
            "reply_markup":json.dumps(keyboard,ensure_ascii=False)})

    def clear_history(self):
        from scanner import update_state_document
        now_ms=int(time.time()*1000)
        today=datetime.now(TEHRAN).date()
        today_text=today.isoformat()
        count_box={"count":0}
        def is_today(item):
            try:
                dt=datetime.fromtimestamp(
                    int(item["signal_time_ms"])/1000,tz=timezone.utc
                ).astimezone(TEHRAN)
                return dt.date()==today
            except Exception:
                return False
        def mutate(state):
            history=state.get("daily_signal_history",[])
            if not isinstance(history,list):
                history=[]
            count_box["count"]=sum(1 for item in history if is_today(item))
            state["daily_signal_history"]=[item for item in history if not is_today(item)]
            pending=state.get("pending_signal_report",[])
            if isinstance(pending,list):
                pending=[item for item in pending if not is_today(item)]
                if pending:
                    state["pending_signal_report"]=pending
                else:
                    state.pop("pending_signal_report",None)
            clear_map=state.get("daily_history_clear_at_ms_by_date",{})
            if not isinstance(clear_map,dict):
                clear_map={}
            clear_map[today_text]=now_ms
            state["daily_history_clear_at_ms_by_date"]=clear_map
            state["daily_signal_history_date_tehran"]=today_text
            state["daily_history_clear_at_ms"]=now_ms
            return state
        update_state_document(mutate)
        count=count_box["count"]
        self.state_dirty.set()
        self.manual.set()
        self.api("sendMessage",{"chat_id":self.chat,
            "text":f"Today's signal history cleared: {count}. Earlier days, basket exclusions and engine state were preserved."})

    def handle(self,update):
        callback=update.get("callback_query") or {}
        message=callback.get("message") or {}
        if str((message.get("chat") or {}).get("id"))!=self.chat:
            return
        action=callback.get("data","")
        if action.startswith("s5_remove:"):
            # Callback identity is scoped to one basket and one direction:
            # s5_remove:<source>:<direction>:<symbol>
            parts=action.split(":",3)
            if len(parts)==4:
                _,basket_source,direction,symbol=parts
                basket_source=basket_source.strip().upper()
                direction=direction.strip().upper()
                symbol=symbol.strip().upper()
                if (basket_source in ("6H_MOVERS","6H_ADX_ER")
                        and direction in ("BUY","SELL") and symbol):
                    from scanner import update_state_document
                    from scanner5_engine import remove_from_basket
                    update_state_document(
                        lambda state: remove_from_basket(
                            state,symbol,basket_source,direction
                        )
                    )
                    self.state_dirty.set()
                    self.api("sendMessage",{"chat_id":self.chat,
                        "text":f"{symbol} از سبد {basket_source} در جهت {direction} حذف شد؛ رتبه بعدی همان سبد و همان جهت جایگزین می‌شود. سبد دیگر و جهت مخالف تغییر نمی‌کنند."})
        elif action=="s5_start":
            was_enabled=self.enabled
            self.enabled=True
            write_control({"scan_enabled":True})
            self.state_dirty.set()
            if not was_enabled:
                self.status.set()
                response="Scanner 5 ENABLED; a full status report will be sent in the next scan cycle."
            else:
                response="Scanner 5 is already ENABLED; no duplicate startup report was queued."
            self.api("sendMessage",{"chat_id":self.chat,"text":response})
        elif action=="s5_stop":
            self.enabled=False
            write_control({"scan_enabled":False})
            self.state_dirty.set()
            self.api("sendMessage",{"chat_id":self.chat,"text":"Scanner 5 DISABLED; the active scan will be stopped."})
        elif action=="s5_manual":
            self.manual.set()
            self.api("sendMessage",{"chat_id":self.chat,"text":"Manual daily report queued; it runs independently of the market scan."})
        elif action in ("s5_baskets","s5_movers","s5_adxer"):
            from scanner import read_state_document
            document=read_state_document()
            state=document.get(KEY,{}) if isinstance(document,dict) else {}
            snapshot=state.get("last_baskets",{}) if isinstance(state,dict) else {}
            if not isinstance(snapshot,dict) or not snapshot:
                self.api("sendMessage",{"chat_id":self.chat,"text":"هنوز snapshot معتبری از دو سبد برای نمایش ثبت نشده است."})
            else:
                lifecycle=state.get("btc_scan_lifecycle",{}) if isinstance(state.get("btc_scan_lifecycle"),dict) else {}
                direction=lifecycle.get("direction") or snapshot.get("direction","نامشخص")
                snapshot_direction=snapshot.get("direction","نامشخص")
                cross_ms=int(lifecycle.get("cross_time_ms") or snapshot.get("cross_time_ms",0) or 0)
                cross_text="نامشخص"
                if cross_ms:
                    cross_text=datetime.fromtimestamp(cross_ms/1000,tz=timezone.utc).astimezone(TEHRAN).strftime("%Y-%m-%d %H:%M:%S")
                all_groups=(
                    ("movers","سبد رشد/افت شش‌ساعته","مرتب‌سازی: بیشترین رشد برای BUY یا بیشترین افت برای SELL"),
                    ("adx_er","سبد ADX+ER شش‌ساعته","مرتب‌سازی: امتیاز ADX × |ER| از بیشترین به کمترین"),
                )
                groups=(
                    tuple(group for group in all_groups
                          if (action=="s5_movers" and group[0]=="movers")
                          or (action=="s5_adxer" and group[0]=="adx_er"))
                    if action!="s5_baskets" else all_groups
                )
                for key,title,sort_note in groups:
                    rows=snapshot.get(key,[])
                    rows=rows if isinstance(rows,list) else []
                    lines=[
                        f"{title} | جهت آخرین تقاطع BTC: {direction}",
                        f"جهت snapshot فهرست: {snapshot_direction}",
                        f"زمان تقاطع مبنا: {cross_text} تهران",
                        sort_note,
                        f"تعداد: {len(rows)}",
                    ]
                    if snapshot_direction != direction:
                        lines.append("هشدار: این فهرست متعلق به جهت قبلی است؛ تا تکمیل داده‌های شش‌ساعته، رتبه‌بندی جدید جایگزین نشده است.")
                    keyboard=[]
                    for row in rows:
                        symbol=str(row.get("symbol","N/A")).upper()
                        change=row.get("six_hour_change")
                        adx=row.get("adx")
                        er=row.get("er")
                        score=row.get("adx_er_score")
                        pdi=row.get("plus_di")
                        mdi=row.get("minus_di")
                        change_text=f"{float(change):+.2f}%" if change is not None else "N/A"
                        adx_text=f"{float(adx):.1f}" if adx is not None else "N/A"
                        er_text=f"{float(er):+.3f}" if er is not None else "N/A"
                        score_text=f"{float(score):.2f}" if score is not None else "N/A"
                        di_text=f"{float(pdi):.1f}/{float(mdi):.1f}" if pdi is not None and mdi is not None else "N/A"
                        rank=int(row.get("rank",len(lines)-4) or 0)
                        lines.append(f"{rank}. {symbol} | تغییر ۶ساعته {change_text} | ADX {adx_text} | ER {er_text} | امتیاز {score_text} | +DI/-DI {di_text}")
                        source_id="6H_MOVERS" if key=="movers" else "6H_ADX_ER"
                        keyboard.append([{"text":f"✖ حذف {symbol} از همین سبد","callback_data":f"s5_remove:{source_id}:{snapshot_direction}:{symbol}"}])
                    if not rows:
                        lines.append("در این سبد ارزی واجد شرایط وجود ندارد.")
                    payload={"chat_id":self.chat,"text":"\n".join(lines)}
                    if keyboard:
                        payload["reply_markup"]=json.dumps({"inline_keyboard":keyboard},ensure_ascii=False)
                    self.api("sendMessage",payload)
        elif action=="s5_clear":
            self.clear_history()
        if callback.get("id"):
            try:self.api("answerCallbackQuery",{"callback_query_id":callback["id"]})
            except Exception:pass

    def poll(self):
        if not self.token or not self.chat:
            return
        try:
            response=requests.get(f"{self.base}/getUpdates",
                params={"offset":self.offset,"timeout":20,
                        "allowed_updates":json.dumps(["callback_query"])},timeout=30)
            response.raise_for_status()
            for update in response.json().get("result",[]):
                self.offset=max(self.offset,int(update.get("update_id",0))+1)
                self.handle(update)
        except Exception as exc:
            LOG.warning("Telegram polling: %s",exc)

    def loop(self):
        while not self.stop.is_set():
            self.poll()

    def start(self):
        if not self.token or not self.chat:
            LOG.warning("Telegram credentials are missing; control panel is disabled")
            return
        self.thread=threading.Thread(target=self.loop,daemon=True)
        self.thread.start()
        for attempt in range(5):
            try:
                self.panel()
                return
            except Exception as exc:
                LOG.warning("Control panel delivery attempt %d/5 failed: %s",attempt+1,exc)
                if attempt<4:time.sleep(5)
        LOG.error("Scanner 5 control panel could not be delivered after five attempts")


def daily_report_sent(day):
    try:
        data=json.loads(DAILY_STATE.read_text())
        return data.get("last_auto_daily_report")==day
    except Exception:
        return False


def due_daily(now=None):
    now=now or datetime.now(TEHRAN)
    day=now.date().isoformat()
    return now.hour==23 and now.minute>=50 and not daily_report_sent(day)


def mark_daily(day=None):
    day=day or datetime.now(TEHRAN).date().isoformat()
    try:
        data=json.loads(DAILY_STATE.read_text())
        if not isinstance(data,dict):data={}
    except Exception:
        data={}
    data["last_auto_daily_report"]=day
    tmp=DAILY_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n")
    tmp.replace(DAILY_STATE)


def _basket_signature():
    try:
        from scanner import read_state_document
        data=read_state_document()
        state=data.get(KEY,{}) if isinstance(data,dict) else {}
        entries=state.get("basket_entries",{}) if isinstance(state,dict) else {}
        return tuple(sorted((str(symbol),int(value.get("entered_at_ms",0)),str(value.get("direction","")))
                            for symbol,value in entries.items() if isinstance(value,dict)))
    except Exception:
        return ()


def persist_runtime_state(force=False):
    """Persist runtime state and retry any previously committed but unpushed state."""
    global _LAST_STATE_PUSH_AT, _LAST_BASKET_SIGNATURE
    if os.getenv("GITHUB_ACTIONS","").lower()!="true":
        return
    try:
        basket_signature=_basket_signature()
        basket_changed=basket_signature!=_LAST_BASKET_SIGNATURE
        state_dirty=subprocess.run(["git","diff","--quiet","--","state.json"],
            cwd=ROOT,check=False).returncode!=0
        control_dirty=subprocess.run(["git","diff","--quiet","--","scan_control.json"],
            cwd=ROOT,check=False).returncode!=0
        daily_dirty=subprocess.run(["git","diff","--quiet","--","daily_report_state.json"],
            cwd=ROOT,check=False).returncode!=0
        archive_status=subprocess.run(["git","status","--porcelain","--","reports"],
            cwd=ROOT,check=True,capture_output=True,text=True)
        archive_dirty=bool(archive_status.stdout.strip())

        # A failed push/rebase leaves a local commit while the working tree is
        # clean. Detect that commit explicitly so the next cycle retries it.
        ahead_check=subprocess.run(["git","rev-list","--count","origin/main..HEAD"],
            cwd=ROOT,check=False,capture_output=True,text=True)
        if ahead_check.returncode!=0:
            subprocess.run(["git","fetch","origin","main"],cwd=ROOT,check=True,timeout=60)
            ahead_check=subprocess.run(["git","rev-list","--count","origin/main..HEAD"],
                cwd=ROOT,check=True,capture_output=True,text=True)
        has_unpushed=int(ahead_check.stdout.strip() or "0")>0

        if not force and not state_dirty and not control_dirty and not daily_dirty and not archive_dirty and not has_unpushed:
            return
        if (not force and state_dirty and not control_dirty and not daily_dirty
                and not archive_dirty and not basket_changed and not has_unpushed
                and time.monotonic()-_LAST_STATE_PUSH_AT<STATE_PERSIST_INTERVAL_SECONDS):
            return

        subprocess.run(["git","config","user.name","github-actions[bot]"],cwd=ROOT,check=True)
        subprocess.run(["git","config","user.email","41898282+github-actions[bot]@users.noreply.github.com"],cwd=ROOT,check=True)
        add_paths=["state.json","scan_control.json","daily_report_state.json"]
        if (ROOT/"reports").exists():
            add_paths.append("reports")
        subprocess.run(["git","add",*add_paths],cwd=ROOT,check=True)
        staged=subprocess.run(["git","diff","--cached","--quiet"],cwd=ROOT,check=False)
        if staged.returncode!=0:
            subprocess.run(["git","commit","-m","Persist Scanner 5 runtime state"],cwd=ROOT,check=True,timeout=60)

        subprocess.run(["git","fetch","origin","main"],cwd=ROOT,check=True,timeout=60)
        rebase=subprocess.run(["git","rebase","origin/main"],cwd=ROOT,check=False,timeout=120)
        if rebase.returncode:
            subprocess.run(["git","rebase","--abort"],cwd=ROOT,check=False)
            LOG.error("Scanner 5 state rebase failed; pending local commit retained for retry")
            return

        ahead_check=subprocess.run(["git","rev-list","--count","origin/main..HEAD"],
            cwd=ROOT,check=True,capture_output=True,text=True)
        if int(ahead_check.stdout.strip() or "0")>0:
            pushed=subprocess.run(["git","push","origin","HEAD:main"],cwd=ROOT,check=False,timeout=120)
            if pushed.returncode:
                LOG.error("Scanner 5 runtime state push failed; next cycle will retry the unpushed commit")
                return
            subprocess.run(["git","fetch","origin","main"],cwd=ROOT,check=True,timeout=60)
        _LAST_STATE_PUSH_AT=time.monotonic()
        _LAST_BASKET_SIGNATURE=basket_signature
    except Exception:
        LOG.exception("Scanner 5 state persistence failed; pending changes will be retried")

def _launch(args):
    return subprocess.Popen([sys.executable,"-u",str(SCANNER)]+args,cwd=ROOT)


def _stop_process(process,label):
    if process is None or process.poll() is not None:
        return
    LOG.info("Stopping %s process",label)
    process.terminate()
    try:process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def run_session():
    control=TelegramControl()
    previous_sigterm=signal.getsignal(signal.SIGTERM)
    previous_sigint=signal.getsignal(signal.SIGINT)
    def request_shutdown(signum, frame):
        LOG.warning("Received shutdown signal %s; stopping Scanner 5 cleanly",signum)
        control.stop.set()
    signal.signal(signal.SIGTERM,request_shutdown)
    signal.signal(signal.SIGINT,request_shutdown)
    control.start()
    deadline=time.monotonic()+SESSION_MINUTES*60
    scan_process=None
    manual_process=None
    daily_process=None
    daily_process_day=None
    daily_retry_after=0.0
    scan_retry_after=0.0
    try:
        while time.monotonic()<deadline and not control.stop.is_set():
            if control.state_dirty.is_set():
                control.state_dirty.clear()
                persist_runtime_state(force=True)

            if control.manual.is_set():
                control.manual.clear()
                if manual_process is None or manual_process.poll() is not None:
                    manual_process=_launch(["--manual-report"])
                    LOG.info("Independent manual report started")
                else:
                    LOG.info("Manual report already running; duplicate request coalesced")

            now=datetime.now(TEHRAN)
            today=now.date().isoformat()
            if daily_process is None and time.monotonic()>=daily_retry_after and due_daily(now):
                daily_process_day=today
                if manual_process is not None and manual_process.poll() is None:
                    daily_process=manual_process
                    LOG.info("The active manual report will also satisfy the 23:50 daily report")
                else:
                    daily_process=_launch(["--manual-report"])
                    LOG.info("Independent 23:50 Tehran daily report started for %s",today)

            if manual_process is not None and manual_process.poll() is not None:
                code=manual_process.returncode
                LOG.info("Manual report finished with exit code %s",code)
                persist_runtime_state(force=True)
                manual_process=None

            if daily_process is not None and daily_process.poll() is not None:
                code=daily_process.returncode
                LOG.info("23:50 daily report finished with exit code %s",code)
                if code==0:
                    mark_daily(daily_process_day)
                    persist_runtime_state(force=True)
                    daily_retry_after=0.0
                else:
                    daily_retry_after=time.monotonic()+60
                    LOG.error("Daily report failed; retrying in 60 seconds")
                daily_process=None
                daily_process_day=None

            if control.enabled and scan_process is None and time.monotonic()>=scan_retry_after:
                args=["--status-report"] if control.status.is_set() else []
                if args:control.status.clear()
                scan_process=_launch(args)
                LOG.info("Market scan cycle started%s", " with status report" if args else "")
            elif not control.enabled and scan_process is not None:
                _stop_process(scan_process,"market scan")
                scan_process=None
                persist_runtime_state(force=True)

            if scan_process is not None and scan_process.poll() is not None:
                code=scan_process.returncode
                LOG.info("Market scan cycle finished with exit code %s",code)
                scan_process=None
                if code!=0:
                    control.status.set()
                    scan_retry_after=time.monotonic()+30
                    LOG.error("Scan cycle failed; retrying with a status report in 30 seconds")
                else:
                    scan_retry_after=time.monotonic()+SCAN_INTERVAL_SECONDS
                persist_runtime_state(force=False)

            time.sleep(1)

        return 0
    finally:
        _stop_process(scan_process,"market scan")
        _stop_process(manual_process,"manual report")
        _stop_process(daily_process,"daily report")
        control.stop.set()
        if control.thread:
            control.thread.join(timeout=3)
        persist_runtime_state(force=True)
        signal.signal(signal.SIGTERM,previous_sigterm)
        signal.signal(signal.SIGINT,previous_sigint)


if __name__=="__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),
        format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(run_session())
