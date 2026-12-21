#!/usr/bin/env python3
"""
tech_bot.py — Tech BD Income ফুল টেলিগ্রাম বট (২৪ ঘন্টা চলে, অ্যাডমিন পেজ বন্ধ থাকলেও)
bot.py ও video_worker.py দুটোর জায়গায় শুধু এই একটা ফাইল চালান।

কী কী করে
  • Withdraw অনুরোধ এলে চ্যানেলে (Approve/Reject বাটন সহ) + ইউজারের ইনবক্সে মেসেজ
  • চ্যানেলের বাটন বা অ্যাডমিন প্যানেল থেকে Approve/Reject হলে ইউজারকে জানায়, চ্যানেলের মেসেজ আপডেট করে,
    Payment Proofs (payoutsFeed + proof চ্যানেল) তৈরি করে
  • /start, রেফার বোনাস (লিংক দিয়ে নতুন কেউ এলে), Telegram লিংক যাচাই, মেসেজ/কল পিং
  • লিডারবোর্ড অটো-আপডেট (প্রতি ১৫ মিনিটে)
  • নতুন ভিডিওর নোটিফিকেশন (ছবি + টাইটেল + ২টি বাটন) সবার ইনবক্সে, আর ১২ ঘন্টা পর ডিলেট

চালানো:  pip install firebase-admin requests
         python3 tech_bot.py          (serviceAccountKey.json এই ফাইলের পাশে থাকবে)
"""
import os, re, time, hmac, hashlib, socket, threading, json, traceback, base64, signal
from http.server import BaseHTTPRequestHandler, HTTPServer
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import parse_qsl
import requests
import firebase_admin
from firebase_admin import credentials, firestore

KEY_FILE = "serviceAccountKey.json"
VERSION = "2.5"
HOWTO_URL = "https://t.imem.me/mmjhbvj/16?inv=yzNCuOaeVLmp9QWj"  # "ভিডিও দেখার নিয়ম" বাটনের লিংক (Settings এ howtoUrl থাকলে সেটা)


def load_credentials():
    """Firebase কী নেওয়ার ক্রম: ১) Render Environment ভ্যারিয়েবল FIREBASE_SERVICE_ACCOUNT (পুরো JSON, বা base64)
    ২) Render Secret File (/etc/secrets/serviceAccountKey.json) ৩) এই ফোল্ডারের serviceAccountKey.json"""
    raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if raw:
        if not raw.startswith("{"):
            raw = base64.b64decode(raw).decode("utf-8")
        info = json.loads(raw)
        if "\\n" in info.get("private_key", ""):
            info["private_key"] = info["private_key"].replace("\\n", "\n")
        print("🔑 Firebase কী: Environment ভ্যারিয়েবল থেকে (project: %s)" % info.get("project_id"), flush=True)
        return credentials.Certificate(info)
    for path in ("/etc/secrets/serviceAccountKey.json", KEY_FILE):
        if os.path.exists(path):
            print("🔑 Firebase কী: ফাইল থেকে (%s)" % path, flush=True)
            return credentials.Certificate(path)
    raise SystemExit("❌ Firebase কী পাওয়া যায়নি — Render এ FIREBASE_SERVICE_ACCOUNT ভ্যারিয়েবল দিন")


firebase_admin.initialize_app(load_credentials())
db = firestore.client()
POOL = ThreadPoolExecutor(max_workers=6)

CFG = {"token": "", "chan": "-1004408557794", "uname": "", "proof": ""}
ADM = {"t": 0, "ids": set()}
STOP = threading.Event()


