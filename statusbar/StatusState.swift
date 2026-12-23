import Foundation

/// The gateway's GET /usage response: the state of the one Ollama account.
/// Usage fields are optional because Ollama may not report them.
struct UsageInfo: Decodable, Equatable {
    let status: String                 // "active" | "exhausted"
    var cooldownUntil: Double? = nil
    var lastError: LastError? = nil
    var weeklyUsage: Double? = nil
    var dailyUsage: Double? = nil
    var dailyCapped: Bool? = nil
    var dailyCap: Double? = nil
    var daysLeft: Int? = nil
    var hoursUntilDailyReset: Double? = nil
    var hoursUntilWeeklyReset: Double? = nil

    enum CodingKeys: String, CodingKey {
        case status
        case cooldownUntil = "cooldown_until"
        case lastError = "last_error"
        case weeklyUsage = "weekly_usage"
        case dailyUsage = "daily_usage"
        case dailyCapped = "daily_capped"
        case dailyCap = "daily_cap"
        case daysLeft = "days_left"
        case hoursUntilDailyReset = "hours_until_daily_reset"
        case hoursUntilWeeklyReset = "hours_until_weekly_reset"
    }
}

// The gateway returns last_error as an object {"status":429,"snippet":"..."}.
// Modeling it as a struct (not String?) avoids the decode crash that previously
// made the status bar show a false DOWN whenever there was a last_error.
struct LastError: Decodable, Equatable {
    let status: Int?
    let snippet: String?

    var display: String { snippet ?? (status.map { "HTTP \($0)" } ?? "") }
}

enum Level: Equatable { case green, yellow, red }

struct StatusState: Equatable {
    let level: Level
    let glyph: String
    let headline: String
    let detail: String
    // Raw usage for the custom-view menu renderer (nil when down).
    let usage: UsageInfo?
    // Cumulative all-time token totals from Claude Code's stats-cache.json.
    // nil when unavailable (file missing/unreadable) so the row hides cleanly.
    let tokenTotals: TokenTotals?
}

enum PollResult {
    case up(UsageInfo)
    case down(String)
}

func formatCooldown(_ seconds: Double) -> String {
    let secs = max(0, Int(seconds.rounded()))
    let m = secs / 60
    let s = secs % 60
    return String(format: "%dm%02ds", m, s)
}

/// Cumulative token totals read from Claude Code's stats-cache.json. The menu
/// bar shows these as a "Total used" row so the user can see all-time usage at
/// a glance, independent of the weekly/daily bars.
struct TokenTotals: Equatable {
    let inputTokens: Int64
    let outputTokens: Int64
}

/// Parse stats-cache.json and sum per-model token counts across ALL models.
/// "input" includes cache reads + cache creation, since those are the bulk of
/// real usage and "total tokens used" should mean everything that went in.
/// Returns nil on any read/parse failure so the caller can hide the row.
func loadTokenTotals(statsPath: String) -> TokenTotals? {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: statsPath)) else { return nil }
    guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
    guard let usage = root["modelUsage"] as? [String: Any] else { return nil }
    var inp: Int64 = 0
    var out: Int64 = 0
    for (_, v) in usage {
        guard let m = v as? [String: Any] else { continue }
        inp += num64(m["inputTokens"]) + num64(m["cacheReadInputTokens"]) + num64(m["cacheCreationInputTokens"])
        out += num64(m["outputTokens"])
    }
    return TokenTotals(inputTokens: inp, outputTokens: out)
}

private func num64(_ v: Any?) -> Int64 {
    (v as? NSNumber)?.int64Value ?? 0
}

/// Compact token formatting: 3.29B / 17.9M / 842k / 999. Raw comma numbers
/// overflow the 340px menu width, so suffixes keep the row on one line.
func formatTokens(_ n: Int64) -> String {
    let absN = n < 0 ? -n : n
    if absN >= 1_000_000_000 {
        return String(format: "%.2fB", Double(n) / 1_000_000_000)
    } else if absN >= 1_000_000 {
        return String(format: "%.1fM", Double(n) / 1_000_000)
    } else if absN >= 1_000 {
        return "\(absN / 1_000)k"
    }
    return "\(n)"
}

/// Format an hours value compactly: <24h -> "Xh", >=24h -> "Xd Yh".
func formatHours(_ hours: Double) -> String {
    let h = max(0, Int(hours.rounded()))
    if h < 24 { return "\(h)h" }
    let d = h / 24
    let rem = h % 24
    return rem == 0 ? "\(d)d" : "\(d)d \(rem)h"
}

