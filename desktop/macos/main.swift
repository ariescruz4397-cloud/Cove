import Cocoa
import WebKit
import CryptoKit

// macOS 14+ supplies separate persistent WebKit stores keyed by UUID.
let defaultOrigin = "https://192.168.100.92:8445"
func validate(_ raw: String) -> URL? {
    let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard s.range(of: #"^https://[0-9]{1,3}(\.[0-9]{1,3}){3}(:[1-9][0-9]{0,4})?/?$"#, options: .regularExpression) != nil,
          let url = URL(string: s), let host = url.host, (1...65535).contains(url.port ?? 443) else {return nil}
    let ip = host.split(separator: ".").compactMap { UInt8($0) }
    guard ip.count == 4, host == ip.map({String($0)}).joined(separator:"."),
          ip[0] == 10 || (ip[0] == 172 && (16...31).contains(ip[1])) || (ip[0] == 192 && ip[1] == 168) else {return nil}
    let port = url.port.map { ":\($0)" } ?? ""
    let canonical = "https://" + host + port
    guard s == canonical || s == canonical + "/" else {return nil}
    return URL(string:"https://" + host + (url.port == 443 ? "" : port))
}

@MainActor
final class Client: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var web: WKWebView?
    var origin: URL?
    var generation = 0
    let address = NSTextField(labelWithString:"")
    let message = NSTextField(wrappingLabelWithString:"Connecting to Cove…")
    let body = NSView()
    let cover = NSStackView()
    var retry: NSButton!
    var timeout: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        let menu = NSMenu()
        let item = NSMenuItem()
        menu.addItem(item)
        item.submenu = NSMenu()
        item.submenu?.addItem(withTitle:"Quit Cove", action:#selector(NSApplication.terminate(_:)), keyEquivalent:"q")
        let edit = NSMenuItem()
        menu.addItem(edit)
        edit.submenu = NSMenu(title:"Edit")
        for (name, key, selector) in [("Undo","z","undo:"),("Cut","x","cut:"),("Copy","c","copy:"),("Paste","v","paste:"),("Select All","a","selectAll:")] {
            edit.submenu?.addItem(withTitle:name,action:NSSelectorFromString(selector),keyEquivalent:key)
        }
        NSApp.mainMenu = menu
        window = NSWindow(contentRect:NSRect(x:0,y:0,width:1160,height:760),styleMask:[.titled,.closable,.miniaturizable,.resizable],backing:.buffered,defer:false)
        window.title = "Cove"
        window.minSize = NSSize(width:680,height:490)
        let view = window.contentView!
        let bar = NSStackView()
        for (name, action) in [("Back",#selector(back)),("Forward",#selector(forward)),("Home",#selector(home)),("Reload",#selector(reload))] {
            bar.addArrangedSubview(NSButton(title:name,target:self,action:action))
        }
        address.textColor = .secondaryLabelColor
        address.setContentHuggingPriority(.defaultLow,for:.horizontal)
        bar.addArrangedSubview(address)
        bar.addArrangedSubview(NSButton(title:"Server",target:self,action:#selector(configure)))
        for v in [bar,body] { v.translatesAutoresizingMaskIntoConstraints=false;view.addSubview(v) }
        retry = NSButton(title:"Try again",target:self,action:#selector(connect))
        cover.orientation = .vertical
        cover.spacing = 16
        cover.translatesAutoresizingMaskIntoConstraints=false
        cover.addArrangedSubview(message)
        cover.addArrangedSubview(retry)
        body.addSubview(cover)
        NSLayoutConstraint.activate([
            bar.leadingAnchor.constraint(equalTo:view.leadingAnchor,constant:14),bar.trailingAnchor.constraint(equalTo:view.trailingAnchor,constant:-14),
            bar.topAnchor.constraint(equalTo:view.topAnchor),bar.heightAnchor.constraint(equalToConstant:48),
            body.topAnchor.constraint(equalTo:bar.bottomAnchor),body.bottomAnchor.constraint(equalTo:view.bottomAnchor),
            body.leadingAnchor.constraint(equalTo:view.leadingAnchor),body.trailingAnchor.constraint(equalTo:view.trailingAnchor),
            cover.centerXAnchor.constraint(equalTo:body.centerXAnchor),cover.centerYAnchor.constraint(equalTo:body.centerYAnchor),
            cover.widthAnchor.constraint(lessThanOrEqualTo:body.widthAnchor,constant:-48)])
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps:true)
        origin = validate(UserDefaults.standard.string(forKey:"server") ?? defaultOrigin)
        connect()
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender:NSApplication)->Bool {true}
    @objc func back(){web?.goBack()}
    @objc func forward(){web?.goForward()}
    @objc func reload(){web?.reload()}
    @objc func home(){if let url=origin {web?.load(URLRequest(url:url))}}
    @objc func configure(){
        let dialog = NSAlert()
        dialog.messageText="Private HTTPS server"
        dialog.informativeText="Use a private IPv4 address and optional port. Switching servers reloads Cove with a separate sign-in."
        let field = NSTextField(frame:NSRect(x:0,y:0,width:350,height:26))
        field.stringValue=origin?.absoluteString ?? defaultOrigin
        dialog.accessoryView=field
        dialog.addButton(withTitle:"Connect")
        dialog.addButton(withTitle:"Cancel")
        while dialog.runModal() == .alertFirstButtonReturn {
            if let next=validate(field.stringValue) {
                UserDefaults.standard.set(next.absoluteString,forKey:"server")
                origin=next
                connect()
                break
            }
            dialog.informativeText="Enter a trusted private HTTPS IPv4 origin without a path or credentials."
        }
    }
    func local(_ url:URL)->Bool {
        guard let origin=origin else {return false}
        return url.scheme=="https" && url.host==origin.host && (url.port ?? 443)==(origin.port ?? 443) && url.user==nil && url.password==nil
    }
    func problem(_ text:String){
        timeout?.invalidate()
        web?.isHidden=true
        cover.isHidden=false
        retry.isHidden=false
        message.stringValue=text
    }
    @objc func connect(){
        generation+=1
        let id=generation
        timeout?.invalidate()
        web?.stopLoading()
        web?.removeFromSuperview()
        web=nil
        guard let origin=origin,let host=origin.host else {problem("Choose a private HTTPS server.");return}
        address.stringValue=origin.absoluteString
        cover.isHidden=false
        retry.isHidden=true
        message.stringValue="Connecting to Cove…"
        let port=origin.port.map{":\($0)"} ?? "(:443)?"
        let allowed="^(https|wss)://"+host.replacingOccurrences(of:".",with:"\\.")+port+"/"
        let rules:[[String:Any]]=[
            ["trigger":["url-filter":"^(http|https|ws|wss)://"],"action":["type":"block"]],
            ["trigger":["url-filter":allowed],"action":["type":"ignore-previous-rules"]]]
        guard let data=try? JSONSerialization.data(withJSONObject:rules),let json=String(data:data,encoding:.utf8) else {problem("Could not create network policy.");return}
        let digest = Array(SHA256.hash(data:Data(origin.absoluteString.utf8)))
        let uuid=UUID(uuid:(digest[0],digest[1],digest[2],digest[3],digest[4],digest[5],digest[6],digest[7],digest[8],digest[9],digest[10],digest[11],digest[12],digest[13],digest[14],digest[15]))
        WKContentRuleListStore.default().compileContentRuleList(forIdentifier:uuid.uuidString,encodedContentRuleList:json){[weak self] list,_ in
            guard let self=self,id==self.generation else {return}
            guard let list=list else {self.problem("Network policy unavailable.");return}
            let config=WKWebViewConfiguration()
            config.websiteDataStore=WKWebsiteDataStore(forIdentifier:uuid)
            config.userContentController.add(list)
            config.preferences.javaScriptCanOpenWindowsAutomatically=false
            let page=WKWebView(frame:self.body.bounds,configuration:config)
            page.navigationDelegate=self
            page.uiDelegate=self
            page.autoresizingMask=[.width,.height]
            page.isHidden=true
            self.body.addSubview(page,positioned:.below,relativeTo:self.cover)
            self.web=page
            page.load(URLRequest(url:origin,timeoutInterval:30))
        }
        timeout=Timer.scheduledTimer(withTimeInterval:35,repeats:false){[weak self] _ in
            DispatchQueue.main.async {
                guard let self=self,id==self.generation else {return}
                self.web?.stopLoading()
                self.problem("Connection timed out. Check the private network.")
            }
        }
    }
    func webView(_ view:WKWebView,decidePolicyFor action:WKNavigationAction,decisionHandler:@escaping(WKNavigationActionPolicy)->Void) {
        guard view===web,let url=action.request.url else {decisionHandler(.cancel);return}
        if local(url) {
            if action.targetFrame==nil {decisionHandler(.cancel);if action.navigationType == .linkActivated {view.load(action.request)}}
            else {decisionHandler(.allow)}
            return
        }
        if action.targetFrame?.isMainFrame == false && (["about:blank","about:srcdoc"].contains(url.absoluteString) || url.absoluteString.hasPrefix("blob:"+address.stringValue+"/")) {decisionHandler(.allow);return}
        decisionHandler(.cancel)
        if action.navigationType == .linkActivated && action.sourceFrame.isMainFrame && url.scheme=="https" && url.user==nil && url.password==nil,
           let host=url.host,host.contains("."),host.contains(where:{$0.isLetter}),!url.path.contains("/managed-app/") {
            let alert=NSAlert()
            alert.messageText="Open \(host) in your browser?"
            alert.addButton(withTitle:"Cancel")
            alert.addButton(withTitle:"Open")
            if alert.runModal() == .alertSecondButtonReturn {NSWorkspace.shared.open(url)}
        }
    }
    func webView(_ view:WKWebView,decidePolicyFor response:WKNavigationResponse,decisionHandler:@escaping(WKNavigationResponsePolicy)->Void){
        if response.isForMainFrame, let http=response.response as? HTTPURLResponse, http.statusCode>=400 {
            decisionHandler(.cancel)
            if view===web {problem("Server returned HTTP \(http.statusCode).")}
        } else {decisionHandler(response.canShowMIMEType ? .allow : .cancel)}
    }
    func webView(_ view:WKWebView,didFinish navigation:WKNavigation!){
        guard view===web,let url=view.url,local(url) else{return}
        timeout?.invalidate()
        view.isHidden=false
        cover.isHidden=true
    }
    func webView(_ view:WKWebView,didFailProvisionalNavigation navigation:WKNavigation!,withError error:Error){
        if view===web && (error as NSError).code != NSURLErrorCancelled {problem("Check your network, server address and certificate.")}
    }
    func webView(_ view:WKWebView,didFail navigation:WKNavigation!,withError error:Error){webView(view,didFailProvisionalNavigation:navigation,withError:error)}
    func webViewWebContentProcessDidTerminate(_ view:WKWebView){if view===web {problem("Cove stopped responding.")}}
    func webView(_ webView:WKWebView,requestMediaCapturePermissionFor origin:WKSecurityOrigin,initiatedByFrame frame:WKFrameInfo,type:WKMediaCaptureType,decisionHandler:@escaping(WKPermissionDecision)->Void){decisionHandler(.deny)}
    func webView(_ webView:WKWebView,runJavaScriptConfirmPanelWithMessage text:String,initiatedByFrame frame:WKFrameInfo,completionHandler:@escaping(Bool)->Void) {
        guard frame.isMainFrame, let url=frame.request.url,local(url) else {completionHandler(false);return}
        let dialog=NSAlert()
        dialog.messageText="Confirm in Cove"
        dialog.informativeText=String(text.prefix(2048))
        dialog.addButton(withTitle:"Cancel")
        dialog.addButton(withTitle:"Confirm")
        dialog.beginSheetModal(for:window){result in completionHandler(result == .alertSecondButtonReturn)}
    }
    func webView(_ webView:WKWebView,runOpenPanelWith parameters:WKOpenPanelParameters,initiatedByFrame frame:WKFrameInfo,completionHandler:@escaping([URL]?)->Void) {
        guard frame.isMainFrame,let origin=frame.request.url,local(origin) else {completionHandler(nil);return}
        let panel=NSOpenPanel()
        panel.allowsMultipleSelection=parameters.allowsMultipleSelection
        panel.beginSheetModal(for:window){r in completionHandler(r == .OK ? panel.urls : nil)}
    }
}
let app=NSApplication.shared
let client=Client()
app.setActivationPolicy(.regular)
app.delegate=client
app.run()
