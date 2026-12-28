// Офис агентов: окно-приложение. Запускает server.py из ресурсов и показывает его страницу.
import Cocoa
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    private var window: NSWindow!
    private var web: WKWebView!
    private var server: Process?
    private var pinItem: NSMenuItem!
    private var output = ""
    private var loaded = false

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        buildWindow()
        startServer()
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { true }
    func applicationWillTerminate(_ note: Notification) { server?.terminate() }

    private func buildWindow() {
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1320, height: 820),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Офис агентов"
        window.minSize = NSSize(width: 760, height: 520)
        window.appearance = NSAppearance(named: .darkAqua)
        window.backgroundColor = NSColor(red: 0.08, green: 0.08, blue: 0.11, alpha: 1)
        window.center()
        window.setFrameAutosaveName("AgentOfficeWindow")
        web = WKWebView(frame: window.contentView!.bounds, configuration: WKWebViewConfiguration())
        web.autoresizingMask = [.width, .height]
        web.navigationDelegate = self
        web.setValue(false, forKey: "drawsBackground")
        window.contentView!.addSubview(web)
        setPinned(UserDefaults.standard.bool(forKey: "pinned"))
        window.makeKeyAndOrderFront(nil)
        show(message: "Запускаю офис…")
    }

    private func buildMenu() {
        let main = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) {
            let item = NSMenuItem(), menu = NSMenu(title: title)
            items.forEach { menu.addItem($0) }
            item.submenu = menu
            main.addItem(item)
        }
        func item(_ title: String, _ action: Selector?, _ key: String = "") -> NSMenuItem {
            NSMenuItem(title: title, action: action, keyEquivalent: key)
        }
        pinItem = item("Поверх всех окон", #selector(togglePin), "t")
        add("Офис агентов", [
            item("Скрыть", #selector(NSApplication.hide(_:)), "h"),
            .separator(),
            item("Завершить", #selector(NSApplication.terminate(_:)), "q"),
        ])
        add("Правка", [
            item("Отменить", Selector(("undo:")), "z"),
            item("Повторить", Selector(("redo:")), "Z"),
            .separator(),
            item("Вырезать", #selector(NSText.cut(_:)), "x"),
            item("Копировать", #selector(NSText.copy(_:)), "c"),
            item("Вставить", #selector(NSText.paste(_:)), "v"),
            item("Выбрать все", #selector(NSText.selectAll(_:)), "a"),
        ])
        add("Вид", [
            item("Обновить", #selector(reload), "r"),
            pinItem,
        ])
        add("Окно", [
            item("Свернуть", #selector(NSWindow.performMiniaturize(_:)), "m"),
            item("Закрыть", #selector(NSWindow.performClose(_:)), "w"),
        ])
        NSApp.mainMenu = main
    }

    @objc private func reload() { web.reload() }
    @objc private func togglePin() { setPinned(window.level != .floating) }

    private func setPinned(_ on: Bool) {
        window.level = on ? .floating : .normal
        pinItem.state = on ? .on : .off
        UserDefaults.standard.set(on, forKey: "pinned")
    }

    private func show(message: String) {
        let safe = message.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        web.loadHTMLString("""
            <body style="margin:0;height:100vh;display:grid;place-items:center;background:#15151b;\
            color:#cfc9ba;font:14px ui-monospace,Menlo,monospace;white-space:pre-wrap;padding:24px">\(safe)</body>
            """, baseURL: nil)
    }

    private func startServer() {
        let res = Bundle.main.resourceURL!
        let saved = (try? String(contentsOf: res.appendingPathComponent("python-path"), encoding: .utf8))?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let python = FileManager.default.isExecutableFile(atPath: saved) ? saved : "/usr/bin/python3"
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: python)
        proc.arguments = [res.appendingPathComponent("server.py").path, "--port", "0", "--exit-with-parent"]
        var env = ProcessInfo.processInfo.environment
        let home = NSHomeDirectory()
        env["PATH"] = "\(home)/.local/bin:/opt/homebrew/bin:/usr/local/bin:" + (env["PATH"] ?? "/usr/bin:/bin")
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else { return }
            DispatchQueue.main.async { self?.serverSaid(text) }
        }
        proc.terminationHandler = { [weak self] p in
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.show(message: "Сервер офиса остановился (код \(p.terminationStatus)).\n\n" + String(self.output.suffix(600)))
            }
        }
        do { try proc.run(); server = proc }
        catch { show(message: "Не удалось запустить сервер: \(error.localizedDescription)\nPython: \(python)") }
    }

    private func serverSaid(_ text: String) {
        output += text
        guard !loaded, let range = output.range(of: #"http://127\.0\.0\.1:\d+/#\S+"#, options: .regularExpression),
              let url = URL(string: String(output[range])) else { return }
        loaded = true
        web.load(URLRequest(url: url))
    }

    // Страница офиса живет только на 127.0.0.1; все остальное открываем в браузере.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = action.request.url, let host = url.host, host != "127.0.0.1" {
            NSWorkspace.shared.open(url)
            return decisionHandler(.cancel)
        }
        decisionHandler(.allow)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
