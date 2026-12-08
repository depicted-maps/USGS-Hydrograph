# USGS-Hydrograph — development starter 0.1
Separate static GitHub Pages application; no changes to NOAA-Hydrograph or ArcGIS feature service. USGS OGC API v1 continuous observations, seven days, gauge height (00065) and discharge (00060), five-minute refresh, Eastern time, provisional-data notice. No forecasts or inferred flood thresholds. Three-hour stale flag and one-hour plot gap are provisional display policies, not USGS standards. Multiple time series require explicit selection. `embed=1` is accepted in URLs; the page is already compact in every mode. Station names are from the supplied inventory. Live API schema, units, rate limits, CORS and Experience Builder iframe rendering remain unverified. Do not promote to production before acceptance tests.

1. On Windows run `py Verify_USGS_API.py` and review the JSON; confirms first-page results, latest endpoint, and CORS header, not full browser compatibility.
2. Create a public empty repository `depicted-maps/USGS-Hydrograph`, upload these files to main. Enable GitHub Pages from main / (root).
3. Test `https://depicted-maps.github.io/USGS-Hydrograph/?station=01117430&embed=1` and the four other pilot stations. Compare values, time, units, completeness and time-series identity to official USGS pages. Test no data, errors, stale data, and iframe embedding. Do not update other station URLs before approval.
4. After validation, update only `interactivegraphurl` for pilot USGS records; preserve previous URLs for rollback. NOAA remains untouched.

API reference: https://api.waterdata.usgs.gov/docs/ogcapi/
