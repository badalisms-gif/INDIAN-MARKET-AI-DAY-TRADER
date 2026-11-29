import streamlit as st
import subprocess, sys, json, tempfile, pathlib, re
from datetime import datetime
from zoneinfo import ZoneInfo
ROOT=pathlib.Path(__file__).resolve().parent
st.set_page_config(page_title='Indian Market AI Day Trader',layout='wide')
st.title('Indian Market AI Day Trader')
st.caption('Research only • Original day-trader engines • No broker execution')
if 'work' not in st.session_state: st.session_state.work=tempfile.TemporaryDirectory(prefix='daytrader-')
W=pathlib.Path(st.session_state.work.name); (W/'trader').mkdir(exist_ok=True)
now=datetime.now(ZoneInfo('Asia/Kolkata'))
with st.sidebar:
    raw=st.text_input('NSE symbols (comma separated)','RELIANCE,TCS,INFY,SBIN')
    symbols=[x.strip().upper() for x in raw.split(',') if x.strip()]
    symbols=[x if x.endswith(('.NS','.BO')) else x+'.NS' for x in symbols]
    if not symbols or any(not re.fullmatch(r'[A-Z0-9&.\-]{1,25}',x) for x in symbols): st.error('Invalid symbols'); st.stop()
    sym=st.selectbox('Selected stock',symbols)
    day=st.date_input('Research session',now.date())
    clock=st.time_input('As-of time (IST)',now.time().replace(second=0,microsecond=0))
    asof=f'{day} {clock:%H:%M}'
    capital=st.number_input('Capital ₹',min_value=1000,value=200000,step=1000)
    risk=st.number_input('Maximum planned loss ₹',min_value=100,value=1000,step=100)
    cfg=json.loads((ROOT/'trader-budget/config.india.example.json').read_text()); cfg.update(budget=capital,max_loss_per_trade_inr=risk,allow_margin=False,allow_options=False,allow_short=False,paper=True)
    (W/'trader/config.json').write_text(json.dumps(cfg))
    st.warning('Yahoo/NSE feeds may be delayed or blocked. Verify prices with broker.')
def run(script,args,key,timeout=120):
    with st.spinner('Running original engine…'):
        try:
            p=subprocess.run([sys.executable,str(ROOT/script),*map(str,args)],cwd=W,capture_output=True,text=True,timeout=timeout)
            try: result=json.loads(p.stdout)
            except ValueError: result=None
            st.session_state[key]=(p.returncode,result,p.stdout,p.stderr)
        except subprocess.TimeoutExpired: st.session_state[key]=(124,None,'','Timed out; reduce universe or retry later.')
    show(key)
def show(key):
    if key not in st.session_state:return
    rc,obj,out,err=st.session_state[key]
    if rc: st.warning(f'Engine exit code {rc}; inspect output.')
    if isinstance(obj,dict):
        for k in ('hits','items','deals','results'):
            if isinstance(obj.get(k),list) and obj[k]: st.dataframe(obj[k],use_container_width=True)
        st.json(obj,expanded=False)
    elif isinstance(obj,list): st.dataframe(obj,use_container_width=True)
    elif out: st.code(out)
    if err: st.code(err)
    if out: st.download_button('Download result',out,file_name=key+'.txt',key='dl_'+key)
page=st.sidebar.radio('Engine',['F&O Options','Overview','Scanner','News','Entry','Exit plan','Time Machine','Budget & risk','Alerts','Financials','Bulk / block deals'])
if page=='F&O Options':
    from options_engine import render
    render()
elif page=='Overview':
    st.info('Equity intraday research. CE/PE, option premiums and Greeks are not implemented. No live order or background service is enabled.')
    if st.button('Check NSE market clock'): run('trader-alerts/alerts.py',['clock','--market','in','--json'],'clock')
    else: show('clock')
elif page=='Scanner':
    mode=st.radio('Scan mode',['Opening range breakout','Daily setups','NIFTY 500 universe list'])
    if st.button('Run scanner'):
        if mode=='NIFTY 500 universe list': run('trader-scanner/scan.py',['universe','--market','in','--source','nifty500','--json'],'scan')
        else: run('trader-scanner/scan.py',['orb' if mode.startswith('Opening') else 'daily','--market','in','--symbols',','.join(symbols),'--now',asof,'--json','--quiet','--no-write'],'scan',180)
    else: show('scan')
elif page=='News':
    hours=st.slider('Lookback hours',6,168,48)
    if st.button('Fetch news'):run('trader-news/news.py',['--tickers',*symbols,'--market','in','--hours',hours,'--no-sec','--dry-run','--all','--json'],'news')
    else:show('news')
elif page=='Entry':
    if st.button('Check entry'):run('trader-entry/entry.py',['check',sym,'--market','in','--now',asof,'--write','--json'],'entry')
    else:show('entry')
elif page=='Exit plan':
    entry=st.number_input('Entry ₹',min_value=.01,value=100.0); stop=st.number_input('Stop ₹',min_value=.01,value=98.0); target=st.number_input('Target ₹',min_value=.01,value=104.0)
    if st.button('Build plan'):
        if not stop<entry<target:st.error('Long equity plan requires stop < entry < target.')
        else:run('trader-exit/exit.py',['plan','--symbol',sym,'--entry',entry,'--setup','level','--stop',f'price:{stop}','--target',f'price:{target}','--date',day,'--time',clock.strftime('%H:%M'),'--now',asof,'--market','in','--flat-by','15:15','--write','--json'],'plan')
    else:show('plan')
elif page=='Time Machine':
    st.caption('Historical spot simulation, not a calibrated prediction.')
    up=st.file_uploader('Optional Yahoo chart JSON / JSON.GZ',type=['json','gz'])
    if st.button('Run 10,000 simulations'):
        if not (W/'trader/plan.json').exists():st.error('Build an exit plan first.')
        else:
            args=['run','--market','in','--replays','10000','--now',asof,'--until','15:15','--json']
            if up:
                path=W/('chart.json.gz' if up.name.endswith('.gz') else 'chart.json');path.write_bytes(up.getvalue());args+=['--offline',path]
            run('trader-timemachine/timemachine.py',args,'tm')
    else:show('tm')
elif page=='Budget & risk':
    if st.button('Calculate position size'):run('trader-budget/size.py',['--market','in','--now',asof,'--limit','plan','--write','--json'],'budget')
    else:show('budget')
    if st.button('Check risk'):run('trader-risk/check.py',['--market','in','--now',asof,'--no-write','--json'],'risk')
    else:show('risk')
elif page=='Alerts':
    st.caption('Manual refresh only.')
    if st.button('Create alerts from plan'):run('trader-alerts/alerts.py',['add','--from-plan'],'addalert')
    else:show('addalert')
    if st.button('Check alerts'):run('trader-alerts/alerts.py',['check','--no-write'],'alerts')
    else:show('alerts')
elif page=='Financials':
    if st.button('Fetch financials'):run('trader-analyst/facts.py',[sym,'--market','in','--json'],'facts')
    else:show('facts')
elif page=='Bulk / block deals':
    investor=st.text_input('Investor filter (optional)')
    if st.button('Fetch deals'):run('trader-pelosi/ptr.py',['deals','--symbol',sym,'--json']+(['--investor',investor] if investor else []),'deals')
    else:show('deals')
