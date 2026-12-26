//
//  VantageShared.swift  (an identical copy lives in Vantage/Services/ — keep both the same, except SellNowHandler)
//

import Foundation
#if os(iOS)
import ActivityKit
import AppIntents
#endif

let vantageAppGroup = "group.com.example.vantage"

/// Your Supabase project (Settings > API). The publishable key is made for clients: row level security and the
/// per-device read key decide what it may read. Blank = the simulation on this Mac (Services/Simulation.swift).
let vantageSupabaseURL = ""
let vantageSupabaseKey = ""

nonisolated let vantageSimulation = vantageSupabaseURL.isEmpty || vantageSupabaseKey.isEmpty
/// The server the app and the widgets talk to. In the simulation: ibkr_bridge/sim/app.py, which has the same two values.
let vantageServerURL = vantageSimulation ? "http://localhost:8747" : vantageSupabaseURL
let vantageServerKey = vantageSimulation ? "simulation" : vantageSupabaseKey

#if os(iOS)
struct TradeActivityAttributes: ActivityAttributes {
    public struct ContentState: Codable, Hashable {
        var last: Double
        var avg: Double
        var qty: Double
        var pnl: Double
        var pnlPct: Double
        var dayPnl: Double
        var stop: Double?
        var stopDist: Double?
        var target: Double?
        var targetDist: Double?
        var updatedAt: Double
        var armedUntil: Double
        var note: String?
    }
    var symbol: String
    var label: String
    var isOption: Bool
}

/// Same identifier as the app's copy: a LiveActivityIntent runs in the APP's process (SellNowHandler there).
struct SellNowIntent: LiveActivityIntent {
    static let title: LocalizedStringResource = "Sell now"
    static let description = IntentDescription("Sell a followed position at the bid (tap twice).")
    static let openAppWhenRun: Bool = false

    @Parameter(title: "Symbol") var symbol: String

    init() {}
    init(symbol: String) { self.symbol = symbol }

    func perform() async throws -> some IntentResult { .result() }
}
#endif

struct WidgetSummary: Codable {
    struct Level: Codable { let name: String?; let price: Double? }
    struct Inst: Codable { let symbol: String?; let price: Double?; let chg: Double?; let support: Level?; let resistance: Level? }
    struct Pos: Codable { let symbol: String?; let chg: Double?; let openPnl: Double?; let last: Double?; let stop: Double?; let secType: String? }
    let asOf: String?
    let state: String?
    let action: String?
    let instruments: [Inst]?
    let vix: Double?
    let netLiq: Double?
    let dayPnl: Double?
    let openPnl: Double?
    let session: String?
    let positions: [Pos]?
    let waiting: Int?
    /// Up to 3 real orders waiting for the owner's tap — the widget can Skip one; approving opens the app.
    struct Ord: Codable, Hashable { let id: String?; let symbol: String?; let line: String? }
    let orders: [Ord]?
    let todo: Todo?

    /// What to do now (server widgetdoc.py).
    struct Todo: Codable {
        struct Action: Codable { let title: String?; let detail: String?; let tone: String?; let link: String? }
        struct Session: Codable { let open: Bool?; let label: String?; let opensAt: String? }
        let action: Action?
        let session: Session?
    }

    var nextLevel: String? {
        guard let i = instruments?.first, let p = i.price else { return nil }
        let s = i.support?.price, r = i.resistance?.price
        let pick: (Double, String)? = {
            switch (s, r) {
            case let (s?, r?): return (p - s) <= (r - p) ? (s, "support") : (r, "resistance")
            case let (s?, nil): return (s, "support")
            case let (nil, r?): return (r, "resistance")
            default: return nil
            }
        }()
        guard let (v, w) = pick else { return nil }
        return "\(i.symbol ?? "SPY") \(String(format: v >= 100 ? "%.0f" : "%.2f", v)) \(w)"
    }
}
