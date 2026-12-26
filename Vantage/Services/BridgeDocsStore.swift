//
//  BridgeDocsStore.swift
//  Vantage
//
//  Read-only documents the server publishes to Supabase (bridge_docs):
//  account (positions, already computed), scorecard (vs SPY), market status, protection.
//  The app never computes trading numbers itself — it shows what the server computed.
//

import Foundation
import SwiftUI
import Supabase
import Combine

// MARK: - Documents (camelCase on the wire, so no CodingKeys needed)

struct BDAccount: Decodable {
    let generatedAt: String?
    let accountId: String?
    let isPaper: Bool?
    let netLiq: Double?
    let cash: Double?
    let freeCash: Double?
    let swing: [BDSwing]
    let other: [BDOther]
    let openOrders: Int?
}

struct BDSwing: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let qty: Int
    let entry: Double?
    let last: Double?
    let stop: Double?
    let pnl: Double?
    let r: Double?
    let hasStop: Bool?
}

struct BDOther: Decodable, Identifiable {
    var id: String { desc }
    let symbol: String
    let secType: String
    let qty: Double
    let last: Double?
    let value: Double?
    let desc: String
}

struct BDScorecard: Decodable {
    let asOf: String?
    let enough: Bool
    let closed: Int
    let open: Int
    let wins: Int
    let pnl: Double?
    let spy: Double?
    let edge: Double?
    let openPnl: Double?
    let weekN: Int?
    let weekPnl: Double?
    let weekSpy: Double?
    let groups: [BDGroup]
    let trades: [BDTrade]
}

struct BDGroup: Decodable, Identifiable {
    var id: String { name }
    let name: String
    let closed: Int
    let wins: Int
    let pnl: Double?
    let spy: Double?
    let edge: Double?
    let open: Int
    let openPnl: Double?
}

struct BDTrade: Decodable, Identifiable {
    let id: String
    let opened: String
    let label: String
    let desc: String
    let exit: String
    let days: Int
    let pnl: Double?
    let r: Double?
    let edge: Double?
    let status: String
}

/// Claude's weekly review of the results.
struct BDEvaluation: Decodable {
    let weekOf: String?
    let headline: String
    let overall: String?            // keep | adjust | pause
    let sampleNote: String?
    let strategies: [BDStrategyVerdict]?
    let reviewerNote: String?
    let actions: [String]?
}

struct BDStrategyVerdict: Decodable, Identifiable {
    var id: String { name }
    let name: String
    let verdict: String             // keep | watch | cut
    let note: String
}

private struct EvaluationRow: Decodable { let doc: BDEvaluation; let updated_at: String? }

/// Protection status (ibkr_bridge/guardview.py): kill switch, brake, guard, managed positions.
struct BDGuard: Decodable {
    let asOf: String?
    let control: BDControl
    let brake: BDBrakeState?
    let guardInfo: BDGuardInfo

    enum CodingKeys: String, CodingKey {
        case asOf, control, brake
        case guardInfo = "guard"
    }
}
struct BDControl: Decodable { let paper: BDPause; let live: BDPause }
struct BDPause: Decodable { let paused: Bool?; let since: String?; let why: String? }
struct BDBrakeState: Decodable { let on: Bool; let why: String?; let peak: Double?; let last: Double? }
struct BDGuardInfo: Decodable {
    let enabled: Bool
    let checkedAt: String?
    let watching: Int?
    let intervalSec: Int?
    let rules: [String]
    let alerts: [BDGuardAlert]
}
struct BDGuardAlert: Decodable, Identifiable { var id: String { (at ?? "") + title }; let at: String?; let title: String; let body: String? }
/// Daily brief at the close (ibkr_bridge/brief.py).
struct BDBrief: Decodable {
    let date: String
    let headline: String
    let lines: [String]
    let sides: [String: BDBriefSide]
    let did: [String]
    let alerts: [String]
    let waiting: [String]
    let tomorrow: [String]
}
struct BDBriefSide: Decodable {
    let open: Int
    let openPnl: Double
    let realised: Double
    let closedToday: Int
    let realisedToday: Double
    let change: Double?
    let strategies: [BDBriefStrategy]
}
struct BDBriefStrategy: Decodable, Identifiable {
    var id: String { label }
    let label: String
    let open: Int
    let openPnl: Double
    let closedToday: Int
    let realisedToday: Double
}

