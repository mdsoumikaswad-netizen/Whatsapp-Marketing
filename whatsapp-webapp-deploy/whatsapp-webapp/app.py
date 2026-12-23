import asyncio, logging
from contextlib import asynccontextmanager
from datetime import timedelta
import csv, io, os, re, secrets, sqlite3, time, hmac
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import requests
from fastapi import FastAPI, Request, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

BASE=Path(__file__).resolve().parent
DB=Path(os.getenv('DATABASE_PATH', str(BASE/'data'/'campaigns.db')))
DB.parent.mkdir(parents=True,exist_ok=True)
APP_PASSWORD=os.getenv('ADMIN_PASSWORD','')
SECRET=os.getenv('SESSION_SECRET','')
if not APP_PASSWORD or not SECRET or len(SECRET)<32:
    raise RuntimeError('Set ADMIN_PASSWORD and SESSION_SECRET (32+ characters) in environment')
@asynccontextmanager
async def lifespan(app):
    stop = asyncio.Event()
    async def worker():
        while not stop.is_set():
            try:
                delay = await asyncio.to_thread(process_message)
            except Exception:
                logging.exception('Campaign worker error')
                delay = 5
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                pass
    task = asyncio.create_task(worker())
    try:
        yield
    finally:
        stop.set()
        await task

