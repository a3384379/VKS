(()=>{var F={width:360,height:280};function A(o,e=F,t={width:innerWidth,height:innerHeight}){let n=t.top??0,a=Math.max(1,t.width-16),d=Math.max(1,t.height-n-16),s=Math.min(Math.max(Math.min(e.width,a),o.width),a),r=Math.min(Math.max(Math.min(e.height,d),o.height),d);return{width:s,height:r,left:Math.max(8,Math.min(t.width-s-8,o.left)),top:Math.max(n+8,Math.min(t.height-r-8,o.top))}}function R(o,{node:e,handle:t,direction:n,onCommit:a,onEnd:d,minimum:s=F,topInset:r=0,shieldParent:i=e.ownerDocument.body,shieldClass:h="assistant-drag-shield",activeClass:p="resizing",threshold:y=3}){if(o.button!==0||!o.isPrimary)return()=>{};let c=e.getBoundingClientRect(),g=o.pointerId,x=e.style.translate,f={left:c.left,top:c.top,width:c.width,height:c.height},w=!1,b=0,v=!1,k=e.ownerDocument.createElement("div");k.className=h,k.setAttribute("aria-hidden","true"),i.append(k);let S=()=>{Object.assign(e.style,{left:f.left+"px",top:f.top+"px",right:"auto",bottom:"auto"}),n!=="move"&&(e.style.width=f.width+"px",e.style.height=f.height+"px")},T=()=>{b=0,n==="move"?e.style.translate=`${f.left-c.left}px ${f.top-c.top}px`:S()},l=M=>{if(M.pointerId!==g||v)return;let _=M.clientX-o.clientX,W=M.clientY-o.clientY;if(!w&&Math.hypot(_,W)<y)return;M.preventDefault(),w||(w=!0,e.classList.add(p));let K={width:innerWidth,height:innerHeight,top:r};if(n==="move")f=A({left:c.left+_,top:c.top+W,width:c.width,height:c.height},s,K);else{let $=Math.min(s.width,Math.max(1,innerWidth-16)),J=Math.min(s.height,Math.max(1,innerHeight-r-16)),N=c.left,B=c.top,I=c.right,O=c.bottom;n.includes("w")&&(N=Math.max(8,Math.min(I-$,c.left+_))),n.includes("e")&&(I=Math.min(innerWidth-8,Math.max(N+$,c.right+_))),n.includes("n")&&(B=Math.max(r+8,Math.min(O-J,c.top+W))),n.includes("s")&&(O=Math.min(innerHeight-8,Math.max(B+J,c.bottom+W))),f=A({left:N,top:B,width:I-N,height:O-B},s,K)}b||(b=requestAnimationFrame(T))},E=()=>{window.removeEventListener("pointermove",l,!0),window.removeEventListener("pointerup",m,!0),window.removeEventListener("pointercancel",m,!0),window.removeEventListener("blur",m),t.removeEventListener("lostpointercapture",m),b&&cancelAnimationFrame(b),k.remove(),n==="move"&&w&&(e.style.translate=x),e.classList.remove(p)},u=()=>{try{t.hasPointerCapture(g)&&t.releasePointerCapture(g)}catch{}},m=M=>{v||"pointerId"in M&&M.pointerId!==g||(v=!0,E(),w&&(S(),a(f)),d?.(w),u())};try{t.setPointerCapture(g)}catch{}return window.addEventListener("pointermove",l,{capture:!0,passive:!1}),window.addEventListener("pointerup",m,!0),window.addEventListener("pointercancel",m,!0),window.addEventListener("blur",m),t.addEventListener("lostpointercapture",m),()=>{v||(v=!0,E(),u(),d?.(!1))}}var q=/audio|realtime|embedding|rerank|whisper|(?:^|[-_/])tts(?:$|[-_/])|dall-e|moderation|transcrib|(?:^|[-_/])image(?:$|[-_/])|(?:^|[-_/])sora(?:$|[-_/])|^gpt-live|^text-search|^code-search/i,C=/-(?:20\d{2}-\d{2}-\d{2}|(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))$/,G=new Set(["chatgpt-4o-latest","gpt-4o","gpt-4o-mini","gpt-4.1","gpt-4.1-mini","gpt-4.1-nano","gpt-4","gpt-4-completions","gpt-4-32k","gpt-4-turbo","gpt-4-turbo-preview","gpt-4-turbo-completions","gpt-4-turbo-preview-completions","gpt-4-0125-preview","gpt-4-1106-preview","gpt-4-vision-preview","gpt-3.5-turbo","gpt-3.5-turbo-completions","gpt-3.5-turbo-16k","gpt-5","gpt-5-mini","o1","o1-pro","o3-pro"]);function H(o,e){return/^https:\/\/api\.openai\.com(?::443)?(?:\/|$)/i.test(e.trim())?q.test(o)?"\u4E0D\u5C5E\u4E8E\u6587\u672C\u56DE\u7B54\u6A21\u578B":G.has(o.toLowerCase().replace(C,""))?"\u5B98\u65B9\u5DF2\u5F03\u7528\u6216\u505C\u7528":"":""}function D(o,e){return o.filter(({id:t})=>!H(t,e))}function Q(o){return o.match(/gpt|claude|gemini|qwen|deepseek|^o\d/i)?.[0].replace(/^o\d$/,"reasoning").toLowerCase()||"other"}function L(o){return o.replace(C,"").match(/\d+(?:\.\d+)?/)?.[0].split(".").map(Number)||[]}function Z(o,e){let t=L(o.id),n=L(e.id);return(n[0]||0)-(t[0]||0)||(n[1]||0)-(t[1]||0)||o.id.localeCompare(e.id,void 0,{numeric:!0})}function j(o,e=6,t){let n=new Map;for(let i of o){if(q.test(i.id))continue;let h=i.id.replace(C,""),p=n.get(h);(!p||i.id===h||p.id!==h&&i.id>p.id)&&n.set(h,i)}let a=new Map;for(let i of n.values()){let h=Q(i.id);a.set(h,[...a.get(h)||[],i])}let d=t==="openai"?"gpt":t==="deepseek"?"deepseek":t==="qwen"?"qwen":"",s=(d&&a.has(d)?[a.get(d)]:[...a.values()]).map(i=>{i.sort(Z);let h=[...new Set(i.map(p=>L(p.id).join(".")).filter(Boolean))].slice(0,2);return i.filter(p=>!L(p.id).length||h.includes(L(p.id).join(".")))}),r=[];for(;r.length<e&&s.some(i=>i.length);)for(let i of s)i.length&&r.length<e&&r.push(i.shift());return r}var P=class{constructor(e,t,n){this.key=e;this.changed=t;this.failed=n;window.addEventListener("pagehide",this.ownerLeaving)}key;changed;failed;window=null;prototypeMount=null;documentMount=null;returning=new Set;watch=0;abandoned=!1;opening=null;stopStyleSync;epoch=0;disposed=!1;ownerLeaving=()=>this.disconnect();beforeReturn(e){return this.returning.add(e),()=>{this.returning.delete(e)}}get storageKey(){return typeof this.key=="function"?this.key():this.key}open(){if(this.disposed||this.abandoned)return Promise.resolve(!1);if(this.window&&!this.window.closed)return this.window.focus(),Promise.resolve(!0);if(this.opening)return this.opening;let e=this.openWindow(this.epoch);return this.opening=e,e.then(()=>{this.opening===e&&(this.opening=null)},()=>{this.opening===e&&(this.opening=null)}),e}async openWindow(e){let t={width:580,height:800,left:screenX+80,top:screenY+60};try{let l=JSON.parse(localStorage.getItem(this.storageKey)||"null");l&&Object.values(l).every(Number.isFinite)&&(t={...t,...l})}catch{}let n=Math.max(360,Math.round(t.width)),a=Math.max(320,Math.round(t.height)),d=window.documentPictureInPicture,s=null,r=!1;if(d?.requestWindow)try{s=await d.requestWindow({width:n,height:a}),r=!0}catch{}if(e!==this.epoch||this.disposed||this.abandoned)return s?.close(),!1;if(s||(s=window.open("about:blank","vks-assistant-"+crypto.randomUUID(),`popup,width=${n},height=${a},left=${Math.round(t.left)},top=${Math.round(t.top)}`)),!s)return this.failed("\u6D4F\u89C8\u5668\u672A\u5141\u8BB8\u6253\u5F00\u72EC\u7ACB\u7A97\u53E3\uFF0C\u8BF7\u5141\u8BB8\u672C\u9875\u5F39\u7A97\u540E\u91CD\u8BD5\u3002"),!1;if(s.closed)return!1;this.window=s,s.VKSAssistantOwner=window;let i=s.document;i.open(),i.write(`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="connect-src 'none';object-src 'none';base-uri 'none'"><title>AI \u52A9\u624B \xB7 \u72EC\u7ACB\u7A97\u53E3</title></head><body></body></html>`),i.close(),i.documentElement.dataset.vksWindowMode=r?"compact":"standard";let h=new WeakSet,p=l=>{if(h.has(l))return;if(h.add(l),l instanceof HTMLLinkElement&&l.sheet)try{let u=i.createElement("style");u.dataset.vksStylesheet=l.href,u.textContent=Array.from(l.sheet.cssRules,m=>m.cssText).join(`
`).replace(/url\(\s*(["']?)([^)"']+)\1\s*\)/gi,(m,M,_)=>/^(data:|blob:|#)/i.test(_.trim())?m:`url(${JSON.stringify(new URL(_.trim(),l.href).href)})`),i.head.append(u);return}catch{}let E=l.cloneNode(!0);l instanceof HTMLLinkElement&&(E.href=l.href),i.head.append(E)},y='style,link[rel="stylesheet"]';document.head.querySelectorAll(y).forEach(p);let c=new AbortController,g=new MutationObserver(l=>{for(let E of l)for(let u of E.addedNodes)!(u instanceof Element)||!u.matches(y)||(u instanceof HTMLLinkElement&&!u.sheet?u.addEventListener("load",()=>p(u),{once:!0,signal:c.signal}):p(u))});g.observe(document.head,{childList:!0});let x=()=>{g.disconnect(),c.abort()};this.stopStyleSync=x;let f=i.createElement("style");f.textContent="html,body{margin:0;width:100%;height:100%;overflow:hidden}body{font-family:system-ui;background:white;color:#233d32}.vks-detached-bar{height:40px;box-sizing:border-box;display:flex;align-items:center;gap:12px;padding:5px 12px;border-bottom:1px solid #dce6df;background:#f5f9f6;font-size:12px}.vks-detached-bar button{margin-left:auto;padding:4px 10px;border:1px solid #ccdcd2;border-radius:6px;background:white;color:#285641;cursor:pointer}.vks-detached-status{padding:10px;background:#fff4df;color:#715326;font-size:13px}.vks-detached-mount{position:absolute;inset:40px 0 0;min-width:0;overflow:hidden}.vks-detached-mount[hidden]{display:none}.vks-detached-mount>.knowledge-window,.vks-detached-mount>.assistant{position:absolute!important;inset:0!important;width:100%!important;height:100%!important;max-width:none!important;max-height:none!important;border:0!important;border-radius:0!important;box-shadow:none!important;margin:0!important}.vks-detached-mount>iframe{display:block;border:0;width:100%;height:100%}.knowledge-resize,.assistant-resize,.document-ai-resize,.document-ai-drag,.assistant-detach-open{display:none!important}.vks-detached-mount .knowledge-header,.vks-detached-mount .assistant-head{cursor:default}.vks-detached-disconnected .vks-detached-mount{top:110px}",i.head.append(f);let w=i.createElement("div");w.className="vks-detached-bar";let b=i.createElement("strong");b.textContent=r?"AI \u52A9\u624B \xB7 \u7F6E\u9876\u5C0F\u7A97":"AI \u52A9\u624B \xB7 \u72EC\u7ACB\u7A97\u53E3";let v=i.createElement("button");v.textContent="\u6536\u56DE\u9875\u9762",v.onclick=()=>this.attach(),w.append(b,v),i.body.append(w),this.prototypeMount=i.createElement("div"),this.documentMount=i.createElement("div");for(let l of[this.prototypeMount,this.documentMount])l.className="vks-detached-mount studio",i.body.append(l);let k="",S=()=>{if(!s.closed)try{let l=JSON.stringify({width:s.innerWidth,height:s.innerHeight,left:s.screenX,top:s.screenY});if(l===k)return;k=l,localStorage.setItem(this.storageKey,l)}catch{}};s.addEventListener("resize",S),S();let T=()=>{x(),!(this.window!==s||this.abandoned)&&(this.stopStyleSync=void 0,clearInterval(this.watch),S(),this.returning.forEach(l=>l()),this.window=null,this.prototypeMount=this.documentMount=null,this.changed(!1))};return s.addEventListener("beforeunload",T),s.addEventListener("pagehide",T),this.watch=window.setInterval(()=>{s.closed?T():S()},250),this.changed(!0),!0}show(e){!this.window||this.window.closed||(this.documentMount&&(this.documentMount.hidden=!e),this.prototypeMount&&(this.prototypeMount.hidden=e))}attach(){this.epoch++,this.stopStyleSync?.(),this.stopStyleSync=void 0;let e=this.window;if(e){clearInterval(this.watch),this.returning.forEach(t=>t());try{localStorage.setItem(this.storageKey,JSON.stringify({width:e.innerWidth,height:e.innerHeight,left:e.screenX,top:e.screenY}))}catch{}this.window=null,this.prototypeMount=this.documentMount=null,this.changed(!1),e.close(),window.focus()}}disconnect(){if(this.abandoned)return;this.stopStyleSync?.(),this.stopStyleSync=void 0,this.epoch++,this.abandoned=!0;let e=this.window;if(!e||e.closed)return;clearInterval(this.watch);let t=e.document;t.body.classList.add("vks-detached-disconnected");let n=t.createElement("div");n.className="vks-detached-status",n.textContent="\u4E3B\u9875\u9762\u5DF2\u5173\u95ED\u6216\u5237\u65B0\u3002\u5DF2\u663E\u793A\u5185\u5BB9\u4FDD\u7559\uFF0C\u672A\u5B8C\u6210\u56DE\u7B54\u4E0D\u4F5C\u4E3A\u5B8C\u6574\u7ED3\u679C\u3002";let a=t.createElement("a");a.textContent="\u91CD\u65B0\u6253\u5F00\u4E3B\u9875\u9762",a.href=location.href,a.target="_blank",n.append(" ",a),t.body.prepend(n),t.querySelectorAll("button,input,textarea,select").forEach(d=>d.disabled=!0)}dispose(){this.disposed=!0,window.removeEventListener("pagehide",this.ownerLeaving),this.attach()}},V=class{constructor(e,t,n,a){this.source=e;this.channel=t;this.received=a;this.target=n;let d=window;d.VKSAssistantBridges||=new Map,d.VKSAssistantBridges.set(t,{message:(s,r,i)=>{this.alive&&s===this.frame.contentWindow&&this.receive(r,i)},snapshot:(s,r,i)=>{!this.alive||s!==this.frame.contentWindow||(r&&(this.ready||!this.lastSnapshot)&&(this.lastSnapshot=r),i!==void 0&&this.lastSnapshot&&(this.lastSnapshot.draft=i))}}),this.create(n)}source;channel;received;frame;ready=!1;target;snapshot=null;lastSnapshot=null;context={};selection=null;delivery=new Map;listening=new Set;detached=!1;alive=!0;listen=e=>{if(!this.alive||e.source!==this.frame.contentWindow||e.data?.vks_document_ai!==this.channel)return;let{type:t,payload:n={}}=e.data;this.receive(t,n)};receive(e,t={}){if(e==="ready"){if(this.frame.dataset.vksViewState="restoring",this.target!==this.frame.parentElement){this.moveTo(this.target);return}this.snapshot?this.send("hydrate",this.snapshot):this.connected();return}if(e==="hydrated"){this.connected();return}if(this.ready){if(e==="selection-cleared"){this.selection=null;return}if(e==="settled"){this.delivery.delete(t.id);return}e==="ask"&&this.delivery.set(t.id,{text:""}),this.received(e,t)}}create(e){let t=e.ownerDocument.defaultView;this.listening.has(t)||(t.addEventListener("message",this.listen),this.listening.add(t));let n=e.ownerDocument.createElement("iframe");n.title="\u77E5\u8BC6\u624B\u518C AI \u52A9\u624B",n.setAttribute("sandbox","allow-scripts allow-same-origin allow-downloads"),n.style.cssText="display:block;border:0;width:100%;height:100%",this.frame=n,n.dataset.vksViewState="loading",this.ready=!1,n.inert=!0,e.append(n),n.srcdoc=this.source}connected(){this.frame.dataset.vksViewState="ready",this.ready=!0,this.frame.inert=!1,this.send("context",{...this.context,detached:this.detached}),this.selection&&(this.send("selection",this.selection),this.selection={text:this.selection.text});let e=this.snapshot?.pending;if(e){let t=this.delivery.get(e.id);this.send("resume",{id:e.id,text:t?.text??e.partial??""}),t?.terminal&&this.send(t.terminal.type,t.terminal.payload)}this.snapshot=null,this.received("ready",{})}send(e,t){this.frame.contentWindow?.postMessage({vks_document_ai:this.channel,type:e,payload:t},"*")}post(e,t={}){if(e==="context"&&(this.context=t),e==="selection"&&(this.selection=t),["delta","complete","error"].includes(e)&&t.id){let n=this.delivery.get(t.id)||{text:""};for(e==="delta"?n.text+=String(t.text||""):n.terminal={type:e,payload:t},this.delivery.set(t.id,n);this.delivery.size>10;)this.delivery.delete(this.delivery.keys().next().value)}this.ready&&this.alive&&this.send(e,e==="context"?{...t,detached:this.detached}:t),e==="selection"&&this.ready&&(this.selection={text:t.text})}moveTo(e,t=!1){if(this.detached=t,this.target=e,this.frame.parentElement===e){this.post("context",this.context);return}let n;try{n=this.frame.contentWindow?.VKSAssistantView}catch{}let a=this.frame.ownerDocument.defaultView;!n&&this.frame.isConnected&&a&&!a.closed||(this.snapshot=n?.snapshot()||this.lastSnapshot,this.lastSnapshot=this.snapshot,this.ready=!1,this.frame.remove(),this.create(e))}disconnect(){if(this.alive){try{let e=this.frame.contentWindow?.VKSAssistantView;e?e.disconnect():this.send("disconnected",{})}catch{this.send("disconnected",{})}this.alive=!1}}dispose(){this.alive=!1,this.listening.forEach(e=>e.removeEventListener("message",this.listen)),this.frame.remove(),this.delivery.clear(),window.VKSAssistantBridges?.delete(this.channel)}};var z=o=>JSON.stringify([o.package_id,o.target.route]);var ee=o=>{try{return decodeURIComponent(o)}catch{return o}};function te(o,e){let t=new Map,n=new Map,a=new Set;for(let s of o){if(!e.has(s.package_id))continue;let r=z(s);if(a.has(r))continue;a.add(r);let i=s.target.route.split(/[?#]/)[0].split("/").map(ee),h=i.pop();if(!h||!/\.html?$/i.test(h))continue;let p=h.replace(/\.html?$/i,""),y=i.at(-1)==="components";y&&i.pop();let c=JSON.stringify([s.package_id,...i]);if(y){let g=p.split("__");g[0]==="pages"&&g.shift(),g.pop();let x=g.indexOf("components");n.set(r,{directory:c,segments:x<0?g:g.slice(0,x)})}else{let g=JSON.stringify([c,p]);t.set(g,t.has(g)?null:r)}}let d=new Map;for(let[s,{directory:r,segments:i}]of n){let h=new Set;for(let y of i){let c=t.get(JSON.stringify([r,y]));c!==void 0&&h.add(c)}let[p]=h;h.size===1&&p&&d.set(s,p)}return d}function X(o,e,t){if(!e||!t||!Array.isArray(t.frame_path))return{current:void 0,components:[]};let n=o.filter(i=>i.package_id===e&&!i.excluded&&(!i.validity_status||i.validity_status==="valid")&&i.target?.selector==="body"&&!i.target.state&&JSON.stringify(i.target.frame_path||[])===JSON.stringify(t.frame_path)),a=n.filter(i=>i.target.route===t.route),d=a.length===1?a[0]:void 0;if(!d||n.length===1)return{current:d,components:[]};let s=te(n,new Set([e])),r=z(d);return{current:d,components:n.filter(i=>s.get(z(i))===r)}}function ne(o){if(!o||typeof o!="object")return!1;let e=o,t=(n,a)=>typeof n=="string"&&n.length>0&&n.length<=a;return t(e.route,1e3)&&e.route.startsWith("/")&&t(e.selector,2e3)&&t(e.label,160)&&typeof e.state=="string"&&e.state.length<=500&&Array.isArray(e.frame_path)&&e.frame_path.length<=8&&e.frame_path.every(n=>t(n,160))&&Array.isArray(e.open_steps)&&e.open_steps.length<=8&&e.open_steps.every(n=>t(n,2e3))}var Y=o=>JSON.stringify([o.frame_path,o.route,o.selector,o.label,o.state]);function U(o,e){let t=new Map;for(let n of o)e&&n.package_id===e&&n.target&&!n.excluded&&t.set(Y(n.target),n);return n=>{if(!Array.isArray(n))return[];let a=new Set,d=[];for(let s of n.slice(0,300)){if(!Number.isFinite(s?.x)||s.x<0||s.x>1||!Number.isFinite(s.y)||s.y<0||s.y>1||!ne({...s,open_steps:[]}))continue;let r=t.get(Y(s));r&&!a.has(r)&&(d.push({x:s.x,y:s.y,binding:r}),a.add(r))}return d}}globalThis.VKSAssistant=Object.freeze({createMarkerMatcher:U,moduleKnowledge:X,markerSource:`// Shared by the Studio bridge and the embedded, offline prototype bridge.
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
`,clampWindowBox:A,startFloatingGesture:R,preferredAnswerModels:j,answerModelCandidates:D,answerModelRestriction:H,DetachedAssistantWindow:P,DocumentAssistantFrame:V});})();