# ───────────────────────────── সাধারণ সহায়ক ─────────────────────────────
def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def esc(s):
    return str(s if s is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def bdt(n):
    try:
        n = float(n or 0)
    except Exception:
        n = 0.0
    return "BDT=%.2f(💸)" % n


def now_ms():
    return int(time.time() * 1000)


def ts_ms(v):
    if v is None:
        return 0
    if hasattr(v, "timestamp"):
        return int(v.timestamp() * 1000)
    try:
        return int(v)
    except Exception:
        return 0


def load_cfg():
    d = db.collection("private").document("bot").get()
    c = d.to_dict() if d.exists else {}
    CFG["token"] = c.get("token", "") or ""
    CFG["chan"] = str(c.get("channelId") or CFG["chan"])
    CFG["uname"] = str(c.get("botUsername") or CFG["uname"]).lstrip("@")
    CFG["proof"] = str(c.get("proofChannel") or "")
    return c


def settings():
    return db.collection("settings").document("app").get().to_dict() or {}


def tg(method, payload=None, retries=3):
    """(ok, result|error_dict). 429 হলে নিজে অপেক্ষা করে আবার চেষ্টা করে।"""
    for _ in range(retries):
        try:
            r = requests.post("https://api.telegram.org/bot%s/%s" % (CFG["token"], method),
                              json=payload or {}, timeout=40)
            j = r.json() if r.content else {}
        except Exception as e:
            return False, {"error_code": 0, "description": str(e)}
        if j.get("ok"):
            return True, j["result"]
        if j.get("error_code") == 429:
            time.sleep((j.get("parameters") or {}).get("retry_after", 2) + 1)
            continue
        return False, j
    return False, {"error_code": 429, "description": "rate limited"}


def tg_try(method, payload):
    ok, res = tg(method, payload)
    if not ok:
        log("⚠", method, res.get("description"))
        return None
    return res


def tg_of(uid):
    d = db.collection("tgLinks").document(str(uid)).get()
    return d.to_dict() if d.exists else None


def tg_dm(uid, link, payload):
    ok, res = tg("sendMessage", dict(payload, chat_id=link["tgId"]))
    if not ok:
        log("❌ DM যায়নি", link.get("name") or link.get("tgName") or link.get("tgId"), res.get("description"))
        if res.get("error_code") in (400, 403):
            db.collection("tgLinks").document(str(uid)).set({"started": False}, merge=True)
    return ok


def app_kb(st, text="🚀 Open App"):
    u = str(st.get("appUrl") or "")
    return {"reply_markup": {"inline_keyboard": [[{"text": text, "web_app": {"url": u}}]]}} if u.startswith("https://") else {}


def claim(ref, field):
    @firestore.transactional
    def run(tx):
        d = ref.get(transaction=tx)
        if not d.exists or (d.to_dict() or {}).get(field):
            return False
        tx.update(ref, {field: True})
        return True
    return run(db.transaction())


def is_chan_admin(uid):
    if time.time() - ADM["t"] > 300:
        ok, res = tg("getChatAdministrators", {"chat_id": CFG["chan"]})
        if not ok:
            raise RuntimeError(res.get("description"))
        ADM["t"], ADM["ids"] = time.time(), {m["user"]["id"] for m in res}
    return uid in ADM["ids"]


# ───────────────────────────── ব্যালেন্স / পেআউট ─────────────────────────────
def user_bal(uid, exclude_id=None):
    earn = spend = 0.0
    for c in ("taskDone", "adViews", "bonuses", "promoUse", "gameWins"):
        try:
            for d in db.collection(c).where("uid", "==", uid).stream():
                earn += float(d.to_dict().get("reward") or 0)
        except Exception:
            pass
    for c in ("refBonuses", "adjustments"):
        for d in db.collection(c).where("uid", "==", uid).stream():
            earn += float(d.to_dict().get("amount") or 0)
    for d in db.collection("withdrawals").where("uid", "==", uid).stream():
        x = d.to_dict()
        if d.id != exclude_id and x.get("status") != "rejected":
            spend += float(x.get("amount") or 0)
    return round((earn - spend) * 100) / 100


def mask_name(n):
    n = str(n or "").strip()
    return "User" if not n else (n[0] + "***" + n[-1] if len(n) > 2 else n[0] + "***")


def mask_acct(a):
    a = re.sub(r"\s+", "", str(a or ""))
    return a[:3] + "****" + a[-3:] if len(a) >= 8 else ("****" + a[-2:] if len(a) >= 3 else "****")


def publish_payout(wid, w):
    d = {"name": mask_name(w.get("name")), "acct": mask_acct(w.get("address")), "method": str(w.get("method") or ""),
         "amount": float(w.get("amount") or 0), "ref": str(wid)[:6].upper(), "txid": str(w.get("txid") or "").strip()[:40],
         "ts": w.get("reviewedAt") or w.get("ts") or firestore.SERVER_TIMESTAMP}
    ref = db.collection("payoutsFeed").document(wid)

    @firestore.transactional
    def run(tx):
        ex = ref.get(transaction=tx)
        if ex.exists:
            upd = {"acct": d["acct"], "ref": d["ref"], "method": d["method"]}
            if d["txid"]:
                upd["txid"] = d["txid"]
            tx.set(ref, upd, merge=True)
            return False
        tx.set(ref, d)
        return True
    if not run(db.transaction()):
        return False
    try:
        db.collection("settings").document("payStats").set(
            {"totalAmount": firestore.Increment(d["amount"]), "count": firestore.Increment(1),
             "last": firestore.SERVER_TIMESTAMP}, merge=True)
    except Exception:
        pass
    if CFG["proof"]:
        ms = ts_ms(d["ts"]) or now_ms()
        try:
            from zoneinfo import ZoneInfo
            when = datetime.fromtimestamp(ms / 1000, ZoneInfo("Asia/Dhaka")).strftime("%d %b %Y, %H:%M")
        except Exception:
            when = datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%d %b %Y, %H:%M UTC")
        tg_try("sendMessage", {"chat_id": CFG["proof"], "parse_mode": "HTML", "disable_web_page_preview": True,
               "text": "✅ <b>Payment Sent</b>\n👤 %s\n🏦 %s • %s\n💰 <b>BDT %.2f</b>\n🕒 %s (BST)\n🧾 Ref #%s%s" % (
                   esc(d["name"]), esc(d["method"]), esc(d["acct"]), d["amount"], when, d["ref"],
                   (" • Txn: <code>%s</code>" % esc(d["txid"])) if d["txid"] else "")})
    return True


# ───────────────────────────── Withdraw ─────────────────────────────
def handle_withdraw(snap):
    w, ref = snap.to_dict() or {}, snap.reference
    if w.get("status") == "pending" and not w.get("tgSent"):
        if not claim(ref, "tgSent"):
            return
        bal = user_bal(w.get("uid"), snap.id)
        flagged = float(w.get("amount") or 0) > bal + 0.005
        l = tg_of(w.get("uid"))
        if not l:
            log("ℹ ইউজারের Telegram যুক্ত নেই, ইনবক্সে মেসেজ যাবে না:", w.get("name") or w.get("uid"))
        text = ("💸 <b>New Withdraw Request</b>\n\n👤 %s%s\n🆔 <code>%s</code>\n💰 Amount: <b>%s</b>\n🏦 Method: <b>%s</b>\n"
                "📮 Address: <code>%s</code>\n📊 Verified balance (আগে): %s") % (
            esc(w.get("name") or "User"), (" (@%s)" % esc(l["tgName"])) if l and l.get("tgName") else "",
            esc(w.get("uid")), bdt(w.get("amount")), esc(w.get("method")), esc(w.get("address")), bdt(bal))
        if flagged:
            text += "\n\n⚠️ <b>WARNING:</b> চাওয়া পরিমাণ যাচাইকৃত ব্যালেন্সের চেয়ে বেশি!"
        sent = tg_try("sendMessage", {"chat_id": CFG["chan"], "text": text, "parse_mode": "HTML", "reply_markup": {
            "inline_keyboard": [[{"text": "✅ Approve", "callback_data": "wd:a:" + snap.id},
                                 {"text": "❌ Reject", "callback_data": "wd:r:" + snap.id}]]}})
        ref.update({"verifiedBalance": bal, "flagged": flagged, "chText": text, "chMsgId": sent["message_id"] if sent else None})
        if l:
            tg_dm(w.get("uid"), l, {"parse_mode": "HTML", "text": "⏳ <b>আপনার Withdraw অনুরোধ জমা হয়েছে</b>\n\n💰 %s\n🏦 %s — <code>%s</code>\n\nঅ্যাডমিন যাচাই করে শীঘ্রই জানাবে।" % (
                bdt(w.get("amount")), esc(w.get("method")), esc(w.get("address")))})
        log("💸 Withdraw", bdt(w.get("amount")), "—", w.get("name") or w.get("uid"))
    if w.get("status") in ("approved", "rejected") and not w.get("tgDone"):
        if not claim(ref, "tgDone"):
            return
        ok = w["status"] == "approved"
        l = tg_of(w.get("uid"))
        if l:
            if ok:
                msg = "✅ <b>Withdraw Approved!</b>\n\n💰 %s\n🏦 %s — <code>%s</code>\n\nপেমেন্ট পাঠানো হয়েছে। ধন্যবাদ!" % (
                    bdt(w.get("amount")), esc(w.get("method")), esc(w.get("address")))
            else:
                msg = "❌ <b>Withdraw Rejected</b>\n\n💰 %s\n%s\nটাকা আপনার ব্যালেন্সে ফেরত এসেছে।" % (
                    bdt(w.get("amount")), ("📝 কারণ: %s\n" % esc(w["note"])) if w.get("note") else "")
            tg_dm(w.get("uid"), l, {"parse_mode": "HTML", "text": msg})
        if ok:
            try:
                publish_payout(snap.id, w)
            except Exception as e:
                log("payout ত্রুটি:", e)
        fresh = ref.get().to_dict() or {}
        if fresh.get("chMsgId") and fresh.get("chText"):
            tg_try("editMessageText", {"chat_id": CFG["chan"], "message_id": fresh["chMsgId"], "parse_mode": "HTML",
                   "text": fresh["chText"] + "\n\n%s %s" % ("✅ <b>APPROVED</b>" if ok else "❌ <b>REJECTED</b>", esc(fresh.get("reviewedVia") or "(admin panel)")),
                   "reply_markup": {"inline_keyboard": []}})
        log("✅" if ok else "❌", "Withdraw", w["status"], "—", w.get("name") or w.get("uid"))


def on_callback(q):
    p = str(q.get("data") or "").split(":")
    if p[0] != "wd" or len(p) < 3 or p[1] not in ("a", "r"):
        return tg_try("answerCallbackQuery", {"callback_query_id": q["id"]})
    try:
        ok = is_chan_admin(q["from"]["id"])
    except Exception as e:
        log("⚠ admins:", e)
        ok = False
    if not ok:
        return tg_try("answerCallbackQuery", {"callback_query_id": q["id"], "text": "⛔ আপনি অ্যাডমিন নন", "show_alert": True})
    ref, status = db.collection("withdrawals").document(p[2]), ("approved" if p[1] == "a" else "rejected")
    by = "telegram:" + ("@" + q["from"]["username"] if q["from"].get("username") else str(q["from"]["id"]))

    @firestore.transactional
    def run(tx):
        d = ref.get(transaction=tx)
        if not d.exists or (d.to_dict() or {}).get("status") != "pending":
            return "done"
        tx.update(ref, {"status": status, "reviewedAt": firestore.SERVER_TIMESTAMP, "reviewedVia": by,
                        "note": "Rejected by admin" if status == "rejected" else ""})
        return "ok"
    res = run(db.transaction())
    tg_try("answerCallbackQuery", {"callback_query_id": q["id"],
           "text": ("✅ Approved" if status == "approved" else "❌ Rejected") if res == "ok" else "ইতিমধ্যে প্রসেস হয়েছে"})


# ───────────────────────────── /start, রেফার ─────────────────────────────
def on_message(m):
    chat, frm = m.get("chat") or {}, m.get("from") or {}
    if chat.get("type") != "private" or not frm or frm.get("is_bot"):
        return
    tg_id, text = str(frm["id"]), str(m.get("text") or "")
    name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x)
    ref = db.collection("botUsers").document(tg_id)
    existed = ref.get().exists
    data = {"name": name, "username": frm.get("username") or "", "active": True, "lastStart": firestore.SERVER_TIMESTAMP}
    if not existed:
        data["joinedAt"] = firestore.SERVER_TIMESTAMP
    ref.set(data, merge=True)
    try:
        for d in db.collection("tgLinks").where("tgId", "==", tg_id).stream():
            d.reference.set({"started": True}, merge=True)
    except Exception:
        pass
    if not re.match(r"^/start", text, re.I):
        return tg_try("sendMessage", {"chat_id": chat["id"], "text": "অ্যাপ খুলতে নিচের মেনু বাটন ব্যবহার করুন। 👇"})
    st = settings()
    parts = text.split()
    payload = (parts[1] if len(parts) > 1 else "").strip()
    if payload.startswith("video_"):
        return send_video_card(chat["id"], payload[6:], st)
    if not existed and re.match(r"^[A-Za-z0-9]{10,40}$", payload) and float(st.get("refReward") or 0) > 0:
        try:
            ru = db.collection("users").document(payload).get()
            own = list(db.collection("tgLinks").where("tgId", "==", tg_id).stream())
            done = db.collection("refBonuses").document(tg_id).get()
            if ru.exists and not (ru.to_dict() or {}).get("banned") and not done.exists and not any(d.id == payload for d in own):
                db.collection("refBonuses").document(tg_id).set(
                    {"uid": payload, "amount": float(st["refReward"]), "tgId": tg_id, "name": name, "ts": firestore.SERVER_TIMESTAMP})
                log("🎁 Refer:", name or tg_id, "→", payload[:8], st["refReward"])
                rl = tg_of(payload)
                if rl:
                    tg_dm(payload, rl, {"parse_mode": "HTML", "text": "🎉 <b>নতুন রেফার!</b>\n%s আপনার লিংক দিয়ে যোগ দিয়েছে।\n➕ %s আপনার ব্যালেন্সে যোগ হয়েছে।" % (
                        esc(name or "একজন বন্ধু"), bdt(st["refReward"]))})
        except Exception as e:
            log("⚠ referral:", e)
    tg_try("sendMessage", dict({"chat_id": chat["id"], "parse_mode": "HTML",
                                "text": "👋 স্বাগতম, <b>%s</b>!\n\nTech BD Income এ কাজ করে ইনকাম করুন। শুরু করতে অ্যাপ খুলুন।" % esc(frm.get("first_name") or "বন্ধু")},
                               **app_kb(st)))


