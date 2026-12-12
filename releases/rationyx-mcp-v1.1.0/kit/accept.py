"""Runs inside the installed venv, outside any checkout. Invoked by pilot.py."""
from __future__ import annotations

from contextlib import closing
import gzip
import hashlib
import importlib.metadata as md
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import zipfile

KIT = Path(__file__).resolve().parent
BIN = Path(sys.prefix)/'bin'
TOOL = 'explain_approval_impact'


def need(condition, why):
    if not condition:
        raise RuntimeError(why)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def provenance(wheel):
    need(sys.prefix != sys.base_prefix and sys.flags.isolated, 'Not an isolated venv')
    site = Path(sysconfig.get_path('purelib')).resolve()
    need(site.is_relative_to(Path(sys.prefix).resolve()),'Unexpected site-packages')
    manifest = {}
    for group in ('bootstrap','runtime','application'):
        for ln in (KIT/'locks'/(group+'.lock')).read_text().splitlines():
            n,v = ln.split()[0].split('==')
            manifest[n] = v
    installed = {}
    for d in md.distributions():
        name = re.sub(r'[-_.]+','-',d.metadata['Name'].lower())
        need(name not in installed, 'Duplicate package '+name)
        installed[name] = d.version
    need(installed==manifest, 'Installed versions differ from lock')
    need(digest(wheel.read_bytes())==(KIT/'locks/application.lock').read_text().strip().split('sha256:')[1],
         'Application wheel digest mismatch')
    with zipfile.ZipFile(wheel) as wh:
        checked=0
        for name in wh.namelist():
            if name.endswith('/') or name.endswith('.dist-info/RECORD'):
                continue
            disk=(site/name).resolve()
            need(disk.is_relative_to(site) and disk.read_bytes()==wh.read(name),'Payload mismatch '+name)
            checked+=1
    for name in ('approval_impact','intel_server','unified_server','demo_flow','install_doctor','server'):
        spec = importlib.util.find_spec(name)
        need(spec is not None and Path(spec.origin).resolve()==site/(name+'.py'), 'Module shadowing: '+name)
    need(installed['sqlite-memory-mcp'] == '3.14.0', 'Unexpected application version')
    backup = importlib.util.find_spec('tools.memory_backup')
    need(backup is not None and Path(backup.origin).resolve() == site/'tools/memory_backup.py',
         'Missing or shadowed memory_backup')
    return dict(app=installed['sqlite-memory-mcp'],fastmcp=installed['fastmcp'],
                pydantic=installed['pydantic'],packages=len(installed),matched_app_files=checked)


def cli(name, db):
    p=subprocess.run([str(BIN/('sqlite-memory-'+name)),'--db',str(db),'--json'],
                     capture_output=True,text=True,timeout=60,check=True,stdin=subprocess.DEVNULL,
                     env={**os.environ, 'SQLITE_MEMORY_DB': str(db)})
    data=json.loads(p.stdout)
    need(data['db_path']==str(db),'Wrong database')
    if name=='doctor':
        required={c['name'] for c in data['checks'] if c['required'] and c['ok'] is True}
        need(data['ok'] is True and {'python','sqlite3','fastmcp','schema','db_write_lock'} <= required,
             'Doctor failed')
        return sorted(required)
    return data


def db_snapshot(demo, db, journal='wal'):
    conn=sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)
    try:
        need(conn.execute('PRAGMA integrity_check').fetchall()==[('ok',)],'SQLite integrity check failed')
        need(conn.execute('PRAGMA foreign_key_check').fetchall()==[],'Foreign key failure')
        need(conn.execute('PRAGMA journal_mode').fetchone()[0]==journal, 'Expected journal mode '+journal)
        project='sqlite-memory-demo'
        need(demo['project']==project and demo['entity']=='SQLite Memory MCP Demo','Demo output mismatch')
        rows=conn.execute('SELECT id,type,reminder_at,recurring FROM tasks WHERE project=? ORDER BY type',(project,)).fetchall()
        need(len(rows)==2 and rows[0][:2]==(demo['note_id'],'note') and
             rows[1][:2]==(demo['task_id'],'task') and rows[1][2] and
             json.loads(rows[1][3])=={'every':'week','day':'monday'},'Missing note, task, reminder or recurrence')
        obs=conn.execute('SELECT e.name,o.content FROM entities e JOIN observations o ON e.id=o.entity_id '
                         'WHERE e.project=? AND e.name=? ORDER BY o.content',(project,demo['entity'])).fetchall()
        need(len(obs)==2 and conn.execute('SELECT count(*) FROM entities').fetchone()[0]==1,
             'Expected one demo entity with two observations')
        return [conn.execute('SELECT * FROM '+t+' ORDER BY id').fetchall() for t in ('tasks','entities','observations')]
    finally:
        conn.close()


