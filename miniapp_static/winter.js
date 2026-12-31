// The server owns the calendar and reward ledger. One bulb per collected day.
let winterBusy = false;
let winterRequest = 0;

function winterCard() {
  const w = state.winter;
  if (!w?.active) return '';
  const next = w.next ? esc(w.next.name) + ' · ' + w.next.goal : 'Все значки получены!';
  const label = w.claimed ? (w.last_day ? 'Последний подарок открыт' : 'Новый подарок в 00:00 МСК')
    : 'Забрать подарок · +' + w.reward + ' 🍯';
  return `<section class="winter27">
    <div class="w27-info"><small>1–31 ЯНВАРЯ</small>
      <h2>Зимний улей</h2>
      <strong>Огоньки · ${w.lights} / 31</strong>
      <div>${w.next ? 'Следующий значок' : 'Коллекция собрана'}</div>
      <b>${next}</b>
    </div>
    <canvas width="540" height="600" aria-hidden="true"></canvas>
    <button id="w27-gift" ${w.claimed || winterBusy ? 'disabled' : ''}>${label}</button>
  </section>`;
}

function drawWinter(flash = false) {
  const canvas = document.querySelector('.winter27 canvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  ctx.scale(3,3);
  const lights = state.winter.lights;
  function circle(x,y,r,color) {
    ctx.fillStyle = color;
    ctx.beginPath(); ctx.arc(x,y,r,0,Math.PI*2); ctx.fill();
  }
  for (let i=0;i<55;i++) circle((i*71)%180,(i*i*11)%190,0.5+i%3*0.35,'#ebffff99');
  ctx.fillStyle='#956341'; ctx.fillRect(82,160,16,30);
  ctx.fillStyle='#cbeaff'; ctx.beginPath(); ctx.ellipse(90,188,70,6,0,0,Math.PI*2); ctx.fill();
  const bulbs=[];
  for (let i=4;i>=0;i--) {
    const y=54+i*29, r=25+i*14;
    const gradient=ctx.createLinearGradient(90-r,y-20,90+r,y);
    gradient.addColorStop(0,'#2cb491'); gradient.addColorStop(.55,'#087566'); gradient.addColorStop(1,'#064344');
    ctx.fillStyle=gradient;
    ctx.beginPath(); ctx.moveTo(90,y-51);
    ctx.quadraticCurveTo(90+r*.52,y-12,90+r,y);
    for(let k=0;k<5;k++) ctx.quadraticCurveTo(90+r-(k+.5)*r*.4,y+17,90+r-(k+1)*r*.4,y);
    ctx.quadraticCurveTo(90-r*.52,y-12,90,y-51);ctx.fill();
    ctx.strokeStyle='#c7fff4ac'; ctx.lineWidth=2;
    ctx.beginPath();ctx.moveTo(90-r,y);
    for(let k=0;k<5;k++)ctx.quadraticCurveTo(90-r+(k+.5)*r*.4,y+15,90-r+(k+1)*r*.4,y);
    ctx.stroke();
    ctx.beginPath();
    const n=[3,4,6,8,10][i];
    for(let j=0;j<n;j++){
      const t=2*j/(n-1)-1, x=90+t*r*.67, h=y-4-10*t*t;
      ctx.lineTo(x,h); bulbs.push([x,h]);
    }
    ctx.lineWidth=1.2;ctx.strokeStyle='#e3ba69';ctx.stroke();
  }
  ctx.shadowColor='#ffc347';ctx.shadowBlur=30;ctx.fillStyle='#ffe895';ctx.beginPath();
  for(let i=0;i<10;i++){
    const a=i*Math.PI/5-Math.PI/2, r=i%2?6:14;
    ctx.lineTo(90+Math.cos(a)*r,15+Math.sin(a)*r);
  }
  ctx.fill();ctx.shadowBlur=0;
  bulbs.forEach(([x,y],i)=>{
    const rank=(i*13+1)%31;
    if(rank>=lights){circle(x,y,3.8,'#103836');circle(x,y,2.4,'#639888');return;}
    const color=['#ffd053','#ff666b','#74ecff','#ff9ee2'][rank%4];
    ctx.shadowColor=color;ctx.shadowBlur=23;
    circle(x,y,5,color);circle(x,y,4,color);ctx.shadowBlur=0;circle(x-1,y-1,2.3,'#fffad9');
    if(flash && rank===lights-1 && !matchMedia('(prefers-reduced-motion: reduce)').matches){
      const spark=document.createElement('span');
      spark.className='w27-spark';
      spark.style.left=x/1.8+'%';spark.style.top=y/2+'%';
      canvas.parentElement.append(spark);
      spark.onanimationend=()=>spark.remove();
    }
  });
}

function bindWinter(flash) {
  const btn = document.getElementById('w27-gift');
  if (!btn) return;
  const canvas = btn.previousElementSibling;
  const wrap = document.createElement('div');
  wrap.className='w27-tree';
  canvas.replaceWith(wrap);wrap.append(canvas);
  drawWinter(flash);
  btn.onclick=()=>syncWinter(true);
}

async function syncWinter(claim=false) {
  if (!state || winterBusy || !['home','profile'].includes(currentTab)) return;
  const seq=++winterRequest;
  if (claim) {
    winterBusy=true;
    document.getElementById('w27-gift').disabled=true;
  }
  try {
    const d=await api(claim?'/api/winter/claim':'/api/winter',claim?{method:'POST'}:{});
    if(seq!==winterRequest) return;
    const changed=JSON.stringify(d.winter)!==JSON.stringify(state.winter);
    if(!claim && !changed) return;
    const lit = d.winter.lights > (state.winter?.lights || 0);
    state.winter=d.winter; state.wallet=d.wallet;
    if(claim) winterBusy=false;
    if(['home','profile'].includes(currentTab)) render(lit);
    if(d.added){
      notify();
      const badge=d.winter.badges.find(b=>b.goal===d.winter.lights);
      toast('✨ +1 огонёк · +'+d.winter.reward+' 🍯'+(badge?' · '+badge.name:''));
    } else if(claim) toast(d.winter.active?'Сегодня подарок уже открыт':'Событие завершилось');
  } catch(e) {
    if(claim) toast(e.message,true);
  } finally {
    if(claim){
      winterBusy=false;
      const btn=document.getElementById('w27-gift');
      if(btn) btn.disabled=state.winter.claimed;
    }
  }
}
document.addEventListener('visibilitychange',()=>{if(!document.hidden) syncWinter();});
