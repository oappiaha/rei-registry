#!/usr/bin/env python3
"""Private PostgreSQL17 backup / isolated restore. Never emits exception text."""
import argparse
import base64
import resource
import datetime as dt
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import zipfile

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.fernet import Fernet

MAGIC = b'REIBACKUP1\n'
LIMIT = 256 * 1024 * 1024
RESTORE_STAGE = 'not_started'

def private_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as f:
        s = os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o600 or s.st_uid != os.geteuid():
            raise ValueError('private_file_required')
        if s.st_size > LIMIT:
            raise ValueError('size_limit')
        return f.read()

def private_dir(path):
    p = Path(path)
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    s = p.lstat()
    if not stat.S_ISDIR(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o700 or s.st_uid != os.geteuid():
        raise ValueError('private_directory_required')
    return p

def write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())

def digest(data):
    return hashlib.sha256(data).hexdigest()

def pg_env(conninfo):
    opts = conninfo_to_dict(conninfo)
    mapping = {'host':'PGHOST','port':'PGPORT','user':'PGUSER','password':'PGPASSWORD',
               'dbname':'PGDATABASE','sslmode':'PGSSLMODE','sslrootcert':'PGSSLROOTCERT',
               'channel_binding':'PGCHANNELBINDING','connect_timeout':'PGCONNECT_TIMEOUT'}
    if set(opts) - set(mapping):
        raise ValueError('unsupported_connection_option')
    env = {'PATH':'/usr/bin:/bin','LC_ALL':'C','PGCONNECT_TIMEOUT':'10',
           'PGAPPNAME':'rei-backup','PGPASSFILE':'/nonexistent/rei-pgpass','PGSERVICEFILE':'/nonexistent/rei-service'}
    env.update({mapping[k]:v for k,v in opts.items()})
    return env

