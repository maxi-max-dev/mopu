'use strict';
// Recover the viewing session only. Never retry a control request or phone input.
window.PhoneConnection = (() => {
 let reloading=false;
 function refreshSession(){
  if(reloading)return;
  reloading=true;
  let delay=0;
  try{const last=Number(sessionStorage.getItem('mopu-session-refresh')||0);delay=Math.max(0,15000-(Date.now()-last));}catch{}
  setTimeout(()=>{
   try{sessionStorage.setItem('mopu-session-refresh',String(Date.now()));}catch{}
   location.reload();
  },delay);
 }
 async function request(path,options={}){
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),path==='/api/script'?240000:options.method==='POST'?30000:5000);
  try{
   const response=await fetch(path,{...options,cache:'no-store',signal:controller.signal,headers:{...options.headers,'X-Phone-Token':window.PHONE_TOKEN}});
   if(response.status===401||response.status===403){refreshSession();throw Error('服务会话已更新，正在自动恢复连接…');}
   // Keep the deadline active until the body finishes, not just the headers.
   const bytes=await response.arrayBuffer();
   const buffered=new Response(bytes,{status:response.status,statusText:response.statusText,headers:response.headers});
   if(!response.ok){let message='本地服务请求失败（'+response.status+'）';try{message=(await buffered.json()).error||message;}catch{}throw Error(message);}
   return buffered;
  }catch(error){
   if(error.name==='AbortError')throw Error('本地服务响应超时，正在恢复连接；未自动重放操作');
   throw error;
  }finally{clearTimeout(timer);}
 }
 return {request};
})();
