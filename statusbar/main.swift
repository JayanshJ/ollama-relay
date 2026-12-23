import AppKit
import Foundation

// ---- config from .env ----
// Canonical gateway dir is ~/Developer/ollama-gateway/ (the old
// ~/Downloads/ollama-gateway-main/ was deleted 2026-08-17; pointing here keeps
// the app reading the same .env the gateway uses).
let envPath = NSHomeDirectory() + "/Developer/ollama-gateway/.env"
let envText = (try? String(contentsOfFile: envPath, encoding: .utf8)) ?? ""
let env = parseEnv(envText)
let gatewayKey = env["GATEWAY_API_KEY"] ?? ""
let host = env["GATEWAY_HOST"] ?? "127.0.0.1"
let port = env["GATEWAY_PORT"] ?? "15721"
let usageURL = buildUsageURL(host: host, port: port)

// ---- app state ----
var cached: StatusState = deriveState(.down("starting…"), now: Date().timeIntervalSince1970)
var prevLevel: Level? = nil

// ---- menu bar item ----
let app = NSApplication.shared
app.setActivationPolicy(.accessory)  // no Dock icon
let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
let menu = NSMenu()
let menuController = MenuController()  // strong ref — NSMenu.delegate is weak
menu.delegate = menuController

// ---- notifications via osascript ----
func postNotification(_ title: String, _ message: String) {
    let p = Process()
    p.launchPath = "/usr/bin/osascript"
    func esc(_ s: String) -> String { s.replacingOccurrences(of: "\\", with: "\\\\")
                                       .replacingOccurrences(of: "\"", with: "\\\"") }
    let script = "display notification \"\(esc(message))\" with title \"\(esc(title))\""
    p.arguments = ["-e", script]
    try? p.run()
}

func handleEdges(_ edges: [Edge]) {
    for e in edges {
        switch e {
        case .down(let reason):
            postNotification("Ollama gateway", "down — \(reason)")
        case .recover:
            postNotification("Ollama gateway", "recovered")
        }
    }
}

// ---- poll ----
func poll() {
    let now = Date().timeIntervalSince1970
    var req = URLRequest(url: usageURL, timeoutInterval: 4.0)
    req.setValue("Bearer " + gatewayKey, forHTTPHeaderField: "Authorization")
    let task = URLSession.shared.dataTask(with: req) { data, response, error in
        let result: PollResult
        if error != nil {
            result = .down("connection refused")
        } else if let http = response as? HTTPURLResponse {
            if http.statusCode == 401 { result = .down("auth: /usage 401") }
            else if http.statusCode != 200 { result = .down("HTTP \(http.statusCode)") }
            else if let d = data {
                do { result = .up(try JSONDecoder().decode(UsageInfo.self, from: d)) }
                catch { result = .down("bad response") }
            } else { result = .down("empty response") }
        } else {
            result = .down("no response")
        }
        let state = deriveState(result, now: now)
        let edges = transitions(prevLevel: prevLevel, cur: state)
        handleEdges(edges)
        prevLevel = state.level
        cached = state
        DispatchQueue.main.async { statusItem.button?.title = state.glyph }
    }
    if gatewayKey.isEmpty {
        // nothing to poll against meaningfully, but still mark down
        let state = deriveState(.down("not configured"), now: now)
        let edges = transitions(prevLevel: prevLevel, cur: state)
        handleEdges(edges)
        prevLevel = state.level; cached = state
        DispatchQueue.main.async { statusItem.button?.title = state.glyph }
        return
    }
    task.resume()
}