def backup_command(*args, expected_error=None):
    """Call the installed module, with a specific failure contract for negative cases."""
    result = subprocess.run(
        [sys.executable, '-I', '-m', 'tools.memory_backup', *args],
        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
    )
    if expected_error is not None:
        need(result.returncode == 1 and expected_error in (result.stdout + result.stderr),
             f'Unexpected failure mode for backup {args[0]}')
        return
    result.check_returncode()
    return json.loads(result.stdout)


def check_generation(generation, version, demo, rows, checks):
    name = 'memory.db.gz' if version == 2 else 'memory.db'
    manifest = json.loads((generation/'manifest.json').read_text())
    need(manifest['manifest_version'] == version and manifest['backup_file'] == name,
         'Incorrect generation format')
    stored = (generation/name).read_bytes()
    need(manifest['sha256'] == digest(stored) and manifest['backup_bytes'] == len(stored),
         'Incorrect stored payload hash or length')
    snapshot = gzip.decompress(stored) if version == 2 else stored
    if version == 2:
        need(manifest['snapshot_bytes'] == len(snapshot) and
             manifest['snapshot_sha256'] == digest(snapshot), 'Incorrect snapshot hash or length')
    need(backup_command('verify', generation)['ok'] is True, 'Backup verification failed')
    dest = generation.parent.parent / f'restored-v{version}.db'
    report = backup_command('restore', generation, dest)
    need(report['ok'] is True and report['manifest_checksum_verified'] is True and
         report['sha256'] == digest(snapshot) and dest.read_bytes() == snapshot,
         'Restored bytes differ from snapshot')
    # Backup collapses WAL into a standalone file. Doctor initializes WAL again.
    need(db_snapshot(demo, dest, 'delete') == rows and cli('doctor', dest) == checks and
         db_snapshot(demo, dest) == rows, 'Restored database failed data or doctor checks')
    with closing(sqlite3.connect(dest.as_uri() + '?mode=ro', uri=True)) as target:
        need(target.execute('SELECT * FROM restore_probe').fetchall() == [('before-backup',)],
             'CLI restore missed the committed WAL write or included a later write')
    return dict(manifest_version=version, backup_file=name, verified=True,
                identical_bytes=True, matched_rows=True, doctor='PASS')


