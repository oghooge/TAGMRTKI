import os, time, json, hmac, hashlib, sqlite3, asyncio
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl
from dotenv import load_dotenv
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import Message, KeyboardButton, ReplyKeyboardMarkup, WebAppInfo

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "1380367198,7176985582").split(",") if x.strip().isdigit()}
DB_PATH = os.getenv("DATABASE_PATH", "/data/tagmrkt.db")
DEV_AUTH = os.getenv("DEV_AUTH", "false").lower() == "true"
bot = Bot(TOKEN) if TOKEN else None
dp = Dispatcher()

def database():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with database() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS listings(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL, kind TEXT NOT NULL,
            price REAL NOT NULL, currency TEXT NOT NULL,
            description TEXT DEFAULT '', seller_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL
        )""")
init_db()

def public_url(request: Request):
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
    return "https://" + domain if domain else str(request.base_url).rstrip("/")

def verify_telegram(init_data: str):
    if not TOKEN:
        raise HTTPException(503, "Bot token is not configured")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received = pairs.pop("hash", None)
    if not received:
        raise HTTPException(401, "Telegram signature missing")
    check = "\n".join(f"{k}={v}" for k,v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        raise HTTPException(401, "Invalid Telegram signature")
    try:
        if abs(int(time.time()) - int(pairs.get("auth_date", "0"))) > 86400:
            raise HTTPException(401, "Telegram session expired")
        user = json.loads(pairs.get("user", "{}"))
        return int(user["id"]), user
    except (ValueError, KeyError, TypeError):
        raise HTTPException(401, "Invalid Telegram user data")

async def auth(request: Request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if init_data:
        return verify_telegram(init_data)
    if DEV_AUTH:
        return int(request.headers.get("X-Demo-User-ID", "100001")), {"first_name":"Demo"}
    raise HTTPException(401, "Открой TAGMRKT через Telegram")

@dp.message(CommandStart())
async def start(message: Message):
    if not bot:
        await message.answer("TAGMRKT временно настраивается. Попробуй позже.")
        return
    url = os.getenv("APP_URL", "").strip()
    if not url and os.getenv("RAILWAY_PUBLIC_DOMAIN"):
        url = "https://" + os.getenv("RAILWAY_PUBLIC_DOMAIN")
    if url.startswith("https://"):
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="💜 Открыть TAGMRKT", web_app=WebAppInfo(url=url))]],
            resize_keyboard=True
        )
        await message.answer(
            "💜 Добро пожаловать в TAGMRKT!\nМаркетплейс обычных и коллекционных Telegram-юзернеймов.",
            reply_markup=kb
        )
    else:
        await message.answer("💜 TAGMRKT запущен. Mini App подключится после настройки публичного HTTPS-адреса.")

@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(dp.start_polling(bot)) if bot else None
    yield
    if task:
        await dp.stop_polling()
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
    if bot: await bot.session.close()

app = FastAPI(title="TAGMRKT", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")

class ListingIn(BaseModel):
    username: str = Field(min_length=5, max_length=32, pattern=r"^@?[A-Za-z0-9_]+$")
    kind: str
    price: float = Field(gt=0, le=100000000)
    currency: str = Field(pattern=r"^(TON|USD)$")
    description: str = Field(default="", max_length=500)

@app.get("/health")
def health(): return {"ok": True, "service": "TAGMRKT"}

@app.get("/")
def index(): return FileResponse("static/index.html")

@app.get("/api/listings")
async def get_listings(request: Request):
    await auth(request)
    with database() as con:
        rows=con.execute("SELECT id,username,kind,price,currency,description FROM listings WHERE status='approved' ORDER BY id DESC").fetchall()
    return [dict(x) for x in rows]

@app.post("/api/listings")
async def add_listing(data: ListingIn, request: Request):
    uid,_=await auth(request)
    if data.kind not in ("regular","collectible"): raise HTTPException(400,"Неверный тип ника")
    with database() as con:
        cur=con.execute("INSERT INTO listings(username,kind,price,currency,description,seller_id,status,created_at) VALUES(?,?,?,?,?,?,'pending',?)",
            (data.username.lstrip("@"),data.kind,data.price,data.currency,data.description,uid,int(time.time())))
        lid=cur.lastrowid
    return {"ok":True,"id":lid,"message":"Объявление отправлено на модерацию"}

@app.get("/api/mine")
async def mine(request: Request):
    uid,_=await auth(request)
    with database() as con:
        rows=con.execute("SELECT id,username,kind,price,currency,description,status FROM listings WHERE seller_id=? ORDER BY id DESC",(uid,)).fetchall()
    return [dict(x) for x in rows]

@app.get("/api/admin/pending")
async def pending(request: Request):
    uid,_=await auth(request)
    if uid not in ADMIN_IDS: raise HTTPException(403,"Только для администраторов")
    with database() as con:
        return [dict(x) for x in con.execute("SELECT * FROM listings WHERE status='pending' ORDER BY id").fetchall()]

@app.post("/api/admin/{listing_id}/{action}")
async def moderate(listing_id:int, action:str, request:Request):
    uid,_=await auth(request)
    if uid not in ADMIN_IDS: raise HTTPException(403,"Только для администраторов")
    if action not in ("approve","reject"): raise HTTPException(400,"Неверное действие")
    status="approved" if action=="approve" else "rejected"
    with database() as con:
        cur=con.execute("UPDATE listings SET status=? WHERE id=? AND status='pending'",(status,listing_id))
    if not cur.rowcount: raise HTTPException(404,"Объявление не найдено")
    return {"ok":True,"status":status}