// ---- menu controller: rebuilds items on each open ----
final class MenuController: NSObject, NSMenuDelegate {
    func menuWillOpen(_ menu: NSMenu) {
        menu.removeAllItems()
        // Header: title + glyph on the right.
        let head = NSMenuItem(title: "Ollama Gateway", action: nil, keyEquivalent: "")
        head.attributedTitle = headerAttributed("Ollama Gateway", glyph: cached.glyph)
        menu.addItem(head)
        menu.addItem(.separator())

        // All-time token totals row (independent of gateway health). Shows
        // even when down, as long as stats-cache.json is readable. Hidden
        // when totals are nil (file missing/unreadable) so we never show 0/0.
        if let t = cached.tokenTotals {
            let tot = NSMenuItem(title: "", action: nil, keyEquivalent: "")
            tot.view = TotalsView(input: t.inputTokens, output: t.outputTokens)
            menu.addItem(tot)
            menu.addItem(.separator())
        }

        if let usage = cached.usage {
            let item = NSMenuItem(title: "", action: nil, keyEquivalent: "")
            item.view = UsagePanelView(data: viewData(usage, now: Date().timeIntervalSince1970))
            menu.addItem(item)
        } else {
            menu.addItem(NSMenuItem(title: "Gateway — \(cached.detail)",
                                    action: nil, keyEquivalent: ""))
        }

        menu.addItem(.separator())
        let restart = NSMenuItem(title: "Restart gateway", action: #selector(AppActions.restartGateway),
                                  keyEquivalent: "")
        restart.target = AppActions.shared
        menu.addItem(restart)
        let quit = NSMenuItem(title: "Quit", action: #selector(NSApplication.terminate(_:)),
                              keyEquivalent: "q")
        menu.addItem(quit)
    }
}

/// Build the header line: bold title on the left, glyph on the right.
private func headerAttributed(_ title: String, glyph: String) -> NSAttributedString {
    let s = NSMutableAttributedString()
    s.append(NSAttributedString(string: title + "   ",
        attributes: [.font: NSFont.menuBarFont(ofSize: 0).with(bold: true)]))
    s.append(NSAttributedString(string: glyph, attributes: [.font: NSFont.menuBarFont(ofSize: 0)]))
    return s
}

private extension NSFont {
    func with(bold: Bool) -> NSFont {
        bold ? NSFontManager.shared.convert(self, toHaveTrait: .boldFontMask)
             : self
    }
}

/// A single-row view showing all-time input/output token totals read from
/// Claude Code's stats-cache.json. "Total used" on the left, compact
/// "X in · Y out" on the right. Theme-aware.
final class TotalsView: NSView {
    init(input: Int64, output: Int64) {
        let height: CGFloat = 26
        let width: CGFloat = 340
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: height))

        let padX: CGFloat = 16
        let lab = NSTextField(labelWithString: "Total used")
        lab.font = NSFont.systemFont(ofSize: 11, weight: .medium)
        lab.textColor = NSColor.secondaryLabelColor
        lab.frame = NSRect(x: padX, y: 6, width: 120, height: 14)
        addSubview(lab)

        let val = NSTextField(labelWithString:
            "\(formatTokens(input)) in · \(formatTokens(output)) out")
        val.font = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        val.textColor = NSColor.secondaryLabelColor
        val.alignment = .right
        val.frame = NSRect(x: bounds.maxX - padX - 180, y: 6, width: 180, height: 14)
        addSubview(val)
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }
}