def check_backups(gzip_gen, plain_gen, demo, rows, checks):
    root = gzip_gen.parent
    need(sorted(backup_command('list', root)) == sorted([str(gzip_gen), str(plain_gen)]),
         'Incorrect mixed generation inventory')
    compressed = check_generation(gzip_gen, 2, demo, rows, checks)
    plain = check_generation(plain_gen, 1, demo, rows, checks)

    occupied = root.parent/'occupied.db'
    occupied.write_bytes(b'leave intact')
    backup_command('restore', gzip_gen, occupied, expected_error='already exists')
    need(occupied.read_bytes() == b'leave intact', 'Restore overwrote an existing destination')
    damaged = root.parent/'damaged'/gzip_gen.name
    shutil.copytree(gzip_gen, damaged)
    payload = damaged/'memory.db.gz'
    data = bytearray(payload.read_bytes())
    data[len(data)//2] ^= 1
    payload.write_bytes(data)
    failed = root.parent/'must-not-exist.db'
    backup_command('verify', damaged, expected_error='Archive sha256 mismatch')
    backup_command('restore', damaged, failed, expected_error='Archive sha256 mismatch')
    need(not os.path.lexists(failed), 'Corrupt backup published an output')
    return dict(status='PASS', v2_default=compressed, v1_plain=plain, mixed_list=2,
                wal_write_recovered=True, post_backup_write_excluded=True,
                corrupt_gzip_rejected=True, existing_destination_preserved=True)


def restore_check(demo, rows, checks, db):
    """Exercise SQLite's online backup API using only the private demo directory."""
    backup = db.with_name('snapshot.db')
    restored = db.with_name('restored.db')
    need(not backup.exists() and not restored.exists(), 'Restore destinations must be new')
    with closing(sqlite3.connect(db)) as source:
        # Force a committed write into the WAL and keep the connection open.
        source.execute('PRAGMA wal_autocheckpoint=0')
        need(source.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0,
             'Unable to set a WAL checkpoint before the probe')
        source.execute('CREATE TABLE restore_probe (value TEXT NOT NULL)')
        source.execute("INSERT INTO restore_probe VALUES ('before-backup')")
        source.commit()
        need(Path(str(db) + '-wal').stat().st_size > 32, 'Expected WAL frames')
        with closing(sqlite3.connect(db.as_uri() + '?immutable=1', uri=True)) as main_only:
            need(main_only.execute("SELECT 1 FROM sqlite_master WHERE name='restore_probe'").fetchone() is None,
                 'Probe must exist in the WAL only')
        directory = db.with_name('generations')
        gzip_gen = Path(backup_command('create', db, directory)['path'])
        plain_gen = Path(backup_command('create', db, directory, '--no-gzip')['path'])
        need(gzip_gen.parent == plain_gen.parent == directory and gzip_gen != plain_gen,
             'Unexpected generation directories')
        with closing(sqlite3.connect(backup)) as snapshot:
            source.backup(snapshot)
        source.execute("UPDATE restore_probe SET value='after-backup'")
        source.commit()
        need(source.execute('SELECT * FROM restore_probe').fetchall() == [('after-backup',)],
             'Missing post-backup write')
    with closing(sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True)) as snapshot:
        with closing(sqlite3.connect(restored)) as target:
            snapshot.backup(target)
    need(db_snapshot(demo, restored) == rows, 'Restored data differs from source')
    need(cli('doctor', restored) == checks, 'Restored database failed doctor')
    need(db_snapshot(demo, restored) == rows, 'Restored data changed after doctor')
    with closing(sqlite3.connect(restored.as_uri() + '?mode=ro', uri=True)) as target:
        need(target.execute('SELECT * FROM restore_probe').fetchall() == [('before-backup',)],
             'Wrong point in time after restore')
    api = dict(status='PASS', method='sqlite3.Connection.backup', source='synthetic',
                wal_write_recovered=True, post_backup_write_excluded=True,
                matched_tables=['tasks', 'entities', 'observations'],
                doctor='PASS', integrity='ok', foreign_key_violations=0)
    return api, check_backups(gzip_gen, plain_gen, demo, rows, checks)


def impact(result):
    need(result.get('isError',False) is False,'MCP returned an error')
    data=result.get('structuredContent')
    if data is None:
        data=json.loads(result['content'][0]['text'])
    need(data['scope']=='org-fixture' and data['authorizes_action'] is False and
         data['provenance']=='caller_supplied_not_verified','Approval semantics mismatch')
    expected={'affected':'reminder-A','no_observed_change':'reminder-B','unresolved':'reminder-C'}
    for key,aid in expected.items():
        need([x['action_id'] for x in data[key]]==[aid], 'Incorrect classification '+key)
    change=data['affected'][0]['changes']
    need(change==[dict(source='invoice-A/due',reason='revision_changed',
                       approved_revision='due-1',observed_revision='due-2')], 'Wrong revision diff')
    need(data['unresolved'][0]['unresolved_dependencies']==[
        dict(source='invoice-C/due',reason='missing_observation')], 'Missing observation mishandled')
    return data


