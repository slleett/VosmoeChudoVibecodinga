import asyncio, json, os, re, sqlite3, datetime as dt
from zoneinfo import ZoneInfo

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
SESSION = os.environ["TG_SESSION"]
CHAT = os.environ["TG_CHAT"]  # название группы или числовой id
ACCESS_KEY = os.getenv("ACCESS_KEY", "")
GEMINI_KEY = os.getenv("GEMINI_API_KEY") or os.environ["ANTHROPIC_API_KEY"]  # подойдёт любое из двух имён
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite")
AI_INTERVAL = float(os.getenv("AI_INTERVAL", "5"))  # пауза между запросами, сек (бесплатный лимит)
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Kyiv"))
DB_PATH = os.getenv("DB_PATH", "app.db")
BACKFILL = int(os.getenv("BACKFILL", "30"))

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
SCHEDULE = json.load(open("schedule.json", encoding="utf-8"))
for k in SCHEDULE:
    SCHEDULE[k].sort(key=lambda l: l["start"])
SUBJECTS = sorted({l["subject"] for d in SCHEDULE.values() for l in d})

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("CREATE TABLE IF NOT EXISTS items(msg_id INTEGER PRIMARY KEY, kind TEXT, subject TEXT, on_date TEXT, text TEXT, created TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS seen(msg_id INTEGER PRIMARY KEY)")
db.commit()

http = httpx.AsyncClient(timeout=60)
ai_lock = asyncio.Lock()
client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
app = FastAPI()

SYSTEM = """You read messages from a school class group chat and decide if a message is about lessons.
Reply with ONLY JSON: {"relevant": bool, "kind": "homework|cancel|change|test|info", "subject": string|null, "on_date": "YYYY-MM-DD"|null, "text": string}
- homework: an assignment. on_date = the lesson date it is due for, only if stated or obvious, else null.
- cancel: a lesson is cancelled or will not happen. on_date = that day.
- change: schedule change (moved time, replacement teacher, room, swapped lessons).
- test: a test, exam or quiz.
- info: other lesson-related info.
- subject must be exactly one of the given subjects, or null.
- text: a short summary in the message's language that keeps the details (pages, exercise numbers, new times).
If the message is not about lessons (chat, greetings, memes): {"relevant": false}"""


async def classify(text, when):
    now = when.astimezone(TZ)
    user = f"Today: {now:%Y-%m-%d} ({now:%A}). Subjects: {', '.join(SUBJECTS)}.\nMessage:\n{text}"
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    async with ai_lock:  # по одному запросу, чтобы не упереться в лимит
        for attempt in range(4):
            r = await http.post(url, json=body, headers={"x-goog-api-key": GEMINI_KEY})
            if r.status_code == 429:
                await asyncio.sleep(20 * (attempt + 1))
                continue
            r.raise_for_status()
            break
        else:
            raise RuntimeError("Gemini: слишком много запросов (429)")
        await asyncio.sleep(AI_INTERVAL)
    raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(raw[raw.index("{"): raw.rindex("}") + 1])


def next_lesson_date(subject, after):
    for add in range(15):
        day = (after + dt.timedelta(days=add)).date()
        for l in SCHEDULE.get(DAYS[day.weekday()], []):
            start = dt.datetime.combine(day, dt.time.fromisoformat(l["start"]), TZ)
            if l["subject"] == subject and start > after:
                return day.isoformat()
    return None


async def handle(m):
    text = (m.message or "").strip()
    if not text:
        return
    try:
        d = await classify(text, m.date)
    except Exception as e:
        print("AI error:", e)
        return
    db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (m.id,))
    if not d.get("relevant"):
        db.execute("DELETE FROM items WHERE msg_id=?", (m.id,))
    else:
        kind, subject, on_date = d.get("kind", "info"), d.get("subject"), d.get("on_date")
        created = m.date.astimezone(TZ)
        if kind == "homework" and not on_date and subject:
            on_date = next_lesson_date(subject, created)
        db.execute("INSERT OR REPLACE INTO items VALUES(?,?,?,?,?,?)",
                   (m.id, kind, subject, on_date, d.get("text") or text, created.isoformat()))
    db.commit()


