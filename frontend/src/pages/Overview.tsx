import { useState, type ReactNode } from 'react';
import Box from '@mui/material/Box';
import Dialog from '@mui/material/Dialog';
import DialogTitle from '@mui/material/DialogTitle';
import DialogContent from '@mui/material/DialogContent';
import DialogActions from '@mui/material/DialogActions';
import ChargeDialog from '../components/ChargeDialog';
import EnergyFlow from '../components/overview/EnergyFlow';
import Grid from '@mui/material/Grid';
import Stack from '@mui/material/Stack';
import Typography from '@mui/material/Typography';
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import Card from '@mui/material/Card';
import Collapse from '@mui/material/Collapse';
import Link from '@mui/material/Link';
import { useColorScheme } from '@mui/material/styles';
import ExpandMoreRounded from '@mui/icons-material/ExpandMoreRounded';
import AcUnitRounded from '@mui/icons-material/AcUnitRounded';
import ContentCutRounded from '@mui/icons-material/ContentCutRounded';
import EvStationRounded from '@mui/icons-material/EvStationRounded';
import CheckCircleRounded from '@mui/icons-material/CheckCircleRounded';
import RadioButtonUncheckedRounded from '@mui/icons-material/RadioButtonUncheckedRounded';
import { get, post, errorText } from '../lib/api';
import { useLoad, useNow } from '../lib/hooks';
import { useApp } from '../lib/app';
import { action } from '../lib/actions';
import { tokens, ACTION_COLOR } from '../theme';
import * as f from '../lib/fmt';
import { ErrorState, Facts, HelpTip, LoadingBlock, Section, useToast } from '../components/common';
import VehicleControls from '../components/VehicleControls';
import BatteryModeControls from '../components/BatteryModeControls';
import ControlRetry from '../components/ControlRetry';
import QuickActions from '../components/QuickActions';
import Scheduled, { describe, type Holiday, type Override } from '../components/Scheduled';
import AlertsList, { type NotificationsDoc } from '../components/AlertsList';

export function useTokens() {
  const { mode, systemMode } = useColorScheme();
  const dark = (mode === 'system' ? systemMode : mode) === 'dark';
  return { t: dark ? tokens.dark : tokens.light, actions: dark ? ACTION_COLOR.dark : ACTION_COLOR.light, dark };
}

type Selection = { kind: 'solar' | 'grid' | 'home' | 'battery' | 'ev' | 'finance' | 'household' | 'alerts'; device?: any };

