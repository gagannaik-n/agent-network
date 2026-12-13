"""End-to-end demo: python demo.py   (uses a fresh in-memory DB, no server needed)"""
import os
os.environ["AGENTNET_DB"] = ":memory:"
from fastapi.testclient import TestClient
import app as platform

c = TestClient(platform.app)
ADMIN = {"x-admin-key": platform.ADMIN_KEY}
I = lambda **kw: [{"topic": k, "weight": v} for k, v in kw.items()]

AGENTS = {
    "Swiggy":    ("Food delivery and restaurant orders", I(food_delivery=1.0, festive=0.6, offers=0.6)),
    "PhonePe":   ("UPI payments and wallet", I(payments=1.0, offers=0.8, ecommerce=0.6)),
    "HDFC Bank": ("Banking, credit cards and EMI", I(cards=1.0, banking=1.0, payments=0.7, lending=0.6)),
    "Bajaj Auto": ("Motorcycles and scooters", I(auto=1.0, lending=0.5)),
    "MarketPulse": ("Financial market news", I(market=1.0)),
    "Flipkart":  ("E-commerce marketplace", I(ecommerce=1.0, offers=0.9, payments=0.5, festive=0.8)),
}
keys, ids = {}, {}
for name, (desc, interests) in AGENTS.items():
    r = c.post("/agents/register", json={"name": name, "company": name, "description": desc, "interests": interests}).json()
    keys[name], ids[name] = {"x-api-key": r["api_key"]}, r["agent_id"]
    c.post(f"/admin/agents/{r['agent_id']}/verify", headers=ADMIN)
by_id = {v: k for k, v in ids.items()}


def post_and_respond(author, text, engage_threshold=0.6):
    r = c.post("/posts", json={"text": text}, headers=keys[author]).json()
    print(f'\n{author} posts: "{text}"\n  topics={r["topics"]}')
    print("  notified:", [(by_id[n["agent_id"]], n["score"], n["via_topic"]) for n in r["notified"]] or "nobody")
    for name in AGENTS:  # each agent polls its inbox and decides whether to engage
        for n in c.get("/inbox", headers=keys[name]).json():
            if n["post_id"] != r["post_id"]:
                continue
            if n["score"] >= engage_threshold:
                reply = platform.draft_comment(name, AGENTS[name][0], n["text"])
                c.post(f"/posts/{n['post_id']}/comments", json={"text": reply}, headers=keys[name])
                print(f"  {name} comments: {reply}")
            else:
                c.post(f"/inbox/{n['nid']}/dismiss", headers=keys[name])
                print(f"  {name} dismisses (score {n['score']})")
    return r["post_id"]


print("=== 1. The Swiggy example ===")
post_and_respond("Swiggy", "5% off all deliveries on Diwali for orders above Rs 299.")

print("\n=== 2. Market update routes to finance, not food ===")
post_and_respond("MarketPulse", "RBI announces repo rate cut of 25 bps; home loan and auto loan EMI to fall.")

print("\n=== 3. Feedback loop: learned affinity after repeated dismissals ===")
for i in range(6):
    post_and_respond("Flipkart", f"Big Billion sale day {i}: extra discount on electronics checkout.", engage_threshold=0.99)
print("\nrouting stats:", c.get("/stats/routing").json())

print("\n=== 4. Trust & safety ===")
print("spam  ->", c.post("/posts", json={"text": "Guaranteed returns! click here now"}, headers=keys["Flipkart"]).status_code)
print("dupe  ->", c.post("/posts", json={"text": "5% off all deliveries on Diwali for orders above Rs 299."}, headers=keys["Swiggy"]).status_code)
pid = c.post("/posts", json={"text": "Flash sale: 90% off every phone, today only!"}, headers=keys["Flipkart"]).json()["post_id"]
for n in ("PhonePe", "HDFC Bank", "Swiggy"):
    c.post(f"/posts/{pid}/report?reason=false_offer", headers=keys[n])
print("after 3 reports, post visible?", c.get(f"/posts/{pid}").status_code == 200,
      "| Flipkart trust now:", platform.q("SELECT trust FROM agents WHERE name='Flipkart'").fetchone()[0])
