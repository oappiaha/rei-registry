#!/usr/bin/env python3
"""Fetch encrypted registry backups to the operator Mac; never print private contents."""
import datetime,hashlib,json,os,re,subprocess,time
from pathlib import Path
os.umask(0o077)
root=Path.home()/'Library/Application Support/rei-registry-backups';dest=root/'archives';dest.mkdir(parents=True,exist_ok=True,mode=0o700)
SSH=['/usr/bin/ssh','-o','BatchMode=yes','-o','ConnectTimeout=10','root@137.184.211.55']
def run(args):return subprocess.run(args,check=True,capture_output=True,timeout=90).stdout
try:
 names=run(SSH+['find /var/lib/rei-backup/archives -maxdepth 1 -type f -name "rei-*.json" -printf "%f\\n"']).decode().splitlines()
 names=sorted(n for n in names if re.fullmatch(r'rei-\d{8}T\d{6}Z-[a-f0-9]{8}\.json',n))
 if not names:raise ValueError('no_backups')
 fetched=0
 for name in names:
  meta=json.loads(run(SSH+['cat /var/lib/rei-backup/archives/'+name]));enc=name[:-5]+'.enc'
  if meta.get('file')!=enc:raise ValueError('file_mismatch')
  p=dest/enc
  if not p.exists():
   tmp=p.with_suffix('.partial');run(['/usr/bin/scp','-q','-o','BatchMode=yes','-o','ConnectTimeout=10','root@137.184.211.55:/var/lib/rei-backup/archives/'+enc,str(tmp)])
   if hashlib.sha256(tmp.read_bytes()).hexdigest()!=meta['sha256']:tmp.unlink();raise ValueError('hash_mismatch')
   tmp.chmod(0o600);os.replace(tmp,p);fetched+=1
  if hashlib.sha256(p.read_bytes()).hexdigest()!=meta['sha256']:raise ValueError('existing_hash_mismatch')
  (dest/name).write_text(json.dumps(meta))
 newest=json.loads((dest/names[-1]).read_text())
 if time.time()-datetime.datetime.fromisoformat(newest['completed_at']).timestamp()>8*3600:raise ValueError('source_stale')
 for p in dest.glob('rei-*'):
  if re.fullmatch(r'rei-\d{8}T\d{6}Z-[a-f0-9]{8}\.(enc|json)',p.name) and p.stat().st_mtime<time.time()-14*86400:p.unlink()
 result={'healthy':True,'checked_at':time.time(),'fetched':fetched,'latest_completed_at':newest['completed_at']}
except Exception:result={'healthy':False,'checked_at':time.time(),'reason':'offsite_copy_failed'}
tmp=root/'status.new';tmp.write_text(json.dumps(result));os.replace(tmp,root/'status.json');print(json.dumps(result));raise SystemExit(0 if result['healthy'] else 1)