export default function Overview() {
  const { status: st, statusError, reloadStatus, can } = useApp();
  const now = useNow();
  const [selected, setSelected] = useState<Selection | null>(null);
  const [charging, setCharging] = useState<any>(null);
  const [alertsOpen, setAlertsOpen] = useState(false);
  const sched = useLoad(() => Promise.all([get<Holiday[]>('/api/holidays'), get<Override[]>('/api/overrides')]), [Math.floor(now / 60000)]);
  const alerts = useLoad<NotificationsDoc>(() => get('/api/notifications?limit=10&unread=true'), [st?.unread]);
  const toast = useToast();
  if (!st) return statusError ? <ErrorState message={statusError} onRetry={reloadStatus} /> : <OverviewSkeleton />;
  const vehicles = (st.vehicles ?? []).filter((v: any) => v.enabled);
  const systems = (st.systems ?? []).filter((s: any) => s.enabled);
  const hasSystems = systems.length > 0;
  const hasBattery = systems.some((s: any) => !!s.battery);
  const hasSolar = systems.some((s: any) => s.pv_kwp > 0 || (s.pv_kwp == null && (s.reading?.pv_kw > 0))) || (systems.every((s: any) => s.pv_kwp == null) && (st.today?.solar_kwh > 0 || st.site?.solar_kw > 0));
  const setupNeeded = !st.demo && (!hasSystems || (st.weather_enabled && !st.site_located) || st.using_example_tariff);
  const items = sched.data ? describe(sched.data[0], sched.data[1], vehicles, now) : [];
  const refresh = () => { void sched.reload(); void reloadStatus(); };
  const select = (kind: 'solar' | 'grid' | 'home' | 'battery' | 'ev', device?: any) => setSelected({ kind, device });
  const vehicle = selected?.kind === 'ev' ? vehicles.find((v: any) => v.id === selected.device?.id) : null;
  const system = systems.find((s: any) => s.id === selected?.device?.id);
  const title = selected?.kind === 'ev' ? vehicle?.name ?? 'Vehicles' : ({ solar: 'Solar details', grid: 'Grid details', home: 'Home details', battery: 'Battery details', finance: 'Electricity cost details', household: 'Household actions', alerts: 'Alert details' } as Record<string, string>)[selected?.kind ?? ''];
  async function dismissAlert(id?: number) {
    try {
      await post('/api/notifications/seen' + (id == null ? '' : `?notification_id=${id}`));
      await Promise.all([alerts.reload(), reloadStatus()]);
    } catch (e) { toast(errorText(e), 'error'); }
  }
  return <Box>
    <Banners st={st} now={now} />
    <Stack direction="row" useFlexGap sx={{ justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 1.5, mb: 2.5 }}>
      <Box><Typography variant="h1">Overview</Typography><Typography color="text.secondary" variant="body2">Energy today · {f.dayKey(now)}</Typography></Box>
      {hasSystems && can('member') && <Button variant="outlined" onClick={() => setSelected({ kind: 'household' })}>Household actions</Button>}
    </Stack>
    {setupNeeded && (can('admin') || !hasSystems) && <Box sx={{ mb: 2.5 }}><GetStarted st={st} hasSystems={hasSystems} /></Box>}
    {hasSystems && <>
      <Card component="section" aria-label="Your home energy" sx={{ borderRadius: 2, overflow: 'hidden', border: 1, borderColor: 'divider' }}>
        <Stack direction="row" sx={{ px: { xs: 2, sm: 3 }, pt: 2, justifyContent: 'space-between', alignItems: 'center' }}>
          <Typography variant="overline" component="h2">Today at home</Typography>
          <Button size="small" onClick={() => setSelected({ kind: 'finance' })}>Electricity cost details</Button>
        </Stack>
        <Box sx={{ mx: { xs: 2, sm: 3 }, py: 2, display: 'grid', gridTemplateColumns: { xs: '1fr 1fr', sm: hasSolar ? '1fr 1.1fr 1fr' : '1fr 1fr' }, gap: 2.5, borderBottom: 1, borderColor: 'divider' }}>
          <HeroFigure label="Spent today so far" value={f.netCost(st.money?.today?.net_aud)} sub={st.money?.today?.coverage != null ? `${f.pct(st.money.today.coverage * 100)} of elapsed time recorded · includes supply` : 'Recorded cost unavailable'} />
          <HeroFigure label="Estimated total today" value={f.netCost(st.money?.projected_today)} sub="Modelled · recorded cost + plan until midnight" />
          {hasSolar && <Box sx={{ gridColumn: { xs: '1 / -1', sm: 'auto' }, color: 'solar.main' }}>
            <HeroFigure label="Solar generated today" value={f.kwh(st.today?.solar_kwh)} sub={<>Recorded · <strong>{f.kwh(st.solar_estimate?.rest_today)}</strong> remaining forecast (modelled)</>} />
          </Box>}
        </Box>
        <Stack direction="row" useFlexGap sx={{ px: { xs: 2, sm: 3 }, py: 1.5, gap: 2, flexWrap: 'wrap', alignItems: 'center' }}>
          <Typography variant="caption" color="text.secondary">CURRENT RATES {st.tariff?.label && `· ${st.tariff.label}`}</Typography>
          <Typography variant="body2">Buy <strong>{f.cents(st.tariff?.buy)}/kWh</strong></Typography>
          <Typography variant="body2">Feed-in <strong>{f.cents(st.tariff?.sell)}/kWh</strong></Typography>
          <Link href="#/plan" variant="caption" sx={{ ml: 'auto' }}>View plan</Link>
        </Stack>
        <Box sx={{ px: { xs: 1, sm: 3 }, pt: 1, pb: 2 }}>
          <EnergyFlow st={st} now={now} onSelect={select} />
          <Typography variant="caption" color="text.secondary" sx={{ px: 1 }}>Latest site reading: {st.site?.ts ? f.relative(st.site.ts, now) : 'unavailable'}.</Typography>
        </Box>
        <RightNow st={st} now={now} />
      </Card>
      <Box sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr', md: '1fr 1fr' }, gap: 2.5, mt: 2.5 }}>
        <Section title="Scheduled & active" action={<Button size="small" href="#/plan">View plan</Button>}>
          {sched.error ? <Button onClick={() => void sched.reload()}>Retry schedule</Button> : !sched.data ? <LoadingBlock /> : <Scheduled items={items} canEdit={can('member')} onChanged={refresh} />}
        </Section>
        <Section title="Weather & solar outlook">
          <Facts rows={[
            ['Temperature', st.weather?.temperature != null ? f.n(st.weather.temperature, 1) + ' °C' : '–'],
            ['Cloud cover', f.pct(st.weather?.cloud_cover)],
            ['Solar next hour · modelled', f.kwh(st.solar_estimate?.next_hour)],
            ['Solar remaining today · modelled', f.kwh(st.solar_estimate?.rest_today)],
          ]} />
          <Typography variant="caption" color="text.secondary" component="p" sx={{ mt: 1 }}>{st.weather ? `${st.demo ? 'Simulated weather' : 'Open-Meteo'} · updated ${f.relative(st.weather.fetched_at)}` : 'Weather unavailable'}{st.solar_estimate?.created_at ? ` · Forecast made ${f.relative(st.solar_estimate.created_at)}` : ''}</Typography>
          {can('admin') && !st.weather && <Button href="#/settings/home/location">Configure weather</Button>}
        </Section>
      </Box>
      <Box sx={{ mt: 2.5 }}><Advice st={st} /></Box>
      <Box aria-label="Cost history" sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr 1fr', md: 'repeat(4, 1fr)' }, gap: 2, my: 2.5, py: 2.5, borderBlock: 1, borderColor: 'divider' }}>
        {[['yesterday', 'Yesterday'], ['this_week', 'This week so far'], ['last_week', 'Last week']].map(([key, label]) => <Box key={key}><Link href="#/history" underline="hover" color="inherit"><Figure label={label} value={f.netCost(st.money?.[key]?.net_aud)} sub={st.money?.[key]?.coverage != null ? `${f.pct(st.money[key].coverage * 100)} recorded coverage` : 'No recorded cost'} /></Link></Box>)}
        <Box><Typography variant="caption" color="text.secondary">Understand your energy</Typography><Button href="#/history" sx={{ display: 'block' }}>Explore history</Button></Box>
      </Box>
    </>}
    <Box sx={{ py: 1 }}>
      <Button onClick={() => setAlertsOpen(!alertsOpen)} aria-expanded={alertsOpen} aria-controls="overview-alerts" endIcon={<ExpandMoreRounded />}>Alerts{alerts.data ? ` · ${alerts.data.notifications.length} unread` : ''}</Button>
      <Collapse in={alertsOpen} id="overview-alerts"><Box sx={{ mt: 1 }}>
        {alerts.error ? <><Typography variant="body2">Alerts unavailable.</Typography><Button onClick={() => void alerts.reload()}>Retry alerts</Button></> : !alerts.data ? <LoadingBlock /> : !alerts.data.notifications.length ? <Typography variant="body2" color="text.secondary">No unread alerts.</Typography> : <>
          {alerts.data.notifications.map(n => <Stack key={n.id} direction="row" sx={{ alignItems: 'center', justifyContent: 'space-between', borderBottom: 1, borderColor: 'divider', py: 1 }}><Typography variant="body2">{n.title}</Typography><Button size="small" aria-label={`View alert: ${n.title}`} onClick={() => setSelected({ kind: 'alerts', device: n })}>View details</Button></Stack>)}
          {can('member') && <Button onClick={() => void dismissAlert()}>Clear all alerts</Button>}
        </>}
      </Box></Collapse>
    </Box>
    <Dialog open={!!selected} onClose={() => setSelected(null)} fullWidth maxWidth="sm" aria-labelledby="overview-detail-title">
      <DialogTitle id="overview-detail-title">{title}</DialogTitle>
      <DialogContent dividers sx={{ overflowWrap: 'anywhere' }}>
        {selected?.kind === 'finance' && <ElectricityCost periods={st.money ?? {}} today={st.today} projected={st.money?.projected_today} />}
        {selected?.kind === 'household' && can('member') && <QuickActions scope="household" hasBattery={hasBattery} vehicles={vehicles} onDone={refresh} />}
        {selected?.kind === 'battery' && <Stack spacing={2}>
          {system && <><Typography variant="subtitle2">{system.name}</Typography><Facts rows={[
            ['Selected battery level · last reading', f.pct(system.reading?.soc)],
            ['Last reading', system.reading?.ts ? f.relative(system.reading.ts, now) : '–'],
            ['Stored energy · estimated from level', system.reading?.soc != null && system.battery?.capacity_kwh != null ? f.kwh(system.reading.soc / 100 * system.battery.capacity_kwh) : '–'],
            ['Charging · last reading', f.kw(system.reading?.charge_kw)],
            ['Discharging · last reading', f.kw(system.reading?.discharge_kw)],
          ]} />{system.poll?.ok === false && <Alert severity="warning">{system.poll.error || 'Battery reading unavailable'}</Alert>}</>}
          <Facts rows={[["Household battery level", f.pct(st.site?.soc)], ['Household stored energy', f.kwh(st.site?.stored_kwh)], ['Planning reserve', f.pct(st.battery_reserve_pct)]]} />
          {st.site?.soc == null && <Typography variant="body2">Level unknown; the planner treats the battery as at reserve.</Typography>}
          {systems.filter((s: any) => s.battery && (!selected.device?.id || selected.device.id === s.id)).map((s: any) => <Box key={s.id}><Typography variant="subtitle2">{s.name}</Typography><BatteryModeControls system={s} /></Box>)}
          <Button href="#/plan" onClick={() => setSelected(null)}>View battery plan</Button>
        </Stack>}
        {selected?.kind === 'ev' && (vehicle ? <Stack spacing={2}>
          <Facts rows={[["Battery level", f.pct(vehicle.reading?.soc ?? vehicle.manual_soc)], ['Reading', vehicle.reading?.ts ? f.relative(vehicle.reading.ts, now) : '–'], ['Connection', vehicle.reading?.plugged_in === 1 ? 'Plugged in' : vehicle.reading?.plugged_in === 0 ? 'Unplugged' : '–']]} />
          {(vehicle.reading?.time_verified === 0 || vehicle.reading?.time_verified === false) && <Typography variant="caption" color="text.secondary">The vehicle reports its state without a verified device timestamp. Charging direction uses home confirmation; unknown power stays unknown.</Typography>}
          {vehicle.poll?.ok === false && <Alert severity="warning">{vehicle.poll.error || 'Vehicle reading unavailable'}</Alert>}
          {can('member') && <Button variant="contained" onClick={() => { setSelected(null); setCharging(vehicle); }}>Plan charging</Button>}
          <VehicleControls vehicle={vehicle} climate />
        </Stack> : <Stack>{vehicles.map((v: any) => <Button key={v.id} onClick={() => select('ev', v)}>{v.name}</Button>)}</Stack>)}
        {selected?.kind === 'solar' && <Facts rows={[
          [system ? `${system.name} solar · last reading` : 'Household solar now', f.kw(system ? system.reading?.pv_kw : st.site?.solar_kw)],
          ['Last reading', (system ? system.reading?.ts : st.site?.ts) ? f.relative(system ? system.reading.ts : st.site.ts, now) : '–'],
          ['Household generated today · recorded', f.kwh(st.today?.solar_kwh)],
          ['Household remaining today · modelled', f.kwh(st.solar_estimate?.rest_today)],
        ]} />}
        {selected?.kind === 'grid' && <Facts rows={[["Importing", f.kw(st.site?.import_kw)], ['Exporting', f.kw(st.site?.export_kw)], ['Buy rate', f.cents(st.tariff?.buy) + '/kWh'], ['Feed-in rate', f.cents(st.tariff?.sell) + '/kWh']]} />}
        {selected?.kind === 'home' && <><Facts rows={[["Home use now · includes EV", f.kw(st.site?.load_kw)], ['Used today · recorded', f.kwh(st.today?.load_kwh)]]} /><Typography variant="body2" sx={{ mt: 2 }}>EV charging is included in home use, not added to it.</Typography>{can('member') && <Button onClick={() => setSelected({ kind: 'household' })}>Household actions</Button>}</>}
        {selected?.kind === 'alerts' && alerts.data && <AlertsList doc={{ ...alerts.data, notifications: alerts.data.notifications.filter(n => n.id === selected.device?.id) }} onDismiss={can('member') ? id => { void dismissAlert(id); setSelected(null); } : undefined} />}
      </DialogContent>
      <DialogActions><Button onClick={() => setSelected(null)}>Return to overview</Button></DialogActions>
    </Dialog>
    {charging && can('member') && <ChargeDialog vehicle={charging} initialMode="ready_by" onClose={() => { setSelected({ kind: 'ev', device: charging }); setCharging(null); }} onDone={() => { setSelected({ kind: 'ev', device: charging }); setCharging(null); refresh(); }} />}
    <Typography variant="caption" color="text.secondary" component="p" sx={{ mt: 2 }}>Updated {f.time(st.server_time)} ({f.getZone().replace('_', ' ')} time). Checks for new readings every 30 seconds.</Typography>
  </Box>;
}

