package dev.mopu.multiscreen;
import android.content.*;import android.database.Cursor;import android.net.Uri;import android.os.Bundle;import android.app.*;import android.view.accessibility.*;import android.graphics.Rect;import org.json.*;import java.util.*;
public class Bridge extends ContentProvider {
 static final String PREF="state"; static final String CHANNEL="screens";
 public boolean onCreate(){return true;}
 static SharedPreferences prefs(Context c){return c.getSharedPreferences(PREF,0);}
 static JSONArray screens(Context c)throws Exception{return new JSONArray(prefs(c).getString("screens","[]"));}
 private static final String AUTO = "allStaleScreens";
 static boolean stale(Context c){
  long pulse=prefs(c).getLong("pulse",-1);
  long age=android.os.SystemClock.elapsedRealtime()-pulse;
  return pulse<0||age<0||age>12000;
 }
 static boolean hostPaused(Context c,int d){return prefs(c).getString("hostHeld",",").contains(","+d+",");}
 static boolean manualAll(Context c){return prefs(c).getBoolean("all",false);}
 static boolean knownManual(Context c){return prefs(c).getBoolean("allPauseExplicit",false);}
 private static String screenKey(JSONObject row)throws JSONException{
  // The callback includes the per-job viewer token, so reuse of a display id
  // does not transfer an old heartbeat hold to the new job.
  return row.getInt("id")+":"+row.optString("viewer");
 }
 static JSONArray liveRows(Context c,JSONArray rows)throws JSONException{
  // Mopu scrcpy virtual displays use FLAG_PUBLIC; absence also detects a
  // killed scrcpy display whose persisted registry row survived the host.
  android.hardware.display.DisplayManager displays=c.getSystemService(android.hardware.display.DisplayManager.class);
  JSONArray live=new JSONArray();
  for(int i=0;i<rows.length();i++){
   JSONObject row=rows.getJSONObject(i);
   if(displays==null||displays.getDisplay(row.getInt("id"))!=null)live.put(row);
  }
  return live;
 }
 private static Set<String> keys(JSONArray rows)throws JSONException{
  Set<String> result=new HashSet<>();
  for(int i=0;i<rows.length();i++)result.add(screenKey(rows.getJSONObject(i)));
  return result;
 }
 private static Set<String> autoHold(Context c){return prefs(c).getStringSet(AUTO,Collections.emptySet());}
 private static void writeHold(Context c,SharedPreferences.Editor e,Set<String> next,boolean humanChange){
  if(humanChange||!autoHold(c).equals(next)){
   e.putStringSet(AUTO,next).putLong("control_epoch",prefs(c).getLong("control_epoch",0)+1);
  }
 }
 private static Set<String> currentHold(Context c,JSONArray rows,boolean latch)throws JSONException{
  return PauseState.reconcile(autoHold(c),keys(liveRows(c,rows)),latch);
 }
 static synchronized void refreshHold(Context c)throws Exception{
  Set<String> next=currentHold(c,screens(c),stale(c));
  if(!autoHold(c).equals(next)){
   SharedPreferences.Editor e=prefs(c).edit();writeHold(c,e,next,false);e.apply();notifyAll(c);
  }
 }
 static synchronized String pauseSource(Context c)throws Exception{
  return PauseState.source(manualAll(c),knownManual(c),!currentHold(c,screens(c),stale(c)).isEmpty());
 }
 static String pauseSummary(String source,boolean disconnected){
  switch(source){
   case "manual": return "手机端已暂停全部";
   case "stale": return disconnected?"连接中断，已暂停":"心跳中断后仍暂停";
   case "manual_and_stale": return "手机端已暂停全部 · 心跳保护";
   case "legacy": case "legacy_and_stale": return "旧版全部暂停，来源不明";
   default: return "";
  }
 }
 private static synchronized void heartbeat(Context c,String held)throws Exception{
  SharedPreferences.Editor e=prefs(c).edit().putLong("pulse",android.os.SystemClock.elapsedRealtime());
  if(held!=null)e.putString("hostHeld",held);
  // Capture an outage even if the overlay ticker has not observed it yet.
  writeHold(c,e,currentHold(c,screens(c),stale(c)),false);
  e.apply();
 }
 private static synchronized JSONArray registry(Context c,JSONArray next,boolean pulse)throws Exception{
  JSONArray old=screens(c);
  Set<String> oldKeys=keys(old),nextKeys=keys(next);
  Set<String> held=PauseState.onRegistry(autoHold(c),keys(liveRows(c,old)),nextKeys,stale(c));
  SharedPreferences.Editor e=prefs(c).edit().putString("screens",next.toString());
  if(pulse)e.putLong("pulse",android.os.SystemClock.elapsedRealtime());
  for(JSONArray rows:new JSONArray[]{old,next})for(int i=0;i<rows.length();i++){
   JSONObject row=rows.getJSONObject(i);String key=screenKey(row);int d=row.getInt("id");
   if(!oldKeys.contains(key)||!nextKeys.contains(key))e.remove("pause"+d).remove("allow"+d);
  }
  writeHold(c,e,held,false);e.apply();
  return old;
 }
 private static boolean blocked(Context c,JSONObject row,boolean disconnected,Set<String> auto)throws JSONException{
  int d=row.getInt("id");SharedPreferences p=prefs(c);
  return PauseState.blocked(disconnected,p.getBoolean("pause"+d,false),manualAll(c),
                            p.getBoolean("allow"+d,false),auto.contains(screenKey(row)));
 }
 static synchronized boolean blocked(Context c,int d){
  try{
   JSONArray rows=screens(c);boolean disconnected=stale(c);
   for(int i=0;i<rows.length();i++){
    JSONObject row=rows.getJSONObject(i);
    if(row.getInt("id")==d)return blocked(c,row,disconnected,autoHold(c));
   }
  }catch(Exception ignored){}
  return true;
 }
 static synchronized void pause(Context c,int d,boolean b){
  try{
   JSONArray rows=screens(c);boolean disconnected=stale(c);
   Set<String> next=currentHold(c,rows,disconnected);
   SharedPreferences.Editor e=prefs(c).edit();
   if(d<0){
    e.putBoolean("all",b).putBoolean("allPauseExplicit",b);
    for(int i=0;i<rows.length();i++){
     int id=rows.getJSONObject(i).getInt("id");
     e.remove("allow"+id);
     if(!b)e.remove("pause"+id);
    }
    if(!b&&!disconnected)next.clear();
   }else{
    e.putBoolean("pause"+d,b).putBoolean("allow"+d,!b);
    if(!b&&!disconnected)for(int i=0;i<rows.length();i++){
     JSONObject row=rows.getJSONObject(i);
     if(row.getInt("id")==d)next.remove(screenKey(row));
    }
   }
   writeHold(c,e,next,true);e.apply();notifyAll(c);
  }catch(Exception ignored){}
 }
 private static synchronized JSONObject status(Context c)throws Exception{
  JSONArray rows=screens(c);boolean disconnected=stale(c);
  Set<String> auto=currentHold(c,rows,disconnected);
  String source=PauseState.source(manualAll(c),knownManual(c),!auto.isEmpty());
  JSONObject result=new JSONObject().put("connected",Access.live!=null)
    .put("control_epoch",prefs(c).getLong("control_epoch",0))
    .put("stale",disconnected).put("all_paused",!source.equals("none")).put("all_pause_source",source);
  Access access=Access.live;
  TaskIsland island=access==null?null:access.island;
  result.put("overlay_connected",island!=null);
  if(island!=null)result.put("island",island.diagnostics());
  for(int i=0;i<rows.length();i++){
   JSONObject row=rows.getJSONObject(i);row.put("paused",blocked(c,row,disconnected,auto));
  }
  return result.put("screens",rows);
 }
 static void notifyAll(Context c){if(Access.live!=null)Access.live.refreshIsland();try{
  NotificationManager nm=c.getSystemService(NotificationManager.class);nm.createNotificationChannel(new NotificationChannel(CHANNEL,"副屏实验进度",NotificationManager.IMPORTANCE_LOW));
  JSONArray a=screens(c);for(int i=0;i<a.length();i++){JSONObject x=a.getJSONObject(i);int id=x.getInt("id");
   Intent in=new Intent(c,Panel.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK|Intent.FLAG_ACTIVITY_CLEAR_TOP|Intent.FLAG_ACTIVITY_SINGLE_TOP).putExtra("display",id);PendingIntent pi=PendingIntent.getActivity(c,id,in,PendingIntent.FLAG_CANCEL_CURRENT|PendingIntent.FLAG_IMMUTABLE);
   String title="副屏 "+id+" / "+x.optString("app");String body=x.optString("step")+" · "+(blocked(c,id)?"已接管":x.optString("status"));
   nm.notify(id,new Notification.Builder(c,CHANNEL).setSmallIcon(android.R.drawable.ic_menu_view).setContentTitle(title).setContentText(body).setOngoing(true).setOnlyAlertOnce(true).setContentIntent(pi).build());
  }
 }catch(Exception e){}}
 boolean allowed(int d)throws Exception{if(d<=0)return false;JSONArray a=screens(getContext());for(int i=0;i<a.length();i++)if(a.getJSONObject(i).getInt("id")==d)return true;return false;}
 public Bundle call(String method,String arg,Bundle extra){Bundle out=new Bundle();try{JSONObject r=new JSONObject();
  if(method.equals("primary_tree")||method.equals("primary_info")||method.equals("primary_text")){r=PrimaryDisplay.call(this,method,arg);}
  else if(method.equals("scope_tree")||method.equals("scope_action")){r=ScopeDisplay.call(this,method,arg);}
  else if(method.equals("heartbeat")){
   String held=null;
   if(arg!=null){
    JSONArray items=new JSONObject(arg).optJSONArray("held");StringBuilder ids=new StringBuilder(",");
    if(items!=null)for(int i=0;i<items.length();i++)ids.append(items.getInt(i)).append(",");
    held=ids.toString();
   }
   heartbeat(getContext(),held);r.put("ok",true);
  }
  else if(method.equals("publish")){
   JSONArray a=new JSONArray(arg);
   for(int i=0;i<a.length();i++)if(a.getJSONObject(i).getInt("id")<=0)throw new Exception("main screen forbidden");
   registry(getContext(),a,true);
   getContext().getSystemService(NotificationManager.class).cancelAll();notifyAll(getContext());r.put("ok",true);
  }
  else if(method.equals("status")){r=status(getContext());}
  else if(method.equals("clear")){
   JSONArray a=registry(getContext(),new JSONArray(),false);
   NotificationManager nm=getContext().getSystemService(NotificationManager.class);
   for(int i=0;i<a.length();i++)nm.cancel(a.getJSONObject(i).getInt("id"));
   if(Access.live!=null)Access.live.refreshIsland();r.put("ok",true);
  }
  else {JSONObject q=new JSONObject(arg);int d=q.getInt("display");if(!allowed(d))throw new Exception("display not authorized");if(Access.live==null)throw new Exception("service disconnected");
   List<AccessibilityWindowInfo> windows=Access.live.getWindowsOnAllDisplays().get(d);JSONArray nodes=new JSONArray();List<AccessibilityNodeInfo> refs=new ArrayList<>();
   readDisplayWindows(windows,d,nodes,refs);
   String snapshot=android.util.Base64.encodeToString(java.security.MessageDigest.getInstance("SHA-256").digest(nodes.toString().getBytes("UTF-8")),android.util.Base64.NO_WRAP);
   if(method.equals("tree")){r.put("display",d);r.put("nodes",nodes);r.put("snapshot",snapshot);r.put("control_epoch",prefs(getContext()).getLong("control_epoch",0));}
   else if(method.equals("action")){if(blocked(getContext(),d))throw new Exception("human takeover");String text=q.optString("text","");String view=q.optString("view","");String desc=q.optString("description","");List<AccessibilityNodeInfo> matches=new ArrayList<>();for(AccessibilityNodeInfo n:refs)if((!text.isEmpty()&&text.contentEquals(n.getText()==null?"":n.getText()))||(!view.isEmpty()&&view.equals(n.getViewIdResourceName()))||(!desc.isEmpty()&&desc.contentEquals(n.getContentDescription()==null?"":n.getContentDescription())))matches.add(n);
    if(q.has("target")){JSONObject expected=q.getJSONObject("target");matches.clear();for(int i=0;i<nodes.length();i++){JSONObject actual=nodes.getJSONObject(i);boolean same=true;Iterator<String> keys=expected.keys();while(keys.hasNext()){String key=keys.next();if(!String.valueOf(expected.opt(key)).equals(String.valueOf(actual.opt(key)))){same=false;break;}}if(same)matches.add(refs.get(i));}}
    else if(q.has("node")){if(!snapshot.equals(q.getString("snapshot")))throw new Exception("stale observation");int idx=q.getInt("node");if(idx<0||idx>=refs.size())throw new Exception("invalid node");matches.clear();matches.add(refs.get(idx));}
    if(matches.size()!=1)throw new Exception("target count "+matches.size());AccessibilityNodeInfo n=matches.get(0);if(!n.isEnabled()||!n.isVisibleToUser()||n.isPassword())throw new Exception("disabled hidden or password node");String action=q.getString("action");boolean ok;
    if(action.equals("click")){while(n!=null&&!n.isClickable())n=n.getParent();if(n==null)throw new Exception("not clickable");ok=n.performAction(AccessibilityNodeInfo.ACTION_CLICK);}
    else if(action.equals("text")){Bundle b=new Bundle();b.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,q.getString("value"));ok=n.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT,b);}else if(action.equals("scroll_forward")){ok=n.performAction(AccessibilityNodeInfo.ACTION_SCROLL_FORWARD);}else if(action.equals("scroll_backward")){ok=n.performAction(AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD);}else if(action.equals("ime_enter")){ok=n.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.getId());}else throw new Exception("unknown action");r.put("dispatched",ok);r.put("verify_required",true);
   }else throw new Exception("unknown method");
  }out.putString("result",r.toString());
 }catch(Exception e){out.putString("error",e.toString());}return out;}
 // Read the visible navigation alongside the feed. A depth-first walk of one
 // preloaded feed can exhaust the transport budget before reaching its tabs.
 private static final int DISPLAY_NODE_LIMIT = 501;
 private void readDisplayWindows(List<AccessibilityWindowInfo> windows, int display,
                                 JSONArray nodes, List<AccessibilityNodeInfo> refs) throws Exception {
  if (windows == null) return;
  ArrayDeque<AccessibilityNodeInfo> visible = new ArrayDeque<>();
  ArrayDeque<AccessibilityNodeInfo> hidden = new ArrayDeque<>();
  for (AccessibilityWindowInfo window : windows) {
   if (window.getDisplayId() != display || window.getType() == AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY) continue;
   AccessibilityNodeInfo root = window.getRoot();
   if (root != null) visible.addLast(root);
  }
  while (refs.size() < DISPLAY_NODE_LIMIT && (!visible.isEmpty() || !hidden.isEmpty())) {
   AccessibilityNodeInfo n = visible.isEmpty() ? hidden.removeFirst() : visible.removeFirst();
   appendNode(n, nodes, refs);
   for (int i = 0; i < n.getChildCount() && i < DISPLAY_NODE_LIMIT; i++) {
    AccessibilityNodeInfo child = n.getChild(i);
    if (child == null) continue;
    ArrayDeque<AccessibilityNodeInfo> queue = child.isVisibleToUser() ? visible : hidden;
    if (queue.size() < DISPLAY_NODE_LIMIT) queue.addLast(child);
   }
  }
 }
 private void appendNode(AccessibilityNodeInfo n,JSONArray arr,List<AccessibilityNodeInfo> refs)throws Exception{
  Rect b=new Rect();n.getBoundsInScreen(b);JSONObject j=new JSONObject();j.put("node",refs.size());j.put("package",String.valueOf(n.getPackageName()));j.put("class",String.valueOf(n.getClassName()));j.put("enabled",n.isEnabled());j.put("visible",n.isVisibleToUser());j.put("scrollable",n.isScrollable());j.put("password",n.isPassword());j.put("text",n.isPassword()?"[redacted]":String.valueOf(n.getText()));j.put("view",n.getViewIdResourceName());j.put("description",String.valueOf(n.getContentDescription()));j.put("clickable",n.isClickable());j.put("editable",n.isEditable());j.put("selected",n.isSelected());j.put("checked",n.isChecked());j.put("bounds",new JSONArray(new int[]{b.left,b.top,b.right,b.bottom}));
  if (!n.isPassword() && n.isEditable() && "com.xingin.xhs".contentEquals(String.valueOf(n.getPackageName()))) {
   JSONArray ranges = new JSONArray();
   CharSequence value = n.getText();
   if (value instanceof android.text.Spanned) {
    android.text.Spanned styled = (android.text.Spanned)value;
    for (android.text.style.ClickableSpan span : styled.getSpans(0, styled.length(), android.text.style.ClickableSpan.class)) {
     ranges.put(new JSONArray().put(styled.getSpanStart(span)).put(styled.getSpanEnd(span)));
    }
   }
   j.put("clickable_ranges", ranges);
  }
  arr.put(j);refs.add(n);
 }
 void walk(AccessibilityNodeInfo n,JSONArray arr,List<AccessibilityNodeInfo> refs,int depth)throws Exception{if(depth>40||refs.size()>500)return;appendNode(n,arr,refs);for(int i=0;i<n.getChildCount();i++){AccessibilityNodeInfo child=n.getChild(i);if(child!=null)walk(child,arr,refs,depth+1);}}
 public Cursor query(Uri u,String[] p,String s,String[] a,String o){return null;}public String getType(Uri u){return null;}public Uri insert(Uri u,ContentValues v){return null;}public int delete(Uri u,String s,String[] a){return 0;}public int update(Uri u,ContentValues v,String s,String[] a){return 0;}
}
