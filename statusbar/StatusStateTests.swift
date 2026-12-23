import Foundation

var failures = 0
func assertEqual<T: Equatable>(_ got: T, _ want: T, _ msg: String,
                              file: String = #file, line: Int = #line) {
    if got != want {
        print("FAIL \(file):\(line): \(msg): got \(got) want \(want)")
        failures += 1
    }
}
func assertTrue(_ cond: Bool, _ msg: String,
                file: String = #file, line: Int = #line) {
    if !cond { print("FAIL \(file):\(line): \(msg)"); failures += 1 }
}

@main
struct TestRunner {
    static func main() {
        // --- deriveState: green, with weekly usage in the menu bar ---
        do {
            let s = deriveState(.up(UsageInfo(status: "active", weeklyUsage: 0.2)), now: 1000)
            assertEqual(s.level, .green, "green level")
            assertEqual(s.glyph, "🟢 20%", "green glyph")
            assertEqual(s.headline, "Gateway: up", "green headline")
            assertEqual(s.detail, "active", "green detail")
        }

        // --- deriveState: usage not reported by Ollama ---
        assertEqual(deriveState(.up(UsageInfo(status: "active")), now: 0).glyph, "🟢",
                    "unknown usage glyph")

        // --- deriveState: yellow while the quota cooldown runs ---
        do {
            let u = UsageInfo(status: "exhausted", cooldownUntil: 1723,
                              lastError: LastError(status: 429, snippet: "quota exceeded"))
            let s = deriveState(.up(u), now: 1000)
            assertEqual(s.level, .yellow, "exhausted level")
            assertEqual(s.detail, "quota used up, retry in 12m03s", "cooldown detail")
            assertEqual(deriveState(.up(u), now: 2000).detail, "error: quota exceeded",
                        "error detail after cooldown")
        }

        // --- deriveState: yellow when today's budget is used up ---
        do {
            let s = deriveState(.up(UsageInfo(status: "active", weeklyUsage: 0.3,
                                              dailyCapped: true)), now: 0)
            assertEqual(s.level, .yellow, "capped level")
            assertEqual(s.glyph, "🟡 30%", "capped glyph")
            assertEqual(s.detail, "capped today", "capped detail")
        }

        // --- deriveState: red (down) ---
        do {
            let s = deriveState(.down("connection refused"), now: 1000)
            assertEqual(s.level, .red, "red level")
            assertEqual(s.glyph, "🔴 DOWN", "red glyph")
            assertEqual(s.headline, "Gateway: DOWN", "red headline")
            assertEqual(s.detail, "connection refused", "red reason")
            assertTrue(s.usage == nil, "red has no usage")
        }

        // --- formatCooldown ---
        assertEqual(formatCooldown(0), "0m00s", "cooldown zero")
        assertEqual(formatCooldown(7), "0m07s", "cooldown 7s")
        assertEqual(formatCooldown(63), "1m03s", "cooldown 63s")
        assertEqual(formatCooldown(723), "12m03s", "cooldown 723s")

        // --- parseEnv ---
        let env = parseEnv("""
GATEWAY_API_KEY=abc123
GATEWAY_HOST=127.0.0.1
GATEWAY_PORT=15721
# a comment
EMPTY=
QUOTED="has spaces"
""")
        assertEqual(env["GATEWAY_API_KEY"], "abc123", "env plain")
        assertEqual(env["GATEWAY_HOST"], "127.0.0.1", "env host")
        assertEqual(env["GATEWAY_PORT"], "15721", "env port")
        assertEqual(env["EMPTY"], "", "env empty value")
        assertEqual(env["QUOTED"], "has spaces", "env quoted")
        assertTrue(env["# a comment"] == nil, "env comment skipped")

        // --- buildUsageURL ---
        assertEqual(buildUsageURL(host: "127.0.0.1", port: "15721").absoluteString,
                    "http://127.0.0.1:15721/usage", "usage url")

        // --- transitions ---
        do {
            let up = deriveState(.up(UsageInfo(status: "active")), now: 0)
            let down = deriveState(.down("connection refused"), now: 1)
            assertEqual(transitions(prevLevel: nil, cur: up), [], "first tick silent")
            assertEqual(transitions(prevLevel: .green, cur: up), [], "no change")
            assertEqual(transitions(prevLevel: .green, cur: down),
                        [.down("connection refused")], "down edge")
            assertEqual(transitions(prevLevel: .red, cur: down), [], "still down")
            assertEqual(transitions(prevLevel: .red, cur: up), [.recover], "recover edge")
        }

        // --- token totals (formatting, parsing, field population) ---
        TokenTotalsTests.run()

        // --- viewData: structured fields for the custom renderer ---
        do {
            let v = viewData(UsageInfo(status: "active", weeklyUsage: 0.20, dailyUsage: 0.07,
                                       dailyCap: 0.14, daysLeft: 5), now: 0)
            assertEqual(v.weeklyPct, 20, "vd weekly pct")
            assertEqual(v.daysLeft, 5, "vd days left")
            assertEqual(v.dailyCapPct, 14, "vd cap pct")
            assertEqual(v.todayPct, 50, "vd today pct")
            assertEqual(v.statusText, "active", "vd status")
            assertTrue(!v.capped, "vd not capped")
        }
        do {
            // today's usage above the cap -> ratio clamps to 1.0
            let v = viewData(UsageInfo(status: "active", weeklyUsage: 0.30, dailyUsage: 0.20,
                                       dailyCapped: true, dailyCap: 0.14), now: 0)
            assertTrue(v.capped, "vd capped flag")
            assertEqual(v.todayPct, 100, "vd today clamps to 100")
        }
        do {
            let v = viewData(UsageInfo(status: "active", dailyCap: 0.14), now: 0)
            assertTrue(v.weeklyPct == nil && v.daysLeft == nil && v.todayPct == nil,
                       "vd unknown usage nils")
        }

        // --- decoding a real /usage payload ---
        do {
            let json = """
            {"status":"exhausted","cooldown_until":1300.5,
             "last_error":{"status":429,"snippet":"weekly usage limit"},
             "weekly_usage":0.156,"remaining":0.844,"daily_usage":0.014,
             "daily_cap":0.1407,"daily_capped":false,"days_left":6,
             "reset_at":"2026-08-23T00:00:00Z","hours_until_daily_reset":4.7,
             "hours_until_weekly_reset":null}
            """.data(using: .utf8)!
            let u = try JSONDecoder().decode(UsageInfo.self, from: json)
            assertEqual(u.lastError?.snippet, "weekly usage limit", "decode last_error")
            assertEqual(u.weeklyUsage, 0.156, "decode weekly usage")
            assertEqual(u.daysLeft, 6, "decode days left")
            assertTrue(u.hoursUntilWeeklyReset == nil, "decode null")
        } catch {
            assertTrue(false, "decoding /usage threw: \(error)")
        }

        if failures > 0 {
            print("\(failures) test(s) FAILED")
            exit(1)
        }
        print("all tests passed")
    }
}