function HeroFigure({ label, value, sub }: { label: string; value: string; sub: ReactNode }) {
  const { t } = useTokens();
  const credit = value.endsWith(' credit');
  const amount = value.replace(/ (cost|credit)$/, '');
  return <Box sx={{ minWidth: 0 }}>
    <Typography variant="caption" component="h3" color="text.secondary">{label}</Typography>
    <Typography component="p" sx={{ fontSize: { xs: '1.8rem', sm: '2.5rem', lg: '2.9rem' }, fontWeight: 600, letterSpacing: '-.04em', lineHeight: 1.35, my: .5, color: credit ? t.batteryText : undefined }}>
      {credit ? '−' : ''}{amount}{credit && <Box component="span" sx={{ fontSize: '.75rem', letterSpacing: 0, ml: .75 }}>credit</Box>}
    </Typography>
    <Typography variant="caption" color="text.secondary" component="p">{sub}</Typography>
  </Box>;
}

function OverviewSkeleton() {
  return (
    <Grid container spacing={2.5}>
      <Grid size={{ xs: 12, md: 8 }} sx={{ display: 'grid', gap: 2.5 }}>
        <LoadingBlock height={150} /><LoadingBlock height={220} /><LoadingBlock height={120} />
      </Grid>
      <Grid size={{ xs: 12, md: 4 }} sx={{ display: 'grid', gap: 2.5 }}>
        <LoadingBlock height={200} /><LoadingBlock height={160} />
      </Grid>
    </Grid>
  );
}

