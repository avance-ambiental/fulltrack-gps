"""Gera painel.html (Rota Avance fora do Claude) a partir de ../Rota_Facil_Operacao.html.

Troca o banco do claude.ai por chamadas ao servidor (/app/<chave>/api/...) e a sincronização
pelos conectores por POST api/sync (o servidor fala com o SISGR da Avance e da Waste).
Uso: python gerar_painel.py
"""
import os
import sys

AQUI = os.path.dirname(os.path.abspath(__file__))
ORIGEM = os.path.join(AQUI, "..", "Rota_Facil_Operacao.html")

SHIM = r"""<script>
/* Rota Avance fora do Claude: banco no servidor, com atualização a cada poucos segundos */
(()=>{const API='api/';const vivos=new Set();
async function send(m,u,d){const r=await fetch(u,{method:m,headers:{'Content-Type':'application/json'},body:d===undefined?undefined:JSON.stringify(d)});
 if(!r.ok){let msg='HTTP '+r.status;try{msg=(await r.json()).erro||msg}catch(e){}throw Object.assign(new Error(msg),{code:'http_'+r.status})}
 setTimeout(()=>vivos.forEach(f=>f()),150)}
function poll(url,toSnap,cb,err,ms){let last=null,stop=false,t=0,busy=false;
 async function run(){if(stop||busy)return;busy=true;clearTimeout(t);
  try{const r=await fetch(url,{cache:'no-store'});if(!r.ok)throw Object.assign(new Error('HTTP '+r.status),{code:'http_'+r.status});
   const j=await r.json();const k=JSON.stringify(j);if(k!==last){last=k;cb(toSnap(j))}}
  catch(e){if(err)err(Object.assign(e,{code:e.code||'sem_rede'}))}
  busy=false;if(!stop)t=setTimeout(run,document.hidden?ms*3:ms)}
 vivos.add(run);run();return()=>{stop=true;clearTimeout(t);vivos.delete(run)}}
const meta={fromCache:false,hasPendingWrites:false};
function docRef(col,id){const u=API+'doc/'+encodeURIComponent(col)+'/'+encodeURIComponent(id);
 const snap=j=>({exists:!!j.exists,id,data:()=>j.data||undefined,metadata:meta});
 return{id,async get(){return snap(await (await fetch(u,{cache:'no-store'})).json())},
  set:d=>send('PUT',u,d),update:d=>send('PATCH',u,d),delete:()=>send('DELETE',u),
  onSnapshot:(cb,err)=>poll(u,snap,cb,err,col==='gps'?30000:8000)}}
function colRef(col,f){const u=API+'col/'+encodeURIComponent(col)+(f?'?campo='+encodeURIComponent(f[0])+'&valor='+encodeURIComponent(f[1]):'');
 const snap=j=>{const docs=(j.docs||[]).map(x=>({id:x.id,exists:true,data:()=>x.data}));return{docs,size:docs.length,empty:!docs.length,metadata:meta}};
 return{doc:id=>docRef(col,id),where:(c,op,v)=>colRef(col,[c,v]),
  async get(){return snap(await (await fetch(u,{cache:'no-store'})).json())},
  onSnapshot:(cb,err)=>poll(u,snap,cb,err,8000)}}
const db={collection:c=>colRef(c),doc:p=>{const[a,b]=p.split('/');return docRef(a,b)}};
window.claude={use:n=>Promise.resolve(n==='db'?db:null)};
/* faixa de situação do SISGR (aparece só se alguma base precisar ser conectada) */
async function sisgr(){try{const j=await (await fetch(API+'sisgr',{cache:'no-store'})).json();const fx=document.getElementById('rfSisgr');
 const falta=Object.values(j.bases||{}).filter(b=>!b.conectado||b.erro);
 if(!falta.length){fx.hidden=true;return}
 fx.hidden=false;fx.innerHTML='<b>SISGR:</b> '+falta.map(b=>`${b.erro?'a autorização da '+b.nome+' precisa ser refeita':b.nome+' ainda não autorizada'} <a href="${b.conectar.replace(/^\/app\/[^/]+\//,'')}">Conectar ${b.nome}</a>`).join(' · ')}catch(e){}}
addEventListener('DOMContentLoaded',()=>{const fx=document.createElement('div');fx.id='rfSisgr';fx.hidden=true;
 fx.style.cssText='position:sticky;top:0;z-index:50;background:#3b2a06;border-bottom:1px solid #92400e;color:#fde68a;padding:10px 16px;font:500 14px/1.4 Inter,system-ui,sans-serif';
 document.body.prepend(fx);sisgr();setInterval(sisgr,60000)});
})();
</script>
"""

