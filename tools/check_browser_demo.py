"""Exercise the locally built static demo; never accepts a live instance URL.

Requires `npm run build:demo`, Playwright and its Chromium browser.
Screenshots are written under ignored private/browser-demo-checks/.
"""
import json
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from playwright.sync_api import sync_playwright

REPO=Path(__file__).resolve().parents[1]
BUILD=REPO/'frontend'/'dist-demo'
ROOT=REPO/'private'/'browser-demo-checks'
ROOT.mkdir(parents=True,exist_ok=True)

class DemoHandler(SimpleHTTPRequestHandler):
 def translate_path(self,path):
  if not path.startswith('/kwattson/'):
   return str(BUILD/'__missing__')
  return super().translate_path(path[len('/kwattson'):])
 def log_message(self,*args):pass

@contextmanager
def serve_build():
 if not (BUILD/'index.html').exists():
  raise SystemExit('Run npm run build:demo in frontend/ first.')
 server=ThreadingHTTPServer(('127.0.0.1',0),partial(DemoHandler,directory=str(BUILD)))
 thread=Thread(target=server.serve_forever,daemon=True);thread.start()
 try:yield f'http://localhost:{server.server_port}/kwattson/'
 finally:server.shutdown();server.server_close();thread.join()

with serve_build() as BASE, sync_playwright() as pw:
 browser=pw.chromium.launch()
 for width in (390,1280):
  for scheme in ('light','dark'):
   ctx=browser.new_context(viewport={'width':width,'height':980},color_scheme=scheme,timezone_id='Europe/Paris',permissions=['geolocation'],geolocation={'latitude':48.8566,'longitude':2.3522})
   ctx.add_init_script("window.cspEvents=[];document.addEventListener('securitypolicyviolation',e=>window.cspEvents.push(e.violatedDirective));")
   page=ctx.new_page();errors=[];requests=[]
   page.on('pageerror',lambda e:errors.append({'url':page.url,'stack':e.stack}))
   page.on('console',lambda e:errors.append(e.text) if e.type=='error' else None)
   page.on('request',lambda r:requests.append(r.url))
   page.goto(BASE);page.get_by_role('heading',name='Overview',exact=True).wait_for()
   page.get_by_text('Approximate location saved in this browser.',exact=False).wait_for()
   assert page.get_by_text('Europe/Paris',exact=False).count()>0
   assert page.locator('[data-kind=ev]').count()==1
   page.locator('[data-kind=ev]').click()
   page.get_by_role('button',name='Start charging',exact=True).click()
   page.get_by_role('dialog').last.get_by_role('button',name='Start charging',exact=True).click()
   page.get_by_role('button',name='Stop charging',exact=True).wait_for()
   page.get_by_role('button',name='Free charging only',exact=False).click()
   page.get_by_role('dialog').last.get_by_role('button',name='Enable for 24 hours',exact=True).click()
   page.get_by_role('button',name='Return to normal charging',exact=True).wait_for()
   page.screenshot(path=str(ROOT/f'free-only-{width}-{scheme}.png'),full_page=True)
   saved_policy=json.loads(page.evaluate("localStorage.getItem('kwattson-public-demo-v1')"))['freeDay']
   assert saved_policy['expires']
   page.get_by_role('button',name='Return to normal charging',exact=True).click()
   page.get_by_role('button',name='Free charging only',exact=False).wait_for()
   page.get_by_role('button',name='Stop charging',exact=True).click()
   page.get_by_role('button',name='Start charging',exact=True).wait_for()
   page.get_by_role('button',name='Plan charging',exact=True).click()
   page.get_by_role('tab',name='Percentage',exact=True).click()
   page.get_by_role('button',name='50%',exact=True).click()
   page.get_by_text('Target already reached',exact=True).wait_for()
   page.get_by_role('button',name='100%',exact=True).click()
   page.get_by_text('100%',exact=True).first.wait_for()
   page.get_by_role('button',name='Save automatic stop',exact=True).click()
   page.get_by_text('Charge limit saved.',exact=False).wait_for()
   page.keyboard.press('Escape')
   page.locator('[data-kind=battery]').click()
   page.get_by_role('button',name='Charge battery',exact=True).click()
   dialog=page.get_by_role('dialog').last
   dialog.get_by_role('button',name='1 hour',exact=True).click()
   dialog.get_by_role('button',name='Apply temporary mode',exact=True).click()
   page.get_by_text('Battery mode confirmed.',exact=True).wait_for()
   page.keyboard.press('Escape')
   for route,title in [('overview','Overview'),('plan','Plan'),('history','History'),('history/accuracy','History'),('history/decisions','History'),('history/notes','History'),('settings/home','Home & tariff'),('settings/systems','Solar & batteries'),('settings/vehicles','Vehicles'),('settings/planning','Planning'),('settings/alerts','Alerts'),('settings/data','Data & privacy'),('settings/account','My account')]:
    page.goto(BASE+'?view='+route.replace('/','-')+'#/'+route);page.get_by_role('heading',name=title,exact=True).first.wait_for()
    page.wait_for_timeout(350)
    assert not errors, errors
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1'),route
    if route in ('overview','plan','settings/home','settings/vehicles'):
     page.screenshot(path=str(ROOT/f'public-demo-{route.replace("/","-")}-{width}-{scheme}.png'),full_page=True)
   assert not page.locator('input[type=password]').count(),'No real account credentials in demo'
   page.goto(BASE+'#/overview');page.get_by_role('heading',name='Overview',exact=True).wait_for()
   saved=json.loads(page.evaluate("localStorage.getItem('kwattson-public-demo-v1')"))
   assert saved['settings']['site']['latitude']==48.86
   assert saved['manual']['mode']=='force_charge'
   page.reload();page.get_by_role('heading',name='Overview',exact=True).wait_for()
   assert 'force_charge' in page.evaluate("localStorage.getItem('kwattson-public-demo-v1')")
   assert not page.evaluate('window.cspEvents'),page.evaluate('window.cspEvents')
   assert not errors,errors
   assert all(r.startswith(BASE) for r in requests),requests
   print(width,scheme,'controls, navigation, location, local persistence, layout and CSP passed')
   ctx.close()
 # Denied permission must not block the initial visit, and reset must work.
 ctx=browser.new_context(timezone_id='America/New_York')
 page=ctx.new_page();page.goto(BASE);page.get_by_role('heading',name='Overview',exact=True).wait_for()
 page.get_by_text('Location was not available',exact=False).wait_for()
 page.get_by_role('button',name='Reset demo',exact=True).click()
 page.get_by_role('heading',name='Overview',exact=True).wait_for()
 assert page.get_by_text('America/New_York',exact=False).count()>0
 print('Denied location and reset passed')
 browser.close()