# ───────────────────────────── পিং / Telegram লিংক ─────────────────────────────
def handle_ping(snap):
    p = snap.to_dict() or {}
    if now_ms() - ts_ms(p.get("ts")) > 90000:
        return snap.reference.delete()
    l = tg_of(p.get("to"))
    if l and l.get("started"):
        label = {"msg": "💬 নতুন মেসেজ এসেছে", "call": "📞 অডিও কল আসছে", "vcall": "🎥 ভিডিও কল আসছে"}.get(p.get("kind"), "🔔 নতুন নোটিফিকেশন")
        tg_try("sendMessage", dict({"chat_id": l["tgId"], "parse_mode": "HTML",
                                    "text": "%s\n\n👤 %s থেকে।\nএখনই অ্যাপ খুলুন।" % (label, esc(p.get("fromName") or "একজন ইউজার"))}, **app_kb(settings())))
    snap.reference.delete()


def verify_init(init_data):
    items = dict(parse_qsl(str(init_data or ""), keep_blank_values=True))
    h = items.pop("hash", None)
    if not h:
        return None
    s = "\n".join("%s=%s" % (k, items[k]) for k in sorted(items))
    secret = hmac.new(b"WebAppData", CFG["token"].encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, s.encode(), hashlib.sha256).hexdigest()
    if calc != h or time.time() - float(items.get("auth_date") or 0) > 7 * 86400:
        return None
    try:
        return json.loads(items.get("user") or "")
    except Exception:
        return None


