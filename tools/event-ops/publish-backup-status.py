import json,os,pwd
from pathlib import Path
files=sorted(Path('/var/lib/rei-backup/archives').glob('rei-*.json'))
meta=json.loads(files[-1].read_text())
p=Path('/opt/rei-world/runtime/backups');p.mkdir(mode=0o755,exist_ok=True)
t=p/'latest.new';t.write_text(json.dumps(meta));t.chmod(0o644);os.replace(t,p/'latest.json')