func truncate(_ s: String, _ n: Int) -> String {
    s.count <= n ? s : String(s.prefix(n - 1)) + "…"
}

/// Structured data for the custom-view menu renderer. Ratios are 0.0...1.0
/// (clamped); nil means "unknown" so the renderer can hide that row.
struct UsageViewData: Equatable {
    let weeklyPct: Int?            // 0...100 weekly usage
    let daysLeft: Int?             // days to reset, rounded up
    let dailyCapPct: Int?          // daily cap as % of weekly limit, 0...100
    let todayPct: Int?             // today's usage as % of daily cap, 0...100
    let todayRatio: Double?        // 0...1, for the drawn bar
    let capped: Bool
    let statusText: String
    let hoursUntilDailyReset: Double?   // until local midnight
    let hoursUntilWeeklyReset: Double?  // until weekly limit reset
}

/// One short text for the account's state.
func statusText(_ u: UsageInfo, now: Double) -> String {
    if u.status == "exhausted" {
        if let until = u.cooldownUntil, until > now {
            return "quota used up, retry in \(formatCooldown(until - now))"
        }
        if let err = u.lastError, !err.display.isEmpty {
            return "error: \(truncate(err.display, 60))"
        }
        return "quota used up"
    }
    return u.dailyCapped == true ? "capped today" : "active"
}

/// Today's usage against the daily cap, 0...1. nil if either is unknown.
func todayRatio(_ u: UsageInfo) -> Double? {
    guard let cap = u.dailyCap, cap > 0, let today = u.dailyUsage else { return nil }
    return max(0.0, min(1.0, today / cap))
}

func percent(_ fraction: Double) -> Int { Int((fraction * 100).rounded()) }

func viewData(_ u: UsageInfo, now: Double) -> UsageViewData {
    let ratio = todayRatio(u)
    return UsageViewData(
        weeklyPct: u.weeklyUsage.map(percent), daysLeft: u.daysLeft,
        dailyCapPct: u.dailyCap.map(percent),
        todayPct: ratio.map(percent), todayRatio: ratio,
        capped: u.dailyCapped == true, statusText: statusText(u, now: now),
        hoursUntilDailyReset: u.hoursUntilDailyReset,
        hoursUntilWeeklyReset: u.hoursUntilWeeklyReset
    )
}

func parseEnv(_ text: String) -> [String: String] {
    var out: [String: String] = [:]
    for raw in text.split(separator: "\n", omittingEmptySubsequences: true) {
        let line = raw.trimmingCharacters(in: .whitespaces)
        if line.isEmpty || line.hasPrefix("#") { continue }
        guard let eq = line.firstIndex(of: "=") else { continue }
        let k = String(line[..<eq]).trimmingCharacters(in: .whitespaces)
        var v = String(line[line.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
        if v.hasPrefix("\"") && v.hasSuffix("\"") && v.count >= 2 {
            v = String(v.dropFirst().dropLast())
        }
        out[k] = v
    }
    return out
}

func buildUsageURL(host: String, port: String) -> URL {
    URL(string: "http://\(host):\(port)/usage")!
}

enum Edge: Equatable {
    case down(String)
    case recover
}

func transitions(prevLevel: Level?, cur: StatusState) -> [Edge] {
    guard let prev = prevLevel else { return [] }  // first tick silent
    if cur.level == .red && prev != .red { return [.down(cur.detail)] }
    if cur.level != .red && prev == .red { return [.recover] }
    return []
}

func deriveState(_ result: PollResult, now: Double,
                  statsPath: String = defaultStatsPath) -> StatusState {
    // Token totals are independent of gateway health — show the row even
    // when the gateway is down, as long as stats-cache.json is readable.
    let totals = loadTokenTotals(statsPath: statsPath)
    switch result {
    case .down(let reason):
        return StatusState(level: .red, glyph: "🔴 DOWN",
                           headline: "Gateway: DOWN", detail: reason,
                           usage: nil, tokenTotals: totals)
    case .up(let u):
        // Paused = the gateway answers, but sends nothing to Ollama right now.
        let paused = u.status == "exhausted" || u.dailyCapped == true
        let weekly = u.weeklyUsage.map { " \(percent($0))%" } ?? ""
        return StatusState(level: paused ? .yellow : .green,
                           glyph: (paused ? "🟡" : "🟢") + weekly,
                           headline: "Gateway: up", detail: statusText(u, now: now),
                           usage: u, tokenTotals: totals)
    }
}

/// Default path to Claude Code's cumulative stats file. Overridable in
/// deriveState only so tests can point it at fixtures.
private let defaultStatsPath = NSHomeDirectory() + "/.claude/stats-cache.json"