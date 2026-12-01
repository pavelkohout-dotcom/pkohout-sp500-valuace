"""WEI, high-yield OAS (or NFCI Credit), and current-constituent breadth.
Run from repository root. No API credentials are written to output.
"""
import argparse
from datetime import datetime, timedelta, timezone
from io import StringIO
import json, os, re, tempfile, time
from pathlib import Path
import pandas as pd
import numpy as np
import requests

SP_URL='https://en.wikipedia.org/wiki/List_of_S%26P_500_companies'
ND_URL='https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies'
HEADERS={'User-Agent':'MarketInstruments/2.0 (economic research; daily data collector)'}

def get(url,params=None):
    for i in range(3):
        try:
            r=requests.get(url,params=params,headers=HEADERS,timeout=35); r.raise_for_status(); return r
        except requests.RequestException:
            if i==2: raise RuntimeError('HTTP zdroj nedostupný') from None
            time.sleep(2**i)

def load_json(path):
    if not path.exists(): return {}
    return json.loads(path.read_text(encoding='utf-8'))

def save(path,d):
    path.parent.mkdir(parents=True,exist_ok=True)
    old=load_json(path)
    if old.get('series_id')==d['series_id'] and old.get('date','')>d['date']:
        raise ValueError('Zdroj vrátil starší data; archiv zachován')
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,delete=False) as f:
        json.dump(d,f,ensure_ascii=False,indent=2,allow_nan=False); f.write('\n'); tmp=f.name
    os.replace(tmp,path)

def fred_series(sid):
    key=os.environ.get('FRED_API_KEY','').strip()
    start=(datetime.now(timezone.utc).date()-timedelta(days=1095)).isoformat()
    if key:
        try:
            obs=get('https://api.stlouisfed.org/fred/series/observations',{'series_id':sid,'api_key':key,'file_type':'json','observation_start':start}).json()['observations']
            f=pd.DataFrame({'date':[r['date'] for r in obs],sid:[r['value'] for r in obs]})
        except Exception:
            print(sid, 'FRED API nedostupné; zkouším CSV'); f=None
    else: f=None
    if f is None:
        f=pd.read_csv(StringIO(get('https://fred.stlouisfed.org/graph/fredgraph.csv',{'id':sid,'cosd':start}).text))
    dates=pd.to_datetime(f.iloc[:,0],errors='coerce'); values=pd.to_numeric(f[sid],errors='coerce')
    s=pd.Series(values.to_numpy(),index=pd.DatetimeIndex(dates)).dropna().sort_index()
    s=s[~s.index.isna() & np.isfinite(s)]; s=s[~s.index.duplicated(keep='last')]
    s=s.loc[:pd.Timestamp(datetime.now(timezone.utc).date())]
    if s.empty: raise ValueError('Prázdná řada '+sid)
    return s

def fred_payload(sid,s,old):
    hist={r['date']:r for r in old.get('history',[]) if old.get('series_id')==sid}
    for date,v in s.items():
        date=date.date().isoformat(); hist[date]={'date':date,'value':float(v)}
    rows=sorted(hist.values(),key=lambda x:x['date']); latest=rows[-1]
    if sid=='BAMLH0A0HYM2' and (s<0).any(): raise ValueError('Záporný OAS')
    return {'schema_version':1,'series_id':sid,**latest,'history':rows,'source':'https://fred.stlouisfed.org/series/'+sid}

def membership(url,lo,hi):
    tables=pd.read_html(StringIO(get(url).text))
    for t in tables:
        if not lo<=len(t)<=hi: continue
        for col in t.columns:
            if str(col).strip().lower() not in ('symbol','ticker','nasdaq symbol'): continue
            syms=[str(v).strip().upper().replace('.','-') for v in t[col]]
            if len(set(syms))==len(syms) and all(re.fullmatch(r'[A-Z0-9-]{1,12}',v) for v in syms): return syms
    raise ValueError('Nelze ověřit aktuální složení indexu: '+url)

