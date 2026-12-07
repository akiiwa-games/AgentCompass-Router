// Read-only look at the bridge app's Browser surface: what the launcher says its status is. No click, no file, no request.
import fs from 'node:fs';
import path from 'node:path';
const args=process.argv.slice(2);
if(args.length!==2||args[0]!=='--home')throw Error('Expected --home');
const descriptor=JSON.parse(fs.readFileSync(path.join(path.resolve(args[1]),'runtime/launcher-browser.json'),'utf8'));
const endpoint=new URL(descriptor.endpoint);
if(endpoint.hostname!=='127.0.0.1'||endpoint.protocol!=='http:')throw Error('Nonlocal controller');
const pages=await(await fetch(new URL('/json/list',endpoint),{signal:AbortSignal.timeout(5000)})).json();
const main=pages.filter(p=>p.type==='page'&&p.url.startsWith('file:'));
if(main.length!==1)throw Error('No unique bridge app UI');
async function look(){
 if(document.title!=='Codex Web GPT'||typeof window.codexWebLauncher?.snapshot!=='function')throw Error('Unexpected app UI');
 const s=await window.codexWebLauncher.snapshot();
 return {browser_status:s.browser?.status,message:s.browser?.message,url:String(s.browser?.url||'').split('?')[0]};
}
const u=new URL(main[0].webSocketDebuggerUrl);if(u.hostname!=='127.0.0.1')throw Error('Nonlocal socket');
const ws=new WebSocket(u);
try{
 const result=await new Promise((resolve,reject)=>{
  const timer=setTimeout(()=>reject(Error('Bounded observation timeout')),7000);
  ws.onopen=()=>ws.send(JSON.stringify({id:1,method:'Runtime.evaluate',params:{expression:'('+look.toString()+')()',awaitPromise:true,returnByValue:true}}));
  ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.id!==1)return;clearTimeout(timer);if(m.error||m.result?.exceptionDetails){reject(Error('Surface could not be observed'));return;}resolve(m.result.result.value);};
  ws.onerror=()=>{clearTimeout(timer);reject(Error('Local UI controller unavailable'));};
 });
 console.log(JSON.stringify(result));
}finally{ws.close();}
