#!/usr/bin/env python3
"""Publish the next queued Osho Vigyan carousel to Instagram.

Runs inside GitHub Actions. Uses the Instagram API with Instagram Login
(graph.instagram.com). Images are fetched by Instagram from this public repo.

Env:
  IG_TOKEN     long-lived Instagram user token (repo secret, used the first time)
  TOKEN_KEY    any long password (repo secret), encrypts the rotated token in state/token.enc
  GITHUB_REPOSITORY, GITHUB_SHA  set by Actions
  DRY_RUN=1    check everything and build containers, but do not publish
  FORCE=1      post even if config.json has enabled=false (manual test run)
"""
import json, os, subprocess, sys, time, urllib.parse, urllib.request, urllib.error, datetime as dt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = json.load(open(os.path.join(ROOT, "config.json")))
VER = CFG.get("api_version", "v23.0")
API = "https://graph.instagram.com/" + VER          # Instagram-login tokens (IGAA...)
FB_API = "https://graph.facebook.com/" + VER        # system-user / Facebook tokens (EAA...)
STATE = os.path.join(ROOT, "state", "posted.json")
TOKEN_ENC = os.path.join(ROOT, "state", "token.enc")
TOKEN_META = os.path.join(ROOT, "state", "token_meta.json")
DRY = os.environ.get("DRY_RUN") == "1"
FORCE = os.environ.get("FORCE") == "1"


def log(*a):
    print(*a, flush=True)


def call(method, url, params):
    data = urllib.parse.urlencode(params).encode()
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode())
    else:
        req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise RuntimeError(f"{method} {url.split('?')[0]} -> {e.code}: {body}")


def ssl_crypt(mode, text):
    key = os.environ.get("TOKEN_KEY", "")
    if not key:
        return None
    args = ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-a", "-A", "-pass", "env:TOKEN_KEY"]
    if mode == "d":
        args.insert(2, "-d")
    r = subprocess.run(args, input=text.encode(), capture_output=True)
    return r.stdout.decode().strip() if r.returncode == 0 else None


def get_token():
    cands = []
    if os.path.exists(TOKEN_ENC):
        t = ssl_crypt("d", open(TOKEN_ENC).read().strip())
        if t:
            cands.append(("rotated", t))
    if os.environ.get("IG_TOKEN"):
        cands.append(("secret", os.environ["IG_TOKEN"].strip()))
    global API
    for name, t in cands:
        try:
            if t.startswith("EAA"):
                uid = str(CFG["ig_user_id"])
                me = call("GET", f"{FB_API}/{uid}", {"fields": "username", "access_token": t})
                me["user_id"] = uid
                API = FB_API
            else:
                me = call("GET", API + "/me", {"fields": "user_id,username", "access_token": t})
            log(f"Token OK ({name}) for @{me.get('username')}")
            return t, me
        except Exception as e:
            log(f"Token '{name}' rejected: {e}")
    sys.exit("No working Instagram token. Generate a new one and update the IG_TOKEN secret.")


def maybe_refresh(token):
    """Instagram long-lived tokens last 60 days. Refresh weekly, keep it encrypted in the repo."""
    if token.startswith("EAA"):
        return  # system-user tokens never expire
    if not os.environ.get("TOKEN_KEY"):
        log("TOKEN_KEY not set, skipping token refresh")
        return
    meta = json.load(open(TOKEN_META)) if os.path.exists(TOKEN_META) else {}
    last = meta.get("refreshed_at")
    if last and (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.datetime.fromisoformat(last)).days < 7:
        return
    try:
        r = call("GET", "https://graph.instagram.com/refresh_access_token",
                 {"grant_type": "ig_refresh_token", "access_token": token})
    except Exception as e:
        log(f"Token refresh failed (will retry next run): {e}")
        return
    enc = ssl_crypt("e", r["access_token"])
    if not enc:
        log("Could not encrypt refreshed token")
        return
    open(TOKEN_ENC, "w").write(enc + "\n")
    json.dump({"refreshed_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
               "expires_in_days": round(r.get("expires_in", 0) / 86400)}, open(TOKEN_META, "w"), indent=1)
    log("Token refreshed, valid for another", round(r.get("expires_in", 0) / 86400), "days")


def next_post(state):
    done = {p["no"] for p in state["posted"]}
    qdir = os.path.join(ROOT, "queue")
    nums = sorted(int(d) for d in os.listdir(qdir) if d.isdigit())
    todo = [n for n in nums if n not in done]
    return (todo[0] if todo else None), len(todo)


def wait_ready(cid, what):
    for _ in range(30):
        s = call("GET", f"{API}/{cid}", {"fields": "status_code,status", "access_token": TOKEN})
        code = s.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"{what} container {cid} failed: {s}")
        time.sleep(5)
    raise RuntimeError(f"{what} container {cid} not ready after 150s")


def main():
    run()
    write_wait()


def write_wait():
    """If today's post is still due later this evening, tell the workflow how long to wait.

    GitHub starts scheduled runs at random, often only 2 or 3 times a day, and rarely right
    after 7 PM IST. So a run that lands earlier in the day stays alive and posts at 7 PM itself
    (see the "Stay for the evening post" step in post.yml)."""
    if DRY or FORCE or not CFG.get("enabled"):
        return
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    now = dt.datetime.now(ist)
    state = json.load(open(STATE))
    if next_post(state)[0] is None:
        return
    if now.date() in posted_days(state, ist):
        return
    hh, mm = map(int, CFG.get("post_after_ist", "19:00").split(":"))
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if now < target:
        open(os.path.join(ROOT, "WAIT_SECONDS"), "w").write(str(int((target - now).total_seconds()) + 20))


