"""Two-slot, health-gated deployment. Run on VPS as root; no database migration."""
import argparse,fcntl,hashlib,json,os,re,shutil,subprocess,tarfile,time,urllib.request
from pathlib import Path
BASE=Path('/opt/rei-world');RUN=BASE/'runtime';UP=RUN/'web-upstream.conf';SITE=Path('/etc/nginx/sites-available/world.reibyrei.com')
def cmd(*args):return subprocess.run(args,check=True,capture_output=True,text=True).stdout
def atomic(p,s):
 t=p.with_name(p.name+'.new');t.write_text(s);os.replace(t,p)
def healthy(port,path='/readyz'):
 try:
  with urllib.request.urlopen('http://127.0.0.1:'+str(port)+path,timeout=5) as r:
   body=r.read();return r.status==200 and (path!='/readyz' or json.loads(body).get('status') == 'ready' and json.loads(body).get('schema') == a.expected_schema)
 except Exception:return False
def emit(**kw):print(json.dumps(kw),flush=True)
def workers():
 return set(cmd('pgrep','-f','nginx: worker process').split()) if subprocess.run(['pgrep','-f','nginx: worker process'],capture_output=True).returncode==0 else set()
p=argparse.ArgumentParser();p.add_argument('release');p.add_argument('--archive');p.add_argument('--expected-schema',default='0012');a=p.parse_args()
assert re.fullmatch('[a-z0-9-]+',a.release)
lock=(RUN/'deploy.lock').open('w');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
old=(BASE/'current').resolve();dest=BASE/'releases'/a.release
old_conf=UP.read_text();old_port=int(re.search(r':(\d+);',old_conf)[1]);port=8022 if old_port==8021 else 8021
service='rei-world-web@'+str(port)
if a.archive:
 assert not dest.exists(),'release already exists'
 dest.mkdir()
 try:
  with tarfile.open(a.archive) as t:
   assert all(x.name.split('/')[0] in {'app','scripts','alembic','alembic.ini','pyproject.toml','requirements.txt'} and not x.issym() and not x.islnk() for x in t.getmembers())
   t.extractall(dest,filter='data')
  def digest_tree(r):return {str(x.relative_to(r)):hashlib.sha256(x.read_bytes()).hexdigest() for x in r.rglob('*.py')}
  assert digest_tree(dest/'alembic')==digest_tree(old/'alembic'),'schema migration requires separate compatibility review'
  for n in ['pyproject.toml','requirements.txt']:
   if (old/n).exists():assert (dest/n).read_bytes()==(old/n).read_bytes(),'dependencies changed'
  shutil.copy2(old/'.env',dest/'.env');(dest/'.env').chmod(0o600)
  (dest/'.venv').symlink_to((old/'.venv').resolve(),target_is_directory=True)
  # Immutable URLs keep old document assets available across switch and rollback.
  prefix='/assets/'+a.release+'/'
  for folder in ['app/templates','app/static']:
   for f in (dest/folder).rglob('*'):
    if f.is_file() and f.suffix in {'.html','.css','.js'}:f.write_text(f.read_text().replace('/static/',prefix))
  assets=BASE/'assets'/a.release;shutil.copytree(dest/'app/static',assets)
  cmd('chown','-R','rei-world:rei-world',str(dest));cmd('chmod','-R','a+rX',str(assets))
 except BaseException:
  emit(stage='prepare_failed',release=a.release);raise
else:assert dest.is_dir() and (dest/'.env').exists()
slot=BASE/'slots'/str(port)
# Never repoint a running slot.
assert subprocess.run(['systemctl','is-active','--quiet',service]).returncode!=0,'inactive slot still running; inspect/drain it first'
if slot.is_symlink():slot.unlink()
slot.symlink_to(dest,target_is_directory=True)
cmd('systemctl','start',service)
emit(stage='warming',port=port,release=a.release)
ready=False
for _ in range(45):
 if healthy(port) and healthy(port,'/invite') and healthy(port,'/atlas'):ready=True;break
 time.sleep(1)
if not ready:
 cmd('systemctl','stop',service);emit(stage='candidate_rejected',old_traffic_preserved=True);raise SystemExit(2)
old_workers=workers();atomic(UP,'proxy_pass http://127.0.0.1:'+str(port)+';\n')
try:cmd('nginx','-t');cmd('systemctl','reload','nginx')
except BaseException:
 atomic(UP,old_conf);cmd('nginx','-t');cmd('systemctl','reload','nginx');cmd('systemctl','stop',service);raise
emit(stage='traffic_switched',port=port)
# Verify through nginx with TLS/SNI, locally (independent of DNS).
try:
 # Nginx reload returns before the new generation necessarily accepts a request.
 # Require the candidate schema through nginx, with a bounded handoff window.
 switched=False
 for _ in range(20):
  try:
   raw=cmd('curl','--fail','--silent','--show-error','--max-time','3','--resolve','world.reibyrei.com:443:127.0.0.1','https://world.reibyrei.com/readyz')
   state=json.loads(raw)
   if state.get('status')=='ready' and state.get('schema')==a.expected_schema:
    switched=True;break
  except (subprocess.CalledProcessError,json.JSONDecodeError):pass
  time.sleep(.5)
 assert switched,'candidate readiness did not reach nginx'
except BaseException:
 atomic(UP,old_conf);cmd('nginx','-t');cmd('systemctl','reload','nginx');emit(stage='health_rollback',old_traffic_preserved=True);raise
# Wait for nginx's old generation to finish its existing requests before stopping old app.
for _ in range(45):
 alive={pid for pid in old_workers if Path('/proc',pid).exists()}
 if not alive:break
 time.sleep(1)
else:
 emit(stage='drain_pending',message='Old app retained; current symlink and worker unchanged. Finish drain before another deploy.');raise SystemExit(3)
old_service='rei-world-web' if old_port==8020 else 'rei-world-web@'+str(old_port)
cmd('systemctl','stop',old_service);cmd('systemctl','disable',old_service)
cmd('systemctl','enable',service)
# One worker only: graceful stop, then change current to the now-serving release.
cmd('systemctl','stop','rei-world-mail')
link=BASE/'current.new';link.unlink(missing_ok=True);link.symlink_to(dest,target_is_directory=True);os.replace(link,BASE/'current')
cmd('systemctl','start','rei-world-mail')
record={'release':a.release,'previous':old.name,'port':port,'previous_port':old_port,'time':time.time()}
atomic(RUN/'active-release.json',json.dumps(record));emit(stage='complete',**record)
