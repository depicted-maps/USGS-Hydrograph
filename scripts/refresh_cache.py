"""Two-tier USGS observation cache. Standard library only; schema 1 compatible."""
import argparse
import datetime as dt
import json
import math
import os
import re
import time
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit, parse_qsl
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
BASE = 'https://api.waterdata.usgs.gov/ogcapi/v1/collections/continuous/items'
PILOT = ('01117430','01117500','01117800','01118000','01118500')
UNITS = {'00065':'ft','00060':'ft^3/s'}
UTC = dt.timezone.utc
class StopRun(Exception): pass
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None
OPENER = build_opener(NoRedirect())

def now(): return dt.datetime.now(UTC)
def stamp(): return now().isoformat()
def ms(t): return int(t.timestamp()*1000)
def age(value, at):
    if not value: return float('inf')
    return max(0,(at-dt.datetime.fromisoformat(value.replace('Z','+00:00'))).total_seconds())
def safe_url(url):
    p=urlsplit(url)
    if p.scheme!='https' or p.netloc!='api.waterdata.usgs.gov' or p.path!=urlsplit(BASE).path:
        raise ValueError('Unexpected pagination endpoint')
    return urlunsplit((p.scheme,p.netloc,p.path,urlencode([(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True) if k.lower()!='api_key']),''))

class Client:
    def __init__(self,key): self.key=key; self.count=0; self.started=time.monotonic()
    def get(self,url,body=None):
        headers={'X-Api-Key':self.key,'Accept':'application/json'}
        if body is not None: headers['Content-Type']='application/query-cql-json'
        for attempt in range(2):
            if self.count>=120 or time.monotonic()-self.started>420: raise StopRun('Run budget reached')
            self.count+=1; time.sleep(.25)
            try:
                with OPENER.open(Request(safe_url(url),data=body,headers=headers),timeout=25) as r:
                    remaining=r.headers.get('X-RateLimit-Remaining','')
                    if remaining.isdigit() and int(remaining)<30: raise StopRun('USGS quota reserve reached')
                    return json.load(r)
            except HTTPError as e:
                if e.code in (401,403,429): raise StopRun(f'USGS HTTP {e.code}') from None
                if e.code not in (500,502,503,504) or attempt: raise ValueError(f'USGS HTTP {e.code}') from None
            except (URLError,TimeoutError):
                if attempt: raise ValueError('Network retrieval failed') from None
            time.sleep(2)

def next_link(data):
    links=[x.get('href') for x in data.get('links',[]) if x.get('rel')=='next']
    if len(links)>1 or (links and not links[0]):
        raise ValueError('Invalid pagination links')
    return links[0] if links else None

def scoped_page_url(url,filters):
    # Follow the server-provided cursor/offset, never invent a next page.
    # Keep the original scope explicit if a next link omits a query filter.
    # Reject conflicting or duplicate scope values rather than widening the query.
    p=urlsplit(safe_url(url))
    pairs=parse_qsl(p.query,keep_blank_values=True)
    for k,v in filters.items():
        values=[value for key,value in pairs if key==k]
        if values and values!=[v]:
            raise ValueError(f'Conflicting pagination filter: {k}')
        if not values:
            pairs.append((k,v))
    return urlunsplit((p.scheme,p.netloc,p.path,urlencode(pairs),''))

def read_page(data,groups,invalid,stations,codes,page):
    if not isinstance(data.get('features'),list):
        raise ValueError('Invalid features response')
    for f in data['features']:
        p=f.get('properties') or {}
        loc=p.get('monitoring_location_id','')
        s=loc[5:] if isinstance(loc,str) and loc.startswith('USGS-') else ''
        c=str(p.get('parameter_code'))
        if s not in stations or c not in codes:
            raise ValueError(f'Unexpected observation identity: page={page}; station={loc!r}; parameter={c!r}; expected_stations={stations!r}; expected_parameters={list(codes)!r}')
        try:
            t=dt.datetime.fromisoformat(p['time'].replace('Z','+00:00'))
            v=float(p['value'])
            sid=p['time_series_id']
            if t.tzinfo is None or not math.isfinite(v) or v<=-999999:
                continue
            if not sid or p.get('unit_of_measure')!=UNITS[c]:
                invalid.add((s,c))
                continue
            g=groups[s][c].setdefault(sid,{})
            k=ms(t)
            if k in g and g[k]!=v:
                invalid.add((s,c))
            g[k]=v
        except (KeyError,ValueError,TypeError,AttributeError):
            continue

