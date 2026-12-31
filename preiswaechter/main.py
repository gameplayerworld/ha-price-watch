import json, os, re, random, threading, time, urllib.request
from email.parser import BytesParser
from email.policy import default
from html import escape, unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urljoin, urlparse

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

PRIOS = {-2: "Lautlos", -1: "Leise", 0: "Normal", 1: "Hoch", 2: "Notfall (mit Bestätigung)"}

def get(url, limit):
    req = urllib.request.Request(url, headers={
        "User-Agent": "HA-Preiswaechter/1.2", "Accept-Language": "de-DE"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read(limit)

def grab_image(base, page, key):
    """Speichert das Produktbild der Seite, falls noch keines vorhanden ist."""
    if os.path.exists(img_path(key)): return
    patterns = (
        r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image["\']',
        r'data-old-hires="(https[^"]+)"',
        r'id="landingImage"[^>]+src="(https[^"]+)"', r'src="(https[^"]+)"[^>]+id="landingImage"', r'"hiRes":"(https[^"]+)"',
        r'data-a-dynamic-image="\{&quot;(https.+?)&quot;',
        r'"image"\s*:\s*\[?\s*"([^"]+)"')
    for pattern in patterns:
        m = re.search(pattern, page)
        if not m: continue
        src = urljoin(base, unescape(m[1]).replace("\\/", "/"))
        if urlparse(src).scheme not in ("http", "https"): continue
        try:
            data = get(src, 5_000_001)
            if len(data) <= 5_000_000 and mime(data):
                with open(img_path(key), "wb") as f: f.write(data)
                return
        except Exception as e:
            print("Bild nicht geladen:", e)

def amazon_price(page):
    for box in ("corePriceDisplay_desktop_feature_div", "corePrice_feature_div", "apex_desktop"):
        start = page.find(f'id="{box}"')
        if start < 0: continue
        part = page[start:start + 6000]
        m = re.search(r'class="a-offscreen">\s*([\d.,]+)\s*(?:€|&euro;)', part)
        if m: return number(m[1])
        m = re.search(r'a-price-whole">([\d.]+).*?a-price-fraction">(\d+)', part, re.S)
        if m: return number(f"{m[1]},{m[2]}")
    m = re.search(r'"priceAmount"\s*:\s*([\d.]+)', page)
    if m: return float(m[1]) or None

def fetch(url, key, image_url=""):
    if image_url and not os.path.exists(img_path(key)):
        try:
            data = get(image_url, 5_000_001)
            if mime(data) and len(data) <= 5_000_000:
                with open(img_path(key), "wb") as f: f.write(data)
            else:
                grab_image(image_url, data.decode("utf-8", "replace"), key)
        except Exception as e:
            print("Bild-Link nicht geladen:", e)
    page = get(url, 5_000_000).decode("utf-8", "replace")
    grab_image(url, page, key)
    found = []
    for block in re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', page, re.S):
        try: offers(json.loads(block), found)
        except ValueError: pass
    if not found:
        m = re.search(r'(?:itemprop="price"|property="product:price:amount")[^>]*content="([^"]+)"', page)
        if m and number(m[1]): found = [number(m[1])]
    if not found and ("amazon." in url or "amzn." in url):
        if "validateCaptcha" in page or "api-services-support@amazon.com" in page:
            raise ValueError("Amazon blockiert die automatische Abfrage (Captcha)")
        price = amazon_price(page)
        if price: found = [price]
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

def notify(title, text, url, key=None, prio=None):
    if prio is None: prio = OPT.get("pushover_priority", 0)
    image = None
    if key and os.path.exists(img_path(key)):
        with open(img_path(key), "rb") as f: image = f.read()
    sent, errors = 0, []
    def pushover():
        post("https://api.pushover.net/1/messages.json", {
            "token": OPT["pushover_token"], "user": OPT["pushover_user"],
            "title": title, "message": f"{url}\n{text}", "priority": prio,
            **({"retry": 60, "expire": 3600} if prio == 2 else {})},
            ("attachment", image) if image else None)
    def telegram():
        base = f"https://api.telegram.org/bot{OPT['telegram_token']}/"
        msg = f"{title}\n{url}\n{text}"
        if image:
            post(base + "sendPhoto", {"chat_id": OPT["telegram_chat_id"], "caption": msg[:1024]}, ("photo", image))
        else:
            post(base + "sendMessage", {"chat_id": OPT["telegram_chat_id"], "text": msg})
    def homeassistant():
        service = OPT["notify_service"].removeprefix("notify.")
        req = urllib.request.Request(f"http://supervisor/core/api/services/notify/{service}",
            json.dumps({"title": title, "message": f"{url}\n{text}"}).encode(),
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

def add_log(log, price):
    now = int(time.time())
    if len(log) > 1 and log[-1][1] == price and log[-2][1] == price:
        log = log[:-1]
    return (log + [[now, price]])[-2000:]

def eur(v):
    return f"{v:,.2f} €".replace(",", "x").replace(".", ",").replace("x", ".")

def average(log):
    """Zeitgewichteter Durchschnittspreis."""
    span = log[-1][0] - log[0][0]
    if not span: return log[-1][1]
    return sum(a[1] * (b[0] - a[0]) for a, b in zip(log, log[1:])) / span

def forecast(log):
    """Linearer Trend der letzten 30 Tage, ein Wert pro Tag."""
    if not log or log[-1][0] - log[0][0] < 7 * 86400:
        return "Prognose ab 7 Tagen Verlauf"
    end = log[-1][0]
    days, i = [], 0
    for d in range(int(min(30, (end - log[0][0]) // 86400)), -1, -1):
        t = end - d * 86400
        while i + 1 < len(log) and log[i + 1][0] <= t: i += 1
        days.append((-d, log[i][1]))
    mx = sum(x for x, _ in days) / len(days)
    my = sum(y for _, y in days) / len(days)
    slope = sum((x - mx) * (y - my) for x, y in days) / sum((x - mx) ** 2 for x, _ in days)
    price = log[-1][1]
    guess = min(max(price + slope * 7, price * 0.7), price * 1.3)
    word = "fallend" if guess < price * 0.99 else "steigend" if guess > price * 1.01 else "stabil"
    return f"Trend {word}, in 7 Tagen etwa {eur(guess)} (grobe Schätzung)"

def chart(log, target):
    if len(log) < 2: return '<p class="muted">Verlauf erscheint nach der zweiten Prüfung</p>'
    values = [p for _, p in log] + ([target] if target else [])
    low, high = min(values), max(values)
    t0, span = log[0][0], (log[-1][0] - log[0][0]) or 1
    y = lambda p: 75 - (p - low) / ((high - low) or 1) * 70
    path = f"M0 {y(log[0][1]):.1f}"
    for t, p in log[1:]:
        path += f" H{(t - t0) / span * 300:.1f} V{y(p):.1f}"
    goal = f'<line class="goal" x1="0" x2="300" y1="{y(target):.1f}" y2="{y(target):.1f}"/>' if target else ""
    date = lambda t: time.strftime("%d.%m.%y", time.localtime(t))
    return (f'<svg viewBox="0 0 300 80" preserveAspectRatio="none" role="img" aria-label="Preisverlauf">'
            f'<path d="{path}"/>{goal}</svg><div class="row muted"><span>{date(t0)}</span><span>{date(log[-1][0])}</span></div>')

def check_all(force=False):
    with CHECK:
        for key, item in load().items():
            if item.get("paused") or (not force and time.time() < item.get("next", 0)):
                continue
            wait = OPT["interval_minutes"] * 60
            new = {}
            try:
                prices = fetch(item["url"], key, item.get("image_url", ""))
                price = prices[0]
                new["ref"] = item.get("ref") or (item.get("history") or [price])[0]
                why = reason({**item, **new}, prices)
                new.update(price=price, error="", hit=bool(why), log=add_log(item.get("log", []), price))
                if why:
                    repeat = (item.get("repeat") or OPT["repeat_minutes"]) * 60
                    wait = min(wait, repeat)
                    if time.time() - item.get("last_push", 0) >= repeat - 60:
                        sent, errors = notify("Preisalarm: " + item["name"],
                                              f"{price:.2f} €, {why}", item["url"], key, item.get("prio"))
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
                if key in items and items[key].get("rev") == item.get("rev"):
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

PAGE = """<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Preiswächter</title><style>
:root{color-scheme:light dark;--bg:#eef1f4;--card:#fff;--text:#17202b;--muted:#667385;--line:#d8dee6;--accent:#0b7a75;--good:#178a45}
@media(prefers-color-scheme:dark){:root{--bg:#10161d;--card:#1a222c;--text:#e8edf3;--muted:#98a6b8;--line:#2d3846;--accent:#3fc1b8;--good:#56d183}}
body{font:15px/1.5 system-ui;background:var(--bg);color:var(--text);max-width:68rem;margin:auto;padding:1rem}
input,select,button{font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:.5rem;padding:.55rem .7rem;margin:.25rem 0;box-sizing:border-box}
button{cursor:pointer;font-weight:600}button:hover{border-color:var(--accent)}.w{width:100%}
header,.row{display:flex;justify-content:space-between;align-items:center;gap:.5rem;flex-wrap:wrap}
.box,details,.card{background:var(--card);border-radius:.9rem;padding:1rem;margin:.8rem 0}summary{cursor:pointer;font-weight:600;color:var(--accent)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(20rem,100%),1fr));gap:1rem}.card{margin:0}.card>form{display:inline}[popover]{background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:.9rem;padding:1.2rem;width:min(30rem,90vw);box-sizing:border-box}[popover]::backdrop{background:#0008}[popover] form{display:inline}.hit{outline:2px solid var(--good)}
.card img{width:4.5rem;height:4.5rem;object-fit:contain;background:#fff;border-radius:.5rem}.card a{color:inherit;font-weight:600;flex:1}
.price{font-size:2rem;font-weight:700}.muted{color:var(--muted);font-size:.85rem}
svg{width:100%;height:6rem}path{fill:none;stroke:var(--accent);stroke-width:2;vector-effect:non-scaling-stroke}
.goal{stroke:var(--good);stroke-dasharray:5 4;vector-effect:non-scaling-stroke}
.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;white-space:nowrap}td,th{text-align:right;padding:.4rem;border-bottom:1px solid var(--line)}td:first-child,th:first-child{text-align:left}
</style><header><h1>Preiswächter</h1><div class="row">
<form method="post" action="check"><button>Jetzt prüfen</button></form>
<form method="post" action="test"><button>Test-Push senden</button></form></div></header>
<details><summary>Artikel hinzufügen</summary>
<form method="post" action="add" enctype="multipart/form-data">
<input class="w" name="name" placeholder="Name" required>
<input class="w" name="url" type="url" placeholder="Link zur Produktseite" required>
<select name="mode"><option value="target">Wunschpreis in €</option><option value="percent">Rabatt in %</option></select>
<input name="value" inputmode="decimal" placeholder="Wert" required><br>
Push wiederholen alle <input name="repeat" type="number" min="1" placeholder="Standard">
<select name="unit"><option value="1">Minuten</option><option value="60">Stunden</option></select><br>
Pushover-Priorität <select name="prio"><option value="">Standard</option>
<option value="-2">Lautlos</option><option value="-1">Leise</option><option value="0">Normal</option>
<option value="1">Hoch</option><option value="2">Notfall (mit Bestätigung)</option></select><br>
<input class="w" name="image_url" type="url" placeholder="Ersatz für das Bild: Bild-Link oder Amazon-Produktlink (optional)">
<label>Eigenes Bild (optional, max. 5 MB) <input name="image" type="file" accept="image/*"></label><br>
<button>Artikel speichern</button></form></details>"""

def button(action, key, label):
    return (f'<form method="post" action="{action}"><input type="hidden" name="id" value="{key}">'
            f'<button>{label}</button></form> ')

def opt(value, label, current):
    return f'<option value="{value}"{" selected" if str(value) == str(current) else ""}>{label}</option>'

def edit_form(key, i):
    percent = not i.get("target")
    value = i.get("percent") if percent else i.get("target")
    repeat = i.get("repeat") or 0
    unit = 60 if repeat and repeat % 60 == 0 else 1
    prio = "" if i.get("prio") is None else i["prio"]
    return (f'<div popover id="e{key}"><h2>Artikel bearbeiten</h2>'
            f'<form class="edit" method="post" action="edit" enctype="multipart/form-data">'
            f'<input type="hidden" name="id" value="{key}">'
            f'<input class="w" name="name" value="{escape(i["name"])}" required>'
            f'<input class="w" name="url" type="url" value="{escape(i["url"])}" required>'
            f'<select name="mode">{opt("target", "Wunschpreis in €", "percent" if percent else "target")}'
            f'{opt("percent", "Rabatt in %", "percent" if percent else "target")}</select> '
            f'<input name="value" inputmode="decimal" value="{f"{value:.2f}".replace(".", ",") if value else ""}"><br>'
            f'Push alle <input name="repeat" type="number" min="1" placeholder="Standard" value="{repeat // unit or ""}">'
            f'<select name="unit">{opt(1, "Minuten", unit)}{opt(60, "Stunden", unit)}</select><br>'
            f'Priorität <select name="prio">{opt("", "Standard", prio)}'
            + "".join(opt(k, v, prio) for k, v in PRIOS.items()) +
            f'</select><input class="w" name="image_url" type="url" placeholder="Neuer Bild-Link (optional)" '
            f'value="{escape(i.get("image_url", ""))}">'
            f'<label>Neues Bild <input name="image" type="file" accept="image/*"></label><br>'
            f'<button>Änderungen speichern</button> '
            f'<button type="button" popovertarget="e{key}" popovertargetaction="hide">Abbrechen</button></form></div>')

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
        cards, rows = "", ""
        for key, i in items.items():
            img = f'<img src="img/{key}" alt="">' if os.path.exists(img_path(key)) else ""
            log, target = i.get("log", []), i.get("target")
            price = eur(i["price"]) if i.get("price") else "–"
            goal = f"Wunschpreis {eur(target)}" if target else f"Rabattziel {i.get('percent') or OPT['drop_percent']:g} %"
            state = "Pausiert" if i.get("paused") else "Ziel erreicht" if i.get("hit") else ""
            name = escape(i["name"])
            if log:
                low, high = min(p for _, p in log), max(p for _, p in log)
                rows += f"<tr><td>{name}</td><td>{price}</td><td>{eur(low)}</td><td>{eur(average(log))}</td><td>{eur(high)}</td></tr>"
            cards += (f'<article class="card{" hit" if i.get("hit") else ""}"><div class="row">{img}'
                      f'<a href="{escape(i["url"])}" target="_blank" rel="noreferrer">{name}</a></div>'
                      f'<div class="price">{price}</div><div>{goal} <b>{state}</b></div>{chart(log, target)}'
                      f'<p>{forecast(log)}</p><p class="muted">Push alle {i.get("repeat") or OPT["repeat_minutes"]} min, '
                      f'Priorität {PRIOS.get(i.get("prio"), "Standard")}<br>{escape(i.get("error", ""))}</p>'
                      + button("pause", key, "Fortsetzen" if i.get("paused") else "Pausieren") + " "
                      + f' <button type="button" popovertarget="e{key}">Bearbeiten</button> '
                      + f'<button type="button" popovertarget="d{key}">Entfernen</button>'
                      + f'<div popover id="d{key}"><p><b>„{name}“ wirklich entfernen?</b><br>Der Preisverlauf wird gelöscht.</p>'
                      + button("delete", key, "Ja, entfernen")
                      + f'<button type="button" popovertarget="d{key}" popovertargetaction="hide">Abbrechen</button></div>'
                      + edit_form(key, i) + "</article>")
        table = (f'<div class="box scroll"><table><tr><th>Vergleich</th><th>Aktuell</th><th>Tiefstpreis</th>'
                 f'<th>Durchschnitt</th><th>Höchstpreis</th></tr>{rows}</table></div>') if rows else ""
        html = PAGE + table + f'<main class="grid">{cards or "Noch keine Artikel. Füge oben deinen ersten hinzu."}</main>'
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
            items = load()
            key = d.get("id") or next(reversed(items), None)
            item = items.get(key)
            if item:
                price = f"{item['price']:.2f} €" if item.get("price") else "Preis noch unbekannt"
                notify("Test: " + item["name"], price, item["url"], key, item.get("prio"))
            else:
                notify("Preiswächter", "Test erfolgreich", "https://geizhals.de")
        else:
            with LOCK:
                items = load()
                key = d.get("id")
                if action == "delete" and items.pop(key, None):
                    if os.path.exists(img_path(key)): os.remove(img_path(key))
                elif action == "pause" and key in items:
                    items[key]["paused"] = not items[key].get("paused")
                elif action in ("add", "edit") and urlparse(d.get("url", "")).scheme in ("http", "https"):
                    if action == "add": key, old = str(time.time_ns()), {}
                    elif key in items: old = items[key]
                    else: return self.send_error(404)
                    mode = "percent" if d.get("mode") == "percent" else "target"
                    repeat = int(number(d.get("repeat", "")) or 0) * (60 if d.get("unit") == "60" else 1)
                    moved = old.get("url") != d["url"]
                    item = dict(old)
                    if moved:
                        for field in ("price", "ref", "log", "history"): item.pop(field, None)
                    item.pop("target", None)
                    item.pop("percent", None)
                    item.update({"name": d.get("name") or "Artikel", "url": d["url"],
                                 mode: number(d.get("value", "")), "repeat": max(repeat, 5) if repeat else 0,
                                 "image_url": d.get("image_url", ""),
                                 "prio": int(d["prio"]) if d.get("prio") else None,
                                 "hit": False, "error": "", "last_push": 0, "next": 0,
                                 "rev": old.get("rev", 0) + 1})
                    items[key] = item
                    upload = image if image and len(image) <= 5_000_000 and mime(image) else None
                    if (upload or moved or old.get("image_url", "") != item["image_url"]) and os.path.exists(img_path(key)):
                        os.remove(img_path(key))
                    if upload:
                        with open(img_path(key), "wb") as f: f.write(upload)
                save(items)
        self.send_response(303)
        self.send_header("Location", "./")
        self.end_headers()

threading.Thread(target=loop, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", 8099), Web).serve_forever()
