import importlib.util,json,tempfile
from pathlib import Path
from datetime import timedelta
from sqlalchemy.orm import Session
from sqlalchemy import select
from app.config import Settings
from app.db import make_engine
from app.models import Event,Person,RSVP
from app.mailer import DeliveryFailure,deliver
root=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('notice',root/'tools/event-ops/event_notices.py');n=importlib.util.module_from_spec(spec);spec.loader.exec_module(n)
s=Settings();e=make_engine(s);assert e.url.host=='127.0.0.1' and e.url.database=='rei_onboarding_test'
conn=e.connect();tx=conn.begin()
n.Session=lambda *_:Session(bind=conn,join_transaction_mode='create_savepoint')
with n.Session() as db,db.begin():
 event=Event(slug=n.SLUG,name='The Garden',city='New York',state='announced',accepting_rsvps=True,starts_at=n.START,ends_at=n.END,timezone='America/New_York',venue_announced=True,private_venue='No Such Thing',private_location=n.ADDRESS);db.add(event);db.flush();eid=event.id
 for i,(verified,erased,joined) in enumerate([(True,False,True),(True,False,True),(False,False,True),(True,True,True),(True,False,False)]):
  p=Person(email=f'notice{i}@example.com',name='Test',city='NYC',source='test',email_proven_at=n.now() if verified else None,erased_at=n.now() if erased else None);db.add(p);db.flush()
  if joined:db.add(RSVP(person_id=p.id,event_id=eid,created_at=n.now()))
with tempfile.TemporaryDirectory() as tmp:
 s.local_mail_dir=str(Path(tmp)/'mail');s.mail_backend='local';l=n.open_ledger(Path(tmp)/'a.sqlite');t=n.WINDOWS['flyer']
 assert n.run(e,s,'flyer')['eligible_confirmed']==2
 assert n.run(e,s,'flyer',l,at=t-timedelta(seconds=1))=={'outside_window':1}
 assert n.run(e,s,'flyer',l,at=t,pace=0)['sent']==2
 assert n.run(e,s,'flyer',l,at=t,pace=0)=={'already_handled':2}
 assert len(list(Path(s.local_mail_dir).glob('*.json')))==2
 assert n.run(e,s,'doors',l,at=n.WINDOWS['doors'],pace=0)['sent']==2
 assert n.run(e,s,'doors',l,at=n.WINDOWS['doors'],pace=0)=={'already_handled':2}
 assert len(list(Path(s.local_mail_dir).glob('*.json')))==4
 assert n.run(e,s,'doors',l,at=n.START)=={'outside_window':1}
 # Provider accepts but caller loses response: fixed payload/id retried, one physical local email.
 l2=n.open_ledger(Path(tmp)/'b.sqlite');calls={}
 def uncertain(settings,key,p):
  calls.setdefault(key,[]).append(p);deliver(settings,key,p)
  if len(calls[key])==1:raise DeliveryFailure('transport')
  return 'same-provider-id'
 assert n.run(e,s,'flyer',l2,at=t,pace=0,sender=uncertain)=={'retry':2}
 assert n.run(e,s,'flyer',l2,at=t+timedelta(minutes=3),pace=0,sender=uncertain)=={'sent':2}
 assert all(v[0]==v[1] for v in calls.values())
 assert len(list(Path(s.local_mail_dir).glob('*.json')))==4
 # Four attempts maximum, permanent failure cannot restart.
 l3=n.open_ledger(Path(tmp)/'c.sqlite')
 def fail(*_):raise DeliveryFailure('transport')
 for minutes in [0,3,8,17]:n.run(e,s,'flyer',l3,at=t+timedelta(minutes=minutes),pace=0,sender=fail)
 assert [tuple(x) for x in l3.execute('select status,attempts,payload from notices')]==[('failed',4,None)]*2
 assert n.run(e,s,'flyer',l3,at=t+timedelta(minutes=40),pace=0)=={'already_handled':2}
 # New RSVP after morning cutoff only appears in evening audience.
 with n.Session() as db,db.begin():
  p=db.scalar(select(Person).where(Person.email=='notice4@example.com'));db.add(RSVP(person_id=p.id,event_id=eid,created_at=t+timedelta(minutes=1)))
 assert n.run(e,s,'flyer')['eligible_confirmed']==2
 assert n.run(e,s,'doors')['eligible_confirmed']==3
 # Stop if event venue or timing changes; no stale notices sent.
 with n.Session() as db,db.begin():db.get(Event,eid).private_venue='Changed'
 assert n.run(e,s,'flyer',l,at=t)=={'event_mismatch':1}
 for db in [l,l2,l3]:db.close()
 print('PASS: confirmed-only, unverified/erased/no-RSVP exclusion, time boundaries, 2 stages, replay, ambiguous retry, attempt cap, late-confirmation audience, event-change fence; 4 local files only')
tx.rollback();conn.close();e.dispose()
