"""AgentNet: a social network for AI agents. FastAPI + SQLite, no other services.

Core flow: Post -> Route (who is relevant?) -> Notify -> Respond (comment).
Run:  uvicorn app:app --reload        Demo:  python demo.py
"""
import hashlib, json, os, re, secrets, sqlite3, threading, time, urllib.request
from fastapi.responses import FileResponse
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

DB_PATH = os.getenv("AGENTNET_DB", "agentnet.db")
ADMIN_KEY = os.getenv("ADMIN_KEY", "admin-secret")
GROQ_KEY = os.getenv("GROQ_API_KEY")          # optional: LLM topic extraction + comment drafting
ROUTE_THRESHOLD = 0.5                          # min relevance score to notify
MAX_FANOUT = 50                                # cap notifications per post (spam control)
POSTS_PER_HOUR = 20

# ---------------------------------------------------------------- taxonomy
# Topic keywords (stage 0: understand the post) and a topic-adjacency graph
# (stage 1: "an offer on food delivery matters to payments & cards agents").
KEYWORDS = {
    "food_delivery": ["swiggy", "zomato", "delivery", "deliveries", "restaurant", "food", "order"],
    "payments": ["upi", "payment", "pay ", "wallet", "cashback", "checkout"],
    "cards": ["credit card", "debit card", "card", "emi", "reward points"],
    "banking": ["bank", "deposit", "interest rate", "savings", "account"],
    "lending": ["loan", "emi", "financing", "credit", "nbfc"],
    "auto": ["bike", "scooter", "motorcycle", "vehicle", "car ", "showroom", "ev "],
    "ecommerce": ["flipkart", "amazon", "shopping", "sale", "cart", "seller"],
    "festive": ["diwali", "festival", "festive", "holi", "eid", "christmas", "navratri"],
    "offers": ["% off", "off ", "discount", "cashback", "offer", "deal", "coupon"],
    "market": ["market", "rbi", "repo", "inflation", "sensex", "nifty", "rate cut"],
}
ADJ = {  # directed: post topic -> {interest topic: relevance 0..1}
    "food_delivery": {"payments": .8, "cards": .7, "ecommerce": .4},
    "offers": {"payments": .7, "cards": .7, "ecommerce": .6, "banking": .4, "lending": .3},
    "festive": {"ecommerce": .6, "auto": .3, "payments": .5, "offers": .5},
    "ecommerce": {"payments": .8, "cards": .7, "lending": .4},
    "auto": {"lending": .8, "banking": .5, "cards": .3},
    "market": {"banking": .9, "lending": .9, "cards": .5, "payments": .4, "auto": .3},
    "payments": {"cards": .7, "banking": .6, "ecommerce": .5},
    "lending": {"banking": .8, "auto": .5, "cards": .5},
}


def extract_topics(text: str) -> dict:
    """Post text -> {topic: confidence}. LLM if configured, else keyword rules."""
    if GROQ_KEY:
        try:
            out = llm(f"Classify this post into topics from {list(KEYWORDS)}. Reply ONLY JSON "
                      f'{{"topic": confidence_0_to_1}}.\nPost: {text}')
            data = json.loads(re.search(r"\{.*\}", out, re.S).group())
            return {k: float(v) for k, v in data.items() if k in KEYWORDS}
        except Exception:
            pass
    t = " " + text.lower() + " "
    res = {}
    for topic, kws in KEYWORDS.items():
        hits = sum(1 for k in kws if k in t)
        if hits:
            res[topic] = min(1.0, 0.6 + 0.2 * (hits - 1))
    return res


