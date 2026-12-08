# Verify USGS latest stage and discharge; Python 3, standard library only.
import datetime as dt
import json
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path

SITES = ['01117430', '01117500', '01117800', '01118000', '01118500']
BASE = 'https://api.waterdata.usgs.gov/ogcapi/v1/collections/'

def main():
    now = dt.datetime.now(dt.timezone.utc)
    report = {'checked_utc': now.isoformat(), 'results': []}
    for site in SITES:
        for code in ('00065', '00060'):
            for endpoint in ('latest-continuous', 'continuous'):
                params = dict(f='json', monitoring_location_id='USGS-'+site, parameter_code=code, limit=1000)
                if endpoint == 'continuous': params['time'] = 'P7D'
                url = BASE + endpoint + '/items?' + urllib.parse.urlencode(params)
                row = dict(station=site, parameter=code, endpoint=endpoint, url=url)
                try:
                    req = urllib.request.Request(url, headers={'Origin':'https://depicted-maps.github.io','Accept':'application/json','User-Agent':'USGS-Hydrograph-validation/0.2'})
                    with urllib.request.urlopen(req, timeout=30) as response:
                        row['http_status'] = response.status
                        row['cors'] = response.headers.get('Access-Control-Allow-Origin')
                        data = json.load(response)
                    features = data['features']
                    observations = []
                    for feature in features:
                        p = feature['properties']
                        if p.get('monitoring_location_id') != 'USGS-'+site or str(p.get('parameter_code')) != code: continue
                        try:
                            t = dt.datetime.fromisoformat((p.get('time') or p.get('datetime')).replace('Z','+00:00'))
                            v = float(p['value'])
                            if not __import__('math').isfinite(v) or v <= -999999: continue
                            observations.append((t,p))
                        except (ValueError, TypeError, AttributeError, KeyError): continue
                    row['valid_observations_first_page'] = len(observations)
                    row['has_next_page'] = any(x.get('rel')=='next' for x in data.get('links',[]))
                    if observations:
                        t,p = max(observations,key=lambda x:x[0]); row.update(latest_returned=p, age_hours=round((now-t).total_seconds()/3600,2))
                    row['status'] = 'DATA_RETURNED' if observations else 'NO_VALID_DATA'
                except Exception as exc:
                    row.update(status='ERROR', error=str(exc), http_status=getattr(exc,'code',None))
                    if isinstance(exc, urllib.error.HTTPError):
                        row['response_body'] = exc.read().decode('utf-8', errors='replace')
                report['results'].append(row)
                print(site,code,endpoint,row['status'],row.get('age_hours',''),flush=True)
    path = Path(__file__).with_name('USGS_API_Verification_'+now.strftime('%Y%m%dT%H%M%SZ')+'.json')
    path.write_text(json.dumps(report,indent=2),encoding='utf-8'); print(path)

if __name__ == '__main__': main()
