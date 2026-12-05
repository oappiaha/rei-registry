"""Two explicitly requested previews to one fixed owner; never changes scheduled audiences."""
import fcntl
import json
import time
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from event_notices import compose, open_ledger
from app.config import Settings
from app.mailer import cipher, deliver

s=Settings()
p=Path('/opt/rei-world/runtime/attendee-notices/owner-preview-20261111.sqlite3')
with p.with_suffix('.lock').open('w') as lock:
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    db=open_ledger(p)
    for stage in ('flyer','doors'):
        key=str(uuid5(NAMESPACE_URL,'rei-attendee-preview-v1:ooappiahagyeman@gmail.com:'+stage))
        row=db.execute('SELECT * FROM notices WHERE id=?',(key,)).fetchone()
        if row and row['status']=='sent':
            print(json.dumps({'stage':stage,'status':'already_sent','provider':row['provider']}));continue
        if row and (row['attempts']>=4 or time.time()-row['first']>=23*3600):
            print(json.dumps({'stage':stage,'status':'no_more_attempts'}));continue
        if row is None:
            payload=compose(s,'ooappiahagyeman@gmail.com',stage)
            payload['subject']='[TEST] '+payload['subject']
            db.execute('INSERT INTO notices(id,stage,status,payload,first) VALUES (?,?,?,?,?)',(key,stage,'pending',cipher(s).encrypt(json.dumps(payload).encode()).decode(),time.time()));db.commit()
            row=db.execute('SELECT * FROM notices WHERE id=?',(key,)).fetchone()
        payload=json.loads(cipher(s).decrypt(row['payload'].encode()))
        assert payload['to']==['ooappiahagyeman@gmail.com'] and set(payload)=={'from','to','subject','text','html'}
        db.execute('UPDATE notices SET attempts=attempts+1 WHERE id=?',(key,));db.commit()
        time.sleep(1)
        provider=deliver(s,key,payload)
        db.execute("UPDATE notices SET status='sent',payload=NULL,provider=? WHERE id=?",(provider,key));db.commit()
        print(json.dumps({'stage':stage,'status':'accepted','provider':provider}))
    db.close()
