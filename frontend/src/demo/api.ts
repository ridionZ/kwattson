/** Browser-only sample house. No fetch, credentials, vendor calls or real devices.
 * Historical fixtures are generated in isolation by tools/build_demo_seed.py.
 * Interactive projections use illustrative rules, not the server's MILP optimiser.
 */
import snapshot from './seed.json';
import { ApiError } from '../lib/api';

type Doc = Record<string, any>;
const HOUR = 3600_000;
const clone = <T,>(value: T): T => structuredClone(value);
const iso = (at: number) => new Date(at).toISOString();
const KEY = 'kwattson-public-demo-v1';
const seed = snapshot.docs as Doc;
const unsupported = () => { throw new ApiError(400, 'This needs a self-hosted installation. The public demo uses simulated devices and never connects to accounts or services.'); };

function readSaved(): Doc {
  try { return JSON.parse(localStorage.getItem(KEY) || '{}'); } catch { return {}; }
}
const saved = readSaved();
let settings: Doc = saved.settings ?? clone(seed['/api/settings'].settings);
settings.site.timezone = saved.settings?.site?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone ?? 'UTC';
let charging = saved.charging === true;
let vehicleSoc = typeof saved.vehicleSoc === 'number' ? saved.vehicleSoc : 58;
let manual: Doc | null = saved.manual ?? null;
let overrides: Doc[] = saved.overrides ?? [];
let freeDay: Doc | null = saved.freeDay ?? null;
let holidays: Doc[] = saved.holidays ?? [];
let notes: Doc[] = saved.notes ?? [];
let exclusions: Doc[] = saved.exclusions ?? [];
let seen = saved.seen === true;
let climate = false;
let revision = 100;
const sessionStart = Date.now();
let chargeUpdated = sessionStart;
const historyOffset = sessionStart - Date.parse(snapshot.generated_at);

