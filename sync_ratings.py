"""Incremental, read-only XML API2 rating snapshots for PAKOTECA."""
import json
import os
import subprocess
import time
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from sync_plays import encrypt, integer

ROOT = Path("reader-v2")
PAGE = 100
CONTEXT = b"pakoteca-ratings-v2"
def stamp():
    return datetime.now(timezone.utc).isoformat()

def fetch(ids, page, token):
    url = ("https://boardgamegeek.com/xmlapi2/thing?ratingcomments=1&pagesize=100"
           f"&page={page}&id=" + ",".join(map(str, ids)))
    for delay in (5.3, 15, 40, 80):
        time.sleep(delay)
        try:
            request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token,
                                                         "User-Agent": "PAKOTECA/2.0"})
            with urllib.request.urlopen(request, timeout=90) as r:
                if r.status != 200:
                    continue
                root = ET.fromstring(r.read())
            if root.tag != "items" or root.find("error") is not None:
                continue
            result = {}
            for item in root.findall("item"):
                group = item.find("comments")
                gid = integer(item.get("id"))
                if gid in ids and group is not None and integer(group.get("page"), page) == page:
                    result[gid] = group
            if result:
                return result
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504):
                raise RuntimeError(f"BGG returned HTTP {error.code}") from None
            if error.code == 429:
                time.sleep(min(300, integer(error.headers.get("Retry-After"), 60)))
        except (urllib.error.URLError, TimeoutError, ET.ParseError):
            pass
    raise RuntimeError("BGG unavailable")

def read_page(group, page):
    total = integer(group.get("totalitems"))
    rows = group.findall("comment")
    if total is None or total < 0 or len(rows) < min(PAGE, max(0, total - PAGE*(page-1))):
        raise ValueError("Incomplete page")
    bins = [0]*10
    notes = []
    for row in rows:
        try:
            rating = float(row.get("rating", ""))
        except ValueError:
            continue
        if not 1 <= rating <= 10:
            continue
        bins[min(10, int(rating + 0.5))-1] += 1
        text = unescape(row.get("value", "")).strip()
        if text:
            notes.append({"user": row.get("username", ""), "text": text, "note": rating,
                          "date": row.get("date", ""), "country": row.get("isocountry", "")})
    return total, bins, notes

def manifest(gid):
    path = ROOT / f"{gid}.json"
    return json.loads(path.read_text()) if path.exists() else {}

def flush(gid, state, public):
    index, data, bins, notes = state
    if not data.get("dirty"):
        return
    del data["dirty"]
    path = ROOT / f"{gid}-{data['generation']}-{data['page']}.json"
    payload = {"updated": stamp(), "gameId": gid, "generation": data["generation"],
               "page": data["page"], "comments": notes, "bins": bins}
    path.write_text(json.dumps(encrypt(payload, public, CONTEXT), separators=(",", ":")))
    data["parts"].append(data["page"])
    data["updated"] = payload["updated"]
    if data["page"]*PAGE >= data["total"]:
        previous = index.get("complete")
        if previous and previous["generation"] != data["generation"]:
            for page in previous["parts"]:
                (ROOT / f"{gid}-{previous['generation']}-{page}.json").unlink(missing_ok=True)
        index["complete"] = data
        index.pop("building", None)
    else:
        index["building"] = data
    (ROOT / f"{gid}.json").write_text(json.dumps(index, separators=(",", ":")))
    notes.clear()
    bins[:] = [0]*10

def publish():
    subprocess.run(["git","add","--",str(ROOT)],check=True)
    if subprocess.run(["git","diff","--cached","--quiet","--",str(ROOT)]).returncode:
        subprocess.run(["git","-c","user.name=github-actions[bot]","-c",
                        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                        "commit","--quiet","--only","-m","Refresh encrypted rating snapshots","--",str(ROOT)],check=True)
        subprocess.run(["git","push","origin","HEAD:main"],check=True)

def sync(token, budget=1500):
    ROOT.mkdir(exist_ok=True)
    public = Path("pakoteca-history-public.pem").read_text()
    games = json.loads(Path("collection.json").read_text())["games"]
    counts = {int(g["id"]):integer((g.get("public") or {}).get("usersrated"),0) for g in games}
    groups = {}
    deadline = time.monotonic() + 3*3600
    for gid, size in counts.items():
        index = manifest(gid)
        active = index.get("building")
        done = index.get("complete")
        if not active and done and size == done.get("reference") and (datetime.now(timezone.utc)-datetime.fromisoformat(done["updated"])).days < 30:
            continue
        if not size and not active:
            continue
        groups.setdefault((active or {}).get("page",0)+1,[]).append(gid)
    requests = 0
    for first in sorted(groups, reverse=True):
        queue = groups[first]
        queue.sort(key=lambda i:(i!=167791, manifest(i).get("complete",{}).get("updated",""),-counts[i]))
        while queue and requests<budget and time.monotonic()<deadline:
            batch, queue = queue[:20], queue[20:]
            if first==1 and requests==0 and 167791 in batch and len(queue)>20:
                # Include small games to verify the first end-to-end checkpoint.
                batch, queue = batch[:-2]+queue[-2:], batch[-2:]+queue[:-2]
            states = {}
            for gid in batch:
                index = manifest(gid)
                data = index.get("building") or {"page":0,"generation":int(time.time()),"parts":[],
                    "reference":counts[gid],"comments":0,"votes":0}
                states[gid]=(index,data,[0]*10,[])
            page = first
            try:
                while states and requests<budget and time.monotonic()<deadline:
                    groups_xml = fetch(list(states), page, token)
                    requests += 1
                    for gid in list(states):
                        _, data, bins, notes = states[gid]
                        try:
                            total, votes, texts = read_page(groups_xml[gid],page)
                        except (KeyError,ValueError):
                            flush(gid, states.pop(gid), public)
                            print(f"Skipped incomplete page {page} for {gid}",flush=True)
                            continue
                        data.update(page=page,total=total,dirty=True)
                        data["comments"] += len(texts)
                        data["votes"] += sum(votes)
                        for i, n in enumerate(votes):
                            bins[i] += n
                        notes.extend(texts)
                        if page*PAGE>=total:
                            flush(gid, states.pop(gid), public)
                    if requests==1 or page%50==0 or not states:
                        for gid, state in states.items():
                            flush(gid,state,public)
                        publish()
                        print(f"Saved through page {page}, {len(states)} still active",flush=True)
                    page += 1
            finally:
                for gid,state in states.items():
                    flush(gid,state,public)
                publish()
    print(f"Saved ratings after {requests} batched pages",flush=True)

if __name__=="__main__":
    sync(os.environ["BGG_TOKEN"])