def handle_link_req(snap):
    uid, u = snap.id, verify_init((snap.to_dict() or {}).get("initData"))
    if u and u.get("id"):
        tg_id = str(u["id"])
        started = tg("sendChatAction", {"chat_id": tg_id, "action": "typing"})[0]
        b = db.batch()
        for d in db.collection("tgLinks").where("tgId", "==", tg_id).stream():
            if d.id != uid:
                b.delete(d.reference)
        photo = str(u.get("photo_url") or "")
        b.set(db.collection("tgLinks").document(uid), {
            "tgId": tg_id, "tgName": u.get("username") or "", "name": " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x),
            "photo": photo if photo.startswith("https://") else "", "started": started, "ts": firestore.SERVER_TIMESTAMP}, merge=True)
        b.commit()
        log("🔗 Telegram linked:", u.get("first_name"), tg_id, "✅" if started else "(বটে START লাগবে)")
    else:
        log("⚠ Telegram যাচাই ব্যর্থ")
    snap.reference.delete()


# ───────────────────────────── লিডারবোর্ড ─────────────────────────────
LB_REWARD = (("taskDone", "reward"), ("adViews", "reward"), ("bonuses", "reward"), ("promoUse", "reward"),
             ("gameWins", "reward"), ("refBonuses", "amount"), ("adjustments", "amount"))


def lb_balances_agg(uids):
    """প্রতি ইউজারের ব্যালেন্স Firestore এর sum() দিয়ে — পুরো ডাটা না পড়ে (খরচ অনেক কম)।"""
    def one(uid):
        tot = 0.0
        for c, f in LB_REWARD:
            v = db.collection(c).where("uid", "==", uid).sum(f, alias="s").get()[0][0].value
            tot += float(v or 0)
        w = db.collection("withdrawals")
        all_w = w.where("uid", "==", uid).sum("amount", alias="s").get()[0][0].value
        rej = w.where("uid", "==", uid).where("status", "==", "rejected").sum("amount", alias="s").get()[0][0].value
        return uid, tot - (float(all_w or 0) - float(rej or 0))
    with ThreadPoolExecutor(max_workers=8) as ex:
        return dict(ex.map(one, uids))


