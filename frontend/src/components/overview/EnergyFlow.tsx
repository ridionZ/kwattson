import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import ButtonBase from '@mui/material/ButtonBase';
import Typography from '@mui/material/Typography';
import useMediaQuery from '@mui/material/useMediaQuery';
import { useColorScheme } from '@mui/material/styles';
import { buildEnergyGeometry, buildEnergyModel, flowPath, type EnergyKind, type EnergyStatus } from './energyModel';

export interface EnergyFlowProps {
  st: EnergyStatus | null | undefined;
  now: number;
  onSelect: (kind: EnergyKind, device?: any) => void;
}
// Fixed palettes retain ≥3:1 contrast on the corresponding diagram surface.
const LIGHT = { solar: '#9a6500', grid: '#2864ad', battery: '#087b65', ev: '#7545b4', home: '#34485d' };
const DARK = { solar: '#f4c451', grid: '#77b7ff', battery: '#5fdbb5', ev: '#c69aff', home: '#dce7f3' };
const kw = (n: number | null) => n === null ? '—' : `${n.toLocaleString(undefined, { maximumFractionDigits: 2 })} kW`;
function NodeIcon({ kind }: { kind: EnergyKind }) {
  return <svg aria-hidden="true" viewBox="0 0 64 64" width="100%" height="100%" fill="none" stroke="currentColor" strokeWidth={kind === 'home' ? 1.8 : 2.8} strokeLinecap="round" strokeLinejoin="round">
    {kind === 'home' ? <><path d="M5 30 32 8l27 22M12 25v31h40V25M25 56V37h14v19M43 17V9h7v14" /><path d="M17 30h7v8h-7zM42 30h5v8h-5zM7 57h50" /><path d="M29 16h6v7h-6z" /></>
      : kind === 'solar' ? <><circle cx="32" cy="32" r="12" /><path d="M32 5v7m0 40v7M5 32h7m40 0h7M13 13l5 5m28 28 5 5M13 51l5-5m28-28 5-5" /></>
      : kind === 'battery' ? <><rect x="14" y="14" width="36" height="44" rx="5" /><path d="M25 14V7h14v7M34 23l-9 14h13l-8 13" /></>
      : kind === 'grid' ? <><path d="M24 6h16l8 52M24 6l-8 52M14 23h36M9 39h46M24 6l20 33M40 6 20 39M16 58h32" /><path d="M13 23v6m38-6v6M8 39v6m48-6v6" /></>
      : <><path d="m12 27 7-15h26l7 15M10 45V29h44v16H10ZM16 45v8m32-8v8M17 35h6m18 0h6M25 12V8h14v4" /></>}
  </svg>;
}

