// This app shows in the menu bar what waits for you in the stores on this Mac.
// It runs `memc ui --no-browser --stop-with-stdin`, reads the address with the session token, and polls
// api/projects every 5 s. Each kind of work has the color of its badge in the web UI.
// macos/install.sh builds it into /Applications/MemConstruct.app and starts it at login.
import AppKit

struct Project: Decodable {
    let digest: String
    let name: String?
    let root: String?
    let available: Bool
    let records: [String: Int]
    let pending_aliases: Int
    // The memories in Needs attention. An older server leaves it out, and a failed count is null.
    let open_reviews: Int?
    // Why the server could not count the open reviews.
    let open_reviews_error: String?
    // Accepted aliases that are not in the shared catalog yet. An older server leaves it out.
    let unshared_aliases: Int?
    // Updates to make in the domain catalog. An older server leaves it out.
    let maintenance: Int?
    // The changes of the tidy-up plan that the user can apply. An older server leaves it out.
    let tidy_changes: Int?
}

struct Work {
    let heading: String
    let view: String
    let color: NSColor
    let count: (Project) -> Int
}

let works = [
    Work(heading: "To review", view: "review", color: NSColor(red: 0.96, green: 0.69, blue: 0.25, alpha: 1)) { $0.records["candidate", default: 0] },
    Work(heading: "Needs attention", view: "records?attention=1", color: NSColor(red: 0.94, green: 0.44, blue: 0.42, alpha: 1)) { $0.open_reviews ?? 0 },
    Work(heading: "Aliases", view: "aliases", color: NSColor(red: 0.53, green: 0.71, blue: 0.96, alpha: 1)) { $0.pending_aliases + ($0.unshared_aliases ?? 0) },
]

// Modules and the changes of a tidy-up plan can wait, so the menu lists them, and the icon shows no count for them.
let listed = [
    Work(heading: "Modules", view: "aliases?tab=modules", color: .secondaryLabelColor) { $0.maintenance ?? 0 },
    Work(heading: "Tidy-up changes", view: "aliases?tab=tidy", color: .secondaryLabelColor) { $0.tidy_changes ?? 0 },
]

// `memc ui` prints the address on a line with this prefix (mem_construct/ui/interface/server.py).
let addressPrefix = "MemConstruct UI: "

final class Tray: NSObject, NSApplicationDelegate {
    var item: NSStatusItem!
    var server: Process?
    var base: URL?  // This is the page address with the session token, without a fragment.
    var problem: String?  // This tells why the last poll failed.
    var polling = false  // Only one poll runs at a time.

    func applicationDidFinishLaunching(_ notification: Notification) {
        UserDefaults.standard.register(defaults: ["NSStatusItem Preferred Position MemConstruct": 140])
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.autosaveName = "MemConstruct"
        item.button?.imagePosition = .imageLeading
        show(nil)
        startServer()
        Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { _ in self.refresh() }
    }

    func applicationWillTerminate(_ notification: Notification) {
        server?.terminate()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        openPage()  // The user opened the app again from Applications or Spotlight while it runs.
        return false
    }