app=FastAPI(title='WhatsApp Campaign Studio',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
app.add_middleware(SessionMiddleware,secret_key=SECRET,https_only=os.getenv('COOKIE_SECURE','true').lower()=='true',same_site='lax',max_age=3600*8)
templates=Jinja2Templates(directory=str(BASE/'templates'))
app.mount('/static',StaticFiles(directory=str(BASE/'static')),name='static')

@contextmanager
def db():
    conn=sqlite3.connect(DB,timeout=30)
    conn.row_factory=sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    try:
        yield conn
        conn.commit()
    finally: conn.close()
with db() as c:
    c.executescript('''CREATE TABLE IF NOT EXISTS contacts(id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL UNIQUE, consent_at TEXT NOT NULL, consent_source TEXT NOT NULL, opted_in INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS campaigns(id INTEGER PRIMARY KEY, name TEXT NOT NULL, template_name TEXT NOT NULL, language TEXT NOT NULL, variable_name TEXT NOT NULL, created_at TEXT NOT NULL, dry_run INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL, contact_id INTEGER NOT NULL, status TEXT NOT NULL, message_id TEXT, details TEXT, sent_at TEXT NOT NULL, UNIQUE(campaign_id,contact_id));
    CREATE INDEX IF NOT EXISTS idx_messages_mid ON messages(message_id);
    CREATE INDEX IF NOT EXISTS idx_queue ON messages(status,id);
    CREATE TABLE IF NOT EXISTS submissions(token TEXT PRIMARY KEY, campaign_id INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS suppressions(phone TEXT PRIMARY KEY);''')

def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')
def clean_phone(v):
    v=re.sub(r'[\s()\-]','',str(v or ''))
    if not re.fullmatch(r'\+?[1-9]\d{7,14}',v): raise ValueError('Use international format, e.g. +8801XXXXXXXXX')
    return v.lstrip('+')
def auth(request): return request.session.get('authenticated') is True
def page(request, name, **kwargs):
    return templates.TemplateResponse(request,name,{'request':request,**kwargs})
def redirect(path='/'): return RedirectResponse(path,status_code=303)
def csrf(request, token):
    if not token or not hmac.compare_digest(str(token),str(request.session.get('csrf',''))): raise HTTPException(403,'Invalid form token')
def require(request):
    if not auth(request): raise HTTPException(401,'Sign in required')

def view(request, notice=''):
    require(request)
    with db() as c:
        contacts=c.execute('SELECT * FROM contacts ORDER BY id DESC LIMIT 300').fetchall()
        campaigns=c.execute('''SELECT a.*,count(m.id) total, sum(CASE WHEN m.status IN ('queued','sending') THEN 1 ELSE 0 END) queued, sum(CASE WHEN m.status IN ('delivered','read') THEN 1 ELSE 0 END) delivered, sum(CASE WHEN m.status='failed' THEN 1 ELSE 0 END) failed FROM campaigns a LEFT JOIN messages m ON a.id=m.campaign_id GROUP BY a.id ORDER BY a.id DESC LIMIT 30''').fetchall()
        count=c.execute('SELECT count(*) n FROM contacts WHERE opted_in=1').fetchone()['n']
    return page(request,'dashboard.html',contacts=contacts,campaigns=campaigns,count=count,notice=notice,submission=secrets.token_hex(16),configured=configured(),csrf_token=request.session['csrf'])

@app.get('/health')
def health(): return {'status':'ok'}
@app.get('/login',response_class=HTMLResponse)
def login_page(request:Request): return page(request,'login.html',error='')
@app.post('/login')
def login(request:Request,password:str=Form(...)):
    if not secrets.compare_digest(password,APP_PASSWORD): return page(request,'login.html',error='Incorrect password')
    request.session.clear();request.session['authenticated']=True;request.session['csrf']=secrets.token_urlsafe(32)
    return redirect()
@app.post('/logout')
def logout(request:Request,csrf_token:str=Form(...)):
    require(request);csrf(request,csrf_token);request.session.clear();return redirect('/login')
@app.get('/',response_class=HTMLResponse)
def home(request:Request):
    if not auth(request): return redirect('/login')
    return view(request)
@app.post('/contacts/import')
async def import_contacts(request:Request,upload:UploadFile=File(...),csrf_token:str=Form(...)):
    require(request);csrf(request,csrf_token)
    raw=await upload.read(2_000_001)
    if len(raw)>2_000_000: raise HTTPException(400,'CSV exceeds 2 MB')
    try: rows=list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
    except Exception: raise HTTPException(400,'Invalid UTF-8 CSV')
    if not rows or not {'name','phone','consent_at','consent_source','opted_in'}.issubset(rows[0]): raise HTTPException(400,'Required headers: name,phone,consent_at,consent_source,opted_in')
    if len(rows)>5000: raise HTTPException(400,'Maximum 5,000 contacts per file')
    added=0;skipped=0
    with db() as c:
        for row in rows[:5000]:
            try:
                phone=clean_phone(row['phone']);name=row['name'].strip()[:100];date=row['consent_at'].strip();source=row['consent_source'].strip()[:200]
                if not (name and date and source): raise ValueError()
                consent=datetime.fromisoformat(date.replace('Z','+00:00'))
                if consent.tzinfo is None or consent>datetime.now(timezone.utc): raise ValueError()
                if c.execute('SELECT 1 FROM suppressions WHERE phone=?',(phone,)).fetchone(): raise ValueError()
                if str(row.get('opted_in','')).strip().lower() not in ('yes','true','1'): raise ValueError()
                cur=c.execute('INSERT OR IGNORE INTO contacts(name,phone,consent_at,consent_source,created_at) VALUES(?,?,?,?,?)',(name,phone,date,source,now()))
                added+=cur.rowcount
                skipped+=1-cur.rowcount
            except (ValueError,TypeError,KeyError,AttributeError): skipped+=1
    return redirect(f'/?notice=Imported+{added}+contacts%3B+skipped+{skipped}+invalid+or+duplicate+rows')
@app.post('/contacts/optout')
def optout(request:Request,contact_id:int=Form(...),csrf_token:str=Form(...)):
    require(request);csrf(request,csrf_token)
    with db() as c:c.execute('UPDATE contacts SET opted_in=0 WHERE id=?',(contact_id,))
    return redirect('/?notice=Contact+unsubscribed')
def configured():
    return all(os.getenv(key) for key in (
        'WHATSAPP_ACCESS_TOKEN','WHATSAPP_PHONE_NUMBER_ID','WHATSAPP_BUSINESS_ACCOUNT_ID',
        'WHATSAPP_VERIFY_TOKEN','META_APP_SECRET',
    ))


def graph_url(path):
    return f"https://graph.facebook.com/{os.getenv('WHATSAPP_API_VERSION','v23.0')}/{path}"


def graph_headers():
    return {'Authorization': 'Bearer '+os.environ['WHATSAPP_ACCESS_TOKEN']}


def template_catalog():
    if not configured():
        raise HTTPException(503,'Connect your WhatsApp Business account to load templates.')
    url = graph_url(os.environ['WHATSAPP_BUSINESS_ACCOUNT_ID']+'/message_templates')
    params = {'fields':'name,language,category,status,components','limit':100}
    options = {}
    try:
        while True:
            response = requests.get(url,params=params,headers=graph_headers(),timeout=8)
            if not response.ok:
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
                error = payload.get('error') if isinstance(payload, dict) else None
                code = error.get('code') if isinstance(error, dict) else None
                subcode = error.get('error_subcode') if isinstance(error, dict) else None
                logging.warning(
                    'WhatsApp template request rejected: status=%d code=%s subcode=%s',
                    response.status_code,
                    code if type(code) is int else None,
                    subcode if type(subcode) is int else None,
                )
            response.raise_for_status()
            data = response.json()
            for item in data['data']:
                if item['status']!='APPROVED' or item['category']!='MARKETING':
                    continue
                parts = item['components']
                if any(part['type'] not in ('BODY','FOOTER') for part in parts):
                    continue
                body = next((part.get('text','') for part in parts if part['type']=='BODY'),'')
                variables = set(re.findall(r'\{\{([^{}]+)\}\}',body))
                if body and variables in (set(), {'1'}):
                    name, language = item['name'], item['language']
                    options[f'{name}|{language}'] = dict(name=name, language=language, body=body,
                                                        variable='name' if variables else 'none')
            paging = data.get('paging',{})
            after = paging.get('cursors',{}).get('after')
            if not paging.get('next') or not after or after==params.get('after'):
                break
            params['after'] = after
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        logging.warning('WhatsApp template request failed: %s', type(exc).__name__)
        raise HTTPException(502,'Meta could not load approved templates. Check the account connection.')
    return options


@app.get('/templates')
def list_templates(request: Request):
    require(request)
    return template_catalog()


@app.post('/campaigns/send')
def send(request:Request,name:str=Form(...),template:str=Form(...),dry_run:str=Form('yes'),
         confirm_live:bool=Form(False),submission:str=Form(...),csrf_token:str=Form(...),
         audience:str=Form('all'),recipient_numbers:str=Form(''),consent_source:str=Form('')):
    require(request)
    csrf(request,csrf_token)
    if not name.strip() or len(name)>100 or not re.fullmatch(r'[a-f0-9]{32}',submission):
        raise HTTPException(400,'Invalid campaign name or submission')
    if dry_run not in ('yes','no') or (dry_run=='no' and not confirm_live):
        raise HTTPException(400,'Confirm the live campaign first')
    dry = dry_run=='yes'
    if audience not in ('all', 'pasted'):
        raise HTTPException(400, 'Select a valid audience')
    phones = []
    source = consent_source.strip()
    if audience == 'pasted':
        if len(recipient_numbers) > 20000:
            raise HTTPException(400, 'Paste up to 500 WhatsApp numbers')
        raw_numbers = [value.strip() for value in re.split(r'[,;\r\n]+', recipient_numbers) if value.strip()]
        if not 1 <= len(raw_numbers) <= 500 or not 1 <= len(source) <= 200:
            raise HTTPException(400, 'Paste 1–500 numbers and enter how they opted in')
        try:
            normalized = []
            for number in raw_numbers:
                local = re.sub(r'[\s()\-]', '', number)
                normalized.append(clean_phone('+88' + local if re.fullmatch(r'01\d{9}', local) else number))
            phones = list(dict.fromkeys(normalized))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    with db() as c:
        existing = c.execute('SELECT campaign_id FROM submissions WHERE token=?',(submission,)).fetchone()
    if existing:
        return redirect(f"/campaigns/{existing['campaign_id']}")
    selected = dict(name='sample',language='en',variable='none') if dry and template=='preview' else template_catalog().get(template)
    if not selected:
        raise HTTPException(400,'Select an approved template')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        existing = c.execute('SELECT campaign_id FROM submissions WHERE token=?',(submission,)).fetchone()
        if existing:
            return redirect(f"/campaigns/{existing['campaign_id']}")
        cursor = c.execute(
            'INSERT INTO campaigns(name,template_name,language,variable_name,created_at,dry_run) VALUES(?,?,?,?,?,?)',
            (name.strip(),selected['name'],selected['language'],selected['variable'],now(),int(dry)),
        )
        campaign_id = cursor.lastrowid
        c.execute('INSERT INTO submissions VALUES(?,?)',(submission,campaign_id))
        message_status = 'simulated' if dry else 'queued'
        recorded_at = now()
        if audience == 'all':
            c.execute("""INSERT INTO messages(campaign_id,contact_id,status,sent_at)
                         SELECT ?,id,?,? FROM contacts WHERE opted_in=1 ORDER BY id""",
                      (campaign_id, message_status, recorded_at))
        else:
            for phone in phones:
                suppressed = c.execute('SELECT 1 FROM suppressions WHERE phone=?', (phone,)).fetchone()
                contact = c.execute('SELECT id, opted_in FROM contacts WHERE phone=?', (phone,)).fetchone()
                if suppressed or (contact and not contact['opted_in']):
                    raise HTTPException(400, 'The pasted audience includes an opted-out number')
                if not contact and selected['variable'] == 'name':
                    raise HTTPException(400, 'Name-personalized templates require saved contacts with names')
                if contact:
                    contact_id = contact['id']
                else:
                    contact_id = c.execute(
                        'INSERT INTO contacts(name,phone,consent_at,consent_source,created_at,opted_in) VALUES(?,?,?,?,?,?)',
                        ('Direct recipient', phone, recorded_at, source, recorded_at, 1),
                    ).lastrowid
                c.execute('INSERT INTO messages(campaign_id,contact_id,status,sent_at) VALUES(?,?,?,?)',
                          (campaign_id, contact_id, message_status, recorded_at))
    return redirect(f'/campaigns/{campaign_id}')


def process_message():
    if not configured():
        return 5
    cutoff = (datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat(timespec='seconds')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute("""UPDATE messages SET status='unknown',details='Interrupted. Check Meta before resending.'
                     WHERE status='sending' AND sent_at<?""",(cutoff,))
        row = c.execute("""SELECT m.id,c.phone,c.name,c.opted_in,a.template_name,a.language,a.variable_name
                           FROM messages m JOIN contacts c ON c.id=m.contact_id JOIN campaigns a ON a.id=m.campaign_id
                           WHERE m.status='queued' ORDER BY m.id LIMIT 1""").fetchone()
        if not row:
            return 2
        if not row['opted_in']:
            c.execute("UPDATE messages SET status='skipped',details='Contact opted out' WHERE id=?",(row['id'],))
            return 0
        c.execute("UPDATE messages SET status='sending',sent_at=? WHERE id=?",(now(),row['id']))
    template = {'name':row['template_name'],'language':{'code':row['language']}}
    if row['variable_name']=='name':
        template['components'] = [{'type':'body','parameters':[{'type':'text','text':row['name']}]}]
    payload = {'messaging_product':'whatsapp','to':row['phone'],'type':'template','template':template,
               'biz_opaque_callback_data':f"everyflow:{row['id']}"}
    status, mid, details, delay = 'unknown', None, 'Check Meta before resending.', 0.2
    try:
        response = requests.post(graph_url(os.environ['WHATSAPP_PHONE_NUMBER_ID']+'/messages'),
                                 headers=graph_headers(),json=payload,timeout=(4,15))
        data = response.json()
        if response.ok and data.get('messages'):
            mid = data['messages'][0].get('id')
            if mid:
                status, details = 'accepted','Accepted by Meta'
        elif 400<=response.status_code<500:
            code = data.get('error',{}).get('code',response.status_code)
            status, details = 'failed', f'Meta rejected the message (code {code}).'
            if response.status_code==429 or code in (4,17,130429,131056):
                delay = 20
    except (requests.RequestException,ValueError,TypeError,AttributeError):
        pass
    with db() as c:
        c.execute("UPDATE messages SET status=?,message_id=?,details=? WHERE id=? AND status='sending'",
                  (status,mid,details,row['id']))
    return delay


@app.get('/campaigns/{campaign_id}',response_class=HTMLResponse)
def campaign_detail(campaign_id:int,request:Request):
    require(request)
    with db() as c:
        campaign=c.execute('SELECT * FROM campaigns WHERE id=?',(campaign_id,)).fetchone()
        if not campaign:raise HTTPException(404)
        logs=c.execute('SELECT m.*,c.name,c.phone FROM messages m JOIN contacts c ON c.id=m.contact_id WHERE m.campaign_id=? ORDER BY m.id',(campaign_id,)).fetchall()
    return page(request,'campaign.html',campaign=campaign,logs=logs,
                pending=any(m['status'] in ('queued','sending') for m in logs))
@app.get('/webhook')
def webhook_verify(request:Request):
    p=request.query_params
    if p.get('hub.mode')=='subscribe' and os.getenv('WHATSAPP_VERIFY_TOKEN') and secrets.compare_digest(p.get('hub.verify_token',''),os.getenv('WHATSAPP_VERIFY_TOKEN')):
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(p.get('hub.challenge',''))
    raise HTTPException(403)
@app.post('/webhook')
async def webhook_receive(request:Request):
    import hashlib
    app_secret=os.getenv('META_APP_SECRET','')
    if not app_secret:raise HTTPException(503,'Webhook signature verification not configured')
    raw=await request.body()
    signature=request.headers.get('x-hub-signature-256','')
    expected='sha256='+hmac.new(app_secret.encode(),raw,hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature,expected):raise HTTPException(403)
    try: data=await request.json()
    except Exception:raise HTTPException(400)
    with db() as c:
        for entry in data.get('entry',[]):
            for change in entry.get('changes',[]):
                value=change.get('value',{})
                if value.get('metadata',{}).get('phone_number_id') != os.getenv('WHATSAPP_PHONE_NUMBER_ID'):
                    continue
                for s in value.get('statuses',[]):
                    if s.get('id') and s.get('status') in ('sent','delivered','read','failed'):
                        callback = re.fullmatch(r'everyflow:(\d+)',s.get('biz_opaque_callback_data') or '')
                        c.execute("""UPDATE messages SET status=?,details=?,message_id=?
                            WHERE (message_id=? OR (id=? AND message_id IS NULL AND status IN ('sending','unknown')))
                            AND CASE status WHEN 'read' THEN 4 WHEN 'delivered' THEN 3 WHEN 'failed' THEN 2 WHEN 'sent' THEN 1 ELSE 0 END
                            <= CASE ? WHEN 'read' THEN 4 WHEN 'delivered' THEN 3 WHEN 'failed' THEN 2 ELSE 1 END""",
                            (s['status'],str(s.get('errors',''))[:300],s['id'],s['id'],
                             callback.group(1) if callback else None,s['status']))
                for m in value.get('messages',[]):
                    body = ((m.get('text') or {}).get('body') or (m.get('button') or {}).get('text') or '').strip().casefold().rstrip('.!।')
                    if re.fullmatch(r'(stop|unsubscribe|opt out|cancel|বন্ধ)',body):
                        try:
                            phone=clean_phone(m.get('from'))
                            c.execute('INSERT OR IGNORE INTO suppressions VALUES(?)',(phone,))
                            c.execute('UPDATE contacts SET opted_in=0 WHERE phone=?',(phone,))
                        except ValueError:pass
    return JSONResponse({'ok':True})
