"""Holt die Views von YouTube, TikTok und Instagram und schreibt out/views.json.

Nur Python-Standardbibliothek. Schluessel kommen aus GitHub Secrets (Umgebungsvariablen).
Das Programm schreibt nie einen Schluessel in die Datei oder in das Protokoll.
Eine Plattform ohne Einstellung wird uebersprungen. Nach einem Fehler bleiben ihre alten Zahlen.
"""
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
WEEK = 7 * 86400
AGENT = "Mozilla/5.0 (compatible; meine-views/1.0)"


class Problem(Exception):
    """Ein Fehlertext, der sicher im Protokoll stehen darf."""


def http(url, data=None, headers=None, tries=3):
    # Fehlertexte nennen nur Host und Code. Die Adresse kann einen Schluessel enthalten.
    host = urllib.parse.urlsplit(url).hostname
    why = "?"
    for n in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": AGENT, **(headers or {})})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            why = f"HTTP {e.code}"
            if e.code in (400, 401, 403):
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            why = "keine Verbindung"
        if n < tries - 1:
            time.sleep(3 * (n + 1))
    raise Problem(f"{host}: {why}")


def get_json(url, **kw):
    try:
        return json.loads(http(url, **kw))
    except ValueError:
        raise Problem("Antwort ist kein JSON") from None


def save_secret(name, value):
    """Speichert einen erneuerten Schluessel. Braucht das Secret SECRETS_TOKEN."""
    if not os.environ.get("GH_TOKEN"):
        print(f"::warning::{name} wurde erneuert, aber SECRETS_TOKEN fehlt. Der neue Wert ist nicht gespeichert.")
        return False
    done = subprocess.run(["gh", "secret", "set", name], input=value, text=True, capture_output=True)
    if done.returncode:
        print(f"::warning::{name} konnte nicht gespeichert werden.")
    return done.returncode == 0


def row(on, id, title, at, views, likes=None, notes=None):
    first = next((x.strip() for x in str(title or "").splitlines() if x.strip()), "Ohne Text")
    num = lambda v: int(v) if v is not None else None
    return {"id": str(id), "on": on, "title": first[:120], "at": int(at * 1000),
            "views": num(views), "likes": num(likes), "notes": num(notes)}


def seconds(iso):
    return datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", iso.replace("Z", "+00:00"))).timestamp()


# ---------- YouTube: oeffentliche Liste der 15 neuesten Videos, ohne Schluessel ----------
def channel_id(text):
    text = text.strip()
    found = re.search(r"UC[\w-]{22}", text)
    if found:
        return found[0]
    url = text if text.startswith("http") else "https://www.youtube.com/@" + text.lstrip("@")
    if urllib.parse.urlsplit(url).hostname not in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        raise Problem("youtube_kanal ist kein YouTube-Link")
    page = http(url, headers={"Cookie": "SOCS=CAI"}).decode("utf-8", "replace")
    found = (re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', page)
             or re.search(r'"externalId":"(UC[\w-]{22})"', page))
    if not found:
        raise Problem("Kanal nicht gefunden. Trage die Kanal-ID ein (sie beginnt mit UC).")
    return found[1]


def youtube(config, old):
    raw = http("https://www.youtube.com/feeds/videos.xml?channel_id=" + channel_id(config["youtube_kanal"]))
    ns = {"a": "http://www.w3.org/2005/Atom", "y": "http://www.youtube.com/xml/schemas/2015",
          "m": "http://search.yahoo.com/mrss/"}
    try:
        entries = ET.fromstring(raw).findall("a:entry", ns)
    except ET.ParseError:
        raise Problem("YouTube-Liste ist nicht lesbar") from None
    rows = []
    for e in entries:
        stat = e.find(".//m:statistics", ns)
        star = e.find(".//m:starRating", ns)
        rows.append(row("youtube", e.findtext("y:videoId", "", ns), e.findtext("a:title", "", ns),
                        seconds(e.findtext("a:published", "", ns)),
                        stat.get("views") if stat is not None else None,
                        star.get("count") if star is not None else None))
    return rows