def posted_days(state, ist):
    def day_of(p):
        if p.get("for_date"):
            return dt.date.fromisoformat(p["for_date"])
        return dt.datetime.fromisoformat(p["posted_at"].rstrip("Z")).replace(tzinfo=dt.timezone.utc).astimezone(ist).date()
    return {day_of(p) for p in state["posted"] if p.get("posted_at") or p.get("for_date")}


def run():
    global TOKEN
    if not CFG.get("enabled") and not FORCE and not DRY:
        log("Autopost is paused (config.json enabled=false). Nothing to do.")
        return
    start = CFG.get("start_date")
    if start and not FORCE and not DRY and dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date().isoformat() < start:
        log(f"Daily posting starts on {start}. Nothing to do today.")
        return
    state = json.load(open(STATE))
    # One post per India day. Normal post: first run from post_after_ist (default 19:00 IST).
    # Catch-up: if yesterday got no post (GitHub sometimes skips or delays runs by many
    # hours), the next run at any hour posts it, recorded as yesterday's post, so tonight's
    # post still goes out on time. A dispatch in "auto" mode follows the same rule.
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    now = dt.datetime.now(ist)
    posted = posted_days(state, ist)
    today, yday = now.date(), now.date() - dt.timedelta(days=1)
    # catchup_from: days before this date are never caught up (e.g. days the queue was empty).
    first = max(CFG.get("start_date", ""), CFG.get("catchup_from", ""))
    yday_due = first <= yday.isoformat() and yday not in posted
    after = CFG.get("post_after_ist", "19:00")
    if yday_due:
        for_date = yday
        open(os.path.join(ROOT, "MISSED_DAY"), "w").write(yday.isoformat())
        log(f"No post yet for {yday} IST, posting it now as a catch-up.")
    elif today not in posted and now.strftime("%H:%M") >= after:
        for_date = today
    elif FORCE or DRY:
        for_date = today
    else:
        log(f"It is {now:%H:%M} IST on {today}. " + ("Already posted today." if today in posted
            else f"Posting starts at {after} IST.") + " Nothing to do.")
        return
    n, left = next_post(state)
    if n is None:
        log("Queue is empty. Nothing posted.")
        open(os.path.join(ROOT, "QUEUE_EMPTY"), "w").write("1")
        return
    TOKEN, me = get_token()
    maybe_refresh(TOKEN)
    uid = me["user_id"]
    d = f"queue/{n:03d}"
    post = json.load(open(os.path.join(ROOT, d, "post.json")))
    base = f"https://raw.githubusercontent.com/{os.environ['GITHUB_REPOSITORY']}/{os.environ.get('POST_SHA') or os.environ.get('GITHUB_SHA','main')}/{d}"
    imgs = sorted(f for f in os.listdir(os.path.join(ROOT, d)) if f.endswith(".jpg"))
    assert 2 <= len(imgs) <= 10, f"carousel needs 2-10 images, found {len(imgs)}"
    log(f"Post {n:03d}: {post['title']} ({len(imgs)} slides), {left} left in queue")

    children = []
    for i, f in enumerate(imgs):
        p = {"image_url": f"{base}/{f}", "is_carousel_item": "true", "access_token": TOKEN}
        alts = post.get("alt_text") or []
        if i < len(alts):
            p["alt_text"] = alts[i]
        try:
            c = call("POST", f"{API}/{uid}/media", p)
        except RuntimeError as e:
            if "alt_text" in p and "alt_text" in str(e):
                log("alt_text not accepted, retrying slide without it")
                p.pop("alt_text")
                c = call("POST", f"{API}/{uid}/media", p)
            else:
                raise
        children.append(c["id"])
        log(f"  slide {i+1} container {c['id']}")
    for c in children:
        wait_ready(c, "slide")
    car = call("POST", f"{API}/{uid}/media", {"media_type": "CAROUSEL", "children": ",".join(children),
                                               "caption": post["caption"], "access_token": TOKEN})
    wait_ready(car["id"], "carousel")
    if DRY:
        log("DRY RUN: carousel container built and ready, not published.")
        return
    pub = call("POST", f"{API}/{uid}/media_publish", {"creation_id": car["id"], "access_token": TOKEN})
    mid = pub["id"]
    link = ""
    try:
        link = call("GET", f"{API}/{mid}", {"fields": "permalink", "access_token": TOKEN}).get("permalink", "")
    except Exception:
        pass
    state["posted"].append({"no": n, "media_id": mid, "permalink": link,
                            "posted_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds") + "Z",
                            "for_date": for_date.isoformat()})
    json.dump(state, open(STATE, "w"), indent=1)
    log(f"PUBLISHED post {n:03d}: {link or mid}")
    if left - 1 <= CFG.get("warn_when_left", 3):
        open(os.path.join(ROOT, "QUEUE_LOW"), "w").write(str(left - 1))


if __name__ == "__main__":
    main()