def state():
    now = dt.datetime.now(TZ)
    today = now.date()
    cancelled = set(db.execute("SELECT subject,on_date FROM items WHERE kind='cancel'").fetchall())

    def hw_for(subject, day):
        return [r[0] for r in db.execute(
            "SELECT text FROM items WHERE kind='homework' AND subject=? AND on_date=? ORDER BY created",
            (subject, day.isoformat()))]

    nxt, today_list = None, []
    for add in range(8):
        day = today + dt.timedelta(days=add)
        for l in SCHEDULE.get(DAYS[day.weekday()], []):
            start = dt.datetime.combine(day, dt.time.fromisoformat(l["start"]), TZ)
            end = dt.datetime.combine(day, dt.time.fromisoformat(l["end"]), TZ)
            canc = (l["subject"], day.isoformat()) in cancelled
            if add == 0:
                today_list.append({"subject": l["subject"], "start": l["start"], "end": l["end"],
                                   "cancelled": canc, "done": end <= now})
            if nxt is None and end > now and not canc:
                label = "Сегодня" if add == 0 else "Завтра" if add == 1 else f"{DAY_RU[day.weekday()]} {day:%d.%m}"
                nxt = {"subject": l["subject"], "start": l["start"], "end": l["end"], "date_label": label,
                       "ongoing": start <= now, "homework": hw_for(l["subject"], day)}

    recent = (today - dt.timedelta(days=14)).isoformat()
    homework = [{"subject": s, "text": t, "on_date": d} for s, t, d in db.execute(
        "SELECT subject,text,on_date FROM items WHERE kind='homework' AND (on_date>=? OR (on_date IS NULL AND substr(created,1,10)>=?)) ORDER BY on_date",
        (today.isoformat(), recent))]
    news = [dict(zip(("kind", "subject", "on_date", "text", "created"), r)) for r in db.execute(
        "SELECT kind,subject,on_date,text,created FROM items WHERE kind!='homework' AND (on_date>=? OR (on_date IS NULL AND substr(created,1,10)>=?)) ORDER BY created DESC LIMIT 15",
        (today.isoformat(), (today - dt.timedelta(days=7)).isoformat()))]

    if nxt:
        widget = f'{nxt["subject"]} {nxt["start"]}–{nxt["end"]} ({nxt["date_label"]})'
        if nxt["homework"]:
            widget += " | ДЗ: " + "; ".join(nxt["homework"])
    else:
        widget = "Уроков не найдено"
    return {"now": now.isoformat(), "next": nxt, "today": today_list,
            "homework": homework, "news": news, "widget": widget}


def auth(key):
    if ACCESS_KEY and key != ACCESS_KEY:
        raise HTTPException(403)


@app.get("/api/state")
async def api_state(key: str = ""):
    auth(key)
    return state()


@app.get("/", response_class=HTMLResponse)
async def index():
    return PAGE


