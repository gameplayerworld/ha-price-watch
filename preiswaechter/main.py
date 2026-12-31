import json, os, re, random, statistics, threading, time, urllib.request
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

def notify(title, text, url):
    service = OPT["notify_service"].removeprefix("notify.")
    body = {"title": title, "message": text}
    if service.startswith("mobile_app_"):
        body["data"] = {"url": url, "clickAction": url}
    req = urllib.request.Request(
        f"http://supervisor/core/api/services/notify/{service}",
        json.dumps(body).encode(), {
            "Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"],
            "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=15).close()

def reason(item, prices):
    price, hist, limit = prices[0], item["history"], OPT["drop_percent"] / 100
    if item.get("target") and price <= item["target"]:
        return f"Wunschpreis {item['target']:.2f} € erreicht"
    if len(hist) >= 3 and price <= statistics.median(hist) * (1 - limit):
        return f"weit unter dem üblichen Preis von {statistics.median(hist):.2f} €"
    if len(prices) > 1 and price <= prices[1] * (1 - limit):
        return f"weit unter dem nächsten Angebot ({prices[1]:.2f} €)"

def check_all():
    with CHECK:
        for key, item in list(load().items()):
            try:
                prices = fetch(item["url"])
                price, why = prices[0], reason(item, prices)
                item.update(price=price, error="")
                if why and item.get("alerted") != price:
                    notify("Möglicher Preisfehler: " + item["name"],
                           f"{price:.2f} €, {why}", item["url"])
                    item["alerted"] = price
                if not why:
                    item["alerted"] = None
                    item["history"] = (item["history"] + [price])[-100:]
            except Exception as e:
                item["error"] = str(e)
                print(item["name"], e)
            with LOCK:
                items = load()
                if key in items:
                    items[key] = item
                    save(items)
            time.sleep(random.uniform(5, 15))

def loop():
    while True:
        check_all()
        time.sleep(OPT["interval_minutes"] * 60)

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Preiswächter</title><style>
:root{color-scheme:light dark}body{font:16px system-ui;max-width:42rem;margin:auto;padding:1rem}
input,button{font:inherit;padding:.5rem;margin:.2rem 0}input{width:100%;box-sizing:border-box}
li{list-style:none;border-top:1px solid #8886;padding:.8rem 0}ul{padding:0}b{font-size:1.3rem}
</style><h1>Preiswächter</h1>
<form method="post" action="add"><input name="name" placeholder="Name" required>
<input name="url" type="url" placeholder="Link zur Produktseite" required>
<input name="target" inputmode="decimal" placeholder="Wunschpreis in € (optional)">
<button>Seite hinzufügen</button></form>
<form method="post" action="check"><button>Jetzt prüfen</button></form>
<form method="post" action="test"><button>Test-Push senden</button></form><ul>"""

class Web(BaseHTTPRequestHandler):
    def allowed(self):
        if self.client_address[0] == "172.30.32.2": return True
        self.send_error(403)

    def do_GET(self):
        if not self.allowed(): return
        html = PAGE
        for key, i in load().items():
            price = f"{i['price']:.2f} €" if i.get("price") else "noch nicht geprüft"
            html += (f'<li><a href="{escape(i["url"])}" target="_blank" rel="noreferrer">'
                     f'{escape(i["name"])}</a><br><b>{price}</b><br>{escape(i.get("error", ""))}'
                     f'<form method="post" action="delete"><input type="hidden" name="id" value="{key}">'
                     '<button>Entfernen</button></form></li>')
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode())

    def do_POST(self):
        if not self.allowed(): return
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        d = {k: v[0] for k, v in parse_qs(raw).items()}
        action = self.path.rsplit("/", 1)[-1]
        if action == "check":
            threading.Thread(target=check_all, daemon=True).start()
        elif action == "test":
            try: notify("Preiswächter", "Test erfolgreich", "https://geizhals.de")
            except Exception as e: print("Push fehlgeschlagen:", e)
        else:
            with LOCK:
                items = load()
                if action == "delete": items.pop(d.get("id"), None)
                elif urlparse(d.get("url", "")).scheme in ("http", "https"):
                    items[str(time.time_ns())] = {
                        "name": d.get("name", "Produkt"), "url": d["url"],
                        "target": number(d.get("target", "")), "history": []}
                save(items)
        self.send_response(303)
        self.send_header("Location", "./")
        self.end_headers()

threading.Thread(target=loop, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", 8099), Web).serve_forever()