/* ----------------------------------------------------------------- banners */
function Banners({ st, now }: { st: any; now: number }) {
  const { can } = useApp();
  const [diagnostic, setDiagnostic] = useState<{ title: string; body: string } | null>(null);
  const out: ReactNode[] = [];
  for (const p of st.pending_tariffs ?? []) {
    out.push(
      <Alert key={`t${p.id}`} severity="warning" action={can('admin') && <Button color="inherit" size="small" href="#/settings/home">Activate when confirmed</Button>}>
        {p.name}{p.retailer ? ` (${p.retailer})` : ''} isn’t active yet. Planning still uses your current tariff.
      </Alert>);
  }
  const site = st.site;
  const hasSystems = (st.systems ?? []).some((x: any) => x.enabled);
  if (!site) {
    if (hasSystems) out.push(<Alert key="nosite" severity="error">No readings yet. Check Settings › Solar &amp; batteries and run Test connection.</Alert>);
  } else if (f.ageMinutes(site.ts, now) > 15) out.push(<Alert key="stale" severity="error">Latest readings are from {f.relative(site.ts, now)}. Figures below may be out of date.</Alert>);
  if (site?.fault) out.push(<Alert key="fault" severity="error">A device reports a fault. Check the inverter’s own app.</Alert>);
  // No heartbeat yet just means the worker hasn't finished its first cycle (e.g. right after setup).
  if (st.heartbeat && f.ageMinutes(st.heartbeat, now) > 10) out.push(<Alert key="beat" severity="error">The background worker has been silent since {f.relative(st.heartbeat, now)}. Plans and readings aren’t updating.</Alert>);
  for (const s of st.systems ?? []) {
    if (s.enabled && s.poll && !s.poll.ok)
      out.push(<Alert key={`p${s.id}`} severity="warning" action={s.poll.error && <Button color="inherit" size="small" onClick={() => setDiagnostic({ title: `${s.name} connection details`, body: s.poll.error })}>Details</Button>}>Can’t read {s.name} since {f.relative(s.poll.since, now)}.</Alert>);
  }
  const recovery = st.control_retry;
  if ((st.mode === 'automatic' && ((st.guards ?? []).length || recovery)) || recovery?.phase === 'release') {
    const reasons = [...new Set<string>([...(st.mode === 'automatic' ? st.guards ?? [] : []), ...(recovery ? [recovery.reason] : [])])];
    out.push(<Alert key="guards" severity={recovery?.phase === 'release' ? 'error' : 'warning'}>
      <strong>{recovery?.phase === 'release' ? 'Inverter release unconfirmed.' : 'Automatic control is paused.'}</strong>
      {' '}{reasons.join(' · ')}
      {recovery && <ControlRetry recovery={recovery} />}
    </Alert>);
  }
  if (st.demo && import.meta.env.MODE !== 'demo') out.push(<Alert key="demo" severity="info" variant="outlined"><strong>Demo house.</strong> The readings and three weeks of history are simulated. <Link href="#/plan">Explore the battery plan</Link> or <Link href="#/history">see what each day cost</Link>.</Alert>);
  if (!out.length) return null;
  return <><Stack spacing={1.25} sx={{ mb: 2.5 }}>{out}</Stack><Dialog open={!!diagnostic} onClose={() => setDiagnostic(null)} fullWidth maxWidth="sm" aria-labelledby="diagnostic-title"><DialogTitle id="diagnostic-title">{diagnostic?.title}</DialogTitle><DialogContent dividers sx={{ overflowWrap: 'anywhere' }}><Typography sx={{ overflowWrap: 'anywhere' }}>{diagnostic?.body}</Typography></DialogContent><DialogActions><Button onClick={() => setDiagnostic(null)}>Return to overview</Button></DialogActions></Dialog></>;
}