/// A custom view rendering the account: status, weekly usage bar, today-vs-cap
/// bar and reset times. Theme-aware via semantic colors so it reads correctly
/// in light and dark mode.
final class UsagePanelView: NSView {
    init(data: UsageViewData) {
        // Height: status row + 2 bar rows + resets row. Sized to fit.
        super.init(frame: NSRect(x: 0, y: 0, width: 340, height: 86))
        buildSubviews(data: data)
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    // Column layout (px). Right edge is width - rightMargin.
    private let padX: CGFloat = 16
    private let labelW: CGFloat = 120      // "Today (cap 13%)" fits
    private let valueW: CGFloat = 34       // "100%" right-aligned
    private let barGap: CGFloat = 10       // gap between label and bar, bar and value

    private func buildSubviews(data: UsageViewData) {
        let name = NSTextField(labelWithString: "Usage")
        name.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
        name.textColor = NSColor.controlAccentColor
        name.frame = NSRect(x: padX, y: 62, width: 60, height: 18)
        addSubview(name)

        let status = NSTextField(labelWithString: data.statusText)
        status.font = NSFont.systemFont(ofSize: 11, weight: .regular)
        status.textColor = data.capped ? NSColor.systemOrange : NSColor.tertiaryLabelColor
        status.alignment = .right
        status.lineBreakMode = .byTruncatingTail
        status.frame = NSRect(x: bounds.maxX - padX - 230, y: 62, width: 230, height: 18)
        addSubview(status)

        // Weekly usage bar
        if let wk = data.weeklyPct {
            addBarRow(label: "Weekly", valueText: "\(wk)%",
                      ratio: Double(wk) / 100.0, tint: NSColor.systemBlue,
                      y: 40)
        }
        // Today vs daily cap bar
        if let todayPct = data.todayPct, let todayRatio = data.todayRatio,
           let capPct = data.dailyCapPct {
            let tint = data.capped ? NSColor.systemOrange : NSColor.controlAccentColor
            addBarRow(label: "Today (cap \(capPct)%)",
                      valueText: "\(todayPct)%", ratio: todayRatio, tint: tint, y: 18)
        }

        // Reset-timers footer: "Daily resets in Xh · Weekly in Yh" (or days
        // when the gateway only provides daysLeft). Shows hours-until-reset so
        // the user knows when the cap/limit clears.
        var footerParts: [String] = []
        if let hd = data.hoursUntilDailyReset {
            footerParts.append("Daily resets in \(formatHours(hd))")
        } else if let dl = data.daysLeft {
            footerParts.append("Resets in \(dl)d")
        }
        if let hw = data.hoursUntilWeeklyReset {
            footerParts.append("Weekly in \(formatHours(hw))")
        }
        if !footerParts.isEmpty {
            let resets = NSTextField(labelWithString: footerParts.joined(separator: " · "))
            resets.font = NSFont.systemFont(ofSize: 11)
            resets.textColor = NSColor.tertiaryLabelColor
            resets.frame = NSRect(x: padX, y: 2, width: bounds.width - 2 * padX, height: 14)
            addSubview(resets)
        }
    }

    /// One row: left label, a drawn progress bar, right value %.
    private func addBarRow(label: String, valueText: String, ratio: Double,
                           tint: NSColor, y: CGFloat) {
        let lab = NSTextField(labelWithString: label)
        lab.font = NSFont.systemFont(ofSize: 11)
        lab.textColor = NSColor.secondaryLabelColor
        lab.frame = NSRect(x: padX, y: y + 2, width: labelW, height: 14)
        addSubview(lab)

        let val = NSTextField(labelWithString: valueText)
        val.font = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        val.textColor = NSColor.secondaryLabelColor
        val.alignment = .right
        val.frame = NSRect(x: bounds.maxX - padX - valueW, y: y + 2, width: valueW, height: 14)
        addSubview(val)

        // Bar fills the space between the label and the value.
        let barX = padX + labelW + barGap
        let barRight = bounds.maxX - padX - valueW - barGap
        let bar = ProgressBarView(ratio: ratio, tint: tint)
        bar.frame = NSRect(x: barX, y: y, width: max(0, barRight - barX), height: 12)
        addSubview(bar)
    }
}

/// A flat drawn progress bar: rounded track + filled portion. Theme-aware.
final class ProgressBarView: NSView {
    let ratio: Double
    let tint: NSColor
    init(ratio: Double, tint: NSColor) {
        self.ratio = max(0.0, min(1.0, ratio))
        self.tint = tint
        super.init(frame: .zero)
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override func draw(_ dirtyRect: NSRect) {
        let track = NSBezierPath(roundedRect: bounds, xRadius: 3, yRadius: 3)
        NSColor.quaternaryLabelColor.setFill()
        track.fill()
        if ratio > 0 {
            let w = bounds.width * CGFloat(ratio)
            let fillRect = NSRect(x: 0, y: 0, width: w, height: bounds.height)
            let fill = NSBezierPath(roundedRect: fillRect, xRadius: 3, yRadius: 3)
            tint.setFill()
            fill.fill()
        }
    }
}

final class AppActions: NSObject {
    static let shared = AppActions()
    @objc func restartGateway() {
        let p = Process()
        p.launchPath = "/bin/launchctl"
        p.arguments = ["kickstart", "-k", "gui/" + String(getuid()) + "/com.ollama.gateway"]
        try? p.run()
    }
}

statusItem.menu = menu
statusItem.button?.title = cached.glyph

// ---- run: poll now, then every 5s ----
// Schedule the timer in .commonModes (not the default mode) so it keeps firing
// while a menu is open or the app is in event-tracking mode. A default-mode
// Timer scheduled via scheduledTimer stops firing in those states, which left
// the status bar stuck on a stale state (e.g. "DOWN" caught during a gateway
// restart) until the next manual interaction.
poll()
let timer = Timer(timeInterval: 5.0, repeats: true) { _ in poll() }
RunLoop.main.add(timer, forMode: .common)
app.run()