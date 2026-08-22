"""ui.py — the pages, as module strings: nothing extra to deploy.
Vanilla JS fetching /api/*; no external assets, so it renders inside a Home Assistant
iframe on a network with no internet, and in both light and dark.
"""
from __future__ import annotations

import html

CSS = """
:root{--bg:#fff;--fg:#1b1b1b;--mut:#666;--line:#ddd;--acc:#0b6bcb;--new:#fff4d6;--ok:#1a7f37;--bad:#b42318;--card:#f6f6f6}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--mut:#aaa;--line:#333;--acc:#6cb2ff;--new:#3a3110;--ok:#3fb950;--bad:#f85149;--card:#1c1c1c}}
*{box-sizing:border-box}body{margin:0;font:15px/1.4 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;gap:1rem;align-items:center;padding:.6rem 1rem;border-bottom:1px solid var(--line);flex-wrap:wrap}
header h1{font-size:1.1rem;margin:0}header a{color:var(--acc);text-decoration:none}header .sp{flex:1}
main{padding:1rem}table{border-collapse:collapse;width:100%}th,td{padding:.35rem .5rem;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{cursor:pointer;color:var(--mut);font-weight:600;position:sticky;top:0;background:var(--bg)}tr.new{background:var(--new)}
tr.scan td.band{color:var(--acc)}.mut{color:var(--mut)}.ok{color:var(--ok)}.bad{color:var(--bad)}
.pill{display:inline-block;padding:0 .5em;border:1px solid var(--line);border-radius:1em;font-size:.85em;color:var(--mut)}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.8rem 1rem;margin:.6rem 0}
button,select,input{font:inherit;padding:.3rem .6rem;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}
button.primary{background:var(--acc);color:#fff;border-color:var(--acc)}button:disabled{opacity:.5}
code,pre{font:13px/1.4 ui-monospace,monospace}pre{background:var(--card);padding:.6rem;border-radius:6px;overflow:auto}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:.6rem}
.bar{height:8px;background:var(--line);border-radius:4px;overflow:hidden}.bar i{display:block;height:100%;background:var(--acc)}
svg.spark{width:100%;height:48px}a{color:var(--acc)}
"""

JS_COMMON = """
const $=s=>document.querySelector(s);
const ago=t=>{if(!t)return '—';const s=Math.max(0,Date.now()/1000-t);if(s<90)return Math.round(s)+' s';if(s<5400)return Math.round(s/60)+' min';if(s<172800)return (s/3600).toFixed(1)+' h';return (s/86400).toFixed(1)+' d'};
const mhz=h=>h?(h/1e6).toFixed(3)+' MHz':'—';
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function state(){try{const d=await (await fetch('/api/state')).json();
 $('#st').innerHTML=(d.receiver_ok?'<span class=ok>receiver ok</span>':'<span class=bad>receiver unreachable</span>')+' · '+(d.mqtt_ok?'<span class=ok>mqtt ok</span>':'<span class=bad>mqtt down</span>')+' · '+mhz(d.freq_hz)+(d.scanning?' <b class=bad>SCANNING</b>':'')+(d.restore_failed?' <b class=bad>RESTORE FAILED</b>':'')+' · health '+esc(d.health);
 return d}catch(e){$('#st').innerHTML='<span class=bad>api unreachable</span>';return null}}
"""


def _shell(cfg, title: str, body: str, js: str) -> str:
    return f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>{CSS}</style></head><body>
<header><h1><a href="/">rtl_433 scanner</a></h1><a href="/">Devices</a><a href="/scan">Band scan</a>
<span class=sp></span><span id=st class=mut>…</span></header>
<main>{body}</main><script>{JS_COMMON}{js}</script></body></html>"""


# ------------------------------------------------------------------ devices
DEVICES_BODY = """
<div class=card style="display:flex;gap:1rem;flex-wrap:wrap;align-items:center">
 <label>Heard in <select id=since><option value=86400>24 h</option><option value=3600>1 h</option><option value=604800>7 d</option><option value="">all time</option></select></label>
 <label>Sort <select id=sort><option value=last_seen>last seen</option><option value=packets>packets</option><option value=first_seen>first seen</option><option value=model>model</option></select></label>
 <label><input type=checkbox id=hideadopted> hide adopted (already in HA)</label>
 <span class=mut id=summary></span>