# ---------- TikTok: Display API ----------
def tiktok(config, old):
    refresh = os.environ["TIKTOK_REFRESH_TOKEN"]
    form = urllib.parse.urlencode({"client_key": os.environ.get("TIKTOK_CLIENT_KEY", ""),
                                   "client_secret": os.environ.get("TIKTOK_CLIENT_SECRET", ""),
                                   "grant_type": "refresh_token", "refresh_token": refresh}).encode()
    # Nur 1 Versuch: Ein zweiter Versuch koennte einen schon ersetzten Schluessel senden.
    auth = get_json("https://open.tiktokapis.com/v2/oauth/token/", data=form, tries=1,
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    if not auth.get("access_token"):
        raise Problem("TikTok lehnt die Anmeldung ab")
    if auth.get("refresh_token") and auth["refresh_token"] != refresh:
        save_secret("TIKTOK_REFRESH_TOKEN", auth["refresh_token"])
    fields = "id,title,video_description,create_time,view_count,like_count,comment_count"
    rows, cursor = [], None
    for _ in range(2):
        body = {"max_count": 20, **({"cursor": cursor} if cursor else {})}
        d = get_json("https://open.tiktokapis.com/v2/video/list/?fields=" + fields, data=json.dumps(body).encode(),
                     headers={"Authorization": "Bearer " + auth["access_token"], "Content-Type": "application/json"})
        d = d.get("data") or {}
        for v in d.get("videos") or []:
            rows.append(row("tiktok", v["id"], v.get("title") or v.get("video_description"), v.get("create_time", 0),
                            v.get("view_count"), v.get("like_count"), v.get("comment_count")))
        cursor = d.get("cursor")
        if not d.get("has_more"):
            break
    return rows


# ---------- Instagram: API mit Instagram-Login ----------
def instagram(config, old):
    token, base = os.environ["INSTAGRAM_TOKEN"], "https://graph.instagram.com/"
    ask = lambda path, **q: get_json(base + path + "?" + urllib.parse.urlencode({**q, "access_token": token}))
    media = ask("me/media", fields="id,caption,timestamp,like_count,comments_count", limit=25).get("data")
    if not isinstance(media, list):
        raise Problem("Instagram sendet keine Posts")
    rows = []
    for m in media:
        try:  # Alte Posts koennen ohne Views sein.
            data = ask(m["id"] + "/insights", metric="views")["data"][0]
            views = data["values"][0]["value"] if data.get("values") else data["total_value"]["value"]
        except (Problem, KeyError, IndexError, TypeError):
            views = None
        rows.append(row("instagram", m["id"], m.get("caption"), seconds(m["timestamp"]), views,
                        m.get("like_count"), m.get("comments_count")))
    # Der Schluessel gilt 60 Tage. Das Programm erneuert ihn jede Woche.
    if os.environ.get("GH_TOKEN") and time.time() - old.get("renewed", 0) > WEEK:
        try:
            new = ask("refresh_access_token", grant_type="ig_refresh_token").get("access_token")
            if new and save_secret("INSTAGRAM_TOKEN", new):
                old["renewed"] = int(time.time())
        except Problem as e:
            print(f"::warning::Instagram-Schluessel nicht erneuert: {e}")
    return rows


def main():
    config = json.loads((HERE / "config.json").read_text("utf-8"))
    try:
        before = json.loads((HERE / "old.json").read_text("utf-8"))
    except (OSError, ValueError):
        before = {}
    wanted = {"youtube": (youtube, config.get("youtube_kanal")),
              "tiktok": (tiktok, os.environ.get("TIKTOK_REFRESH_TOKEN")),
              "instagram": (instagram, os.environ.get("INSTAGRAM_TOKEN"))}
    posts, state = [], {}
    for on, (load, ready) in wanted.items():
        if not ready:
            print(f"{on}: nicht eingerichtet")
            continue
        info = dict((before.get("platforms") or {}).get(on) or {})
        try:
            rows = load(config, info)
            info.update(ok=True, at=int(time.time() * 1000))
            print(f"{on}: {len(rows)} Posts")
        except Exception as e:
            text = str(e) if isinstance(e, Problem) else type(e).__name__
            print(f"::warning::{on}: {text}. Die alten Zahlen bleiben.")
            rows = [p for p in before.get("posts") or [] if p.get("on") == on]
            info["ok"] = False
        state[on] = info
        posts += rows
    posts.sort(key=lambda p: p["at"], reverse=True)
    out = HERE / "out"
    out.mkdir(exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (out / "views.json").write_text(json.dumps({"at": now, "platforms": state, "posts": posts}, ensure_ascii=False), "utf-8")


if __name__ == "__main__":
    main()