def lb_balances_scan():
    bal = {}

    def rows_of(c):
        return [d.to_dict() or {} for d in db.collection(c).stream()]

    def add(lst, f):
        for x in lst:
            if x.get("uid"):
                bal[x["uid"]] = bal.get(x["uid"], 0) + float(x.get(f) or 0)
    for c, f in LB_REWARD:
        try:
            add(rows_of(c), f)
        except Exception as e:
            if is_quota(e):
                raise
    for w in rows_of("withdrawals"):
        if w.get("uid") and w.get("status") != "rejected":
            bal[w["uid"]] = bal.get(w["uid"], 0) - float(w.get("amount") or 0)
    return bal


def publish_leaderboard():
    users = [dict(d.to_dict() or {}, id=d.id) for d in db.collection("users").stream()]
    bal, mode = None, "scan"
    try:  # কোন উপায়ে কম রিড লাগবে সেটা সংখ্যা গুনে ঠিক করে (count() খুব সস্তা)
        total = sum(db.collection(c).count().get()[0][0].value for c, _ in LB_REWARD + (("withdrawals", ""),))
        if len(users) * 9 < total:
            bal, mode = lb_balances_agg([u["id"] for u in users]), "sum"
    except Exception as e:
        if is_quota(e):
            raise
        log("ℹ sum() ব্যবহার করা গেল না, পুরো স্ক্যানে যাচ্ছি:", str(e)[:100])
    if bal is None:
        bal = lb_balances_scan()
    rows = []
    for u in users:
        if u.get("banned"):
            continue
        v = round(bal.get(u["id"], 0) * 100) / 100
        if v > 0:
            ph = str(u.get("photo") or "")
            rows.append({"name": u.get("name") or "Member", "amount": v, "k": str(u["id"])[-6:],
                         "p": ph if re.match(r"^https://[^\s\"'<>]{3,300}$", ph) else ""})
    rows.sort(key=lambda r: -r["amount"])
    db.collection("leaderboard").document("top").set({"rows": rows[:50], "total": len(rows), "ts": firestore.SERVER_TIMESTAMP})
    log("🏆 Leaderboard: %d জন (%s)" % (len(rows), "কম-রিড sum()" if mode == "sum" else "স্ক্যান"))


# ───────────────────────────── ভিডিও নোটিফিকেশন + অটো-ডিলেট ─────────────────────────────
def video_recipients():
    ids = set()
    for d in db.collection("botUsers").stream():
        if (d.to_dict() or {}).get("active") is not False:
            ids.add(d.id)
    for d in db.collection("tgLinks").stream():
        t = (d.to_dict() or {}).get("tgId")
        if t:
            ids.add(str(t))
    return sorted(ids)


def video_markup(vid, st, howto=None):
    """ভিডিও কার্ডের বাটন: ১) Watch Full Video (অ্যাপে ওই ভিডিও) ২) ভিডিও দেখার নিয়ম"""
    app_url = str(st.get("appUrl") or "")
    if app_url.startswith("https://"):
        first = {"text": "🎥 Watch Full Video", "web_app": {"url": "%s%svideo=%s" % (app_url, "&" if "?" in app_url else "?", vid)}}
    elif CFG["uname"]:
        first = {"text": "🎥 Watch Full Video", "url": "https://t.me/%s?startapp=video_%s" % (CFG["uname"], vid)}
    else:
        first = None
    link = howto or st.get("howtoUrl") or HOWTO_URL
    return {"inline_keyboard": ([[first]] if first else []) + [[{"text": "💡 ভিডিও দেখার নিয়ম", "url": link}]]}


def send_video_card(chat_id, raw_id, st):
    """শেয়ার করা লিংক (t.me/বট?start=video_ID) খুললে ওই ভিডিওর কার্ড (ছবি + টাইটেল + বাটন) পাঠায়।"""
    vid = re.sub(r"[^A-Za-z0-9_-]", "", raw_id)[:60]
    doc = None
    for cand in (vid, "-" + vid):
        d = db.collection("vipVideos").document(cand).get()
        if d.exists:
            doc, vid = d.to_dict() or {}, cand
            break
    if not doc or doc.get("active") is False:
        return tg_try("sendMessage", dict({"chat_id": chat_id, "text": "😔 ভিডিওটি আর পাওয়া যাচ্ছে না। অ্যাপ খুলে অন্য ভিডিও দেখুন।"}, **app_kb(st)))
    name, markup = str(doc.get("name") or "Video"), video_markup(vid.lstrip("-"), st)
    ok, res = tg("sendPhoto", {"chat_id": chat_id, "photo": doc.get("image_url", ""), "caption": "<b>%s</b>" % esc(name),
                               "parse_mode": "HTML", "reply_markup": markup})
    if not ok:
        tg_try("sendMessage", {"chat_id": chat_id, "text": "🎬 " + name, "reply_markup": markup})


