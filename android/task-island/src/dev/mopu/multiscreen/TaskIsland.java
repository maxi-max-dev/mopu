package dev.mopu.multiscreen;

import android.content.*;
import android.graphics.PixelFormat;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.*;
import android.view.*;
import android.widget.*;
import org.json.*;

/** Small, non-focusable main-display control surface. Never injects app input. */
final class TaskIsland {
 private final Access service;
 private final WindowManager windows;
 private final Handler handler=new Handler(Looper.getMainLooper());
 private LinearLayout root;
 private WindowManager.LayoutParams params;
 private boolean expanded=false,closed=false;
 private String last="";
 private final Runnable ticker=new Runnable(){public void run(){if(closed)return;refresh();handler.postDelayed(this,1000);}};
 TaskIsland(Access s){service=s;windows=s.getSystemService(WindowManager.class);handler.post(ticker);}
 int dp(float n){return Math.round(n*service.getResources().getDisplayMetrics().density);}
 void close(){closed=true;handler.removeCallbacks(ticker);remove();}
 void remove(){if(root!=null){try{windows.removeView(root);}catch(Exception ignored){}root=null;}last="";}
 void request(){handler.post(()->{last="";refresh();});}
 TextView text(String value,int size,int color){TextView v=new TextView(service);v.setText(value);v.setTextSize(size);v.setTextColor(color);v.setPadding(dp(12),dp(6),dp(12),dp(6));return v;}
 Button button(String label,Runnable action){Button b=new Button(service);b.setText(label);b.setTextSize(14);b.setMinHeight(dp(48));b.setAllCaps(false);b.setOnClickListener(v->{action.run();last="";refresh();});return b;}
 JSONObject diagnostics()throws Exception{return new JSONObject().put("attached",root!=null&&root.isAttachedToWindow()).put("expanded",expanded).put("non_focusable",params!=null&&(params.flags&WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE)!=0).put("display",root==null||root.getDisplay()==null?0:root.getDisplay().getDisplayId()).put("summary",root!=null&&root.getChildCount()>0?((TextView)root.getChildAt(0)).getText():"");}
 void panel(int id){Bridge.pause(service,id,true);Intent in=new Intent(service,Panel.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK|Intent.FLAG_ACTIVITY_CLEAR_TOP|Intent.FLAG_ACTIVITY_SINGLE_TOP).putExtra("display",id<0?0:id);service.startActivity(in);expanded=false;}
 void refresh(){try{
  Bridge.refreshHold(service);
  JSONArray a=Bridge.liveRows(service,Bridge.screens(service));
  boolean stale=Bridge.stale(service),manual=Bridge.manualAll(service);
  String source=Bridge.pauseSource(service);
  if(!PauseState.islandVisible(a.length(),source)){expanded=false;remove();return;}
  String key;
  // Heartbeats update preferences but should not recreate buttons under a finger.
  int running=0,held=0,attention=0,done=0;boolean phoneHeld=false;
  StringBuilder states=new StringBuilder();
  for(int i=0;i<a.length();i++){JSONObject x=a.getJSONObject(i);int id=x.getInt("id");String status=x.optString("status");boolean phone=Bridge.blocked(service,id),host=Bridge.hostPaused(service,id);boolean paused=phone||host;phoneHeld|=phone;states.append(id).append(phone).append(host);
   if(paused)held++;else if(status.equals("完成"))done++;else if(status.equals("失败")||status.equals("需要处理"))attention++;else running++;
  }
  key=a.toString()+states+expanded+stale+source;
  if(key.equals(last))return;last=key;
  if(root==null){root=new LinearLayout(service);root.setOrientation(LinearLayout.VERTICAL);root.setPadding(dp(6),dp(4),dp(6),dp(4));
   params=new WindowManager.LayoutParams(WindowManager.LayoutParams.WRAP_CONTENT,WindowManager.LayoutParams.WRAP_CONTENT,WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE|WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL,PixelFormat.TRANSLUCENT);
   params.gravity=Gravity.TOP|Gravity.END;params.x=dp(12);params.y=dp(48);params.setTitle("Mopu 后台任务");windows.addView(root,params);
  }
  root.removeAllViews();GradientDrawable bg=new GradientDrawable();bg.setColor(expanded?0xfff5f7f4:0xff202923);bg.setCornerRadius(dp(expanded?20:28));root.setBackground(bg);root.setElevation(dp(8));
  String pauseSummary=Bridge.pauseSummary(source,stale);
  String summary=!pauseSummary.isEmpty()?"Mopu · "+pauseSummary:stale?"Mopu · 连接中断，已暂停":"Mopu · "+running+" 项运行"+(held>0?" · "+held+" 项暂停":"")+(attention>0?" · "+attention+" 项待处理":"")+(done>0?" · "+done+" 项完成":"");
  TextView title=text(summary,14,expanded?0xff202923:0xfff5f7f4);title.setTypeface(null,Typeface.BOLD);title.setGravity(Gravity.CENTER);title.setMinHeight(dp(48));title.setMaxWidth(dp(expanded?320:270));title.setContentDescription(summary+(expanded?"，收起":"，展开任务控制"));title.setOnClickListener(v->{expanded=!expanded;last="";refresh();});root.addView(title);
  if(expanded){
   LinearLayout controls=new LinearLayout(service);
   if(!source.equals("none")||phoneHeld){
    Button resume=button("继续全部",()->Bridge.pause(service,-1,false));
    resume.setEnabled(manual||(!stale&&(phoneHeld||!source.equals("none"))));
    controls.addView(resume,new LinearLayout.LayoutParams(0,-2,1));
   }
   if(!manual)controls.addView(button("暂停全部",()->Bridge.pause(service,-1,true)),new LinearLayout.LayoutParams(0,-2,1));
   if(a.length()>0)controls.addView(button("接管全部",()->panel(-1)),new LinearLayout.LayoutParams(0,-2,1));
   root.addView(controls);
   if(a.length()>0){
   ScrollView scroll=new ScrollView(service);LinearLayout list=new LinearLayout(service);list.setOrientation(1);scroll.addView(list);root.addView(scroll,new LinearLayout.LayoutParams(dp(320),Math.min(Math.max(dp(96),service.getResources().getDisplayMetrics().heightPixels-dp(210)),Math.min(dp(360),dp(154)*a.length()))));
   for(int i=0;i<a.length();i++){JSONObject x=a.getJSONObject(i);final int id=x.getInt("id");boolean paused=Bridge.blocked(service,id)||Bridge.hostPaused(service,id);
    TextView label=text(x.optString("app","副屏")+" · "+(paused?"已暂停":x.optString("status")),16,0xff202923);label.setTypeface(null,Typeface.BOLD);list.addView(label);
    TextView step=text(x.optString("step","等待进展"),13,0xff46554a);step.setMaxLines(2);step.setEllipsize(android.text.TextUtils.TruncateAt.END);list.addView(step);
    LinearLayout row=new LinearLayout(service);boolean hostHeld=Bridge.hostPaused(service,id);Button pause=button(hostHeld?"电脑端已暂停":paused?"继续":"暂停",()->Bridge.pause(service,id,!Bridge.blocked(service,id)));pause.setEnabled(!stale&&!hostHeld);row.addView(pause,new LinearLayout.LayoutParams(0,-2,1));row.addView(button("接管",()->panel(id)),new LinearLayout.LayoutParams(0,-2,1));list.addView(row);
   }
   }
   root.addView(button("收起",()->expanded=false));
  }
  windows.updateViewLayout(root,params);
 }catch(Exception e){remove();}}
}
