import os, json, re, secrets, hashlib, hmac, time, sqlite3, logging, io, csv, threading, asyncio
from pathlib import Path
from contextlib import contextmanager, asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from agents import ROLES, extract, resume_agent, job_agent, gap_agent, career_agent, roadmap_agent, ai_agent
from pydantic import BaseModel, Field

ROOT=Path(__file__).parent
DB=os.getenv('DATABASE_PATH',str(ROOT/'data'/'careerbridge.sqlite3'))
SECURE=os.getenv('COOKIE_SECURE','0')=='1'
MAX_BODY=9*1024*1024
TTL=7*86400
POOL=ThreadPoolExecutor(max_workers=3)
LIMIT=threading.BoundedSemaphore(6)
log=logging.getLogger('careerbridge')
@contextmanager
def db():
    Path(DB).parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(DB,timeout=15); c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON'); c.execute('PRAGMA busy_timeout=15000')
    try:
        yield c; c.commit()
    except Exception:
        c.rollback(); raise
    finally: c.close()
def init():
    with db() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY,email TEXT UNIQUE NOT NULL,password TEXT NOT NULL,created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY,uid INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,csrf TEXT NOT NULL,expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS analyses(id TEXT PRIMARY KEY,uid INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,state TEXT NOT NULL,stage INTEGER NOT NULL DEFAULT 0,result TEXT,error TEXT,created INTEGER NOT NULL,saved INTEGER NOT NULL DEFAULT 0,progress TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS analyses_owner ON analyses(uid,created);
CREATE TABLE IF NOT EXISTS limits(key TEXT PRIMARY KEY, count INTEGER NOT NULL, expires INTEGER NOT NULL);''')
        c.execute("UPDATE analyses SET state='failed',error='Server restarted. Please retry.' WHERE state IN ('queued','running')")
        c.execute('DELETE FROM analyses WHERE saved=0 AND created<?',(int(time.time())-86400,))
        c.execute('DELETE FROM sessions WHERE expires<?',(int(time.time()),))
@asynccontextmanager
async def lifespan(app):
    init()
    async def cleanup():
        while True:
            await asyncio.sleep(3600)
            try:
                with db() as c:
                    c.execute("DELETE FROM analyses WHERE saved=0 AND created<?",(int(time.time())-86400,))
                    c.execute("DELETE FROM sessions WHERE expires<?",(int(time.time()),))
            except Exception: log.warning("Scheduled data cleanup failed")
    task=asyncio.create_task(cleanup())
    try: yield
    finally:
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
app=FastAPI(title='CareerBridge AI',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
class BodyLimit:
    def __init__(self,app): self.app=app
    async def __call__(self,scope,receive,send):
        if scope['type']!='http': return await self.app(scope,receive,send)
        headers=dict(scope['headers']); n=headers.get(b'content-length',b'0')
        try: size=int(n)
        except ValueError: size=MAX_BODY+1
        if size>MAX_BODY: return await JSONResponse({'error':'Request too large.'},413)(scope,receive,send)
        if scope['method'] in {'POST','PUT','PATCH','DELETE'}:
            body=bytearray(); more=True
            while more:
                m=await receive()
                if m['type']=='http.disconnect': return
                body.extend(m.get('body',b'')); more=m.get('more_body',False)
                if len(body)>MAX_BODY: return await JSONResponse({'error':'Request too large.'},413)(scope,receive,send)
            sent=False
            async def replay():
                nonlocal sent
                if not sent: sent=True; return {'type':'http.request','body':bytes(body),'more_body':False}
                return await receive()
            return await self.app(scope,replay,send)
        return await self.app(scope,receive,send)
app.add_middleware(BodyLimit)
@app.middleware('http')
async def headers(req,call_next):
    if req.method in {'POST','PUT','PATCH','DELETE'}:
        if req.headers.get('sec-fetch-site')=='cross-site': return JSONResponse({'error':'Cross-site request blocked.'},403)
        origin=req.headers.get('origin')
        if origin and origin not in {f'http://{req.headers.get("host")}',f'https://{req.headers.get("host")}'}: return JSONResponse({'error':'Origin rejected.'},403)
        if req.headers.get('x-careerbridge')!='1': return JSONResponse({'error':'Request header required.'},403)
    r=await call_next(req)
    r.headers['X-Content-Type-Options']='nosniff'; r.headers['X-Frame-Options']='DENY'; r.headers['Referrer-Policy']='no-referrer'; r.headers['Permissions-Policy']='camera=(), microphone=(), geolocation=()'; r.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    if req.url.path.startswith('/api'): r.headers['Cache-Control']='no-store'
    if SECURE: r.headers['Strict-Transport-Security']='max-age=31536000'
    return r
@app.exception_handler(HTTPException)
async def error(req,exc): return JSONResponse({'error':exc.detail},exc.status_code)
def hashpw(pw,salt=None):
    salt=salt or secrets.token_hex(16); return salt+':'+hashlib.scrypt(pw.encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1).hex()
def verify(pw,stored): return hmac.compare_digest(hashpw(pw,stored.split(':')[0]),stored)
def tokenhash(t): return hashlib.sha256(t.encode()).hexdigest()
def rate(key,maxn,window):
    now=int(time.time())
    with db() as c:
        c.execute('BEGIN IMMEDIATE'); c.execute('DELETE FROM limits WHERE expires<=?',(now,)); r=c.execute('SELECT count FROM limits WHERE key=?',(key,)).fetchone()
        if r and r['count']>=maxn: raise HTTPException(429,'Too many requests. Try again later.')
        c.execute('INSERT INTO limits VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET count=count+1',(key,now+window))
def session(req,required=True):
    t=req.cookies.get('cb_session','')
    with db() as c: row=c.execute('SELECT s.*,a.email FROM sessions s JOIN accounts a ON a.id=s.uid WHERE token=? AND expires>?',(tokenhash(t),int(time.time()))).fetchone()
    if not row and required: raise HTTPException(401,'Sign in to continue.')
    return row
def mutation(req):
    s=session(req)
    if not hmac.compare_digest(req.headers.get('x-csrf-token',''),s['csrf']): raise HTTPException(403,'Session check failed. Refresh the page.')
    return s
def owner(uid,id):
    with db() as c: row=c.execute('SELECT * FROM analyses WHERE uid=? AND id=?',(uid,id)).fetchone()
    if not row or (not row['saved'] and row['created']<=int(time.time())-86400): raise HTTPException(404,'Report not found or expired.')
    return row
def serialize(r): return dict(id=r['id'],state=r['state'],stage=r['stage'],result=json.loads(r['result']) if r['result'] else None,error=r['error'],created=r['created'],saved=bool(r['saved']),progress=json.loads(r['progress']))
@app.get('/')
def home(): return FileResponse(ROOT/'static'/'index.html')
@app.get('/health')
def health():
    with db() as c: c.execute('SELECT 1')
    return {'ok':True}
@app.get('/api/config')
def config(): return {'roles':ROLES,'ai':bool(os.getenv('GEMINI_API_KEY')),'model':os.getenv('GEMINI_MODEL','gemini-2.5-flash') if os.getenv('GEMINI_API_KEY') else None}
class Auth(BaseModel):
    email:str=Field(max_length=254); password:str=Field(min_length=8,max_length=128); mode:str
@app.post('/api/auth')
def auth(d:Auth,req:Request):
    email=d.email.strip().lower(); rate('auth:'+hashlib.sha256((req.client.host if req.client else 'unknown').encode()).hexdigest(),20,600)
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email) or d.mode not in {'login','register'}: raise HTTPException(400,'Invalid account details.')
    rate('email:'+tokenhash(email),10,600)
    with db() as c:
        if d.mode=='register':
            try: c.execute('INSERT INTO accounts(email,password,created) VALUES(?,?,?)',(email,hashpw(d.password),int(time.time())))
            except sqlite3.IntegrityError: raise HTTPException(409,'Account exists. Sign in instead.')
        u=c.execute('SELECT * FROM accounts WHERE email=?',(email,)).fetchone()
        if not u or not verify(d.password,u['password']): raise HTTPException(401,'Invalid credentials.')
        t=secrets.token_urlsafe(32); csrf=secrets.token_urlsafe(32); c.execute('DELETE FROM sessions WHERE token=? OR expires<?',(tokenhash(req.cookies.get('cb_session','')),int(time.time())))
        c.execute('INSERT INTO sessions VALUES(?,?,?,?)',(tokenhash(t),u['id'],csrf,int(time.time())+TTL))
    r=JSONResponse({'email':email,'csrf':csrf}); r.set_cookie('cb_session',t,max_age=TTL,httponly=True,secure=SECURE,samesite='lax'); return r
@app.get('/api/me')
def me(req:Request):
    s=session(req,False); return {'email':s['email'],'csrf':s['csrf']} if s else {'email':None,'csrf':None}
@app.post('/api/logout')
def logout(req:Request):
    s=mutation(req)
    with db() as c: c.execute('DELETE FROM sessions WHERE token=?',(s['token'],))
    r=JSONResponse({'ok':True}); r.delete_cookie('cb_session'); return r
class Password(BaseModel):
    password:str=Field(min_length=8,max_length=128); new_password:str|None=Field(default=None,min_length=8,max_length=128)
@app.post('/api/password')
def password(d:Password,req:Request):
    s=mutation(req); rate('password:'+str(s['uid']),5,600)
    with db() as c:
        u=c.execute('SELECT password FROM accounts WHERE id=?',(s['uid'],)).fetchone()
        if not verify(d.password,u['password']) or not d.new_password: raise HTTPException(400,'Invalid current or new password.')
        c.execute('UPDATE accounts SET password=? WHERE id=?',(hashpw(d.new_password),s['uid'])); c.execute('DELETE FROM sessions WHERE uid=? AND token<>?',(s['uid'],s['token']))
    return {'ok':True}
@app.post('/api/account/delete')
def delete_account(d:Password,req:Request):
    s=mutation(req)
    with db() as c:
        u=c.execute('SELECT password FROM accounts WHERE id=?',(s['uid'],)).fetchone()
        if not verify(d.password,u['password']): raise HTTPException(400,'Invalid password.')
        c.execute('DELETE FROM accounts WHERE id=?',(s['uid'],))
    r=JSONResponse({'ok':True}); r.delete_cookie('cb_session'); return r

def stage(id,n):
    with db() as c: c.execute("UPDATE analyses SET state='running',stage=? WHERE id=?",(n,id))
def run_analysis(id,text,jobs,hours,ai):
    try:
        stage(id,1); skills=resume_agent(text,ai)
        stage(id,2); requirements=job_agent(jobs,ai)
        stage(id,3); gaps=gap_agent(skills,requirements)
        stage(id,4); ranked=career_agent(gaps)
        stage(id,5)
        for role in ranked: role['roadmap']=roadmap_agent(role,hours,ai)
        result={'mode':'Gemini-assisted analysis' if ai else 'Catalog-based analysis (no external AI)','skills':skills,'roles':ranked,'hours':hours,'agents':['Resume Analyzer','Job Analyzer','Skill Gap Analyzer','Career Recommendation','Roadmap Generator']}
        with db() as c: c.execute("UPDATE analyses SET state='complete',stage=6,result=? WHERE id=?",(json.dumps(result),id))
    except Exception as e:
        log.warning('Analysis failed: %s',type(e).__name__)
        msg=str(e)[:200] if isinstance(e,ValueError) and str(e).startswith('No ') else 'AI or parsing failed. Check provider configuration, or retry in catalog mode.'
        with db() as c: c.execute("UPDATE analyses SET state='failed',error=? WHERE id=?",(msg,id))
    finally: LIMIT.release()
@app.post('/api/analyze',status_code=202)
async def analyze(req:Request):
    s=mutation(req); uid=s['uid']; rate('analysis:'+str(uid),15,3600)
    try:
        async with req.form(max_files=1,max_fields=10,max_part_size=100000) as f:
            upload=f.get('resume'); text=await run_in_threadpool(extract,upload) if getattr(upload,'filename',None) else str(f.get('resume_text',''))
            jobs=json.loads(str(f.get('jobs','[]'))); hours=int(str(f.get('hours','5'))); ai=f.get('mode')=='ai'; consent=f.get('consent')=='true'; saved=f.get('save')=='true'
        if not 30<=len(text.strip())<=25000: raise ValueError('Resume must contain 30–25,000 readable characters. Scanned PDF? Paste text instead.')
        if not isinstance(jobs,list) or not 1<=len(jobs)<=5 or not 1<=hours<=40: raise ValueError('Add 1–5 roles and 1–40 study hours.')
        for j in jobs:
            if not isinstance(j,dict) or not isinstance(j.get('title'),str) or not isinstance(j.get('description'),str) or not 1<=len(j['title'].strip())<=100 or not 3<=len(j['description'].strip())<=7000: raise ValueError('Check role titles and descriptions.')
        if ai and not consent: raise ValueError('External AI consent is required.')
        if ai and not os.getenv('GEMINI_API_KEY'): raise ValueError('AI provider not configured. Use catalog mode.')
    except Exception as e: raise HTTPException(400,str(e)[:250] if isinstance(e,ValueError) else 'Invalid or unreadable upload.')
    if not LIMIT.acquire(False): raise HTTPException(503,'Analysis queue is busy. Try again shortly.')
    id=secrets.token_urlsafe(18)
    try:
        with db() as c:
            c.execute('DELETE FROM analyses WHERE saved=0 AND created<?',(int(time.time())-86400,))
            if c.execute("SELECT count(*) FROM analyses WHERE uid=? AND state IN ('queued','running')",(uid,)).fetchone()[0]: raise HTTPException(409,'You already have an analysis running.')
            c.execute('INSERT INTO analyses(id,uid,state,created,saved) VALUES(?,?,?,?,?)',(id,uid,'queued',int(time.time()),int(saved)))
        POOL.submit(run_analysis,id,text,jobs,hours,ai)
    except Exception: LIMIT.release(); raise
    return {'id':id}
@app.get('/api/reports')
def reports(req:Request):
    s=session(req)
    with db() as c: rows=c.execute('SELECT * FROM analyses WHERE uid=? AND (saved=1 OR created>?) ORDER BY created DESC LIMIT 50',(s['uid'],int(time.time())-86400)).fetchall()
    return [serialize(r) for r in rows]
@app.get('/api/reports/{id}')
def report(id:str,req:Request): return serialize(owner(session(req)['uid'],id))
@app.delete('/api/reports/{id}')
def delete_report(id:str,req:Request):
    s=mutation(req); owner(s['uid'],id)
    with db() as c: c.execute('DELETE FROM analyses WHERE uid=? AND id=?',(s['uid'],id))
    return {'ok':True}
class Progress(BaseModel):
    role:int=Field(ge=0,le=4); week:int=Field(ge=1,le=100); done:bool
@app.post('/api/reports/{id}/progress')
def progress(id:str,d:Progress,req:Request):
    s=mutation(req)
    with db() as c:
        c.execute('BEGIN IMMEDIATE'); r=c.execute('SELECT * FROM analyses WHERE id=? AND uid=?',(id,s['uid'])).fetchone()
        if not r or r['state']!='complete' or (not r['saved'] and r['created']<=int(time.time())-86400): raise HTTPException(404,'Report not found.')
        result=json.loads(r['result']); p=json.loads(r['progress'])
        if d.role>=len(result['roles']) or not any(w['week']==d.week for w in result['roles'][d.role]['roadmap']): raise HTTPException(400,'Invalid milestone.')
        p[f'{d.role}:{d.week}']=d.done; c.execute('UPDATE analyses SET progress=? WHERE id=?',(json.dumps(p),id))
    return p
@app.get('/api/reports/{id}/csv')
def export(id:str,req:Request):
    r=owner(session(req)['uid'],id)
    if r['state']!='complete': raise HTTPException(409,'Report not ready.')
    stream=io.StringIO(); w=csv.writer(stream); w.writerow(['Role','Score','Skill','Status','Weight','Resume evidence'])
    def safe(s):
        s=str(s); return "'"+s if s.lstrip().startswith(('=','+','-','@')) or s.startswith(('\t','\r','\n')) else s
    for role in json.loads(r['result'])['roles']:
        for skill in role['skills']: w.writerow([safe(role['title']),role['score'],safe(skill['name']),skill['status'],skill['weight'],safe(skill['evidence'])])
    return Response(stream.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="careerbridge-skills.csv"'})
if __name__=='__main__':
    import uvicorn; uvicorn.run(app,host='0.0.0.0',port=int(os.getenv('PORT','8000')))
