//
//  HeatViews.swift
//  Vantage
//
//  "If every stop hits" — all real trades together, so the total risk across positions is visible and not only
//  the risk of one trade. Server heat.py -> doc 'heat'.
//

import SwiftUI
import Combine
import Supabase

struct BDHeatRow: Decodable, Identifiable, Hashable {
    var id: String { symbol + kind + String(risk) }
    let symbol: String
    let kind: String
    let risk: Double
    let gap: Double?
    let stop: Double?
    let last: Double?
    let why: String?
    let unprotected: Bool?
}

/// Book Greeks (server greeks.py, inside the heat doc): how the whole real book moves with SPY, volatility and time.
struct BDGreekTotals: Decodable {
    let spyDelta: Double?; let perSpyPct: Double?; let vega: Double?; let theta: Double?; let gammaPct: Double?
}
struct BDGreekRow: Decodable, Identifiable, Hashable {
    var id: String { symbol }
    let symbol: String; let kind: String?; let spyDeltaUsd: Double?; let iv: Double?; let delta: Double?
}
struct BDGreeks: Decodable {
    let totals: BDGreekTotals?
    let netLiq: Double?
    let line: String?
    let rows: [BDGreekRow]?
}


struct BDHeat: Decodable {
    let asOf: String?
    let netLiq: Double
    let total: Double
    let totalPct: Double?
    let gap: Double
    let gapPct: Double?
    let held: Double
    let working: Double
    let waiting: Double
    let coreValue: Double?
    let coreFall: Double?
    let rows: [BDHeatRow]
    let unprotected: [String]?
    let headline: String?
    let greeks: BDGreeks?

    enum CodingKeys: String, CodingKey {
        case asOf, netLiq, total, totalPct, gap, gapPct, held, working, waiting, coreValue, coreFall, rows
        case unprotected, headline, greeks
    }
    init(from d: Decoder) throws {
        let c = try d.container(keyedBy: CodingKeys.self)
        asOf = try c.decodeIfPresent(String.self, forKey: .asOf)
        netLiq = try c.decode(Double.self, forKey: .netLiq)
        total = try c.decode(Double.self, forKey: .total)
        totalPct = try c.decodeIfPresent(Double.self, forKey: .totalPct)
        gap = try c.decode(Double.self, forKey: .gap)
        gapPct = try c.decodeIfPresent(Double.self, forKey: .gapPct)
        held = try c.decode(Double.self, forKey: .held)
        working = try c.decode(Double.self, forKey: .working)
        waiting = try c.decode(Double.self, forKey: .waiting)
        coreValue = try c.decodeIfPresent(Double.self, forKey: .coreValue)
        coreFall = try c.decodeIfPresent(Double.self, forKey: .coreFall)
        rows = try c.decode([BDHeatRow].self, forKey: .rows)
        unprotected = try c.decodeIfPresent([String].self, forKey: .unprotected)
        headline = try c.decodeIfPresent(String.self, forKey: .headline)
        greeks = (try? c.decodeIfPresent(BDGreeks.self, forKey: .greeks)) ?? nil     // never hides the risk page
    }
}

@MainActor
final class HeatStore: ObservableObject {
    static let shared = HeatStore()
    @Published private(set) var doc: BDHeat?
    @Published private(set) var loaded = false
    private var updatedAt: String?
    private struct Age: Decodable { let updated_at: String }
    private struct Row: Decodable { let doc: BDHeat }

    func load() async {
        defer { if !loaded { loaded = true } }
        let client = SupabaseConfig.client
        guard let a: [Age] = try? await client.from("bridge_docs").select("updated_at")
            .eq("kind", value: "heat").limit(1).execute().value, let u = a.first?.updated_at, u != updatedAt else { return }
        guard let r: [Row] = try? await client.from("bridge_docs").select("doc")
            .eq("kind", value: "heat").limit(1).execute().value, let d = r.first?.doc else { return }
        updatedAt = u
        doc = d
    }
}

/// There is no total-risk budget — the total is information, so it carries no warning colour.
let heatTint = Color.white.opacity(0.7)

/// Bar: what's at risk if every stop hits (+ the gap scenario as a lighter extension). No budget marks.
struct HeatBar: View {
    let pct: Double
    let gapPct: Double?
    var adding: Double? = nil            // a new trade's share (idea plan / order), drawn on top
    var body: some View {
        GeometryReader { g in
            let scale = max(0.10, (gapPct ?? pct) * 1.05, (pct + (adding ?? 0)) * 1.05)
            let w = g.size.width
            let x: (Double) -> CGFloat = { CGFloat(min(1, max(0, $0 / scale))) * w }
            ZStack(alignment: .leading) {
                Capsule().fill(Color.white.opacity(0.07)).frame(height: 12)
                if let gp = gapPct, gp > pct {
                    Capsule().fill(heatTint.opacity(0.25)).frame(width: x(gp), height: 12)
                }
                Capsule().fill(heatTint).frame(width: x(pct), height: 12)
                if let a = adding, a > 0 {
                    Rectangle().fill(Color.white.opacity(0.85)).frame(width: max(2, x(pct + a) - x(pct)), height: 12)
                        .offset(x: x(pct))
                }
            }
            .frame(height: 20)
        }
        .frame(height: 20)
    }
}

