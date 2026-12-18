import io,json,time,os,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pytest
from fastapi.testclient import TestClient
from docx import Document
from reportlab.pdfgen import canvas
import app as mod
from agents import resume_agent,job_agent,gap_agent
BASE={'X-CareerBridge':'1'}
PW='test-password-123'
RESUME='Computer science student.\nBuilt a Java application using SQL and Git.\nSkills: Docker and Communication.'
JOBS=[{'title':'Backend','description':'Java, SQL, Git\nPreferred: Docker\nREST API'}]
@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.setattr(mod,'DB',str(tmp_path/'test.db')); monkeypatch.delenv('GEMINI_API_KEY',raising=False)
    with TestClient(mod.app) as c: yield c

def login(c,email='student@example.com',mode='register',pw=PW):
    r=c.post('/api/auth',json={'email':email,'password':pw,'mode':mode},headers=BASE); assert r.status_code==200,r.text
    return {**BASE,'X-CSRF-Token':r.json()['csrf']}
def submit(c,h,files=None,**kwargs):
    d={'resume_text':RESUME,'jobs':json.dumps(JOBS),'hours':'5','mode':'catalog','save':'true',**kwargs}; r=c.post('/api/analyze',headers=h,data=d,files=files); assert r.status_code==202,r.text; id=r.json()['id']
    for _ in range(100):
        r=c.get('/api/reports/'+id).json()
        if r['state'] in ('failed','complete'): return r
        time.sleep(.04)
    pytest.fail('Analysis did not finish')
def test_full_journey(client):
    h=login(client); r=submit(client,h); assert r['state']=='complete'; assert r['result']['roles'][0]['score']==72.2
    id=r['id']; assert len(client.get('/api/reports').json())==1
    assert client.post(f'/api/reports/{id}/progress',json={'role':0,'week':1,'done':True},headers=h).json()['0:1']
    assert 'Resume evidence' in client.get(f'/api/reports/{id}/csv').text
    assert client.post('/api/logout',headers=h).status_code==200
    assert client.get('/api/reports').status_code==401
    h=login(client,mode='login'); assert client.get(f'/api/reports/{id}').json()['progress']['0:1']
    assert client.delete(f'/api/reports/{id}',headers=h).status_code==200; assert client.get(f'/api/reports/{id}').status_code==404

def test_access_control_and_password(client):
    h=login(client); id=submit(client,h)['id']; assert client.delete('/api/reports/'+id,headers=BASE).status_code==403
    assert client.post('/api/logout',headers={**h,'Origin':'https://evil.example'}).status_code==403
    h2=login(client,'other@example.com'); assert client.get('/api/reports/'+id).status_code==404; assert client.delete('/api/reports/'+id,headers=h2).status_code==404
    assert client.post('/api/password',headers=h2,json={'password':PW,'new_password':'new-password-123'}).status_code==200
    assert client.post('/api/account/delete',headers=h2,json={'password':'new-password-123'}).status_code==200; assert client.get('/api/reports').status_code==401

def test_pdf_docx_txt(client):
    h=login(client); pdf=io.BytesIO(); p=canvas.Canvas(pdf); p.drawString(50,750,'Built a Java application using SQL and Git.'); p.save()
    doc=Document(); doc.add_paragraph(RESUME); out=io.BytesIO(); doc.save(out)
    for name,data in [('resume.pdf',pdf.getvalue()),('resume.docx',out.getvalue()),('resume.txt',RESUME.encode())]:
        r=submit(client,h,files={'resume':(name,data)}); assert r['state']=='complete'; assert any(s['name']=='Java' for s in r['result']['skills'])

def test_ai_consent_and_failure(client,monkeypatch):
    h=login(client); d={'resume_text':RESUME,'jobs':json.dumps(JOBS),'mode':'ai'}
    assert client.post('/api/analyze',headers=h,data=d).status_code==400
    monkeypatch.setenv('GEMINI_API_KEY','fake'); assert client.post('/api/analyze',headers=h,data=d).status_code==400
    def fail(*a): raise RuntimeError('fake provider outage')
    monkeypatch.setattr(mod,'resume_agent',fail); r=submit(client,h,mode='ai',consent='true'); assert r['state']=='failed'

def test_mock_ai_workflow(client,monkeypatch):
    import agents
    monkeypatch.setenv('GEMINI_API_KEY','fake')
    def fake(instruction,payload):
        if 'Extract technical' in instruction:return {'skills':[{'name':'Java','status':'demonstrated','type':'technical','evidence':'Built a Java application using SQL and Git.'},{'name':'Invented','evidence':'not present'}]}
        if 'Extract explicit' in instruction:return {'requirements':[{'name':'Java','weight':2,'evidence':'Java, SQL, Git'},{'name':'Docker','weight':1,'evidence':'Preferred: Docker'}]}
        return {'weeks':[{'topic':'Docker','task':'Containerize an app','deliverable':'Dockerfile'}]}
    monkeypatch.setattr(agents,'ai_agent',fake); h=login(client); r=submit(client,h,mode='ai',consent='true'); assert r['state']=='complete'; assert r['result']['roles'][0]['score']==66.7; assert len(r['result']['skills'])==1

def test_validation_and_expiry(client):
    h=login(client); assert client.post('/api/analyze',headers=h,data={'resume_text':'short','jobs':'[]'}).status_code==400
    r=submit(client,h,save='false'); id=r['id']
    with mod.db() as c:c.execute('UPDATE analyses SET created=? WHERE id=?',(int(time.time())-90000,id))
    assert client.get('/api/reports/'+id).status_code==404

def test_scoring():
    r=resume_agent('Built a Java application. Skills: Docker.\nNever used Python.',False); s={x['name']:x['status'] for x in r}; assert s['Java']=='demonstrated'; assert s['Docker']=='mentioned'; assert s['Python']=='mentioned'
    assert gap_agent(r,job_agent([{'title':'Role','description':'Java\nPreferred: Docker'}],False))[0]['score']==83.3