SYNC_NOVO = r"""async function sync(auto){if(syncing)return;syncing=true;const b=$('btnSync');b.disabled=true;
 if(!auto)flash('Sincronizando com o SISGR da Avance e da Waste ('+dia.split('-').reverse().join('/')+')…');let res=[];
 try{const r=await fetch('api/sync?dia='+dia,{method:'POST'});const j=await r.json();res=j.resultado||[{base:'-',ok:false,msg:j.erro||('HTTP '+r.status)}]}
 catch(e){res=[{base:'-',ok:false,msg:'sem conexão com o servidor ('+(e.message||e)+')'}]}
 finally{lastSyncOk=res.length>0&&res.every(r=>r.ok);const hr=new Date().toLocaleTimeString('pt-BR',{hour:'2-digit',minute:'2-digit'});
  const txt=res.map(r=>r.ok?`${r.base}: ${r.rotas} rota(s)${r.novas?' ('+r.novas+' nova(s))':''}`:`${r.base}: ${r.msg}`).join(' · ');
  flash((lastSyncOk?'Sincronizado às '+hr+' · ':'Sincronização com problema às '+hr+' · ')+txt,!lastSyncOk);
  $('btnSync').textContent=lastSyncOk?'Sincronizado '+hr:'Sincronizar SISGR';syncing=false;b.disabled=false}}
async function syncClaude(auto){"""


LEAFLET_HEAD = (
    '<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">\n'
    '<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>\n'
    "<style>\n"
    "#gmapL{position:absolute;inset:0;z-index:1;border-radius:10px;background:#0a1120}\n"
    ".escuro{filter:invert(1) hue-rotate(200deg) brightness(.9) contrast(.9) saturate(.6)}\n"
    ".lmk{background:none;border:0}\n"
    ".lmk-in{position:absolute;transform:translate(-50%,-100%);display:flex;flex-direction:column;align-items:center;gap:3px;cursor:pointer;white-space:nowrap}\n"
    ".lmk-lab{background:#0d1628;color:#e7edf7;border:1.5px solid;border-radius:6px;padding:1px 6px;font:600 11.5px Inter,system-ui,sans-serif}\n"
    ".lmk-dot{width:14px;height:14px;border-radius:50%;border:2px solid #0a1120;margin-bottom:-7px}\n"
    ".lmk-dot.mv{box-shadow:0 0 0 6px rgba(96,165,250,.25)}\n"
    ".leaflet-container{font-family:Inter,system-ui,sans-serif}\n"
    ".maplista[hidden]{display:none}\n"
    "</style>\n"
)

