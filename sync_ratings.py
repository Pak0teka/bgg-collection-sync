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
        for _ in range(3):
            subprocess.run(["git","fetch","origin","main"],check=True)
            subprocess.run(["git","-c","user.name=github-actions[bot]","-c","user.email=41898282+github-actions[bot]@users.noreply.github.com","rebase","FETCH_HEAD"],check=True)
            if not subprocess.run(["git","push","origin","HEAD:main"]).returncode: return
        raise RuntimeError("Unable to publish ratings")

def report(counts, errors, running):
    games = {}
    for gid, size in counts.items():
        doc = manifest(gid)
        active, done = doc.get('building'), doc.get('complete')
        row = done or active or {}
        games[gid] = dict(state='error' if gid in errors else 'complete' if done else 'active' if active else 'waiting',
                          votes=row.get('votes',0), total=row.get('total',size),
                          comments=row.get('comments',0), updated=row.get('updated'),
                          refreshing=bool(active and done), recent=doc.get('recent'))
    (ROOT/'status.json').write_text(json.dumps(dict(games=games, updated=stamp(), running=running),separators=(',',':')))

def recent(gid, public):
    # The public recent feed is supplemental. Never forward the XML credential.
    url=f'https://api.geekdo.com/api/collections?objecttype=thing&objectid={gid}&comment=1&sort=comment_tstamp'
    time.sleep(5.3)
    with urllib.request.urlopen(urllib.request.Request(url,headers={'Accept':'application/json','User-Agent':'PAKOTECA/2.0'}),timeout=24) as res:
        source=json.load(res)
    doc=manifest(gid)
    rows=source['items']
    if not isinstance(rows,list) or (not rows and int(source['config']['numitems'])):
        raise ValueError()
    import hashlib
    seen=doc.get('seen',[])
    notes=[]
    keys=[]
    for item in rows:
        try:
            rating=float(item.get('rating') or 0)
        except (ValueError,TypeError):
            continue
        user=item.get('user') or {}
        text=(((item.get('textfield') or {}).get('comment') or {}).get('value') or '').strip()
        if not (1<=rating<=10 and text and user.get('username')):
            continue
        iso=user.get('isocountry') or ('ES' if user.get('country') in ('Spain','España') else '')
        row=dict(user=user['username'],text=text,note=rating,country=iso.upper(),date=item.get('comment_tstamp') or '')
        key=hashlib.sha256(json.dumps(row,sort_keys=True).encode()).hexdigest()
        keys.append(key)
        if key not in seen:
            notes.append(row)
    if notes:
        gen=int(time.time())*1000
        payload=dict(updated=stamp(),gameId=gid,generation=gen,page=1,comments=notes,bins=[0]*10)
        (ROOT/f'{gid}-{gen}-1.json').write_text(json.dumps(encrypt(payload,public,CONTEXT),separators=(',',':')))
        doc.setdefault('changes',[]).append(gen)
        while len(doc['changes'])>40:
            oldest=doc['changes'].pop(0)
            (ROOT/f'{gid}-{oldest}-1.json').unlink(missing_ok=True)
    doc.update(seen=keys,recent=stamp())
    (ROOT/f'{gid}.json').write_text(json.dumps(doc,separators=(',',':')))

def age(stamp_value):
    return (datetime.now(timezone.utc)-datetime.fromisoformat(stamp_value)).days if stamp_value else 99999

def plan(counts):
    fresh, continuing, refresh = [], {}, []
    for gid,size in counts.items():
        doc=manifest(gid)
        active,done=doc.get('building'),doc.get('complete')
        if active:
            continuing.setdefault(active['page']+1,[]).append(gid)
        elif not done:
            fresh.append(gid)
        else:
            changed=size!=done.get('reference')
            days=(7 if size<=1000 else 21 if size<=10000 else 45) if changed else 90
            if age(done['updated'])>=days:
                refresh.append(gid)
    def batches(ids):
        ids.sort(key=lambda i:(i!=449774,counts[i]))
        for pos in range(0,len(ids),20):
            yield 1,ids[pos:pos+20]
    new=list(batches(fresh))
    for pos in range(0,min(20,len(new))):
        yield new[pos]
    # Share the daily window between unfinished games and the smallest new titles.
    for page,ids in sorted(continuing.items(),reverse=True):
        ids.sort(key=lambda i:(i!=167791,counts[i]))
        for pos in range(0,len(ids),20):
            yield page,ids[pos:pos+20]
    yield from new[20:]
    yield from batches(refresh)