PAGE = r"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes"><title>Уроки</title>
<style>
:root{--bg:#eef1f7;--tx:#16203d;--mu:#5d6a8c;--line:#cfd6e6;--mark:#ffd23f;--bad:#c62f2f}
@media(prefers-color-scheme:dark){:root{--bg:#0e1426;--tx:#eaeefb;--mu:#8e9bc0;--line:#27304d;--bad:#ff7a70}}
body{margin:0;background:var(--bg);color:var(--tx);font:17px/1.45 system-ui,sans-serif}
main{max-width:520px;margin:0 auto;padding:28px 20px 60px}
h2{font-size:15px;font-weight:600;color:var(--mu);margin:36px 0 10px}
.now{font-size:15px;color:var(--mu);margin:0}
.big{font-size:42px;line-height:1.1;font-weight:800;margin:4px 0 6px;letter-spacing:-.02em}
.time{font-size:20px;font-variant-numeric:tabular-nums;margin:0 0 18px}
.hw{border-left:6px solid var(--mark);padding:2px 0 2px 12px;margin:8px 0}
.row{display:grid;grid-template-columns:96px 1fr;padding:9px 0;border-top:1px solid var(--line)}
.row .t{color:var(--mu);font-variant-numeric:tabular-nums}
.x{text-decoration:line-through;color:var(--mu)}.bad{color:var(--bad);font-weight:600}
.done{opacity:.5}.mu{color:var(--mu)}
.news{padding:9px 0;border-top:1px solid var(--line)}
</style>
<main id="app"></main>
<script>
const K=new URLSearchParams(location.search).get('key')||'';
const A=document.getElementById('app');
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e};
const KIND={homework:'ДЗ',cancel:'Отмена',change:'Замена',test:'Контрольная',info:'Важно'};
const fmt=d=>d?d.slice(8,10)+'.'+d.slice(5,7):'';
async function load(){
 let r;try{r=await fetch('/api/state?key='+encodeURIComponent(K))}catch(e){return}
 if(!r.ok){A.textContent='Нет доступа. Откройте ссылку с ?key=...';return}
 const s=await r.json();A.replaceChildren();const n=s.next;
 if(n){
  A.append(el('p','now',n.ongoing?'Идёт сейчас':'Следующий урок, '+n.date_label.toLowerCase()));
  A.append(el('h1','big',n.subject));
  A.append(el('p','time',n.start+'–'+n.end));
  if(n.homework.length)n.homework.forEach(h=>A.append(el('div','hw',h)));
  else A.append(el('p','mu','Домашнего задания нет'));
 }else A.append(el('h1','big','Уроков не найдено'));
 if(s.today.length){
  A.append(el('h2',0,'Сегодня'));
  s.today.forEach(l=>{const r=el('div','row'+(l.done?' done':''));
   r.append(el('span','t',l.start+'–'+l.end));
   const b=el('span');b.append(el('span',l.cancelled?'x':'',l.subject));
   if(l.cancelled)b.append(el('span','bad','  отменён'));
   r.append(b);A.append(r)});
 }
 if(s.homework.length){
  A.append(el('h2',0,'Всё домашнее задание'));
  s.homework.forEach(h=>{const d=el('div','news');
   d.append(el('b',0,(h.subject||'Без предмета')+(h.on_date?', к '+fmt(h.on_date):'')));
   d.append(el('div',0,h.text));A.append(d)});
 }
 if(s.news.length){
  A.append(el('h2',0,'Замены и объявления'));
  s.news.forEach(i=>{const d=el('div','news');
   d.append(el('b',i.kind=='cancel'?'bad':'',KIND[i.kind]+(i.subject?': '+i.subject:'')+(i.on_date?', '+fmt(i.on_date):'')));
   d.append(el('div',0,i.text));A.append(d)});
 }
}
load();setInterval(load,60000);
</script></html>"""


async def main():
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("TG_SESSION недействителен. Создайте новый через gen_session.py")
    chat = None
    async for d in client.iter_dialogs():
        if CHAT == str(d.id) or CHAT == d.name:
            chat = d.entity
            break
    if chat is None:
        raise SystemExit(f"Чат '{CHAT}' не найден среди ваших диалогов")
    peer = utils.get_peer_id(chat)

    async def on_msg(e):
        await handle(e.message)

    async def on_del(e):
        if e.chat_id not in (None, peer):
            return
        db.executemany("DELETE FROM items WHERE msg_id=?", [(i,) for i in e.deleted_ids])
        db.commit()

    client.add_event_handler(on_msg, events.NewMessage(chats=chat))
    client.add_event_handler(on_msg, events.MessageEdited(chats=chat))
    client.add_event_handler(on_del, events.MessageDeleted())

    async def backfill():
        async for m in client.iter_messages(chat, limit=BACKFILL):
            if not db.execute("SELECT 1 FROM seen WHERE msg_id=?", (m.id,)).fetchone():
                await handle(m)

    asyncio.create_task(backfill())  # в фоне, чтобы страница открывалась сразу

    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), log_level="warning"))
    await asyncio.gather(server.serve(), client.run_until_disconnected())


if __name__ == "__main__":
    asyncio.run(main())