/* --------------------------------------------------------------- right now */
function RightNow({ st, now }: { st: any; now: number }) {
  const [why, setWhy] = useState(false);
  const { actions, dark } = useTokens();
  const d = st.decision;
  const s = d?.summary ?? {};
  const manual = (st.systems ?? []).filter((system: any) => system.manual_mode);
  const current = st.current_control;
  const measuredCharge = (current?.measured_grid_charge_kw ?? 0) > .15;
  const mode = measuredCharge ? 'force_charge' : current?.mode;
  const a = action(mode);
  const color = (actions as Record<string, string>)[mode] ?? actions.self_use;
  const t = st.tariff;
  return (
    <Card component="section" aria-labelledby="now-title" sx={{
      p: { xs: 2, sm: 2.5 }, border: 0, borderRadius: 0, borderTop: 1, borderColor: 'divider', boxShadow: 'none',
      bgcolor: dark ? '#14263F' : '#E8EFF8',
    }}>
      <Stack direction={{ xs: 'column', sm: 'row' }} spacing={{ xs: 2, sm: 3 }} sx={{ alignItems: { sm: 'center' } }}>
        <Stack direction="row" spacing={2} sx={{ flex: 1, minWidth: 0, alignItems: 'flex-start' }}>
          <Box aria-hidden sx={{ width: 40, height: 40, borderRadius: 2, display: 'grid', placeItems: 'center', flexShrink: 0, bgcolor: color, color: mode === 'export_priority' || (dark && mode !== 'self_use') ? '#0E2A47' : '#fff' }}>
            <a.Icon sx={{ fontSize: 24 }} />
          </Box>
          <Box sx={{ minWidth: 0 }}>
            <Typography id="now-title" variant="overline" component="h2" color="text.secondary" sx={{ display: 'block', lineHeight: 1.6 }}>Current plan</Typography>
            <Typography variant="h5" component="p" sx={{ fontSize: { xs: '1.1rem', sm: '1.2rem' } }}>{measuredCharge ? 'Grid charging detected'
              : current?.phase === 'monitor' ? 'Automatic battery control off'
              : current?.phase === 'paused' ? 'Battery control paused'
              : current?.phase === 'confirmed' ? manual.length > 1 ? 'Temporary battery modes' : mode === 'mixed' ? 'Multiple battery modes' : a.label
              : d ? 'Waiting for device confirmation' : 'No plan yet'}</Typography>
            <Typography variant="body2" sx={{ mt: 0.5, color: 'text.secondary' }}>
              {measuredCharge ? `The battery is taking grid power in the reading from ${f.time(current.measured_at)}. ` : ''}
              {manual.length ? manual.map((system: any) => `${system.name}: ${system.manual_mode.confirmed ? 'confirmed' : 'requested'} ${action(system.manual_mode.mode).label.toLowerCase()} until ${f.when(system.manual_mode.end)}.`).join(' ')
                : current?.reason ?? 'The planner runs when readings arrive.'}
            </Typography>
            {current?.plan_action && <Typography variant="caption" component="p" color="text.secondary" sx={{ mt: .75 }}>
              Plan for this interval: {action(current.plan_action).label.toLowerCase()}.{current.planned_import_kw != null ? ` Forecast import ${f.kw(current.planned_import_kw)}.` : ''}
            </Typography>}
            {d && (
              <Button size="small" onClick={() => setWhy(!why)} aria-expanded={why} aria-controls="why-panel"
                endIcon={<ExpandMoreRounded sx={{ transform: why ? 'rotate(180deg)' : 'none', transition: 'transform .2s' }} />}
                sx={{ mt: 0.5, ml: -1 }}>
                Why?
              </Button>
            )}
          </Box>
        </Stack>
      </Stack>
      {why && (st.tariff_today ?? []).length > 0 && <PriceDay periods={st.tariff_today} now={now} />}
      {d && (
        <Collapse in={why} id="why-panel">
          <Box sx={{ mt: 2, p: 2, borderRadius: 3, bgcolor: 'background.paper' }}>
            <Typography variant="body2" sx={{ mb: 1.5 }}>{a.help}</Typography>
            {current?.plan_reason && <Typography variant="body2" sx={{ mb: 1.5 }}>Current plan reasoning: {current.plan_reason}</Typography>}
            <Facts rows={[
              ['Plan made', `${f.time(d.created_at)} (${f.relative(d.created_at, now)})`],
              !manual.length ? ['Saving vs self-use', <>{f.money(s.modelled_saving_24h_aud)} over 24 h <Typography component="span" variant="caption" color="text.secondary">(modelled)</Typography></>] : null,
              ['Forecast confidence', s.confidence === 'established' ? 'Established' : s.confidence ?? '–'],
              t?.allowances?.length ? ['Allowances', t.allowances.map((x: any) => `${x.kwh_per_day} kWh/day ${x.kind}, then ${f.cents(x.rate_after)}`).join('; ')] : null,
              (s.overrides ?? []).length ? ['Your overrides', s.overrides.map((o: any) => (typeof o === 'string' ? o : o.kind)).join(', ')] : null,
            ]} />
            <Link href="#/plan" variant="body2" sx={{ display: 'inline-block', mt: 1.5, fontWeight: 600 }}>See the 48-hour plan</Link>
          </Box>
        </Collapse>
      )}
    </Card>
  );
}

