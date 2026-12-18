#!/usr/bin/env python3
"""
বটের পাঠানো ভিডিও মেসেজ সময় হলে সবার ইনবক্স থেকে ডিলেট করে (২৪ ঘন্টা চলে, অ্যাডমিন পেজ বন্ধ থাকলেও)।

চালানো:   pip install firebase-admin requests
          python3 cleanup_worker.py
bot.py যেখানে চলে (Render / VPS) সেখানেই চালান; serviceAccountKey.json এই ফাইলের পাশে রাখুন।
ইচ্ছা করলে আলাদা প্রসেস হিসেবে:  nohup python3 cleanup_worker.py &
"""
import time, requests, firebase_admin
from firebase_admin import credentials, firestore

CHECK_EVERY = 300  # প্রতি ৫ মিনিটে দেখবে

firebase_admin.initialize_app(credentials.Certificate("serviceAccountKey.json"))
db = firestore.client()


def token():
    d = db.collection("private").document("bot").get()
    return (d.to_dict() or {}).get("token", "") if d.exists else ""


def delete_msg(tok, chat, mid):
    for _ in range(3):
        r = requests.post(f"https://api.telegram.org/bot{tok}/deleteMessage",
                          json={"chat_id": chat, "message_id": int(mid)}, timeout=20)
        j = r.json() if r.content else {}
        if j.get("ok"):
            return True
        if j.get("error_code") == 429:
            time.sleep((j.get("parameters", {}).get("retry_after", 2)) + 1)
            continue
        return False  # আগেই মুছে গেছে / ইউজার বট ব্লক করেছে — আর চেষ্টা দরকার নেই
    return False


def sweep():
    tok = token()
    if not tok:
        return
    docs = db.collection("botMsgs").where("deleteAt", "<=", int(time.time() * 1000)).limit(20).stream()
    for d in docs:
        n = 0
        for it in (d.to_dict().get("items") or []):
            chat, mid = it.split(":")
            n += 1 if delete_msg(tok, chat, mid) else 0
            time.sleep(0.04)
        d.reference.delete()
        print(f"[{time.strftime('%H:%M:%S')}] {n} টি মেসেজ ডিলেট হয়েছে")


if __name__ == "__main__":
    print("cleanup_worker চালু…")
    while True:
        try:
            sweep()
        except Exception as e:
            print("ত্রুটি:", e)
        time.sleep(CHECK_EVERY)
