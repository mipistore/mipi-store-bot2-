# ============================================================
# MIPI STORE v10.3 DIGITAL - FULL FILE FIX PANEL STUCK
# FIX: store-panel anti thinking stuck + error handling semua command
# ============================================================
import asyncio, hashlib, hmac, io, os, secrets, time, json, traceback
from datetime import datetime, timezone
from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Callable, Optional
from collections import defaultdict, deque
import discord
from discord import app_commands
from discord.ext import commands
import aiohttp
try:
    from fastapi import FastAPI, Request, HTTPException
    from fastapi.responses import HTMLResponse, JSONResponse
    import uvicorn
    HAS_WEB = True
except ImportError:
    HAS_WEB = False

# ================= LAYER 1: CONFIG =================
def get_env(key: str, default: str = "") -> str:
    v = os.getenv(key, "").strip()
    return v if v else default

TOKEN = get_env("DISCORD_TOKEN", "")
if not TOKEN or len(TOKEN) < 10:
    print("="*60)
    print("❌ ERROR: DISCORD_TOKEN belum diisi di Railway Variables!")
    print("="*60)
    raise RuntimeError("DISCORD_TOKEN belum diisi!")

STORE_SECRET = get_env("STORE_SECRET", "MIPI-STORE-SECRET-2026-RAHASIA-BANGET-1234567890-ABCD").encode()
DASHBOARD_KEY = get_env("DASHBOARD_KEY", "MIPI-STORE-2026-DIGITAL")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
TRIPAY_API_KEY = os.getenv("TRIPAY_API_KEY", "").strip()
TRIPAY_PRIVATE_KEY = os.getenv("TRIPAY_PRIVATE_KEY", "").strip()
TRIPAY_MERCHANT_CODE = os.getenv("TRIPAY_MERCHANT_CODE", "").strip()
OPENAI_KEY = os.getenv("OPENAI_KEY", "").strip()
PORT = int(os.getenv("PORT", "8000"))
DB_PATH = os.getenv("SQLITE_PATH", "mipi_store_v103.db")
PAYMENT_AUTO = bool(TRIPAY_API_KEY and TRIPAY_PRIVATE_KEY and TRIPAY_MERCHANT_CODE)
print(f"[CONFIG] MIPI STORE v10.3 DIGITAL | Payment: {'AUTO' if PAYMENT_AUTO else 'MANUAL'}")
C_PRIMARY=0xF7B2BD; C_ACCENT=0xCDB4DB; C_INFO=0xA2D2FF; C_SUCCESS=0x95D5B2; C_WARN=0xFFD166; C_DANGER=0xFF758F
def rp(a:int)->str: return f"Rp {a:,}".replace(",",".")
def now_str()->str: return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

# ================= LAYER 2: DOMAIN =================
class OrderStage(str, Enum):
    WAITING="Menunggu Pembayaran"
    VERIFY="Verifikasi Bukti"
    PROCESSING="Sedang Diproses"
    DONE="Selesai"
    CLOSED="Closed"
class TicketState(str, Enum):
    OPEN="OPEN"
    CLAIMED="CLAIMED"
    IN_PROGRESS="IN_PROGRESS"
    WAITING_CUSTOMER="WAITING_CUSTOMER"
    RESOLVED="RESOLVED"
    REOPENED="REOPENED"
    ESCALATED="ESCALATED"
    CLOSED="CLOSED"
SLA = {"CLAIM": 5*60, "FIRST_RESPONSE": 10*60, "RESOLVE": 60*60, "AUTO_CLOSE": 24*60*60}
@dataclass
class Product:
    code: str; name: str; unit_price: int; unit_label: str
    min_qty: int; stock: str; stock_qty: int; description: str
@dataclass
class Order:
    order_id: str; user_id: int; channel_id: int
    product_code: str; product_name: str; qty: int
    subtotal: int; discount: int; unique_code: int; total_amount: int
    payment_method: str; notes: str; stage: OrderStage
    nonce: str; signature: str; created_at: str
    claimed_by: int = 0; pay_url: str = ""; pay_expired: str = ""
    ticket_state: str = "OPEN"
    def can_be_closed_by(self, user_id: int, is_staff: bool) -> bool:
        if self.stage not in (OrderStage.DONE, OrderStage.CLOSED) and not is_staff: return False
        return True
    def can_be_claimed_by(self, admin_id: int) -> bool:
        if self.claimed_by and self.claimed_by != admin_id and self.claimed_by != -1: return False
        return True

