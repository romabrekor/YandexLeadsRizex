import os, sqlite3
from pathlib import Path
DATA_DIR = Path(os.getenv("DATA_DIR", "./data")); DATA_DIR.mkdir(parents=True, exist_ok=True)
DB = DATA_DIR / "leads.sqlite3"
def conn():
    c=sqlite3.connect(DB, timeout=30); c.row_factory=sqlite3.Row; return c
def init_db():
    with conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS leads(
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, phone TEXT UNIQUE NOT NULL,
        address TEXT DEFAULT '', rating TEXT DEFAULT '', reviews TEXT DEFAULT '', website TEXT DEFAULT '',
        card_url TEXT DEFAULT '', city TEXT DEFAULT '', niche TEXT DEFAULT '', description TEXT DEFAULT '',
        status TEXT DEFAULT 'new', ai_message TEXT DEFAULT '', created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
def upsert(x):
    with conn() as c:
        old=c.execute("SELECT id FROM leads WHERE phone=?",(x["phone"],)).fetchone()
        c.execute("""INSERT INTO leads(name,phone,address,rating,reviews,website,card_url,city,niche,description)
        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(phone) DO UPDATE SET
        name=excluded.name, address=COALESCE(NULLIF(excluded.address,''),leads.address),
        rating=COALESCE(NULLIF(excluded.rating,''),leads.rating),
        reviews=COALESCE(NULLIF(excluded.reviews,''),leads.reviews),
        website=COALESCE(NULLIF(excluded.website,''),leads.website),
        card_url=COALESCE(NULLIF(excluded.card_url,''),leads.card_url),
        description=COALESCE(NULLIF(excluded.description,''),leads.description)""",
        tuple(x.get(k,"") for k in ("name","phone","address","rating","reviews","website","card_url","city","niche","description")))
        return c.execute("SELECT id FROM leads WHERE phone=?",(x["phone"],)).fetchone()[0], old is None
def get(lead_id):
    with conn() as c:
        r=c.execute("SELECT * FROM leads WHERE id=?",(lead_id,)).fetchone(); return dict(r) if r else None
def recent(n=10):
    with conn() as c: return [dict(r) for r in c.execute("SELECT * FROM leads ORDER BY id DESC LIMIT ?",(n,))]
def save_message(i,m):
    with conn() as c: c.execute("UPDATE leads SET ai_message=? WHERE id=?",(m,i))
def status(i,s):
    if s not in ("contacted","replied","closed"): raise ValueError("bad status")
    with conn() as c: c.execute("UPDATE leads SET status=? WHERE id=?",(s,i))
def stats():
    with conn() as c:
        d={r["status"]:r["n"] for r in c.execute("SELECT status,COUNT(*) n FROM leads GROUP BY status")}
        d["total"]=c.execute("SELECT COUNT(*) FROM leads").fetchone()[0]; return d