</div>
<table id=t><thead><tr><th>Model</th><th>Id</th><th>Ch</th><th>Label</th><th>Last seen</th><th>First seen</th><th>Packets</th><th>RSSI</th><th>SNR</th><th>Band</th><th>Fields</th></tr></thead><tbody></tbody></table>
<p class=mut>Highlighted rows are new in the last 24 h. “Band” is where the device was <em>last</em> heard — anything not 433.92 came from a scan. Nothing here becomes a Home Assistant entity on its own; open a device to adopt it into your bridge's allowlist.</p>
"""

DEVICES_JS = """
async function load(){const s=$('#since').value,so=$('#sort').value;
 const d=await (await fetch('/api/devices?since='+s+'&sort='+so)).json();const now=d.now;const hide=$('#hideadopted').checked;
 const rows=d.devices.filter(x=>!(hide&&x.adopted));
 $('#summary').textContent=rows.length+' device(s), '+rows.reduce((a,x)=>a+x.packets,0)+' packets';
 $('#t tbody').innerHTML=rows.map(x=>{const nw=now-x.first_seen<86400;const home=!x.freq_hz||Math.abs(x.freq_hz-433920000)<200000;
  return '<tr class="'+(nw?'new ':'')+(home?'':'scan')+'"><td><a href="/device/'+encodeURIComponent(x.key)+'">'+esc(x.model)+'</a></td><td>'+esc(x.dev_id)+'</td><td>'+esc(x.channel)+'</td><td>'+esc(x.label||'')+(x.adopted?' <span class=pill>in HA</span>':'')+'</td><td>'+ago(x.last_seen)+'</td><td>'+ago(x.first_seen)+'</td><td>'+x.packets+'</td><td>'+(x.rssi_avg==null?'—':x.rssi_avg.toFixed(1))+'</td><td>'+(x.snr_avg==null?'—':x.snr_avg.toFixed(1))+'</td><td class=band>'+mhz(x.freq_hz)+'</td><td class=mut>'+esc(x.fields.join(' '))+'</td></tr>'}).join('');}
['since','sort','hideadopted'].forEach(i=>$('#'+i).addEventListener('change',load));
state();load();setInterval(()=>{state();load()},15000);
"""


def page_devices(cfg) -> str:
    return _shell(cfg, "rtl_433 scanner", DEVICES_BODY, DEVICES_JS)


# ------------------------------------------------------------------- device
DEVICE_BODY = """
<h2 id=h>…</h2>
<div class=grid>
 <div class=card id=facts></div>
 <div class=card><h3>Adopt into Home Assistant</h3>
  <p class=mut>This service never creates an entity for a discovered device. Give it a role name here, then copy the line below into the allowlist of whatever rtl_433&nbsp;&rarr;&nbsp;Home Assistant bridge you run, and redeploy that. The entity ids become <code>sensor.&lt;slug&gt;_temperature</code> etc.</p>
  <label>Label / role <input id=label placeholder="e.g. Freezer alarm"></label>
  <label style="display:block;margin-top:.4rem">Note <input id=note style="width:100%" placeholder="where it is, what it is"></label>
  <pre id=line>…</pre>
  <button id=save class=primary>Save</button> <button id=copy>Copy line</button> <label><input type=checkbox id=adopted> marked adopted</label>
  <span id=msg class=mut></span></div>
 <div class=card><h3>Signal</h3><svg class=spark id=spark viewBox="0 0 300 48" preserveAspectRatio=none></svg><div id=sig class=mut></div></div>
 <div class=card><h3>Bands heard on</h3><table id=bands></table></div>