def process_video_job(snap):
    ref, job = snap.reference, snap.to_dict() or {}
    st, vid, name = settings(), job.get("vid", ""), job.get("name", "")
    markup, caption = video_markup(vid, st, job.get("howto")), "<b>%s</b>" % esc(name)
    ids = video_recipients()
    ref.update({"status": "sending", "total": len(ids), "sent": 0, "failed": 0})
    delete_at = now_ms() + int(float(job.get("ttlHours") or 12) * 3600 * 1000)
    sent = failed = 0
    items = []
    for n, uid in enumerate(ids, 1):
        ok, res = tg("sendPhoto", {"chat_id": uid, "photo": job.get("image_url", ""), "caption": caption, "parse_mode": "HTML", "reply_markup": markup})
        if not ok and res.get("error_code") not in (403, 429):
            ok, res = tg("sendMessage", {"chat_id": uid, "text": "🎬 " + name, "reply_markup": markup})
        if ok:
            sent += 1
            items.append("%s:%s" % (uid, res["message_id"]))
        else:
            failed += 1
            if res.get("error_code") == 403:
                db.collection("botUsers").document(uid).set({"active": False}, merge=True)
        if n % 25 == 0:
            ref.update({"sent": sent, "failed": failed})
        time.sleep(0.05)
    for i in range(0, len(items), 400):
        db.collection("botMsgs").add({"deleteAt": delete_at, "videoId": vid, "items": items[i:i + 400]})
    ref.update({"status": "done", "sent": sent, "failed": failed, "total": len(ids)})
    db.collection("broadcasts").add({"text": "🎬 " + name, "target": "all", "kind": "video", "sent": sent, "failed": failed,
                                     "by": "python-bot", "ts": firestore.SERVER_TIMESTAMP})
    log("🎬 '%s' → পাঠানো %d, ব্যর্থ %d" % (name, sent, failed))


def run_video_job(ref):
    @firestore.transactional
    def take(tx):
        d = ref.get(transaction=tx)
        if not d.exists or (d.to_dict() or {}).get("status") != "queued":
            return False
        tx.update(ref, {"status": "sending"})
        return True
    if take(db.transaction()):
        process_video_job(ref.get())


def claim_video_job():
    for s in db.collection("videoJobs").where("status", "==", "queued").limit(5).stream():
        @firestore.transactional
        def take(tx, r):
            if (r.get(transaction=tx).to_dict() or {}).get("status") != "queued":
                return False
            tx.update(r, {"status": "sending"})
            return True
        if take(db.transaction(), s.reference):
            return s
    return None


def sweep_deletes():
    for d in db.collection("botMsgs").where("deleteAt", "<=", now_ms()).limit(20).stream():
        done = 0
        for it in (d.to_dict().get("items") or []):
            chat, mid = it.split(":")
            done += 1 if tg("deleteMessage", {"chat_id": chat, "message_id": int(mid)})[0] else 0
            time.sleep(0.04)
        d.reference.delete()
        log("🧹 %d টি মেসেজ ডিলেট হয়েছে" % done)


def video_loop():
    """ডিলেট-সুইপ ১০ মিনিটে একবার (খালি কোয়েরির খরচ ১ রিড)। ভিডিও কাজ এখন লিসেনারে — পোলিং নেই।"""
    while not STOP.is_set():
        try:
            sweep_deletes()
        except Exception as e:
            if is_quota(e):
                quota_pause("sweep", e)
                continue
            log("sweep ত্রুটি:", str(e)[:120])
        STOP.wait(600)


# ───────────────────────────── heartbeat / লিডারবোর্ড লুপ ─────────────────────────────
def heartbeat_loop():
    host = socket.gethostname()
    while not STOP.is_set():
        try:
            db.collection("private").document("botStatus").set(
                {"ts": firestore.SERVER_TIMESTAMP, "state": "running", "engine": "bot.py", "version": VERSION, "host": host}, merge=True)
        except Exception as e:
            log("heartbeat ত্রুটি:", str(e)[:120])
        STOP.wait(45)


LB_EVERY = 3 * 3600  # কত সেকেন্ড পরপর লিডারবোর্ড (পুরো ডাটা পড়তে হয় তাই বেশি খরচ)


def leaderboard_loop():
    while not STOP.is_set():
        wait = LB_EVERY
        try:
            last = ts_ms((db.collection("leaderboard").document("top").get().to_dict() or {}).get("ts"))
            age = (now_ms() - last) / 1000 if last else 1e9
            if age >= LB_EVERY - 60:  # রিস্টার্টে অকারণে আবার হিসাব করে না
                publish_leaderboard()
            else:
                wait = LB_EVERY - age
        except Exception as e:
            if is_quota(e):
                quota_pause("leaderboard", e)
                continue
            log("leaderboard ত্রুটি:", str(e)[:120])
        STOP.wait(max(wait, 60))


LIKES_EVERY = 900  # সেকেন্ড (লাইক-সংখ্যা বদলালে তবেই নতুন করে গোনে)
LIKES_ON = False     # অ্যাপে লাইক বন্ধ থাকলে False (রিড বাঁচে)। লাইক আবার চালু করলে True করুন


def publish_like_counts(last_total):
    """ভিডিওর লাইক সংখ্যা এক ডকুমেন্টে (settings/vipLikes) — অ্যাপ পুরো লাইক-কালেকশন না পড়ে এটাই পড়ে।"""
    total = db.collection("vipVideoLikes").count().get()[0][0].value  # খুব সস্তা
    if total == last_total:
        return total
    counts = {}
    for v in db.collection("vipVideos").stream():
        n = db.collection("vipVideoLikes").where("videoId", "==", v.id).count().get()[0][0].value
        if n:
            counts[v.id] = n
    db.collection("settings").document("vipLikes").set({"counts": counts, "total": total, "ts": firestore.SERVER_TIMESTAMP})
    log("❤️ ভিডিও লাইক কাউন্ট আপডেট: %d টি ভিডিও, মোট %d লাইক" % (len(counts), total))
    return total