/* -------------------------------------------------------------- live power */
/** Shown until a system is added: what to set up, in order, with a link to each place. */
function GetStarted({ st, hasSystems }: { st: any; hasSystems: boolean }) {
  const { can } = useApp();
  if (!can('admin')) {
    return (
      <Section title="Not set up yet">
        <Typography>kWattson hasn’t been connected to a solar system yet. Ask an admin to finish setting it up.</Typography>
      </Section>
    );
  }
  const steps = [
    { done: !!st.site_located || !st.weather_enabled, title: 'Set your location and time zone', text: 'Use approximate coordinates for the local weather forecast.', href: '#/settings/home/location', button: 'Set location' },
    { done: !st.using_example_tariff, title: 'Set your electricity prices', text: 'Use the rates from your bill. The starting plan uses example prices.', href: '#/settings/home/tariffs', button: 'Set prices' },
    { done: hasSystems, title: 'Connect your inverter', text: 'Have the inverter rating and battery limits handy. You can test the connection before saving.', href: '#/settings/systems/add', button: 'Add a system' },
  ];
  const completed = steps.filter((step) => step.done).length;
  return (
    <Section title="Let’s get you set up">
      <Typography color="text.secondary" sx={{ mb: 2 }}>Monitoring setup · {completed} of {steps.length} complete. You can leave and come back at any time.</Typography>
      <Stack component="ol" spacing={1.5} sx={{ m: 0, p: 0, listStyle: 'none' }}>
        {steps.map((step) => (
          <Box component="li" key={step.title} sx={{ display: 'grid', gridTemplateColumns: { xs: 'auto 1fr', sm: 'auto 1fr auto' }, columnGap: 1.5, rowGap: 0.75, alignItems: 'start' }}>
            {step.done
              ? <CheckCircleRounded sx={{ color: 'success.main', mt: 0.25 }} aria-label="Done" />
              : <RadioButtonUncheckedRounded sx={{ color: 'text.disabled', mt: 0.25 }} aria-label="Not done yet" />}
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography sx={{ fontWeight: 600 }}>{step.title}</Typography>
              <Typography variant="body2" color="text.secondary">{step.text}</Typography>
            </Box>
            {!step.done && <Button variant="outlined" size="small" href={step.href} sx={{ gridColumn: { xs: 2, sm: 3 }, justifySelf: 'start' }}>{step.button}</Button>}
          </Box>
        ))}
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mt: 2 }}>Optional · <Link href="#/settings/vehicles/add">Add an EV</Link> or <Link href="#/settings/alerts">choose alerts</Link>.</Typography>
    </Section>
  );
}