def sessions():
    import exchange_calendars as xc
    now=pd.Timestamp.now(tz='UTC'); today=now.tz_convert('America/New_York').date()
    cal=xc.get_calendar('XNYS',start=pd.Timestamp(today)-pd.Timedelta(days=550),end=pd.Timestamp(today)+pd.Timedelta(days=10))
    days=cal.sessions_in_range(cal.first_session,pd.Timestamp(today))
    if now<cal.session_close(days[-1])+pd.Timedelta(minutes=20): days=days[:-1]
    return pd.DatetimeIndex(days).tz_localize(None)[-200:]

def compute_breadth(prices, symbols, days):
    eligible=above=0; missing=[]
    for sym in symbols:
        if sym not in prices.columns: missing.append(sym); continue
        s=prices[sym].reindex(days)
        if len(s)!=200 or not np.isfinite(s).all() or (s<=0).any(): missing.append(sym); continue
        eligible+=1; above+=int(s.iloc[-1]>s.mean())
    total=len(symbols)
    if not total or eligible/total<.95: raise ValueError(f'Pokrytí {eligible}/{total} pod 95 %; chybí '+','.join(missing))
    return dict(total=total,eligible=eligible,above=above,value=100*above/eligible,missing=missing)

def download_prices(symbols,days):
    import yfinance as yf
    parts=[]
    for i in range(0,len(symbols),60):
        tickers=symbols[i:i+60]
        f=yf.download(tickers,start=(days[0]-pd.Timedelta(days=3)).date().isoformat(),end=(days[-1]+pd.Timedelta(days=1)).date().isoformat(),interval='1d',auto_adjust=False,actions=False,group_by='column',threads=4,progress=False,timeout=20)
        if f.empty: continue
        if isinstance(f.columns,pd.MultiIndex): f=f['Close']
        else: f=f[['Close']].rename(columns={'Close':tickers[0]})
        f.index=pd.DatetimeIndex(f.index).tz_localize(None).normalize(); parts.append(f)
        time.sleep(1)
    if not parts: raise ValueError('Yahoo nevrátilo ceny')
    return pd.concat(parts,axis=1).sort_index()

def breadth_payload(old):
    days=sessions(); date=days[-1].date().isoformat()
    sp=membership(SP_URL,490,510); nd=membership(ND_URL,95,110)
    prices=download_prices(sorted(set(sp+nd)),days)
    a=compute_breadth(prices,sp,days); b=compute_breadth(prices,nd,days)
    row=dict(date=date,value=a['value'],sp500=a,nasdaq100=b)
    hist={r['date']:r for r in old.get('history',[]) if old.get('series_id')=='BREADTH_SMA200'}; hist[date]=row
    return dict(schema_version=1,series_id='BREADTH_SMA200',method='split_adjusted_close_strictly_above_sma200',**row,history=sorted(hist.values(),key=lambda x:x['date']),sources=[SP_URL,ND_URL,'Yahoo Finance daily Close'])

def main():
    p=argparse.ArgumentParser(); p.add_argument('--data-dir',default='data'); p.add_argument('--credit',choices=['BAMLH0A0HYM2','NFCICREDIT'],default='BAMLH0A0HYM2'); p.add_argument('--only',choices=['fred','breadth','all'],default='all'); args=p.parse_args()
    root=Path(args.data_dir); errors=[]
    if args.only!='breadth':
        for sid,name in [('WEI','wei.json'),(args.credit,'credit_stress.json')]:
            try:
                path=root/name; d=fred_payload(sid,fred_series(sid),load_json(path)); save(path,d); print(sid,d['date'],d['value'])
            except Exception as e: errors.append(sid+': '+type(e).__name__); print(errors[-1])
    if args.only!='fred':
        try:
            path=root/'market_breadth.json'; d=breadth_payload(load_json(path)); save(path,d); print('Breadth',d['date'],d['value'],d['nasdaq100']['value'])
        except Exception as e: errors.append('Breadth: '+type(e).__name__); print(errors[-1])
    if errors: raise SystemExit(1)
if __name__=='__main__': main()
