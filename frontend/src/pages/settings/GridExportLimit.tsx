import { useState, type FormEvent } from 'react';
import { Alert, Box, Button, FormControlLabel, InputAdornment, Stack, Switch, TextField } from '@mui/material';
import { Section, useToast } from '../../components/common';
import { errorText } from '../../lib/api';
import { clone, useSettings } from './ctx';

export default function GridExportLimit() {
  const { doc, save } = useSettings();
  const site = doc.settings.site;
  const [value, setValue] = useState(String(site.export_kw));
  const [confirmed, setConfirmed] = useState<boolean>(site.export_limit_confirmed);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const toast = useToast();
  const dirty = Number(value) !== site.export_kw || confirmed !== site.export_limit_confirmed;

  async function submit(e: FormEvent) {
    e.preventDefault();
    const settings = clone(doc.settings);
    settings.site.export_kw = Number(value);
    settings.site.export_limit_confirmed = confirmed;
    setBusy(true);
    setError('');
    try {
      await save(settings);
      toast('Grid export limit saved. The plan is updating.');
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return <Section title="Grid connection">
    <Box component="form" onSubmit={submit}>
      <Stack spacing={1.5} sx={{ alignItems: 'flex-start' }}>
        <TextField label="Grid export limit" type="number" required value={value} onChange={e => {
          setValue(e.target.value);
          if (Number(e.target.value) !== Number(value)) setConfirmed(false);
        }} slotProps={{ htmlInput: { min: 0, max: 100, step: 'any' }, input: { endAdornment: <InputAdornment position="end">kW</InputAdornment> } }}
          helperText="Maximum combined solar and battery power sent through the site meter after household use. The planner uses this limit when estimating export income." />
        <FormControlLabel control={<Switch checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />} label="Limit confirmed with network or installer" />
        {error && <Alert severity="error">{error}</Alert>}
        <Button type="submit" variant="contained" disabled={!dirty || busy || value === ''}>{busy ? 'Saving…' : 'Save grid export limit'}</Button>
      </Stack>
    </Box>
  </Section>;
}
