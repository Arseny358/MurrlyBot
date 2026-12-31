// The server owns the calendar and reward ledger. One bulb per collected day.
let winterLinkPending = globalThis.Telegram?.WebApp?.initDataUnsafe?.start_param === 'winter27'
  || new URLSearchParams(globalThis.location?.search).get('tgWebAppStartParam') === 'winter27';
let winterBusy = false;
let winterRequest = 0;

function winterCard() {
  const w = state.winter;
  if (!w?.active) return '';
  const perfect = w.badges.find(b => b.goal === 31);
  const next = perfect ? esc(perfect.name) : w.next ? esc(w.next.name) + ' · ' + w.next.goal : 'Все значки получены!';
  const label = w.claimed ? (w.last_day ? 'Последний подарок открыт' : 'Новый подарок в 00:00 МСК')
    : 'Забрать подарок · +' + w.reward + ' 🍯';
  return `<section class="winter27">
    <div class="w27-info"><small>1–31 ЯНВАРЯ</small>
      <h2>Зимний улей</h2>
      <strong>Огоньки · ${w.lights} / 31</strong>
      <div>${perfect ? '31 день без пропусков!' : w.next?.goal === 31 ? 'За январь без пропусков' : w.next ? 'Следующий значок' : 'Коллекция собрана'}</div>
      <b${perfect ? ' style="color:#ffdc89"' : ''}>${next}</b>
    </div>
    <canvas width="540" height="600" aria-hidden="true"></canvas>
    <button id="w27-gift" ${w.claimed || winterBusy ? 'disabled' : ''}>${label}</button>
  </section>`;
}

// Transparent back layer: the pine branches hide the kitten as it retreats.
function peekKitten(layer) {
  if (layer.dataset.playing) return;
  layer.dataset.playing = 'yes';
  const ctx = layer.getContext('2d');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const start = performance.now();
  const ink = '#462936', cream = '#fff2c9', gold = '#ffbe37';
  function oval(x,y,rx,ry,c,angle=0,outline=false) {
    ctx.beginPath(); ctx.ellipse(x,y,rx,ry,angle,0,Math.PI*2);
    ctx.fillStyle=c; ctx.fill();
    if(outline){ctx.strokeStyle=ink; ctx.lineWidth=1.6; ctx.stroke();}
  }
  function frame(now) {
    if (!layer.isConnected) return;
    const t = Math.max(0,(now-start)/1000);
    ctx.clearRect(0,0,540,600);
    if(t>=3.3) {delete layer.dataset.playing; return;}
    const rise=Math.min(1,t/.65), retreat=Math.max(0,(t-2.65)/.65);
    const p=reduced?1:1-Math.pow(1-rise,3)+.09*Math.sin(rise*Math.PI)-retreat*retreat;
    const phase=reduced?0:t;
    ctx.save();ctx.scale(3,3);
    ctx.globalAlpha=Math.min(1,p*2);
    ctx.translate(90+55*p,115-57*p+2*Math.sin(phase*5));
    ctx.rotate(.32*p+.05*Math.sin(phase*6));
    // Wings, striped jumper and little tail.
    oval(18,19,10,19,'#acf4ff',.6+.34*Math.sin(phase*26),true);
    oval(19,24,7,13,'#ecffff',1+.2*Math.sin(phase*26),true);
    oval(0,23,17,21,gold,0,true);
    for(const y of [20,32]) oval(0,y,y===20?17:15,4,ink);
    for(const side of [-1,1]){
      ctx.save();ctx.scale(side,1);
      ctx.beginPath();ctx.moveTo(6,-14);ctx.quadraticCurveTo(23,-36,23,-23);
      ctx.lineTo(23,-1);ctx.closePath();ctx.fillStyle=gold;ctx.fill();ctx.strokeStyle=ink;ctx.stroke();
      ctx.fillStyle='#ff9083';ctx.beginPath();ctx.moveTo(12,-13);ctx.lineTo(20,-22);ctx.lineTo(20,-8);ctx.fill();
      ctx.beginPath();ctx.moveTo(4,-16);ctx.quadraticCurveTo(3,-26,9,-30);ctx.stroke();
      oval(9,-30,3,3,gold,0,true);
      ctx.restore();
    }
    oval(0,0,25,20,gold,0,true);
    oval(0,3,22,16,cream);
    for(const side of [-1,1]){
      const x=side*10;
      oval(15*side,7,4,2.4,'#ffa18d');
      const blink=!reduced && (Math.abs(t-1.08)<.08 || (side===1 && Math.abs(t-2)<.18));
      oval(x,1,blink?4:3.5,blink?.8:5,ink);
      if(!blink) oval(x-1,-1,1.35,1.55,'white');
      ctx.beginPath();ctx.moveTo(0,6);ctx.quadraticCurveTo(side*3,11,side*5,6);ctx.stroke();
      for(const y of [4,8]){
        ctx.beginPath();ctx.moveTo(side*20,y);ctx.lineTo(side*28,y+(y-6));ctx.stroke();
      }
    }
    oval(0,5,2,1.45,'#ba5853');
    oval(-12,21,6,5,cream,0,true);
    ctx.translate(13,25);
    ctx.rotate(.55+.55*Math.sin(phase*11));
    oval(0,-6,6,10,cream,0,true);
    oval(0,-7,3,2.6,'#ff968b');
    for(const x of [-3,0,3]) oval(x,-12,1.1,1.3,'#ff968b');
    ctx.restore();
    if(reduced) setTimeout(()=>frame(start+3400),2500);
    else requestAnimationFrame(frame);
  }
  frame(start);
}

