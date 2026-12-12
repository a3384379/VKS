(()=>{var R={width:360,height:280};function P(r,e=R,t={width:innerWidth,height:innerHeight}){let n=t.top??0,a=Math.max(1,t.width-16),l=Math.max(1,t.height-n-16),i=Math.min(Math.max(Math.min(e.width,a),r.width),a),d=Math.min(Math.max(Math.min(e.height,l),r.height),l);return{width:i,height:d,left:Math.max(8,Math.min(t.width-i-8,r.left)),top:Math.max(n+8,Math.min(t.height-d-8,r.top))}}function $(r,{node:e,handle:t,direction:n,onCommit:a,onEnd:l,minimum:i=R,topInset:d=0,shieldParent:s=e.ownerDocument.body,shieldClass:p="assistant-drag-shield",activeClass:c="resizing",threshold:T=3}){if(r.button!==0||!r.isPrimary)return()=>{};let h=e.getBoundingClientRect(),v=r.pointerId,W=e.style.translate,m={left:h.left,top:h.top,width:h.width,height:h.height},f=!1,y=0,w=!1,x=e.ownerDocument.createElement("div");x.className=p,x.setAttribute("aria-hidden","true"),s.append(x);let M=()=>{Object.assign(e.style,{left:m.left+"px",top:m.top+"px",right:"auto",bottom:"auto"}),n!=="move"&&(e.style.width=m.width+"px",e.style.height=m.height+"px")},E=()=>{y=0,n==="move"?e.style.translate=`${m.left-h.left}px ${m.top-h.top}px`:M()},o=b=>{if(b.pointerId!==v||w)return;let S=b.clientX-r.clientX,A=b.clientY-r.clientY;if(!f&&Math.hypot(S,A)<T)return;b.preventDefault(),f||(f=!0,e.classList.add(c));let F={width:innerWidth,height:innerHeight,top:d};if(n==="move")m=P({left:h.left+S,top:h.top+A,width:h.width,height:h.height},i,F);else{let z=Math.min(i.width,Math.max(1,innerWidth-16)),O=Math.min(i.height,Math.max(1,innerHeight-d-16)),V=h.left,_=h.top,C=h.right,I=h.bottom;n.includes("w")&&(V=Math.max(8,Math.min(C-z,h.left+S))),n.includes("e")&&(C=Math.min(innerWidth-8,Math.max(V+z,h.right+S))),n.includes("n")&&(_=Math.max(d+8,Math.min(I-O,h.top+A))),n.includes("s")&&(I=Math.min(innerHeight-8,Math.max(_+O,h.bottom+A))),m=P({left:V,top:_,width:C-V,height:I-_},i,F)}y||(y=requestAnimationFrame(E))},k=()=>{window.removeEventListener("pointermove",o,!0),window.removeEventListener("pointerup",g,!0),window.removeEventListener("pointercancel",g,!0),window.removeEventListener("blur",g),t.removeEventListener("lostpointercapture",g),y&&cancelAnimationFrame(y),x.remove(),n==="move"&&f&&(e.style.translate=W),e.classList.remove(c)},u=()=>{try{t.hasPointerCapture(v)&&t.releasePointerCapture(v)}catch{}},g=b=>{w||"pointerId"in b&&b.pointerId!==v||(w=!0,k(),f&&(M(),a(m)),l?.(f),u())};try{t.setPointerCapture(v)}catch{}return window.addEventListener("pointermove",o,{capture:!0,passive:!1}),window.addEventListener("pointerup",g,!0),window.addEventListener("pointercancel",g,!0),window.addEventListener("blur",g),t.addEventListener("lostpointercapture",g),()=>{w||(w=!0,k(),u(),l?.(!1))}}var q=/audio|realtime|embedding|rerank|whisper|(?:^|[-_/])tts(?:$|[-_/])|dall-e|moderation|transcrib|(?:^|[-_/])image(?:$|[-_/])|(?:^|[-_/])sora(?:$|[-_/])|^gpt-live|^text-search|^code-search/i,K=/-(?:20\d{2}-\d{2}-\d{2}|(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))$/,J=new Set(["chatgpt-4o-latest","gpt-4o","gpt-4o-mini","gpt-4.1","gpt-4.1-mini","gpt-4.1-nano","gpt-4","gpt-4-completions","gpt-4-32k","gpt-4-turbo","gpt-4-turbo-preview","gpt-4-turbo-completions","gpt-4-turbo-preview-completions","gpt-4-0125-preview","gpt-4-1106-preview","gpt-4-vision-preview","gpt-3.5-turbo","gpt-3.5-turbo-completions","gpt-3.5-turbo-16k","gpt-5","gpt-5-mini","o1","o1-pro","o3-pro"]);function N(r,e){return/^https:\/\/api\.openai\.com(?::443)?(?:\/|$)/i.test(e.trim())?q.test(r)?"\u4E0D\u5C5E\u4E8E\u6587\u672C\u56DE\u7B54\u6A21\u578B":J.has(r.toLowerCase().replace(K,""))?"\u5B98\u65B9\u5DF2\u5F03\u7528\u6216\u505C\u7528":"":""}function D(r,e){return r.filter(({id:t})=>!N(t,e))}function U(r){return r.match(/gpt|claude|gemini|qwen|deepseek|^o\d/i)?.[0].replace(/^o\d$/,"reasoning").toLowerCase()||"other"}function L(r){return r.replace(K,"").match(/\d+(?:\.\d+)?/)?.[0].split(".").map(Number)||[]}function G(r,e){let t=L(r.id),n=L(e.id);return(n[0]||0)-(t[0]||0)||(n[1]||0)-(t[1]||0)||r.id.localeCompare(e.id,void 0,{numeric:!0})}function j(r,e=6,t){let n=new Map;for(let s of r){if(q.test(s.id))continue;let p=s.id.replace(K,""),c=n.get(p);(!c||s.id===p||c.id!==p&&s.id>c.id)&&n.set(p,s)}let a=new Map;for(let s of n.values()){let p=U(s.id);a.set(p,[...a.get(p)||[],s])}let l=t==="openai"?"gpt":t==="deepseek"?"deepseek":t==="qwen"?"qwen":"",i=(l&&a.has(l)?[a.get(l)]:[...a.values()]).map(s=>{s.sort(G);let p=[...new Set(s.map(c=>L(c.id).join(".")).filter(Boolean))].slice(0,2);return s.filter(c=>!L(c.id).length||p.includes(L(c.id).join(".")))}),d=[];for(;d.length<e&&i.some(s=>s.length);)for(let s of i)s.length&&d.length<e&&d.push(s.shift());return d}var H=class{constructor(e,t,n){this.key=e;this.changed=t;this.failed=n;window.addEventListener("pagehide",this.ownerLeaving)}key;changed;failed;window=null;prototypeMount=null;documentMount=null;returning=new Set;watch=0;abandoned=!1;opening=null;stopStyleSync;epoch=0;disposed=!1;ownerLeaving=()=>this.disconnect();beforeReturn(e){return this.returning.add(e),()=>{this.returning.delete(e)}}get storageKey(){return typeof this.key=="function"?this.key():this.key}open(){if(this.disposed||this.abandoned)return Promise.resolve(!1);if(this.window&&!this.window.closed)return this.window.focus(),Promise.resolve(!0);if(this.opening)return this.opening;let e=this.openWindow(this.epoch);return this.opening=e,e.then(()=>{this.opening===e&&(this.opening=null)},()=>{this.opening===e&&(this.opening=null)}),e}async openWindow(e){let t={width:580,height:800,left:screenX+80,top:screenY+60};try{let o=JSON.parse(localStorage.getItem(this.storageKey)||"null");o&&Object.values(o).every(Number.isFinite)&&(t={...t,...o})}catch{}let n=Math.max(360,Math.round(t.width)),a=Math.max(320,Math.round(t.height)),l=window.documentPictureInPicture,i=null,d=!1;if(l?.requestWindow)try{i=await l.requestWindow({width:n,height:a}),d=!0}catch{}if(e!==this.epoch||this.disposed||this.abandoned)return i?.close(),!1;if(i||(i=window.open("about:blank","vks-assistant-"+crypto.randomUUID(),`popup,width=${n},height=${a},left=${Math.round(t.left)},top=${Math.round(t.top)}`)),!i)return this.failed("\u6D4F\u89C8\u5668\u672A\u5141\u8BB8\u6253\u5F00\u72EC\u7ACB\u7A97\u53E3\uFF0C\u8BF7\u5141\u8BB8\u672C\u9875\u5F39\u7A97\u540E\u91CD\u8BD5\u3002"),!1;if(i.closed)return!1;this.window=i,i.VKSAssistantOwner=window;let s=i.document;s.open(),s.write(`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="connect-src 'none';object-src 'none';base-uri 'none'"><title>AI \u52A9\u624B \xB7 \u72EC\u7ACB\u7A97\u53E3</title></head><body></body></html>`),s.close(),s.documentElement.dataset.vksWindowMode=d?"compact":"standard";let p=new WeakSet,c=o=>{if(p.has(o))return;if(p.add(o),o instanceof HTMLLinkElement&&o.sheet)try{let u=s.createElement("style");u.dataset.vksStylesheet=o.href,u.textContent=Array.from(o.sheet.cssRules,g=>g.cssText).join(`
`).replace(/url\(\s*(["']?)([^)"']+)\1\s*\)/gi,(g,b,S)=>/^(data:|blob:|#)/i.test(S.trim())?g:`url(${JSON.stringify(new URL(S.trim(),o.href).href)})`),s.head.append(u);return}catch{}let k=o.cloneNode(!0);o instanceof HTMLLinkElement&&(k.href=o.href),s.head.append(k)},T='style,link[rel="stylesheet"]';document.head.querySelectorAll(T).forEach(c);let h=new AbortController,v=new MutationObserver(o=>{for(let k of o)for(let u of k.addedNodes)!(u instanceof Element)||!u.matches(T)||(u instanceof HTMLLinkElement&&!u.sheet?u.addEventListener("load",()=>c(u),{once:!0,signal:h.signal}):c(u))});v.observe(document.head,{childList:!0});let W=()=>{v.disconnect(),h.abort()};this.stopStyleSync=W;let m=s.createElement("style");m.textContent="html,body{margin:0;width:100%;height:100%;overflow:hidden}body{font-family:system-ui;background:white;color:#233d32}.vks-detached-bar{height:40px;box-sizing:border-box;display:flex;align-items:center;gap:12px;padding:5px 12px;border-bottom:1px solid #dce6df;background:#f5f9f6;font-size:12px}.vks-detached-bar button{margin-left:auto;padding:4px 10px;border:1px solid #ccdcd2;border-radius:6px;background:white;color:#285641;cursor:pointer}.vks-detached-status{padding:10px;background:#fff4df;color:#715326;font-size:13px}.vks-detached-mount{position:absolute;inset:40px 0 0;min-width:0;overflow:hidden}.vks-detached-mount[hidden]{display:none}.vks-detached-mount>.knowledge-window,.vks-detached-mount>.assistant{position:absolute!important;inset:0!important;width:100%!important;height:100%!important;max-width:none!important;max-height:none!important;border:0!important;border-radius:0!important;box-shadow:none!important;margin:0!important}.vks-detached-mount>iframe{display:block;border:0;width:100%;height:100%}.knowledge-resize,.assistant-resize,.document-ai-resize,.document-ai-drag,.assistant-detach-open{display:none!important}.vks-detached-mount .knowledge-header,.vks-detached-mount .assistant-head{cursor:default}.vks-detached-disconnected .vks-detached-mount{top:110px}",s.head.append(m);let f=s.createElement("div");f.className="vks-detached-bar";let y=s.createElement("strong");y.textContent=d?"AI \u52A9\u624B \xB7 \u7F6E\u9876\u5C0F\u7A97":"AI \u52A9\u624B \xB7 \u72EC\u7ACB\u7A97\u53E3";let w=s.createElement("button");w.textContent="\u6536\u56DE\u9875\u9762",w.onclick=()=>this.attach(),f.append(y,w),s.body.append(f),this.prototypeMount=s.createElement("div"),this.documentMount=s.createElement("div");for(let o of[this.prototypeMount,this.documentMount])o.className="vks-detached-mount studio",s.body.append(o);let x="",M=()=>{if(!i.closed)try{let o=JSON.stringify({width:i.innerWidth,height:i.innerHeight,left:i.screenX,top:i.screenY});if(o===x)return;x=o,localStorage.setItem(this.storageKey,o)}catch{}};i.addEventListener("resize",M),M();let E=()=>{W(),!(this.window!==i||this.abandoned)&&(this.stopStyleSync=void 0,clearInterval(this.watch),M(),this.returning.forEach(o=>o()),this.window=null,this.prototypeMount=this.documentMount=null,this.changed(!1))};return i.addEventListener("beforeunload",E),i.addEventListener("pagehide",E),this.watch=window.setInterval(()=>{i.closed?E():M()},250),this.changed(!0),!0}show(e){!this.window||this.window.closed||(this.documentMount&&(this.documentMount.hidden=!e),this.prototypeMount&&(this.prototypeMount.hidden=e))}attach(){this.epoch++,this.stopStyleSync?.(),this.stopStyleSync=void 0;let e=this.window;if(e){clearInterval(this.watch),this.returning.forEach(t=>t());try{localStorage.setItem(this.storageKey,JSON.stringify({width:e.innerWidth,height:e.innerHeight,left:e.screenX,top:e.screenY}))}catch{}this.window=null,this.prototypeMount=this.documentMount=null,this.changed(!1),e.close(),window.focus()}}disconnect(){if(this.abandoned)return;this.stopStyleSync?.(),this.stopStyleSync=void 0,this.epoch++,this.abandoned=!0;let e=this.window;if(!e||e.closed)return;clearInterval(this.watch);let t=e.document;t.body.classList.add("vks-detached-disconnected");let n=t.createElement("div");n.className="vks-detached-status",n.textContent="\u4E3B\u9875\u9762\u5DF2\u5173\u95ED\u6216\u5237\u65B0\u3002\u5DF2\u663E\u793A\u5185\u5BB9\u4FDD\u7559\uFF0C\u672A\u5B8C\u6210\u56DE\u7B54\u4E0D\u4F5C\u4E3A\u5B8C\u6574\u7ED3\u679C\u3002";let a=t.createElement("a");a.textContent="\u91CD\u65B0\u6253\u5F00\u4E3B\u9875\u9762",a.href=location.href,a.target="_blank",n.append(" ",a),t.body.prepend(n),t.querySelectorAll("button,input,textarea,select").forEach(l=>l.disabled=!0)}dispose(){this.disposed=!0,window.removeEventListener("pagehide",this.ownerLeaving),this.attach()}},B=class{constructor(e,t,n,a){this.source=e;this.channel=t;this.received=a;this.target=n;let l=window;l.VKSAssistantBridges||=new Map,l.VKSAssistantBridges.set(t,{message:(i,d,s)=>{this.alive&&i===this.frame.contentWindow&&this.receive(d,s)},snapshot:(i,d,s)=>{!this.alive||i!==this.frame.contentWindow||(d&&(this.ready||!this.lastSnapshot)&&(this.lastSnapshot=d),s!==void 0&&this.lastSnapshot&&(this.lastSnapshot.draft=s))}}),this.create(n)}source;channel;received;frame;ready=!1;target;snapshot=null;lastSnapshot=null;context={};selection=null;delivery=new Map;listening=new Set;detached=!1;alive=!0;listen=e=>{if(!this.alive||e.source!==this.frame.contentWindow||e.data?.vks_document_ai!==this.channel)return;let{type:t,payload:n={}}=e.data;this.receive(t,n)};receive(e,t={}){if(e==="ready"){if(this.frame.dataset.vksViewState="restoring",this.target!==this.frame.parentElement){this.moveTo(this.target);return}this.snapshot?this.send("hydrate",this.snapshot):this.connected();return}if(e==="hydrated"){this.connected();return}if(this.ready){if(e==="selection-cleared"){this.selection=null;return}if(e==="settled"){this.delivery.delete(t.id);return}e==="ask"&&this.delivery.set(t.id,{text:""}),this.received(e,t)}}create(e){let t=e.ownerDocument.defaultView;this.listening.has(t)||(t.addEventListener("message",this.listen),this.listening.add(t));let n=e.ownerDocument.createElement("iframe");n.title="\u77E5\u8BC6\u624B\u518C AI \u52A9\u624B",n.setAttribute("sandbox","allow-scripts allow-same-origin allow-downloads"),n.style.cssText="display:block;border:0;width:100%;height:100%",this.frame=n,n.dataset.vksViewState="loading",this.ready=!1,n.inert=!0,e.append(n),n.srcdoc=this.source}connected(){this.frame.dataset.vksViewState="ready",this.ready=!0,this.frame.inert=!1,this.send("context",{...this.context,detached:this.detached}),this.selection&&(this.send("selection",this.selection),this.selection={text:this.selection.text});let e=this.snapshot?.pending;if(e){let t=this.delivery.get(e.id);this.send("resume",{id:e.id,text:t?.text??e.partial??""}),t?.terminal&&this.send(t.terminal.type,t.terminal.payload)}this.snapshot=null,this.received("ready",{})}send(e,t){this.frame.contentWindow?.postMessage({vks_document_ai:this.channel,type:e,payload:t},"*")}post(e,t={}){if(e==="context"&&(this.context=t),e==="selection"&&(this.selection=t),["delta","complete","error"].includes(e)&&t.id){let n=this.delivery.get(t.id)||{text:""};for(e==="delta"?n.text+=String(t.text||""):n.terminal={type:e,payload:t},this.delivery.set(t.id,n);this.delivery.size>10;)this.delivery.delete(this.delivery.keys().next().value)}this.ready&&this.alive&&this.send(e,e==="context"?{...t,detached:this.detached}:t),e==="selection"&&this.ready&&(this.selection={text:t.text})}moveTo(e,t=!1){if(this.detached=t,this.target=e,this.frame.parentElement===e){this.post("context",this.context);return}let n;try{n=this.frame.contentWindow?.VKSAssistantView}catch{}let a=this.frame.ownerDocument.defaultView;!n&&this.frame.isConnected&&a&&!a.closed||(this.snapshot=n?.snapshot()||this.lastSnapshot,this.lastSnapshot=this.snapshot,this.ready=!1,this.frame.remove(),this.create(e))}disconnect(){if(this.alive){try{let e=this.frame.contentWindow?.VKSAssistantView;e?e.disconnect():this.send("disconnected",{})}catch{this.send("disconnected",{})}this.alive=!1}}dispose(){this.alive=!1,this.listening.forEach(e=>e.removeEventListener("message",this.listen)),this.frame.remove(),this.delivery.clear(),window.VKSAssistantBridges?.delete(this.channel)}};function Q(r){if(!r||typeof r!="object")return!1;let e=r,t=(n,a)=>typeof n=="string"&&n.length>0&&n.length<=a;return t(e.route,1e3)&&e.route.startsWith("/")&&t(e.selector,2e3)&&t(e.label,160)&&typeof e.state=="string"&&e.state.length<=500&&Array.isArray(e.frame_path)&&e.frame_path.length<=8&&e.frame_path.every(n=>t(n,160))&&Array.isArray(e.open_steps)&&e.open_steps.length<=8&&e.open_steps.every(n=>t(n,2e3))}var X=r=>JSON.stringify([r.frame_path,r.route,r.selector,r.label,r.state]);function Y(r,e){let t=new Map;for(let n of r)e&&n.package_id===e&&n.target&&!n.excluded&&t.set(X(n.target),n);return n=>{if(!Array.isArray(n))return[];let a=new Set,l=[];for(let i of n.slice(0,300)){if(!Number.isFinite(i?.x)||i.x<0||i.x>1||!Number.isFinite(i.y)||i.y<0||i.y>1||!Q({...i,open_steps:[]}))continue;let d=t.get(X(i));d&&!a.has(d)&&(l.push({x:i.x,y:i.y,binding:d}),a.add(d))}return l}}globalThis.VKSAssistant=Object.freeze({createMarkerMatcher:Y,markerSource:`// Shared by the Studio bridge and the embedded, offline prototype bridge.
// Only observe rendered controls. Binding ids, source text and knowledge stay
// in the parent. Neither the original DOM nor its event handlers are changed.
function observeKnowledgeMarkers(getFrames, selector, label, stateOf, publish) {
  let scheduled = 0;
  let previous = "";
  const documents = new Map();
  const controls = new WeakMap();
  const interactive = 'button,a,input,select,textarea,[role="button"],[role="menuitem"],[role="tab"],[onclick],[tabindex]:not([tabindex="-1"]),label,.el-switch,.el-checkbox,.el-radio,.el-menu-item,.el-submenu__title';
  const schedule = () => {
    if (!scheduled) scheduled = requestAnimationFrame(measure);
  };
  function watch(doc) {
    const observer = new MutationObserver((changes) => {
      if (changes.some((change) => change.type === "childList" ||
          ["class", "role", "onclick", "tabindex"].includes(change.attributeName))) controls.delete(doc);
      schedule();
    });
    observer.observe(doc.documentElement, {
      subtree: true, childList: true, characterData: true, attributes: true,
      attributeFilter: ["id", "class", "style", "hidden", "aria-label", "aria-hidden", "open", "role", "tabindex", "onclick", "title", "placeholder", "disabled"],
    });
    const resize = new ResizeObserver(schedule);
    resize.observe(doc.documentElement);
    doc.addEventListener("scroll", schedule, true);
    doc.addEventListener("load", schedule, true);
    doc.addEventListener("transitionend", schedule, true);
    return () => {
      observer.disconnect();
      resize.disconnect();
      doc.removeEventListener("scroll", schedule, true);
      doc.removeEventListener("load", schedule, true);
      doc.removeEventListener("transitionend", schedule, true);
    };
  }
  // Project the visible part through nested and scaled prototype frames.
  function box(node, win) {
    let { left, top, right, bottom } = node.getBoundingClientRect();
    let element = node;
    for (let depth = 0; depth <= 10; depth++) {
      left = Math.max(0, left);
      top = Math.max(0, top);
      right = Math.min(win.innerWidth, right);
      bottom = Math.min(win.innerHeight, bottom);
      if (right <= left || bottom <= top) return;
      const hit = win.document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
      if (!element.contains(hit) || (element.checkVisibility && !element.checkVisibility({ checkOpacity: true }))) return;
      if (win === window) return { x: right / innerWidth, y: top / innerHeight };
      element = win.frameElement;
      if (!element || !element.offsetWidth || !element.offsetHeight) return;
      const rect = element.getBoundingClientRect();
      const sx = rect.width / element.offsetWidth;
      const sy = rect.height / element.offsetHeight;
      left = rect.left + (element.clientLeft + left) * sx;
      right = rect.left + (element.clientLeft + right) * sx;
      top = rect.top + (element.clientTop + top) * sy;
      bottom = rect.top + (element.clientTop + bottom) * sy;
      win = win.parent;
    }
  }
  function measure() {
    scheduled = 0;
    const live = new Set();
    const positions = [];
    for (const { win, path, route } of getFrames()) {
      try {
        const doc = win.document;
        if (!doc?.body || !win.innerWidth || !win.innerHeight) continue;
        live.add(doc);
        if (!documents.has(doc)) documents.set(doc, watch(doc));
        const state = stateOf(doc);
        if (!controls.has(doc)) controls.set(doc, doc.querySelectorAll(interactive));
        for (const node of controls.get(doc)) {
          if (positions.length >= 300) break;
          const point = box(node, win);
          if (!point) continue;
          positions.push({
            ...point, route, frame_path: path, state,
            selector: selector(node), label: label(node),
          });
        }
      } catch {
        // Frames may navigate or unload between layout and measurement.
      }
    }
    for (const [doc, stop] of documents) {
      if (!live.has(doc)) {
        stop();
        documents.delete(doc);
      }
    }
    const signature = JSON.stringify(positions);
    if (signature === previous) return;
    previous = signature;
    publish(positions);
  }
  let frameList = [];
  function refresh() {
    const frames = [];
    for (const { win, route, path } of getFrames()) {
      try {
        frames.push({ doc: win.document, route, key: JSON.stringify(path) });
      } catch {
        // Navigation can temporarily make a child document unavailable.
      }
    }
    if (frames.length === frameList.length && frames.every(({ doc, route, key }, i) =>
      doc === frameList[i].doc && route === frameList[i].route && key === frameList[i].key)) return;
    frameList = frames;
    schedule();
  }
  window.addEventListener("resize", schedule);
  schedule();
  return {
    refresh,
    stop() {
      cancelAnimationFrame(scheduled);
      window.removeEventListener("resize", schedule);
      for (const stop of documents.values()) stop();
      documents.clear();
    },
  };
}
`,clampWindowBox:P,startFloatingGesture:$,preferredAnswerModels:j,answerModelCandidates:D,answerModelRestriction:N,DetachedAssistantWindow:H,DocumentAssistantFrame:B});})();