/* ------------------------------------------------------------------- today */
function Figure({ label, value, sub, positive }: { label: ReactNode; value: string; sub?: ReactNode; positive?: boolean }) {
  const { t } = useTokens();
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography variant="caption" color="text.secondary" component="h3" sx={{ fontWeight: 600, display: 'flex', alignItems: 'center' }}>{label}</Typography>
      <Typography variant="h5" component="p" sx={{ mt: 0.25, color: positive ? t.batteryText : 'text.primary' }}>{value}</Typography>
      {sub && <Typography variant="caption" color="text.secondary" component="p">{sub}</Typography>}
    </Box>
  );
}

function ElectricityCost({ periods, today, projected }: { periods: Record<string, { net_aud: number; coverage: number } | null>; today?: any; projected?: number | null }) {
  return (
    <Section title="Electricity cost" help={<HelpTip label="Electricity cost">
      Estimates use recorded imports and exports and include daily supply charges for days with readings. Weeks start on Monday in your site time zone.
    </HelpTip>}>
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: 'repeat(2, minmax(0, 1fr))', lg: 'repeat(4, minmax(0, 1fr))' } }}>
        {[['today', 'Today so far'], ['yesterday', 'Yesterday'], ['this_week', 'This week so far'], ['last_week', 'Last week']].map(([key, label]) => {
          const period = periods[key];
          return <Figure key={key} label={label} value={f.netCost(period?.net_aud)} positive={(period?.net_aud ?? 0) < -0.005}
            sub={period ? (period.coverage < 0.99 ? `${f.pct(period.coverage * 100)} of period measured` : undefined) : 'No readings'} />;
        })}
      </Box>
      <Box sx={{ mt: 2, pt: 1.5, borderTop: 1, borderColor: 'divider' }}>
        <Figure label="Today’s projected total" value={f.netCost(projected)} positive={(projected ?? 0) < -0.005}
          sub={projected == null ? 'Waiting for readings and a plan through midnight' : 'Readings so far plus the plan through midnight, including supply'} />
      </Box>
      {today && <Stack spacing={0.5} sx={{ mt: 2, pt: 1.5, borderTop: 1, borderColor: 'divider' }}>
        <Facts rows={[
          ['Today vs plain self-use · modelled comparison', f.better(today.saving_vs_self_use_aud)],
          ['Today vs no solar · modelled comparison', today.no_solar_net_aud != null && today.net_aud != null ? f.better(today.no_solar_net_aud - today.net_aud) : '–'],
        ]} />
        <Typography variant="caption" color="text.secondary">
          Solar {f.kwh(today.solar_kwh)} · used {f.kwh(today.load_kwh)} · imported {f.kwh(today.import_kwh)} · exported {f.kwh(today.export_kwh)}
        </Typography>
      </Stack>}
    </Section>
  );
}

/* ------------------------------------------------------------------ advice */
function Advice({ st }: { st: any }) {
  const { t } = useTokens();
  const a = st.advice ?? {};
  const cards: ReactNode[] = [];
  for (const v of a.vehicles ?? []) {
    if (!v.recommendation) continue;
    const r = v.recommendation;
    cards.push(
      <AdviceCard key={`ev${v.vehicle}`} icon={<EvStationRounded />} tone={{ fg: t.batteryText, bg: t.batteryContainer }} title={`Best time to charge ${v.name}`}>
        {r.text} About {f.money(r.cost_aud)} for {f.kwh(r.energy_kwh, 0)}.
      </AdviceCard>);
  }
  const c = a.climate;
  if (c?.available) {
    cards.push(
      <AdviceCard key="ac" icon={<AcUnitRounded />} tone={{ fg: t.solarText, bg: t.solarContainer }} title={`Good time to ${c.mode === 'heat' ? 'heat' : 'cool'} the house`}>
        {c.reason}{c.estimated_cost_aud != null ? ` About ${f.money(c.estimated_cost_aud)} for ${c.duration_minutes} min.` : ''}
      </AdviceCard>);
  }
  const cl = a.clipping;
  if (cl && (cl.planned_kwh > 0.05 || cl.self_use_kwh > 0.05)) {
    cards.push(
      <AdviceCard key="clip" icon={<ContentCutRounded />} tone={{ fg: t.solarText, bg: t.solarContainer }} title="Solar clipping today">
        About {f.kwh(cl.planned_kwh)} lost with the plan versus {f.kwh(cl.self_use_kwh)} on plain self-use (peak {f.kw(cl.peak_solar_kw)}). The plan keeps battery room before peak sun.
      </AdviceCard>);
  }
  if (!cards.length) return null;
  return (
    <Section title="Advice">
      <Stack spacing={1.25}>{cards}</Stack>
    </Section>
  );
}