/// The REAL IBKR account as read by the server (shield / full mode). ibkr_bridge/remote.live_holdings
struct BDLiveAccount: Decodable {
    let accountId: String?
    let netLiq: Double
    let cash: Double
    let positions: [BDLivePosition]
    let asOf: String?
    let mode: String?
    let brake: Bool?
    let accounts: [BDRealAccount]?
    let totalNetLiq: Double?
}
/// One real IBKR account by purpose (accounts.py): Active / Income / Long-term.
struct BDRealAccount: Decodable, Identifiable {
    let id: String
    let role: String
    let label: String
    let netLiq: Double?
    let cash: Double?
    let positions: [BDLivePosition]?
    let funded: Bool?
    let note: String?
    let error: String?
}
struct BDLivePosition: Decodable, Identifiable {
    var id: String { desc }
    let symbol: String
    let secType: String
    let qty: Double
    let price: Double?
    let value: Double?
    let cost: Double?
    let desc: String
}
/// Market status (ibkr_bridge/regime.py).
struct BDRegime: Decodable {
    let state: String
    let action: String?
    let why: [String]?
    let since: String?
}
private struct RegimeRow: Decodable { let doc: BDRegime; let updated_at: String? }
/// Market pulse (ibkr_bridge/pulse.py): levels, trend, VIX regime, briefs, level-break alerts.
struct BDPulse: Decodable {
    let asOf: String?
    let instruments: [BDPulseInst]
    let vix: BDPulseVix?
    let macro: [String: BDPulseMacro]?
    let expectedMove: Double?
    let alerts: [BDPulseAlert]
    let briefs: [String: BDPulseAlert]?
}
struct BDPulseInst: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String; let price: Double; let chg: Double; let trend: String; let rsi: Int?
    let support: BDPulseLevel?; let resistance: BDPulseLevel?; let levels: [BDPulseLevel]
    let high: Double?; let low: Double?
    let session: String?; let extended: Bool?
    /// "pre-market" / "after hours" when the price is an extended-hours print, else the trend label.
    var priceNote: String? {
        guard extended ?? false else { return nil }
        return usMarketWeekendNow() ? "Fri \(session ?? "")".trimmingCharacters(in: .whitespaces) : session   // at the weekend: the last session's label, not "after hours"
    }
}
/// Fri 20:00 ET → Sun 20:00 ET: US stock prices are frozen at Friday's last print.
func usMarketWeekendNow(_ now: Date = Date()) -> Bool {
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(identifier: "America/New_York") ?? .current
    let wd = cal.component(.weekday, from: now), h = cal.component(.hour, from: now)   // 1 = Sunday
    return wd == 7 || (wd == 1 && h < 20) || (wd == 6 && h >= 20)
}
/// Mon–Fri 09:30–16:00 New York (holidays not known here) — "stale" warnings only matter then.
func usRegularHoursNow(_ now: Date = Date()) -> Bool {
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(identifier: "America/New_York") ?? .current
    let wd = cal.component(.weekday, from: now)
    let m = cal.component(.hour, from: now) * 60 + cal.component(.minute, from: now)
    return (2...6).contains(wd) && m >= 570 && m < 960
}
struct BDPulseLevel: Decodable, Identifiable { var id: String { name + "\(price)" }; let name: String; let price: Double }
struct BDPulseVix: Decodable { let level: Double; let chg: Double?; let band: String; let nine: Double?; let three: Double?; let ratio: Double? }
struct BDPulseMacro: Decodable { let last: Double; let chg: Double }
struct BDPulseAlert: Decodable, Identifiable { var id: String { (at ?? t ?? "") + title }; let t: String?; let at: String?; let title: String; let body: String }
private struct PulseRow: Decodable { let doc: BDPulse; let updated_at: String? }
private struct LiveAccountRow: Decodable { let doc: BDLiveAccount; let updated_at: String? }
private struct GuardRow: Decodable { let doc: BDGuard; let updated_at: String? }
private struct BriefRow: Decodable { let doc: BDBrief }
private struct AccountRow: Decodable { let doc: BDAccount; let updated_at: String? }
private struct ScorecardRow: Decodable { let doc: BDScorecard }

// MARK: - Store

@MainActor
final class BridgeDocsStore: ObservableObject {
    static let shared = BridgeDocsStore()

    /// Which book the account pages show: "real" (all real accounts) or "paper".
    @Published var book: String = UserDefaults.standard.string(forKey: "vantage.book") ?? "real" {
        didSet { UserDefaults.standard.set(book, forKey: "vantage.book") }
    }
    @Published private(set) var paperAccount: BDAccount?
    @Published private(set) var realAccount: BDAccount?
    @Published private(set) var paperScorecard: BDScorecard?
    @Published private(set) var realScorecard: BDScorecard?
    @Published private(set) var paperUpdated: Date?
    @Published private(set) var realUpdated: Date?
    var isReal: Bool { book == "real" }
    var account: BDAccount? { isReal ? realAccount : paperAccount }
    var scorecard: BDScorecard? { isReal ? realScorecard : paperScorecard }
    var accountUpdated: Date? { isReal ? realUpdated : paperUpdated }
    @Published private(set) var evaluation: BDEvaluation?
    @Published private(set) var evaluationUpdated: Date?
    @Published private(set) var guardDoc: BDGuard?
    @Published private(set) var guardUpdated: Date?
    @Published private(set) var brief: BDBrief?
    @Published private(set) var liveAccount: BDLiveAccount?
    @Published private(set) var pulse: BDPulse?
    @Published private(set) var regime: BDRegime?
    @Published private(set) var regimeUpdated: Date?
    @Published private(set) var pulseUpdated: Date?
    @Published private(set) var liveUpdated: Date?
    @Published private(set) var loading = false
    @Published private(set) var lastError: String?