/// Today: one quiet line normally; the full card only when a holding has no stop.
struct HeatStrip: View {
    @ObservedObject private var store = HeatStore.shared

    private var hot: Bool {
        guard let h = store.doc, h.netLiq > 0 else { return false }
        return !(h.unprotected ?? []).isEmpty
    }

    var body: some View {
        Group {
            if hot {
                HeatCard()
            } else if let h = store.doc, h.netLiq > 0 {
                let pct = h.totalPct ?? 0
                NavigationLink { HeatView() } label: {
                    HStack(spacing: 10) {
                        Image(systemName: "flame.fill").foregroundStyle(.secondary)
                        Text("If every stop hits ").foregroundStyle(.secondary)
                            + Text("−" + Fmt.money(h.total)).bold()
                            + Text(String(format: "  ·  %.1f%% of the account", pct * 100)).foregroundStyle(.secondary)
                        Spacer(minLength: 4)
                        Image(systemName: "chevron.right").font(.system(size: 12, weight: .semibold)).foregroundStyle(.tertiary)
                    }
                    .font(.system(size: 14))
                    .padding(.horizontal, 14).padding(.vertical, 11)
                    .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 14))
                }
                .buttonStyle(.plain)
            }
        }
        .task { await store.load() }
    }
}

/// The full card (Today when it matters, Me → Safety).
struct HeatCard: View {
    @ObservedObject private var store = HeatStore.shared

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
        NavigationLink { HeatView() } label: {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text("IF EVERY STOP HITS").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                    Spacer()
                    Image(systemName: "chevron.right").font(.system(size: 13, weight: .semibold)).foregroundStyle(.tertiary)
                }
                if let h = store.doc, h.netLiq > 0 {
                    let pct = h.totalPct ?? 0
                    HStack(alignment: .firstTextBaseline, spacing: 10) {
                        Text("−" + Fmt.money(h.total)).font(.system(size: 30, weight: .bold, design: .rounded))
                        Text(String(format: "%.1f%% of the account", pct * 100))
                            .font(.system(size: 14, weight: .semibold)).foregroundStyle(.secondary)
                    }
                    HeatBar(pct: pct, gapPct: h.gapPct)
                    Text("Gaps through the stops: about −\(Fmt.money(h.gap)). For information — there is no limit on this total.")
                        .font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    if let u = h.unprotected, !u.isEmpty {
                        Label("No stop: " + u.joined(separator: ", "), systemImage: "exclamationmark.shield.fill")
                            .font(.system(size: 12, weight: .semibold)).foregroundStyle(.orange)
                    }
                } else {
                    Text("Loading…").font(.system(size: 14)).foregroundStyle(.secondary)
                }
            }
            .vCard((store.doc?.unprotected ?? []).isEmpty ? nil : .orange)
        }
        .buttonStyle(.plain)
        if let u = store.doc?.unprotected, !u.isEmpty {          // the gap gets its fix right under the card
            AskClaudePill(label: "Protect \(u.joined(separator: ", "))", icon: "shield", symbol: u.count == 1 ? u[0] : "GENERAL",
                          note: "These holdings have no stop resting at IBKR: \(u.joined(separator: ", ")). Put protective stops on them now.",
                          tone: .orange)
        }
        }
        .task { await store.load() }
    }
}

