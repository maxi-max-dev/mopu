'use strict';
// This view never grants a task, resumes a revoked lease or starts a model.
(() => {
 const open=document.getElementById('multiscreenOpen'),dialog=document.getElementById('multiscreenView'),grid=document.getElementById('multiscreenGrid'),note=document.getElementById('multiscreenNote');
 const activity=makeActivity();open.hidden=true;
 function makeActivity(){const e=document.createElement('button');e.className='background-activity';e.textContent='查看副屏';e.setAttribute('aria-label','查看副屏');open.parentElement.insertBefore(e,open);e.onclick=()=>open.click();return e;}
 let busy=false,epoch=0,cards=new Map(),activeJobs=[];
 const make=(tag,text)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;return e;};
 async function call(job,op,display,body){
  const response=await PhoneConnection.request(`/api/multiscreen/${encodeURIComponent(job)}/${op}/${display}`,{method:body?'POST':'GET',headers:{'X-Phone-Token':window.PHONE_TOKEN,'Content-Type':'application/json'},...(body?{body:JSON.stringify(body)}:{})});
  if(!response.ok){const x=await response.json();throw Error(x.error||'请求失败');}return response;
 }
 async function act(job,op,display){
  try{await call(job,op,display,{});await update();}catch(e){note.textContent=e.message;}
 }
 function card(job,id,key){
  const box=make('article'),title=make('h3'),meta=make('p'),img=make('img'),stamp=make('small'),buttons=make('div'),take=make('button','接管'),back=make('button','交还');
  box.className='multiscreen-card';img.alt=id===0?'主屏实时画面':'副屏实时画面';buttons.className='multiscreen-buttons';buttons.append(take,back);box.append(title,meta,img,stamp,buttons);grid.append(box);
  take.onclick=()=>act(job,'takeover',id===0?-1:id);back.onclick=()=>act(job,'return',id===0?-1:id);
  const c={owner:job,box,title,meta,img,stamp,take,back,url:null,paused:false,ws:null,decoder:null,config:null,needKey:true,frames:0,lastFrame:0,started:0,job:null};
  if(id!==0){
   const wrap=make('div'),canvas=make('canvas'),actionStatus=make('small');actionStatus.textContent='等待操作';box.insertBefore(actionStatus,buttons);c.actionStatus=actionStatus;wrap.style.cssText='position:relative;width:fit-content;max-width:100%;margin:auto';canvas.style.cssText='display:block;max-width:100%;height:auto;max-height:46vh;background:#19211f';img.replaceWith(wrap);wrap.append(canvas);c.canvas=canvas;c.img=canvas;
   canvas.onclick=async e=>{if(!c.paused||!(c.lastFrame||c.snapshotTime)||!c.interactive)return;const rect=canvas.getBoundingClientRect();try{await call(job,'tap',id,{x:Math.floor((e.clientX-rect.left)*canvas.width/rect.width),y:Math.floor((e.clientY-rect.top)*canvas.height/rect.height)});}catch(error){note.textContent=error.message;}};
  }
  if(id===0){
   c.primaryEnabled=false;
   const enable=make('button','操作主屏'),wake=make('button','唤醒主屏'),home=make('button','主页'),backKey=make('button','返回');
   buttons.prepend(enable,wake,home,backKey);buttons.style.flexWrap='wrap';for(const button of buttons.children)button.style.whiteSpace='nowrap';wake.disabled=home.disabled=backKey.disabled=true;
   enable.onclick=async()=>{try{const result=await(await call(job,'primary_enable',0,{enabled:!c.primaryEnabled})).json();c.primaryEnabled=result.enabled;enable.textContent=result.enabled?'停止主屏操作':'操作主屏';wake.disabled=home.disabled=backKey.disabled=!result.enabled;}catch(e){note.textContent=e.message;}};
   const input=async body=>{if(!c.primaryEnabled)return;try{await call(job,'primary_input',0,body);c.primaryAck.textContent='已派发主屏操作：'+body.kind+' · 请核对画面';await update();}catch(e){note.textContent=e.message;}};
   wake.onclick=()=>input({kind:'wake'});home.onclick=()=>input({kind:'home'});backKey.onclick=()=>input({kind:'back'});
   c.primaryInput=input;c.primaryAck=make('small','主屏操作尚未派发');box.insertBefore(c.primaryAck,buttons);let down=null;img.style.touchAction='none';img.draggable=false;
   const point=e=>{const r=img.getBoundingClientRect();return {x:Math.floor((e.clientX-r.left)*img.naturalWidth/r.width),y:Math.floor((e.clientY-r.top)*img.naturalHeight/r.height)};};
   img.onpointerdown=e=>{if(!c.primaryEnabled)return;down={...point(e),frame:c.frame};img.setPointerCapture(e.pointerId);};
   img.onpointerup=e=>{if(!down)return;const start=down;down=null;const end=point(e);c.lastPointerInput=Date.now();input({...start,kind:Math.hypot(end.x-start.x,end.y-start.y)>25?'swipe':'tap',end_x:end.x,end_y:end.y});};
   img.onpointercancel=()=>{down=null;};
  }
  if(id===0)img.onclick=async e=>{
   if(!c.primaryEnabled||Date.now()-(c.lastPointerInput||0)<500)return;
   const rect=img.getBoundingClientRect();
   await c.primaryInput({kind:'tap',frame:c.frame,x:Math.floor((e.clientX-rect.left)*img.naturalWidth/rect.width),y:Math.floor((e.clientY-rect.top)*img.naturalHeight/rect.height)});
  };
  cards.set(key,c);return c;
 }
 function stop(c){if(c.ws){c.ws.onclose=null;c.ws.close();c.ws=null;}if(c.decoder&&c.decoder.state!=='closed')c.decoder.close();c.decoder=null;c.job=null;}
 function start(c,job,id){
  if(c.job===job)return;stop(c);c.job=job;c.started=Date.now();c.frames=0;c.previousFrames=0;c.previousSample=Date.now();
  if(!('VideoDecoder' in window)){c.stamp.textContent='此窗口不支持视频解码';return;}
  const ws=new WebSocket(location.origin.replace(/^http/,'ws')+`/api/multiscreen/${encodeURIComponent(job)}/stream/${id}?token=${encodeURIComponent(window.PHONE_TOKEN)}`);c.ws=ws;ws.binaryType='arraybuffer';
  ws.onmessage=e=>{try{
   if(typeof e.data==='string'){
    const msg=JSON.parse(e.data);if(msg.type==='action'){
     const labels={pending:'准备操作',dispatched:'已派发',not_dispatched:'未派发',unknown:'结果未知'};const names={click:'点击',text:'输入',ime_enter:'搜索提交',scroll_forward:'向后滚动',scroll_backward:'向前滚动'};c.actionStatus.textContent=`最近操作：${labels[msg.state]||msg.state} · ${names[msg.action]||msg.action||''} · 节点区域`;
     if(msg.bounds&&msg.bounds.length===4){const [l,t,r,b]=msg.bounds;const cue=make('div');cue.style.cssText=`position:absolute;pointer-events:none;box-sizing:border-box;left:${100*l/c.canvas.width}%;top:${100*t/c.canvas.height}%;width:${100*(r-l)/c.canvas.width}%;height:${100*(b-t)/c.canvas.height}%;border:3px solid ${msg.state==='dispatched'?'#19cc83':'#e7a522'};box-shadow:0 0 4px black`;c.canvas.parentElement.append(cue);setTimeout(()=>cue.remove(),1200);}
    }return;
   }
   const bytes=new Uint8Array(e.data);if(bytes.length<12)return;const flags=new DataView(e.data).getBigUint64(0),data=bytes.slice(12);
   if(flags&(1n<<62n)){
    let n=-1;for(let i=0;i<data.length-4;i++){if(data[i]===0&&data[i+1]===0){const j=data[i+2]===1?i+3:data[i+2]===0&&data[i+3]===1?i+4:-1;if(j>=0&&(data[j]&31)===7){n=j;break;}}}if(n<0)throw Error('视频配置缺失');
    if(c.decoder&&c.decoder.state!=='closed')c.decoder.close();c.config=data;c.needKey=true;
    c.decoder=new VideoDecoder({output:f=>{if(c.canvas.width!==f.displayWidth||c.canvas.height!==f.displayHeight){c.canvas.width=f.displayWidth;c.canvas.height=f.displayHeight;}c.canvas.getContext('2d').drawImage(f,0,0);f.close();c.frames++;c.lastFrame=Date.now();},error:()=>{c.stamp.textContent='视频解码失败';ws.close();}});
    c.decoder.configure({codec:'avc1.'+Array.from(data.slice(n+1,n+4),v=>v.toString(16).padStart(2,'0')).join(''),optimizeForLatency:true});return;
   }
   const key=!!(flags&(1n<<61n));if(!c.decoder||c.decoder.state!=='configured'||(c.needKey&&!key))return;
   if(c.decoder.decodeQueueSize>5){c.stamp.textContent='视频积压，正在重连';ws.close();return;}
   let payload=data;if(key&&c.config){payload=new Uint8Array(c.config.length+data.length);payload.set(c.config);payload.set(data,c.config.length);}
   c.decoder.decode(new EncodedVideoChunk({type:key?'key':'delta',timestamp:Number(flags&((1n<<61n)-1n)),data:payload}));c.needKey=false;
  }catch(error){c.stamp.textContent='视频错误：'+error.message;ws.close();}};
  ws.onclose=()=>{if(c.ws!==ws)return;c.ws=null;c.job=null;c.stamp.textContent='视频连接断开 · 保留最后画面';};
 }
 function imageData(blob){
  return new Promise((resolve,reject)=>{
   const reader=new FileReader();
   reader.onload=()=>resolve(reader.result);
   reader.onerror=()=>reject(reader.error);
   reader.readAsDataURL(blob);
  });
 }
 async function refreshSideFrame(c,job,display){
  start(c,job,display);
  const now=Date.now();
  if(c.lastFrame && c.ws?.readyState===WebSocket.OPEN){
   c.stamp.textContent='视频已连接 · 最近画面 '+Math.floor((now-c.lastFrame)/1000)+' 秒前';
   return;
  }
  // WKWebView may lack a decoder or miss the first key frame. Use this
  // display's own PNG while waiting, without replacing a newer video frame.
  const before=c.frames;
  try{
   const response=await call(job,'frame',display);
   const image=new Image();
   image.src=await imageData(await response.blob());
   await image.decode();
   if(!c.box.isConnected || c.frames!==before)return;
   c.canvas.width=image.naturalWidth;
   c.canvas.height=image.naturalHeight;
   c.canvas.getContext('2d').drawImage(image,0,0);
   c.snapshotTime=Number(response.headers.get('X-Frame-Time'))*1000;
   c.stamp.textContent='副屏快照 · '+new Date(c.snapshotTime).toLocaleTimeString();
  }catch(error){
   if(c.box.isConnected && c.frames===before)c.stamp.textContent='画面暂不可用：'+error.message;
  }
 }
 async function update(){
  if(busy)return;busy=true;const version=epoch;
  try{
   const response=await PhoneConnection.request('/api/state');const state=await response.json();
   if(version!==epoch)return;
   activeJobs=(state.multiscreen_jobs||[]).filter(job=>!job.finished_at&&['starting','running'].includes(job.status));
   const all=document.getElementById('multiscreenAll');
   const rows=[];
   const failures=[];
   const groups=await Promise.all(activeJobs.map(async job=>{
    let screens=job.screens||[], interactive=false;
    if(dialog.open){
     try{
      const inventory=await (await call(job.id,'list',0)).json();
      screens=inventory.screens;
      interactive=true;
     }catch(error){failures.push(error.message);}
    }
    return screens.map(row=>({...row,display:row.display??row.id,owner:job.id,interactive}));
   }));
   if(version!==epoch)return;
   const screens=groups.flat();
   const apps=screens.map(s=>s.app).filter(Boolean);
   activity.textContent=screens.length?'查看副屏 · '+screens.length:(activeJobs.length?'副屏准备中':'查看副屏 · 0');
   activity.setAttribute('aria-label',activity.textContent);
   activity.title=apps.join('、')||'查看手机副屏';
   all.disabled=!screens.length;
   if(!dialog.open)return;
   const primaryJob=activeJobs.find(job=>job.scope!=='display');
   if(primaryJob)rows.push({owner:primaryJob.id,display:0,app:'主屏',step:'默认只读',status:'你在使用',interactive:true});
   rows.push(...screens);
   note.textContent=failures.length?'部分副屏状态暂不可用':screens.length?'关闭此窗口后，副屏任务继续运行。':activeJobs.length?'正在打开副屏…':'当前没有打开的副屏。';
   const rowKey=row=>row.owner+'/'+row.display;
   const keys=new Set(rows.map(rowKey));
   for(const [key,c] of cards)if(!keys.has(key)){stop(c);c.box.remove();cards.delete(key);}
   await Promise.all(rows.map(async row=>{
    const key=rowKey(row),job=row.owner;
    const c=cards.get(key)||card(job,row.display,key);
    c.paused=row.paused;
    c.interactive=row.interactive&&!row.phone_paused;
    c.title.textContent=row.display===0?'主屏':(row.app||'手机')+' · 副屏 '+row.display;
    c.meta.textContent=`${row.step||'等待启动'} · ${row.phone_paused?'手机端暂停':row.paused?'已接管':row.status||'运行中'}`;c.meta.title=c.meta.textContent;c.take.disabled=!row.interactive;c.back.disabled=!c.interactive;
    c.back.title=row.phone_paused?'手机端接管须在手机端交还':'';
    if(row.display!==0){await refreshSideFrame(c,job,row.display);return;}
    try{const r=await call(job,'frame',row.display);const blob=await r.blob();if(version!==epoch)return;const url=await imageData(blob);if(version!==epoch)return;c.url=null;c.img.src=url;c.frame=r.headers.get('X-Primary-Frame');
     const age=Date.now()/1000-Number(r.headers.get('X-Frame-Time'));c.stamp.textContent=age>5?`最近帧 ${Math.round(age)} 秒前 · 静态画面可能不更新`:'主屏画面 · 每秒更新';
    }catch(e){c.stamp.textContent=e.message;}
   }));
  }catch(e){activity.textContent='查看副屏 · 重新连接中';activity.title=e.message;note.textContent=e.message;for(const c of cards.values())stop(c);}finally{busy=false;}
 }
 dialog.querySelector('[data-close]').onclick=()=>dialog.close();
 open.onclick=()=>{dialog.showModal();update();};
 document.getElementById('multiscreenAll').onclick=async()=>{
  const results=await Promise.allSettled(activeJobs.map(job=>call(job.id,'takeover',-1,{})));
  await update();
  const failed=results.filter(result=>result.status==='rejected');
  if(failed.length)note.textContent=failed.length+' 个任务未能接管';
 };
 dialog.addEventListener('close',()=>{
  epoch++;
  for(const c of cards.values()){
   if(c.primaryEnabled)call(c.owner,'primary_enable',0,{enabled:false}).catch(()=>{});
   stop(c);
  }
  grid.replaceChildren();cards.clear();
 });
 setInterval(update,1000);update();
})();