    /// Start the web UI. Its first line of output holds the address and the session token.
    @objc func startServer() {
        guard server == nil else { return }  // Only one server runs at a time.
        guard let memc = Bundle.main.object(forInfoDictionaryKey: "MemcPath") as? String else {
            NSLog("The app has no MemcPath. Build it again with macos/install.sh.")
            return
        }
        let process = Process(), output = Pipe()
        process.executableURL = URL(fileURLWithPath: memc)
        process.arguments = ["ui", "--no-browser", "--stop-with-stdin"]
        process.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
        process.standardOutput = output
        // The server stops when this pipe closes. The process object keeps it open while the app runs,
        // and the kernel closes it when the app exits, also after a crash.
        process.standardInput = Pipe()
        process.terminationHandler = { stopped in
            DispatchQueue.main.async {
                guard self.server === stopped else { return }  // An earlier server stopped. Ignore it.
                self.server = nil
                self.base = nil
                self.problem = nil
                self.show(nil)
            }
        }
        var pending = Data(), found = false
        // Keep reading until the end of the output, so the server never blocks on a full pipe.
        // A read can end in the middle of a line, so only complete lines count.
        output.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil  // The output ended because the server stopped.
                return
            }
            if found { return }
            pending.append(data)
            while let end = pending.firstIndex(of: UInt8(ascii: "\n")) {
                let line = String(decoding: pending[pending.startIndex..<end], as: UTF8.self)
                pending.removeSubrange(pending.startIndex...end)
                guard line.hasPrefix(addressPrefix),
                      var parts = URLComponents(string: String(line.dropFirst(addressPrefix.count))),
                      parts.scheme == "http", parts.host == "127.0.0.1" else { continue }
                found = true
                parts.fragment = nil
                DispatchQueue.main.async {
                    guard self.server === process else { return }
                    self.base = parts.url
                    self.refresh()
                }
                return
            }
        }
        do {
            try process.run()
            server = process
        } catch {
            NSLog("Cannot start %@: %@", memc, "\(error)")
        }
        show(nil)  // Show "Starting" without the Start item.
    }

    func refresh() {
        guard let base, !polling else { return }
        polling = true
        URLSession.shared.dataTask(with: base.appendingPathComponent("api/projects")) { data, response, error in
            var projects: [Project]?
            var problem: String?
            if let error {
                problem = error.localizedDescription
            } else if let status = (response as? HTTPURLResponse)?.statusCode, status != 200 {
                problem = "The UI answered with HTTP \(status)."
            } else {
                do {
                    projects = try JSONDecoder().decode([Project].self, from: data ?? Data())
                } catch {
                    problem = "Cannot read the project list: \(error)"
                }
            }
            if let problem { NSLog("%@", problem) }
            DispatchQueue.main.async {
                self.polling = false
                guard self.base == base else { return }  // The server stopped or restarted during the poll.
                self.problem = problem
                self.show(projects)
            }
        }.resume()
    }

    /// Draw the icon, followed by one colored count for each kind of work that waits.
    func icon(_ totals: [(NSColor, Int)]) -> NSImage {
        let symbol = NSImage(systemSymbolName: "brain", accessibilityDescription: "MemConstruct")!
        let waiting = totals.filter { $0.1 > 0 }
        if waiting.isEmpty {
            symbol.isTemplate = true  // macOS colors it for light and dark menu bars.
            return symbol
        }
        let font = NSFont.systemFont(ofSize: 9, weight: .bold)
        let labels = waiting.map { (color, n) in
            (color, NSAttributedString(string: n > 99 ? "99+" : String(n), attributes: [.font: font, .foregroundColor: NSColor.black]))
        }
        let widths = labels.map { max(12, $0.1.size().width + 6) }
        let size = NSSize(width: symbol.size.width + 3 + widths.reduce(0) { $0 + $1 + 2 }, height: 18)
        let image = NSImage(size: size, flipped: false) { _ in
            // AppKit draws this when it shows the image, so labelColor follows the light or dark menu bar.
            let mark = NSRect(x: 0, y: (size.height - symbol.size.height) / 2, width: symbol.size.width, height: symbol.size.height)
            symbol.draw(in: mark)
            NSColor.labelColor.set()
            mark.fill(using: .sourceAtop)
            var x = symbol.size.width + 3
            for ((color, label), width) in zip(labels, widths) {
                let pill = NSRect(x: x, y: 3, width: width, height: 12)
                color.set()
                NSBezierPath(roundedRect: pill, xRadius: 6, yRadius: 6).fill()
                label.draw(at: NSPoint(x: pill.midX - label.size().width / 2, y: pill.midY - label.size().height / 2))
                x += width + 2
            }
            return true
        }
        image.accessibilityDescription = "MemConstruct: " + zip(works, totals).map { "\($0.1.1) \($0.0.heading.lowercased())" }.joined(separator: ", ")
        return image
    }

    func show(_ projects: [Project]?) {
        let menu = NSMenu()
        guard let projects else {
            item.button?.image = icon([])
            item.button?.title = " !"
            let status = server == nil ? "The MemConstruct UI is not running" : problem ?? "Starting the MemConstruct UI…"
            menu.addItem(withTitle: status, action: nil, keyEquivalent: "")
            if server == nil { menu.addItem(action("Start it", #selector(startServer))) }
            finish(menu)
            return
        }
        let available = projects.filter { $0.available }
        item.button?.image = icon(works.map { work in (work.color, available.reduce(0) { $0 + work.count($1) }) })
        item.button?.title = ""
        for work in works + listed {
            let waiting = available.filter { work.count($0) > 0 }
            if waiting.isEmpty { continue }
            menu.addItem(.separator())
            let heading = NSMenuItem(title: "", action: nil, keyEquivalent: "")
            heading.attributedTitle = NSAttributedString(string: "● \(work.heading)", attributes: [.foregroundColor: work.color, .font: NSFont.boldSystemFont(ofSize: 13)])
            menu.addItem(heading)
            for project in waiting {
                let entry = action("\(project.name ?? project.digest.prefix(12).description)   \(work.count(project))", #selector(openProject(_:)))
                entry.toolTip = project.root
                entry.representedObject = "#/\(project.digest)/\(work.view)"
                menu.addItem(entry)
            }
        }
        // A failed count is unknown, not zero, so the menu names it.
        let uncounted = available.filter { $0.open_reviews_error != nil }
        if !uncounted.isEmpty {
            menu.addItem(.separator())
            menu.addItem(withTitle: "Needs attention, aliases, modules and tidy-up changes could not be counted", action: nil, keyEquivalent: "")
            for project in uncounted {
                let entry = action(project.name ?? project.digest.prefix(12).description, #selector(openProject(_:)))
                entry.toolTip = project.open_reviews_error
                entry.representedObject = "#/\(project.digest)/records?attention=1"
                menu.addItem(entry)
            }
        }
        if uncounted.isEmpty && (works + listed).allSatisfy({ work in available.allSatisfy { work.count($0) == 0 } }) {
            menu.addItem(withTitle: "Nothing waits for you", action: nil, keyEquivalent: "")
        }
        finish(menu)
    }

    func finish(_ menu: NSMenu) {
        menu.addItem(.separator())
        menu.addItem(action("Open MemConstruct", #selector(openPage), key: "o"))
        menu.addItem(.separator())
        if updating {
            menu.addItem(withTitle: "Checking for updates…", action: nil, keyEquivalent: "")
        } else {
            menu.addItem(action("Check for Updates", #selector(checkForUpdates)))
            menu.addItem(action("Restart to Update", #selector(restartToUpdate)))
        }
        menu.addItem(.separator())
        menu.addItem(action("Quit MemConstruct", #selector(quit), key: "q"))
        item.menu = menu
    }

    private var updating = false

    @objc func checkForUpdates() { runUpdate() }
    @objc func restartToUpdate() { runUpdate(confirm: true) }

    private func runUpdate(confirm: Bool = false, target: String? = nil) {
        guard !updating else { return }
        guard let script = Bundle.main.path(forResource: "update", ofType: "sh"),
              let root = Bundle.main.infoDictionary?["Checkout"] as? String,
              let revision = Bundle.main.infoDictionary?["Revision"] as? String,
              let runtime = Bundle.main.infoDictionary?["MemcPath"] as? String else {
            notifyUpdate("Reinstall MemConstruct to enable updates.")
            return
        }
        updating = true
        DispatchQueue.global(qos: .userInitiated).async {
            let job = Process(), pipe = Pipe()
            job.executableURL = URL(fileURLWithPath: "/bin/sh")
            job.arguments = [script, target == nil ? "check" : "apply", root, target ?? "", runtime, revision]
            job.standardOutput = pipe
            job.standardInput = FileHandle.nullDevice
            let result: String
            let success: Bool
            do {
                try job.run()
                let output = pipe.fileHandleForReading.readDataToEndOfFile()
                job.waitUntilExit()
                result = String(decoding: output, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
                success = job.terminationStatus == 0
            } catch {
                DispatchQueue.main.async {
                    self.updating = false
                    self.notifyUpdate(error.localizedDescription)
                }
                return
            }
            DispatchQueue.main.async {
                self.updating = false
                if !success {
                    self.notifyUpdate(result.isEmpty ? "Cannot update MemConstruct. Check the installation." : result)
                } else if target != nil {
                    NSApp.terminate(nil)
                } else if result == revision {
                    self.notifyUpdate("MemConstruct is up to date (\(revision.prefix(8))).")
                } else {
                    let alert = NSAlert()
                    alert.messageText = "An update is available for MemConstruct."
                    alert.informativeText = "Installed: \(revision.prefix(8))\nAvailable: \(result.prefix(8))\n\nThe app will update main and restart the menu bar and local server."
                    alert.addButton(withTitle: "Restart to Update")
                    alert.addButton(withTitle: "Later")
                    if !confirm { alert.buttons[0].keyEquivalent = "" }
                    NSApp.activate(ignoringOtherApps: true)
                    if alert.runModal() == .alertFirstButtonReturn { self.runUpdate(target: result) }
                }
            }
        }
    }

    private func notifyUpdate(_ message: String) {
        let alert = NSAlert()
        alert.messageText = message
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    func action(_ title: String, _ selector: Selector, key: String = "") -> NSMenuItem {
        let entry = NSMenuItem(title: title, action: selector, keyEquivalent: key)
        entry.target = self
        return entry
    }

    @objc func openProject(_ sender: NSMenuItem) {
        guard let base, let fragment = sender.representedObject as? String,
              let url = URL(string: base.absoluteString + fragment) else { return }
        NSWorkspace.shared.open(url)
    }

    @objc func openPage() {
        guard let base, let url = URL(string: base.absoluteString + "#/resume") else { return }
        NSWorkspace.shared.open(url)
    }

    @objc func quit() { NSApp.terminate(nil) }
}

let app = NSApplication.shared
let tray = Tray()
app.delegate = tray
// launchctl stops the app with SIGTERM. Quit normally, so the app stops its server at once.
signal(SIGTERM, SIG_IGN)
let stop = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
stop.setEventHandler { NSApp.terminate(nil) }
stop.resume()
app.setActivationPolicy(.accessory)  // The app shows only a menu bar icon, with no Dock icon and no window.
app.run()
