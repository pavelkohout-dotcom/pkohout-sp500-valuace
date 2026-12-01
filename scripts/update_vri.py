"""Publikuje denní VRI pro přístrojovou desku; bez klíče v HTML."""
import argparse, json, os, tempfile
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from io import BytesIO
from urllib.request import urlopen, Request
from urllib.parse import urlencode
import pandas as pd
import numpy as np
OKNO=1260
PERCENTIL=.95
ODSTUP=20
TRVANI=60
def clean(frame):
    if 'VIXCLS' not in frame.columns:
        raise ValueError('Chybí sloupec VIXCLS')
    dates = pd.to_datetime(frame.iloc[:, 0], errors='coerce')
    vals = pd.to_numeric(frame['VIXCLS'], errors='coerce')
    s = pd.Series(vals.to_numpy(), index=pd.DatetimeIndex(dates), name='VIXCLS')
    s = s[~s.index.isna() & np.isfinite(s.to_numpy()) & (s.to_numpy() > 0)]
    s.index = s.index.tz_localize(None).normalize()
    if s.index.has_duplicates:
        raise ValueError('Duplicitní data VIX')
    return s.sort_index()

def valid_source(s):
    if len(s) < OKNO + 2 or s.index[0] > pd.Timestamp('1990-01-10'):
        raise ValueError('Neúplná historie VIX; očekávána data od ledna 1990.')
    return s

def market_sessions(as_of=None):
    # XNYS je kalendář amerického cash trhu, nikoli odhad dle pracovních dní.
    # Vyloučí např. Thanksgiving; počítá i mimořádná historická uzavření.
    try:
        import exchange_calendars as xc
    except ImportError as e:
        raise RuntimeError('Nainstalujte exchange_calendars v Thonny (Tools > Manage packages).') from e
    now = pd.Timestamp(datetime.now(ZoneInfo('America/New_York')))
    end = pd.Timestamp(as_of) if as_of else pd.Timestamp(now.date())
    cal = xc.get_calendar('XNYS', start='1990-01-01', end=end+pd.Timedelta(days=10))
    idx = cal.sessions_in_range(cal.first_session,end)
    if not as_of and len(idx):
        # VIX close je typicky o 15 minut později než cash market close.
        close = cal.session_close(idx[-1]) + pd.Timedelta(minutes=15)
        if now < close:
            idx = idx[:-1]
    return pd.DatetimeIndex(idx).tz_localize(None)

def compute(vix, sessions, window=OKNO, quantile=PERCENTIL, cooldown=ODSTUP, duration=TRVANI):
    if window < 2 or not 0 < quantile < 1 or cooldown < 1 or duration < 1:
        raise ValueError('Neplatné parametry VRI')
    sessions = pd.DatetimeIndex(sessions)
    if not sessions.is_unique or not sessions.is_monotonic_increasing:
        raise ValueError('Kalendář musí být jedinečný a seřazený')
    x = vix.reindex(sessions)
    # Pouze platná předchozí pozorování; aktuální hodnota do prahu nevstupuje.
    q = x.dropna().shift(1).rolling(window, min_periods=window).quantile(quantile).reindex(sessions)
    ready = x.notna() & q.notna()
    above = x.ge(q) & ready
    cross = above.shift(1,fill_value=False) & ready & x.lt(q) & x.lt(x.shift(1))
    d = pd.DataFrame({'VIX':x,'Q95':q,'crossing':cross,'ready':ready},index=sessions)
    last = -10**9
    sig=[]; event=[]; age=[]; active=[]; remaining=[]
    for i, (c, ok) in enumerate(zip(cross,ready)):
        accepted = bool(c and i-last >= cooldown)
        if accepted: last=i
        a = i-last if last>=0 else None
        sig.append(accepted)
        event.append(sessions[last] if last>=0 else pd.NaT)
        age.append(a)
        active.append(int(a is not None and a<duration) if ok else pd.NA)
        remaining.append(max(0,duration-a) if a is not None else 0)
    d['signal']=sig
    d['suppressed']=d.crossing & ~d.signal
    d['last_signal']=event
    d['age_sessions']=pd.array(age,dtype='Int64')
    d['VRI']=pd.array(active,dtype='Int64')
    d['remaining_including_today']=pd.Series(remaining,index=sessions,dtype='Int64').where(ready)
    d['next_session_after_signal']=pd.Series(sessions,index=sessions).shift(-1).where(d.signal)
    return d


