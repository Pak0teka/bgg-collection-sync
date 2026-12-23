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

class StopTurn(Exception):
    pass

class BGGStop(Exception):
    def __init__(self,error):
        from email.utils import parsedate_to_datetime
        self.code=error.code
        retry=(error.headers or {}).get('Retry-After','')
        try:
            until=time.time()+int(retry)
        except ValueError:
            try: until=parsedate_to_datetime(retry).timestamp()
            except (TypeError,ValueError,OverflowError): until=0
        self.until=int(max(time.time()+3600,until))

calls_left=None
stop_at=None
def wait_for_request(delay):
    global calls_left
    if calls_left is not None:
        if calls_left<=0 or time.monotonic()+delay>=stop_at: raise StopTurn()
        calls_left-=1
    time.sleep(delay)

def window(now,daily):
    # Protect the separate collection task at 05:23 UTC, even on delayed runs.
    seconds=now.hour*3600+now.minute*60+now.second
    if 16200<=seconds<24420:return 0
    return min(7200 if daily else 12600,(16200-seconds)%86400)

def fetch(ids, page, token):
    url = ("https://boardgamegeek.com/xmlapi2/thing?ratingcomments=1&pagesize=100"
           f"&page={page}&id=" + ",".join(map(str, ids)))
    for delay in (10, 30, 90):
        wait_for_request(delay)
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
            if error.code in (401,403,429) or (error.headers or {}).get('Retry-After'):
                raise BGGStop(error) from None
            if error.code not in (500, 502, 503, 504):
                raise RuntimeError(f"BGG returned HTTP {error.code}") from None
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

def report(counts, errors, running, progress):
    games = {}
    for gid, size in counts.items():
        doc = manifest(gid)
        active, done = doc.get('building'), doc.get('complete')
        row = done or active or {}
        games[gid] = dict(state='error' if gid in errors else 'complete' if done else 'active' if active else 'waiting',
                          votes=row.get('votes',0), total=row.get('total',size),
                          comments=row.get('comments',0), updated=row.get('updated'),
                          refreshing=bool(active and done), recent=doc.get('recent'))
    (ROOT/'status.json').write_text(json.dumps(dict(games=games, updated=stamp(), running=running, progress=progress),separators=(',',':')))

class AuthorQueue:
    """Encrypted, append-only batches. A token change falls back to XML discovery."""
    def __init__(self, token):
        import hmac
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.exceptions import InvalidTag
        self.path=ROOT/'profiles.json'
        self.state=json.loads(self.path.read_text()) if self.path.exists() else dict(blocks=[],games={},checked={})
        self.checked=self.state['checked']
        self.profile_issues=set()
        self.processed=0
        self.new_authors=0
        self.cipher=AESGCM(hmac.digest(token.encode(),b'pakoteca-author-spool-v1','sha256'))
        self.identity=lambda name:hmac.new(token.encode(),b'pakoteca-country-v1:'+name.casefold().encode(),'sha256').hexdigest()[:32]
        self.pending={}
        self.buffer=[]
        self.batches={}
        try:
            for tag in self.state.get('queue',[]):
                raw=(ROOT/(tag+'.bin')).read_bytes()
                names=json.loads(self.cipher.decrypt(raw[:12],raw[12:],tag.encode()))
                self.batches[tag]=[self.identity(name) for name in names]
                for name in names:
                    if not self.known(name):
                        self.pending[self.identity(name)]=name
        except (InvalidTag,FileNotFoundError):
            self.pending.clear()
            self.batches.clear()
            self.state['games']={}
            self.state['rescan']=True

    def known(self,name):
        return time.time()-self.checked.get(self.identity(name),0)<180*86400

    def add(self,notes):
        for note in notes:
            name=note['user'].strip()
            if name and not self.known(name):
                key=self.identity(name)
                if key not in self.pending:
                    self.pending[key]=name
                    self.buffer.append(name)
                    if key not in self.checked: self.new_authors+=1

    def save(self):
        if self.buffer:
            tag='authors-'+os.urandom(12).hex()
            nonce=os.urandom(12)
            data=json.dumps(self.buffer).encode()
            (ROOT/(tag+'.bin')).write_bytes(nonce+self.cipher.encrypt(nonce,data,tag.encode()))
            self.batches[tag]=[self.identity(name) for name in self.buffer]
            self.buffer.clear()
        for tag,keys in list(self.batches.items()):
            if not any(k in self.pending for k in keys):
                (ROOT/(tag+'.bin')).unlink(missing_ok=True)
                del self.batches[tag]
        self.state['queue']=list(self.batches)
        self.path.write_text(json.dumps(self.state,separators=(',',':')))
        (ROOT/'people.json').write_text(json.dumps(dict(blocks=self.state['blocks'],count=len(self.checked),updated=stamp()),separators=(',',':')))

    def remaining(self,counts):
        return sum(1 for gid in counts if not self.done(gid))

    def done(self,gid):
        row=manifest(gid).get('complete')
        if not row:return False
        rec=self.state['games'].get(str(gid),{})
        return not row['comments'] or (rec.get('done') and rec.get('generation')==row['generation'])

