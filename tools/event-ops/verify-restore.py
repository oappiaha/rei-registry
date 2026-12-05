#!/usr/bin/env python3
"""Restore encrypted artifact only inside a network-denied disposable PG17 cluster."""
import argparse
import json
import os
from pathlib import Path
import resource
import socket
import subprocess
import sys
import tempfile
import time
import backup as b

PROFILE='(version 1) (allow default) (deny network*) (allow network* (local unix-socket))'

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--artifact',required=True)
    p.add_argument('--key',required=True)
    p.add_argument('--pg-bin',default='/opt/homebrew/opt/postgresql@17/bin')
    p.add_argument('--isolated',action='store_true',help=argparse.SUPPRESS)
    a=p.parse_args()
    if not a.isolated:
        # No production or provider environment reaches the child or PostgreSQL.
        cmd=['/usr/bin/sandbox-exec','-p',PROFILE,sys.executable,str(Path(__file__).resolve()),
             '--isolated','--artifact',str(Path(a.artifact).resolve()),'--key',str(Path(a.key).resolve()),'--pg-bin',a.pg_bin]
        return subprocess.run(cmd,env={'PATH':'/usr/bin:/bin','PYTHONDONTWRITEBYTECODE':'1'}).returncode
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    start=time.monotonic()
    stage='network_guard'
    try:
        # Verify actual sandbox denial, not an environment marker or a CLI assertion.
        for family, address in [(socket.AF_INET,('127.0.0.1',0)),(socket.AF_INET6,('::1',0))]:
            try:
                with socket.socket(family,socket.SOCK_STREAM) as s: s.bind(address)
            except PermissionError: pass
            else: raise ValueError('network_not_denied')
        pg=Path(a.pg_bin)
        with tempfile.TemporaryDirectory(prefix='rei-restore-') as temp:
            work=Path(temp); work.chmod(0o700)
            data=work/'data'; sock=work/'s'; sock.mkdir(mode=0o700)
            stage='initdb'
            b.run([str(pg/'initdb'),'-D',str(data),'-A','trust','--no-locale','--encoding=UTF8'])
            started=False
            try:
                stage='start_cluster'
                b.run([str(pg/'pg_ctl'),'-D',str(data),'-l',str(work/'private.log'),'-o',f"-k {sock} -p 8874 -h ''",'-w','start'])
                started=True
                stage='restore'
                result,_=b.restore(a.artifact,a.key,a.pg_bin,str(sock),8874,'rei_event_backup_20261101_rehearsal')
            finally:
                if started: b.run([str(pg/'pg_ctl'),'-D',str(data),'-m','fast','-w','stop'])
        result.update(network_denied=True,cluster_removed=True,elapsed_seconds=round(time.monotonic()-start,3))
        print(json.dumps(result,sort_keys=True))
        return 0
    except Exception as exc:
        print(json.dumps({'status':'failed','reason':'isolated_restore_failed','stage':b.RESTORE_STAGE if stage=='restore' else stage,'error_class':type(exc).__name__}))
        return 1

if __name__=='__main__': raise SystemExit(main())