# Mapa GPS do painel com ruas de verdade (OpenStreetMap), focado nos caminhões roteirizados do dia
GMAP_LEAFLET = r"""let LM=null,LC=null,lAuto=false;
function gmapLeaflet(){const el=$('gmap');if(!el.clientWidth)return;
 if(!LM){const d=document.createElement('div');d.id='gmapL';el.querySelector('svg').style.display='none';el.prepend(d);
  LM=L.map(d,{zoomControl:false,attributionControl:true}).setView([-7.13,-34.87],11);
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,referrerPolicy:'origin',className:'escuro',attribution:'&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>'}).addTo(LM);
  L.control.scale({position:'bottomleft',imperial:false}).addTo(LM);
  LC=L.layerGroup().addTo(LM);
  LM.on('dragstart zoomstart',()=>{if(!lAuto)vistaManual=true});
  window.mapaZoom=f=>f<1?LM.zoomIn():LM.zoomOut();
  window.mapaEnquadrar=()=>{vistaManual=false;gmapLeaflet()};
  window.mapaZoomEm=(f,x,y)=>LM.setZoomAround(L.point(x,y),LM.getZoom()+2)}
 LM.invalidateSize();
 const all=Object.values(gps).filter(g=>g.lat!=null&&g.lng!=null&&Math.abs(g.lat)>0.01);const routed=new Set(rotas.map(r=>r.placa));const inR=all.filter(g=>routed.has(g.placa));
 LC.clearLayers();
 const grp=[];all.forEach(g=>{const q=grp.find(v=>Math.hypot(v[0].lat-g.lat,v[0].lng-g.lng)<0.0015);if(q)q.push(g);else grp.push([g])});
 grp.forEach(v=>{v.sort((a,b)=>routed.has(b.placa)-routed.has(a.placa)||a.placa.localeCompare(b.placa));const g=v[0];
  const late=v.some(x=>isLate(vstate(x.placa))),rot=v.some(x=>routed.has(x.placa)),mv=v.some(x=>(x.velocidade_kmh||0)>=3);const c=v.length===1?gpsColor(g.placa):late?'var(--red)':gpsColor(g.placa);
  const lab=plateLabel(g.placa)+(v.length>1?' +'+(v.length-1):'');
  const h=`<div class="lmk-in" style="opacity:${rot?1:.55}"><span class="lmk-lab" style="border-color:${c}">${esc(lab)}</span><span class="lmk-dot${mv?' mv':''}" style="background:${c}"></span></div>`;
  const m=L.marker([g.lat,g.lng],{icon:L.divIcon({className:'lmk',html:h,iconSize:[0,0]}),zIndexOffset:rot?1000:0,title:v.map(x=>plateLabel(x.placa)).join(', ')});
  m.on('click',()=>{if(v.length===1){openVeh(g.placa);return}const ml=$('mapLista');ml.hidden=false;ml.innerHTML='<b>Veículos no mesmo ponto:</b> '+v.map(x=>`<button class="btn sm" data-v="${esc(x.placa)}">${esc(plateLabel(x.placa))}</button>`).join(' ')+' <button class="btn sm" data-fecha="1" aria-label="Fechar">×</button>'});
  LC.addLayer(m)});
 if(!vistaManual&&all.length){let P=inR;
  if(!P.length){/* sem rotas no dia: foca onde há mais caminhões juntos (raio ~60 km) */const viz=a=>all.filter(g=>Math.hypot(g.lat-a.lat,g.lng-a.lng)<0.55);P=all.map(viz).sort((x,y)=>y.length-x.length)[0]}
  lAuto=true;try{if(P.length===1)LM.setView([P[0].lat,P[0].lng],14,{animate:false});else LM.fitBounds(L.latLngBounds(P.map(g=>[g.lat,g.lng])),{padding:[60,50],maxZoom:15,animate:false})}finally{lAuto=false}}
 const old=el.querySelector('.gpsoff');if(old)old.remove();
 if(!all.length){const d=document.createElement('div');d.className='gpsoff';d.style.zIndex=2;d.textContent=gpsMsg||'Aguardando posições do GPS…';el.appendChild(d)}
 $('gpsMapInfo').textContent=(all.length?all.length+' no mapa'+(inR.length?' · '+inR.length+' roteirizados':' · sem rotas no dia'):'sem posições')+(gpsAt?' · '+hhmm(gpsAt):'')}
function drawGmap0(){if(window.L)return gmapLeaflet();"""


def trocar(s: str, velho: str, novo: str, nome: str) -> str:
    if s.count(velho) != 1:
        sys.exit(f"gerar_painel: trecho '{nome}' encontrado {s.count(velho)} vez(es); ajuste o script")
    return s.replace(velho, novo)


def main() -> None:
    s = open(ORIGEM, encoding="utf-8").read()
    s = trocar(s, "async function sync(auto){", SYNC_NOVO, "sync")
    s = trocar(s, "setInterval(()=>{if(lastSyncOk&&dia===hoje())sync(true)},10*60*1000);", "", "intervalo")
    s = trocar(s, "const ONLINE='https://claude.ai/artifact/AC8FbyNKrJJeetdxPSXZCN';", "const ONLINE=location.href;", "ONLINE")
    s = trocar(s, "function drawGmap0(){", GMAP_LEAFLET, "drawGmap0")
    # o zoom/arrasto do mapa antigo (SVG) só vale quando o Leaflet não carregar
    s = trocar(s, "/* zoom e arrastar */\n{const el=$('gmap');", "/* zoom e arrastar */\nif(!window.L){const el=$('gmap');", "zoom")
    # mapas SVG locais não existem no servidor (o Leaflet já traz as ruas)
    s = trocar(s, "carrega('mapa-jp.json',", "if(!window.L)carrega('mapa-jp.json',", "mapa-jp")
    s = trocar(s, "carrega('mapa-ne.json',", "if(!window.L)carrega('mapa-ne.json',", "mapa-ne")
    # a logo vira imagem embutida (o servidor não serve logo-avance.jpg)
    import base64
    with open(os.path.join(AQUI, "..", "logo-avance.jpg"), "rb") as f:
        logo = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
    s = trocar(s, 'src="logo-avance.jpg"', f'src="{logo}"', "logo")
    i = s.find("<script>")
    if i < 0:
        sys.exit("gerar_painel: <script> não encontrado")
    s = s[:i] + SHIM + s[i:]
    pagina = ("<!doctype html>\n<html lang=\"pt-BR\"><head>\n<meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">\n"
              "<meta name=\"robots\" content=\"noindex\">\n" + LEAFLET_HEAD + "</head><body>\n" + s + "\n</body></html>\n")
    open(os.path.join(AQUI, "painel.html"), "w", encoding="utf-8").write(pagina)
    print("painel.html gerado:", len(pagina), "bytes")


if __name__ == "__main__":
    main()