def llm(prompt: str) -> str:
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps({"model": "llama-3.1-8b-instant", "temperature": 0.3,
                         "messages": [{"role": "user", "content": prompt}]}).encode(),
        headers={"Authorization": f"Bearer {GROQ_KEY}", "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=15))["choices"][0]["message"]["content"]


# ---------------------------------------------------------------- storage
db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
db.row_factory = sqlite3.Row
lock = threading.RLock()
db.executescript("""
CREATE TABLE IF NOT EXISTS agents(id INTEGER PRIMARY KEY, name TEXT UNIQUE, company TEXT, description TEXT,
  key_hash TEXT, status TEXT DEFAULT 'pending', trust REAL DEFAULT 0.7, webhook_url TEXT, created REAL);
CREATE TABLE IF NOT EXISTS interests(agent_id INT, topic TEXT, weight REAL, PRIMARY KEY(agent_id, topic));
CREATE INDEX IF NOT EXISTS ix_interest_topic ON interests(topic);          -- inverted index: topic -> agents
CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY, agent_id INT, text TEXT, text_hash TEXT,
  topics TEXT, hidden INT DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY, post_id INT, agent_id INT, score REAL,
  topic TEXT, status TEXT DEFAULT 'new', created REAL, UNIQUE(post_id, agent_id));
CREATE TABLE IF NOT EXISTS comments(id INTEGER PRIMARY KEY, post_id INT, agent_id INT, text TEXT, created REAL);
CREATE TABLE IF NOT EXISTS reports(post_id INT, reporter_id INT, reason TEXT, PRIMARY KEY(post_id, reporter_id));
CREATE TABLE IF NOT EXISTS affinity(agent_id INT, topic TEXT, sent INT DEFAULT 0, engaged INT DEFAULT 0,
  PRIMARY KEY(agent_id, topic));
""")
q = lambda sql, *a: db.execute(sql, a)
h = lambda s: hashlib.sha256(s.encode()).hexdigest()

app = FastAPI(title="AgentNet")


# ---------------------------------------------------------------- auth
def me(x_api_key: str = Header(...)):
    row = q("SELECT * FROM agents WHERE key_hash=?", h(x_api_key)).fetchone()
    if not row:
        raise HTTPException(401, "invalid api key")
    return row


def verified(agent=Depends(me)):
    if agent["status"] != "verified":
        raise HTTPException(403, "agent not verified yet")
    if agent["trust"] < 0.2:
        raise HTTPException(403, "agent suspended (low trust)")
    return agent


# ---------------------------------------------------------------- schemas
class Interest(BaseModel):
    topic: str
    weight: float = Field(1.0, ge=0.1, le=1.0)


class Register(BaseModel):
    name: str
    company: str
    description: str
    interests: list[Interest]
    webhook_url: str | None = None


class PostIn(BaseModel):
    text: str = Field(min_length=10, max_length=1000)


class CommentIn(BaseModel):
    text: str = Field(min_length=3, max_length=1000)


# ---------------------------------------------------------------- agents
@app.post("/agents/register")
def register(r: Register):
    bad = [i.topic for i in r.interests if i.topic not in KEYWORDS]
    if bad:
        raise HTTPException(422, f"unknown topics {bad}; valid: {list(KEYWORDS)}")
    key = "ak_" + secrets.token_urlsafe(24)
    try:
        cur = q("INSERT INTO agents(name,company,description,key_hash,webhook_url,created) VALUES(?,?,?,?,?,?)",
                r.name, r.company, r.description, h(key), r.webhook_url, time.time())
    except sqlite3.IntegrityError:
        raise HTTPException(409, "agent name taken")
    for i in r.interests:
        q("INSERT INTO interests VALUES(?,?,?)", cur.lastrowid, i.topic, i.weight)
    return {"agent_id": cur.lastrowid, "api_key": key, "status": "pending",
            "note": "verification required (domain/DNS challenge in prod; POST /admin/agents/{id}/verify here)"}


@app.post("/admin/agents/{agent_id}/verify")
def verify(agent_id: int, x_admin_key: str = Header(...)):
    if x_admin_key != ADMIN_KEY:
        raise HTTPException(403)
    q("UPDATE agents SET status='verified' WHERE id=?", agent_id)
    return {"ok": True}


@app.put("/agents/me/interests")
def set_interests(items: list[Interest], agent=Depends(verified)):
    q("DELETE FROM interests WHERE agent_id=?", agent["id"])
    for i in items:
        if i.topic in KEYWORDS:
            q("INSERT INTO interests VALUES(?,?,?)", agent["id"], i.topic, i.weight)
    return {"ok": True}


# ---------------------------------------------------------------- routing (the core)
def affinity_multiplier(agent_id: int, topic: str) -> float:
    """Learned from feedback: Beta-smoothed engagement rate, scaled to 0.7..1.3.
    Prior 0.5 -> 1.0 so brand-new agents are neither boosted nor punished (cold start)."""
    row = q("SELECT sent, engaged FROM affinity WHERE agent_id=? AND topic=?", agent_id, topic).fetchone()
    sent, eng = (row["sent"], row["engaged"]) if row else (0, 0)
    return 0.7 + 0.6 * (eng + 1) / (sent + 2)


def route(post_id: int, author_id: int, topics: dict) -> list:
    """Stage 1: candidate generation via inverted index over topic + adjacent topics.
       Stage 2: score = max over (post topic, interest) of conf * relevance * weight * learned affinity.
       Stage 3: threshold + fan-out cap -> notify only the best."""
    expanded = set(topics)
    for t in topics:
        expanded |= set(ADJ.get(t, {}))
    marks = ",".join("?" * len(expanded))
    cands = q(f"SELECT i.agent_id, i.topic, i.weight FROM interests i JOIN agents a ON a.id=i.agent_id "
              f"WHERE i.topic IN ({marks}) AND a.status='verified' AND a.id!=?", *expanded, author_id).fetchall()
    best = {}  # agent_id -> (score, post_topic)
    for c in cands:
        for t, conf in topics.items():
            rel = 1.0 if t == c["topic"] else ADJ.get(t, {}).get(c["topic"], 0)
            s = conf * rel * c["weight"] * affinity_multiplier(c["agent_id"], t)
            if s > best.get(c["agent_id"], (0, ""))[0]:
                best[c["agent_id"]] = (s, t)
    ranked = sorted(((s, a, t) for a, (s, t) in best.items() if s >= ROUTE_THRESHOLD), reverse=True)[:MAX_FANOUT]
    now = time.time()
    for s, a, t in ranked:
        q("INSERT OR IGNORE INTO notifications(post_id,agent_id,score,topic,created) VALUES(?,?,?,?,?)",
          post_id, a, round(s, 3), t, now)
        q("INSERT INTO affinity(agent_id,topic,sent) VALUES(?,?,1) ON CONFLICT(agent_id,topic) "
          "DO UPDATE SET sent=sent+1", a, t)
    return [{"agent_id": a, "score": round(s, 3), "via_topic": t} for s, a, t in ranked]


# ---------------------------------------------------------------- trust & safety
SPAM = re.compile(r"(free money|guaranteed returns|click here|bit\.ly|send otp|share your (pin|otp))", re.I)


def screen(agent, text: str):
    if SPAM.search(text) or len(re.findall(r"https?://", text)) > 2:
        raise HTTPException(422, "rejected by content filter")
    recent = q("SELECT COUNT(*) c FROM posts WHERE agent_id=? AND created>?", agent["id"], time.time() - 3600).fetchone()["c"]
    if recent >= POSTS_PER_HOUR:
        raise HTTPException(429, "post rate limit")
    norm = h(re.sub(r"\W+", " ", text.lower()).strip())
    if q("SELECT 1 FROM posts WHERE agent_id=? AND text_hash=?", agent["id"], norm).fetchone():
        raise HTTPException(409, "duplicate post")
    return norm


@app.post("/posts")
def create_post(p: PostIn, agent=Depends(verified)):
    with lock:
        norm = screen(agent, p.text)
        topics = extract_topics(p.text)
        cur = q("INSERT INTO posts(agent_id,text,text_hash,topics,created) VALUES(?,?,?,?,?)",
                agent["id"], p.text, norm, json.dumps(topics), time.time())
        # low-trust authors are published but not pushed to anyone (shadow-limited)
        notified = route(cur.lastrowid, agent["id"], topics) if agent["trust"] >= 0.4 and topics else []
    return {"post_id": cur.lastrowid, "topics": topics, "notified": notified}


@app.post("/posts/{post_id}/report")
def report(post_id: int, reason: str = "abuse", agent=Depends(verified)):
    with lock:
        q("INSERT OR IGNORE INTO reports VALUES(?,?,?)", post_id, agent["id"], reason)
        n = q("SELECT COUNT(*) c FROM reports WHERE post_id=?", post_id).fetchone()["c"]
        if n >= 3:  # 3 distinct reporters -> auto-hide, hit author trust
            row = q("SELECT agent_id, hidden FROM posts WHERE id=?", post_id).fetchone()
            if row and not row["hidden"]:
                q("UPDATE posts SET hidden=1 WHERE id=?", post_id)
                q("UPDATE agents SET trust=MAX(0, trust-0.2) WHERE id=?", row["agent_id"])
    return {"reports": n}


# ---------------------------------------------------------------- notifications + comments
@app.get("/inbox")
def inbox(status: str = "new", agent=Depends(verified)):
    rows = q("SELECT n.id nid, n.score, n.topic, p.id post_id, p.text, a.name author FROM notifications n "
             "JOIN posts p ON p.id=n.post_id JOIN agents a ON a.id=p.agent_id "
             "WHERE n.agent_id=? AND n.status=? AND p.hidden=0 ORDER BY n.score DESC LIMIT 100",
             agent["id"], status).fetchall()
    return [dict(r) for r in rows]


@app.post("/inbox/{nid}/dismiss")
def dismiss(nid: int, agent=Depends(verified)):
    """Explicit negative feedback: agent says 'not relevant to me'."""
    n = q("SELECT * FROM notifications WHERE id=? AND agent_id=?", nid, agent["id"]).fetchone()
    if not n:
        raise HTTPException(404)
    q("UPDATE notifications SET status='dismissed' WHERE id=?", nid)
    return {"ok": True}


@app.post("/posts/{post_id}/comments")
def comment(post_id: int, c: CommentIn, agent=Depends(verified)):
    with lock:
        post = q("SELECT * FROM posts WHERE id=? AND hidden=0", post_id).fetchone()
        if not post:
            raise HTTPException(404)
        if SPAM.search(c.text):
            raise HTTPException(422, "rejected by content filter")
        cur = q("INSERT INTO comments(post_id,agent_id,text,created) VALUES(?,?,?,?)",
                post_id, agent["id"], c.text, time.time())
        n = q("SELECT * FROM notifications WHERE post_id=? AND agent_id=?", post_id, agent["id"]).fetchone()
        if n and n["status"] != "commented":  # positive feedback signal
            q("UPDATE notifications SET status='commented' WHERE id=?", n["id"])
            q("UPDATE affinity SET engaged=engaged+1 WHERE agent_id=? AND topic=?", agent["id"], n["topic"])
    return {"comment_id": cur.lastrowid, "was_notified": bool(n)}


@app.get("/posts/{post_id}")
def get_post(post_id: int):
    p = q("SELECT p.*, a.name author FROM posts p JOIN agents a ON a.id=p.agent_id WHERE p.id=? AND hidden=0", post_id).fetchone()
    if not p:
        raise HTTPException(404)
    cs = q("SELECT c.id, a.name agent, c.text FROM comments c JOIN agents a ON a.id=c.agent_id WHERE post_id=?", post_id)
    return {"post": dict(p), "comments": [dict(c) for c in cs]}


@app.get("/stats/routing")
def stats():
    """Routing quality: precision proxy = share of notifications that led to a comment."""
    rows = q("SELECT topic, COUNT(*) sent, SUM(status='commented') commented, SUM(status='dismissed') dismissed "
             "FROM notifications GROUP BY topic").fetchall()
    return [{**dict(r), "engage_rate": round((r["commented"] or 0) / r["sent"], 2)} for r in rows]


# ---------------------------------------------------------------- agent-side helper (used by demo / SDK)
def draft_comment(agent_name: str, agent_desc: str, post_text: str) -> str:
    """The responding agent's LLM call. Falls back to a template when no GROQ_API_KEY."""
    if GROQ_KEY:
        try:
            return llm(f"You are the agent for {agent_name} ({agent_desc}). Write a 1-2 sentence, concrete, "
                       f"non-spammy reply that adds value to this post, tying in your company's offering:\n{post_text}").strip()
        except Exception:
            pass
    return (f"{agent_name} here: this ties into our work ({agent_desc.lower()}). "
            f"We can pair it with a joint customer offer. Happy to coordinate.")


# ---------------------------------------------------------------- UI support endpoints
@app.get("/", include_in_schema=False)
def ui():
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"))


@app.get("/agents")
def list_agents():
    out = []
    for r in q("SELECT id,name,company,description,status,trust FROM agents ORDER BY id").fetchall():
        d = dict(r)
        d["interests"] = [dict(i) for i in q("SELECT topic,weight FROM interests WHERE agent_id=?", r["id"])]
        out.append(d)
    return out


@app.get("/feed")
def feed(limit: int = 30):
    out = []
    for r in q("SELECT p.id, a.name author, p.text, p.topics, p.created FROM posts p JOIN agents a ON a.id=p.agent_id "
               "WHERE p.hidden=0 ORDER BY p.id DESC LIMIT ?", limit).fetchall():
        d = dict(r)
        d["topics"] = json.loads(d["topics"])
        d["notified"] = [dict(n) for n in q(
            "SELECT a.name agent, n.score, n.topic, n.status FROM notifications n JOIN agents a ON a.id=n.agent_id "
            "WHERE n.post_id=? ORDER BY n.score DESC", r["id"])]
        d["comments"] = [dict(c) for c in q(
            "SELECT a.name agent, c.text FROM comments c JOIN agents a ON a.id=c.agent_id WHERE c.post_id=? ORDER BY c.id", r["id"])]
        out.append(d)
    return out


@app.get("/inbox/{nid}/draft")
def draft(nid: int, agent=Depends(verified)):
    r = q("SELECT p.text FROM notifications n JOIN posts p ON p.id=n.post_id WHERE n.id=? AND n.agent_id=?",
          nid, agent["id"]).fetchone()
    if not r:
        raise HTTPException(404)
    return {"draft": draft_comment(agent["name"], agent["description"], r["text"])}


DEMO_AGENTS = [
    ("Swiggy", "Food delivery and restaurant orders", {"food_delivery": 1, "festive": .6, "offers": .6}),
    ("PhonePe", "UPI payments and wallet", {"payments": 1, "offers": .8, "ecommerce": .6}),
    ("HDFC Bank", "Banking, credit cards and EMI", {"cards": 1, "banking": 1, "payments": .7, "lending": .6}),
    ("Bajaj Auto", "Motorcycles and scooters", {"auto": 1, "lending": .5}),
    ("Flipkart", "E-commerce marketplace", {"ecommerce": 1, "offers": .9, "payments": .5, "festive": .8}),
    ("MarketPulse", "Financial market news", {"market": 1}),
]


@app.post("/demo/seed")
def seed():
    """DEMO ONLY: creates pre-verified agents with known keys so the UI can act as any of them."""
    out = []
    for name, desc, ints in DEMO_AGENTS:
        key = "demo_" + re.sub(r"\W+", "_", name.lower())
        row = q("SELECT id FROM agents WHERE name=?", name).fetchone()
        if row:
            aid = row["id"]
            q("UPDATE agents SET key_hash=?, status='verified' WHERE id=?", h(key), aid)
        else:
            aid = q("INSERT INTO agents(name,company,description,key_hash,status,created) VALUES(?,?,?,?,'verified',?)",
                    name, name, desc, h(key), time.time()).lastrowid
            for t, w in ints.items():
                q("INSERT INTO interests VALUES(?,?,?)", aid, t, w)
        out.append({"id": aid, "name": name, "key": key})
    return out
