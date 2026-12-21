import os, re, time, secrets, logging
from pathlib import Path
from typing import Optional
import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, Response, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("neuroengineer")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BASE_URL = os.getenv("BASE_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
MAX_REQUESTS_PER_MINUTE = int(os.getenv("MAX_REQUESTS_PER_MINUTE", "20"))

app = FastAPI(title="NeuroEngineer AI", version="0.1.0")
APP_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")

# Simple in-memory throttle for the starter version. It resets on restart.
_hits = {}

class BoxRequest(BaseModel):
    length: float = Field(120, gt=0, le=1000)
    width: float = Field(80, gt=0, le=1000)
    height: float = Field(35, gt=0, le=1000)
    wall: float = Field(3, gt=0, le=30)
    hole_diameter: float = Field(4, ge=0, le=30)
    language: str = "ru"

def rate_limit(key: str):
    now = time.time()
    bucket = _hits.setdefault(key, [])
    bucket[:] = [t for t in bucket if now - t < 60]
    if len(bucket) >= MAX_REQUESTS_PER_MINUTE:
        raise HTTPException(429, "Rate limit exceeded. Try again in a minute.")
    bucket.append(now)

def make_scad(p: BoxRequest) -> str:
    # Starter geometry: open-top rectangular enclosure with four mounting holes.
    # This is a concept model, not a production-ready engineering design.
    L, W, H, T, D = p.length, p.width, p.height, p.wall, p.hole_diameter
    inner_l, inner_w = L - 2*T, W - 2*T
    if inner_l <= 0 or inner_w <= 0 or H <= T:
        raise HTTPException(400, "Wall thickness is too large for these dimensions.")
    holes = ""
    if D > 0:
        holes = f"""
        for (x=[T+8, L-T-8], y=[T+8, W-T-8])
            translate([x,y,-0.5]) cylinder(h=T+1, d={D}, $fn=48);
        """
    return f"""// NeuroEngineer AI - parametric enclosure concept
// Units: millimeters. Review dimensions and tolerances before manufacturing.
$fn = 64;
L = {L};
W = {W};
H = {H};
wall = {T};
hole_diameter = {D};

difference() {{
    cube([L, W, H]);
    translate([wall, wall, wall])
        cube([L-2*wall, W-2*wall, H]);
    {holes}
}}
"""

def engineering_summary(p: BoxRequest) -> str:
    inner_l = p.length - 2*p.wall
    inner_w = p.width - 2*p.wall
    inner_h = p.height - p.wall
    if min(inner_l, inner_w, inner_h) <= 0:
        raise HTTPException(400, "Invalid wall thickness for selected dimensions.")
    volume_outer = p.length * p.width * p.height
    volume_cavity = inner_l * inner_w * inner_h
    approx_material = volume_outer - volume_cavity
    if p.language == "en":
        return (f"Concept enclosure: {p.length:g} × {p.width:g} × {p.height:g} mm. "
                f"Wall/base thickness: {p.wall:g} mm. Internal space approx.: "
                f"{inner_l:g} × {inner_w:g} × {inner_h:g} mm. "
                f"Approx. solid volume: {approx_material:,.0f} mm³. "
                "This is a geometric estimate, not a strength or safety certification.")
    return (f"Концептуальный корпус: {p.length:g} × {p.width:g} × {p.height:g} мм. "
            f"Толщина стенок/дна: {p.wall:g} мм. Внутреннее пространство примерно: "
            f"{inner_l:g} × {inner_w:g} × {inner_h:g} мм. "
            f"Приблизительный объём материала: {approx_material:,.0f} мм³. "
            "Это геометрическая оценка, а не расчёт прочности или сертификат безопасности.")

@app.get("/", response_class=HTMLResponse)
async def home():
    return (APP_DIR / "static" / "index.html").read_text(encoding="utf-8")

@app.get("/health")
async def health():
    return {"ok": True, "service": "NeuroEngineer AI", "version": "0.1.0"}

@app.post("/api/design")
async def design(data: BoxRequest, request: Request):
    client = request.client.host if request.client else "unknown"
    rate_limit(client)
    scad = make_scad(data)
    return {
        "summary": engineering_summary(data),
        "filename": "neuroengineer_enclosure.scad",
        "scad": scad,
        "notice": ("Concept only. Validate dimensions, materials, tolerances, loads and applicable standards "
                   "with a qualified engineer before manufacturing.")
    }

async def telegram_call(method: str, payload: dict):
    if not BOT_TOKEN:
        return None
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload)
        r.raise_for_status()
        result = r.json()
        if not result.get("ok"):
            raise RuntimeError(result.get("description", "Telegram API error"))
        return result.get("result")