def likes_loop():
    if not LIKES_ON:
        return
    last = None
    while not STOP.is_set():
        try:
            last = publish_like_counts(last)
        except Exception as e:
            if is_quota(e):
                quota_pause("likes", e)
                continue
            log("likes ত্রুটি:", str(e)[:120])
        STOP.wait(LIKES_EVERY)


# ───────────────────────────── ভিডিও তালিকা → GitHub Pages এর videos.json ─────────────────────────────
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GH_REPO = os.environ.get("GITHUB_REPO", "").strip()          # যেমন: myname/myapp  (যেখানে index.html আছে)
GH_BRANCH = os.environ.get("GITHUB_BRANCH", "main").strip()
GH_DIR = os.environ.get("GITHUB_DIR", "").strip().strip("/")  # index.html যে ফোল্ডারে (রুটে হলে খালি)
GH_FILE = (GH_DIR + "/" if GH_DIR else "") + "videos.json"
VJ = {"data": {}, "sig": {}, "fast": False, "slow": False, "last": 0.0, "ready": False}
VJ_LOCK = threading.Lock()
VJ_FAST_GAP = 120    # নতুন/বদলানো ভিডিও: সর্বোচ্চ ২ মিনিটে একবার কমিট (GitHub Pages এর বিল্ড সীমার জন্য)
VJ_SLOW_GAP = 1800   # শুধু view_count বদলালে: ৩০ মিনিটে একবার


def vj_clean(v):
    out = {}
    for k, x in v.items():
        if k == "download_link":   # লিংক প্রকাশ্য ফাইলে যাবে না; অ্যাপ ভিডিও খোলার সময় আলাদা এনে নেয়
            continue
        out[k] = ts_ms(x) if hasattr(x, "timestamp") else x
    return out


def vj_payload():
    with VJ_LOCK:
        items = [dict(vj_clean(d), id=i) for i, d in VJ["data"].items() if d.get("active") is not False]
    items.sort(key=lambda x: -(ts_ms(x.get("ts")) or 0))
    return json.dumps({"v": items}, ensure_ascii=False, separators=(",", ":"), default=str, sort_keys=True), len(items)