    private let client = SupabaseConfig.client
    private var lastLoad = Date.distantPast

    /// updated_at of each document as last applied — unchanged documents are never downloaded or decoded again.
    private var seenAt: [String: String] = [:]
    private struct AgeRow: Decodable { let kind: String; let updated_at: String? }
    private static let kinds = ["account", "scorecard", "account_live", "scorecard_live", "evaluation",
                                "guard", "regime", "pulse", "live_account", "brief"]

    private func row<T: Decodable>(_ kind: String) async -> T? {
        let rows: [T]? = try? await client.from("bridge_docs")
            .select("doc,updated_at").eq("kind", value: kind).limit(1).execute().value
        return rows?.first
    }

    /// Reloads the documents that CHANGED since the last load: one tiny query for every document's updated_at, then
    /// only the changed ones are fetched + decoded, and everything is applied in one pass (one redraw).
    /// Calls within 10 s of each other are coalesced.
    func load(force: Bool = false) async {
        guard force || Date().timeIntervalSince(lastLoad) > 10 else { return }
        lastLoad = Date()
        let first = paperAccount == nil && realAccount == nil
        if first && !loading { loading = true }
        defer { if loading { loading = false } }

        let ages: [AgeRow]? = try? await client.from("bridge_docs")
            .select("kind,updated_at").in("kind", values: Self.kinds).execute().value
        var age: [String: String] = [:]
        for r in ages ?? [] { age[r.kind] = r.updated_at ?? "" }
        let reachable = ages != nil
        let want = Set(Self.kinds.filter { !reachable || age[$0] != seenAt[$0] })   // missing on server = nothing to fetch
        if want.isEmpty { return }

        var acc: AccountRow? = nil
        if want.contains("account") { acc = await row("account") }
        var sc: ScorecardRow? = nil
        if want.contains("scorecard") { sc = await row("scorecard") }
        var accLive: AccountRow? = nil
        if want.contains("account_live") { accLive = await row("account_live") }
        var scLive: ScorecardRow? = nil
        if want.contains("scorecard_live") { scLive = await row("scorecard_live") }
        var ev: EvaluationRow? = nil
        if want.contains("evaluation") { ev = await row("evaluation") }
        var gd: GuardRow? = nil
        if want.contains("guard") { gd = await row("guard") }
        var rg: RegimeRow? = nil
        if want.contains("regime") { rg = await row("regime") }
        var pl: PulseRow? = nil
        if want.contains("pulse") { pl = await row("pulse") }
        var la: LiveAccountRow? = nil
        if want.contains("live_account") { la = await row("live_account") }
        var br: BriefRow? = nil
        if want.contains("brief") { br = await row("brief") }

        // Apply in one synchronous pass -> SwiftUI redraws once.
        if let r = acc { paperAccount = r.doc; paperUpdated = r.updated_at.flatMap { parseISO($0) } }
        if let r = sc { paperScorecard = r.doc }
        if let r = accLive { realAccount = r.doc; realUpdated = r.updated_at.flatMap { parseISO($0) } }
        if let r = scLive { realScorecard = r.doc }
        if let r = ev { evaluation = r.doc; evaluationUpdated = r.updated_at.flatMap { parseISO($0) } }
        if let r = gd { guardDoc = r.doc; guardUpdated = r.updated_at.flatMap { parseISO($0) } }
        if let r = rg { regime = r.doc; regimeUpdated = r.updated_at.flatMap { parseISO($0) } }
        if let r = pl { pulse = r.doc; pulseUpdated = r.updated_at.flatMap { parseISO($0) } }
        if let r = la { liveAccount = r.doc; liveUpdated = r.updated_at.flatMap { parseISO($0) } }
        if let r = br { brief = r.doc }
        let got: [String: Bool] = ["account": acc != nil, "scorecard": sc != nil, "account_live": accLive != nil,
                                   "scorecard_live": scLive != nil, "evaluation": ev != nil,
                                   "guard": gd != nil, "regime": rg != nil,
                                   "pulse": pl != nil,
                                   "live_account": la != nil, "brief": br != nil]
        for k in want where got[k] == true { seenAt[k] = age[k] ?? "" }
        let err: String? = reachable ? nil : "Couldn't reach the server — showing the last data."
        if lastError != err { lastError = err }
    }
}

// MARK: - Formatting

enum Fmt {
    static func money(_ v: Double?, signed: Bool = false) -> String {
        guard let v else { return "—" }
        let s = abs(v).formatted(.currency(code: "USD").precision(.fractionLength(0)))
        if signed { return (v >= 0 ? "+" : "−") + s }
        return v < 0 ? "−" + s : s
    }
    static func price(_ v: Double?) -> String {
        guard let v else { return "—" }
        return String(format: "%.2f", v)
    }
    static func strike(_ v: Double) -> String {
        v.truncatingRemainder(dividingBy: 1) == 0 ? String(Int(v)) : String(format: "%.1f", v)
    }
    static func pnlColor(_ v: Double?) -> Color {
        guard let v, v != 0 else { return .secondary }
        return v > 0 ? .vantageGreen : .vantageRed
    }
}