def run(args, env=None, timeout=600):
    r = subprocess.run(args, env=env or {'PATH':'/usr/bin:/bin','LC_ALL':'C'},
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if r.returncode or r.stderr:
        raise RuntimeError('subprocess_failed_or_warning')
    return r.stdout

def client_command(cfg, tool, args, env):
    if cfg.get('docker_image'):
        image = cfg['docker_image']
        if not re.fullmatch(r'postgres@sha256:[a-f0-9]{64}', image):
            raise ValueError('pinned_official_image_required')
        command = ['/usr/bin/docker','run','--rm','--pull=never','--read-only',
                   '--cap-drop=ALL','--security-opt=no-new-privileges',
                   '--log-driver=none','--network=bridge']
        for name in sorted(env):
            if name.startswith('PG'):
                command.extend(['--env', name])
        return command + [image, tool] + args
    return [str(Path(cfg['pg_bin'])/tool)] + args

def check_backup_client(cfg, env):
    version = run(client_command(cfg,'pg_dump',['--version'],env),env)
    if not re.search(rb'\b17\.',version):
        raise ValueError('client_17_required')

def check_client(pg_bin):
    for tool in ['pg_dump','pg_restore']:
        if not re.search(rb'\b17\.', run([str(Path(pg_bin)/tool),'--version'])):
            raise ValueError('client_17_required')

def fingerprints(c):
    # PostgreSQL row_to_json renders timestamptz in the session timezone.
    # Pin serialization so production UTC and local rehearsal zones agree.
    c.execute("SET LOCAL TIME ZONE 'UTC'")
    c.execute("SET LOCAL DateStyle = 'ISO, YMD'")
    c.execute("SET LOCAL IntervalStyle = 'postgres'")
    c.execute("SET LOCAL extra_float_digits = 3")
    result = {}
    tables = c.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename").fetchall()
    for (name,) in tables:
        h = hashlib.sha256()
        count = 0
        # Only hashes/counts retained; no row data or identifiers in logs.
        for (row,) in c.execute(sql.SQL('SELECT row_to_json(t)::text FROM public.{} t ORDER BY row_to_json(t)::text COLLATE "C"').format(sql.Identifier(name))):
            h.update(row.encode()+b'\n')
            count += 1
        result[name] = {'rows':count,'sha256':h.hexdigest()}
    return result

def backup(config, keypath, out):
    cfg = json.loads(private_read(config))
    if cfg.get('source_from_environment') is True:
        cfg['conninfo'] = os.environ['DATABASE_URL'].replace('postgresql+psycopg://','postgresql://',1)
        cfg['app_secret'] = os.environ['APP_SECRET']
    key = private_read(keypath)
    if len(key) != 32 or len(cfg['app_secret']) < 32:
        raise ValueError('invalid_key')
    env = pg_env(cfg['conninfo'])
    check_backup_client(cfg, env)
    dest = private_dir(out)
    lockfd = os.open(dest/'.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lockfd,'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix='.work-', dir=dest) as temp:
            dump = Path(temp)/'database.dump'
            with psycopg.connect(cfg['conninfo']) as c:
                c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                c.execute("SET LOCAL statement_timeout='60s'")
                version = c.info.server_version
                if version // 10000 != 17:
                    raise ValueError('server_17_required')
                snapshot = c.execute('SELECT pg_export_snapshot()').fetchone()[0]
                schema = c.execute('SELECT version_num FROM alembic_version').fetchone()[0]
                if schema != cfg['expected_schema']:
                    raise ValueError('schema_mismatch')
                started = dt.datetime.now(dt.timezone.utc).isoformat()
                dump_bytes = run(client_command(cfg,'pg_dump',['--format=custom','--no-owner','--no-acl',
                     '--lock-wait-timeout=5s','--snapshot='+snapshot],env),env)
                write_new(dump,dump_bytes)
                del dump_bytes
                if dump.stat().st_size > LIMIT//2:
                    raise ValueError('dump_size_limit')
                table_hashes = fingerprints(c)
            data = dump.read_bytes()
            manifest = {'format':1,'snapshot_started_at':started,'server_version':version,
                        'schema':schema,'dump_sha256':digest(data),'dump_bytes':len(data),
                        'tables':table_hashes}
            buf = io.BytesIO()
            with zipfile.ZipFile(buf,'w',compression=zipfile.ZIP_STORED) as z:
                z.writestr('database.dump',data)
                z.writestr('app_secret',cfg['app_secret'])
                z.writestr('manifest.json',json.dumps(manifest,sort_keys=True))
            nonce = os.urandom(12)
            encrypted = MAGIC + nonce + AESGCM(key).encrypt(nonce,buf.getvalue(),MAGIC)
            name = 'rei-'+dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+os.urandom(4).hex()
            partial = dest/(name+'.partial')
            write_new(partial,encrypted)
            final = dest/(name+'.enc')
            partial.rename(final)
            metadata = {'format':1,'file':final.name,'completed_at':dt.datetime.now(dt.timezone.utc).isoformat(),
                        'snapshot_started_at':started,'schema':schema,'bytes':len(encrypted),'sha256':digest(encrypted)}
            write_new(dest/(name+'.json'),json.dumps(metadata,sort_keys=True).encode())
            dfd = os.open(dest,os.O_RDONLY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
            # Prune only owned regular completed backups after successful durable publication.
            for old in dest.glob('rei-*.enc'):
                if re.fullmatch(r'rei-\d{8}T\d{6}Z-[a-f0-9]{8}\.enc',old.name) and not old.is_symlink() and old.stat().st_mtime < time.time()-7*86400:
                    old.unlink()
                    side = old.with_suffix('.json')
                    if side.is_file() and not side.is_symlink(): side.unlink()
            return metadata

def restore(artifact,keypath,pg,socket,port,name):
    global RESTORE_STAGE
    RESTORE_STAGE = 'client_version'
    check_client(pg)
    private_dir(socket)
    if not re.fullmatch(r'rei_event_backup_20261101_[a-z0-9_]+',name):
        raise ValueError('target_name_refused')
    RESTORE_STAGE = 'artifact_read'
    blob = private_read(artifact)
    if not blob.startswith(MAGIC): raise ValueError('format')
    n = len(MAGIC)
    RESTORE_STAGE = 'decrypt_archive'
    clear = AESGCM(private_read(keypath)).decrypt(blob[n:n+12],blob[n+12:],MAGIC)
    RESTORE_STAGE = 'archive_manifest'
    with zipfile.ZipFile(io.BytesIO(clear)) as z:
        if set(z.namelist()) != {'database.dump','app_secret','manifest.json'} or sum(i.file_size for i in z.infolist()) > LIMIT:
            raise ValueError('archive_shape')
        data = z.read('database.dump'); secret = z.read('app_secret')
        manifest = json.loads(z.read('manifest.json'))
    if digest(data) != manifest['dump_sha256'] or len(secret) < 32: raise ValueError('integrity')
    opts = dict(host=str(Path(socket).resolve()),port=port,dbname='postgres',connect_timeout=5)
    RESTORE_STAGE = 'create_isolated_database'
    with psycopg.connect(**opts,autocommit=True) as admin:
        if admin.info.server_version // 10000 != 17 or admin.execute('SHOW listen_addresses').fetchone()[0] != '':
            raise ValueError('isolated_17_cluster_required')
        # No drop, clean, replace or existing-database path.
        admin.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(name)))
    opts['dbname'] = name
    with tempfile.TemporaryDirectory(prefix='.restore-',dir=socket) as temp:
        dump = Path(temp)/'database.dump'; write_new(dump,data)
        env = pg_env(psycopg.conninfo.make_conninfo(**opts))
        RESTORE_STAGE = 'pg_restore'
        run([str(Path(pg)/'pg_restore'),'--exit-on-error','--single-transaction','--no-owner','--no-acl',
             '--dbname='+name,str(dump)],env)
    RESTORE_STAGE = 'verify_table_hashes'
    with psycopg.connect(**opts) as c:
        c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        if c.execute('SELECT version_num FROM alembic_version').fetchone()[0] != manifest['schema'] or fingerprints(c) != manifest['tables']:
            raise ValueError('restore_mismatch')
        RESTORE_STAGE = 'verify_ciphertexts'
        decrypt_counts = {}
        for table, purpose in [('mail_jobs',b'mail-v1:'),('shopify_receipts',b'commerce-inbox-v1:'),('marketing_jobs',b'marketing-outbox-v1:')]:
            cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(purpose+secret).digest()))
            count = 0
            for (payload,) in c.execute(sql.SQL('SELECT payload FROM {} WHERE payload IS NOT NULL').format(sql.Identifier(table))):
                cipher.decrypt(payload.encode())
                count += 1
            decrypt_counts[table] = count
    # Secret stays in memory; callers must never print it. No app/worker is started.
    return {'status':'restored','schema':manifest['schema'],'tables_verified':len(manifest['tables']),
            'app_secret_recovered':True,'ciphertexts_verified':decrypt_counts}, secret

def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='action',required=True)
    b=sub.add_parser('backup')
    for flag in ['config','key','out']: b.add_argument('--'+flag,required=True)
    r=sub.add_parser('restore')
    for flag in ['artifact','key','pg-bin','socket','name']: r.add_argument('--'+flag,required=True)
    r.add_argument('--port',type=int,default=8874)
    a=p.parse_args()
    try:
        if a.action=='backup': result=backup(a.config,a.key,a.out)
        else: result,_=restore(a.artifact,a.key,a.pg_bin,a.socket,a.port,a.name)
        print(json.dumps({'status':'ok','result':result},sort_keys=True))
    except Exception:
        print(json.dumps({'status':'failed','reason':'backup_or_restore_failed'}))
        raise SystemExit(1)

if __name__=='__main__': main()
