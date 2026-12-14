/** Status-only schematic. Colours identify upstream contributors, never energy shares. */
export type EnergyKind = 'solar' | 'grid' | 'home' | 'battery' | 'ev';
export type Source = 'solar' | 'grid' | 'battery';
export interface Reading {
  ts?: string; received_at?: string; pv_kw?: number | null; solar_kw?: number | null; load_kw?: number | null;
  import_kw?: number | null; export_kw?: number | null; charge_kw?: number | null;
  discharge_kw?: number | null; soc?: number | null; charging?: number | boolean | null;
  at_home?: number | boolean | null; plugged_in?: number | boolean | null;
  fault?: number | boolean | null; time_verified?: number | boolean | null;
  ev_kw?: number | null; ev_estimated?: number | boolean | null;
  systems?: Record<string, Reading>;
}
export interface EnergyDevice {
  id: string; name?: string; enabled?: boolean; pv_kwp?: number | null;
  battery?: { capacity_kwh?: number; reserve_pct?: number } | null;
  reading?: Reading | null; poll?: { ok?: boolean } | null;
  home_charging?: { confirmed?: boolean; source?: string } | null;
  manual_soc?: number | null;
}
export interface EnergyStatus {
  site?: Reading | null; systems?: EnergyDevice[]; vehicles?: EnergyDevice[]; demo?: boolean;
}
export interface EnergyNode {
  id: string; kind: EnergyKind; name: string; power: number | null;
  /** Positive = injection into bus, negative = withdrawal. Home includes EV. */
  injection: number | null; live: boolean; status: string; note?: string; soc?: number | null; device?: EnergyDevice;
}
export interface EnergyModel { nodes: EnergyNode[]; live: boolean; message: string; balance: number | null }
export const finitePower = (v: unknown): number | null => typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null;
export function freshReading(r: Reading | null | undefined, now: number, minutes = 15): boolean {
  return recentReading(r, now, minutes) && r?.time_verified !== 0 && r?.time_verified !== false;
}
function recentReading(r: Reading | null | undefined, now: number, minutes: number): boolean {
  const ts = r?.ts ? Date.parse(r.ts) : NaN;
  return Number.isFinite(ts) && Number.isFinite(now) && now - ts >= -60_000 && now - ts <= minutes * 60_000;
}
const net = (a: unknown, b: unknown) => {
  const x = finitePower(a), y = finitePower(b);
  return x === null || y === null ? null : x - y;
};
const percent = (v: unknown) => typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= 100 ? v : null;
export function buildEnergyModel(st: EnergyStatus | null | undefined, now: number): EnergyModel {
  const site = st?.site;
  const siteLive = freshReading(site, now) && !site?.fault;
  const systems = (st?.systems ?? []).filter(s => s.enabled === true);
  const nodes: EnergyNode[] = [];
  for (const s of systems) {
    // Latest reading is authoritative. Snapshot fallback is deliberately display-only.
    const r = s.reading ?? site?.systems?.[s.id];
    const live = siteLive && !!s.reading && freshReading(s.reading, now) && s.poll?.ok !== false && !r?.fault;
    const pv = finitePower(r?.pv_kw);
    if ((s.pv_kwp ?? 0) > 0 || (s.pv_kwp == null && pv !== null && pv > 0)) {
      nodes.push({ id: `solar:${s.id}`, kind: 'solar', name: systems.length > 1 ? `${s.name ?? s.id} solar` : 'Solar',
        power: pv, injection: pv, live: live && pv !== null, device: s,
        status: !live ? 'Reading unavailable' : pv === null ? 'Power unavailable' : pv > .01 ? 'Generating' : 'Not generating' });
    }
    if (s.battery) {
      const injection = net(r?.discharge_kw, r?.charge_kw);
      nodes.push({ id: `battery:${s.id}`, kind: 'battery', name: systems.filter(x => x.battery).length > 1 ? `${s.name ?? s.id} battery` : 'Battery',
        power: injection === null ? null : Math.abs(injection), injection, live: live && injection !== null,
        soc: percent(r?.soc), device: s,
        status: !live ? 'Reading unavailable' : injection === null ? 'Power unavailable' : injection > .01 ? 'Discharging' : injection < -.01 ? 'Charging' : 'Idle' });
    }
  }
  const grid = net(site?.import_kw, site?.export_kw);
  nodes.push({ id: 'grid', kind: 'grid', name: 'Grid', power: grid === null ? null : Math.abs(grid), injection: grid,
    live: siteLive && grid !== null, status: grid === null ? 'Power unavailable' : !siteLive ? 'Reading unavailable' : grid > .01 ? 'Importing' : grid < -.01 ? 'Exporting' : 'Balanced' });
  const load = finitePower(site?.load_kw);
  const vehicles = (st?.vehicles ?? []).filter(v => v.enabled === true);
  nodes.push({ id: 'home', kind: 'home', name: 'Home', power: load, injection: load === null ? null : -load,
    live: siteLive && load !== null, status: vehicles.length ? 'Total including EV' : 'Household demand' });
  for (const v of vehicles) {
    const r = v.reading;
    // MG supplies receipt-dated charging state. Independent home confirmation
    // establishes direction without inventing a device timestamp or power.
    const fresh = recentReading(r, now, 25) && v.poll?.ok !== false;
    const verified = freshReading(r, now, 25);
    const charging = r?.charging === 1 || r?.charging === true;
    const confirmed = v.home_charging?.confirmed === true;
    const estimated = v.home_charging?.source === 'plan_assumption';
    const power = finitePower(r?.charge_kw);
    const live = siteLive && fresh && charging && confirmed && !estimated && (power === null || power > .01);
    const state = v.home_charging?.source === 'power_mismatch' ? charging ? 'Charging away from home' : 'Home charging unconfirmed'
      : charging ? confirmed ? estimated ? 'Home charging assumed' : power === null ? 'Charging at home · power unknown' : 'Charging at home' : 'Charging · home unconfirmed'
      : r?.plugged_in === 1 || r?.plugged_in === true ? 'Plugged in'
      : r?.charging == null && r?.plugged_in == null ? 'Charge state unknown' : 'Not charging';
    nodes.push({ id: `ev:${v.id}`, kind: 'ev', name: v.name ?? 'EV', power: fresh ? power : null, injection: null,
      live, device: v, soc: percent(r?.soc),
      status: !r ? 'Reading unavailable' : v.poll?.ok === false ? 'Connection needs attention'
        : !fresh ? 'Reading out of date' : `${state}${verified ? '' : ' · reported'}`,
      note: fresh && !verified ? 'Charging state and power are vehicle-reported; device timestamp unavailable. Animation shows direction only when home charging is confirmed.' : undefined });
  }
  const primary = nodes.filter(n => n.kind !== 'ev');
  // Missing readings must not disappear inside the backend's aggregate sums.
  const incomplete = systems.some(s => !s.reading || s.poll?.ok === false || !freshReading(s.reading, now) || !!s.reading.fault
    || ((s.pv_kwp ?? 0) > 0 && finitePower(s.reading.pv_kw) === null) || (s.battery && net(s.reading.discharge_kw, s.reading.charge_kw) === null));
  const balance = primary.some(n => n.injection === null) ? null : primary.reduce((sum, n) => sum + n.injection!, 0);
  const supply = primary.reduce((sum, n) => sum + Math.max(0, n.injection ?? 0), 0);
  const mismatch = balance !== null && Math.abs(balance) > Math.max(.2, supply * .08);
  const live = siteLive && !incomplete && !mismatch && primary.every(n => n.live);
  // The aggregate EV estimate can lag vehicle polling; it is not a separate
  // meter. Compare reported car power with total home demand instead.
  const evs = nodes.filter(n => n.kind === 'ev' && n.live);
  const evTotal = evs.reduce((sum, n) => sum + (n.power ?? 0), 0);
  if (load === null || load <= .01 || evTotal > load + Math.max(.3, evTotal * .2)) evs.forEach(n => { n.live = false; });
  return { nodes, live, balance, message: !site ? 'Waiting for readings' : !siteLive ? 'Readings unavailable or out of date'
    : incomplete || primary.some(n => !n.live) ? 'Some readings unavailable · flows paused'
    : mismatch ? 'Readings do not balance · flows paused' : balance !== null && Math.abs(balance) > .01 ? 'Approximate net flows' : 'Live net flows' };
}
export interface Point { x: number; y: number }
export interface NodeBox { x: number; y: number; w: number; h: number }
export interface FlowSegment { id: string; points: Point[]; power: number | null; kind: EnergyKind | 'bus'; sources: Source[]; active: boolean }
export interface EnergyGeometry { width: number; height: number; boxes: Record<string, NodeBox>; segments: FlowSegment[]; busX: number }
/** Pixel geometry matches the HTML overlay; no SVG scaling changes dash spacing. */
export function buildEnergyGeometry(model: EnergyModel, width = 640): EnergyGeometry {
  width = Math.max(200, width);
  const compact = width < 480;
  const leftW = compact ? Math.min(126, width * .38) : Math.min(182, width * .29);
  const rightW = compact ? Math.min(142, width * .43) : Math.min(208, width * .33);
  const leftX = 6 + leftW / 2, rightX = width - 6 - rightW / 2;
  const busX = (6 + leftW + width - 6 - rightW) / 2;
  const sources = model.nodes.filter(n => n.kind !== 'home' && n.kind !== 'ev');
  const cars = model.nodes.filter(n => n.kind === 'ev');
  const height = Math.max(390, sources.length * 126 + 12, 206 + cars.length * 128);
  const boxes: Record<string, NodeBox> = {};
  sources.forEach((n, i) => { boxes[n.id] = { x: leftX, y: sources.length === 1 ? height / 2 : 66 + i * (height - 132) / (sources.length - 1), w: leftW, h: 112 }; });
  boxes.home = { x: rightX, y: cars.length ? 99 : height / 2, w: rightW, h: 178 };
  cars.forEach((n, i) => { boxes[n.id] = { x: rightX, y: 258 + i * 128, w: rightW, h: 112 }; });
  const segments: FlowSegment[] = [];
  const p = (x: number, y: number): Point => ({ x, y });
  function add(id: string, points: Point[], signed: number | null, kind: FlowSegment['kind'], valid = true) {
    segments.push({ id, points: (signed ?? 0) < 0 ? [...points].reverse() : points, power: signed === null ? null : Math.abs(signed), kind,
      sources: [], active: model.live && valid && (signed === null ? kind === 'ev' : Math.abs(signed) > .01) });
  }
  const taps: { id: string; y: number; injection: number }[] = [];
  sources.forEach(n => {
    const b = boxes[n.id];
    add(`device:${n.id}`, [p(b.x + b.w / 2, b.y), p(busX, b.y)], n.injection, n.kind, n.live);
    taps.push({ id: n.id, y: b.y, injection: n.injection ?? 0 });
  });
  const home = model.nodes.find(n => n.kind === 'home')!;
  const hb = boxes.home;
  add('device:home', [p(busX, hb.y), p(hb.x - hb.w / 2, hb.y)], home.power, 'home', home.live);
  taps.push({ id: 'home', y: hb.y, injection: home.injection ?? 0 });
  taps.sort((a, b) => a.y - b.y || a.id.localeCompare(b.id));
  let cumulative = 0;
  for (let i = 0; i < taps.length - 1; i++) {
    cumulative += taps[i].injection;
    if (taps[i + 1].y > taps[i].y) add(`bus:${taps[i].id}:${taps[i + 1].id}`, [p(busX, taps[i].y), p(busX, taps[i + 1].y)], cumulative, 'bus');
  }
  // Propagate source identities through the directed net-flow graph, including converging bus flows.
  const key = (q: Point) => `${q.x.toFixed(3)}:${q.y.toFixed(3)}`;
  const incoming = new Map<string, FlowSegment[]>();
  for (const s of segments.filter(s => s.active)) {
    const end = key(s.points[s.points.length - 1]);
    incoming.set(end, [...(incoming.get(end) ?? []), s]);
  }
  const memo = new Map<string, Source[]>();
  function contributors(s: FlowSegment, visiting = new Set<string>()): Source[] {
    if (memo.has(s.id)) return memo.get(s.id)!;
    if (visiting.has(s.id)) return [];
    const next = new Set(visiting).add(s.id);
    const own = ['solar', 'grid', 'battery'].includes(s.kind) && s.points[0].x < s.points[s.points.length - 1].x;
    const found = own ? [s.kind as Source] : (incoming.get(key(s.points[0])) ?? []).flatMap(up => contributors(up, next));
    const ordered = (['solar', 'grid', 'battery'] as Source[]).filter(c => found.includes(c));
    memo.set(s.id, ordered);
    return ordered;
  }
  segments.forEach(s => { s.sources = s.active ? contributors(s) : []; });
  if (cars.length === 1) {
    const n = cars[0], b = boxes[n.id];
    add(`ev:${n.id}`, [p(hb.x, hb.y + hb.h / 2), p(b.x, b.y - b.h / 2)], n.power, 'ev', n.live);
  } else if (cars.length > 1) {
    const evX = hb.x - hb.w / 2 - 8;
    const startY = hb.y + hb.h / 2;
    // One outlet and trunk; each branch is a subset of the inclusive home load.
    const total = cars.some(n => n.live && n.power === null) ? null : cars.reduce((sum, n) => sum + (n.live ? n.power ?? 0 : 0), 0);
    add('ev:outlet', [p(hb.x, startY), p(hb.x, startY + 4), p(evX, startY + 4)], total, 'ev');
    let previousY = startY + 4;
    cars.forEach((n, i) => {
      const b = boxes[n.id], tapY = b.y - b.h / 2 - 10;
      const remaining = cars.slice(i).some(n => n.live && n.power === null) ? null : cars.slice(i).reduce((sum, car) => sum + (car.live ? car.power ?? 0 : 0), 0);
      add(`ev:bus:${n.id}`, [p(evX, previousY), p(evX, tapY)], remaining, 'ev');
      add(`ev:${n.id}`, [p(evX, tapY), p(b.x, tapY), p(b.x, b.y - b.h / 2)], n.power, 'ev', n.live);
      previousY = tapY;
    });
  }
  return { width, height, boxes, segments, busX };
}
export const flowPath = (points: Point[]) => points.filter((p, i) => !i || p.x !== points[i - 1].x || p.y !== points[i - 1].y)
  .map((p, i) => `${i ? 'L' : 'M'} ${p.x} ${p.y}`).join(' ');
