// EC-Tok 7.3.0 👻 Efectos de ambiente (lives de terror, historias y relatos).
// Se dibujan con WebGL encima de la cámara (la fuente va a pantalla completa, arriba de todo) y suenan con WebAudio.
// Una fuente del navegador no puede ver la imagen de la cámara: los efectos la tapan, la oscurecen o la "ensucian"
// para que parezca que la señal falla. Lo usan efectos.html (la fuente w=fx) y la vista previa de la ventana.
(function () {
  'use strict';
  // Lo mismo que FX_DEFAULTS en ectok_server.py (id, segundos, intensidad, tecla).
  const LIST = [
    {id: 'interferencia', icon: '📺', name: 'Interferencia', desc: 'Franjas de ruido que se recorren, líneas de color y una barra oscura, como cuando la señal se cruza.'},
    {id: 'estatica', icon: '📡', name: 'Estática', desc: 'Nieve de TV casi a pantalla completa, como si se perdiera la señal un instante.'},
    {id: 'distorsion', icon: '🌀', name: 'Distorsión digital', desc: 'La imagen se "rompe": bloques de colores, franjas corridas y saltos, como un video que se traba.'},
    {id: 'oscuridad', icon: '🌑', name: 'Oscuridad', desc: 'Todo se oscurece de golpe 1 a 1.5 s; no es negro total: se alcanza a ver tu silueta, con humo y un parpadeo.'},
    {id: 'parpadeo', icon: '💡', name: 'Luz que falla', desc: 'Como un foco que se está fundiendo: se apaga y regresa a destellos, con su zumbido.'},
    {id: 'apagon', icon: '⬛', name: 'Apagón de TV', desc: 'La imagen se encoge a una línea y a un punto, queda en negro y vuelve a prender con estática.'},
    {id: 'latido', icon: '🫀', name: 'Latido', desc: 'Las orillas laten en rojo oscuro con venas, al ritmo de un corazón. Para el momento de más tensión.'},
    {id: 'nocturna', icon: '📹', name: 'Cámara nocturna', desc: 'Visión nocturna de cámara de seguridad: verde, grano, líneas y letrero «REC». Para contar «lo que grabó la cámara».'},
  ];
  const MODE = Object.fromEntries(LIST.map((x, i) => [x.id, i]));

  // ---------- números al azar repetibles (el dibujo y el sonido usan la misma «semilla») ----------
  function rng(seed) {
    let s = (Math.floor(seed * 1e6) ^ 0x9e3779b9) >>> 0;
    return () => { s = (s + 0x6d2b79f5) >>> 0; let t = s; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
  }
  const sstep = (a, b, x) => { const t = Math.min(1, Math.max(0, (x - a) / (b - a))); return t * t * (3 - 2 * t); };

  // 💡 los tramos del foco que falla: [inicio, fin, apagado(1)/prendido(0)]
  function flickerPattern(seed, dur) {
    const r = rng(seed), out = [];
    let t = 0, dark = true;
    while (t < dur - 0.22) {
      const len = dark ? 0.07 + r() * (t < dur * 0.5 ? 0.30 : 0.18) : 0.03 + r() * 0.10;
      out.push([t, Math.min(t + len, dur - 0.22), dark ? 1 : 0]);
      t += len; dark = !dark;
    }
    out.push([t, dur, 0]);
    return out;
  }
  // Qué tan oscuro (0 a 1) y el destello del foco en el segundo t
  function darkAt(fx, t) {
    const d = fx.dur;
    if (fx.id === 'oscuridad') {
      const on = sstep(0, 0.08, t) * (1 - sstep(d - 0.32, d, t));
      const m = d * 0.55, dip = (t > m && t < m + 0.06) ? 0.42 : (t > m + 0.11 && t < m + 0.15) ? 0.2 : 0;  // un parpadeo a la mitad
      return {k: on * (1 - dip), f: 0};
    }
    if (fx.id === 'parpadeo') {
      const seg = fx.pattern.find(s => t >= s[0] && t < s[1]) || [0, 0, 0];
      const f = !seg[2] && t - seg[0] < 0.035 ? 1 : 0;  // el «jalón» de luz al regresar
      return {k: seg[2] * (1 - sstep(d - 0.2, d, t)), f};
    }
    return {k: 0, f: 0};
  }

  const VS = 'attribute vec2 p;void main(){gl_Position=vec4(p,0.,1.);}';
  const FS = `precision highp float;
uniform vec2 R;uniform float T,P,W,S,M,K,F;
float h11(float p){p=fract(p*.1031);p*=p+33.33;p*=p+p;return fract(p);}
float h21(vec2 p){vec3 q=fract(vec3(p.xyx)*.1031);q+=dot(q,q.yzx+33.33);return fract((q.x+q.y)*q.z);}
float vn(vec2 p){vec2 i=floor(p),f=fract(p);f=f*f*(3.-2.*f);
  return mix(mix(h21(i),h21(i+vec2(1.,0.)),f.x),mix(h21(i+vec2(0.,1.)),h21(i+vec2(1.,1.)),f.x),f.y);}
float fbm(vec2 p){float a=.5,s=0.;for(int i=0;i<5;i++){s+=a*vn(p);p=p*2.03+17.1;a*=.5;}return s;}
float env(float a,float r){return smoothstep(0.,a,P)*(1.-smoothstep(1.-r,1.,P));}
vec4 over(vec4 d,vec3 c,float a){a=clamp(a,0.,1.);float oa=a+d.a*(1.-a);return vec4((c*a+d.rgb*d.a*(1.-a))/max(oa,1e-5),oa);}
void main(){
  vec2 px=gl_FragCoord.xy,uv=px/R;float y=1.-uv.y,asp=R.x/R.y;
  vec2 c=uv-.5;c.x*=asp;float vig=length(c)/length(vec2(.5*asp,.5));
  float u=max(1.,R.y/1080.);
  vec4 o=vec4(0.);int m=int(M+.5);
  if(m==0){ /* 📺 interferencia */
    float e=env(.05,.22),fr=floor(T*30.),jolt=step(.7,h11(fr*1.7+S));
    float lh=max(2.,R.y/400.),row=floor(px.y/lh);
    float bf=vn(vec2(y*5.+S*9.,fr*.21))*.65+vn(vec2(y*21.,fr*.57+S))*.35;
    float th=.74-.17*W-.1*jolt,band=smoothstep(th,th+.05,bf);
    float sw=3.+14.*h21(vec2(row,fr));
    float n=mix(h21(px+fr*13.1),h21(vec2(floor(px.x/sw),row+fr*7.)),.65);
    vec3 bc=vec3(n);float tn=h21(vec2(row*.37,fr));
    bc=mix(bc,bc*vec3(.25,1.,1.),step(.72,tn));bc=mix(bc,bc*vec3(1.,.2,.75),step(.88,tn));
    float rb=exp(-pow((fract(y-T*.85+S)-.5)*6.,2.));
    float snow=h21(px*.73+fr*5.3),scan=.5+.5*sin(px.y*3.14159/lh);
    o=vec4(vec3(snow),(.08+.12*W)*snow);
    o=over(o,vec3(0.),scan*.08*W);
    o=over(o,vec3(0.),rb*(.22+.25*W));
    o=over(o,vec3(1.),rb*.05*h21(px+fr));
    o=over(o,bc,band*(.5+.4*n)*(.5+.45*W));
    float ln=step(.993-.012*W-.02*jolt,h21(vec2(row,fr+3.)));
    o=over(o,mix(vec3(.35,1.,.95),vec3(1.,.3,.7),h21(vec2(row,fr+9.))),ln*.9);
    o.a*=e;
  } else if(m==1){ /* 📡 estática */
    float e=env(.04,.28),fr=floor(T*40.);
    float g=pow(h21(floor(px/(1.5*u))+fr*11.7),1.3);
    float rbn=.72+.28*sin((y*2.3-T*2.2)*6.283);
    vec3 col=vec3(g*rbn)*vec3(.94,1.,1.06)*(.84+.16*sin(px.y*2.1));
    o=vec4(col,(.62+.36*W));
    o=over(o,vec3(0.),smoothstep(.45,1.1,vig)*.55);
    o=over(o,vec3(1.),(1.-smoothstep(0.,.06,P))*.35);
    o.a*=e;
  } else if(m==2){ /* 🌀 distorsión digital */
    float e=env(.03,.15),fr=floor(T*24.);
    float burst=max(step(.36,vn(vec2(T*7.,S*31.))),1.-step(.14,P));
    float bs=floor(mix(10.,42.,h11(fr+S)))*u;
    float rowb=floor(px.y/bs),bw=bs*floor(mix(1.,7.,h21(vec2(rowb,fr))));
    vec2 b=vec2(floor(px.x/bw),rowb);
    float r=h21(b+fr*3.17+S),on=step(1.-(.05+.24*W)*burst,r);
    float pk=h21(b+.71);
    vec3 pc=pk<.34?vec3(0.,.95,.4)*(.45+.55*h21(b+2.)):pk<.6?vec3(1.,0.,.85)*(.45+.55*h21(b+3.)):pk<.82?vec3(h21(b+5.)):vec3(.12,.2,1.);
    pc*=(.7+.3*step(.5,fract(px.y/(2.*u+floor(5.*h21(b+9.))*u))))*(.8+.2*h21(px+fr));
    o=vec4(pc,on*(.7+.2*h21(b+11.)));
    float sr=floor(y*R.y/(bs*.45));
    float sm=step(.968-.05*W*burst,h21(vec2(sr,fr+1.)));
    float sx0=h21(vec2(sr,fr+2.)),sk=h21(vec2(sr,fr+4.));
    vec3 sc=mix(sk<.5?vec3(0.,1.,.55):vec3(1.,.1,.75),vec3(.9),.25*h21(vec2(floor(px.x/(3.*u)),sr)));
    o=over(o,sc,sm*.75*smoothstep(sx0-.02,sx0,uv.x)*(1.-smoothstep(sx0,sx0+.6,uv.x)*.8));
    o=over(o,vec3(h21(px+fr)),.07*W*burst);
    o.a*=e;
  } else if(m==3){ /* 🌑 oscuridad: K = qué tan oscuro (lo calcula darkAt) */
    float sm=fbm(vec2(uv.x*asp,uv.y)*2.6+vec2(T*.09,-T*.13)+S*7.);
    float ed=smoothstep(.2,.95,vig);
    float a=K*(.8+.16*W)+ed*.17*K+(sm-.5)*.14*K;
    vec3 col=vec3(.004,.006,.012)+(h21(px+floor(T*30.)*7.)-.5)*.035;
    o=vec4(col,clamp(a,0.,.985));
  } else if(m==4){ /* 💡 luz que falla: K apagado, F destello */
    float ed=smoothstep(.2,.95,vig);
    o=vec4(vec3(.012,.009,.006)+(h21(px+floor(T*30.)*3.)-.5)*.03,clamp(K*(.86+.1*W)+ed*.1*K,0.,.98));
    o=over(o,vec3(1.,.92,.72),F*.2);
  } else if(m==5){ /* ⬛ apagón de TV */
    float dy=abs(y-.5),dx=abs(uv.x-.5),dd=length(vec2((uv.x-.5)*asp,y-.5));
    if(P<.1){float k=P/.1,h=mix(.5,.003,pow(k,.65));
      float ins=1.-smoothstep(h-.004,h+.002,dy);
      o=vec4(vec3(0.),1.-ins);o=over(o,vec3(1.),ins*k*.9);o=over(o,vec3(.85,.95,1.),exp(-dy/(h+.004)*2.5)*k*.35);
    } else if(P<.17){float k=(P-.1)/.07,w=mix(.5,.0,pow(k,.8));
      float ln=(1.-smoothstep(.001,.005,dy))*(1.-smoothstep(w-.01,w,dx));
      o=vec4(vec3(0.),1.);o=over(o,vec3(1.),max(ln,exp(-dd*55.)*k));
    } else if(P<.8){float k=(P-.17)/.63;
      o=vec4(vec3(0.),1.);o=over(o,vec3(.8,.9,1.),exp(-dd*90.)*(1.-k)*.85);o=over(o,vec3(h21(px+floor(T*30.))),.025);
    } else {float k=(P-.8)/.2;
      if(k<.22){float h=mix(.002,.5,pow(k/.22,2.)),ins=1.-smoothstep(h-.01,h,dy);
        o=vec4(vec3(0.),1.-ins);o=over(o,vec3(1.),ins*.85);}
      else{float q=(k-.22)/.78,n=h21(px+floor(T*40.)*3.);
        o=vec4(vec3(n),(1.-q)*.6);o=over(o,vec3(1.),pow(1.-q,3.)*.45);}
    }
  } else if(m==6){ /* 🫀 latido */
    float e=env(.1,.25),cy=mod(T,1.05);
    float pu=exp(-pow((cy-.08)/.05,2.))+exp(-pow((cy-.29)/.06,2.))*.75;
    float ed=smoothstep(.3,1.,vig);
    float v=fbm(vec2(uv.x*asp,uv.y)*3.8+S*5.),rd=pow(1.-abs(v*2.-1.),9.)*smoothstep(.45,1.05,vig);
    float a=ed*(.32+.42*pu)*(.55+.45*W)+rd*(.5+.3*pu)+pu*.08*W;
    o=vec4(mix(vec3(.42,0.,.03),vec3(.12,0.,.01),rd),clamp(a,0.,.95)*e);
  } else { /* 📹 cámara nocturna */
    float e=env(.03,.06),fr=floor(T*24.),gr=h21(px*.5+fr*9.1);
    o=vec4(vec3(.12,1.,.32)*(.55+.45*gr),.2+.12*W);
    o=over(o,vec3(0.),step(.5,fract(px.y/(3.*u)))*.1);
    o=over(o,vec3(0.,.04,0.),smoothstep(.35,1.05,vig)*.8);
    float ly=fract(T*.21+S),ln=exp(-abs(y-ly)*R.y/(5.*u));
    o=over(o,vec3(.7,1.,.75)*gr,ln*.28);
    float nb=(1.-smoothstep(.0,.008,abs(y-.9-.03*sin(T*2.7))))*h21(px*.7+fr);
    o=over(o,vec3(.8,1.,.8),nb*.35);
    o=over(o,vec3(.85,1.,.85),(1.-smoothstep(0.,.025,P))*.7);
    o.a*=e;
  }
  gl_FragColor=vec4(o.rgb*o.a,o.a);
}`;

  class Player {
    constructor(canvas, osd) {
      this.cv = canvas; this.osd = osd || null; this.cur = null; this.raf = 0; this.ok = false; this.scale = 1;
      const gl = canvas.getContext('webgl', {premultipliedAlpha: true, alpha: true, antialias: false, preserveDrawingBuffer: true});
      if (!gl) return;
      const sh = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s)); return s; };
      try {
        const pr = gl.createProgram(); gl.attachShader(pr, sh(gl.VERTEX_SHADER, VS)); gl.attachShader(pr, sh(gl.FRAGMENT_SHADER, FS)); gl.linkProgram(pr);
        if (!gl.getProgramParameter(pr, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(pr));
        gl.useProgram(pr);
        const b = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
        const loc = gl.getAttribLocation(pr, 'p'); gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
        this.u = Object.fromEntries(['R', 'T', 'P', 'W', 'S', 'M', 'K', 'F'].map(n => [n, gl.getUniformLocation(pr, n)]));
        this.gl = gl; this.ok = true;
      } catch (e) { console.warn('EC-Tok efectos:', e); }
    }
    size() {
      const w = Math.max(2, Math.round(this.cv.clientWidth * this.scale)), h = Math.max(2, Math.round(this.cv.clientHeight * this.scale));
      if (this.cv.width !== w || this.cv.height !== h) { this.cv.width = w; this.cv.height = h; }
    }
    clear() { if (!this.ok) return; this.gl.viewport(0, 0, this.cv.width, this.cv.height); this.gl.clearColor(0, 0, 0, 0); this.gl.clear(this.gl.COLOR_BUFFER_BIT); }
    // fx = {id, seconds, power (0–100), seed}
    play(fx) {
      if (!(fx.id in MODE)) return null;
      const dur = Math.max(0.3, +fx.seconds || 1.4), seed = fx.seed ?? Math.random();
      const cur = {id: fx.id, dur, power: Math.max(0, Math.min(100, fx.power ?? 70)) / 100, seed, t0: performance.now()};
      if (fx.id === 'parpadeo') cur.pattern = flickerPattern(seed, dur);
      this.cur = cur; this.osdShow(cur);
      cancelAnimationFrame(this.raf);
      const tick = now => { if (this.cur !== cur) return; const t = (now - cur.t0) / 1000; if (t >= cur.dur) { this.end(); return; } this.draw(cur, t); this.raf = requestAnimationFrame(tick); };
      this.raf = requestAnimationFrame(tick);
      return cur;
    }
    draw(cur, t) {
      if (!this.ok) return;
      this.size();
      const gl = this.gl, u = this.u, dk = darkAt(cur, t);
      gl.viewport(0, 0, this.cv.width, this.cv.height);
      gl.uniform2f(u.R, this.cv.width, this.cv.height); gl.uniform1f(u.T, t); gl.uniform1f(u.P, Math.min(1, t / cur.dur));
      gl.uniform1f(u.W, cur.power); gl.uniform1f(u.S, cur.seed); gl.uniform1f(u.M, MODE[cur.id]); gl.uniform1f(u.K, dk.k); gl.uniform1f(u.F, dk.f);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      if (this.osd && cur.id === 'nocturna') this.osdTick(t, cur);
    }
    // Para las pruebas: dibujar un efecto en un segundo exacto
    renderAt(id, t, seconds, power, seed = 0.37) {
      const cur = {id, dur: seconds, power: power / 100, seed, t0: 0};
      if (id === 'parpadeo') cur.pattern = flickerPattern(seed, seconds);
      this.cur = null; this.osdShow(cur); this.draw(cur, t);
    }
    end() { cancelAnimationFrame(this.raf); this.cur = null; this.clear(); this.osdShow(null); }
    stop() { if (this.cur) this.end(); }
    osdShow(cur) {
      if (!this.osd) return;
      if (!cur || cur.id !== 'nocturna') { this.osd.hidden = true; this.osd.innerHTML = ''; return; }
      const cam = 'CAM 0' + (1 + Math.floor(cur.seed * 8));
      this.osd.innerHTML = `<span class="tl"><i></i>REC</span><span class="tr">${cam}</span><span class="bl"></span><span class="br">IR ●</span>`;
      this.osd.hidden = false; this.osdTick(0, cur);
    }
    osdTick(t, cur) {
      const d = new Date(), p = n => String(n).padStart(2, '0');
      let hh = d.getHours(), mm = d.getMinutes(), ss = d.getSeconds();
      if (this.night) { const x = 3 * 3600 + Math.floor(cur.seed * 3000) + Math.floor(t); hh = Math.floor(x / 3600); mm = Math.floor(x / 60) % 60; ss = x % 60; }  // EC-Tube: de madrugada (igual que en el video final)
      const bl = this.osd.querySelector('.bl'); if (bl) bl.textContent = `${p(d.getDate())}-${p(d.getMonth() + 1)}-${d.getFullYear()}  ${p(hh)}:${p(mm)}:${p(ss)}`;
      this.osd.classList.toggle('blink', Math.floor(t * 1.6) % 2 === 1);
      this.osd.style.opacity = t > cur.dur - 0.12 ? '0' : '1';
    }
  }

  // ---------- sonido (sintetizado: no hay archivos) ----------
  class Sound {
    constructor() { this.ctx = null; this.nodes = []; this.sink = ''; }
    ensure() {
      if (!this.ctx) {
        const AC = window.AudioContext || window.webkitAudioContext; if (!AC) return null;
        this.ctx = new AC();
        const n = this.ctx.sampleRate * 2, buf = this.ctx.createBuffer(1, n, this.ctx.sampleRate), d = buf.getChannelData(0);
        for (let i = 0; i < n; i++) d[i] = Math.random() * 2 - 1;
        this.noiseBuf = buf;
      }
      if (this.ctx.state === 'suspended') this.ctx.resume().catch(() => {});
      return this.ctx;
    }
    setSink(id) { if (id === this.sink) return; this.sink = id; const c = this.ensure(); if (c && c.setSinkId) c.setSinkId(id || '').catch(() => {}); }
    stop() { const c = this.ctx; if (!c) return; for (const n of this.nodes) { try { n.stop(c.currentTime + 0.05); } catch (_) {} } this.nodes = []; }
    // fx = {id, seconds, power, seed, pattern?}; vol 0–100
    play(fx, vol) {
      const c = this.ensure(); if (!c || !(vol > 0)) return;
      this.stop();
      const t0 = c.currentTime + 0.02, d = Math.max(0.3, +fx.seconds || 1.4), r = rng((fx.seed ?? 0.5) + 0.123);
      const master = c.createGain(); master.gain.value = Math.min(1, vol / 100) * 0.9; master.connect(c.destination);
      const keep = n => { this.nodes.push(n); return n; };
      const noise = (at, len) => { const s = keep(c.createBufferSource()); s.buffer = this.noiseBuf; s.loop = true; s.start(at, r() * 1.5); s.stop(at + len); return s; };
      const osc = (type, f, at, len) => { const o = keep(c.createOscillator()); o.type = type; o.frequency.value = f; o.start(at); o.stop(at + len); return o; };
      const gain = (v, to) => { const g = c.createGain(); g.gain.value = v; g.connect(to || master); return g; };
      const filt = (type, f, q, to) => { const b = c.createBiquadFilter(); b.type = type; b.frequency.value = f; b.Q.value = q || 0.7; b.connect(to); return b; };
      const fade = (g, at, len, peak, a = 0.02, rel = 0.12) => { g.gain.setValueAtTime(0, at); g.gain.linearRampToValueAtTime(peak, at + a); g.gain.setValueAtTime(peak, Math.max(at + a, at + len - rel)); g.gain.linearRampToValueAtTime(0, at + len); };
      const thump = (at, f0, f1, len, v) => { const g = gain(0); const o = osc('sine', f0, at, len + 0.05); o.frequency.setValueAtTime(f0, at); o.frequency.exponentialRampToValueAtTime(f1, at + len); o.connect(g); g.gain.setValueAtTime(0, at); g.gain.linearRampToValueAtTime(v, at + 0.008); g.gain.exponentialRampToValueAtTime(0.001, at + len); };
      const id = fx.id;
      if (id === 'interferencia') {
        const g = gain(0), bp = filt('bandpass', 1700, 0.6, g); noise(t0, d).connect(bp);
        for (let t = 0; t < d; t += 0.033) g.gain.setValueAtTime(r() < 0.35 ? 0.05 : 0.18 + r() * 0.35, t0 + t);
        g.gain.setValueAtTime(0, t0 + d);
        const hum = gain(0), lp = filt('lowpass', 900, 0.7, hum); osc('sawtooth', 60, t0, d).connect(lp); fade(hum, t0, d, 0.12);
      } else if (id === 'estatica') {
        const g = gain(0), hp = filt('highpass', 450, 0.7, g); noise(t0, d).connect(hp); fade(g, t0, d, 0.42, 0.01, 0.2);
      } else if (id === 'distorsion') {
        const g = gain(0), o = osc('square', 400, t0, d); o.connect(g);
        const ng = gain(0), bp = filt('bandpass', 3000, 1.2, ng); noise(t0, d).connect(bp);
        for (let t = 0; t < d;) { const len = 0.03 + r() * 0.08, on = r() < 0.7; o.frequency.setValueAtTime(150 + r() * 1800, t0 + t); g.gain.setValueAtTime(on ? 0.07 : 0, t0 + t); ng.gain.setValueAtTime(on && r() < 0.5 ? 0.22 : 0, t0 + t); t += len; }
        g.gain.setValueAtTime(0, t0 + d); ng.gain.setValueAtTime(0, t0 + d);
      } else if (id === 'oscuridad') {
        thump(t0, 75, 28, 0.9, 0.85);
        const sub = gain(0); osc('sine', 38, t0, d).connect(sub); osc('sine', 41.5, t0, d).connect(sub); fade(sub, t0, d, 0.35, 0.05, 0.3);
        const wg = gain(0), lp = filt('lowpass', 380, 0.9, wg); noise(t0, d).connect(lp); fade(wg, t0, d, 0.3, d * 0.6, 0.3);
        lp.frequency.setValueAtTime(200, t0); lp.frequency.linearRampToValueAtTime(700, t0 + d * 0.8);
      } else if (id === 'parpadeo') {
        const g = gain(0), bp = filt('bandpass', 420, 2, g); osc('sawtooth', 100, t0, d).connect(bp); osc('sawtooth', 120.5, t0, d).connect(bp);
        const ck = gain(0), hp = filt('highpass', 2500, 0.7, ck); noise(t0, d).connect(hp);
        for (const [a, , dark] of (fx.pattern || flickerPattern(fx.seed ?? 0.5, d))) {
          g.gain.setValueAtTime(dark ? 0.02 : 0.3, t0 + a);
          ck.gain.setValueAtTime(0.5, t0 + a); ck.gain.setValueAtTime(0, t0 + a + 0.012);
        }
        g.gain.linearRampToValueAtTime(0, t0 + d);
      } else if (id === 'apagon') {
        const g = gain(0), o = osc('sine', 1400, t0, d * 0.17 + 0.05); o.frequency.setValueAtTime(1400, t0); o.frequency.exponentialRampToValueAtTime(60, t0 + d * 0.17); o.connect(g); fade(g, t0, d * 0.17, 0.25, 0.005, 0.03);
        thump(t0 + d * 0.17, 90, 35, 0.35, 0.6);
        const on = gain(0), hp = filt('highpass', 600, 0.7, on); noise(t0 + d * 0.8, d * 0.2).connect(hp); fade(on, t0 + d * 0.8, d * 0.2, 0.38, 0.01, d * 0.15);
        const wh = gain(0); osc('sine', 9000, t0 + d * 0.8, d * 0.2).connect(wh); fade(wh, t0 + d * 0.8, d * 0.2, 0.03, 0.01, 0.1);
      } else if (id === 'latido') {
        for (let t = 0; t < d - 0.2; t += 1.05) { thump(t0 + t + 0.06, 95, 42, 0.16, 0.95); thump(t0 + t + 0.27, 85, 40, 0.18, 0.7); }
      } else if (id === 'nocturna') {
        const g = gain(0), lp = filt('lowpass', 2800, 0.7, g); noise(t0, d).connect(lp); fade(g, t0, d, 0.06, 0.05, 0.1);
        const ck = gain(0), hp = filt('highpass', 2000, 0.7, ck); noise(t0, 0.03).connect(hp); ck.gain.setValueAtTime(0.5, t0); ck.gain.linearRampToValueAtTime(0, t0 + 0.03);
      }
    }
  }

  window.ECFX = {LIST, Player, Sound, flickerPattern};
})();