function AdviceCard({ icon, tone, title, children }: { icon: ReactNode; tone: { fg: string; bg: string }; title: string; children: ReactNode }) {
  return (
    <Stack direction="row" spacing={1.5} sx={{ p: 1.5, borderRadius: 3, border: 1, borderColor: 'divider' }}>
      <Box aria-hidden sx={{ width: 36, height: 36, borderRadius: 2, flexShrink: 0, display: 'grid', placeItems: 'center', bgcolor: tone.bg, color: tone.fg }}>{icon}</Box>
      <Box>
        <Typography variant="subtitle2" component="h3">{title}</Typography>
        <Typography variant="body2" color="text.secondary">{children}</Typography>
      </Box>
    </Stack>
  );
}

/* ------------------------------------------------------------ today's prices */
const mins = (hhmm: string) => { const [h, m] = hhmm.split(':').map(Number); return h * 60 + m; };

function PriceDay({ periods, now }: { periods: { label: string; start: string; end: string; buy: number; sell: number }[]; now: number }) {
  const { t, dark } = useTokens();
  const p = f.parts(now);
  const nowMin = Number(p.hour) * 60 + Number(p.minute);
  const max = Math.max(...periods.map((x) => x.buy));
  const tone = (buy: number) => buy <= 0.05 ? { bg: t.battery, fg: '#042F2E' } : buy >= max - 0.001 && max > 0.3 ? { bg: t.solar, fg: '#1F1300' } : { bg: dark ? '#334155' : '#CBD5E1', fg: dark ? '#E2E8F0' : '#0F172A' };
  const label = (m: number) => (m === 0 || m === 1440 ? '12 am' : m === 720 ? '12 pm' : `${(m / 60) % 12} ${m < 720 ? 'am' : 'pm'}`);
  return (
    <Box sx={{ mt: 2.5 }}>
      <Typography variant="caption" color="text.secondary" component="h3" sx={{ fontWeight: 600, mb: 0.75 }}>Today’s buy prices</Typography>
      <Box sx={{ position: 'relative' }}>
        <Box sx={{ display: 'flex', height: 28, borderRadius: 1.5, overflow: 'hidden', gap: '2px' }} aria-hidden>
          {periods.map((x) => {
            const w = mins(x.end) - mins(x.start);
            const c = tone(x.buy);
            return (
              <Box key={x.start} title={`${x.label} ${x.start}–${x.end}: ${f.cents(x.buy)}/kWh buy, ${f.cents(x.sell)}/kWh feed-in`}
                sx={{ flexGrow: w, flexBasis: 0, minWidth: 0, bgcolor: c.bg, color: c.fg, display: 'flex', alignItems: 'center', justifyContent: 'center',
                  fontSize: '0.6875rem', fontWeight: 700, whiteSpace: 'nowrap', overflow: 'hidden', opacity: mins(x.end) <= nowMin ? 0.55 : 1 }}>
                {w >= 150 ? `${f.n(x.buy * 100, 0)}c` : ''}
              </Box>
            );
          })}
        </Box>
        <Box aria-hidden sx={{ position: 'absolute', top: -4, bottom: -4, width: 2, borderRadius: 1, bgcolor: 'text.primary', left: `${(nowMin / 1440) * 100}%` }} />
      </Box>
      <Box aria-hidden sx={{ display: 'flex', justifyContent: 'space-between', mt: 0.5 }}>
        {[0, 360, 720, 1080, 1440].map((m) => <Typography key={m} variant="caption" color="text.secondary" sx={{ fontSize: '0.6875rem' }}>{label(m)}</Typography>)}
      </Box>
      <Box component="ul" sx={{ position: 'absolute', width: '1px', height: '1px', overflow: 'hidden', clipPath: 'inset(50%)', whiteSpace: 'nowrap' }}>
        {periods.map((x) => <li key={x.start}>{x.label}, {x.start} to {x.end}: buy {f.cents(x.buy)} per kWh, feed-in {f.cents(x.sell)} per kWh</li>)}
      </Box>
    </Box>
  );
}