def fetch(url):
    with urlopen(Request(url,headers={'User-Agent':'Mozilla/5.0'}),timeout=30) as r:
        return r.read()


def load_online(expected):
    candidates=[]
    key=os.environ.get('FRED_API_KEY','').strip()
    urls=[]
    if key:
        urls.append(('FRED API', 'https://api.stlouisfed.org/fred/series/observations?'+urlencode({'series_id':'VIXCLS','api_key':key,'file_type':'json','observation_start':'1990-01-01','limit':100000}),'api'))
    urls.extend([('FRED VIXCLS','https://fred.stlouisfed.org/graph/fredgraph.csv?id=VIXCLS&cosd=1990-01-01','csv'),('Cboe VIX daily close','https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv','cboe')])
    for name,url,kind in urls:
        try:
            raw=fetch(url)
            if kind=='api':
                rows=json.loads(raw)['observations']; f=pd.DataFrame({'date':[r['date'] for r in rows],'VIXCLS':[r['value'] for r in rows]})
            elif kind=='cboe':
                f=pd.read_csv(BytesIO(raw))[['DATE','CLOSE']].rename(columns={'CLOSE':'VIXCLS'})
            else: f=pd.read_csv(BytesIO(raw))
            s=valid_source(clean(f)).loc[:expected]
            candidates.append((s,name))
            if expected in s.index: return s,name
        except Exception as e: print(name, type(e).__name__)
    if candidates: return max(candidates,key=lambda x:x[0].index[-1])
    raise RuntimeError('Žádný denní zdroj nedostupný; stávající JSON se nemění.')


def payload(d,source):
    valid=d[d.ready]
    if valid.empty: raise ValueError('Nedostatek dat')
    latest=d.iloc[-1]; v=valid.iloc[-1]; usable=bool(latest.ready) and not d.VIX.iloc[-max(TRVANI,ODSTUP)-1:].isna().any()
    return dict(as_of=str(d.index[-1].date()),data_date=str(valid.index[-1].date()),source=source,
                status='OK' if usable else 'UNAVAILABLE', VRI=int(latest.VRI) if usable else None,
                new_signal=bool(latest.signal) if usable else None, VIX=float(v.VIX),threshold=float(v.Q95),
                last_signal=str(latest.last_signal.date()) if pd.notna(latest.last_signal) else None,
                remaining_including_today=int(latest.remaining_including_today) if usable else None,
                window=OKNO,quantile=PERCENTIL,cooldown=ODSTUP,duration=TRVANI)


def main():
    ap=argparse.ArgumentParser();ap.add_argument('--local');ap.add_argument('--as-of');ap.add_argument('--output',default='data/vri.json');a=ap.parse_args()
    if a.as_of and not a.local: ap.error('--as-of jen pro lokální historickou kontrolu')
    idx=market_sessions(a.as_of)
    if a.local:
        p=Path(a.local); f=pd.read_excel(p,sheet_name='Daily, Close') if p.suffix.lower()=='.xlsx' else pd.read_csv(p)
        s,source=valid_source(clean(f)),p.name+' (lokální)'
    else: s,source=load_online(idx[-1])
    d=compute(s,idx); result=payload(d,source)
    # Historický běh nesmí být zaměněn za živý signál.
    if a.as_of: result['historical_as_of']=True
    target=Path(a.output);target.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent,mode='w',encoding='utf-8',delete=False) as f:
        json.dump(result,f,ensure_ascii=False,indent=2);f.write('\n');tmp=f.name
    os.replace(tmp,target); print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
