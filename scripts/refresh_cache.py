"""Refresh public observation snapshots; never publish API credentials."""
import datetime as dt
import json
import os
import re
import time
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
        if self.count>=80: raise StopRun('Per-run request ceiling reached')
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

def collect(client,station,code):
    url=BASE+'?'+urlencode(dict(f='json',monitoring_location_id='USGS-'+station,parameter_code=code,time='P14D',limit=1000))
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

def main():
    key=os.environ.get('USGS_API_KEY','').strip()
    if not key: raise SystemExit('Missing USGS_API_KEY Actions secret')
    client=Client(key); cache=ROOT/'cache'; cache.mkdir(exist_ok=True)
    stop=False; failures=0
    for station in STATIONS:
        path=cache/f'{station}.json'
        old=json.loads(path.read_text()) if path.exists() else {}
        if old and (old.get('schema')!=1 or old.get('station')!=station): raise SystemExit('Existing cache identity mismatch')
        payload={'schema':1,'station':station,'parameters':old.get('parameters',{})}
        for code in CODES:
            if stop: break
            try:
                series=collect(client,station,code)
                payload['parameters'][code]={'retrieved_at':timestamp(),'series':series,'error':None}
                print(station,code,'PASS',flush=True)
            except StopRun as e:
                print(station,code,str(e),flush=True); stop=True; failures+=1
                prior=payload['parameters'].get(code,{})
                payload['parameters'][code]={**prior,'error':str(e),'attempted_at':timestamp()}
            except Exception as e:
                # Never print arbitrary upstream exception messages or response bodies.
                failures+=1; prior=payload['parameters'].get(code,{})
                payload['parameters'][code]={**prior,'error':'Retrieval failed; prior data retained','attempted_at':timestamp()}
                print(station,code,'FAILED',type(e).__name__,flush=True)
        tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(payload,separators=(',',':')),encoding='utf-8'); tmp.replace(path)
        if stop: break
    print(f'Requests: {client.count}; failures: {failures}',flush=True)
    return 1 if failures else 0

if __name__=='__main__': raise SystemExit(main())

