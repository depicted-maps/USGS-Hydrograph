"""Refresh public observation snapshots; never publish API credentials."""
import datetime as dt
import json
import os
import re
import time
import math
import argparse
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit, parse_qsl, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError

BASE = 'https://api.waterdata.usgs.gov/ogcapi/v1/collections/continuous/items'
ROOT = Path(__file__).resolve().parents[1]
STATIONS = ('01117430', '01117500', '01117800', '01118000', '01118500')
CODES = ('00065', '00060')
class StopRun(Exception): pass
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs): return None
OPENER = build_opener(NoRedirect())

def timestamp(): return dt.datetime.now(dt.timezone.utc).isoformat()

def safe_url(url):
    p = urlsplit(url)
    if p.scheme != 'https' or p.netloc != 'api.waterdata.usgs.gov' or p.path != urlsplit(BASE).path:
        raise ValueError('Unexpected pagination endpoint')
    return urlunsplit((p.scheme,p.netloc,p.path,urlencode([(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True) if k.lower()!='api_key']),''))

class Client:
    def __init__(self,key): self.key=key; self.count=0
    def get(self,url):
        if self.count>=140: raise StopRun('Per-run request ceiling reached')
        self.count+=1
        time.sleep(1)
        try:
            with OPENER.open(Request(safe_url(url),headers={'X-Api-Key':self.key,'Accept':'application/json'}),timeout=30) as r:
                remaining=r.headers.get('X-RateLimit-Remaining')
                if remaining and remaining.isdigit() and int(remaining)<10: raise StopRun('USGS quota reserve reached')
                return json.load(r)
        except HTTPError as e:
            if e.code in (401,403,429): raise StopRun(f'USGS HTTP {e.code}; halted without retry') from None
            raise ValueError(f'USGS HTTP {e.code}') from None

def collect(client,station,code,window="P14D"):
    url=BASE+'?'+urlencode(dict(f='json',monitoring_location_id='USGS-'+station,parameter_code=code,time=window,limit=1000))
    groups={}; seen=set(); expected={'00065':'ft','00060':'ft^3/s'}[code]
    while url:
        url=safe_url(url)
        if url in seen or len(seen)>=20: raise ValueError('Incomplete pagination')
        seen.add(url); data=client.get(url)
        if not isinstance(data.get('features'),list): raise ValueError('Invalid response')
        for feature in data['features']:
            p=feature.get('properties') or {}
            if p.get('monitoring_location_id')!='USGS-'+station or str(p.get('parameter_code'))!=code: raise ValueError('Unexpected observation identity')
            try:
                t=dt.datetime.fromisoformat(p['time'].replace('Z','+00:00')); v=float(p['value'])
                if t.tzinfo is None or not __import__('math').isfinite(v) or v<=-999999: continue
                ms=int(t.timestamp()*1000)
            except (KeyError,ValueError,TypeError,AttributeError): continue
            sid=p.get('time_series_id'); unit=p.get('unit_of_measure')
            if not sid or unit!=expected: raise ValueError('Unverified series identity or unit')
            g=groups.setdefault(sid,{})
            if ms in g and g[ms]!=v: raise ValueError('Conflicting observations')
            g[ms]=v
        link=next((x.get('href') for x in data.get('links',[]) if x.get('rel')=='next'),None)
        url=urljoin(url,link) if link else None
    if not groups: raise ValueError('No valid observations')
    return [{'id':sid,'unit':expected,'points':sorted(g.items())} for sid,g in sorted(groups.items())]

def merge(prior, incoming, now, full=False):
    cutoff = int((now-dt.timedelta(days=14)).timestamp()*1000)
    groups = {} if full else {g['id']: dict(g['points']) for g in prior}
    for g in incoming:
        groups.setdefault(g['id'], {}).update(g['points'])
    unit = incoming[0]['unit']
    return [{'id': sid, 'unit': unit, 'points': sorted((t,v) for t,v in points.items() if t>=cutoff)}
            for sid, points in sorted(groups.items()) if any(t>=cutoff for t in points)]

def window_for(prior, now):
    if not prior.get('series'): return 'P14D'
    latest = min(max(t for t,v in g['points']) for g in prior['series'])
    age = now.timestamp()-latest/1000
    return 'P14D' if age>86400 else 'P2D'

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--mode', choices=['pilot','regional'], default='pilot')
    parser.add_argument('--batch-size', type=int, default=35)
    args=parser.parse_args()
    if not 1<=args.batch_size<=35: raise SystemExit('Batch size must be 1–35')
    key=os.environ.get('USGS_API_KEY','').strip()
    if not key: raise SystemExit('Missing USGS_API_KEY Actions secret')
    client=Client(key); cache=ROOT/'cache'; cache.mkdir(exist_ok=True)
    inventory=json.loads((ROOT/'scripts/regional_stations.json').read_text())
    stations=list(STATIONS) if args.mode=='pilot' else inventory
    known=json.loads((ROOT/'stations.json').read_text())
    if len(set(stations))!=len(stations) or any(s not in known or not re.fullmatch(r'[0-9]{8,15}',s) for s in stations):
        raise SystemExit('Invalid station inventory')
    def load(station):
        path=cache/f'{station}.json'
        old=json.loads(path.read_text()) if path.exists() else {}
        if old and (old.get('schema')!=1 or old.get('station')!=station): raise SystemExit('Existing cache identity mismatch')
        return old
    # Oldest attempted station first; missing stations have priority. Persist attempts
    # so an unavailable station cannot indefinitely block the rest of the queue.
    def priority(station):
        p=load(station).get('parameters',{})
        return min(max(p.get(c,{}).get('retrieved_at',''),p.get(c,{}).get('attempted_at','')) for c in CODES)
    if args.mode=='regional': stations=sorted(stations,key=priority)[:args.batch_size]
    stop=False; failures=0
    for station in stations:
        path=cache/f'{station}.json'; old=load(station)
        payload={'schema':1,'station':station,'parameters':old.get('parameters',{})}
        for code in CODES:
            if stop: break
            prior=payload['parameters'].get(code,{})
            try:
                now=dt.datetime.now(dt.timezone.utc); window=window_for(prior,now)
                series=collect(client,station,code,window)
                series=merge(prior.get('series',[]),series,now,window=='P14D')
                if not series: raise ValueError('Empty merged series')
                if prior.get('series') and max(t for g in series for t,v in g['points'])<max(t for g in prior['series'] for t,v in g['points']):
                    raise ValueError('Observation regression')
                payload['parameters'][code]={'retrieved_at':timestamp(),'series':series,'error':None}
                latest=max(t for g in series for t,v in g['points'])
                print(station,code,'PASS',window,'latest',dt.datetime.fromtimestamp(latest/1000,dt.timezone.utc).isoformat(),flush=True)
            except StopRun as e:
                print(station,code,str(e),flush=True); stop=True; failures+=1
                payload['parameters'][code]={**prior,'error':str(e),'attempted_at':timestamp()}
            except Exception as e:
                failures+=1
                payload['parameters'][code]={**prior,'error':'Retrieval failed; prior data retained','attempted_at':timestamp()}
                print(station,code,'FAILED',type(e).__name__,flush=True)
        tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(payload,separators=(',',':')),encoding='utf-8'); tmp.replace(path)
        if stop: break
    print(f'Mode: {args.mode}; selected stations: {len(stations)}; requests: {client.count}; failures: {failures}',flush=True)
    return 1 if failures else 0

if __name__=='__main__': raise SystemExit(main())