function lightBulb(tree,x,y,color,newest) {
  const spot=document.createElement('span');
  spot.className='w27-glow';
  spot.style.left=x/1.8+'%';
  spot.style.top=y/2+'%';
  spot.style.color=color;
  tree.append(spot);
  const delay=newest?0:250+Math.hypot(x-90,200-y)*3;
  const pulse=spot.animate([
    {opacity:0,transform:'scale(.15)'},
    {opacity:1,transform:newest?'scale(1.7)':'scale(.85)',offset:.32},
    {opacity:0,transform:'scale(.35)'}
  ],{duration:newest?1200:720,delay,easing:'ease-out'});
  pulse.onfinish=()=>spot.remove();
  if(!newest) return;
  for(let i=0;i<12;i++){
    const star=document.createElement('span');
    star.className='w27-spark';
    const a=i*Math.PI/6, r=i%2?26:42;
    star.style.left=spot.style.left;
    star.style.top=spot.style.top;
    tree.append(star);
    const burst=star.animate([
      {opacity:0,transform:'scale(.1)'},
      {opacity:1,offset:.24},
      {opacity:0,transform:'translate('+r*Math.cos(a)+'px,'+r*Math.sin(a)+'px) rotate(110deg) scale(.3)'}
    ],{duration:900+100*(i%3),delay:100,easing:'ease-out',fill:'both'});
    burst.onfinish=()=>star.remove();
  }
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
    if(flash && canvas.animate && !matchMedia('(prefers-reduced-motion: reduce)').matches){
      lightBulb(canvas.parentElement,x,y,color,rank===lights-1);
    }
  });
}

function bindWinter(flash) {
  const btn = document.getElementById('w27-gift');
  if (!btn) return;
  const canvas = btn.previousElementSibling;
  const wrap = document.createElement('button');
  wrap.type='button';
  wrap.setAttribute('aria-label','Позвать кото-пчелёнка');
  const kitten = canvas.cloneNode(false);
  kitten.className='w27-kitten';
  wrap.onclick=()=>peekKitten(kitten);
  wrap.className='w27-tree';
  canvas.replaceWith(wrap);wrap.append(canvas);
  drawWinter(flash);
  wrap.prepend(kitten);
  btn.onclick=()=>syncWinter(true);
  if (winterLinkPending) {
    winterLinkPending = false;
    btn.closest('.winter27').scrollIntoView({block:'center'});
  }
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