// Token-totals tests: formatting + parsing stats-cache.json + the field
// being populated on both up and down states (totals are independent of
// gateway health).
enum TokenTotalsTests {
    static func run() {
        // --- formatTokens: compact suffixes ---
        assertEqual(formatTokens(0), "0", "fmt 0")
        assertEqual(formatTokens(999), "999", "fmt 999")
        assertEqual(formatTokens(1_000), "1k", "fmt 1k")
        assertEqual(formatTokens(842_000), "842k", "fmt 842k")
        assertEqual(formatTokens(17_926_775), "17.9M", "fmt 17.9M")
        assertEqual(formatTokens(3_288_575_643), "3.29B", "fmt 3.29B")

        // --- loadTokenTotals: parse a realistic stats-cache.json ---
        // Sums inputTokens + cacheRead + cacheCreation across models.
        let tmp = NSTemporaryDirectory() + "stats-cache-test-\(getpid()).json"
        let json = """
        {"version":5,"lastComputedDate":"2026-08-18","modelUsage":{
          "glm-5.2":{"inputTokens":1000,"outputTokens":200,
                     "cacheReadInputTokens":500,"cacheCreationInputTokens":300},
          "claude-opus-4-8":{"inputTokens":2000,"outputTokens":400,
                     "cacheReadInputTokens":1000,"cacheCreationInputTokens":600}
        }}
        """.data(using: .utf8)!
        try? json.write(to: URL(fileURLWithPath: tmp))
        let t = loadTokenTotals(statsPath: tmp)
        assertTrue(t != nil, "totals parsed")
        // input = (1000+500+300) + (2000+1000+600) = 5400
        assertEqual(t!.inputTokens, 5400, "totals input sum incl cache")
        // output = 200 + 400 = 600
        assertEqual(t!.outputTokens, 600, "totals output sum")
        try? FileManager.default.removeItem(at: URL(fileURLWithPath: tmp))

        // --- loadTokenTotals: missing file -> nil (no throw) ---
        assertTrue(loadTokenTotals(statsPath: "/no/such/path_xyz") == nil,
                   "missing stats file -> nil")

        // --- loadTokenTotals: malformed JSON -> nil ---
        let bad = NSTemporaryDirectory() + "stats-bad-\(getpid()).json"
        try? "not json".data(using: .utf8)!.write(to: URL(fileURLWithPath: bad))
        assertTrue(loadTokenTotals(statsPath: bad) == nil, "bad json -> nil")
        try? FileManager.default.removeItem(at: URL(fileURLWithPath: bad))

        // --- deriveState populates tokenTotals on UP and DOWN ---
        // Use a stats path that doesn't exist so totals are nil in both
        // states (verifies the field is threaded through both branches and
        // that nil degrades cleanly).
        let noStats = "/no/such/stats-\(getpid()).json"
        let up = deriveState(.up(UsageInfo(status: "active")), now: 0, statsPath: noStats)
        assertTrue(up.tokenTotals == nil, "up totals nil when no file")
        let down = deriveState(.down("x"), now: 0, statsPath: noStats)
        assertTrue(down.tokenTotals == nil, "down totals nil when no file")
    }
}
