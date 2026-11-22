"""Rolling retention for diagnostic detail. Meter intervals and daily totals are permanent."""
import gzip
import shutil
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import stamp
from .db import decode


def prune(db, settings, now):
    compact = settings.storage_profile == 'compact'
    def cutoff(days):
        return stamp(now - timedelta(days=days))

    # Keep all recent runs, then hourly forecast checkpoints and adopted plans,
    # then summaries only. Preserve legacy decisions whose adoption is unknown.
    full = cutoff(2 if compact else 3)
    checkpoints = cutoff(7 if compact else 14)
    adopted = cutoff(14 if compact else 60)
    counts = {}
    with db.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute("SELECT value FROM meta WHERE key='active_plan'").fetchone()
        active = decode(row[0], {}) if row else {}
        ids = (active.get('decision_id') or -1, active.get('candidate_id') or -1)
        c.execute('CREATE TEMP TABLE protected(id INTEGER PRIMARY KEY)')
        c.execute('INSERT OR IGNORE INTO protected SELECT id FROM decisions WHERE id IN (?,?) '
                  'OR id=(SELECT MAX(id) FROM decisions)', ids)
        counts['decision_intervals'] = c.execute(
            "DELETE FROM decision_intervals WHERE decision_id IN (SELECT id FROM decisions WHERE created_at<? "
            "AND (created_at<? OR json_extract(summary,'$.adopted')=0) AND id NOT IN (SELECT id FROM protected))",
            (full, adopted)).rowcount
        c.execute('CREATE TEMP TABLE kept_forecasts(id INTEGER PRIMARY KEY)')
        c.execute("INSERT INTO kept_forecasts SELECT DISTINCT forecast_id FROM decisions WHERE id IN (SELECT id FROM protected) "
                  "OR (created_at>=? AND json_extract(summary,'$.adopted') IS NOT 0)", (adopted,))
        counts['forecast_points'] = c.execute(
            "DELETE FROM forecast_points WHERE forecast_id IN (SELECT id FROM forecasts WHERE created_at<? "
            "AND (created_at<? OR json_extract(model,'$.checkpoint') IS NULL) AND id NOT IN (SELECT id FROM kept_forecasts))",
            (full, checkpoints)).rowcount
        # The solar fit uses 45 days of per-system PV and clipping measurements.
        for table in ('site_readings', 'system_readings', 'vehicle_readings'):
            counts[table] = c.execute(f'DELETE FROM {table} WHERE ts<?', (cutoff(46 if compact else 90),)).rowcount
        if compact:
            counts['raw_readings'] = c.execute('DELETE FROM raw_readings WHERE at<?',
                                               (cutoff(min(settings.raw_retention_days, 7)),)).rowcount
            # Keep command provenance, adoption summaries and scores for recent investigations.
            # For older unreferenced runs the half-hour history supports long-term backtests.
            archive = cutoff(180)
            c.execute("UPDATE commands SET payload=json_object('system',json_extract(payload,'$.system')), "
                      "result=json_object('archived',1) WHERE created_at<? AND status NOT IN ('sending','pending') "
                      "AND json_extract(result,'$.archived') IS NULL", (archive,))
            c.execute('DELETE FROM decisions WHERE created_at<? AND id NOT IN (SELECT id FROM protected) '
                      'AND id NOT IN (SELECT decision_id FROM commands WHERE decision_id IS NOT NULL)', (archive,))
            c.execute('CREATE TEMP TABLE obsolete(id INTEGER PRIMARY KEY)')
            c.execute('INSERT INTO obsolete SELECT id FROM forecasts WHERE created_at<? '
                      'AND id NOT IN (SELECT forecast_id FROM decisions)', (archive,))
            c.execute('DELETE FROM evaluations WHERE forecast_id IN (SELECT id FROM obsolete)')
            c.execute('DELETE FROM forecasts WHERE id IN (SELECT id FROM obsolete)')
            c.execute("UPDATE decisions SET inputs='{}' WHERE created_at<? AND inputs!='{}' AND id NOT IN (SELECT id FROM protected)", (archive,))
    return counts


def daily_backup(db, directory, day, keep):
    """Publish a compressed, consistent SQLite snapshot before rotating older backups."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f'kwattson-{day}.sqlite3.gz'
    if target.is_file():
        return target
    with TemporaryDirectory(dir=directory) as tmp:
        snapshot = db.backup(Path(tmp) / 'snapshot')
        compressed = Path(tmp) / 'snapshot.gz'
        with snapshot.open('rb') as src, gzip.open(compressed, 'wb', compresslevel=3) as dst:
            shutil.copyfileobj(src, dst)
        compressed.chmod(0o600)
        compressed.replace(target)
    files = sorted([*directory.glob('kwattson-????-??-??.sqlite3'), *directory.glob('kwattson-????-??-??.sqlite3.gz')])
    for old_file in files[:-keep]:
        old_file.unlink()
    return target