def sync(token, budget=1500):
    ROOT.mkdir(exist_ok=True)
    public = Path("pakoteca-history-public.pem").read_text()
    games = json.loads(Path("collection.json").read_text())["games"]
    counts = {int(g["id"]):integer((g.get("public") or {}).get("usersrated"),0) for g in games}
    deadline=time.monotonic()+3*3600
    requests=0
    errors=set()
    def checkpoint(running=True):
        report(counts,errors,running)
        publish()
    checkpoint()
    try:
        # Scan the newest page only, cycling older checks and the two initial examples.
        if token:
            candidates=sorted(counts,key=lambda i:(i not in (449774,167791),manifest(i).get('recent',''),counts[i]))
            for pos,gid in enumerate(candidates[:2]):
                if time.monotonic()>=deadline or requests>=budget: break
                if age(manifest(gid).get('recent'))<1: continue
                requests+=1
                try:
                    recent(gid,public)
                    if pos==1: checkpoint()
                except (OSError,ValueError,KeyError,AttributeError,TypeError):
                    print("Recent feed unavailable, continuing XML snapshots",flush=True)
                    if pos>=1: break
            checkpoint()
            if not any(True for _ in plan(counts)):
                for gid in candidates[2:]:
                    if time.monotonic()>=deadline or requests>=budget: break
                    if age(manifest(gid).get("recent"))<1: continue
                    requests+=1
                    try: recent(gid,public)
                    except (OSError,ValueError,KeyError,AttributeError,TypeError): break
                    if requests%25==0: checkpoint()
        extended=False
        for first,batch in plan(counts):
            if time.monotonic()>=deadline or requests>=budget: break
            states={}
            for gid in batch:
                index=manifest(gid)
                data=index.get('building') or dict(page=0,generation=int(time.time()),parts=[],reference=counts[gid],comments=0,votes=0)
                states[gid]=(index,data,[0]*10,[])
            page=first
            try:
                while states and requests<budget and time.monotonic()<deadline:
                    groups_xml=fetch(list(states),page,token)
                    requests+=1
                    for gid in list(states):
                        _,data,bins,notes=states[gid]
                        try:
                            total,votes,texts=read_page(groups_xml[gid],page)
                        except (KeyError,ValueError):
                            errors.add(gid)
                            flush(gid,states.pop(gid),public)
                            continue
                        data.update(page=page,total=total,dirty=True)
                        data["comments"]+=len(texts)
                        data["votes"]+=sum(votes)
                        for i,n in enumerate(votes): bins[i]+=n
                        notes.extend(texts)
                        if page*PAGE>=total:
                            flush(gid,states.pop(gid),public)
                    if page%25==0 and states:
                        for gid,state in states.items(): flush(gid,state,public)
                        checkpoint()
                    page+=1
            except RuntimeError:
                errors.update(states)
                raise
            finally:
                for gid,state in states.items(): flush(gid,state,public)
            checkpoint()
            if token and not extended:
                extended=True
                for gid in candidates[2:60]:
                    if time.monotonic()>=deadline or requests>=budget: break
                    if age(manifest(gid).get('recent'))<1: continue
                    requests+=1
                    try:
                        recent(gid,public)
                    except (OSError,ValueError,KeyError,AttributeError,TypeError):
                        break
                checkpoint()
    finally:
        checkpoint(False)
    print(f"Saved ratings after {requests} calls",flush=True)

if __name__=="__main__":
    sync(os.environ["BGG_TOKEN"])
