package dev.mopu.multiscreen;
import android.accessibilityservice.AccessibilityService;
import android.view.accessibility.AccessibilityEvent;
public class Access extends AccessibilityService {
 public static volatile Access live;
 TaskIsland island;
 void refreshIsland(){if(island!=null)island.request();}
 protected void onServiceConnected(){ScopeDisplay.reset();live=this;island=new TaskIsland(this);}
 public void onAccessibilityEvent(AccessibilityEvent e){try{ScopeDisplay.watch(this,e);}catch(RuntimeException ignored){}}
 public void onInterrupt(){}
 public void onDestroy(){if(island!=null)island.close();live=null;super.onDestroy();}
}
