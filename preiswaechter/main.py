import json, os, re, random, threading, time, urllib.request
from email.parser import BytesParser
from email.policy import default
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB = "/data/items.json"
OPT = json.load(open("/data/options.json"))
LOCK = threading.Lock()
CHECK = threading.Lock()

def load():
    try:
        with open(DB) as f: return json.load(f)
    except FileNotFoundError: return {}

def save(items):
    with open(DB + ".tmp", "w") as f: json.dump(items, f)
    os.replace(DB + ".tmp", DB)

def number(v):
    s = re.sub(r"[^\d.,]", "", str(v))
    if "," in s: s = s.replace(".", "").replace(",", ".")
    try: return float(s) or None
    except ValueError: return None

def offers(node, out):
    """Sammelt Preise aus schema.org-Angeboten (JSON-LD)."""
    if isinstance(node, list):
        for n in node: offers(n, out)
    elif isinstance(node, dict):
        if node.get("@type") in ("Offer", "AggregateOffer"):
            if node.get("priceCurrency", "EUR") == "EUR":
                p = number(node.get("price", node.get("lowPrice", "")))
                if p: out.append(p)
        for v in node.values(): offers(v, out)

def fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "HA-Preiswaechter/1.0", "Accept-Language": "de-DE"})
    with urllib.request.urlopen(req, timeout=30) as r:
        page = r.read(5_000_000).decode("utf-8", "replace")
    found = []
    for block in re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', page, re.S):
        try: offers(json.loads(block), found)
        except ValueError: pass
    if not found:
        m = re.search(r'(?:itemprop="price"|property="product:price:amount")[^>]*content="([^"]+)"', page)
        if m and number(m[1]): found = [number(m[1])]
    if not found: raise ValueError("Kein Preis auf der Seite gefunden")
    return sorted(found)

def img_path(key):
    return f"/data/img_{key}"

def mime(data):
    for magic, kind in ((b"\xff\xd8", "jpeg"), (b"\x89PNG", "png"), (b"GIF8", "gif"), (b"RIFF", "webp")):
        if data.startswith(magic): return "image/" + kind

def post(url, fields, file=None, headers=None):
    """Sendet ein Formular, optional mit Bild (multipart)."""
    mark = "preiswaechter" + str(time.time_ns())
    body = b""
    for k, v in fields.items():
        body += f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    if file:
        name, data = file
        body += (f'--{mark}\r\nContent-Disposition: form-data; name="{name}"; filename="bild"\r\n'
                 f'Content-Type: {mime(data)}\r\n\r\n').encode() + data + b"\r\n"
    body += f"--{mark}--\r\n".encode()
    req = urllib.request.Request(url, body, {"Content-Type": "multipart/form-data; boundary=" + mark})
    urllib.request.urlopen(req, timeout=30).close()

