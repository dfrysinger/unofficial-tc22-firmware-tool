// Unofficial TC22 Firmware Tool: a small native window around the editor.
//
// Built locally by "Make Mac App.command" (no downloaded binary, so no signing or
// notarization). The app starts the editor (tc22_editor.py) as its own child
// process and shows its page in a WKWebView. Starting the editor itself matters:
// macOS privacy protection lets the flasher open the station's disk only if the app
// it runs under has Full Disk Access, so the grant goes to this app alone.

import Cocoa
import UniformTypeIdentifiers
import WebKit

let port = 8765  // fixed, so the page's saved firmware and settings survive restarts
let logURL = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Logs/Unofficial TC22 Firmware Tool.log")

final class AppDelegate: NSObject, NSApplicationDelegate, WKUIDelegate, WKNavigationDelegate, WKDownloadDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    var editor: Process?
    var log: FileHandle?
    var output = ""
    var ready = false
    var pendingFile: URL?  // a theme or firmware file opened from Finder, waiting for the editor page
    var deliveryTries = 0

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        webView = WKWebView(frame: .zero, configuration: config)
        webView.uiDelegate = self
        webView.navigationDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1180, height: 900),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Unofficial TC22 Firmware Tool"
        window.appearance = NSAppearance(named: .darkAqua)
        window.backgroundColor = NSColor(red: 0x11 / 255.0, green: 0x15 / 255.0, blue: 0x1a / 255.0, alpha: 1)
        window.contentView = webView
        window.setFrameAutosaveName("main")
        if !window.setFrameUsingName("main") { window.center() }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        showPlaceholder()
        startEditor()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    // MARK: - Files opened from Finder or File > Open: share images (a theme inside) and firmware

    static let openable: Set<String> = ["png", "gbn", "bin", "zip"]

    func application(_ application: NSApplication, open urls: [URL]) {
        guard let file = urls.last(where: { Self.openable.contains($0.pathExtension.lowercased()) }) else { return }
        open(file)
    }

    func open(_ file: URL) {
        pendingFile = file
        deliveryTries = 0
        window?.makeKeyAndOrderFront(nil)
        deliverFile()
    }

    @objc func openDocument(_ sender: Any?) {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = Self.openable.compactMap { UTType(filenameExtension: $0) }
        panel.canChooseDirectories = false
        panel.message = "Choose a theme's share image, or firmware (.gbn, .bin or .zip)"
        panel.beginSheetModal(for: window) { [weak self] response in
            guard response == .OK, let file = panel.url else { return }
            self?.open(file)
        }
    }

    // The page takes it from here (tc22OpenFile in tc22_editor.html). While the editor is
    // still starting it answers false, and the file is offered again shortly, for up to 30 s.
    func deliverFile() {
        guard let file = pendingFile, ready, webView?.url?.host == "127.0.0.1", !webView.isLoading else { return }
        pendingFile = nil
        guard let data = try? Data(contentsOf: file), data.count <= 20 * 1024 * 1024 else {
            let alert = NSAlert()
            alert.messageText = "Couldn't open \(file.lastPathComponent)"
            alert.informativeText = "The file couldn't be read, or it's too large."
            return alert.beginSheetModal(for: window) { _ in }
        }
        let name = (try? String(data: JSONEncoder().encode(file.lastPathComponent), encoding: .utf8)) ?? "\"file\""
        webView.evaluateJavaScript("window.tc22OpenFile(\(name), \"\(data.base64EncodedString())\")") { [weak self] result, _ in
            guard let self, (result as? Bool) != true, self.pendingFile == nil, self.deliveryTries < 60 else { return }
            self.deliveryTries += 1
            self.pendingFile = file
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { self.deliverFile() }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let editor, editor.isRunning {
            editor.terminate()
            editor.waitUntilExit()
        }
    }

    // MARK: - The editor process

    func startEditor() {
        guard let project = Bundle.main.object(forInfoDictionaryKey: "TC22ProjectDir") as? String else {
            return showMessage("Can't find the project folder", "Rebuild the app with Make Mac App.command.")
        }
        let launcher = URL(fileURLWithPath: project).appendingPathComponent("TC22 Theme Editor.command")
        guard FileManager.default.isExecutableFile(atPath: launcher.path) else {
            return showMessage("Can't find the project folder",
                               "Expected it at \(project). If you moved it, run Make Mac App.command again there.")
        }
        FileManager.default.createFile(atPath: logURL.path, contents: nil)
        log = try? FileHandle(forWritingTo: logURL)

        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/zsh")
        process.arguments = [launcher.path, "--port", String(port), "--no-browser"]
        process.currentDirectoryURL = URL(fileURLWithPath: project)
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty else { return }
            self?.log?.write(data)
            let text = String(decoding: data, as: UTF8.self)
            DispatchQueue.main.async { self?.received(text) }
        }
        process.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async { self?.editorStopped() }
        }
        do {
            try process.run()
            editor = process
        } catch {
            showMessage("Couldn't start the editor", error.localizedDescription)
        }
    }

    // The loading page lives in the project (macos/loading.html), so it can change
    // without rebuilding the app. It matches the editor's own loading view.
    func showPlaceholder() {
        guard let project = Bundle.main.object(forInfoDictionaryKey: "TC22ProjectDir") as? String else { return }
        let folder = URL(fileURLWithPath: project).appendingPathComponent("macos")
        let page = folder.appendingPathComponent("loading.html")
        if FileManager.default.fileExists(atPath: page.path) {
            webView.loadFileURL(page, allowingReadAccessTo: folder)
        } else {
            showMessage("Starting…", "")
        }
    }

    var partialLine = ""
    var status: (text: String, fraction: Double?)?

    func applyStatus() {
        guard let status, !ready, webView.url?.isFileURL == true else { return }
        let text = (try? String(data: JSONEncoder().encode(status.text), encoding: .utf8)) ?? "\"\""
        let fraction = status.fraction.map { String($0) } ?? "null"
        webView.evaluateJavaScript("setStatus(\(text), \(fraction))")
    }

    func received(_ text: String) {
        // The launcher reports setup steps as "@status <fraction|-> <text>" lines.
        let lines = (partialLine + text).components(separatedBy: "\n")
        partialLine = lines.last ?? ""
        for line in lines.dropLast() where line.hasPrefix("@status ") {
            let parts = line.dropFirst(8).split(separator: " ", maxSplits: 1)
            if parts.count == 2 {
                status = (String(parts[1]), Double(parts[0]))
                applyStatus()
            }
        }
        output = String((output + text).suffix(4000))
        if !ready, output.contains("Open http://127.0.0.1:\(port)/") {
            ready = true
            openEditor()
        }
    }

    let editorURL = URL(string: "http://127.0.0.1:\(port)/")!

    func openEditor() {
        webView.load(URLRequest(url: editorURL))
    }

    // The placeholder page can still be loading when the editor comes up, and a load
    // issued then can be dropped, so finish-or-fail of any other page retries it.
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if ready, webView.url?.host != "127.0.0.1" { openEditor() } else { applyStatus() }
        deliverFile()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        guard ready, (error as NSError).code != NSURLErrorCancelled else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in self?.openEditor() }
    }

    func editorStopped() {
        guard !ready else { return NSApp.terminate(nil) }
        var detail = output.trimmingCharacters(in: .whitespacesAndNewlines)
        if detail.contains("Address already in use") {
            detail = "Another copy of the editor is already running on port \(port). Quit it and open this app again."
        }
        showMessage("The editor stopped", detail.isEmpty ? "See \(logURL.path)." : detail)
    }

    func showMessage(_ title: String, _ detail: String) {
        func escape(_ s: String) -> String {
            s.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        }
        webView.loadHTMLString("""
            <html><body style="font: 15px -apple-system; background:#111418; color:#c9d3dc;
            display:flex; align-items:center; justify-content:center; height:90vh; margin:0">
            <div style="max-width:560px"><h2 style="color:#eef3f8">\(escape(title))</h2>
            <pre style="white-space:pre-wrap; font: 13px ui-monospace">\(escape(detail))</pre></div></body></html>
            """, baseURL: nil)
    }

    // MARK: - Web view: file picker, downloads, outside links

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = false
        panel.beginSheetModal(for: window) { response in
            completionHandler(response == .OK ? panel.urls : nil)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        // A file dropped where the page didn't take it makes WebKit load it, which would end in a
        // "Save as" sheet. Open it like a file opened from Finder instead (or ignore it).
        if let url = action.request.url, url.isFileURL {
            decisionHandler(.cancel)
            if Self.openable.contains(url.pathExtension.lowercased()) { open(url) }
            return
        }
        if action.shouldPerformDownload { return decisionHandler(.download) }
        if let url = action.request.url, let host = url.host, host != "127.0.0.1",
           ["http", "https"].contains(url.scheme ?? "") {
            NSWorkspace.shared.open(url)  // links to download pages open in the browser
            return decisionHandler(.cancel)
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        decisionHandler(response.canShowMIMEType ? .allow : .download)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedFilename
        panel.beginSheetModal(for: window) { result in
            guard result == .OK, let url = panel.url else { return completionHandler(nil) }
            try? FileManager.default.removeItem(at: url)  // the save panel already confirmed replacing it
            completionHandler(url)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        alert.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    // MARK: - Menus (File > Open for share images and firmware; Edit makes copy and paste work in text fields)

    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Hide Unofficial TC22 Firmware Tool", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit Unofficial TC22 Firmware Tool", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)

        let fileItem = NSMenuItem()
        let file = NSMenu(title: "File")
        file.addItem(withTitle: "Open…", action: #selector(openDocument(_:)), keyEquivalent: "o")
        fileItem.submenu = file
        main.addItem(fileItem)

        let editItem = NSMenuItem()
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        main.addItem(editItem)

        let viewItem = NSMenuItem()
        let view = NSMenu(title: "View")
        view.addItem(withTitle: "Reload", action: #selector(reload), keyEquivalent: "r")
        viewItem.submenu = view
        main.addItem(viewItem)

        let windowItem = NSMenuItem()
        let windowMenu = NSMenu(title: "Window")
        windowMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        windowItem.submenu = windowMenu
        main.addItem(windowItem)
        NSApp.mainMenu = main
        NSApp.windowsMenu = windowMenu
    }

    @objc func reload() { webView.reload() }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
