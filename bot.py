#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""فحص بوتات — paste a Telegram bot link, get a fact card.

Stdlib only. Long-poll worker (GitHub Actions, same pattern as the Ehalaty bot).
State lives in data/state.json in the repo, written through the GitHub contents API.
"""
import base64
import gzip
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_API = "https://api.telegram.org/bot%s/" % TG_TOKEN
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/122.0 Safari/537.36")
STATE_PATH = os.environ.get("STATE_PATH", "data/state.json")
STATE_FILE = os.environ.get("STATE_FILE", "")
RUN_MINUTES = int(os.environ.get("RUN_MINUTES", "350"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", str(RUN_MINUTES * 60)))
CLAIM_TTL = int(os.environ.get("CLAIM_TTL", "90"))
WAIT_MAX = int(os.environ.get("WAIT_MAX", "420"))
UNLOCK_INVITES = 3
CARD_TTL = 600
DEX = "https://api.dexscreener.com"
TONAPI = "https://tonapi.io"


def now():
    return int(time.time())


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http(url, data=None, headers=None, timeout=20, method=None):
    h = {"User-Agent": UA, "Accept": "application/json, text/html;q=0.9,*/*;q=0.8"}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h,
                                 method=method or ("POST" if body is not None else "GET"))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding", "") == "gzip":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")


def http_json(url, data=None, headers=None, timeout=20, method=None):
    try:
        return json.loads(http(url, data=data, headers=headers, timeout=timeout,
                               method=method))
    except Exception as e:  # noqa: BLE001 - a failed lookup is "no data", never a crash
        log("lookup failed %s: %s" % (url.split("?")[0], e))
        return None


def tg(method, **params):
    if not TG_TOKEN:
        return None
    try:
        return http_json(TG_API + method, data=params, timeout=40)
    except Exception as e:  # noqa: BLE001
        log("telegram %s failed: %s" % (method, e))
        return None


def send(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = kb
    r = tg("sendMessage", **p)
    if r and not r.get("ok") and "parse entities" in (r.get("description") or ""):
        # never lose a card to one bad tag: resend as plain text
        log("html rejected (%s); resending as plain text" % r.get("description"))
        p2 = dict(p)
        p2.pop("parse_mode", None)
        p2["text"] = re.sub(r"<[^>]+>", "", text)
        r = tg("sendMessage", **p2)
    return r


class Store(object):
    """State in a PRIVATE repo (GitHub contents API) or a local file for tests.

    Never the public bot repo: data/state.json there would expose every user.
    """

    def __init__(self):
        self.repo = os.environ.get("STATE_REPO", "") or os.environ.get("GITHUB_REPOSITORY", "")
        self.token = os.environ.get("STATE_TOKEN", "") or os.environ.get("GITHUB_TOKEN", "")
        self.path = os.environ.get("STATE_REPO_PATH", "state.json") if os.environ.get("STATE_REPO") \
            else os.environ.get("STATE_PATH", "data/state.json")
        self.sha = None

    def _headers(self):
        return {"Authorization": "Bearer %s" % self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    def load(self):
        if STATE_FILE:
            try:
                with open(STATE_FILE) as f:
                    return json.load(f)
            except Exception:  # noqa: BLE001
                return {}
        if not (self.repo and self.token):
            return {}
        j = http_json("https://api.github.com/repos/%s/contents/%s"
                      % (self.repo, self.path), headers=self._headers())
        if not j or "content" not in j:
            return {}
        self.sha = j.get("sha")
        try:
            return json.loads(base64.b64decode(j["content"]).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def save_cas(self, state):
        """Write only if the file is unchanged since our last load.

        Used to take the worker claim: if another run wrote first, this returns False
        and the caller must exit without dispatching, so the chain cannot fork.
        """
        if STATE_FILE:
            return self.save(state)
        if not (self.repo and self.token):
            return False
        payload = {"message": "state", "branch": "main",
                   "content": base64.b64encode(
                       json.dumps(state, ensure_ascii=False).encode("utf-8")).decode("ascii")}
        if self.sha:
            payload["sha"] = self.sha
        j = http_json("https://api.github.com/repos/%s/contents/%s"
                      % (self.repo, self.path), data=payload,
                      headers=self._headers(), timeout=25, method="PUT")
        if j and j.get("content"):
            self.sha = j["content"].get("sha") or j.get("sha")
            return True
        return False

    def save(self, state, retry=True):
        if STATE_FILE:
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(state, f, ensure_ascii=False)
            os.replace(tmp, STATE_FILE)
            return True
        if not (self.repo and self.token):
            return False
        payload = {"message": "state", "branch": "main",
                   "content": base64.b64encode(
                       json.dumps(state, ensure_ascii=False).encode("utf-8")).decode("ascii")}
        if self.sha:
            payload["sha"] = self.sha
        try:
            j = http_json("https://api.github.com/repos/%s/contents/%s"
                          % (self.repo, self.path), data=payload,
                          headers=self._headers(), timeout=25, method="PUT")
            if j and j.get("content"):
                self.sha = j["content"].get("sha") or j.get("sha")
                return True
        except Exception as e:  # noqa: BLE001
            log("state save failed: %s" % e)
        if retry:
            j = http_json("https://api.github.com/repos/%s/contents/%s"
                          % (self.repo, self.path), headers=self._headers())
            if j and j.get("sha"):
                self.sha = j["sha"]
                return self.save(state, retry=False)
        return False


TAG_RE = re.compile(r"<[^>]+>")
URL_RE = re.compile(r"https?://[^\s<>\"']+")
MENTION_RE = re.compile(r"(?<![\w/])@([A-Za-z0-9_]{4,32})\b")


def _strip_tags(fragment):
    txt = re.sub(r"(?i)<br\s*/?>", "\n", fragment)
    txt = TAG_RE.sub("", txt)
    txt = (txt.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
              .replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " "))
    return txt.strip()


def _clean_link(href):
    href = href.strip()
    if href.startswith("//"):
        href = "https:" + href
    if href.startswith("tg://resolve?domain="):
        dom = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("domain", [""])[0]
        href = "https://t.me/" + dom
    return href.rstrip(").,;")


def fetch_preview(username):
    """Public t.me preview page -> facts. No login, nothing private."""
    url = "https://t.me/%s" % username
    try:
        page = http(url, timeout=15)
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": "not_found" if e.code == 404 else "http_%d" % e.code}
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "unreachable"}

    m_title = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    title = _strip_tags(m_title.group(1)) if m_title else ""
    m_extra = re.search(r'<div class="tgme_page_extra">(.*?)</div>', page, re.S)
    extra = _strip_tags(m_extra.group(1)) if m_extra else ""
    m_desc = re.search(r'<div class="tgme_page_description[^"]*">(.*?)</div>', page, re.S)
    desc_html = m_desc.group(1) if m_desc else ""
    m_img = re.search(r'<meta property="og:image" content="([^"]*)"', page)

    if "tgme_page_title" not in page and not extra:
        return {"ok": False, "error": "not_found"}

    links = []
    for href in re.findall(r'href="([^"]+)"', desc_html):
        if "telegram.org" in href or href.startswith("/"):
            continue
        links.append(_clean_link(href))
    text = _strip_tags(desc_html)
    for u in URL_RE.findall(text):
        links.append(_clean_link(u))
    for m in MENTION_RE.findall(text):
        links.append("https://t.me/" + m)
    seen, clean = set(), []
    for l in links:
        key = l.lower()
        if key not in seen and len(l) > 4:
            seen.add(key)
            clean.append(l)

    kind, members = "unknown", None
    low = extra.lower()
    if extra.startswith("@"):
        kind = "bot"
    elif "subscriber" in low:
        kind = "channel"
        mm = re.search(r"([\d\s,]+)\s*subscriber", low)
        if mm:
            members = mm.group(1).replace(" ", "").replace(",", "")
    elif "member" in low:
        kind = "group"
        mm = re.search(r"([\d\s,]+)\s*member", low)
        if mm:
            members = mm.group(1).replace(" ", "").replace(",", "")

    return {"ok": True, "username": username, "title": title, "extra": extra,
            "kind": kind, "members": members, "description": text,
            "links": clean[:12], "photo": (m_img.group(1) if m_img else "")}


TON_ADDR_RE = re.compile(r"\b(EQ[A-Za-z0-9_-]{46}|UQ[A-Za-z0-9_-]{46}|0:[0-9a-fA-F]{64})\b")
EVM_ADDR_RE = re.compile(r"\b(0x[0-9a-fA-F]{40})\b")
DOLLAR_TICKER_RE = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,11})\b")
GECKO = "https://api.geckoterminal.com/api/v2"


def _num(x):
    try:
        return float(x)
    except Exception:  # noqa: BLE001
        return None


def tonapi_jetton(address):
    return http_json("%s/v2/jettons/%s" % (TONAPI, urllib.parse.quote(address)), timeout=18)


def dex_pairs(url):
    j = http_json(url, timeout=18)
    if not j:
        return []
    pairs = j.get("pairs") if isinstance(j, dict) else j
    return [p for p in (pairs or []) if isinstance(p, dict)]


def _pair_facts(p):
    return {"chain": p.get("chainId", ""), "symbol": (p.get("baseToken") or {}).get("symbol", ""),
            "name": (p.get("baseToken") or {}).get("name", ""),
            "address": (p.get("baseToken") or {}).get("address", ""),
            "price_usd": _num(p.get("priceUsd")),
            "liquidity": _num((p.get("liquidity") or {}).get("usd")),
            "fdv": _num(p.get("fdv")), "mcap": _num(p.get("marketCap")),
            "vol24": _num((p.get("volume") or {}).get("h24")),
            "created": p.get("pairCreatedAt"), "url": p.get("url", "")}


def _best_pair(pairs):
    facts = [_pair_facts(p) for p in pairs]
    if not facts:
        return None
    facts.sort(key=lambda f: (f.get("liquidity") or 0), reverse=True)
    return facts[0]


def _iso_ms(iso):
    try:
        return int(time.mktime(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")) * 1000) - \
            int(time.timezone * 1000)
    except Exception:  # noqa: BLE001
        return None


def gecko_pools(query):
    url = "%s/search/pools?query=%s&network=ton" % (GECKO, urllib.parse.quote(query))
    j = http_json(url, timeout=18)
    if not j:  # free tier throttles; one retry, then fall back to dexscreener
        time.sleep(2)
        j = http_json(url, timeout=18)
    return [p for p in ((j or {}).get("data") or []) if isinstance(p, dict)]


def _gecko_facts(pool):
    a = pool.get("attributes") or {}
    rel = ((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}
    tid = rel.get("id") or ""
    addr = tid.split("_", 1)[1] if "_" in tid else ""
    name = a.get("name") or ""
    return {"chain": "ton", "symbol": name.split("/")[0].strip(), "address": addr,
            "price_usd": _num(a.get("base_token_price_usd")),
            "liquidity": _num(a.get("reserve_in_usd")),
            "fdv": _num(a.get("fdv_usd")), "mcap": _num(a.get("market_cap_usd")),
            "vol24": _num(((a.get("volume_usd") or {}).get("h24"))),
            "created": _iso_ms(a.get("pool_created_at") or ""),
            "url": "https://www.geckoterminal.com/ton/pools/%s" % (a.get("address") or "")}


def _pick(facts_list, symbol=None):
    items = [f for f in facts_list if f and f.get("symbol")]
    if symbol:
        items = [f for f in items if f["symbol"].upper() == symbol.upper()]
    if not items:
        return None
    items.sort(key=lambda f: (f.get("liquidity") or 0), reverse=True)
    return items[0]


def _enrich_ton(f):
    if f and f.get("chain") == "ton" and f.get("address"):
        jet = tonapi_jetton(f["address"]) or {}
        meta = jet.get("metadata") or {}
        f["holders"] = jet.get("holders_count")
        f["verification"] = jet.get("verification")
        f["symbol"] = meta.get("symbol") or f.get("symbol")
        f["name"] = meta.get("name") or f.get("name") or ""
    return f


def resolve_token(desc, title, username):
    """Token facts for a bot, or {'found': False}. Never invents a number.

    Rules that keep it honest:
      - an explicit TON/EVM address is looked up exactly;
      - an explicit $TICKER may match any chain;
      - a name-derived guess only matches a TON token, and the card says so.
    """
    blob = "%s\n%s\n%s" % (desc or "", title or "", username or "")
    ton_addr = TON_ADDR_RE.search(blob)
    evm_addr = EVM_ADDR_RE.search(blob)

    if ton_addr:
        addr = ton_addr.group(1)
        jet = tonapi_jetton(addr) or {}
        meta = jet.get("metadata") or {}
        j = http_json("%s/networks/ton/tokens/%s/pools" % (GECKO, urllib.parse.quote(addr)),
                      timeout=18)
        best = _pick([_gecko_facts(p) for p in ((j or {}).get("data") or [])]) or {}
        out = {"found": True, "matched_by": "address", "chain": "ton", "address": addr,
               "symbol": meta.get("symbol") or best.get("symbol") or "",
               "name": meta.get("name") or "",
               "holders": jet.get("holders_count"),
               "verification": jet.get("verification")}
        for k in ("price_usd", "liquidity", "fdv", "mcap", "vol24", "created", "url"):
            out[k] = best.get(k)
        return out

    if evm_addr:
        addr = evm_addr.group(1)
        best = _best_pair(dex_pairs("%s/latest/dex/tokens/%s" % (DEX, addr)))
        if best:
            best.update({"found": True, "matched_by": "address", "holders": None,
                         "verification": None})
            return best
        return {"found": False, "why": "address_no_market", "address": addr}

    cands = [(t.upper(), "ticker") for t in DOLLAR_TICKER_RE.findall(desc or "")]
    for raw in (re.sub(r"(?i)_?bot$", "", username or ""),
                re.sub(r"[^A-Za-z0-9]", "", title or "")):
        raw = re.sub(r"[^A-Za-z0-9]", "", raw or "")
        if len(raw) >= 4:
            cands.append((raw.upper(), "name"))
    seen = set()
    for cand, how in cands:
        if cand in seen:
            continue
        seen.add(cand)
        f = _pick([_gecko_facts(p) for p in gecko_pools(cand)], cand)
        if f:
            _enrich_ton(f)
            f.update({"found": True, "matched_by": how})
            return f
        pairs = dex_pairs("%s/latest/dex/search?q=%s" % (DEX, urllib.parse.quote(cand)))
        hits = [p for p in pairs
                if (p.get("baseToken") or {}).get("symbol", "").upper() == cand]
        if how != "ticker":
            hits = [p for p in hits if p.get("chainId") == "ton"]  # name guesses stay on TON
        best = _best_pair(hits)
        if best:
            best.update({"found": True, "matched_by": how, "holders": None,
                         "verification": None})
            _enrich_ton(best)
            return best
    return {"found": False, "why": "no_token"}


# ---------------------------------------------------------------- texts

AR = {
    "welcome": ("أهلًا 👋 أنا <b>بوت فحص</b>.\n\n"
                "ابعتلي لينك أي بوت تليجرام (زي <code>t.me/SomeBot</code>) وأطلعلك كارت بيه:\n"
                "• الاسم والوصف واللينكات اللي جوّه الوصف\n"
                "• التوكن بتاعه لو موجود: السعر والسيولة وعدد الحاملين — أرقام من البلوكشين، مش كلام منشورات\n\n"
                "الفحص الأساسي مجاني. التقرير الكامل (كل الأرقام + العلامات الحمرا) بعد ٣ دعوات."),
    "hint": "ابعتلّي لينك بوت على تليجرام وأنا أفحصه. مثال:\n<code>t.me/BotFather</code>",
    "not_found": "مش لاقي الحساب ده على تليجرام. راجع اليوزرنيم أو ابعت اللينك كامل.",
    "self": "ده أنا 🙂 ابعتلّي لينك بوت تاني.",
    "kind_bot": "بوت", "kind_channel": "قناة", "kind_group": "جروب", "kind_unknown": "حساب",
    "members": "الأعضاء", "subs": "المشتركين",
    "desc": "الوصف", "no_desc": "البوت مش حاطط وصف خالص.",
    "no_desc_channel": "القناة مش حاطة وصف.", "no_desc_group": "الجروب مش حاطط وصف.",
    "links": "لينكات في الوصف", "more_links": "و%d كمان",
    "token": "التوكن", "price": "السعر", "liq": "السيولة", "mcap": "القيمة السوقية",
    "vol24": "تداول ٢٤ ساعة", "holders": "عدد الحاملين", "pair_age": "عمر الزوج",
    "verified": "التوثيق", "verdict": "الحكم بالأرقام", "flags": "علامات حمرا",
    "no_token": "مفيش توكن لقيتله أثر — البوت مش مربوط بعملة معروفة، فمفيش أرقام بلوكشين تتقاس.",
    "addr_no_market": "فيه عنوان توكن في الكلام بس مفيش سوق ليه — يعني مفيش سعر ولا سيولة.",
    "free_footer": ("دي النسخة المجانية. التقرير الكامل (القيمة السوقية، التداول، عمر التوكن، "
                    "التوثيق، وكل العلامات الحمرا) بعد ٣ دعوات.\n/invite"),
    "full_footer": "الفحص بالأرقام مش حكم قانوني — القرار قرارك.",
    "invite": ("🔗 لينك الدعوة بتاعك:\n<code>%s</code>\n\n"
               "دعواتك: <b>%d/%d</b>\nاللي يفتح البوت ويعمل فحص واحد بيتحسب."),
    "unlocked": "🎉 تمّيت ٣ دعوات — التقرير الكامل اتفتح. ابعت أي لينك وهتشوف كل الأرقام.",
    "new_invite": "دعوة جديدة ✅ — بقى عندك <b>%d/%d</b>.",
    "me": "👤 فحوصاتك: <b>%d</b>\n🎯 دعواتك: <b>%d/%d</b>\n📄 التقرير الكامل: %s",
    "yes": "مفتوح ✅", "no": "مقفول (محتاج ٣ دعوات)",
    "help": ("ابعت لينك بوت تليجرام وأنا أطلعلك كارت بالأرقام.\n\n"
             "/invite — لينك الدعوة وعدد دعواتك\n/me — حالة حسابك\n/lang — تبديل اللغة\n\n"
             "الأرقام من t.me العامة وdexscreener وtonapi. لو رقم مش متاح بقول كده، مش بختلق أرقام."),
    "lang_ok": "اللغة اتغيرت للإنجليزي. /lang to switch back.",
    "busy": "بفحص… ثانية واحدة.",
    "unavailable": "غير متاح",
    "chain_ton": "TON", "chain_bsc": "BSC", "chain_eth": "Ethereum", "chain_solana": "Solana",
    "matched_name": "",
    "save_failed": ("⚠️ الفحص اشتغل، بس مش قادر أحفظ بياناتك دلوقتي (مشكلة تخزين عندي مش عندك). "
                    "العدّاد والدعوات ممكن ما يتسجلوش لحد ما أصلحها."),
    "name_guess": ("فيه توكن اسمه %s على TON — مجرد تشابه أسماء، مش متأكد إنه بتاع البوت، "
                   "فمش محسوب في الحكم. لو عارف عنوانه (EQ…) ابعته وأنا أفحصه بالظبط."),
}

EN = {
    "welcome": ("Hi 👋 I'm <b>the checker</b>.\n\n"
                "Send me any Telegram bot link (like <code>t.me/SomeBot</code>) and I'll send back a card:\n"
                "• name, description, and every link inside the description\n"
                "• its token, if it has one: price, liquidity, holders — numbers from the chain, not from posts\n\n"
                "The basic check is free. The full report (every number + red flags) unlocks after 3 invites."),
    "hint": "Send me a Telegram bot link and I'll check it. Example:\n<code>t.me/BotFather</code>",
    "not_found": "I can't find that account on Telegram. Check the username or send the full link.",
    "self": "That's me 🙂 Send another bot's link.",
    "kind_bot": "bot", "kind_channel": "channel", "kind_group": "group", "kind_unknown": "account",
    "members": "Members", "subs": "Subscribers",
    "desc": "Description", "no_desc": "This bot has no description set.",
    "no_desc_channel": "This channel has no description.", "no_desc_group": "This group has no description.",
    "links": "Links in the description", "more_links": "and %d more",
    "token": "Token", "price": "Price", "liq": "Liquidity", "mcap": "Market cap",
    "vol24": "24h volume", "holders": "Holders", "pair_age": "Pair age",
    "verified": "Verification", "verdict": "Verdict (numbers)", "flags": "Red flags",
    "no_token": "No token found for it — the bot isn't tied to a coin, so there are no chain numbers to measure.",
    "addr_no_market": "A token address is mentioned but there's no market for it — no price, no liquidity.",
    "free_footer": ("This is the free card. The full report (market cap, volume, token age, "
                    "verification, every red flag) unlocks after 3 invites.\n/invite"),
    "full_footer": "Numbers, not a legal ruling — the decision is yours.",
    "invite": ("🔗 Your invite link:\n<code>%s</code>\n\n"
               "Invites: <b>%d/%d</b>\nIt counts when the person opens the bot and runs one check."),
    "unlocked": "🎉 You hit 3 invites — the full report is open. Send any link.",
    "new_invite": "New invite ✅ — you're at <b>%d/%d</b>.",
    "me": "👤 Checks: <b>%d</b>\n🎯 Invites: <b>%d/%d</b>\n📄 Full report: %s",
    "yes": "unlocked ✅", "no": "locked (needs 3 invites)",
    "help": ("Send a Telegram bot link and I'll send back a card with numbers.\n\n"
             "/invite — your invite link and count\n/me — your account\n/lang — switch language\n\n"
             "Numbers come from public t.me pages, dexscreener and tonapi. If a number isn't available I say so."),
    "lang_ok": "Switched to Arabic. /lang للرجوع للإنجليزي.",
    "busy": "Checking… one second.",
    "unavailable": "n/a",
    "chain_ton": "TON", "chain_bsc": "BSC", "chain_eth": "Ethereum", "chain_solana": "Solana",
    "matched_name": "",
    "save_failed": ("⚠️ The check ran, but I can't save your data right now (a storage problem on my "
                    "side). Counters and invites may not be recorded until it is fixed."),
    "name_guess": ("There is a TON token called %s — a name coincidence only, not confirmed as this bot's, "
                   "so it is not part of the verdict. Send its address (EQ...) for an exact check."),
}
STRINGS = {"ar": AR, "en": EN}


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def money(v, lang):
    if v is None:
        return STRINGS[lang]["unavailable"]
    try:
        v = float(v)
    except Exception:  # noqa: BLE001
        return STRINGS[lang]["unavailable"]
    if v == 0:
        return "$0"
    if v < 0.000001:
        return ("أقل من $0.000001" if lang == "ar" else "under $0.000001")
    if v < 0.01:
        return "$" + ("%.8f" % v).rstrip("0").rstrip(".")
    if v < 1:
        return "$%.4f" % v
    if v < 1000:
        return "$%.2f" % v
    return "${:,.0f}".format(v)


def count(v, lang):
    if v is None:
        return STRINGS[lang]["unavailable"]
    try:
        return "{:,}".format(int(v))
    except Exception:  # noqa: BLE001
        return STRINGS[lang]["unavailable"]


def age_days(ms):
    try:
        return max(0, int((time.time() * 1000 - float(ms)) / 86400000))
    except Exception:  # noqa: BLE001
        return None


def verdict_line(tok, lang):
    if not tok.get("found"):
        return STRINGS[lang]["no_token"] if tok.get("why") != "address_no_market" \
            else STRINGS[lang]["addr_no_market"]
    liq = tok.get("liquidity")
    if liq is None:
        return "🔴 " + ("مفيش بيانات سوق — مفيش سعر يتقال" if lang == "ar"
                        else "no market data — no price to report")
    if liq < 500:
        core = ("🔴 سيولة شبه معدومة — مش هتلاقي حد يشتري منك" if lang == "ar"
                else "🔴 almost no liquidity — you'd find no buyer")
    elif liq < 5000:
        core = ("🟠 سيولة ضعيفة — أي بيع بيأثر على السعر" if lang == "ar"
                else "🟠 thin liquidity — any sale moves the price")
    elif liq < 50000:
        core = ("🟡 سيولة متوسطة" if lang == "ar" else "🟡 moderate liquidity")
    else:
        core = ("🟢 سيولة معقولة" if lang == "ar" else "🟢 reasonable liquidity")
    if tok.get("vol24") == 0:
        core += (" — وصفر تداول في ٢٤ ساعة" if lang == "ar" else " — zero 24h volume")
    return core


RISKY = ["إيداع", "ايداع", "deposit", "استثمار", "ربح مضمون", "مضمون", "guaranteed",
         "seed phrase", "private key", "العباسة", "اربط محفظتك", "connect wallet", "سحب فوري"]
SHORTENERS = ["bit.ly", "cutt.ly", "tinyurl", "t.co/", "shorturl", "is.gd", "rb.gy"]


def red_flags(facts, tok, lang):
    out = []
    ar = lang == "ar"
    if not facts.get("description"):
        out.append("البوت مش حاطط وصف — مش واضح بيعمل إيه" if ar
                   else "no description — unclear what it does")
    if tok.get("found"):
        liq = tok.get("liquidity")
        if liq is not None and liq < 100:
            out.append("التوكن شبه ميت — سيولة أقل من ١٠٠ دولار" if ar
                       else "token is nearly dead — under $100 liquidity")
        elif liq is not None and liq < 1000:
            out.append("السيولة أقل من ١٠٠٠ دولار" if ar else "liquidity under $1,000")
        if tok.get("vol24") == 0:
            out.append("صفر تداول في ٢٤ ساعة" if ar else "zero 24h volume")
        h = tok.get("holders")
        if h is not None and h < 50:
            out.append("الحاملين أقل من ٥٠ محفظة" if ar else "fewer than 50 holders")
        cap = tok.get("mcap") or tok.get("fdv")
        if cap and liq and liq > 0 and cap / liq > 100:
            out.append("القيمة السوقية أكبر من السيولة بأكثر من ١٠٠ مرة" if ar
                       else "market cap over 100x the liquidity")
        if (tok.get("chain") == "ton"
                and (tok.get("verification") or "none") in ("none", "blacklist")):
            out.append("التوكن مش موثّق على TON" if ar else "token isn't verified on TON")
        d = age_days(tok.get("created"))
        if d is not None and d < 7:
            out.append("التوكن جديد (أقل من أسبوع)" if ar else "token pair is under a week old")
    desc = (facts.get("description") or "").lower()
    hit = [w for w in RISKY if w in desc]
    if hit:
        out.append("الوصف فيه كلام بيتبّع وعود دفع/محفظة" if ar
                   else "description uses payout/wallet promise language")
    short = [s for s in SHORTENERS if any(s in l.lower() for l in facts.get("links", []))]
    if short:
        out.append("فيه لينكات مختصرة (مش واضح رايحة فين)" if ar
                   else "contains shortened links (destination hidden)")
    return out


def build_card(facts, tok, lang, full):
    L = STRINGS[lang]
    kind = facts.get("kind", "unknown")
    out = ["🔎 <b>%s</b>" % esc(facts.get("title") or facts.get("username")),
           "@%s · %s" % (esc(facts.get("username", "")), L.get("kind_" + kind, L["kind_unknown"]))]
    if facts.get("members"):
        label = L["subs"] if kind == "channel" else L["members"]
        out.append("%s: %s" % (label, count(facts["members"], lang)))
    desc = facts.get("description") or ""
    if desc:
        body = desc if len(desc) <= 700 else desc[:700] + "…"
        out.append("\n📝 %s:\n%s" % (L["desc"], esc(body)))
    else:
        key = "no_desc_channel" if kind == "channel" else (
            "no_desc_group" if kind == "group" else "no_desc")
        out.append("\n📝 " + L[key])
    links = facts.get("links") or []
    if links:
        out.append("\n🔗 %s (%d):" % (L["links"], len(links)))
        for l in links[:6]:
            out.append("• " + esc(l))
        if len(links) > 6:
            out.append(L["more_links"] % (len(links) - 6))
    if tok.get("found") and tok.get("matched_by") == "name":
        # a name guess is not evidence: never shown as token data, never in the verdict
        out.append("\n❓ " + L["name_guess"] % esc(tok.get("symbol") or "?"))
    elif tok.get("found"):
        sym = tok.get("symbol") or "?"
        chain = L.get("chain_" + (tok.get("chain") or "").lower(), (tok.get("chain") or "").upper())
        out.append("\n💎 %s: <b>%s</b> (%s)" % (L["token"], esc(sym), esc(chain)))
        out.append("%s: %s" % (L["price"], money(tok.get("price_usd"), lang)))
        out.append("%s: %s" % (L["liq"], money(tok.get("liquidity"), lang)))
        if tok.get("holders") is not None:
            out.append("%s: %s" % (L["holders"], count(tok.get("holders"), lang)))
        if full:
            out.append("%s: %s" % (L["mcap"], money(tok.get("mcap") or tok.get("fdv"), lang)))
            out.append("%s: %s" % (L["vol24"], money(tok.get("vol24"), lang)))
            d = age_days(tok.get("created"))
            if d is not None:
                out.append("%s: %s" % (L["pair_age"],
                                       ("%d يوم" % d) if lang == "ar" else ("%d days" % d)))
            out.append("%s: %s" % (L["verified"], esc(tok.get("verification") or "—")))
        out.append("%s: %s" % (L["verdict"], verdict_line(tok, lang)))
        if full:
            flags = red_flags(facts, tok, lang)
            if flags:
                out.append("\n🚩 %s:" % L["flags"])
                for f in flags:
                    out.append("• " + f)
    else:
        out.append("\n💎 " + (L["addr_no_market"] if tok.get("why") == "address_no_market"
                             else L["no_token"]))
    out.append("\n━━━━━━━━━━\n" + (L["full_footer"] if full else L["free_footer"]))
    return "\n".join(out)


# ---------------------------------------------------------------- handlers

def detect_lang(text):
    text = URL_RE.sub(" ", text or "")
    text = re.sub(r"(?i)\b(t\.me|telegram\.me|telegram\.dog)/\S*", " ", text)
    if re.match(r"^\s*/", text) or re.match(r"^\s*@", text):
        return None
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 4:
        return None
    if not letters:
        return None
    arabic = sum(1 for c in letters if "\u0600" <= c <= "\u06FF")
    return "ar" if arabic / float(len(letters)) > 0.2 else "en"


def new_state():
    return {"offset": 0, "users": {}, "codes": {}, "cache": {}, "me": "",
            "stats": {"checks": 0, "cards": 0}, "hb": 0}


def make_code(state, uid):
    for code, owner in state["codes"].items():
        if owner == uid:
            return code
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    while True:
        code = "".join(random.choice(alphabet) for _ in range(8))
        if code not in state["codes"]:
            state["codes"][code] = uid
            return code


def parse_target(text):
    text = (text or "").strip()
    m = re.search(r"(?:t(?:elegram)?\.me|telegram\.dog)/(?:s/)?([A-Za-z0-9_]{4,32})", text, re.I)
    if m:
        return m.group(1)
    m = re.search(r"(?<![\w/])@([A-Za-z0-9_]{4,32})\b", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_]{4,32}", text):
        return text
    return None


def ensure_user(state, uid, frm, payload):
    u = state["users"].get(uid)
    if u:
        return u, False
    u = {"name": (frm.get("first_name") or "")[:60],
         "username": frm.get("username") or "",
         "joined": now(), "lang": None, "inv_by": None, "invites": 0,
         "checks": 0, "unlocked": False, "credited": False}
    code = None
    if payload and payload.startswith("ref_"):
        code = payload[4:]
    inv = state["codes"].get(code) if code else None
    if inv and inv != uid and inv in state["users"]:
        u["inv_by"] = inv
    state["users"][uid] = u
    return u, True


def credit_invite(state, u, me):
    """The invite counts when the invited person runs their first check."""
    if u.get("credited") or not u.get("inv_by"):
        return
    u["credited"] = True
    inviter = state["users"].get(u["inv_by"])
    if not inviter:
        return
    inviter["invites"] = int(inviter.get("invites") or 0) + 1
    if inviter["invites"] >= UNLOCK_INVITES and not inviter.get("unlocked"):
        inviter["unlocked"] = True
        send(int(u["inv_by"]), STRINGS[inviter.get("lang") or "ar"]["unlocked"])
    else:
        L = STRINGS[inviter.get("lang") or "ar"]
        send(int(u["inv_by"]), L["new_invite"] % (inviter["invites"], UNLOCK_INVITES))


def do_check(state, chat_id, u, target, lang, me):
    key = target.lower()
    hit = state["cache"].get(key)
    facts, tok = None, None
    if hit and now() - hit.get("ts", 0) < CARD_TTL:
        facts, tok = hit.get("facts"), hit.get("tok")
    if not facts:
        facts = fetch_preview(target)
        if not facts.get("ok"):
            send(chat_id, STRINGS[lang]["not_found"])
            return
        tok = resolve_token(facts.get("description"), facts.get("title"), target)
        state["cache"][key] = {"ts": now(), "facts": facts, "tok": tok}
        if len(state["cache"]) > 300:
            for k in sorted(state["cache"], key=lambda k: state["cache"][k].get("ts", 0))[:100]:
                state["cache"].pop(k, None)
    credit_invite(state, u, me)
    u["checks"] = int(u.get("checks") or 0) + 1
    state["stats"]["checks"] = int(state["stats"].get("checks") or 0) + 1
    full = bool(u.get("unlocked"))
    send(chat_id, build_card(facts, tok or {"found": False}, lang, full))
    state["stats"]["cards"] = int(state["stats"].get("cards") or 0) + 1


LAST_CHAT = {"chat": None, "lang": "ar"}
SAVE_WARNED = set()


def warn_save_failed():
    """A failed state write must be loud: in the log, and once to the last person we talked to."""
    chat = LAST_CHAT.get("chat")
    if not chat or chat in SAVE_WARNED:
        return
    SAVE_WARNED.add(chat)
    send(chat, STRINGS[LAST_CHAT.get("lang") or "ar"]["save_failed"])


def on_message(state, msg, me):
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    frm = msg.get("from") or {}
    if not chat_id or frm.get("is_bot"):
        return
    uid = str(frm.get("id") or chat_id)
    text = (msg.get("text") or msg.get("caption") or "").strip()
    payload = ""
    if text.startswith("/start"):
        parts = text.split(None, 1)
        payload = parts[1].strip() if len(parts) > 1 else ""
    LAST_CHAT["chat"] = chat_id
    u, created = ensure_user(state, uid, frm, payload)
    if u.get("lang"):
        lang = u["lang"]
    else:
        # a bare link or command says nothing about language: Arabic is the default
        lang = "ar" if parse_target(text) else (detect_lang(text) or "ar")
    u["lang"] = lang
    LAST_CHAT["lang"] = lang
    L = STRINGS[lang]

    if text.startswith("/start"):
        send(chat_id, L["welcome"])
        return
    if text.startswith("/invite") or text.startswith("/دعوة"):
        code = make_code(state, uid)
        link = "https://t.me/%s?start=ref_%s" % (me, code)
        send(chat_id, L["invite"] % (esc(link), int(u.get("invites") or 0), UNLOCK_INVITES))
        return
    if text.startswith("/me") or text.startswith("/حسابي"):
        send(chat_id, L["me"] % (int(u.get("checks") or 0), int(u.get("invites") or 0),
                                UNLOCK_INVITES, L["yes"] if u.get("unlocked") else L["no"]))
        return
    if text.startswith("/lang") or text.startswith("/لغة"):
        u["lang"] = "en" if lang == "ar" else "ar"
        send(chat_id, STRINGS[u["lang"]]["lang_ok"])
        return
    if text.startswith("/"):
        send(chat_id, L["help"])
        return
    target = parse_target(text)
    if not target:
        send(chat_id, L["hint"])
        return
    if me and target.lower() == me.lower():
        send(chat_id, L["self"])
        return
    do_check(state, chat_id, u, target, lang, me)


def handle(state, update, me):
    if "message" in update:
        on_message(state, update["message"], me)
    elif "edited_message" in update:
        pass
    elif "callback_query" in update:
        cq = update["callback_query"]
        tg("answerCallbackQuery", callback_query_id=cq.get("id"))


def dispatch_successor():
    """Queue exactly one successor run. Called only by a run that holds the claim."""
    repo = os.environ.get("GITHUB_REPOSITORY") or os.environ.get("STATE_REPO", "")
    wf = os.environ.get("WORKFLOW_FILE", "main.yml")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not (repo and token):
        log("no GITHUB_REPOSITORY/GITHUB_TOKEN; cannot queue a successor")
        return False
    url = "https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (repo, wf)
    headers = {"Authorization": "Bearer %s" % token,
               "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    for attempt in (1, 2, 3):
        try:
            http(url, data={"ref": "main"}, headers=headers, timeout=25, method="POST")
            return True
        except urllib.error.HTTPError as e:
            # a status code means the request did not create a run: safe to retry
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                detail = ""
            log("successor dispatch failed (%s): %s" % (e.code, detail))
            time.sleep(3)
            continue
        except Exception as e:  # noqa: BLE001
            # ambiguous (timeout / connection reset): a retry could fork the chain
            log("successor dispatch ambiguous (%s); not retrying" % e)
            return False
    return False


def main():
    if not TG_TOKEN:
        log("no TELEGRAM_BOT_TOKEN; nothing to do")
        return
    store = Store()
    state = store.load() or new_state()
    for k, v in new_state().items():
        state.setdefault(k, v)

    # Chained short workers. A run waits for a live claim to clear, takes the slot,
    # queues exactly one successor, polls for POLL_SECONDS, then releases and exits.
    # A run that cannot take the slot queues nothing, so the chain cannot fork.
    waited = 0
    my_id = "%d-%d" % (now(), os.getpid())
    while True:
        fresh = store.load()
        if fresh:
            state = fresh
        claim = state.get("claim") or {}
        if claim.get("until", 0) <= now():
            claimed_at = now()
            state["claim"] = {"id": my_id, "until": claimed_at + CLAIM_TTL}
            state["hb"] = claimed_at
            if store.save_cas(state):
                break
            log("claim race lost to another run; exiting without dispatching")
            return
        if waited >= WAIT_MAX:
            log("claim held by %s until %s; waited %ds, exiting without dispatching"
                % (claim.get("id"), claim.get("until"), waited))
            return
        time.sleep(10)
        waited += 10
    log("claim acquired id=%s ttl=%ds waited=%ds" % (my_id, CLAIM_TTL, waited))
    dispatch_successor()
    log("successor dispatched; poll window %ds" % POLL_SECONDS)

    me = state.get("me") or ""
    r = tg("getMe")
    if r and r.get("ok"):
        me = (r.get("result") or {}).get("username") or ""
        state["me"] = me
        log("running as @%s" % me)
    if not state.get("cmds_set"):
        tg("setMyCommands", commands=[
            {"command": "invite", "description": "لينك الدعوة وعدد دعواتك"},
            {"command": "me", "description": "حسابك وفحوصاتك"},
            {"command": "lang", "description": "Language / اللغة"},
            {"command": "help", "description": "إزاي البوت بيشتغل"}])
        state["cmds_set"] = 1

    deadline = claimed_at + POLL_SECONDS
    handled = 0
    try:
        while time.time() < deadline:
            r = tg("getUpdates", offset=int(state.get("offset") or 0), timeout=25,
                   limit=20, allowed_updates=["message", "callback_query"])
            if not r or not r.get("ok"):
                desc = (r or {}).get("description", "")
                if "Conflict" in desc:
                    log("another instance is polling (409); releasing and exiting")
                    break
                time.sleep(3)
                continue
            ups = r.get("result") or []
            for up in ups:
                state["offset"] = max(int(state.get("offset") or 0), int(up["update_id"]) + 1)
                try:
                    handle(state, up, me)
                    handled += 1
                except Exception as e:  # noqa: BLE001
                    log("handler error: %s" % e)
            if ups:
                log("processed %d update(s); offset now %s" % (len(ups), state.get("offset")))
            # renew the claim on every poll so a waiting successor stays waiting
            state["claim"] = {"id": my_id, "until": now() + CLAIM_TTL}
            state["hb"] = now()
            if not store.save(state):
                log("STATE SAVE FAILED — state is not persisting (expired STATE_TOKEN? renamed repo?)")
                warn_save_failed()
    finally:
        state["claim"] = {"id": my_id, "until": 0}
        state["hb"] = 0
        store.save(state)
        log("released claim; polled %ds, handled %d update(s)"
            % (now() - claimed_at, handled))


if __name__ == "__main__":
    main()