def notify(title, text, url, key=None):
    image = None
    if key and os.path.exists(img_path(key)):
        with open(img_path(key), "rb") as f: image = f.read()
    sent, errors = 0, []
    def pushover():
        post("https://api.pushover.net/1/messages.json", {
            "token": OPT["pushover_token"], "user": OPT["pushover_user"],
            "title": title, "message": text, "url": url},
            ("attachment", image) if image else None)
    def telegram():
        base = f"https://api.telegram.org/bot{OPT['telegram_token']}/"
        msg = f"{title}\n{text}\n{url}"
        if image:
            post(base + "sendPhoto", {"chat_id": OPT["telegram_chat_id"], "caption": msg[:1024]}, ("photo", image))
        else:
            post(base + "sendMessage", {"chat_id": OPT["telegram_chat_id"], "text": msg})
    def homeassistant():
        service = OPT["notify_service"].removeprefix("notify.")
        req = urllib.request.Request(f"http://supervisor/core/api/services/notify/{service}",
            json.dumps({"title": title, "message": f"{text}\n{url}"}).encode(),
            {"Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"], "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).close()
    for name, active, send in (
            ("Pushover", OPT.get("pushover_token") and OPT.get("pushover_user"), pushover),
            ("Telegram", OPT.get("telegram_token") and OPT.get("telegram_chat_id"), telegram),
            ("Home Assistant", OPT.get("notify_service"), homeassistant)):
        if not active: continue
        try:
            send()
            sent += 1
        except Exception as e:
            errors.append(f"{name}: {e}")
            print("Push fehlgeschlagen:", errors[-1])
    return sent, errors

def reason(item, prices):
    price = prices[0]
    if item.get("target"):
        if price <= item["target"]: return f"Wunschpreis {item['target']:.2f} € erreicht"
        return None
    percent = item.get("percent") or OPT["drop_percent"]
    ref, limit = item.get("ref"), 1 - percent / 100
    if ref and price <= ref * limit:
        return f"mindestens {percent:g} % unter dem Ausgangspreis {ref:.2f} €"
    if len(prices) > 1 and price <= prices[1] * limit:
        return f"mindestens {percent:g} % unter dem nächsten Angebot ({prices[1]:.2f} €)"

def check_all(force=False):
    with CHECK:
        for key, item in load().items():
            if item.get("paused") or (not force and time.time() < item.get("next", 0)):
                continue
            wait = OPT["interval_minutes"] * 60
            new = {}
            try:
                prices = fetch(item["url"])
                price = prices[0]
                new["ref"] = item.get("ref") or (item.get("history") or [price])[0]
                why = reason({**item, **new}, prices)
                new.update(price=price, error="", hit=bool(why))
                if why:
                    repeat = (item.get("repeat") or OPT["repeat_minutes"]) * 60
                    wait = min(wait, repeat)
                    if time.time() - item.get("last_push", 0) >= repeat - 60:
                        sent, errors = notify("Preisalarm: " + item["name"],
                                              f"{price:.2f} €, {why}", item["url"], key)
                        if sent: new["last_push"] = time.time()
                        new["error"] = "; ".join(errors) or ("" if sent else "Kein Push-Dienst eingerichtet")
                else:
                    new["last_push"] = 0
            except Exception as e:
                new["error"] = str(e)
                print(item["name"], e)
            new["next"] = time.time() + wait
            with LOCK:
                items = load()
                if key in items:
                    items[key].update(new)
                    save(items)
            time.sleep(random.uniform(3, 8))

def loop():
    while True:
        try: check_all()
        except Exception as e: print("Prüfung fehlgeschlagen:", e)
        time.sleep(30)

def form_data(headers, raw):
    if not headers.get("Content-Type", "").startswith("multipart/"):
        return {k: v[0] for k, v in parse_qs(raw.decode()).items()}, None
    msg = BytesParser(policy=default).parsebytes(
        b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + raw)
    fields, image = {}, None
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True) or b""
        if name == "image": image = data
        else: fields[name] = data.decode("utf-8", "replace").strip()
    return fields, image

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Preiswächter</title><style>
:root{color-scheme:light dark}body{font:16px system-ui;max-width:42rem;margin:auto;padding:1rem}
input,select,button{font:inherit;padding:.5rem;margin:.2rem 0;box-sizing:border-box}
.w{width:100%}li{list-style:none;border-top:1px solid #8886;padding:.8rem 0}ul{padding:0}
img{max-width:8rem;max-height:8rem;float:right}b{font-size:1.3rem}li form{display:inline}
</style><h1>Preiswächter</h1>
<form method="post" action="add" enctype="multipart/form-data">
<input class="w" name="name" placeholder="Name" required>
<input class="w" name="url" type="url" placeholder="Link zur Produktseite" required>
<select name="mode"><option value="target">Wunschpreis in €</option><option value="percent">Rabatt in %</option></select>
<input name="value" inputmode="decimal" placeholder="Wert" required><br>
Push wiederholen alle <input name="repeat" type="number" min="1" placeholder="Standard">
<select name="unit"><option value="1">Minuten</option><option value="60">Stunden</option></select><br>
<label>Bild (max. 5 MB) <input name="image" type="file" accept="image/*"></label><br>
<button>Artikel hinzufügen</button></form>
<form method="post" action="check"><button>Jetzt prüfen</button></form>
<form method="post" action="test"><button>Test-Push senden</button></form><ul>"""

def button(action, key, label):
    return (f'<form method="post" action="{action}"><input type="hidden" name="id" value="{key}">'
            f'<button>{label}</button></form> ')

class Web(BaseHTTPRequestHandler):
    def allowed(self):
        if self.client_address[0] == "172.30.32.2": return True
        self.send_error(403)

    def reply(self, kind, data):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.allowed(): return
        items = load()
        if "/img/" in self.path:
            key = self.path.rsplit("/", 1)[-1]
            if key not in items or not os.path.exists(img_path(key)): return self.send_error(404)
            with open(img_path(key), "rb") as f: data = f.read()
            return self.reply(mime(data), data)
        html = PAGE
        for key, i in items.items():
            img = f'<img src="img/{key}" alt="">' if os.path.exists(img_path(key)) else ""
            price = f"{i['price']:.2f} €" if i.get("price") else "noch nicht geprüft"
            goal = (f"Wunschpreis: {i['target']:.2f} €" if i.get("target")
                    else f"Rabattziel: {i.get('percent') or OPT['drop_percent']:g} %")
            state = "pausiert" if i.get("paused") else "Ziel erreicht" if i.get("hit") else ""
            html += (f'<li>{img}<a href="{escape(i["url"])}" target="_blank" rel="noreferrer">{escape(i["name"])}</a>'
                     f'<br>Aktuell: <b>{price}</b><br>{goal}<br>Wiederholung: alle '
                     f'{i.get("repeat") or OPT["repeat_minutes"]} min<br>{state} {escape(i.get("error", ""))}<br>'
                     + button("pause", key, "Fortsetzen" if i.get("paused") else "Pausieren")
                     + button("delete", key, "Entfernen") + "</li>")
        self.reply("text/html; charset=utf-8", html.encode())

    def do_POST(self):
        if not self.allowed(): return
        size = int(self.headers.get("Content-Length", 0))
        if size > 6_000_000: return self.send_error(413, "Bild zu gross")
        d, image = form_data(self.headers, self.rfile.read(size))
        action = self.path.rsplit("/", 1)[-1]
        if action == "check":
            threading.Thread(target=check_all, args=(True,), daemon=True).start()
        elif action == "test":
            notify("Preiswächter", "Test erfolgreich", "https://geizhals.de",
                   next((k for k in load() if os.path.exists(img_path(k))), None))
        else:
            with LOCK:
                items = load()
                key = d.get("id")
                if action == "delete" and items.pop(key, None):
                    if os.path.exists(img_path(key)): os.remove(img_path(key))
                elif action == "pause" and key in items:
                    items[key]["paused"] = not items[key].get("paused")
                elif action == "add" and urlparse(d.get("url", "")).scheme in ("http", "https"):
                    key = str(time.time_ns())
                    mode = "percent" if d.get("mode") == "percent" else "target"
                    repeat = int(number(d.get("repeat", "")) or 0) * (60 if d.get("unit") == "60" else 1)
                    items[key] = {"name": d.get("name", "Artikel"), "url": d["url"],
                                  mode: number(d.get("value", "")), "repeat": max(repeat, 5) if repeat else 0}
                    if image and len(image) <= 5_000_000 and mime(image):
                        with open(img_path(key), "wb") as f: f.write(image)
                save(items)
        self.send_response(303)
        self.send_header("Location", "./")
        self.end_headers()

threading.Thread(target=loop, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", 8099), Web).serve_forever()
