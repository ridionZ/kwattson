# Public browser demo

[Open the demo](https://ridionz.github.io/kwattson/). No sign-in or installation is required.

`npm ci` and `npm run build:demo` in `frontend/` create `frontend/dist-demo/`.
The default base path is `/kwattson/`; set `PAGES_BASE_PATH` to change it.
Serve that directory at the selected base path with any static web server.
The `Publish browser demo` workflow deploys it on main changes or manual dispatch.

This build uses the normal React dashboard with a separate browser API adapter.
It never sends API requests, connects to devices or accepts account credentials.
A static Content Security Policy blocks network connections and remote resources.
The production build keeps its existing server API, CSRF and per-request CSP.

Historical examples are synthetic fixtures. To regenerate them, install the Python
development dependencies, then run `python tools/build_demo_seed.py` from the root.
The tool creates and deletes its own temporary demo database. It cannot take a live
URL, existing database or credentials. Never replace the fixture with a real export.

Interactive projections illustrate free-hour charging, self-use and peak export.
They are deliberately labelled as illustrative rules, rather than results from
the Python optimiser. The full server demo runs the real planner. The static demo
does not support rate-restricted EV optimisation, hardware commissioning, account
administration or remote integrations. Unsupported actions explain this limitation.

The visitor's IANA browser time zone is used automatically. The browser may request
location permission once per visit; denial leaves the sample fully usable. Coordinates
are rounded to two decimal places and saved only in that browser's local storage.
They adjust a seasonal sample daylight curve, not real weather predictions. Controls
and settings are browser-local too. Reset demo restores the initial sample house.

After changing the dashboard, check both `npm run build` and `npm run build:demo`.
Test the static demo at the project subpath, including location permission granted
and denied, mobile/desktop, light/dark, controls, persistence, reset and navigation.
The automated check uses only a temporary local HTTP server serving the built files:

```sh
python -m pip install playwright==1.65.2
python -m playwright install chromium
python tools/check_browser_demo.py
```

It saves screenshots under `private/browser-demo-checks/` and also runs in CI.
