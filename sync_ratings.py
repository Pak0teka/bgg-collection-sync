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
                          "country": ""})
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

def profiles(counts, token, public, limit, deadline):
    import hmac
    from urllib.parse import urlencode
    # Public progress uses opaque keys. Usernames and countries stay encrypted.
    path=ROOT/'profiles.json'
    state=json.loads(path.read_text()) if path.exists() else {'blocks':[], 'games':{},'checked':{}}
    checked=state['checked']
    changes=[]
    calls=0
    def xml(path):
        nonlocal calls
        time.sleep(5.5)
        calls+=1
        req=urllib.request.Request('https://boardgamegeek.com/xmlapi2/'+path,headers={'User-Agent':'PAKOTECA/2.0','Authorization':'Bearer '+token})
        try:
            with urllib.request.urlopen(req,timeout=25) as r:
                return ET.fromstring(r.read())
        except urllib.error.HTTPError as error:
            if error.code==429:
                time.sleep(min(300,integer(error.headers.get('Retry-After'),60)))
            raise
    def save():
        if changes:
            key=int(time.time()*1000)
            payload=dict(updated=stamp(),block=key,profiles=changes)
            (ROOT/f'people-{key}.json').write_text(json.dumps(encrypt(payload,public,b'pakoteca-profiles-v1'),separators=(',',':')))
            state['blocks'].append(key)
            changes.clear()
        path.write_text(json.dumps(state,separators=(',',':')))
        (ROOT/'people.json').write_text(json.dumps({'blocks':state['blocks'],'count':len(checked),'updated':stamp()},separators=(',',':')))
    def ready():
        return calls<limit and time.monotonic()<deadline
    def lookup(name):
        key=hmac.new(token.encode(),b'pakoteca-country-v1:'+name.casefold().encode(),'sha256').hexdigest()[:32]
        if time.time()-checked.get(key,0)<180*86400: return True
        if not ready(): return False
        try:
            profile=xml('user?'+urlencode({'name':name}))
        except urllib.error.HTTPError as error:
            if error.code==404: return True
            raise
        if profile.tag!='user' or not profile.get('id') or profile.get('name','').casefold()!=name.casefold():
            return True
        field=profile.find('country')
        if field is None: return True
        changes.append([name,field.get('value','').strip()[:100]])
        checked[key]=int(time.time())
        return True
    # Walk comment pages from both ends. Inactive and hidden profiles must not
    # prevent checking the remaining authors on the page.
    completed={gid:manifest(gid).get('complete',{}) for gid in counts}
    candidates=[gid for gid,row in completed.items() if row.get('comments',0)]
    def priority(gid):
        rec=state['games'].get(str(gid),{})
        changed=bool(rec and rec.get('generation')!=completed[gid]['generation'])
        return (0 if changed else 1 if not rec and gid in (167791,102681,449774) else 2,
                rec.get('last',0),counts[gid])
    try:
        for gid in sorted(candidates,key=priority):
            if not ready(): break
            rec=state['games'].setdefault(str(gid),{})
            generation=completed[gid]['generation']
            if rec.get('generation')!=generation:
                rec.clear()
                rec.update(generation=generation)
            if rec.get('done'):
                if time.time()-rec['last']<90*86400: continue
                rec.clear()
                rec.update(generation=generation)
            low=rec.get('low',1)
            high=rec.get('high')
            page=high if high and rec.get('back',False) else low
            rec['last']=int(time.time())
            group=xml(f'thing?id={gid}&comments=1&pagesize=100&page={page}').find('item/comments')
            if group is None or integer(group.get('page'),page)!=page: continue
            try:
                total,_,notes=read_page(group,page)
            except ValueError:
                continue
            last=max(1,(total+PAGE-1)//PAGE)
            if high is None: high=last
            elif high>last: high=last
            rec['high']=high
            for note in notes:
                if note['user'] and not lookup(note['user']): break
            else:
                if rec.get('back',False):
                    high=min(high,page-1)
                else:
                    low+=1
                rec.update(low=low,high=high,done=low>high,back=not rec.get('back',False))
            if len(changes)>=50:
                save()
                publish()
    except (OSError,ValueError,ET.ParseError):
        print('Profile lookups paused, keeping confirmed countries',flush=True)
    finally:
        save()
    return calls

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
        if token and budget>1:
            daily=(ROOT/'maintenance.json').exists()
            cap=300 if daily else 90
            if daily and not any(True for _ in plan(counts)):
                cap=budget-1
            profile_deadline=min(deadline,time.monotonic()+(3600 if daily else 900)) if cap!=budget-1 else deadline
            requests+=profiles(counts,token,public,min(cap,budget-1),profile_deadline)
            checkpoint()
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
    finally:
        checkpoint(False)
    print(f"Saved ratings after {requests} calls",flush=True)

if __name__=="__main__":
    sync(os.environ["BGG_TOKEN"])