def gh_headers():
    return {"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


def vj_push(text, n):
    url = "https://api.github.com/repos/%s/contents/%s" % (GH_REPO, GH_FILE)
    for attempt in range(2):
        sha, existing = None, None
        r = requests.get(url, headers=gh_headers(), params={"ref": GH_BRANCH}, timeout=30)
        if r.status_code == 200:
            j = r.json()
            sha = j.get("sha")
            try:
                existing = base64.b64decode(j.get("content", "")).decode("utf-8")
            except Exception:
                existing = None
        elif r.status_code != 404:
            raise RuntimeError("GitHub GET %s: %s" % (r.status_code, r.text[:150]))
        if existing == text:
            return False  # কোনো বদল নেই — অকারণে কমিট করে না
        body = {"message": "videos.json update (%d videos)" % n, "branch": GH_BRANCH,
                "content": base64.b64encode(text.encode("utf-8")).decode()}
        if sha:
            body["sha"] = sha
        r = requests.put(url, headers=gh_headers(), json=body, timeout=60)
        if r.status_code in (200, 201):
            return True
        if r.status_code in (409, 422) and attempt == 0:
            continue
        raise RuntimeError("GitHub PUT %s: %s" % (r.status_code, r.text[:200]))
    return False


def on_videos(_s, changes, _t):
    with VJ_LOCK:
        for c in changes:
            i = c.document.id
            if c.type.name == "REMOVED":
                VJ["data"].pop(i, None)
                VJ["sig"].pop(i, None)
                VJ["fast"] = True
                continue
            d = c.document.to_dict() or {}
            sig = json.dumps({k: (ts_ms(x) if hasattr(x, "timestamp") else x) for k, x in d.items() if k != "view_count"},
                             sort_keys=True, default=str)
            if VJ["sig"].get(i) != sig:
                VJ["fast"] = True
            elif VJ["data"].get(i, {}).get("view_count") != d.get("view_count"):
                VJ["slow"] = True
            VJ["data"][i], VJ["sig"][i] = d, sig
        if not VJ["ready"]:
            VJ["ready"], VJ["fast"] = True, True   # শুরুতে একবার মিলিয়ে নেয়


def videos_json_loop():
    if not (GH_TOKEN and GH_REPO):
        log("ℹ GITHUB_TOKEN / GITHUB_REPO দেওয়া নেই — ভিডিও তালিকা Firestore থেকেই যাবে (খরচ বেশি)")
        return
    log("📦 videos.json → GitHub:", GH_REPO, "/", GH_FILE, "(%s)" % GH_BRANCH)
    while not STOP.is_set():
        try:
            with VJ_LOCK:
                now = time.time()
                go = VJ["ready"] and ((VJ["fast"] and now - VJ["last"] >= VJ_FAST_GAP) or (VJ["slow"] and now - VJ["last"] >= VJ_SLOW_GAP))
                if go:
                    VJ["fast"] = VJ["slow"] = False
                    VJ["last"] = now
            if go:
                text, n = vj_payload()
                if vj_push(text, n):
                    log("📦 videos.json আপডেট হয়েছে (%d টি ভিডিও)" % n)
        except Exception as e:
            log("⚠ videos.json ত্রুটি:", str(e)[:160])
            with VJ_LOCK:
                VJ["fast"], VJ["last"] = True, time.time() + 300   # ৫ মিনিট পরে আবার চেষ্টা
        STOP.wait(10)


# ───────────────────────────── Firestore listeners ─────────────────────────────
def is_quota(e):
    t = str(e)
    return "Quota exceeded" in t or "ResourceExhausted" in t or "429" in t and "uota" in t


def quota_pause(where, e):
    """Firebase এর দৈনিক সীমা শেষ হলে বারবার চেষ্টা না করে ১৫ মিনিট থামে (নইলে সীমা আরও আটকে থাকে)।"""
    log("⏸ Firebase কোটা শেষ (%s) — ১৫ মিনিট অপেক্ষা" % where)
    STOP.wait(900)


def safe(fn):
    def run(*a):
        try:
            fn(*a)
        except Exception as e:
            log("❌", fn.__name__, ("Firebase কোটা শেষ" if is_quota(e) else traceback.format_exc().splitlines()[-1]))
    return run


def start_listeners():
    def on_wd(_s, changes, _t):
        for c in changes:
            if c.type.name != "REMOVED":
                POOL.submit(safe(handle_withdraw), c.document)

    def on_pings(_s, changes, _t):
        for c in changes:
            if c.type.name == "ADDED":
                POOL.submit(safe(handle_ping), c.document)

    def on_link(_s, changes, _t):
        for c in changes:
            if c.type.name != "REMOVED":
                POOL.submit(safe(handle_link_req), c.document)
    def on_video_jobs(_s, changes, _t):
        for c in changes:
            if c.type.name != "REMOVED" and (c.document.to_dict() or {}).get("status") == "queued":
                POOL.submit(safe(run_video_job), c.document.reference)
    extra = [db.collection("vipVideos").on_snapshot(on_videos)] if (GH_TOKEN and GH_REPO) else []
    return extra + [
        db.collection("videoJobs").where("status", "==", "queued").on_snapshot(on_video_jobs),
        db.collection("withdrawals").order_by("ts", direction=firestore.Query.DESCENDING).limit(150).on_snapshot(on_wd),
        db.collection("pings").on_snapshot(on_pings),
        db.collection("tgReq").on_snapshot(on_link),
    ]


# ───────────────────────────── Render: পোর্ট ও বন্ধ হওয়ার সংকেত ─────────────────────────────
def start_health_server():
    """Render এর Web Service পোর্ট খোঁজে। PORT থাকলে ছোট একটা সার্ভার খুলে "ok" উত্তর দেয় (UptimeRobot দিয়েও পিং করা যায়)।"""
    port = int(os.environ.get("PORT", "0") or 0)
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    threading.Thread(target=lambda: HTTPServer(("0.0.0.0", port), H).serve_forever(), daemon=True).start()
    log("🌐 পোর্ট %d খোলা (Render এর জন্য)" % port)


def on_sigterm(*_):
    """নতুন ডিপ্লয়ের সময় Render পুরনো বটকে বন্ধ করতে বলে; দ্রুত বেরিয়ে গেলে নতুনটা '409 অন্য কোথাও বট চলছে' পায় না।"""
    STOP.set()
    try:
        db.collection("private").document("botStatus").set({"state": "stopped"}, merge=True)
    except Exception:
        pass
    os._exit(0)


# ───────────────────────────── মূল লুপ (getUpdates) ─────────────────────────────
def poll_loop():
    off_ref = db.collection("private").document("pyOffset")
    off = int((off_ref.get().to_dict() or {}).get("off", 0)) if off_ref.get().exists else 0
    back = 1
    while not STOP.is_set():
        ok, res = tg("getUpdates", {"offset": off, "timeout": 25, "allowed_updates": ["message", "callback_query"]}, retries=1)
        if not ok:
            code = res.get("error_code")
            if code == 401:
                log("❌ Bot Token ভুল — Settings এ ঠিক করুন")
                STOP.wait(60)
            elif code == 409:
                log("⚠ অন্য কোথাও (অ্যাডমিন পেজ/অন্য সার্ভার) বট চলছে — ২০ সেকেন্ড পরে আবার")
                STOP.wait(20)
            else:
                back = min(back * 2, 30)
                STOP.wait(back)
            continue
        back = 1
        for u in res:
            off = u["update_id"] + 1
            try:
                if u.get("message"):
                    on_message(u["message"])
                elif u.get("callback_query"):
                    on_callback(u["callback_query"])
            except Exception:
                log("❌ update:", traceback.format_exc().splitlines()[-1])
        if res:
            off_ref.set({"off": off})


if __name__ == "__main__":
    start_health_server()
    signal.signal(signal.SIGTERM, on_sigterm)
    c = load_cfg()
    if not CFG["token"]:
        raise SystemExit("❌ Bot Token নেই — অ্যাডমিন প্যানেল → Settings → Telegram Bot এ দিন")
    ok, me = tg("getMe")
    if not ok:
        raise SystemExit("❌ Token কাজ করছে না: %s" % me.get("description"))
    log("✅ বট চালু: @%s (v%s)" % (me["username"], VERSION))
    tg("deleteWebhook", {"drop_pending_updates": False})
    # অ্যাডমিন পেজকে জানানো: বট এখন পাইথনে চলছে, পেজ যেন নিজের বট না চালায়
    db.collection("private").document("bot").set({"pyMode": True}, merge=True)
    for fn in (heartbeat_loop, leaderboard_loop, video_loop, likes_loop, videos_json_loop):
        threading.Thread(target=fn, daemon=True).start()
    listeners = start_listeners()
    try:
        poll_loop()
    except KeyboardInterrupt:
        pass
    finally:
        STOP.set()
        for l in listeners:
            try:
                l.unsubscribe()
            except Exception:
                pass
        try:
            db.collection("private").document("botStatus").set({"state": "stopped"}, merge=True)
        except Exception:
            pass