function persist() {
  try { localStorage.setItem(KEY, JSON.stringify({ settings, charging, vehicleSoc, manual, overrides, freeDay, holidays, notes, exclusions, seen })); }
  catch { /* The demo also works when browser storage is disabled. */ }
}
function local(at: number) {
  const parts = new Intl.DateTimeFormat('en-CA', {timeZone:settings.site.timezone, year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23'}).formatToParts(at);
  const p = Object.fromEntries(parts.map(p => [p.type, p.value]));
  return {day:`${p.year}-${p.month}-${p.day}`, hour:Number(p.hour) + Number(p.minute) / 60};
}
function instant(value: string | null | undefined, fallback = Date.now() + HOUR): number {
  if (!value) return fallback;
  if (/Z$|[+-]\d\d:\d\d$/.test(value)) return Date.parse(value);
  // Convert the site's datetime-local input, including offsets/DST, without
  // assuming the visitor's OS zone still matches the selected site zone.
  const target = Date.parse(value + 'Z');
  let at = target;
  for (let i = 0; i < 3; i++) {
    const p = local(at);
    const minutes = Math.round(p.hour * 60);
    const wall = Date.parse(`${p.day}T${String(Math.floor(minutes / 60)).padStart(2,'0')}:${String(minutes % 60).padStart(2,'0')}:00Z`);
    at += target - wall;
  }
  return at;
}
function rebase(value: any): any {
  if (Array.isArray(value)) return value.map(rebase);
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([k,v]) => [k,rebase(v)]));
  if (typeof value === 'string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d:/.test(value)) return iso(Date.parse(value) + historyOffset);
  if (typeof value === 'string' && /^\d{4}-\d\d-\d\d$/.test(value)) return local(Date.parse(value + 'T12:00:00Z') + historyOffset).day;
  return value;
}
function prices(at: number) {
  const p = settings.tariffs.find((t: Doc) => t.status === 'active') ?? settings.tariffs[0];
  const h = local(at).hour;
  const minutes = (v: string) => Number(v.slice(0,2)) + Number(v.slice(3,5)) / 60;
  const period = p.periods.find((r: Doc) => {
    const start = minutes(r.start), end = minutes(r.end);
    return start === end || (start < end ? h >= start && h < end : h >= start || h < end);
  }) ?? p.periods[0];
  return {plan_id:p.id, plan:p.name, period:period.name, label:period.label || period.name, buy:period.import_rate, sell:period.export_rate, supply:p.supply_daily, allowances:[]};
}
function solar(at: number) {
  const h = local(at).hour;
  const lat = Number(settings.site.latitude ?? -27.5) * Math.PI / 180;
  const dayOfYear = (at - Date.UTC(new Date(at).getUTCFullYear(),0,0)) / (24 * HOUR);
  const declination = .409 * Math.sin(2 * Math.PI * (dayOfYear - 81) / 365);
  const daylight = 24 / Math.PI * Math.acos(Math.max(-1,Math.min(1,-Math.tan(lat) * Math.tan(declination))));
  if (daylight < .01) return 0;
  const phase = (h - (12 - daylight / 2)) / daylight;
  const peak = (settings.systems[0]?.pv_kwp ?? 8) * .76;
  return phase <= 0 || phase >= 1 ? 0 : peak * Math.sin(Math.PI * phase);
}
function house(at: number) {
  const h = local(at).hour;
  return .55 + (h >= 6 && h < 9 ? .9 : 0) + (h >= 17 && h < 22 ? 1.4 : 0);
}
function carReading(now: number) {
  if (charging) vehicleSoc = Math.min(100, vehicleSoc + (now - chargeUpdated) / HOUR * 7 / 60 * 100 * .9);
  chargeUpdated = now;
  if (vehicleSoc >= 100) charging = false;
  return {ts:iso(now), received_at:iso(now), time_verified:1, soc:vehicleSoc, charging:Number(charging), plugged_in:1, at_home:1, charge_kw:charging ? 7 : 0, range_km:Math.round(vehicleSoc * 4)};
}
function simulate(now: number) {
  if (manual && Date.parse(manual.end) <= now) { manual = null; persist(); }
  const spec = settings.systems[0];
  const battery = spec.battery;
  const cap = battery.capacity_kwh;
  let soc = 64;
  const start = Math.floor(now / (HOUR / 2)) * HOUR / 2;
  const intervals: Doc[] = [];
  for (let i = 0; i < 96; i++) {
    const at = start + i * HOUR / 2, price = prices(at);
    const pv = solar(at), load = house(at) + (charging && i < 4 ? 7 : 0);
    const isManual = manual && at < Date.parse(manual.end);
    const mode = isManual ? manual!.mode : settings.mode !== 'automatic' ? 'self_use' : price.buy === 0 ? 'force_charge' : price.sell >= .1 ? 'force_discharge' : 'self_use';
    const upper = Math.min(battery.max_soc_pct, isManual && mode === 'force_charge' ? manual!.target_soc ?? 100 : 100);
    const lower = Math.max(battery.reserve_pct, isManual && mode === 'force_discharge' ? manual!.target_soc ?? 0 : 0);
    const maxCharge = Math.min(battery.charge_kw, Math.max(0,(upper - soc) / 100 * cap / .95 * 2));
    const maxDischarge = Math.min(battery.discharge_kw, Math.max(0,(soc - lower) / 100 * cap * .95 * 2), Math.max(0,(settings.site.export_kw ?? 5) + load - pv));
    const charge = mode === 'force_charge' ? Math.min(maxCharge, isManual ? manual!.power_kw ?? maxCharge : maxCharge)
      : ['hold','export_priority','force_discharge'].includes(mode) ? 0 : Math.min(maxCharge, Math.max(0,pv-load));
    const discharge = charge > 0 || mode === 'hold' ? 0 : mode === 'force_discharge' ? Math.min(maxDischarge,isManual ? manual!.power_kw ?? maxDischarge : maxDischarge) : Math.min(maxDischarge,Math.max(0,load-pv));
    const grid = load + charge - discharge - pv;
    const exp = Math.min(settings.site.export_kw ?? 5,Math.max(0,-grid));
    const imp = Math.max(0,grid);
    const curt = Math.max(0,-grid-exp);
    const initial = soc;
    soc = Math.max(battery.reserve_pct,Math.min(100,soc + (charge * .95 - discharge / .95) / 2 / cap * 100));
    const action = mode === 'force_charge' && charge === 0 || mode === 'force_discharge' && discharge === 0 ? 'self_use' : mode;
    intervals.push({ts:iso(at), hours:.5, action, load_kwh:load/2, house_kwh:house(at)/2, ev_kwh:(load-house(at))/2,
      solar_kwh:pv/2, solar_p10:pv*.4, solar_p90:pv*.55, import_kwh:imp/2, export_kwh:exp/2,
      charge_kwh:charge/2, discharge_kwh:discharge/2, curtailed_kwh:curt/2, soc_pct:soc, initial_soc:initial,
      buy_rate:price.buy, sell_rate:price.sell, cost:(imp*price.buy-exp*price.sell)/2,
      baseline_soc_pct:Math.max(battery.reserve_pct,initial-1), baseline_cost:(Math.max(0,load-pv)*price.buy-Math.min(5,Math.max(0,pv-load))*price.sell)/2,
      baseline_curtailed_kwh:curt/2, reason:isManual ? 'Illustrative temporary mode selected in this browser.'
        : action === 'force_charge' ? 'Illustrative demo rule: fill the battery during free grid hours.'
        : action === 'force_discharge' ? 'Illustrative demo rule: export stored energy during the peak export period.'
        : 'Illustrative demo rule: solar supplies the house, then charges the battery; stored energy covers demand.'});
  }
  return intervals;
}
function status() {
  const now = Date.now(), r = carReading(now), rows = simulate(now), first = rows[0];
  const st = rebase(seed['/api/status']);
  Object.assign(st,{demo:true,server_time:iso(now),timezone:settings.site.timezone,site_name:settings.site.name,mode:settings.mode,
    guards:[],manual_control_guards:[],control_commissioned:true,control_retry:null,pending_tariffs:[],site_located:settings.site.latitude != null,
    battery_kwh:settings.systems[0].battery.capacity_kwh, tariff:prices(now), unread:seen ? 0 : 1});
  st.site = {ts:iso(now),time_verified:1,solar_kw:(first.solar_kwh-first.curtailed_kwh)*2,load_kw:first.load_kwh*2,import_kw:first.import_kwh*2,export_kw:first.export_kwh*2,
    charge_kw:first.charge_kwh*2,discharge_kw:first.discharge_kwh*2,soc:first.initial_soc,ev_kw:r.charge_kw,ev_estimated:0,fault:0};
  st.systems = settings.systems.map((s: Doc) => ({...clone(s),supported_modes:['self_use','hold','force_charge','force_discharge','export_priority'],
    poll:{ok:true,at:iso(now)},reading:{...st.site,pv_kw:st.site.solar_kw},export_floor_pct:s.battery.reserve_pct,
    manual_charge_limit_kw:s.battery.charge_kw,manual_export_limit_kw:s.battery.discharge_kw,manual_mode:manual}));
  st.vehicles = settings.vehicles.map((v: Doc) => ({...clone(v),reading:r,can_stop_charging:true,can_schedule_charging:true,poll:{ok:true,at:iso(now)},
    charging_policy:freeDay && Date.parse(freeDay.expires)>now ? {...freeDay,mode:'free_only',state:'simulated',reason:'Illustrative restriction only; the public demo does not enforce real energy controls.'} : {mode:'unrestricted'},
    home_charging:{confirmed:true,source:'simulated',reason:'Simulated car plugged in at the sample house.'},
    climate_supported:true,can_control_climate:true,climate:{reading:{ts:iso(now),time_verified:true,parked:true,mode:climate?'on':'off',interior_c:24}}}));
  st.site.stored_kwh = first.initial_soc / 100 * settings.systems[0].battery.capacity_kwh;
  st.current_control = {phase:settings.mode==='automatic'||manual?'confirmed':'monitor',mode:first.action,reason:first.reason,plan_action:first.action,plan_reason:first.reason,
    planned_import_kw:first.import_kwh*2,measured_grid_charge_kw:Math.max(0,st.site.charge_kw-Math.max(0,st.site.solar_kw-st.site.load_kw)),measured_at:iso(now)};
  const sum = (key: string, selected = rows) => selected.reduce((s,r)=>s+r[key],0);
  const summary = {action:first.action,reason:first.reason,initial_soc_pct:64,
    solver:'Illustrative browser rules',solver_message:'not an optimiser solve',solve_seconds:0,terminal_value_per_kwh:0,
    objective:'Illustrate free-hour charging and peak-period export; not an optimiser result',
    plan_cash_aud:sum('cost'),baseline_cash_aud:sum('baseline_cost'),modelled_saving_aud:sum('baseline_cost')-sum('cost'),
    modelled_saving_24h_aud:sum('baseline_cost',rows.slice(0,48))-sum('cost',rows.slice(0,48)),
    import_kwh:sum('import_kwh'),export_kwh:sum('export_kwh'),curtailed_kwh:sum('curtailed_kwh'),
    baseline_curtailed_kwh:sum('baseline_curtailed_kwh'),end_stored_kwh:rows.at(-1)!.soc_pct/100*settings.systems[0].battery.capacity_kwh,
    baseline_end_stored_kwh:rows.at(-1)!.baseline_soc_pct/100*settings.systems[0].battery.capacity_kwh,
    wear_aud:0,confidence:'simulated',limitations:['Synthetic sample data. Browser projections use illustrative rules, not the server optimiser.']};
  st.decision = {id:revision,created_at:iso(sessionStart),summary};
  st.advice.schedule = [];
  for (const row of rows) {
    const prev = st.advice.schedule.at(-1);
    if (prev?.action === row.action) {prev.end=iso(Date.parse(row.ts)+HOUR/2);prev.soc_end=row.soc_pct;}
    else st.advice.schedule.push({action:row.action,start:row.ts,end:iso(Date.parse(row.ts)+HOUR/2),soc_end:row.soc_pct,reason:row.reason});
  }
  st.advice.vehicles = st.vehicles.map((v: Doc) => ({vehicle:v.id,name:v.name,soc:vehicleSoc,projection:[],recommendation:null}));
  st.advice.clipping = {planned_kwh:rows.reduce((s,r)=>s+r.curtailed_kwh,0),self_use_kwh:0,peak_solar_kw:Math.max(...rows.map(r=>r.solar_kwh*2))};
  st.solar_estimate = {created_at:iso(now),next_hour:solar(now),rest_today:rows.filter(r=>local(Date.parse(r.ts)).day===local(now).day).reduce((s,r)=>s+r.solar_kwh,0)};
  let generated = 0;
  const midnight = instant(`${local(now).day}T00:00`);
  for(let at=midnight;at<now;at+=HOUR/2) generated += solar(at) * Math.min(.5,(now-at)/HOUR);
  st.today = {solar_kwh:generated,coverage:1};
  st.advice.climate = {available:true,mode:'cool',reason:'Sample suggestion: use surplus daytime solar for cooling when needed.',valid_until:iso(now+HOUR),duration_minutes:60,estimated_cost_aud:0,power_kw:2.5,cents_per_kwh:0};
  st.weather = {ts:iso(now),fetched_at:iso(now),temperature:24,cloud_cover:20};
  st.tariff_today = [];
  for (let h=0; h<24; h++) {const at=instant(`${local(now).day}T${String(h).padStart(2,'0')}:00`),p=prices(at);
    st.tariff_today.push({...p,start:`${String(h).padStart(2,'0')}:00`,end:`${String(h+1).padStart(2,'0')}:00`});}
  return st;
}

function preview(query: URLSearchParams): Doc {
  if(query.get('restrict_grid')==='true') throw new ApiError(400,'Rate-restricted EV optimisation needs a self-hosted installation. Choose “Allow any grid rate” to try the illustrative demo estimate.');
  const now = Date.now(), target = Number(query.get('target_pct') || 80), mode = query.get('charge_mode');
  const deadline = instant(query.get('end_at'), now + (mode==='percentage'?24*60:Number(query.get('minutes') || 240)) * 60_000);
  const soc = Number(query.get('starting_soc') || vehicleSoc), needed = Math.max(0,(target-soc)/100*60/.9);
  const hours = Math.max(0,(deadline-now)/HOUR), energy = Math.min(mode==='time'?Math.max(0,(100-soc)/100*60/.9):needed,7*hours);
  const end = Math.min(mode==='time'?100:Math.max(soc,target),soc+energy*.9/60*100);
  const finish = now+energy/7*HOUR;
  const windows = [{start:iso(now),end:iso(finish)}];
  return {soc,target_pct:target,kw:7,expected_kw:7,rate_basis:'configured',charge_kw:7,energy_kwh:energy,grid_kwh:energy,deadline:iso(deadline),finish:iso(finish),expected_finish:iso(finish),
    end_soc:end,expected_end_soc:end,target_reachable:end>=target,expected_target_reachable:end>=target,
    windows,source_windows:windows.map(w=>({...w,source:'grid'})),projection:[{ts:iso(now),soc,conservative_soc:soc},{ts:iso(finish),soc:end,conservative_soc:end}],
    tariffs:[{start:iso(now),end:iso(deadline),rate:prices(now).buy,overflow_rate:null}],rate_options:[0,.22,.3,.48],
    paid_grid_kwh:prices(now).buy>0?energy:0,paid_grid_aud:energy*prices(now).buy,
    note:'Illustrative continuous-charge estimate. The public demo does not run the server optimiser or enforce rate restrictions.'};
}

export function demoApi(path: string, method = 'GET', body?: unknown): any {
  const url = new URL(path,'https://demo.invalid'), p=url.pathname, b=(body??{}) as Doc;
  if (p==='/api/auth/status') return {demo:true,signed_in:true,setup_required:false};
  if (p==='/api/auth/session') return {user_id:0,username:'Demo visitor',role:'admin',csrf:'simulation-only',mfa_enabled:false,version:'Public browser demo'};
  if (p==='/api/demo/location' && method==='POST') {
    const lat=Number(b.latitude), lon=Number(b.longitude);
    if (!Number.isFinite(lat)||!Number.isFinite(lon)||Math.abs(lat)>90||Math.abs(lon)>180) throw new ApiError(400,'Invalid coordinates.');
    Object.assign(settings.site,{latitude:Math.round(lat*100)/100,longitude:Math.round(lon*100)/100});revision++;persist();return {ok:true};
  }
  if (p==='/api/demo/reset' && method==='POST') {try {localStorage.removeItem(KEY);} catch {} return {ok:true};}
  if (method==='GET') {
    if (p==='/api/demo/export') return {synthetic:true,note:'Public demo only; no real measurements.',status:status(),intervals:simulate(Date.now())};
    if (p==='/api/status') return status();
    if (p==='/api/settings') {const d=clone(seed[p]);d.settings=clone(settings);d.plugins=d.plugins.filter((p:Doc)=>['simulator','simulator_vehicle'].includes(p.name));return d;}
    if (p==='/api/plan') {const st=status();return {decision:{...st.decision,version:'browser-simulation'},intervals:simulate(Date.now()),history:rebase(seed[p].history),as_of:iso(Date.now()),review:{reviewed_at:iso(Date.now())},ev_charges:clone(overrides)};}
    if (p==='/api/overrides/charge-preview') return preview(url.searchParams);
    if (p==='/api/overrides') return clone(overrides);
    if (p==='/api/holidays') return clone(holidays);
    if (p==='/api/annotations') return clone(notes);
    if (p==='/api/exclusions') return clone(exclusions);
    if (p==='/api/notifications') {const d=rebase(seed[p]);d.notifications.forEach((n:Doc)=>n.seen=Number(seen));if(url.searchParams.get('unread')==='true'&&seen)d.notifications=[];return d;}
    if (p==='/api/forecast/comparison') {const d=rebase(seed[p]);d.forecast_id=url.searchParams.has('forecast_id')?Number(url.searchParams.get('forecast_id')):null;return d;}
    if (p in seed) return rebase(seed[p]);
    return unsupported();
  }
  let result: Doc = {ok:true};
  if (p==='/api/settings' && method==='PUT') {
    if (!b.systems?.length||!b.systems[0].battery||b.systems.some((s:Doc)=>s.plugin!=='simulator')||b.vehicles.some((v:Doc)=>v.plugin!=='simulator_vehicle')) return unsupported();
    try {new Intl.DateTimeFormat('en',{timeZone:b.site.timezone});}catch{throw new ApiError(400,'Choose a valid IANA time zone.');}
    settings=clone(b);revision++;
  } else if (p==='/api/plan') {revision++;result={id:revision,summary:{action:simulate(Date.now())[0].action},adopted:true,review_valid:true};}
  else if (p==='/api/control/stop'||p==='/api/control/enable') {settings.mode=p.endsWith('stop')?'monitor':'automatic';manual=null;result={ok:true,problems:[]};}
  else if (p==='/api/control/retry') result={ok:true};
  else if (/^\/api\/systems\/[^/]+\/mode$/.test(p)) {
    manual=b.mode==='automatic'?null:{mode:b.mode,start:iso(Date.now()),end:iso(instant(b.end_at)),power_kw:b.power_kw,target_soc:b.target_pct,confirmed:true};
    result={control:{executed:true}};
  } else if (/^\/api\/vehicles\/[^/]+\/charge$/.test(p)) {carReading(Date.now());charging=b.action==='start';overrides=[];freeDay=null;}
  else if (/^\/api\/vehicles\/[^/]+\/charging-policy$/.test(p)) {
    if(b.mode==='free_only') {if(!freeDay || Date.parse(freeDay.expires)<=Date.now()) freeDay={expires:iso(Date.now()+24*HOUR)};overrides=[];}
    else freeDay=null;
    result=freeDay ? {...freeDay,mode:'free_only'} : {mode:'unrestricted'};
  }
  else if (/^\/api\/vehicles\/[^/]+\/climate$/.test(p)) climate=b.action==='start';
  else if (/^\/api\/vehicles\/[^/]+\/(refresh|climate\/refresh|home-verification)$/.test(p)) result={ok:true};
  else if (p==='/api/notifications/seen') seen=true;
  else if (p==='/api/weather/refresh') result={simulated:true,weather:status().weather};
  else if (p==='/api/location/timezone') result={timezone:Intl.DateTimeFormat().resolvedOptions().timeZone};
  else if (p==='/api/location/search') throw new ApiError(400,'Use “Use my location” in the demo banner, or enter coordinates below. Address lookup needs a self-hosted installation.');
  else if (p==='/api/overrides' && method==='POST') {
    if(b.grid_rates!=null) throw new ApiError(400,'Rate-restricted EV optimisation needs a self-hosted installation. Choose all rates to try the illustrative demo estimate.');
    const query=new URLSearchParams(Object.entries(b).filter(([,v])=>v!=null).map(([k,v])=>[k,String(v)]));
    const estimate=b.kind.startsWith('ev_charge')?preview(query):null;
    const row={id:Date.now(),kind:b.kind,starts:iso(instant(b.start_at,Date.now())),expires:iso(instant(b.end_at,b.charge_mode==='percentage'?Date.parse(estimate!.finish):Date.now()+(b.minutes??240)*60_000)),data:{...clone(b),estimate},cancelled_at:null};
    overrides.push(row);result=row;
  } else if (p==='/api/holidays'&&method==='POST') {const row={...clone(b),id:Date.now()};holidays.push(row);result=row;}
  else if ((p==='/api/annotations'||p==='/api/exclusions')&&method==='POST') {(p.endsWith('annotations')?notes:exclusions).push({...clone(b),id:Date.now()});}
  else if (method==='DELETE'&&/^\/api\/(overrides|holidays|annotations|exclusions)\/\d+$/.test(p)) {
    const id=Number(p.split('/').at(-1));overrides=overrides.filter(r=>r.id!==id);holidays=holidays.filter(r=>r.id!==id);notes=notes.filter(r=>r.id!==id);exclusions=exclusions.filter(r=>r.id!==id);
  } else return unsupported();
  persist();return clone(result);
}