def collect_single(client,station,code,window,interval,groups,invalid):
    # Simple GET query. The station and parameter are URL query arguments,
    # not a POST body that can disappear on the next page.
    filters={'monitoring_location_id':'USGS-'+station,
             'parameter_code':code,'datetime':interval}
    url=BASE+'?'+urlencode({'f':'json','limit':1000,**filters})
    seen=set()
    count=0
    while url:
        url=scoped_page_url(url,filters)
        # Canonical ordering also catches a repeated cursor with reordered fields.
        p=urlsplit(url)
        identity=urlunsplit((p.scheme,p.netloc,p.path,
                             urlencode(sorted(parse_qsl(p.query,keep_blank_values=True))),''))
        if identity in seen or len(seen)>=60:
            raise ValueError(f'Incomplete pagination: station={station}; parameter={code}; page={len(seen)+1}')
        seen.add(identity)
        data=client.get(url)
        read_page(data,groups,invalid,[station],[code],len(seen))
        count+=len(data['features'])
        nxt=next_link(data)
        if nxt and not data['features']:
            raise ValueError(f'Empty page with continuation: station={station}; parameter={code}; page={len(seen)}')
        url=urljoin(url,nxt) if nxt else None
    print(station,code,'PAGINATION',window,'pages',len(seen),'observations',count,flush=True)

def collect(client,stations,window):
    groups={s:{c:{} for c in UNITS} for s in stations}
    invalid=set()
    # The short poll normally fits on a single page; retain its efficient POST.
    # Never follow a POST next link as an unfiltered GET. If a recent poll
    # requires more pages, restart it using explicit single-series GET queries.
    if window=='PT2H':
        body=json.dumps({'op':'and','args':[{'op':'in','args':[{'property':'monitoring_location_id'},['USGS-'+s for s in stations]]},{'op':'in','args':[{'property':'parameter_code'},list(UNITS)]}]}).encode()
        url=BASE+'?'+urlencode({'f':'json','time':window,'limit':1000})
        data=client.get(safe_url(url),body)
        read_page(data,groups,invalid,stations,UNITS,1)
        if not next_link(data):
            return format_collection(groups,invalid)
        print('RECENT POLL PAGINATION: restarting with scoped GET queries',flush=True)
        groups={s:{c:{} for c in UNITS} for s in stations}
        invalid=set()
    elif window!='P14D':
        raise ValueError(f'Unsupported collection window: {window}')
    # Freeze the interval once for the entire group so page boundaries do
    # not shift while the collector follows pagination links.
    end=now().replace(microsecond=0)
    start=end-(dt.timedelta(hours=2) if window=='PT2H' else dt.timedelta(days=14))
    interval=start.isoformat().replace('+00:00','Z')+'/'+end.isoformat().replace('+00:00','Z')
    for station in stations:
        for code in UNITS:
            collect_single(client,station,code,window,interval,groups,invalid)
    return format_collection(groups,invalid)

def format_collection(groups,invalid):
    return {s:{c:None if (s,c) in invalid else [{'id':sid,'unit':UNITS[c],'points':sorted(g.items())} for sid,g in sorted(series.items())] for c,series in codes.items()} for s,codes in groups.items()}

def merge(prior,incoming,at):
    cutoff=ms(at-dt.timedelta(days=14)); groups={g['id']:dict(g['points']) for g in prior}
    for g in incoming: groups.setdefault(g['id'],{}).update(g['points'])
    result=[{'id':sid,'unit':incoming[0]['unit'],'points':sorted((t,v) for t,v in points.items() if cutoff<=t<=ms(at+dt.timedelta(minutes=5)))} for sid,points in sorted(groups.items())]
    return [g for g in result if g['points']]

def load_inventory():
    inventory=json.loads((ROOT/'scripts/regional_stations.json').read_text()); known=json.loads((ROOT/'stations.json').read_text())
    if not isinstance(inventory,dict) or set(inventory)!=set(known) or any(not re.fullmatch(r'[0-9]{8,15}',s) or v['state'] not in ('RI','MA','CT') for s,v in inventory.items()): raise ValueError('Inventory mismatch')
    return inventory