export default function EnergyFlow({ st, now, onSelect }: EnergyFlowProps) {
  const { mode, systemMode } = useColorScheme();
  const dark = (mode === 'system' ? systemMode : mode) === 'dark';
  const colors = dark ? DARK : LIGHT;
  const reduced = useMediaQuery('(prefers-reduced-motion: reduce)');
  const [paused, setPaused] = useState(false);
  const [width, setWidth] = useState(320);
  const container = useRef<HTMLDivElement>(null);
  const drawing = useRef<SVGSVGElement>(null);
  const clock = useRef({ elapsed: 0, previous: 0 });
  const titleId = useId();
  const helpId = useId();
  const model = useMemo(() => buildEnergyModel(st, now), [st, now]);
  const geometry = useMemo(() => buildEnergyGeometry(model, width), [model, width]);
  const moving = !paused && !reduced && model.live;
  useLayoutEffect(() => {
    const el = container.current;
    if (!el) return;
    const measure = () => setWidth(el.getBoundingClientRect().width || 320);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  // One persistent clock for every source layer. Refreshing status never resets phase.
  // Updating SVG attributes avoids React rerenders at animation-frame frequency.
  useEffect(() => {
    let frame = 0;
    const tick = (time: number) => {
      const c = clock.current;
      if (c.previous && moving) c.elapsed += Math.min(time - c.previous, 100);
      c.previous = time;
      const phase = (c.elapsed * 108 / 3900) % 108;
      drawing.current?.querySelectorAll<SVGPathElement>('[data-source]').forEach(path => {
        path.setAttribute('stroke-dashoffset', String(-phase - Number(path.dataset.phase ?? 0)));
      });
      if (moving) frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
    return () => { cancelAnimationFrame(frame); clock.current.previous = 0; };
  }, [moving]);
  // Newly mounted layers join the same phase even when motion is paused.
  useLayoutEffect(() => {
    const phase = (clock.current.elapsed * 108 / 3900) % 108;
    drawing.current?.querySelectorAll<SVGPathElement>('[data-source]').forEach(path => {
      path.setAttribute('stroke-dashoffset', String(-phase - Number(path.dataset.phase ?? 0)));
    });
  }, [geometry]);
  const contributors = geometry.segments.find(s => s.id === 'device:home')?.sources ?? [];
  return <Box data-testid="energy-flow" component="section" aria-labelledby={titleId} aria-describedby={helpId}
    sx={{ minWidth: 0, borderRadius: 2, bgcolor: dark ? '#142232' : '#f8fafc', p: { xs: 1.5, sm: 2.5 }, overflow: 'hidden' }}>
    <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1 }}>
      <Box>
        <Typography id={titleId} component="h2" variant="subtitle1" sx={{ fontWeight: 600 }}>Your home’s energy</Typography>
        <Typography variant="caption" color="text.secondary">{st?.demo ? 'Demo · ' : ''}{model.message}</Typography>
      </Box>
      <Button size="small" onClick={() => setPaused(p => !p)} aria-pressed={paused} aria-label={paused ? 'Resume energy flow animation' : 'Pause energy flow animation'}
        sx={{ flexShrink: 0, minHeight: 44 }}>{paused ? 'Resume' : 'Pause'}</Button>
    </Box>
    <Box ref={container} sx={{ position: 'relative', width: '100%', height: geometry.height, mt: 1 }}>
      <svg ref={drawing} aria-hidden="true" width="100%" height={geometry.height} viewBox={`0 0 ${geometry.width} ${geometry.height}`} style={{ position: 'absolute', inset: 0, overflow: 'visible', pointerEvents: 'none' }}>
        {geometry.segments.map(s => {
          const sources = s.kind === 'ev' ? ['ev'] as const : s.sources;
          return <g key={s.id} data-flow-segment={s.id} data-active={s.active}>
            <path d={flowPath(s.points)} fill="none" stroke={dark ? '#3a4d60' : '#c4ced8'} strokeWidth="2" strokeLinejoin="round" />
            {s.active && sources.map((source, i) => <path key={source} data-source={source} data-phase={18 * i}
              d={flowPath(s.points)} fill="none" stroke={colors[source]} strokeWidth="3.5" strokeLinecap="round" strokeLinejoin="round"
              strokeDasharray={`3 ${18 * sources.length - 3}`} />)}
          </g>;
        })}
      </svg>
      {model.nodes.map(n => {
        const b = geometry.boxes[n.id];
        const isHome = n.kind === 'home';
        const summary = `${n.name}, ${kw(n.power)}, ${n.status}${n.soc != null ? `, ${Math.round(n.soc)} percent battery` : ''}`;
        return <ButtonBase key={n.id} data-kind={n.kind} data-node-id={n.id} aria-label={`${summary}, details`} title={n.note}
          onClick={() => onSelect(n.kind, n.device)} sx={{ position: 'absolute', left: b.x - b.w / 2, top: b.y - b.h / 2, width: b.w, height: b.h,
            display: 'flex', flexDirection: 'column', alignItems: isHome ? 'center' : 'flex-start', justifyContent: 'center', textAlign: isHome ? 'center' : 'left',
            gap: .4, p: isHome ? 1 : 1.25, borderRadius: 1.25, bgcolor: isHome ? (dark ? '#142232' : '#f8fafc') : (dark ? '#1c2e40' : '#ffffff'),
            border: isHome ? '1px solid transparent' : '1px solid', borderColor: isHome ? 'transparent' : (dark ? '#3a4d60' : '#d9e1e8'),
            color: 'text.primary', '&:hover': { bgcolor: dark ? '#24394b' : '#edf2f7' },
            '&.Mui-focusVisible': { outline: '3px solid', outlineColor: 'primary.main', outlineOffset: 2 },
          }}>
          {isHome && <Box sx={{ width: 69, height: 65, color: colors.home }}><NodeIcon kind="home" /></Box>}
          <Box component="span" sx={{ display: 'flex', alignItems: 'center', gap: .7, maxWidth: '100%' }}>
            {!isHome && <Box component="span" sx={{ width: 20, height: 20, flexShrink: 0, color: colors[n.kind] }}><NodeIcon kind={n.kind} /></Box>}
            <Typography component="span" sx={{ fontSize: 12, fontWeight: 600, lineHeight: 1.2, overflow: 'hidden', display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflowWrap: 'anywhere' }}>{n.name}</Typography>
          </Box>
          <Typography component="span" sx={{ fontSize: isHome ? 28 : { xs: 20, sm: 24 }, lineHeight: 1.2, letterSpacing: '-.6px', fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap' }}>{kw(n.power)}</Typography>
          <Typography component="span" color="text.secondary" sx={{ fontSize: 10.5, lineHeight: 1.3 }}>{n.status}{n.soc != null ? ` · ${Math.round(n.soc)}%` : ''}</Typography>
        </ButtonBase>;
      })}
    </Box>
    <Box component="ul" aria-label="Energy source legend" sx={{ m: 0, mt: 1, p: 0, display: 'flex', flexWrap: 'wrap', gap: '8px 18px', listStyle: 'none' }}>
      {(['solar', 'grid', 'battery', 'ev'] as const).filter(kind => model.nodes.some(n => n.kind === kind)).map(kind => <Box component="li" key={kind} sx={{ display: 'flex', gap: .75, alignItems: 'center', fontSize: 11, color: 'text.secondary' }}>
        <Box component="span" aria-hidden="true" sx={{ width: 8, height: 8, borderRadius: '50%', bgcolor: colors[kind] }} />{({ solar: 'Solar', grid: 'Grid', battery: 'Battery', ev: 'EV charging' })[kind]}
      </Box>)}
    </Box>
    <Typography id={helpId} component="p" variant="caption" color="text.secondary" sx={{ mt: 1, lineHeight: 1.5 }}>
      {contributors.length ? `Home supplied via ${contributors.join(', ')}. ` : ''}Colours identify upstream sources, not measured shares. Home includes EV charging. Select a node for details.{reduced ? ' Motion reduced to match your preferences.' : ''}
    </Typography>
  </Box>;
}
export { EnergyFlow };