async def send_text(chat_id: int, text: str):
    await telegram_call("sendMessage", {"chat_id": chat_id, "text": text})

async def send_scad(chat_id: int, scad: str, caption: str):
    # Telegram sendDocument accepts multipart/form-data.
    if not BOT_TOKEN:
        return
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
            data={"chat_id": str(chat_id), "caption": caption[:900]},
            files={"document": ("neuroengineer_enclosure.scad", scad.encode("utf-8"), "text/plain")}
        )
        r.raise_for_status()
        if not r.json().get("ok"):
            raise RuntimeError(r.json().get("description", "Telegram document error"))

def parse_box_command(text: str) -> Optional[BoxRequest]:
    # /box 120 80 35 [wall=3] [hole=4] [en]
    parts = text.strip().split()
    if len(parts) < 4:
        return None
    try:
        vals = [float(x.replace(",", ".")) for x in parts[1:4]]
        wall, hole, lang = 3.0, 4.0, "ru"
        for item in parts[4:]:
            if item.startswith("wall="): wall = float(item.split("=",1)[1])
            elif item.startswith("hole="): hole = float(item.split("=",1)[1])
            elif item.lower() in ("en", "ru"): lang = item.lower()
        return BoxRequest(length=vals[0], width=vals[1], height=vals[2],
                          wall=wall, hole_diameter=hole, language=lang)
    except (ValueError, ValidationError):
        return None

@app.post("/telegram/{path_secret}")
async def telegram_webhook(path_secret: str, request: Request):
    if not WEBHOOK_SECRET or not secrets.compare_digest(path_secret, WEBHOOK_SECRET):
        raise HTTPException(404, "Not found")
    # Also validate Telegram's optional secret-token header.
    header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secrets.compare_digest(header_secret, WEBHOOK_SECRET):
        raise HTTPException(403, "Invalid webhook header")
    update = await request.json()
    message = update.get("message") or update.get("edited_message")
    if not message or not message.get("text"):
        return {"ok": True}
    chat_id = message["chat"]["id"]
    text = message["text"].strip()
    if text.startswith("/start"):
        await send_text(chat_id,
            "Привет! Я NeuroEngineer AI.\n"
            "Hi! I am NeuroEngineer AI.\n\n"
            "Создать концептуальный корпус:\n"
            "/box 120 80 35 wall=3 hole=4\n\n"
            "Create a concept enclosure:\n"
            "/box 120 80 35 wall=3 hole=4 en\n\n"
            "Я создам файл OpenSCAD (.scad). Для открытия используйте OpenSCAD.")
    elif text.startswith("/help"):
        await send_text(chat_id,
            "Команда: /box ДЛИНА ШИРИНА ВЫСОТА wall=ТОЛЩИНА hole=ДИАМЕТР [ru|en]\n"
            "Пример: /box 120 80 35 wall=3 hole=4\n\n"
            "Command: /box LENGTH WIDTH HEIGHT wall=THICKNESS hole=DIAMETER [ru|en]\n"
            "Example: /box 120 80 35 wall=3 hole=4 en")
    elif text.startswith("/box"):
        p = parse_box_command(text)
        if not p:
            await send_text(chat_id, "Формат: /box 120 80 35 wall=3 hole=4\nFormat: /box 120 80 35 wall=3 hole=4 en")
        else:
            try:
                scad = make_scad(p)
                await send_text(chat_id, engineering_summary(p))
                await send_scad(chat_id, scad, "Концептуальная модель / Concept model (.scad)")
            except HTTPException as e:
                await send_text(chat_id, str(e.detail))
    else:
        await send_text(chat_id,
            "Пока я умею создавать параметрический корпус. Напишите /help.\n"
            "I currently generate a parametric enclosure. Type /help.")
    return {"ok": True}

@app.on_event("startup")
async def configure_webhook():
    if BOT_TOKEN and BASE_URL and WEBHOOK_SECRET:
        try:
            url = f"{BASE_URL}/telegram/{WEBHOOK_SECRET}"
            await telegram_call("setWebhook", {
                "url": url,
                "secret_token": WEBHOOK_SECRET,
                "allowed_updates": ["message"]
            })
            log.info("Telegram webhook configured")
        except Exception:
            log.exception("Could not configure Telegram webhook")
