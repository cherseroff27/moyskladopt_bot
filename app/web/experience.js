/* Presentation only. No API calls, customer data or business state. */
'use strict';
window.EVisual = (() => {
  const ns = 'http://www.w3.org/2000/svg';
  const gs = () => window.gsap;
  const preference = 'ecz-cabinet-effects';
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
  let effects = true, toastTimer = null, activeToken = null, lastRing = null, lastFill = '0%', particles = [];
  try { effects = localStorage.getItem(preference) !== 'off'; } catch {}
  const motion = () => effects && !reduced.matches;
  function icon(name) {
    const data = window.ECZLucide?.[name];
    if (!Array.isArray(data)) return null;
    const svg = document.createElementNS(ns,'svg');
    for (const [k,v] of Object.entries({viewBox:'0 0 24 24',width:'24',height:'24',
      fill:'none',stroke:'currentColor','stroke-width':'1.8','stroke-linecap':'round',
      'stroke-linejoin':'round','aria-hidden':'true',focusable:'false'})) svg.setAttribute(k,v);
    for (const [tag,attrs] of data) {
      const element = document.createElementNS(ns,tag);
      for (const [key,value] of Object.entries(attrs)) element.setAttribute(key,value);
      svg.append(element);
    }
    return svg;
  }
  function iconInto(element, name) {
    const svg = icon(name);
    if (svg && element) element.replaceChildren(svg);
  }
  function renderIcons(root = document) {
    root.querySelectorAll('[data-icon]').forEach(element => iconInto(element,element.dataset.icon));
  }
  function animate(nodes, from, to) {
    if (!motion() || !gs() || !nodes) return;
    try { gs().fromTo(nodes,from,{overwrite:'auto', ...to}); } catch { /* motion never controls business actions */ }
  }
  function reveal(root) {
    if (!root || !motion() || root.hidden) return;
    const nodes = [...root.querySelectorAll(':scope > .heading, :scope > .overview-hero, :scope > .overview-info-grid, :scope > .classification-summary, :scope > .modules-grid, :scope > .supply-tabs, :scope > .filter-panel, :scope > .login-body')];
    if (nodes.length) animate(nodes,{opacity:.43,y:11},{opacity:1,y:0,duration:.38,stagger:.045,ease:'power2.out',clearProps:'opacity,transform'});
  }
  function listEntrance(root) {
    if (!root || !motion()) return;
    const rows = [...root.children].slice(0,12);
    if (rows.length) animate(rows,{opacity:.5,y:8},{opacity:1,y:0,duration:.28,stagger:.023,ease:'power2.out',clearProps:'opacity,transform'});
  }
  // Animate only the decorative icon, never the basket/card hit area or selection rectangle.
  function basketPulse(button, selected, source) {
    if (!button || !motion()) return;
    const badge = button.querySelector('.basket-icon');
    if (badge) animate(badge,{scale:selected?.79:1.13,rotate:selected?-10:5},
      {scale:1,rotate:0,duration:.42,ease:'back.out(2.1)',clearProps:'transform'});
    const mouth=button.querySelector('.crate-mouth')||badge;
    const load=button.querySelector('.crate-load');
    if(selected&&load) animate(load,{opacity:.2,y:-25,rotation:-8},{opacity:1,y:-11,rotation:-2,duration:.38,ease:'back.out(1.7)',clearProps:'opacity,transform'});
    if (!selected || !source || !gs() || !mouth) return;
    if (activeToken) { gs().killTweensOf(activeToken); activeToken.remove(); activeToken = null; }
    const a=source.getBoundingClientRect(), b=mouth.getBoundingClientRect();
    if (a.width <= 0 || b.width <= 0 || b.top < 0 || b.bottom > innerHeight || a.bottom < 0 || a.top > innerHeight) return;
    const token=document.createElement('span');
    token.className='flight-token'; token.setAttribute('aria-hidden','true');
    if(source.tagName==='IMG'&&source.complete&&source.naturalWidth){
      const miniature=document.createElement('img');miniature.src=source.currentSrc||source.src;
      miniature.alt='';token.append(miniature);
    }else{
      const glyph=icon('PackageCheck'); if (glyph) token.append(glyph); else token.textContent='✓';
    }
    token.style.left=(a.left+a.width/2-19)+'px'; token.style.top=(a.top+a.height/2-19)+'px';
    document.body.append(token); activeToken=token;
    try { gs().fromTo(token,{scale:.7,opacity:.8},{x:b.left+b.width/2-a.left-a.width/2,
      y:b.top+b.height/2-a.top-a.height/2,scale:.4,opacity:0,duration:.43,ease:'power3.in',
      onComplete:()=>{token.remove();if(activeToken===token) activeToken=null;}}); } catch { token.remove(); activeToken=null; }
  }
  function conveyor(product,belt,follow) {
    if(!product) return;
    if(follow&&window.matchMedia('(max-width:870px)').matches) {
      const box=product.getBoundingClientRect();
      if(box.top<85||box.bottom>innerHeight-115)
        product.scrollIntoView({block:'center',behavior:motion()?'smooth':'instant'});
    }
    if(!motion()) return;
    if(belt) animate(belt,{backgroundPositionX:'-28px'},{backgroundPositionX:'0px',duration:.46,ease:'power3.out',clearProps:'backgroundPosition'});
    animate([...product.children],{x:-18,opacity:.35},{x:0,opacity:1,duration:.32,stagger:.045,ease:'power3.out',clearProps:'transform,opacity'});
  }
  function alignQueue(area,card) {
    if(!area||!card||!area.getBoundingClientRect||!area.scrollTo) return;
    const a=area.getBoundingClientRect(),b=card.getBoundingClientRect();
    const delta=b.left<a.left?b.left-a.left-7:b.right>a.right?b.right-a.right+7:0;
    if(delta) area.scrollTo({left:area.scrollLeft+delta,behavior:motion()?'smooth':'instant'});
  }
  function clearParticles() {
    for(const particle of particles){gs()?.killTweensOf(particle);particle.remove();}
    particles=[];
  }
  function stationCombo(panel,count,milestone) {
    if(!panel||!motion()||!gs()) return;
    animate(panel.querySelector('.combo-main'),{scale:.91},{scale:1,duration:.38,ease:'back.out(2.4)',clearProps:'transform'});
    if(!milestone) return;
    const area=panel.querySelector('.class-particles');
    if(!area)return;
    clearParticles();
    const colours=['#ffb858','#c2f35d','#5be6d5','#f6aadc'];
    for(let i=0;i<16;i++){
      const particle=document.createElement('i'), angle=i*Math.PI/8, distance=35+(i%4)*13;
      particle.style.backgroundColor=colours[i%colours.length];
      area.append(particle);particles.push(particle);
      try {gs().fromTo(particle,{x:0,y:0,opacity:1,scale:.7},{x:Math.cos(angle)*distance,
        y:Math.sin(angle)*distance,rotation:90+i*37,opacity:0,scale:.35,duration:.54+i%3*.06,
        ease:'power2.out',onComplete:()=>{particle.remove();particles=particles.filter(p=>p!==particle);}});}
      catch{particle.remove();particles=particles.filter(p=>p!==particle);}
    }
  }
  function ring(element, progress) {
    if (!element) return;
    // Exact server-derived ratio; no invented points. Animate only the visual fill.
    const value = Number.isFinite(progress) ? Math.min(1,Math.max(0,progress)) : 0;
    lastRing=element; lastFill=value*100+'%';
    if (motion() && gs()) {
      try { gs().to(element,{'--ring-fill':value*100+'%',duration:.66,ease:'power3.out',overwrite:true}); return; } catch {}
    }
    element.style.setProperty('--ring-fill',value*100+'%');
  }
  function confirmed(text, celebrated) {
    const toast=document.getElementById('class-feedback');
    if (!toast) return;
    clearTimeout(toastTimer);
    toast.hidden=false;
    toast.querySelector('.feedback-title').textContent=text;
    const burst=toast.querySelector('.feedback-burst');
    burst.hidden=!celebrated || !motion();
    toast.classList.remove('animate__animated','animate__fadeInUp');
    if (motion()) {
      // Trigger Animate.css only after a successful server response; reduced-motion stays quiet.
      void toast.offsetWidth;
      toast.classList.add('animate__animated','animate__fadeInUp');
      if (!burst.hidden && gs()) animate(burst.children,{opacity:0,scale:.25,y:10},
        {opacity:1,scale:1,y:0,duration:.3,stagger:.045,ease:'back.out(2)',clearProps:'opacity,transform'});
    }
    toastTimer=setTimeout(()=>{toast.hidden=true;},2300);
  }
  function syncMotion() {
    document.documentElement.dataset.reduceMotion = motion() ? 'false' : 'true';
    const button=document.getElementById('class-effects');
    if (button) {
      button.setAttribute('aria-pressed',String(motion()));
      button.querySelector('.effects-label').textContent=motion()?'Эффекты включены':'Эффекты выключены';
      button.disabled=reduced.matches;
      button.title=reduced.matches?'Анимация ограничена системной настройкой':'Включить или выключить анимации кабинета';
    }
    if (!motion()) clearParticles();
    if (!motion() && activeToken) { gs()?.killTweensOf(activeToken); activeToken.remove(); activeToken=null; }
    if (!motion() && lastRing) { gs()?.killTweensOf(lastRing); lastRing.style.setProperty('--ring-fill',lastFill); }
  }
  const button=document.getElementById('class-effects');
  button?.addEventListener('click',()=>{
    effects=!effects;
    try {localStorage.setItem(preference,effects?'on':'off');}catch{}
    syncMotion();
  });
  reduced.addEventListener?.('change',syncMotion);
  syncMotion(); renderIcons();
  return {icon,iconInto,renderIcons,reveal,listEntrance,basketPulse,conveyor,alignQueue,stationCombo,ring,confirmed,motion};
})();
