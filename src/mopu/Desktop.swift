import Cocoa
import WebKit

final class PhoneApp: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var origin: URL?
    var recovering = false
    var probing = false
    var needsPage = true
    var nextRecovery = Date.distantPast
    var healthTimer: Timer?
    let healthSession = URLSession(configuration: .ephemeral)

    func settings() throws -> [String:String] {
        let file = Bundle.main.url(forResource:"launch",withExtension:"json")!
        return try JSONSerialization.jsonObject(with:Data(contentsOf:file)) as! [String:String]
    }
    // The native watchdog survives a dead/stalled WebView and a stopped server.
    // It only starts the console; it never connects USB or hands control to an agent.
    func checkHealth() {
        guard !recovering && !probing else { return }
        do {
            let config = try settings()
            let file = URL(fileURLWithPath:config["state"]!).appendingPathComponent("endpoint.json")
            let endpoint = try JSONSerialization.jsonObject(with:Data(contentsOf:file)) as! [String:Any]
            guard let address=endpoint["url"] as? String, let url=URL(string:address),
                  url.scheme == "http", url.host == "127.0.0.1", let token=endpoint["token"] as? String else {
                startConsole(); return
            }
            var request=URLRequest(url:url.appendingPathComponent("api/state"),cachePolicy:.reloadIgnoringLocalCacheData,timeoutInterval:3)
            request.setValue(token,forHTTPHeaderField:"X-Phone-Token")
            probing=true
            healthSession.dataTask(with:request) { _, response, error in
                DispatchQueue.main.async {
                    self.probing=false
                    if error != nil || (response as? HTTPURLResponse)?.statusCode != 200 {
                        self.startConsole()
                    } else if self.needsPage || self.origin != url {
                        self.origin=url; self.needsPage=false
                        self.web.load(URLRequest(url:url,cachePolicy:.reloadIgnoringLocalCacheData))
                    }
                }
            }.resume()
        } catch { startConsole() }
    }
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        let menu = NSMenu()
        let appItem = NSMenuItem(); menu.addItem(appItem)
        let appMenu = NSMenu(); appItem.submenu = appMenu
        appMenu.addItem(withTitle: "关于 Mopu", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 Mopu", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let editItem = NSMenuItem(); menu.addItem(editItem)
        let edit = NSMenu(title:"编辑"); editItem.submenu = edit
        for (title, selector, key) in [("剪切","cut:","x"),("复制","copy:","c"),("粘贴","paste:","v"),("全选","selectAll:","a")] {
            edit.addItem(withTitle:title,action:Selector(selector),keyEquivalent:key)
        }
        let viewItem = NSMenuItem(); menu.addItem(viewItem)
        let view = NSMenu(title:"视图"); viewItem.submenu = view
        let reload = view.addItem(withTitle:"重新加载控制台",action:#selector(reloadConsole(_:)),keyEquivalent:"r")
        reload.target = self
        NSApp.mainMenu = menu
        window = NSWindow(contentRect:NSRect(x:0,y:0,width:1280,height:850),styleMask:[.titled,.closable,.miniaturizable,.resizable],backing:.buffered,defer:false)
        window.title = "Mopu"
        window.minSize = NSSize(width:850,height:640)
        window.setFrameAutosaveName("PhoneHarnessWindow")
        window.appearance = NSAppearance(named:.aqua)
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        web = WKWebView(frame:window.contentView!.bounds,configuration:config)
        web.autoresizingMask = [.width,.height]; web.navigationDelegate = self
        window.contentView = web
        window.center(); window.makeKeyAndOrderFront(nil); NSApp.activate(ignoringOtherApps:true)
        web.loadHTMLString("<body style='background:#f8f9f7;color:#72776f;font:18px -apple-system;padding:60px'>正在启动 Mopu…</body>",baseURL:nil)
        startConsole()
        healthTimer=Timer.scheduledTimer(withTimeInterval:5,repeats:true) { [weak self] _ in self?.checkHealth() }
        NSWorkspace.shared.notificationCenter.addObserver(self,selector:#selector(didWake(_:)),name:NSWorkspace.didWakeNotification,object:nil)
    }
    @objc func reloadConsole(_ sender:Any?) { startConsole(manual:true) }
    @objc func didWake(_ notification:Notification) { checkHealth() }
    func startConsole(manual:Bool = false) {
        guard !recovering && (manual || Date() >= nextRecovery) else { return }
        recovering=true; nextRecovery=Date().addingTimeInterval(15)
        DispatchQueue.global(qos:.userInitiated).async {
            do {
                let config = try self.settings()
                let proc = Process(); proc.executableURL = URL(fileURLWithPath:config["python"]!)
                proc.arguments = ["-m","mopu.cli","--state",config["state"]!,"url"]
                let pipe = Pipe(); proc.standardOutput = pipe; proc.standardError = pipe
                try proc.run()
                let timeout=DispatchWorkItem { if proc.isRunning { proc.terminate() } }
                DispatchQueue.global().asyncAfter(deadline:.now()+12,execute:timeout)
                let data=pipe.fileHandleForReading.readDataToEndOfFile(); proc.waitUntilExit(); timeout.cancel()
                let result=String(data:data,encoding:.utf8)?.trimmingCharacters(in:.whitespacesAndNewlines) ?? ""
                guard proc.terminationStatus == 0, let url=URL(string:result), url.scheme == "http", url.host == "127.0.0.1" else {
                    throw NSError(domain:"PhoneHarness",code:1,userInfo:[NSLocalizedDescriptionKey:"本地服务暂不可用，正在自动重试。"])
                }
                DispatchQueue.main.async {
                    self.recovering=false; self.needsPage=false; self.origin=url
                    self.web.load(URLRequest(url:url,cachePolicy:.reloadIgnoringLocalCacheData))
                }
            } catch { DispatchQueue.main.async {
                self.recovering=false; self.needsPage=true
                self.window.title="Mopu · 正在恢复连接"
                if manual {
                    let alert=NSAlert(); alert.messageText="控制台暂不可用";alert.informativeText="将自动重试连接。";alert.runModal()
                }
            }}
        }
    }
    func webView(_ webView:WKWebView, didFinish navigation:WKNavigation!) {
        needsPage=false; window.title="Mopu"
    }
    func webView(_ webView:WKWebView, didFailProvisionalNavigation navigation:WKNavigation!, withError error:Error) {
        if (error as NSError).code != NSURLErrorCancelled { needsPage=true }
    }
    func webView(_ webView:WKWebView, didFail navigation:WKNavigation!, withError error:Error) {
        if (error as NSError).code != NSURLErrorCancelled { needsPage=true }
    }
    func webViewWebContentProcessDidTerminate(_ webView:WKWebView) { needsPage=true; checkHealth() }
    func webView(_ webView:WKWebView, decidePolicyFor action:WKNavigationAction,decisionHandler:@escaping (WKNavigationActionPolicy)->Void) {
        guard let url=action.request.url else { decisionHandler(.cancel); return }
        let local = url.scheme == "http" && url.host == origin?.host && url.port == origin?.port
        decisionHandler(local || (origin == nil && url.scheme == "about") ? .allow : .cancel)
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender:NSApplication)->Bool { true }
}
let app = NSApplication.shared
let delegate = PhoneApp(); app.delegate=delegate; app.run()
