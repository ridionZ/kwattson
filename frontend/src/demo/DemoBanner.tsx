import { useEffect, useState } from 'react';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Stack from '@mui/material/Stack';
import Typography from '@mui/material/Typography';
import { post, errorText } from '../lib/api';
import { useApp } from '../lib/app';

let requested = false;
export default function DemoBanner() {
  const { status, reloadStatus } = useApp();
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  function locate() {
    if (!navigator.geolocation) {setMessage('Device location is unavailable. You can enter coordinates in Home & tariff.');return;}
    setBusy(true);
    navigator.geolocation.getCurrentPosition(async ({coords}) => {
      try {
        await post('/api/demo/location',{latitude:coords.latitude,longitude:coords.longitude});
        await reloadStatus();
        setMessage('Approximate location saved in this browser. Sample daylight adjusted; weather and power remain simulated.');
      } catch (e) {setMessage(errorText(e));} finally {setBusy(false);}
    }, () => {setMessage('Using your browser time zone. Location was not available; the sample house still works.');setBusy(false);},
    {enableHighAccuracy:false,timeout:10_000,maximumAge:24*3600_000});
  }
  useEffect(() => {
    // StrictMode remounts must not issue duplicate permission prompts.
    if (requested || !status) return;
    requested = true;
    if (!status.site_located) locate();
    // One attempt per page visit. Refreshes do not repeatedly prompt.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [!!status]);
  return <Alert severity="info" icon={false} sx={{ mb:3, '& .MuiAlert-message':{width:'100%'} }}>
    <Stack spacing={.75}>
      <Typography variant="subtitle2">Interactive demo · simulated house</Typography>
      <Typography variant="body2">Explore the controls safely. Readings, weather, costs and projections are sample data. Interactive plans use illustrative rules; install kWattson for its full optimiser. Changes stay in this browser.</Typography>
      <Typography variant="caption">{status?.timezone ?? 'Detecting time zone…'}{status?.site_located ? ' · approximate location set' : ' · browser time zone'}. Location is optional and is never sent to kWattson or a weather service.</Typography>
      <Box sx={{display:'flex',gap:1,flexWrap:'wrap'}}>
        <Button size="small" disabled={busy} onClick={locate}>{busy?'Locating…':'Use my location'}</Button>
        <Button size="small" onClick={async () => {await post('/api/demo/reset');window.location.reload();}}>Reset demo</Button>
        <Button size="small" component="a" href="https://github.com/ridionZ/kwattson#readme" target="_blank" rel="noreferrer">Get kWattson</Button>
      </Box>
      {message && <Typography variant="caption" role="status">{message}</Typography>}
    </Stack>
  </Alert>;
}