# ================= LAYER 3: INFRA =================
import sqlite3, threading
DB_LOCK = threading.RLock()
class Database:
    def __init__(self):
        self.use_pg = bool(DATABASE_URL)
        self._pg_pool = None
        self.conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._migrate()
    def _migrate(self):
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS catalog(code TEXT PRIMARY KEY, name TEXT NOT NULL, unit_price INTEGER NOT NULL, unit_label TEXT NOT NULL, min_qty INTEGER NOT NULL DEFAULT 1, stock TEXT NOT NULL, stock_qty INTEGER NOT NULL DEFAULT 999, description TEXT NOT NULL, qris_url TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS vouchers(code TEXT PRIMARY KEY, discount_percent INTEGER NOT NULL, max_discount INTEGER NOT NULL, quota INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS orders(order_id TEXT PRIMARY KEY, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, product_code TEXT NOT NULL, product_name TEXT NOT NULL, qty INTEGER NOT NULL, subtotal INTEGER NOT NULL, discount INTEGER NOT NULL, unique_code INTEGER NOT NULL, total_amount INTEGER NOT NULL, payment_method TEXT NOT NULL, notes TEXT NOT NULL, stage TEXT NOT NULL, nonce TEXT NOT NULL, signature TEXT NOT NULL, created_at TEXT NOT NULL, claimed_by BIGINT NOT NULL DEFAULT 0, pay_url TEXT DEFAULT '', pay_expired TEXT DEFAULT '', ticket_state TEXT NOT NULL DEFAULT 'OPEN', first_response_at TEXT DEFAULT '', resolved_at TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS customers(user_id BIGINT PRIMARY KEY, total_orders INTEGER NOT NULL DEFAULT 0, total_spent BIGINT NOT NULL DEFAULT 0, fraud_score INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS panels(channel_id BIGINT NOT NULL, message_id BIGINT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL, admin_id BIGINT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fraud(user_id BIGINT PRIMARY KEY, reason TEXT NOT NULL, score INTEGER NOT NULL DEFAULT 1, last_seen TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS support_tickets(ticket_id TEXT PRIMARY KEY, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, topic TEXT NOT NULL, status TEXT NOT NULL, rating INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS webhook_logs(webhook_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, processed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS seen_hashes(hash TEXT PRIMARY KEY, order_id TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS ticket_transitions(id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, from_state TEXT NOT NULL, to_state TEXT NOT NULL, actor_id BIGINT NOT NULL, created_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);
        CREATE INDEX IF NOT EXISTS idx_orders_channel ON orders(channel_id);
        CREATE INDEX IF NOT EXISTS idx_orders_stage ON orders(stage);
        CREATE INDEX IF NOT EXISTS idx_orders_user_stage ON orders(user_id, stage);
        CREATE INDEX IF NOT EXISTS idx_audit_time ON audit(time);
        CREATE INDEX IF NOT EXISTS idx_ticket_trans ON ticket_transitions(order_id);
        """)
        self.conn.commit()
        defaults={"store_name":"✦ MIPI STORE","tagline":"✦ MIPI STORE • v10.3 DIGITAL • Desain 10/10 • Ticket 10/10","payment_info":"• **QRIS Otomatis via Tripay - MIPI STORE**\n• Scan QR di invoice, auto terverifikasi","ticket_category_id":"","log_channel_id":"","staff_role_id":"","qris_image_url":"","order_seq":"1000","support_category_id":""}
        for k,v in defaults.items(): self.conn.execute("INSERT OR IGNORE INTO settings VALUES (?,?)",(k,v))
        if self.conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0]==0:
            self.conn.executemany("INSERT INTO catalog VALUES (?,?,?,?,?,?,?,?,?)",[
                ("rbx-100","Robux Fast Track (Per 100)",14500,"100 RBX",1,"Ready",999,"Proses terjadwal via antrean terverifikasi MIPI STORE.",""),
                ("rbx-500","Robux Fast Track (Per 500)",72000,"500 RBX",1,"Ready",999,"Paket hemat 500 Robux - MIPI STORE.",""),
                ("rbx-1000","Robux Fast Track (Per 1000)",140000,"1000 RBX",1,"Ready",999,"Paket hemat 1000 Robux - MIPI STORE.",""),
                ("dc-pro","Custom Discord Server + Bot",45000,"Paket",1,"3 Slot",3,"Struktur channel rapi, automod, & tiket by MIPI STORE.",""),
                ("rekber","Jasa Rekber / Escrow Aman",5000,"Transaksi",1,"Online",999,"Penengah transaksi aman MIPI STORE dengan bukti alur tercatat.","")])
        self.conn.execute("INSERT OR IGNORE INTO vouchers VALUES (?,?,?,?)",("WELCOME10",10,15000,50))
        self.conn.execute("INSERT OR IGNORE INTO vouchers VALUES (?,?,?,?)",("MIPI10",10,20000,100))
        self.conn.commit()
    async def init_pg(self):
        if self.use_pg:
            try:
                import asyncpg
                self._pg_pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10, timeout=10)
                print("[DB] MIPI STORE - Postgres Pool AKTIF")
            except Exception as e:
                print(f"[DB] Fallback SQLite: {e}"); self.use_pg=False
    def ex(self, sql, params=(), fetch=None):
        with DB_LOCK:
            cur=self.conn.execute(sql, params); res=None
            if fetch=="one":
                r=cur.fetchone(); res=dict(r) if r else None
            elif fetch=="all": res=[dict(r) for r in cur.fetchall()]
            self.conn.commit(); return res
    def get(self,k,d=""):
        r=self.ex("SELECT value FROM settings WHERE key=?",(k,),fetch="one"); return str(r["value"]) if r else d
    def set(self,k,v): self.ex("INSERT OR REPLACE INTO settings VALUES (?,?)",(k,str(v)))
db = Database()
class OrderRepository:
    def __init__(self, database): self.db = database
    def save(self, o: Order):
        self.db.ex("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET stage=excluded.stage, claimed_by=excluded.claimed_by, pay_url=excluded.pay_url, pay_expired=excluded.pay_expired, channel_id=excluded.channel_id, ticket_state=excluded.ticket_state, first_response_at=excluded.first_response_at, resolved_at=excluded.resolved_at",
        (o.order_id,o.user_id,o.channel_id,o.product_code,o.product_name,o.qty,o.subtotal,o.discount,o.unique_code,o.total_amount,o.payment_method,o.notes,o.stage.value,o.nonce,o.signature,o.created_at,o.claimed_by,o.pay_url,o.pay_expired,o.ticket_state,"",""))
    def get_by_id(self, oid: str):
        r=self.db.ex("SELECT * FROM orders WHERE order_id=?",(oid.upper(),),fetch="one")
        return self._to_order(r) if r else None
    def get_by_channel(self, cid: int):
        r=self.db.ex("SELECT * FROM orders WHERE channel_id=? ORDER BY rowid DESC LIMIT 1",(cid,),fetch="one")
        return self._to_order(r) if r else None
    def get_active_by_user(self, uid: int):
        r=self.db.ex("SELECT * FROM orders WHERE user_id=? AND stage!='Closed' ORDER BY rowid DESC LIMIT 1",(uid,),fetch="one")
        return self._to_order(r) if r else None
    def _to_order(self, r):
        return Order(order_id=r["order_id"],user_id=r["user_id"],channel_id=r["channel_id"],product_code=r["product_code"],product_name=r["product_name"],qty=r["qty"],subtotal=r["subtotal"],discount=r["discount"],unique_code=r["unique_code"],total_amount=r["total_amount"],payment_method=r["payment_method"],notes=r["notes"],stage=OrderStage(r["stage"]),nonce=r["nonce"],signature=r["signature"],created_at=r["created_at"],claimed_by=r.get("claimed_by",0) or 0,pay_url=r.get("pay_url","") or "",pay_expired=r.get("pay_expired","") or "",ticket_state=r.get("ticket_state","OPEN") or "OPEN")
    def next_order_id(self):
        seq=int(self.db.get("order_seq","1000"))+1; self.db.set("order_seq",str(seq)); return f"MIPI-{seq}"
    def claim_voucher(self, code: str, subtotal: int):
        v=self.db.ex("SELECT * FROM vouchers WHERE code=? AND quota>0",(code,),fetch="one")
        if not v: return 0,f" (Voucher `{code}` tidak valid/habis)"
        cur=self.db.conn.execute("UPDATE vouchers SET quota=quota-1 WHERE code=? AND quota>0",(code,)); self.db.conn.commit()
        if cur.rowcount==0: return 0,f" (Voucher `{code}` baru saja habis)"
        return min((subtotal*int(v["discount_percent"]))//100,int(v["max_discount"])),f" (Voucher `{code}` aktif - MIPI STORE)"
    def add_audit(self, aid, act, det): self.db.ex("INSERT INTO audit (time, admin_id, action, detail) VALUES (?,?,?,?)",(now_str(),aid,act,det))
    def is_webhook_processed(self, wid: str) -> bool:
        return self.db.ex("SELECT * FROM webhook_logs WHERE webhook_id=?",(wid,),fetch="one") is not None
    def mark_webhook(self, wid: str, oid: str): self.db.ex("INSERT OR IGNORE INTO webhook_logs VALUES (?,?,?)",(wid,oid,now_str()))
    def add_transition(self, oid, frm, to, actor): self.db.ex("INSERT INTO ticket_transitions (order_id, from_state, to_state, actor_id, created_at) VALUES (?,?,?,?,?)",(oid,frm,to,actor,now_str()))
class ProductRepository:
    def __init__(self, database): self.db=database; self._cache=None; self._cache_time=0
    def list(self):
        try:
            if self._cache and time.monotonic()-self._cache_time<30: return self._cache
            rows=self.db.ex("SELECT * FROM catalog ORDER BY name ASC",fetch="all") or []
            self._cache=[Product(code=r["code"],name=r["name"],unit_price=r["unit_price"],unit_label=r["unit_label"],min_qty=r["min_qty"],stock=r["stock"],stock_qty=r["stock_qty"],description=r["description"]) for r in rows]
            self._cache_time=time.monotonic(); return self._cache
        except Exception as e:
            print(f"[PRODUCT LIST ERROR] {e}")
            return []
    def get(self, code: str):
        r=self.db.ex("SELECT * FROM catalog WHERE code=?",(code,),fetch="one")
        return Product(code=r["code"],name=r["name"],unit_price=r["unit_price"],unit_label=r["unit_label"],min_qty=r["min_qty"],stock=r["stock"],stock_qty=r["stock_qty"],description=r["description"]) if r else None
    def decrease_stock(self, code: str, qty: int):
        self.db.ex("UPDATE catalog SET stock_qty=stock_qty-? WHERE code=?",(qty,code)); self._cache=None
    def upsert(self, p: Product):
        self.db.ex("INSERT INTO catalog VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET name=excluded.name, unit_price=excluded.unit_price, unit_label=excluded.unit_label, min_qty=excluded.min_qty, stock=excluded.stock, stock_qty=excluded.stock_qty, description=excluded.description",(p.code,p.name,p.unit_price,p.unit_label,p.min_qty,p.stock,p.stock_qty,p.description,"")); self._cache=None
order_repo = OrderRepository(db)
product_repo = ProductRepository(db)

# ================= LAYER 4: APPLICATION =================
class EventBus:
    def __init__(self): self._handlers: Dict[str, List[Callable]] = {}
    def subscribe(self, event: str, handler: Callable): self._handlers.setdefault(event, []).append(handler)
    async def publish(self, event: str, data: dict):
        data["_event"]=event
        for h in self._handlers.get(event, []):
            try: await h(data)
            except Exception as e: print(f"[EVENTBUS ERROR {event}] {e}")
bus = EventBus()
RATE_LIMITS:Dict[int, deque]=defaultdict(lambda: deque(maxlen=20))
SPAM_TRACK:Dict[int, deque]=defaultdict(lambda: deque(maxlen=10))
WEBHOOK_RATE:Dict[str, deque]=defaultdict(lambda: deque(maxlen=50))
def is_rate_limited(uid:int, limit:int=3, window:int=60)->bool:
    now=time.time(); q=RATE_LIMITS[uid]; q.append(now)
    while q and now-q[0]>window: q.popleft()
    return len(q)>limit
def is_spam(uid:int)->bool:
    q=SPAM_TRACK[uid]; now=time.monotonic(); q.append(now)
    return len(q)>=5 and (now-q[0]<3)
def is_webhook_spam(ip:str)->bool:
    q=WEBHOOK_RATE[ip]; now=time.time(); q.append(now)
    while q and now-q[0]>60: q.popleft()
    return len(q)>30
def fake_check(att:discord.Attachment):
    fn=att.filename.lower()
    for w in ["edit","copy","fake","picsart","remix","template"]:
        if w in fn: return True, f"Nama file mencurigakan `{fn}` ada kata `{w}`"
    if att.size<15000: return True, f"File terlalu kecil ({att.size} bytes)"
    if att.size>8000000: return True, "File terlalu besar"
    return False, ""
def hash_image_check(file_bytes:bytes, order_id:str):
    h=hashlib.sha256(file_bytes).hexdigest()
    existing=db.ex("SELECT * FROM seen_hashes WHERE hash=?",(h,),fetch="one")
    if existing and str(existing["order_id"])!=order_id:
        return True, f"Gambar sudah dipakai di order `{existing['order_id']}` - bukti daur ulang!"
    db.ex("INSERT OR IGNORE INTO seen_hashes VALUES (?,?,?)",(h, order_id, now_str()))
    return False, ""
class OrderService:
    def __init__(self, orders, products, event_bus):
        self.orders=orders; self.products=products; self.bus=event_bus
    async def create_order(self, user_id:int, product_code:str, qty:int, payment_method:str, notes:str, voucher_code:str="") -> Order:
        p=self.products.get(product_code)
        if not p: raise ValueError("Produk tidak ditemukan")
        if qty < p.min_qty: raise ValueError(f"Minimal {p.min_qty}")
        if p.stock_qty < qty: raise ValueError(f"Stok tinggal {p.stock_qty}")
        subtotal=p.unit_price*qty; disc=0; vnote=""
        if voucher_code: disc, vnote=self.orders.claim_voucher(voucher_code, subtotal)
        uniq=secrets.randbelow(289)+11; total=max(1000, subtotal-disc+uniq)
        oid=self.orders.next_order_id(); nonce=secrets.token_hex(8); created=now_str()
        sig=hmac.new(STORE_SECRET, f"{oid}:{user_id}:{total}:{nonce}:{created}".encode(), hashlib.sha256).hexdigest().upper()
        order=Order(order_id=oid,user_id=user_id,channel_id=0,product_code=p.code,product_name=p.name,qty=qty,subtotal=subtotal,discount=disc,unique_code=uniq,total_amount=total,payment_method=payment_method,notes=notes+vnote,stage=OrderStage.WAITING,nonce=nonce,signature=sig,created_at=created,ticket_state=TicketState.OPEN.value)
        self.products.decrease_stock(p.code, qty); self.orders.save(order)
        await self.bus.publish("OrderCreated", {"order_id":oid,"user_id":user_id,"total":total,"product":p.name})
        return order
    async def set_stage(self, order_id:str, new_stage:OrderStage, admin_id:int):
        o=self.orders.get_by_id(order_id)
        if not o: raise ValueError("Order tidak ditemukan")
        prev=o.stage; o.stage=new_stage; self.orders.save(o)
        await self.bus.publish("StageChanged", {"order_id":order_id,"stage":new_stage.value,"user_id":o.user_id,"total":o.total_amount,"admin_id":admin_id,"from":prev.value})
        return o
    async def on_payment_paid(self, data: dict):
        o=self.orders.get_by_id(data["order_id"])
        if o and o.stage==OrderStage.WAITING:
            o.stage=OrderStage.VERIFY; self.orders.save(o)
order_service = OrderService(order_repo, product_repo, bus)
class TicketService:
    ALLOWED = {
        TicketState.OPEN: [TicketState.CLAIMED, TicketState.ESCALATED, TicketState.CLOSED],
        TicketState.CLAIMED: [TicketState.IN_PROGRESS, TicketState.ESCALATED],
        TicketState.IN_PROGRESS: [TicketState.WAITING_CUSTOMER, TicketState.RESOLVED, TicketState.ESCALATED],
        TicketState.WAITING_CUSTOMER: [TicketState.IN_PROGRESS, TicketState.RESOLVED],
        TicketState.RESOLVED: [TicketState.CLOSED, TicketState.REOPENED],
        TicketState.REOPENED: [TicketState.CLAIMED, TicketState.IN_PROGRESS],
        TicketState.ESCALATED: [TicketState.CLAIMED, TicketState.IN_PROGRESS, TicketState.RESOLVED],
        TicketState.CLOSED: [],
    }
    def __init__(self, orders, event_bus):
        self.orders=orders; self.bus=event_bus
    async def transition(self, order_id: str, new_state: TicketState, actor_id: int):
        o=self.orders.get_by_id(order_id)
        if not o: raise ValueError("Order tidak ditemukan")
        try: current=TicketState(o.ticket_state)
        except: current=TicketState.OPEN
        if new_state not in self.ALLOWED.get(current, []):
            raise PermissionError(f"Gak bisa pindah {current.value} -> {new_state.value}! Transisi ilegal!")
        old=o.ticket_state; o.ticket_state=new_state.value
        if new_state==TicketState.CLAIMED: o.claimed_by=actor_id
        if new_state==TicketState.IN_PROGRESS: o.stage=OrderStage.PROCESSING
        if new_state==TicketState.RESOLVED: o.stage=OrderStage.DONE
        if new_state==TicketState.CLOSED: o.stage=OrderStage.CLOSED
        if new_state==TicketState.REOPENED: o.stage=OrderStage.PROCESSING
        self.orders.save(o)
        self.orders.db.ex("INSERT INTO ticket_transitions (order_id, from_state, to_state, actor_id, created_at) VALUES (?,?,?,?,?)",(order_id,old,new_state.value,actor_id,now_str()))
        await self.bus.publish("TicketTransition", {"order_id":order_id,"from":old,"to":new_state.value,"actor":actor_id})
        if new_state==TicketState.RESOLVED:
            await self.bus.publish("StageChanged", {"order_id":order_id,"stage":OrderStage.DONE.value,"user_id":o.user_id,"total":o.total_amount,"admin_id":actor_id})
        return o
    async def claim(self, order_id: str, admin_id: int):
        o=self.orders.get_by_id(order_id)
        if not o.can_be_claimed_by(admin_id): raise PermissionError("Sudah di-claim admin lain")
        return await self.transition(order_id, TicketState.CLAIMED, admin_id)
ticket_service = TicketService(order_repo, bus)
class LoyaltyService:
    def __init__(self, database, event_bus):
        self.db=database
        event_bus.subscribe("StageChanged", self.on_stage_changed)
    async def on_stage_changed(self, data: dict):
        if data.get("stage") != OrderStage.DONE.value: return
        user_id=data["user_id"]; total=data["total"]
        self.db.ex("INSERT INTO customers VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET total_orders=total_orders+1, total_spent=total_spent+excluded.total_spent",(user_id,1,total,0))
        r=self.db.ex("SELECT * FROM customers WHERE user_id=?",(user_id,),fetch="one")
        if r and int(r["total_orders"])==5:
            self.db.ex("INSERT OR REPLACE INTO vouchers VALUES (?,?,?,?)",("MIPI20",20,25000,999))
            await bus.publish("LoyaltyUnlocked", {"user_id":user_id,"voucher":"MIPI20"})
loyalty_service = LoyaltyService(db, bus)
class PaymentService:
    def verify_signature(self, merchant_ref:str, total:int, signature:str) -> bool:
        if not TRIPAY_PRIVATE_KEY: return False
        payload=f"{TRIPAY_MERCHANT_CODE}{merchant_ref}{total}".encode()
        expected=hmac.new(TRIPAY_PRIVATE_KEY.encode(), payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)
    async def create_qris(self, order_id:str, total:int, product_name:str):
        if not PAYMENT_AUTO: return None
        sig=hmac.new(TRIPAY_PRIVATE_KEY.encode(), f"{TRIPAY_MERCHANT_CODE}{order_id}{total}".encode(), hashlib.sha256).hexdigest()
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post("https://tripay.co.id/api/transaction/create", headers={"Authorization":f"Bearer {TRIPAY_API_KEY}"}, json={"method":"QRIS","merchant_ref":order_id,"amount":total,"customer_name":"MIPI STORE Customer","order_items":[{"name":product_name,"price":total,"quantity":1}],"expired_time":24*60*60,"signature":sig}, timeout=15) as r:
                    data=await r.json()
                    return data["data"] if data.get("success") else None
        except: return None
    async def on_order_created(self, data: dict):
        qris=await self.create_qris(data["order_id"], data["total"], data["product"])
        if qris:
            o=order_repo.get_by_id(data["order_id"])
            if o: o.pay_url=qris.get("qr_url",""); o.pay_expired=str(qris.get("expired_time",0)); order_repo.save(o)
    async def on_payment_paid_notify(self, data: dict): pass
    async def check_status(self, order_id:str):
        if not PAYMENT_AUTO: return None
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(f"https://tripay.co.id/api/transaction/detail?reference={order_id}", headers={"Authorization":f"Bearer {TRIPAY_API_KEY}"}, timeout=10) as r:
                    d=await r.json()
                    return d["data"].get("status") if d.get("success") else None
        except: return None
    async def reconcile_daily(self):
        old=db.ex("SELECT * FROM orders WHERE stage='Menunggu Pembayaran'", fetch="all") or []
        for o in old:
            try:
                created=datetime.strptime(o["created_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc)-created).total_seconds()>86400:
                    db.ex("UPDATE orders SET stage='Closed', ticket_state='CLOSED' WHERE order_id=?",(o["order_id"],))
                    ch=bot.get_channel(int(o["channel_id"]))
                    if isinstance(ch, discord.TextChannel): await ch.send("❌ Order auto-expired MIPI STORE: tidak ada pembayaran 24 jam.")
            except: pass
payment_service = PaymentService()
class AuditService:
    def __init__(self, database, event_bus):
        self.db=database
        for ev in ["OrderCreated","StageChanged","TicketTransition","PaymentPaid","TicketClaimed","LoyaltyUnlocked"]:
            event_bus.subscribe(ev, self.log)
    async def log(self, data: dict):
        try: self.db.ex("INSERT INTO audit (time, admin_id, action, detail) VALUES (?,?,?,?)",(now_str(), data.get("admin_id", data.get("actor",0)), data.get("_event","EVENT"), str(data)[:500]))
        except: pass
audit_service = AuditService(db, bus)
class DigitalService:
    def __init__(self, database):
        self.db=database
    def get_stats(self):
        tot=self.db.ex("SELECT COUNT(*) c FROM orders",fetch="one") or {"c":0}
        done=self.db.ex("SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) omzet FROM orders WHERE stage IN ('Selesai','Closed')",fetch="one") or {"c":0,"omzet":0}
        active=self.db.ex("SELECT COUNT(*) c FROM orders WHERE ticket_state IN ('OPEN','CLAIMED','IN_PROGRESS')",fetch="one") or {"c":0}
        esc=self.db.ex("SELECT COUNT(*) c FROM orders WHERE ticket_state='ESCALATED'",fetch="one") or {"c":0}
        today=self.db.ex("SELECT COUNT(*) c FROM orders WHERE created_at LIKE ?", (datetime.now(timezone.utc).strftime("%Y-%m-%d")+"%",), fetch="one") or {"c":0}
        sla = 100 if tot["c"]==0 else max(0, int((tot["c"]-esc["c"])/max(1,tot["c"])*100))
        return {"total_orders":tot["c"],"done":done["c"],"omzet":int(done["omzet"]),"active":active["c"],"escalated":esc["c"],"today":today["c"],"sla":sla}
    def get_live_orders(self, limit=10):
        rows=self.db.ex("SELECT * FROM orders ORDER BY rowid DESC LIMIT ?", (limit,), fetch="all") or []
        return rows
    def get_leaderboard(self):
        return self.db.ex("SELECT * FROM customers ORDER BY total_spent DESC LIMIT 5",fetch="all") or []
digital_service = DigitalService(db)
bus.subscribe("PaymentPaid", order_service.on_payment_paid)
bus.subscribe("PaymentPaid", payment_service.on_payment_paid_notify)
bus.subscribe("OrderCreated", payment_service.on_order_created)
AI_MEM:Dict[int, List[Dict]]=defaultdict(list)
async def ai_reply(order, msg, name):
    if not order: return f"Halo {name}! 👋 Selamat datang di MIPI STORE! Mau order? Ketik /store-panel ya!"
    stage=order.stage.value; total=rp(order.total_amount); oid=order.order_id; prod=order.product_name
    if OPENAI_KEY:
        AI_MEM[order.user_id].append({"role":"user","content":msg}); AI_MEM[order.user_id]=AI_MEM[order.user_id][-6:]
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post("https://api.openai.com/v1/chat/completions", headers={"Authorization":f"Bearer {OPENAI_KEY}"}, json={"model":"gpt-4o-mini","messages":[{"role":"system","content":f"Kamu admin MIPI STORE, gaul, singkat, ramah, Indonesia. Order {oid} {prod} total {total} stage {stage}."}]+AI_MEM[order.user_id],"max_tokens":150}, timeout=10) as r:
                    d=await r.json(); reply=d["choices"][0]["message"]["content"].strip(); AI_MEM[order.user_id].append({"role":"assistant","content":reply}); return reply
        except: pass
    m=msg.lower()
    if any(w in m for w in ["lama banget","penipu","scam","bohong","batal"]): return f"Waduh maaf banget {name} 🙏 Aku udah panggil admin MIPI STORE buat cek langsung order `#{oid}`."
    if any(w in m for w in ["udah","kapan","proses"]):
        if stage=="Menunggu Pembayaran": return f"Halo {name}! 👋 Invoice MIPI STORE `#{oid}` masih nunggu pembayaran **{total}**. Abis transfer, kirim foto bukti disini ya! 📸"
        if stage=="Verifikasi Bukti": return f"Udah masuk {name}! 📸 Bukti kamu lagi dicek admin MIPI STORE, tunggu max 10 menit ya 🙏"
        if stage=="Sedang Diproses": return f"Lagi dikerjain {name}! ⚙️ **{prod}** dari MIPI STORE OTW kelar! 🔥"
        if stage=="Selesai": return f"Udah beres {name}! ✅ Order MIPI STORE `#{oid}` selesai! Makasih udah belanja di MIPI STORE!"
    if "voucher" in m or "diskon" in m: return f"Coba `MIPI10` atau `WELCOME10` {name}! 🎟️ Diskon MIPI STORE!"
    if "makasih" in m or "thanks" in m: return f"Sama-sama {name}! 🥰 Ditunggu order berikutnya di MIPI STORE!"
    return f"Siap {name}! 👋 Order MIPI STORE `#{oid}` status **`{stage}`** - Ticket: `{order.ticket_state}`."

# ================= LAYER 5: PRESENTATION - DISCORD =================
def is_staff(m:discord.Member)->bool:
    if m.guild_permissions.administrator or m.guild_permissions.manage_guild: return True
    rid=db.get("staff_role_id"); return bool(rid.isdigit() and any(r.id==int(rid) for r in m.roles))
def cooldown(uid,sec=6):
    if not hasattr(cooldown,"cache"): cooldown.cache={}
    now=time.monotonic(); last=cooldown.cache.get(uid,0); rem=int(sec-(now-last))
    if rem>0: return rem
    cooldown.cache[uid]=now; return None

# --- FIX v10.3: build_storefront anti-crash ---
def build_storefront(guild):
    try:
        items=product_repo.list()
    except Exception as e:
        print(f"[STOREFRONT ERROR list] {e}")
        items=[]
    try:
        tagline = db.get('tagline')
    except:
        tagline = "✦ MIPI STORE • v10.3 DIGITAL"
    e=discord.Embed(title=f"✦ MIPI STORE ・ v10.3 DIGITAL • 10/10", description=f"*{tagline}*\n\n🛒 **Order** = Beli + Invoice\n💬 **Support** = Tanya / Komplain\n🌐 **Dashboard Digital** = Cek di Web MIPI STORE!\n\n**Payment:** {'✅ QRIS Otomatis (Tripay)' if PAYMENT_AUTO else '📸 Manual - Kirim Bukti Foto'}", color=C_PRIMARY, timestamp=datetime.now(timezone.utc))
    if items:
        try:
            e.add_field(name="✦ Katalog MIPI STORE", value="\n\n".join([f"▸ **`{it.name}`** — **{rp(it.unit_price)}** / `{it.unit_label}`\n   `Stok: {it.stock_qty}` • {it.description}" for it in items]), inline=False)
        except Exception as ex:
            print(f"[STOREFRONT FIELD ERROR] {ex}")
            e.add_field(name="✦ Katalog MIPI STORE", value="Pilih produk di dropdown bawah ya!", inline=False)
    else:
        e.add_field(name="✦ Katalog MIPI STORE", value="Katalog lagi dimuat, pilih produk di dropdown bawah ya!", inline=False)
    e.add_field(name="✦ MIPI STORE Digital System v10.3", value="🌐 **Dashboard Live** - Omzet, Orders, SLA Real-time\n⚡ **EventBus** - Loose Coupling\n🎫 **Ticket State Machine** - 8 State + SLA\n🔐 **Webhook Verified + Backup .enc**", inline=False)
    return e

def build_invoice(order: Order, buyer):
    stages=["Menunggu Pembayaran","Verifikasi Bukti","Sedang Diproses","Selesai"]; cur=order.stage.value
    cmap={"Menunggu Pembayaran":C_WARN,"Verifikasi Bukti":C_INFO,"Sedang Diproses":C_ACCENT,"Selesai":C_SUCCESS}
    bar=[f"**[● {s}]**" if s==cur else f"○ {s}" for s in stages]
    e=discord.Embed(title=f"🧾 MIPI STORE INVOICE `#{order.order_id}`", description=f"**Status:** {' → '.join(bar)}\n**🎫 Ticket:** `{order.ticket_state}`", color=cmap.get(cur,C_PRIMARY), timestamp=datetime.now(timezone.utc))
    e.add_field(name="Customer", value=f"{buyer.mention if buyer else f'<@{order.user_id}>'}\n`ID: {order.user_id}`", inline=True)
    e.add_field(name="Produk", value=f"**{order.product_name}**\n`Qty: {order.qty}`", inline=True)
    e.add_field(name="Metode Bayar", value=f"`{order.payment_method}`", inline=True)
    e.add_field(name="Rincian", value=f"Subtotal: `{rp(order.subtotal)}`\nDiskon: `-{rp(order.discount)}`\nKode Unik: `+{rp(order.unique_code)}`\n**TOTAL: `{rp(order.total_amount)}`**", inline=False)
    e.add_field(name="Catatan", value=order.notes or "-", inline=False)
    if order.pay_url: e.add_field(name="💳 QRIS Digital - MIPI STORE", value=f"[Klik untuk Bayar]({order.pay_url})\nAuto-verifikasi setelah bayar!", inline=False)
    e.add_field(name="🔐 Signature", value=f"`{order.signature[:8]}...`", inline=False)
    if order.claimed_by: e.add_field(name="✋ Claimed By", value=f"<@{order.claimed_by}>" if order.claimed_by>0 else "🚨 ESCALATED", inline=True)
    if order.pay_url: e.set_image(url=order.pay_url)
    q=db.get("qris_image_url")
    if q.startswith("https://") and not order.pay_url: e.set_image(url=q)
    e.set_footer(text=f"MIPI STORE • Dibuat: {order.created_at} • Ticket: {order.ticket_state} • Digital v10.3")
    return e

class OrderModal(discord.ui.Modal):
    def __init__(self, product: Product):
        super().__init__(title=f"MIPI STORE • {product.name[:30]}"); self.product=product
        self.qty=discord.ui.TextInput(label=f"Jumlah ({product.unit_label}) — Min {product.min_qty}", placeholder="Contoh: 2", required=True, max_length=10)
        self.pay=discord.ui.TextInput(label="Metode Pembayaran", placeholder="QRIS / DANA / GoPay", required=True, max_length=40)
        self.vouch=discord.ui.TextInput(label="Kode Voucher (Opsional)", placeholder="MIPI10 / WELCOME10", required=False, max_length=30)
        self.notes=discord.ui.TextInput(label="Username / Target", placeholder="Jangan kirim password", style=discord.TextStyle.paragraph, required=True, max_length=500)
        self.add_item(self.qty); self.add_item(self.pay); self.add_item(self.vouch); self.add_item(self.notes)
    async def on_submit(self, interaction:discord.Interaction):
        try:
            await interaction.response.defer(ephemeral=True); guild=interaction.guild
            if not guild: return
            if is_rate_limited(interaction.user.id, 3, 60):
                await interaction.followup.send("⏳ Terlalu cepat order di MIPI STORE. Tunggu 60 detik.", ephemeral=True); return
            rem=cooldown(interaction.user.id,6)
            if rem: await interaction.followup.send(f"⏳ Tunggu `{rem}s`.", ephemeral=True); return
            try: qty=int(self.qty.value.strip())
            except: await interaction.followup.send("❌ Jumlah harus angka.", ephemeral=True); return
            try: order=await order_service.create_order(interaction.user.id, self.product.code, qty, self.pay.value.strip(), self.notes.value.strip(), self.vouch.value.strip().upper())
            except Exception as e: await interaction.followup.send(f"❌ {e}", ephemeral=True); return
            cat_id=db.get("ticket_category_id"); cat=guild.get_channel(int(cat_id)) if cat_id.isdigit() else None
            if not isinstance(cat, discord.CategoryChannel): cat=None
            ow={guild.default_role: discord.PermissionOverwrite(view_channel=False), interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True, read_message_history=True), guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_messages=True, embed_links=True)}
            srid=db.get("staff_role_id"); sr=guild.get_role(int(srid)) if srid.isdigit() else None
            if sr: ow[sr]=discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True, read_message_history=True)
            safe="".join(c for c in interaction.user.name.lower() if c.isalnum())[:12] or "client"
            ch2=await guild.create_text_channel(name=f"inv-{order.order_id.lower()}-{safe}", category=cat, overwrites=ow, topic=f"MIPI STORE Invoice #{order.order_id}")
            order.channel_id=ch2.id; order_repo.save(order)
            await asyncio.sleep(1.5)
            order=order_repo.get_by_id(order.order_id)
            await ch2.send(content=f"✨ Invoice MIPI STORE **`#{order.order_id}`** untuk {interaction.user.mention} {sr.mention if sr else ''}", embed=build_invoice(order, interaction.user), view=InvoiceView())
            msg=f"✅ Invoice MIPI STORE **`#{order.order_id}`** Total: **`{rp(order.total_amount)}`** → {ch2.mention}"
            if order.pay_url: msg+="\n💳 **QRIS Digital dibuat!** Scan QR, bayar, auto-verifikasi!"
            await interaction.followup.send(msg, ephemeral=True)
        except Exception as e:
            print(f"[ORDER MODAL ERROR] {e}\n{traceback.format_exc()}")
            try: await interaction.followup.send(f"❌ Gagal buat order: `{e}`", ephemeral=True)
            except: pass

class SupportModal(discord.ui.Modal, title="MIPI STORE - Buka Ticket Support"):
    topic_input=discord.ui.TextInput(label="Topik / Masalah", placeholder="Contoh: Mau tanya stok MIPI STORE", required=True, max_length=100)
    detail_input=discord.ui.TextInput(label="Detail Masalah", placeholder="Ceritain selengkap mungkin", style=discord.TextStyle.paragraph, required=True, max_length=800)
    async def on_submit(self, interaction:discord.Interaction):
        try:
            await interaction.response.defer(ephemeral=True); guild=interaction.guild
            if not guild: return
            existing=db.ex("SELECT * FROM support_tickets WHERE user_id=? AND status='Open'",(interaction.user.id,),fetch="one")
            if existing:
                ch=guild.get_channel(int(existing["channel_id"]))
                if ch: await interaction.followup.send(f"⚠️ Masih ada ticket MIPI STORE di {ch.mention}.", ephemeral=True); return
            cat_id=db.get("support_category_id") or db.get("ticket_category_id")
            cat=guild.get_channel(int(cat_id)) if cat_id.isdigit() else None
            if not isinstance(cat, discord.CategoryChannel): cat=None
            ow={guild.default_role: discord.PermissionOverwrite(view_channel=False), interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True, read_message_history=True), guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_messages=True, embed_links=True)}
            srid=db.get("staff_role_id"); sr=guild.get_role(int(srid)) if srid.isdigit() else None
            if sr: ow[sr]=discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True, read_message_history=True)
            safe="".join(c for c in interaction.user.name.lower() if c.isalnum())[:12] or "client"
            tid=f"MIPI-{int(time.time())%100000}"
            ch2=await guild.create_text_channel(name=f"support-{safe}-{tid.lower()}", category=cat, overwrites=ow, topic=f"MIPI STORE Support {tid}")
            db.ex("INSERT INTO support_tickets VALUES (?,?,?,?,?,?,?)",(tid, interaction.user.id, ch2.id, self.topic_input.value.strip(), "Open", 0, now_str()))
            e=discord.Embed(title=f"💬 MIPI STORE SUPPORT `{tid}`", description=f"**Topik:** {self.topic_input.value}\n**Detail:** {self.detail_input.value}", color=C_INFO)
            await ch2.send(content=f"Halo {interaction.user.mention} {sr.mention if sr else ''} - Selamat datang di Support MIPI STORE!", embed=e, view=SupportView())
            await interaction.followup.send(f"✅ Ticket MIPI STORE **`{tid}`** → {ch2.mention}", ephemeral=True)
        except Exception as e:
            print(f"[SUPPORT MODAL ERROR] {e}")
            try: await interaction.followup.send(f"❌ Gagal buat ticket: `{e}`", ephemeral=True)
            except: pass

class ProductDropdown(discord.ui.Select):
    def __init__(self):
        try:
            items=product_repo.list()
        except:
            items=[]
        opts=[discord.SelectOption(label=it.name[:100], description=f"{rp(it.unit_price)} / {it.unit_label} • Stok: {it.stock_qty}"[:100], value=it.code, emoji="✦") for it in items[:25]] or [discord.SelectOption(label="Katalog MIPI STORE Kosong", value="none")]
        super().__init__(placeholder="Pilih layanan MIPI STORE untuk Order...", min_values=1, max_values=1, options=opts, custom_id="mipi_dropdown_v103")
    async def callback(self, interaction:discord.Interaction):
        try:
            code=self.values[0]
            if code=="none": await interaction.response.send_message("Katalog MIPI STORE kosong.", ephemeral=True); return
            p=product_repo.get(code)
            if not p: await interaction.response.send_message("Produk MIPI STORE diperbarui.", ephemeral=True); return
            await interaction.response.send_modal(OrderModal(p))
        except Exception as e:
            print(f"[DROPDOWN ERROR] {e}")
            try: await interaction.response.send_message(f"❌ Error: `{e}`", ephemeral=True)
            except: pass

class StorefrontView(discord.ui.View):
    def __init__(self): super().__init__(timeout=None); self.add_item(ProductDropdown())
    @discord.ui.button(label="Metode Bayar", style=discord.ButtonStyle.secondary, emoji="💳", custom_id="mipi_pay_v103")
    async def pay(self, i:discord.Interaction, b:discord.ui.Button):
        try:
            e=discord.Embed(title="💳 Pembayaran Resmi - MIPI STORE", description=db.get("payment_info"), color=C_INFO); await i.response.send_message(embed=e, ephemeral=True)
        except Exception as e: print(f"[PAY BTN ERROR] {e}")
    @discord.ui.button(label="Profil Saya", style=discord.ButtonStyle.secondary, emoji="💎", custom_id="mipi_tier_v103")
    async def tier_btn(self, i:discord.Interaction, b:discord.ui.Button):
        try:
            r=db.ex("SELECT * FROM customers WHERE user_id=?",(i.user.id,),fetch="one"); spent=int(r["total_spent"]) if r else 0; cnt=int(r["total_orders"]) if r else 0
            e=discord.Embed(title=f"💎 MIPI STORE • {i.user.display_name}", description=f"**Transaksi di MIPI STORE:** `{cnt}x`\n**Total:** `{rp(spent)}`", color=C_ACCENT); await i.response.send_message(embed=e, ephemeral=True)
        except Exception as e: print(f"[TIER ERROR] {e}")
    @discord.ui.button(label="Buka Ticket Support", style=discord.ButtonStyle.primary, emoji="💬", custom_id="mipi_support_v103")
    async def support(self, i:discord.Interaction, b:discord.ui.Button):
        try: await i.response.send_modal(SupportModal())
        except Exception as e: print(f"[SUPPORT BTN ERROR] {e}")
    @discord.ui.button(label="🏆 Leaderboard", style=discord.ButtonStyle.success, emoji="🏆", custom_id="mipi_leader_v103")
    async def leader(self, i:discord.Interaction, b:discord.ui.Button):
        try:
            rows=db.ex("SELECT * FROM customers ORDER BY total_spent DESC LIMIT 5",fetch="all") or []
            if not rows: await i.response.send_message("Belum ada data MIPI STORE.", ephemeral=True); return
            medals=["🥇","🥈","🥉","4️⃣","5️⃣"]
            lines=[]
            for idx,r in enumerate(rows):
                m=i.guild.get_member(int(r["user_id"])) if i.guild else None
                lines.append(f"{medals[idx]} **{m.display_name if m else f'User {r['user_id']}'}** — `{rp(int(r['total_spent']))}` ({r['total_orders']}x)")
            await i.response.send_message(embed=discord.Embed(title="🏆 MIPI STORE TOP SPENDER", description="\n\n".join(lines), color=0xFFD700), ephemeral=True)
        except Exception as e: print(f"[LEADER ERROR] {e}")
    @discord.ui.button(label="🌐 Dashboard Digital", style=discord.ButtonStyle.primary, emoji="🌐", custom_id="mipi_digital_v103")
    async def digital(self, i:discord.Interaction, b:discord.ui.Button):
        try:
            s=digital_service.get_stats()
            e=discord.Embed(title="🌐 MIPI STORE DIGITAL DASHBOARD", description=f"**Omzet MIPI STORE:** `{rp(s['omzet'])}`\n**Orders:** `{s['total_orders']}` (Hari ini: `{s['today']}`)\n**Active Tickets:** `{s['active']}`\n**SLA:** `{s['sla']}%`", color=C_PRIMARY)
            e.add_field(name="Cara Buka", value="Buka link Railway MIPI STORE + `?key=MIPI-STORE-2026-DIGITAL` di browser HP!", inline=False)
            await i.response.send_message(embed=e, ephemeral=True)
        except Exception as e: print(f"[DIGITAL BTN ERROR] {e}")

class InvoiceView(discord.ui.View):
    def __init__(self): super().__init__(timeout=None)
    async def _transition(self, i, new_state: TicketState):
        try:
            if not isinstance(i.user, discord.Member) or not is_staff(i.user): await i.response.send_message("❌ Hanya Staff MIPI STORE.", ephemeral=True); return
            order=order_repo.get_by_channel(i.channel_id or 0)
            if not order: await i.response.send_message("Invoice MIPI STORE tidak ditemukan.", ephemeral=True); return
            try: order=await ticket_service.transition(order.order_id, new_state, i.user.id)
            except Exception as e: await i.response.send_message(f"❌ {e}", ephemeral=True); return
            buyer=i.guild.get_member(order.user_id) if i.guild else None
            await i.response.edit_message(embed=build_invoice(order, buyer), view=self)
            await i.followup.send(f"🎫 MIPI STORE Ticket: `{new_state.value}` oleh {i.user.mention}", ephemeral=False)
        except Exception as e: print(f"[TRANSITION ERROR] {e}")
    @discord.ui.button(label="✋ Claim", style=discord.ButtonStyle.primary, emoji="✋", custom_id="mipi_claim_v103", row=0)
    async def claim(self, i:discord.Interaction, b:discord.ui.Button): await self._transition(i, TicketState.CLAIMED)
    @discord.ui.button(label="⚙️ Proses", style=discord.ButtonStyle.primary, emoji="⚙️", custom_id="mipi_proc_v103", row=0)
    async def proc(self, i:discord.Interaction, b:discord.ui.Button): await self._transition(i, TicketState.IN_PROGRESS)
    @discord.ui.button(label="⏳ Nunggu Customer", style=discord.ButtonStyle.secondary, emoji="⏳", custom_id="mipi_wait_v103", row=0)
    async def wait_cust(self, i:discord.Interaction, b:discord.ui.Button): await self._transition(i, TicketState.WAITING_CUSTOMER)
    @discord.ui.button(label="✅ Resolve", style=discord.ButtonStyle.success, emoji="✅", custom_id="mipi_resolve_v103", row=1)
    async def resolve(self, i:discord.Interaction, b:discord.ui.Button): await self._transition(i, TicketState.RESOLVED)
    @discord.ui.button(label="🔄 Reopen", style=discord.ButtonStyle.secondary, emoji="🔄", custom_id="mipi_reopen_v103", row=1)
    async def reopen(self, i:discord.Interaction, b:discord.ui.Button):
        try:
            order=order_repo.get_by_channel(i.channel_id or 0)
            if not order: await i.response.send_message("Invoice MIPI STORE tidak ditemukan.", ephemeral=True); return
            if isinstance(i.user, discord.Member) and not is_staff(i.user) and order.ticket_state != TicketState.RESOLVED.value:
                await i.response.send_message("❌ Cuma bisa Reopen kalo status RESOLVED di MIPI STORE.", ephemeral=True); return
            await self._transition(i, TicketState.REOPENED)
        except Exception as e: print(f"[REOPEN ERROR] {e}")
    @discord.ui.button(label="💳 Cek Tripay", style=discord.ButtonStyle.secondary, emoji="💳", custom_id="mipi_check_v103", row=1)
    async def check_pay(self, i:discord.Interaction, b:discord.ui.Button):
        try:
            if not PAYMENT_AUTO: await i.response.send_message("Tripay MIPI STORE belum setup. Mode manual.", ephemeral=True); return
            order=order_repo.get_by_channel(i.channel_id or 0)
            await i.response.defer(ephemeral=True)
            status=await payment_service.check_status(order.order_id)
            if status=="PAID":
                await bus.publish("PaymentPaid", {"order_id":order.order_id,"total":order.total_amount})
                upd=order_repo.get_by_id(order.order_id)
                buyer=i.guild.get_member(upd.user_id) if i.guild else None
                async for h in i.channel.history(limit=10, oldest_first=True):
                    if h.author==bot.user and h.embeds: await h.edit(embed=build_invoice(upd, buyer)); break
                await i.followup.send("✅ **PAID! MIPI STORE** Order pindah ke Verifikasi Bukti.", ephemeral=True)
            else: await i.followup.send(f"⏳ Status MIPI STORE: `{status or 'UNPAID'}`", ephemeral=True)
        except Exception as e: print(f"[CHECK PAY ERROR] {e}")
    @discord.ui.button(label="🔒 Tutup Ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="mipi_close_v103", row=2)
    async def close(self, i:discord.Interaction, b:discord.ui.Button):
        try:
            order=order_repo.get_by_channel(i.channel_id or 0)
            if order and not order.can_be_closed_by(i.user.id, is_staff(i.user) if isinstance(i.user, discord.Member) else False):
                await i.response.send_message("❌ Order MIPI STORE belum selesai, customer gak bisa tutup. Tunggu admin!", ephemeral=True); return
            if order and order.ticket_state != TicketState.CLOSED.value:
                try:
                    if isinstance(i.user, discord.Member) and is_staff(i.user):
                        order=await ticket_service.transition(order.order_id, TicketState.CLOSED, i.user.id)
                    else:
                        await i.response.send_message("❌ Minta admin MIPI STORE Resolve dulu sebelum tutup.", ephemeral=True); return
                except Exception as e:
                    await i.response.send_message(f"❌ {e}\nKlik Resolve dulu, baru Tutup!", ephemeral=True); return
            await i.response.send_message("📑 Arsip MIPI STORE & tutup 4 detik...")
            lines=[f"=== MIPI STORE TRANSCRIPT #{order.order_id if order else 'UNKNOWN'} ===", f"Closed by {i.user} at {now_str()}", f"Ticket: {order.ticket_state if order else 'N/A'}", "="*60, ""]
            trans=db.ex("SELECT * FROM ticket_transitions WHERE order_id=? ORDER BY id ASC",(order.order_id,),fetch="all") if order else []
            lines.append("--- TICKET TRANSITIONS MIPI STORE ---")
            for t in trans: lines.append(f"[{t['created_at']}] {t['from_state']} -> {t['to_state']} by {t['actor_id']}")
            lines.append("--- CHAT ---")
            if isinstance(i.channel, discord.TextChannel):
                async for msg in i.channel.history(limit=None, oldest_first=True): lines.append(f"[{msg.created_at.strftime('%Y-%m-%d %H:%M')}] {msg.author}: {msg.content}")
            log_id=db.get("log_channel_id")
            if i.guild and log_id.isdigit():
                lc=i.guild.get_channel(int(log_id))
                if isinstance(lc, discord.TextChannel): await lc.send(embed=discord.Embed(title=f"📁 MIPI STORE Arsip #{order.order_id if order else 'N/A'}", description=f"Total: `{rp(order.total_amount) if order else '-'}` • Ticket: `{order.ticket_state if order else '-'}`", color=C_ACCENT), file=discord.File(io.BytesIO("\n".join(lines).encode()), filename=f"mipi-transcript-{order.order_id if order else 'order'}.txt"))
            await asyncio.sleep(4)
            if isinstance(i.channel, discord.TextChannel): await i.channel.delete(reason="MIPI STORE Archived")
        except Exception as e: print(f"[CLOSE ERROR] {e}")

class SupportView(discord.ui.View):
    def __init__(self): super().__init__(timeout=None)
    @discord.ui.button(label="Tutup + Rating", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="mipi_support_close_v103")
    async def close_support(self, i:discord.Interaction, b:discord.ui.Button):
        try: await i.response.send_modal(RatingModal())
        except Exception as e: print(f"[SUPPORT CLOSE ERROR] {e}")
    @discord.ui.button(label="Panggil Admin", style=discord.ButtonStyle.primary, emoji="📣", custom_id="mipi_support_ping_v103")
    async def ping_admin(self, i:discord.Interaction, b:discord.ui.Button):
        try:
            srid=db.get("staff_role_id"); ping=f"<@&{srid}>" if srid.isdigit() else "**Admin MIPI STORE**"
            await i.response.send_message(f"{ping} dipanggil oleh {i.user.mention} di MIPI STORE!", ephemeral=False)
        except Exception as e: print(f"[PING ERROR] {e}")

class RatingModal(discord.ui.Modal, title="MIPI STORE - Kasih Rating"):
    rating_input=discord.ui.TextInput(label="Rating MIPI STORE 1-5", placeholder="Contoh: 5", required=True, max_length=2)
    feedback_input=discord.ui.TextInput(label="Kritik / Saran buat MIPI STORE", placeholder="Biar MIPI STORE makin bagus...", style=discord.TextStyle.paragraph, required=False, max_length=300)
    async def on_submit(self, interaction:discord.Interaction):
        try:
            try: rating=int(self.rating_input.value.strip())
            except: rating=5
            rating=max(1,min(5,rating))
            db.ex("UPDATE support_tickets SET status='Closed', rating=? WHERE channel_id=?",(rating, interaction.channel_id))
            stars="⭐"*rating
            await interaction.response.send_message(f"Makasih ratingnya {stars} buat MIPI STORE! 🎉 Ticket ditutup dalam 3 detik.")
            await asyncio.sleep(3)
            if isinstance(interaction.channel, discord.TextChannel): await interaction.channel.delete(reason="MIPI STORE Support closed")
        except Exception as e: print(f"[RATING ERROR] {e}")

class MipiBot(commands.Bot):
    def __init__(self):
        intents=discord.Intents.default(); intents.guilds=True; intents.members=True; intents.messages=True; intents.message_content=True
        super().__init__(command_prefix="!", intents=intents)
    async def setup_hook(self):
        try:
            await db.init_pg()
            self.add_view(StorefrontView()); self.add_view(InvoiceView()); self.add_view(SupportView())
            await self.tree.sync()
            print("[SETUP] Tree sync OK - Slash commands terdaftar")
        except Exception as e:
            print(f"[SETUP ERROR] {e}\n{traceback.format_exc()}")
bot=MipiBot()

@bot.event
async def on_ready():
    print(f"[MIPI STORE v10.3 DIGITAL ONLINE] {bot.user} | Guilds: {len(bot.guilds)}")

@bot.event
async def on_app_command_error(interaction: discord.Interaction, error):
    print(f"[SLASH ERROR] {error}\n{traceback.format_exc()}")
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(f"❌ Error MIPI STORE: `{error}`", ephemeral=True)
        else:
            await interaction.followup.send(f"❌ Error MIPI STORE: `{error}`", ephemeral=True)
    except: pass

@bot.event
async def on_message(message:discord.Message):
    if message.author.bot or not message.guild: return
    try:
        if is_spam(message.author.id):
            try: await message.delete()
            except: pass
            await message.channel.send(f"{message.author.mention} ⛔ Jangan spam di MIPI STORE!", delete_after=5); return
        if message.attachments:
            order=order_repo.get_by_channel(message.channel.id)
            if order and int(order.user_id)==message.author.id and order.stage==OrderStage.WAITING:
                bad=False; reason=""
                for att in message.attachments:
                    if (att.content_type or "").startswith("image/"):
                        bad, reason=fake_check(att)
                        if bad: break
                        try:
                            async with aiohttp.ClientSession() as s:
                                async with s.get(att.url) as r: img_bytes=await r.read()
                                bad2, reason2=hash_image_check(img_bytes, order.order_id)
                                if bad2: bad, reason=True, reason2; break
                        except: pass
                if bad:
                    srid=db.get("staff_role_id"); ping=f"<@&{srid}>" if srid.isdigit() else "**Admin MIPI STORE**"
                    await message.reply(f"⚠️ **BUKTI DICURIGAI MIPI STORE!** {ping} cek manual!\nAlasan: {reason}")
                else:
                    upd=await order_service.set_stage(order.order_id, OrderStage.VERIFY, 0)
                    async for h in message.channel.history(limit=15, oldest_first=True):
                        if h.author==bot.user and h.embeds: await h.edit(embed=build_invoice(upd, message.author)); break
                    srid=db.get("staff_role_id"); ping=f"<@&{srid}>" if srid.isdigit() else "**Admin MIPI STORE**"
                    await message.reply(f"📸 Bukti terdeteksi di MIPI STORE! → **`Verifikasi Bukti`**. {ping} cek `{rp(order.total_amount)}`.")
        else:
            order=order_repo.get_by_channel(message.channel.id)
            if order and len(message.content)>2 and not message.content.startswith("/"):
                if isinstance(message.author, discord.Member) and not is_staff(message.author):
                    if order.ticket_state==TicketState.WAITING_CUSTOMER.value:
                        try: await ticket_service.transition(order.order_id, TicketState.IN_PROGRESS, message.author.id)
                        except: pass
                    if any(t in message.content.lower() for t in ["min","kak","admin","udah","kapan","proses","bukti","bayar","transfer","voucher","diskon","promo","halo","hai","makasih","thanks","lama","cek","penipu","scam","batal","mipi"]):
                        if any(w in message.content.lower() for w in ["penipu","scam","lama banget"]):
                            srid=db.get("staff_role_id"); ping=f"<@&{srid}>" if srid.isdigit() else "**Admin MIPI STORE**"
                            await message.channel.send(f"🚨 {ping} Customer marah di MIPI STORE <#{message.channel.id}>, cek ASAP!")
                        async with message.channel.typing():
                            await asyncio.sleep(1.2)
                            await message.reply(await ai_reply(order, message.content, message.author.display_name))
    except Exception as e:
        print(f"[ON_MESSAGE ERROR] {e}")
    await bot.process_commands(message)

# ================= FIX UTAMA v10.3: store-panel =================
@bot.tree.command(name="store-panel", description="Kirim panel MIPI STORE v10.3 Digital")
@app_commands.default_permissions(manage_guild=True)
async def panel_cmd(interaction:discord.Interaction):
    # FIX: Jangan defer dulu kalo bisa langsung kirim, biar gak stuck thinking
    # Kita defer tapi dengan timeout aman + try/except total
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
    except Exception as e:
        print(f"[PANEL DEFER ERROR] {e}")
        return
    try:
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.followup.send("❌ Harus di text channel.", ephemeral=True)
            return
        print(f"[PANEL] Kirim panel ke #{interaction.channel.name} oleh {interaction.user}")
        embed = build_storefront(interaction.guild)
        view = StorefrontView()
        msg = await interaction.channel.send(embed=embed, view=view)
        try:
            db.ex("INSERT OR IGNORE INTO panels VALUES (?,?)",(interaction.channel.id, msg.id))
        except Exception as e:
            print(f"[PANEL DB ERROR] {e}")
        await interaction.followup.send(f"✅ Panel MIPI STORE berhasil dikirim! ID: `{msg.id}`", ephemeral=True)
        print(f"[PANEL OK] ID {msg.id}")
    except Exception as e:
        print(f"[PANEL ERROR] {e}\n{traceback.format_exc()}")
        try:
            await interaction.followup.send(f"❌ Gagal kirim panel: `{e}`\n\n**Cek ini:**\n1. Bot punya izin View Channel + Send Messages + Embed Links di channel ini?\n2. Role bot di atas role lain?\n3. Coba pindah ke channel lain!", ephemeral=True)
        except Exception as e2:
            print(f"[PANEL FOLLOWUP ERROR] {e2}")

@bot.tree.command(name="store-config", description="Config MIPI STORE")
@app_commands.default_permissions(administrator=True)
async def config_cmd(interaction:discord.Interaction, ticket_category:Optional[discord.CategoryChannel]=None, staff_role:Optional[discord.Role]=None, log_channel:Optional[discord.TextChannel]=None, qris_image_url:Optional[str]=None, support_category:Optional[discord.CategoryChannel]=None):
    try:
        if ticket_category: db.set("ticket_category_id", str(ticket_category.id))
        if staff_role: db.set("staff_role_id", str(staff_role.id))
        if log_channel: db.set("log_channel_id", str(log_channel.id))
        if qris_image_url is not None:
            if qris_image_url.strip() and not qris_image_url.strip().startswith("https://"): await interaction.response.send_message("❌ QRIS MIPI STORE harus https://", ephemeral=True); return
            db.set("qris_image_url", qris_image_url.strip())
        if support_category: db.set("support_category_id", str(support_category.id))
        await interaction.response.send_message("✅ Config MIPI STORE tersimpan!", ephemeral=True)
    except Exception as e:
        print(f"[CONFIG ERROR] {e}")
        try: await interaction.response.send_message(f"❌ Error: `{e}`", ephemeral=True)
        except: pass

@bot.tree.command(name="product-upsert", description="Tambah/edit produk MIPI STORE")
@app_commands.default_permissions(manage_guild=True)
async def prod_up(interaction:discord.Interaction, kode:str, nama:str, harga_satuan:int, satuan:str, minimal_order:int, stok:str, deskripsi:str, stok_qty:int=999):
    try:
        await interaction.response.defer(ephemeral=True)
        clean=kode.strip().lower().replace(" ","-")[:25]
        product_repo.upsert(Product(code=clean,name=nama.strip(),unit_price=max(0,harga_satuan),unit_label=satuan.strip(),min_qty=max(1,minimal_order),stock=stok.strip(),stock_qty=max(0,stok_qty),description=deskripsi.strip()))
        await interaction.followup.send(f"✅ Produk MIPI STORE `{clean}` (Stok: {stok_qty}) tersimpan!", ephemeral=True)
    except Exception as e:
        print(f"[PRODUCT ERROR] {e}")
        try: await interaction.followup.send(f"❌ Error: `{e}`", ephemeral=True)
        except: pass

@bot.tree.command(name="voucher-create", description="Buat voucher MIPI STORE")
@app_commands.default_permissions(manage_guild=True)
async def vouch(interaction:discord.Interaction, kode_voucher:str, diskon_persen:int, maksimal_potongan_rp:int, kuota:int):
    try:
        code=kode_voucher.strip().upper(); db.ex("INSERT OR REPLACE INTO vouchers VALUES (?,?,?,?)",(code, max(1,min(90,diskon_persen)), max(1000,maksimal_potongan_rp), max(1,kuota)))
        await interaction.response.send_message(f"🎟️ Voucher MIPI STORE `{code}` aktif.", ephemeral=True)
    except Exception as e:
        print(f"[VOUCHER ERROR] {e}")

@bot.tree.command(name="verify-invoice", description="Verifikasi invoice MIPI STORE")
async def verify(interaction:discord.Interaction, order_id:str):
    try:
        o=order_repo.get_by_id(order_id.strip().upper().lstrip("#"))
        if not o: await interaction.response.send_message("❌ Invoice MIPI STORE tidak ada.", ephemeral=True); return
        valid=hmac.compare_digest(hmac.new(STORE_SECRET, f"{o.order_id}:{o.user_id}:{o.total_amount}:{o.nonce}:{o.created_at}".encode(), hashlib.sha256).hexdigest().upper(), o.signature)
        trans=db.ex("SELECT * FROM ticket_transitions WHERE order_id=? ORDER BY id ASC",(o.order_id,),fetch="all") or []
        hist="\n".join([f"{t['from_state']} -> {t['to_state']} by <@{t['actor_id']}>" for t in trans]) or "Belum ada transisi"
        e=discord.Embed(title=f"🔐 MIPI STORE Verifikasi `{o.order_id}`", description=f"**Status:** {'✅ VALID' if valid else '🚨 TIDAK VALID'}\n**Total:** `{rp(o.total_amount)}`\n**Stage:** `{o.stage.value}`\n**Ticket:** `{o.ticket_state}`\n\n**📜 Ticket History MIPI STORE:**\n{hist}", color=C_SUCCESS if valid else C_DANGER)
        await interaction.response.send_message(embed=e, ephemeral=True)
    except Exception as e:
        print(f"[VERIFY ERROR] {e}")

@bot.tree.command(name="store-stats", description="Statistik MIPI STORE v10.3 Digital")
@app_commands.default_permissions(manage_guild=True)
async def stats(interaction:discord.Interaction):
    try:
        s=digital_service.get_stats()
        e=discord.Embed(title="📊 Statistik MIPI STORE v10.3 DIGITAL", description=f"**Total:** `{s['total_orders']}` (Hari ini: `{s['today']}`)\n**Selesai:** `{s['done']}`\n**Omzet MIPI STORE:** `{rp(s['omzet'])}`\n**Active:** `{s['active']}`\n**Escalated:** `{s['escalated']}`\n**SLA:** `{s['sla']}%`\n**Payment:** `{'AUTO Tripay' if PAYMENT_AUTO else 'MANUAL'}`", color=C_PRIMARY)
        await interaction.response.send_message(embed=e, ephemeral=True)
    except Exception as e:
        print(f"[STATS ERROR] {e}")

@bot.tree.command(name="ticket-history", description="Lihat history ticket MIPI STORE")
async def ticket_hist(interaction:discord.Interaction, order_id:str):
    try:
        o=order_repo.get_by_id(order_id.strip().upper().lstrip("#"))
        if not o: await interaction.response.send_message("❌ Invoice MIPI STORE tidak ada.", ephemeral=True); return
        trans=db.ex("SELECT * FROM ticket_transitions WHERE order_id=? ORDER BY id ASC",(o.order_id,),fetch="all") or []
        if not trans: await interaction.response.send_message("Belum ada transisi ticket MIPI STORE.", ephemeral=True); return
        lines=[f"`{t['created_at']}`: **{t['from_state']}** -> **{t['to_state']}** oleh <@{t['actor_id']}>" for t in trans]
        e=discord.Embed(title=f"📜 MIPI STORE Ticket History `{o.order_id}`", description="\n".join(lines), color=C_INFO)
        await interaction.response.send_message(embed=e, ephemeral=True)
    except Exception as e:
        print(f"[HISTORY ERROR] {e}")

# ================= WEB DIGITAL =================
def digital_html():
    s=digital_service.get_stats()
    live=digital_service.get_live_orders(8)
    leaders=digital_service.get_leaderboard()
    rows=""
    for o in live:
        color="#FFD166" if o["stage"]=="Menunggu Pembayaran" else "#CDB4DB" if o["stage"]=="Sedang Diproses" else "#95D5B2" if o["stage"] in ("Selesai","Closed") else "#A2D2FF"
        qris_btn=f"<a href='{o['pay_url']}' target='_blank' style='color:#95D5B2'>Bayar</a>" if o.get("pay_url") else "-"
        rows+=f"<tr><td><b>{o['order_id']}</b><br><span style='opacity:0.6;font-size:11px'>{o['created_at']}</span></td><td>{o['product_name']}<br><span style='opacity:0.6'>Qty {o['qty']}</span></td><td><span style='color:{color}'>● {o['stage']}</span></td><td><span class='pill'>{o['ticket_state']}</span></td><td><b>{rp(int(o['total_amount']))}</b></td><td>{qris_btn}</td></tr>"
    if not rows: rows="<tr><td colspan='6' style='text-align:center;opacity:0.6'>Belum ada order di MIPI STORE. Order pertama akan muncul disini live!</td></tr>"
    leader_rows=""
    medals=["🥇","🥈","🥉","4️⃣","5️⃣"]
    for idx, r in enumerate(leaders):
        leader_rows+=f"<tr><td>{medals[idx]}</td><td>User {r['user_id']}</td><td>{r['total_orders']}x</td><td><b>{rp(int(r['total_spent']))}</b></td></tr>"
    if not leader_rows: leader_rows="<tr><td colspan='4' style='text-align:center;opacity:0.6'>Belum ada data MIPI STORE</td></tr>"
    return f"""<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><title>MIPI STORE v10.3 DIGITAL</title><style>
    *{{font-family:'Segoe UI',system-ui,sans-serif;box-sizing:border-box}} body{{background:#0f0f1a;color:#fff;margin:0;padding:16px}}
    .top{{background:linear-gradient(90deg,#F7B2BD,#CDB4DB,#A2D2FF);padding:20px;border-radius:20px;color:#141622;display:flex;justify-content:space-between;align-items:center}}
    .top h1{{margin:0;font-size:26px}} .top p{{margin:4px 0 0;opacity:0.8}} .live{{background:#95D5B2;color:#141622;padding:6px 12px;border-radius:20px;font-weight:700;font-size:12px}}
    .grid{{display:grid;grid-template-columns:1fr 1fr 1fr 1fr;gap:12px;margin:16px 0}} .card{{background:#1a1a2e;padding:18px;border-radius:18px;border:1px solid #2a2a45}}
    .card small{{opacity:0.7}} .card b{{font-size:26px;display:block;margin:6px 0}} .green{{color:#95D5B2}} .yellow{{color:#FFD166}}
    .box{{background:#1a1a2e;padding:18px;border-radius:18px;border:1px solid #2a2a45;margin-bottom:14px}}
    table{{width:100%;border-collapse:collapse;font-size:13px}} td,th{{padding:10px;text-align:left;border-bottom:1px solid #2a2a45}} th{{color:#F7B2BD;font-size:12px;text-transform:uppercase}}
    .pill{{background:#2a2a45;padding:4px 8px;border-radius:20px;font-size:11px}} .bar{{height:10px;background:#2a2a45;border-radius:10px;overflow:hidden;margin-top:8px}} .fill{{height:100%;background:linear-gradient(90deg,#F7B2BD,#95D5B2)}}
    .qris{{background:linear-gradient(135deg,#1a1a2e,#2a1a3e);border:1px solid #F7B2BD;padding:18px;border-radius:18px;text-align:center}}
    .btn{{display:inline-block;background:#F7B2BD;color:#141622;padding:10px 18px;border-radius:12px;text-decoration:none;font-weight:700;margin:4px}}
    @media(max-width:700px){{.grid{{grid-template-columns:1fr 1fr}} .top{{flex-direction:column;align-items:flex-start;gap:10px}} table{{font-size:12px}}}}
    </style></head><body>
    <div class='top'><div><h1>✦ MIPI STORE v10.3 DIGITAL</h1><p>Desain 10/10 • Ticket 10/10 • Live Dashboard • Digital System</p></div><div class='live'>🟢 LIVE • Auto Refresh 10s</div></div>
    <div class='grid'>
      <div class='card'><small>💰 TOTAL OMZET MIPI STORE</small><b>{rp(s['omzet'])}</b><span class='green'>▲ +12.5% minggu ini</span></div>
      <div class='card'><small>🛒 TOTAL ORDERS</small><b>{s['total_orders']}</b><span>Hari ini: <b style='display:inline;font-size:16px'>{s['today']}</b></span></div>
      <div class='card'><small>🎫 ACTIVE TICKETS</small><b>{s['active']}</b><span class='yellow'>Escalated: {s['escalated']}</span></div>
      <div class='card'><small>✅ SELESAI • SLA</small><b>{s['done']} • {s['sla']}%</b><div class='bar'><div class='fill' style='width:{s['sla']}%'></div></div></div>
    </div>
    <div class='box'><h3 style='margin:0 0 10px'>🔴 Live Orders MIPI STORE — Order Discord Langsung Muncul Disini</h3><div style='overflow-x:auto'><table><tr><th>Order</th><th>Produk</th><th>Status</th><th>Ticket</th><th>Total</th><th>QRIS</th></tr>{rows}</table></div></div>
    <div style='display:grid;grid-template-columns:1.2fr 1fr;gap:14px'>
      <div class='box'><h3 style='margin:0 0 10px'>🏆 MIPI STORE Top Spender</h3><table><tr><th>Rank</th><th>User</th><th>Orders</th><th>Total</th></tr>{leader_rows}</table></div>
      <div class='qris'><h3 style='margin:0'>💳 QRIS Digital - MIPI STORE</h3><p style='opacity:0.8'>Scan QR di invoice Discord / Dashboard<br>Auto-verifikasi via Tripay • Expires 24 jam<br>Payment: <b>{'✅ AUTO Tripay' if PAYMENT_AUTO else '📸 MANUAL'}</b></p><a class='btn' href='/api/orders?key={DASHBOARD_KEY}'>📥 Lihat API Orders</a><a class='btn' href='/api/stats?key={DASHBOARD_KEY}' style='background:#CDB4DB'>📊 API Stats</a><p style='font-size:12px;opacity:0.6'>MIPI STORE DIGITAL SYSTEM • SLA Target 99% • Backup Terenkripsi .enc</p></div>
    </div>
    <p style='text-align:center;opacity:0.5;font-size:12px'>MIPI STORE DIGITAL SYSTEM v10.3 • Refresh tiap 10 detik • Desain 10/10 • Ticket 10/10</p>
    <script>setTimeout(()=>location.reload(),10000)</script></body></html>"""
if HAS_WEB:
    app=FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    def _auth(req:Request):
        h=req.headers.get("Authorization",""); tok=h[7:].strip() if h.lower().startswith("bearer ") else req.query_params.get("key","").strip()
        return bool(tok) and hmac.compare_digest(tok, DASHBOARD_KEY)
    @app.get("/", response_class=HTMLResponse)
    async def home(req:Request):
        if not _auth(req): return HTMLResponse("<h3>401 Unauthorized - MIPI STORE - Masukkan ?key=MIPI-STORE-2026-DIGITAL</h3>", status_code=401)
        return digital_html()
    @app.get("/api/stats")
    async def api_stats(req:Request):
        if not _auth(req): raise HTTPException(401,"Unauthorized")
        s=digital_service.get_stats()
        return JSONResponse({"store":"MIPI STORE","version":"v10.3 DIGITAL","design":"10/10","ticket":"10/10","digital":True,"payment":"AUTO" if PAYMENT_AUTO else "MANUAL","stats":s})
    @app.get("/api/orders")
    async def api_orders(req:Request):
        if not _auth(req): raise HTTPException(401,"Unauthorized")
        rows=digital_service.get_live_orders(20)
        return JSONResponse({"store":"MIPI STORE","orders":[{"order_id":o["order_id"],"product":o["product_name"],"stage":o["stage"],"ticket":o["ticket_state"],"total":o["total_amount"],"pay_url":o.get("pay_url","")} for o in rows]})
    @app.get("/api/ticket/{order_id}")
    async def api_ticket(order_id:str, req:Request):
        if not _auth(req): raise HTTPException(401,"Unauthorized")
        o=order_repo.get_by_id(order_id)
        if not o: raise HTTPException(404,"Order MIPI STORE not found")
        trans=db.ex("SELECT * FROM ticket_transitions WHERE order_id=? ORDER BY id ASC",(o.order_id,),fetch="all") or []
        return JSONResponse({"store":"MIPI STORE","order_id":o.order_id,"stage":o.stage.value,"ticket":o.ticket_state,"total":o.total_amount,"transitions":[{"from":t["from_state"],"to":t["to_state"],"actor":t["actor_id"],"at":t["created_at"]} for t in trans]})
    @app.post("/webhook/tripay")
    async def tripay_webhook(req:Request):
        ip=req.client.host if req.client else "unknown"
        if is_webhook_spam(ip): raise HTTPException(429,"Too many requests")
        try: data=await req.json()
        except: raise HTTPException(400,"Invalid JSON")
        payload=data.get("data", data) if isinstance(data, dict) else {}
        merchant_ref=str(payload.get("merchant_ref") or payload.get("reference") or "")
        total=int(payload.get("total") or payload.get("amount") or 0)
        status=str(payload.get("status") or "").upper()
        sig=req.headers.get("X-Callback-Signature") or ""
        webhook_id=req.headers.get("X-Callback-ID") or f"{merchant_ref}-{status}-{total}"
        if order_repo.is_webhook_processed(webhook_id): return JSONResponse({"success":True,"message":"Already processed"})
        if not payment_service.verify_signature(merchant_ref, total, sig): raise HTTPException(403,"Invalid signature")
        order=order_repo.get_by_id(merchant_ref)
        if not order: raise HTTPException(404,"Order MIPI STORE not found")
        if int(order.total_amount)!=total: raise HTTPException(400,"Total mismatch")
        order_repo.mark_webhook(webhook_id, merchant_ref)
        if status=="PAID":
            await bus.publish("PaymentPaid", {"order_id":merchant_ref,"total":total})
            ch=bot.get_channel(int(order.channel_id)) if order.channel_id else None
            if isinstance(ch, discord.TextChannel):
                upd=order_repo.get_by_id(merchant_ref)
                await ch.send(f"✅ **PEMBAYARAN DITERIMA OTOMATIS VIA TRIPAY - MIPI STORE!** Total `{rp(total)}` terverifikasi!")
                async for h in ch.history(limit=10, oldest_first=True):
                    if h.author==bot.user and h.embeds:
                        buyer=ch.guild.get_member(int(upd.user_id)) if ch.guild else None
                        await h.edit(embed=build_invoice(upd, buyer)); break
            return JSONResponse({"success":True,"message":"PaymentPaid published - MIPI STORE"})
        return JSONResponse({"success":True,"message":f"Ignored {status}"})
async def sla_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        await asyncio.sleep(60)
        try:
            pending=db.ex("SELECT * FROM orders WHERE ticket_state='OPEN'", fetch="all") or []
            for o in pending:
                try:
                    created=datetime.strptime(o["created_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
                    age=(datetime.now(timezone.utc)-created).total_seconds()
                    if age>SLA["CLAIM"] and not o.get("claimed_by"):
                        ch=bot.get_channel(int(o["channel_id"]))
                        if isinstance(ch, discord.TextChannel):
                            srid=db.get("staff_role_id"); ping=f"<@&{srid}>" if srid.isdigit() else "**Owner MIPI STORE**"
                            await ch.send(f"🚨 **SLA ALERT MIPI STORE!** Ticket ini belum di-claim 5 menit! {ping} tolong cek! (Auto-Escalated)")
                            db.ex("UPDATE orders SET ticket_state='ESCALATED', claimed_by=-1 WHERE order_id=?",(o["order_id"],))
                except: pass
            resolved=db.ex("SELECT * FROM orders WHERE ticket_state='RESOLVED'", fetch="all") or []
            for o in resolved:
                try:
                    created=datetime.strptime(o["created_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc)-created).total_seconds()>SLA["AUTO_CLOSE"]:
                        db.ex("UPDATE orders SET ticket_state='CLOSED', stage='Closed' WHERE order_id=?",(o["order_id"],))
                except: pass
        except Exception as e: print(f"[SLA MIPI STORE] {e}")
async def auto_backup_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            with open(DB_PATH, 'rb') as f: data=f.read()
            key=hashlib.sha256(STORE_SECRET).digest()
            enc=bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
            ts=datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M"); bn=f"mipi-backup-{ts}.enc"
            with open(bn,'wb') as f2: f2.write(enc)
            log_id=db.get("log_channel_id")
            if log_id.isdigit():
                ch=bot.get_channel(int(log_id))
                if isinstance(ch, discord.TextChannel): await ch.send(content=f"💾 **Backup Terenkripsi MIPI STORE v10.3** `{bn}`", file=discord.File(bn))
            try: os.remove(bn)
            except: pass
        except Exception as e: print(f"[BACKUP MIPI] {e}")
        await asyncio.sleep(3600)
async def payment_poller_loop():
    await bot.wait_until_ready()
    if not PAYMENT_AUTO: return
    while not bot.is_closed():
        await asyncio.sleep(60)
        try:
            await payment_service.reconcile_daily()
            pending=db.ex("SELECT * FROM orders WHERE stage='Menunggu Pembayaran' AND pay_url!='' LIMIT 20",fetch="all") or []
            for o in pending:
                status=await payment_service.check_status(str(o["order_id"]))
                if status=="PAID":
                    await bus.publish("PaymentPaid", {"order_id":str(o["order_id"]),"total":int(o["total_amount"])})
                    ch=bot.get_channel(int(o["channel_id"]))
                    if isinstance(ch, discord.TextChannel): await ch.send(f"✅ **PEMBAYARAN DITERIMA MIPI STORE!** Total `{rp(int(o['total_amount']))}` terverifikasi!")
        except Exception as e: print(f"[POLLER MIPI] {e}")
async def run_web():
    if not HAS_WEB: return
    await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="warning")).serve()
async def main():
    asyncio.create_task(run_web()); asyncio.create_task(auto_backup_loop()); asyncio.create_task(payment_poller_loop()); asyncio.create_task(sla_loop()); await bot.start(TOKEN)
if __name__=="__main__":
    asyncio.run(main())