</div>
<h3>Latest fields</h3><table id=fields></table>
<h3>Recent packets</h3><table id=pk><thead><tr><th>When</th><th>Band</th><th>RSSI</th><th>SNR</th><th>Payload</th></tr></thead><tbody></tbody></table>
"""

DEVICE_JS = """
const key=decodeURIComponent(location.pathname.slice('/device/'.length));let dev=null;
function slug(s){return String(s||'').toLowerCase().replace(/[^a-z0-9]+/g,'_').replace(/^_|_$/g,'')}
function line(){const l=$('#label').value.trim();$('#line').textContent=l?('"'+esc(dev.dev_id)+'": {"name": "'+l.replace(/"/g,'')+'"}   -> sensor.'+slug(l)+'_…'):'(give it a label first)'}
async function load(){const r=await fetch('/api/device/'+encodeURIComponent(key));if(!r.ok){$('#h').textContent='unknown device';return}
 dev=await r.json();$('#h').textContent=dev.model+' '+dev.dev_id+(dev.channel?' ch '+dev.channel:'')+(dev.label?' — '+dev.label:'');
 $('#facts').innerHTML='<div>first seen <b>'+ago(dev.first_seen)+' ago</b></div><div>last seen <b>'+ago(dev.last_seen)+' ago</b></div><div>packets <b>'+dev.packets+'</b></div><div>protocol <b>'+esc(dev.protocol??'—')+'</b></div><div>last band <b>'+mhz(dev.freq_hz)+'</b></div><div class=mut>key <code>'+esc(dev.key)+'</code></div>';
 if(!$('#label').dataset.touched){$('#label').value=dev.label||'';$('#note').value=dev.note||'';$('#adopted').checked=!!dev.adopted}line();
 const lp=dev.last_payload||{};$('#fields').innerHTML=Object.keys(lp).map(k=>'<tr><th>'+esc(k)+'</th><td>'+esc(JSON.stringify(lp[k]))+'</td></tr>').join('');
 $('#bands').innerHTML=dev.bands.map(b=>'<tr><td>'+mhz(b.freq_hz)+'</td><td>'+b.packets+' pkt</td><td class=mut>'+ago(b.first_seen)+' → '+ago(b.last_seen)+' ago</td></tr>').join('')||'<tr><td class=mut>no band recorded</td></tr>';
 const rec=dev.recent||[];$('#pk tbody').innerHTML=rec.map(p=>'<tr><td>'+ago(p.ts)+' ago</td><td>'+mhz(p.freq_hz)+'</td><td>'+(p.rssi==null?'—':p.rssi.toFixed(1))+'</td><td>'+(p.snr==null?'—':p.snr.toFixed(1))+'</td><td class=mut><code>'+esc(JSON.stringify(p.payload))+'</code></td></tr>').join('');
 const pts=rec.filter(p=>p.snr!=null).reverse();if(pts.length>1){const mn=Math.min(...pts.map(p=>p.snr)),mx=Math.max(...pts.map(p=>p.snr));const sc=v=>46-(mx>mn?(v-mn)/(mx-mn):0.5)*44;
  $('#spark').innerHTML='<polyline fill=none stroke="var(--acc)" stroke-width=1.5 points="'+pts.map((p,i)=>(i/(pts.length-1)*300).toFixed(1)+','+sc(p.snr).toFixed(1)).join(' ')+'"/>';
  $('#sig').textContent='SNR last '+pts.length+' packets: '+mn.toFixed(1)+' … '+mx.toFixed(1)+' dB · RSSI avg '+(dev.rssi_avg==null?'—':dev.rssi_avg.toFixed(1))+' (min '+(dev.rssi_min??'—')+', max '+(dev.rssi_max??'—')+')'}
 else $('#sig').textContent='no signal stats yet (receiver needs -M level)';}
$('#label').addEventListener('input',()=>{$('#label').dataset.touched=1;line()});$('#note').addEventListener('input',()=>{$('#label').dataset.touched=1});
$('#save').onclick=async()=>{const r=await fetch('/api/device/'+encodeURIComponent(key),{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({label:$('#label').value,note:$('#note').value,adopted:$('#adopted').checked})});$('#msg').textContent=r.ok?'saved':'save failed';delete $('#label').dataset.touched;load()};
$('#copy').onclick=()=>{navigator.clipboard&&navigator.clipboard.writeText($('#line').textContent).then(()=>$('#msg').textContent='copied')};
state();load();setInterval(()=>{state();load()},20000);
"""


def page_device(cfg, key: str) -> str:
    return _shell(cfg, "rtl_433 scanner — " + key, DEVICE_BODY, DEVICE_JS)


# --------------------------------------------------------------------- scan
SCAN_BODY = """
<div class=card>
 <h3>Band scan</h3>
 <p class=mut>There is ONE dongle. A scan retunes it, so every 433 MHz sensor goes quiet and reads <em>unavailable</em> in Home Assistant until the scan ends; <code>binary_sensor.rtl433scan_scanning</code> is what says why. Every scan is time-boxed (max <span id=max>…</span> min) and <b>always restores</b> 433.92 MHz — if the scanner dies mid-scan it restores on restart, and restarting the receiver restores it too.</p>
 <div id=cur></div>
 <div style="display:flex;gap:.6rem;align-items:center;flex-wrap:wrap;margin-top:.5rem">
  <select id=preset></select><button id=start class=primary>Start scan</button><button id=stop>Stop</button><span id=msg class=mut></span>
 </div>
 <div id=presetinfo class=mut style="margin-top:.4rem"></div>
</div>
<div class=card><h3>Receiver now</h3><pre id=rx>…</pre></div>
<h3>Past scans</h3><table id=hist><thead><tr><th>Started</th><th>Preset</th><th>Status</th><th>Duration</th><th>Per band: devices / packets</th></tr></thead><tbody></tbody></table>
<p class=mut>Devices heard during a scan appear in the device table with their band; filter there by “7 d” after a survey.</p>
"""

SCAN_JS = """
let presets=[];
function presetHtml(p){return p.steps.map(s=>mhz(s.freq_hz)+' for '+s.minutes+' min'+(s.sample_rate?' @ '+(s.sample_rate/1e6)+' Msps':'')+(s.protocols&&s.protocols.length?' +decoders '+s.protocols.join(','):'')).join(' → ')}
async function load(){const d=await (await fetch('/api/scan')).json();presets=d.presets;$('#max').textContent=d.max_minutes;
 if(!$('#preset').options.length){$('#preset').innerHTML=presets.map(p=>'<option value="'+esc(p.name)+'">'+esc(p.title||p.name)+'</option>').join('');info()}
 const c=d.current;
 if(c){const left=Math.max(0,c.ends_at-d.now);$('#cur').innerHTML='<b class=bad>Scanning '+esc(c.preset)+'</b> — step '+(c.step+1)+'/'+c.steps+' at '+mhz(c.freq_hz)+', '+Math.round(left/60)+' min '+Math.round(left%60)+' s left<div class=bar><i style="width:'+Math.round(100*(1-left/Math.max(1,(c.ends_at-c.started))))+'%"></i></div>';$('#start').disabled=true;$('#stop').disabled=false}
 else{$('#cur').innerHTML='<span class=ok>idle</span> — receiver at '+mhz(d.freq_hz)+(d.restore_failed?' <b class=bad>RESTORE FAILED — '+esc(d.last_error)+'</b>':'');$('#start').disabled=false;$('#stop').disabled=true}
 $('#hist tbody').innerHTML=d.history.map(h=>{const dur=h.ended?Math.round((h.ended-h.started)/60)+' min':'running';const res=Object.keys(h.results||{}).sort().map(i=>{const r=h.results[i];return mhz(r.freq_hz)+': <b>'+r.devices.length+'</b> / '+r.packets}).join(' · ');
  return '<tr><td>'+new Date(h.started*1000).toLocaleString()+'</td><td>'+esc(h.preset)+'</td><td class="'+(h.status=='done'?'ok':h.status=='restore_failed'?'bad':'mut')+'">'+esc(h.status)+'</td><td>'+dur+'</td><td>'+(res||'—')+'</td></tr>'}).join('')||'<tr><td class=mut colspan=5>no scans yet</td></tr>';}
function info(){const p=presets.find(x=>x.name==$('#preset').value);$('#presetinfo').textContent=p?presetHtml(p):''}
$('#preset').addEventListener('change',info);
$('#start').onclick=async()=>{if(!confirm('Retune the receiver now? The 433 MHz sensors go quiet until the scan ends.'))return;const r=await fetch('/api/scan',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({preset:$('#preset').value})});const j=await r.json();$('#msg').textContent=j.reason;load()};
$('#stop').onclick=async()=>{const r=await fetch('/api/scan',{method:'DELETE'});const j=await r.json();$('#msg').textContent=j.reason;load()};
async function rx(){try{const d=await (await fetch('/api/receiver')).json();$('#rx').textContent=JSON.stringify(d,null,1)}catch(e){$('#rx').textContent='unreachable'}}
state();load();rx();setInterval(()=>{state();load()},5000);setInterval(rx,60000);
"""


def page_scan(cfg) -> str:
    return _shell(cfg, "rtl_433 scanner — band scan", SCAN_BODY, SCAN_JS)