def profiles(counts, token, public, limit, deadline, queue, checkpoint):
    from urllib.parse import urlencode
    state=queue.state
    checked=queue.checked
    changes=[]
    calls=0
    def xml(path):
        nonlocal calls
        wait_for_request(10)
        calls+=1
        req=urllib.request.Request('https://boardgamegeek.com/xmlapi2/'+path,headers={'User-Agent':'PAKOTECA/2.0','Authorization':'Bearer '+token})
        try:
            with urllib.request.urlopen(req,timeout=25) as r:
                return ET.fromstring(r.read())
        except urllib.error.HTTPError as error:
            if error.code in (401,403,429) or (error.headers or {}).get('Retry-After'):
                raise BGGStop(error) from None
            raise
    def save():
        if changes:
            key=max(int(time.time()*1000),max(state['blocks'],default=0)+1)
            payload=dict(updated=stamp(),block=key,profiles=changes)
            (ROOT/f'people-{key}.json').write_text(json.dumps(encrypt(payload,public,b'pakoteca-profiles-v1'),separators=(',',':')))
            state['blocks'].append(key)
            changes.clear()
        queue.save()
    def ready():
        return calls<limit and time.monotonic()<deadline
    def lookup(name):
        try:
            profile=xml('user?'+urlencode({'name':name}))
        except urllib.error.HTTPError as error:
            if error.code!=404: raise
            profile=None
        country=''
        if profile is not None:
            if profile.tag!='user': raise ValueError('Profile response unavailable')
            if profile.get('id') and profile.get('name','').casefold()==name.casefold():
                field=profile.find('country')
                if field is not None:country=field.get('value','').strip()[:100]
        queue.processed+=1
        changes.append([name,country])
        checked[queue.identity(name)]=int(time.time())
    def drain():
        for key in list(queue.pending):
            if not ready():break
            lookup(queue.pending[key])
            del queue.pending[key]
            if len(changes)>=50 or (calls==5 and not state.get("firstResume")):
                state["firstResume"]=True
                save()
                checkpoint()
    # Previously encrypted snapshots cannot be decrypted by the public runner.
    # Scan only their comment pages, once, then persist unique names for resumption.
    completed={gid:manifest(gid).get('complete',{}) for gid in counts}
    candidates=[gid for gid,row in completed.items() if row.get('comments',0)]
    def priority(gid):
        rec=state['games'].get(str(gid),{})
        changed=bool(rec and rec.get('generation')!=completed[gid]['generation'])
        return (0 if changed else 1 if not rec and gid in (167791,102681,449774) else 2,
                rec.get('last',0),counts[gid])
    try:
        drain()
        candidates=sorted(candidates,key=priority)
        for gid in candidates:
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
            if group is None or integer(group.get('page'),page)!=page:
                queue.profile_issues.add(gid)
                continue
            try:
                total,_,notes=read_page(group,page)
            except ValueError:
                queue.profile_issues.add(gid)
                continue
            last=max(1,(total+PAGE-1)//PAGE)
            if high is None: high=last
            elif high>last: high=last
            rec['high']=high
            queue.add(notes)
            if rec.get('back',False):
                high=min(high,page-1)
            else:
                low+=1
            rec.update(low=low,high=high,done=low>high,back=not rec.get('back',False))
            if not rec.get('done'): candidates.append(gid)
            drain()
            if calls%25==0:
                save()
                checkpoint()
    except (OSError,ValueError,ET.ParseError) as exc:
        queue.profile_code=getattr(exc,'code',None)
        queue.paused=True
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

def sync(token, budget=None):
    ROOT.mkdir(exist_ok=True)
    public = Path("pakoteca-history-public.pem").read_text()
    games = json.loads(Path("collection.json").read_text())["games"]
    counts = {int(g["id"]):integer((g.get("public") or {}).get("usersrated"),0) for g in games}
    marker=ROOT/'maintenance.json'
    daily=marker.exists()
    started=time.monotonic()
    global calls_left,stop_at
    duration=window(datetime.now(timezone.utc),daily) if budget is None else 12600
    previous=ROOT/'status.json'
    prior=json.loads(previous.read_text()) if previous.exists() else {}
    last=prior.get('progress',{})
    if not duration or last.get('retryAt',0)>time.time() or last.get('http') in (401,403):
        print('Protected interval or authorization hold. No BGG requests.')
        return
    deadline=stop_at=started+duration
    if budget is None:budget=680 if daily else 1200
    calls_left=budget
    queue=AuthorQueue(token)
    requests=0
    errors=set()
    progress=dict(started=stamp(),phase='profiles',continuous=not daily)
    # Retain exactly one closed turn, never a nested chain of previous reports.
    if last.get('started'):
        snapshot=dict(started=last['started'],ended=prior.get('updated'),
                      partial=bool(prior.get('running') or prior.get('suspended') or last.get('http') or last.get('failed')))
        for key in ('http','failed','paused','failureType','profileCode','profileIssues','errorPhase','retryAt','failureCode'):
            if last.get(key): snapshot[key]=last[key]
        snapshot['errorGames']=[int(k) for k,r in prior.get('games',{}).items() if r.get('state')=='error']
        if prior.get('running') and not prior.get('suspended'): snapshot['unfinished']=True
        if 'tally' in last:
            snapshot['tally']=last['tally']
        else:
            rows=prior.get('games',{}).values()
            snapshot['totals']=dict(games=sum(r.get('state')=='complete' for r in rows),
                votes=sum(r.get('votes',0) for r in rows),comments=sum(r.get('comments',0) for r in rows),
                authors=last.get('identified'),profiles=last.get('checked'))
        progress['previous']=snapshot
    tally=progress['tally']=dict(games=0,votes=0,comments=0,authors=0,profiles=0)
    start_count=len(queue.checked)
    start_votes=0
    for gid in counts:
        doc=manifest(gid)
        start_votes+=(doc.get('complete') or doc.get('building') or {}).get('votes',0)
    def checkpoint(running=True):
        queue.save()
        tally.update(authors=queue.new_authors,profiles=queue.processed)
        progress.update(profileIssues=sorted(queue.profile_issues),profileCode=getattr(queue,'profile_code',None))
        progress.update(seconds=int(time.monotonic()-started),startVotes=start_votes,
                        paused=getattr(queue,'paused',False),pending=len(queue.pending),checked=len(queue.checked),startChecked=start_count,
                        identified=len(queue.checked.keys()|queue.pending.keys()))
        report(counts,errors,running,progress)
        publish()
    checkpoint()
    try:
        # Keep a share for countries, then give any idle time to the other queue.
        if token and budget>1:
            cap=300 if daily else 90
            requests+=profiles(counts,token,public,min(cap,budget-1),
                               min(deadline,time.monotonic()+(3600 if daily else 900)),queue,checkpoint)
            checkpoint()
        progress['phase']='ratings'
        for first,batch in plan(counts):
            if time.monotonic()>=deadline or requests>=budget: break
            states={}
            for gid in batch:
                index=manifest(gid)
                data=index.get('building') or dict(page=0,tracked=True,generation=int(time.time()),parts=[],reference=counts[gid],comments=0,votes=0)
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
                        tally['comments']+=len(texts)
                        tally['votes']+=sum(votes)
                        if page*PAGE>=total: tally['games']+=1
                        data["comments"]+=len(texts)
                        data["votes"]+=sum(votes)
                        for i,n in enumerate(votes): bins[i]+=n
                        notes.extend(texts)
                        queue.add(texts)
                        if data.get("tracked") and page*PAGE>=total:
                            queue.state["games"][str(gid)]=dict(done=True,generation=data["generation"],last=int(time.time()))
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
        progress['phase']='profiles'
        if token and not getattr(queue,'paused',False) and requests<budget and time.monotonic()<deadline:
            checkpoint()
            requests+=profiles(counts,token,public,budget-requests,deadline,queue,checkpoint)
        left=queue.remaining(counts)
        progress['unscanned']=left
        if not daily and counts and not left and not queue.pending:
            marker.write_text(json.dumps(dict(completed=stamp())))
            progress['continuous']=False
    except StopTurn:
        pass
    except BGGStop as hold:
        progress.update(http=hold.code,retryAt=hold.until,errorPhase=progress['phase'])
        print('BGG requested stop, HTTP',hold.code,flush=True)
    except Exception as exc:
        progress.update(failed=True,errorPhase=progress['phase'])
        if isinstance(exc,RuntimeError) and str(exc).startswith('BGG returned HTTP '):
            progress.update(failureType='http',failureCode=integer(str(exc).split()[-1],0))
        elif str(exc)=='BGG unavailable':progress['failureType']='unavailable'
        elif isinstance(exc,subprocess.CalledProcessError) or str(exc)=='Unable to publish ratings':progress['failureType']='publish'
        else:progress['failureType']='other'
        raise
    finally:
        calls_left=None
        progress['phase']='waiting'
        checkpoint(False)
    print(f"Saved ratings after {requests} calls",flush=True)

if __name__=="__main__":
    sync(os.environ["BGG_TOKEN"])