struct HeatView: View {
    @ObservedObject private var store = HeatStore.shared

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                if let h = store.doc {
                    summary(h)
                    if let g = h.greeks, let t = g.totals { greeksCard(g, t, h) }
                    VSectionHeader(title: "Where it comes from", subtitle: "Biggest first · loss from today's price to the stop")
                    if h.rows.isEmpty {
                        Text("Nothing at risk right now — no holdings with stops and no orders waiting.")
                            .font(.system(size: 14)).foregroundStyle(.secondary)
                    }
                    ForEach(Array(h.rows.enumerated()), id: \.offset) { _, r in row(r, h) }
                    rules(h)
                } else if store.loaded {
                    BDEmpty(text: "No risk reading yet — the server publishes it every 5 minutes while it runs.")
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(40)
                }
            }
            .padding(.horizontal, 16).padding(.bottom, 30)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Total risk")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .vantageRefresh { await store.load() }
        .task { await store.load() }
    }

    private func summary(_ h: BDHeat) -> some View {
        let pct = h.totalPct ?? 0
        return VStack(alignment: .leading, spacing: 12) {
            Text("IF EVERY STOP HITS").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text("−" + Fmt.money(h.total)).font(.system(size: 38, weight: .bold, design: .rounded))
                Text(String(format: "%.1f%%", pct * 100)).font(.system(size: 18, weight: .bold, design: .rounded))
                    .foregroundStyle(.secondary)
            }
            HeatBar(pct: pct, gapPct: h.gapPct)
            HStack(spacing: 6) {
                legend(heatTint, "if every stop hits")
                legend(heatTint.opacity(0.3), "with gaps")
            }
            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                box("Holding", h.held)
                box("Working at IBKR", h.working)
                box("Waiting for your tap", h.waiting)
                box("Gap scenario", h.gap)
            }
            if let c = h.coreValue, c > 0 {
                Text("Not counted: \(Fmt.money(c)) in long-term funds (they need no stop; a 20% market fall would cost ~\(Fmt.money(h.coreFall))).")
                    .font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
        .vCard()
    }

    /// How the whole book moves: SPY-equivalent dollars, $ per 1% SPY move, options' vega / theta.
    private func greeksCard(_ g: BDGreeks, _ t: BDGreekTotals, _ h: BDHeat) -> some View {
        let nl = (g.netLiq ?? 0) > 0 ? (g.netLiq ?? 0) : h.netLiq
        let spy = t.spyDelta ?? 0
        let share = nl > 0 ? spy / nl : 0
        let tone: Color = abs(share) >= 1.5 ? .vantageRed : abs(share) >= 1.0 ? .orange : .primary
        return VStack(alignment: .leading, spacing: 10) {
            Text("HOW THE BOOK MOVES").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(Fmt.money(spy)).font(.system(size: 28, weight: .bold, design: .rounded)).foregroundStyle(tone)
                Text("of SPY").font(.system(size: 14, weight: .semibold)).foregroundStyle(.secondary)
                if nl > 0 {
                    Text(String(format: "· %.0f%% of the account", share * 100)).font(.system(size: 14)).foregroundStyle(.secondary)
                }
            }
            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                gbox("SPY ±1%", "±" + Fmt.money(abs(t.perSpyPct ?? 0)))
                gbox("Time / day", Fmt.money(t.theta ?? 0))
                gbox("Vol +1 pt", Fmt.money(t.vega ?? 0))
                gbox("Biggest", (g.rows ?? []).first.map { prettyContracts($0.symbol) } ?? "—")
            }
            Text("Every holding converted to dollars that move like SPY (leveraged ETFs at their leverage, bonds and gold at zero, options by their delta). Time and volatility come from the options only.")
                .font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
        .vCard(tone == .primary ? nil : tone)
    }

    private func gbox(_ l: String, _ v: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(l.uppercased()).font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
            Text(v).font(.system(size: 17, weight: .bold, design: .rounded)).lineLimit(1).minimumScaleFactor(0.7)
        }
        .padding(10).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 12))
    }

    private func legend(_ c: Color, _ t: String) -> some View {
        HStack(spacing: 4) {
            RoundedRectangle(cornerRadius: 2).fill(c).frame(width: 10, height: 10)
            Text(t).font(.system(size: 11)).foregroundStyle(.secondary)
        }
    }

    private func box(_ l: String, _ v: Double) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(l.uppercased()).font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
            Text("−" + Fmt.money(v)).font(.system(size: 18, weight: .bold, design: .rounded))
        }
        .padding(10).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 12))
    }

    private func row(_ r: BDHeatRow, _ h: BDHeat) -> some View {
        let share = h.total > 0 ? r.risk / h.total : 0
        let c: Color = r.unprotected == true ? .orange : .secondary
        return VStack(alignment: .leading, spacing: 8) {
        HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    TickerLink(symbol: r.symbol) {
                        Text(r.symbol + " ›").font(.system(size: 16, weight: .heavy, design: .monospaced)).lineLimit(1)
                    }
                    VPill(text: kindLabel(r.kind), color: c)
                }
                if let w = r.why { Text(w).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(2) }
            }
            Spacer(minLength: 6)
            VStack(alignment: .trailing, spacing: 2) {
                Text("−" + Fmt.money(r.risk)).font(.system(size: 16, weight: .bold, design: .rounded))
                    .foregroundStyle(Color.vantageRed)
                Text(String(format: "%.0f%% of it", share * 100)).font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
        .contentShape(Rectangle())
        .onTapGesture { if r.kind == "waiting" { vOpenTab(1) } }
        if r.unprotected == true {                          // the gap gets its fix right here
            AskClaudePill(label: "Protect it", icon: "shield", symbol: r.symbol,
                          note: "My \(r.symbol) position has no stop resting at IBKR. Put a protective stop on it now.", tone: .orange)
        }
        }
        .vCard(r.unprotected == true ? .orange : nil, padding: 12)
    }

    private func kindLabel(_ k: String) -> String {
        switch k {
        case "stock": return "HOLDING"
        case "option": return "OPTION"
        case "working": return "WORKING"
        case "waiting": return "WAITING"
        default: return k.uppercased()
        }
    }

    private func rules(_ h: BDHeat) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("How the system uses it").font(.system(size: 17, weight: .bold))
            Text("• Information only: no trade is cut, refused or held because of this total.")
            Text(accountText("• What still limits a trade is per trade: its own max loss, one name's share of the account, real cash only, and a stop on every stock."))
            Text("• A position without a stop counts with the widest stop the rules allow, until it gets one.")
        }
        .font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        .vCard()
    }
}