def stdio(suffix, module):
    exe=BIN/('sqlite-memory-'+suffix)
    contract=json.loads((KIT/'locks/surfaces.json').read_text())[module]
    with tempfile.TemporaryFile() as err:
        p=subprocess.Popen([str(exe)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=err,text=True,bufsize=1)
        serial=0
        def request(method, params, notify=False):
            nonlocal serial
            serial+=1
            msg={'jsonrpc':'2.0','method':method,'params':params}
            if not notify:
                msg['id']=serial
            p.stdin.write(json.dumps(msg)+'\n')
            p.stdin.flush()
            if notify:
                return
            while True:
                line=p.stdout.readline()
                if not line:
                    err.seek(0)
                    raise RuntimeError('Server closed: '+err.read().decode(errors='replace')[-1200:])
                reply=json.loads(line)
                if reply.get('id')==serial:
                    need('result' in reply, 'MCP request failed: '+str(reply)[:500])
                    return reply['result']
        signal.alarm(60)
        try:
            hello=request('initialize',{'protocolVersion':'2025-06-18','capabilities':{},
                                       'clientInfo':{'name':'rationyx-pilot','version':'1.1.0'}})
            request('notifications/initialized',{},True)
            names=[]
            params={}
            for _ in range(20):
                page=request('tools/list',params)
                names.extend(i['name'] for i in page['tools'])
                if not page.get('nextCursor'):
                    break
                params={'cursor':page['nextCursor']}
            checksum=digest(('\n'.join(sorted(names))+'\n').encode())
            need(len(names)==contract['count'] and checksum==contract['names_sha256'],
                 f'{suffix} tools/list drift ({len(names)} tools)')
            out={'name':hello['serverInfo']['name'],'tool_count':len(names),
                 'names_sha256':checksum,'protocol':hello['protocolVersion']}
            if module!='server':
                need(TOOL in names,'Missing approval-impact capability')
                args=json.loads((KIT/'synthetic.json').read_text())
                out['result']=impact(request('tools/call',{'name':TOOL,'arguments':args}))
            else:
                need(TOOL not in names,'Unexpected approval tool on Core')
            return out
        finally:
            signal.alarm(0)
            p.stdin.close()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


def timeout(*_):
    raise TimeoutError('MCP stdio timeout')


def main():
    signal.signal(signal.SIGALRM,timeout)
    reserved = Path.cwd()/'synthetic.db'
    need(os.environ['SQLITE_MEMORY_DB'] == str(reserved) and not os.path.lexists(reserved) and
         Path(os.environ['HOME']).parent == Path.cwd(), 'Refusing a non-disposable database')
    with tempfile.TemporaryDirectory(prefix='accept-', dir=Path.cwd()) as disposable:
        db = Path(disposable)/'synthetic.db'
        os.environ['SQLITE_MEMORY_DB'] = str(db)
        exercise(db)


def exercise(db):
    info=provenance(Path(sys.argv[1]))
    checks=cli('doctor', db)
    sample=cli('demo', db)
    need(cli('doctor', db)==checks,'Post-demo doctor failure')
    before=db_snapshot(sample, db)
    probes={s:stdio(s,m) for s,m in [('mcp','server'),('intel','intel_server'),('unified','unified_server')]}
    need(probes['intel']['result']==probes['unified']['result'],'Intel and Unified disagree')
    need(before==db_snapshot(sample, db),'Demo rows changed during protocol probes')
    restore, backup_cli = restore_check(sample, before, checks, db)
    print(json.dumps(dict(python=sys.version.split()[0],sqlite=sqlite3.sqlite_version,
                          provenance=info,doctor_before_and_after=checks,
                          restore=restore,backup_cli=backup_cli,
                          demo=dict(entities=1,observations=2,tasks=1,notes=1,reminder=True,
                                    weekly_recurrence=True,integrity='ok',foreign_key_violations=0,
                                    journal='wal',sample_rows_unchanged=True),stdio=probes)))


if __name__=='__main__':
    main()