def load(s):
    path=ROOT/'cache'/f'{s}.json'
    d=json.loads(path.read_text()) if path.exists() else {'schema':1,'station':s,'parameters':{}}
    if d.get('schema')!=1 or d.get('station')!=s or not isinstance(d.get('parameters'),dict): raise ValueError('Cache identity mismatch')
    return d

def save(s,d):
    path=ROOT/'cache'/f'{s}.json'; tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(d,separators=(',',':')),encoding='utf-8'); tmp.replace(path)

def due(s,d,inventory,at):
    # Tolerance avoids skipping a nominal slot because prior execution started late.
    interval=10 if inventory[s]['state']=='RI' else 30
    return age(d.get('poll_attempted_at'),at)>=(interval-2)*60

def needs_history(d,at):
    if age(d.get('history_attempted_at'),at)<6*3600: return False
    if not d.get('history_completed_at'): return True
    return age(d.get('history_completed_at'),at)>=24*3600

def batches(seq,n):
    for i in range(0,len(seq),n): yield seq[i:i+n]

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--mode',choices=['pilot','production'],default='pilot'); args=parser.parse_args()
    print('Collector revision: scoped GET pagination v1.1',flush=True)
    inv=load_inventory(); key=os.environ.get('USGS_API_KEY','').strip()
    if not key: raise SystemExit('Missing USGS_API_KEY secret')
    (ROOT/'cache').mkdir(exist_ok=True); client=Client(key); at=now()
    ids=list(PILOT) if args.mode=='pilot' else sorted(inv,key=lambda s:(inv[s]['state']!='RI',s))
    cache={s:load(s) for s in ids}; selected=[s for s in ids if args.mode=='pilot' or due(s,cache[s],inv,at)]
    failures=0; unavailable=0; stopped=False
    def run_group(group,window,history=False):
        nonlocal failures,unavailable,stopped
        try: results=collect(client,group,window)
        except StopRun as e: print(str(e),flush=True); stopped=True; failures+=1; return
        except Exception as e:
            detail = str(e).replace(client.key, '[REDACTED]') if client.key else str(e)
            print('GROUP FAILED',','.join(group),window,type(e).__name__,detail,flush=True); failures+=1; return
        for s in group:
            d=cache[s]; success=True; had_data=False
            d['history_attempted_at' if history else 'poll_attempted_at']=stamp()
            for c,incoming in results[s].items():
                prior=d['parameters'].get(c,{}); expected=inv[s]['prior_stage_status' if c=='00065' else 'prior_flow_status']
                if not incoming:
                    d['parameters'][c]={**prior,'error':'Invalid series or unit' if incoming is None else 'No observations in requested window; prior data retained','attempted_at':stamp()}
                    if incoming is None:
                        failures+=1; success=False
                    else:
                        unavailable+=1
                        if expected=='AVAILABLE': success=False
                    print(s,c,'INVALID' if incoming is None else 'NO_DATA',flush=True); continue
                merged=merge(prior.get('series',[]),incoming,now())
                if not merged:
                    failures+=1; success=False; print(s,c,'EMPTY_MERGE',flush=True); continue
                latest=max(t for g in merged for t,v in g['points']); had_data=True
                d['parameters'][c]={'retrieved_at':stamp(),'series':merged,'error':None}
                print(s,c,'PASS',window,'latest',dt.datetime.fromtimestamp(latest/1000,UTC).isoformat(),flush=True)
            if history and success and had_data: d['history_completed_at']=stamp()
            save(s,d)
    # Short overlapping polls are first priority. Historical acquisition is separate,
    # bounded and oldest-attempt-first so missing sites cannot starve other stations.
    for group in batches(selected,10):
        run_group(group,'PT2H')
        if stopped: break
    history=sorted((s for s in ids if needs_history(cache[s],at)),key=lambda s:(bool(cache[s].get('history_completed_at')),cache[s].get('history_attempted_at',''),inv[s]['state']!='RI',s))
    if not stopped:
        for group in batches(history[:(5 if args.mode=='pilot' else 8)],2):
            run_group(group,'P14D',True)
            if stopped: break
    print(f'Mode: {args.mode}; selected: {len(selected)}; requests: {client.count}; failures: {failures}; unavailable series: {unavailable}',flush=True)
    return int(bool(failures))

if __name__=='__main__': raise SystemExit(main())
