//
//  EvidenceViews.swift
//  Vantage
//
//  "Is it working?" (ibkr_bridge/report.py, after every close): closed trades, results per strategy,
//  what the report card stopped, and how Claude's calls did.
//

import SwiftUI
import Combine
import Supabase

struct BDEvidenceStats: Decodable {
    let closed: Int
    let open: Int?
    let winRate: Double?
    let pnl: Double?
    let openPnl: Double?
    let expectancy: Double?
    let avgR: Double?
    let tStat: Double?
    let profitFactor: Double?
    let maxDrawdown: Double?
    let edge: Double?
    let avgDays: Double?
    let verdict: String?
    let why: String?
    let needed: Int?
}
struct BDEvidenceRow: Decodable, Identifiable {
    var id: String { (key ?? "") + label }
    let label: String
    let key: String?
    let closed: Int
    let open: Int?
    let winRate: Double?
    let pnl: Double?
    let openPnl: Double?
    let expectancy: Double?
    let avgR: Double?
    let tStat: Double?
    let profitFactor: Double?
    let maxDrawdown: Double?
    let verdict: String?
    let why: String?
    let needed: Int?
}
struct BDCut: Decodable, Identifiable {
    let strategy: String?
    let label: String?
    let book: String?
    let why: String?
    var id: String { (strategy ?? "") + (book ?? "") }
}
struct BDClaudeGrade: Decodable {
    struct V: Decodable { let n: Int; let right: Int; let hitRate: Double?; let avgExcess: Double? }
    let line: String?
    let n: Int?
    let byVerdict: [String: V]?
}
struct BDEvidence: Decodable {
    let asOf: String?
    let headline: String?
    let cut: [BDCut]?
    let claude: BDClaudeGrade?
    let real: BDEvidenceStats?
    let realStrategies: [BDEvidenceRow]?
}

@MainActor
final class EvidenceStore: ObservableObject {
    static let shared = EvidenceStore()
    @Published private(set) var doc: BDEvidence?
    private struct Row: Decodable { let doc: BDEvidence }
    func load() async {
        let rows: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc").eq("kind", value: "evidence").limit(1).execute().value
        if let r = rows?.first { doc = r.doc }
    }
}

private func verdictColor(_ v: String?) -> Color {
    switch v {
    case "proven": return .vantageGreen
    case "promising": return .vantageGreen
    case "losing": return .vantageRed
    case "unclear": return .orange
    default: return .secondary
    }
}

struct EvidenceView: View {
    @ObservedObject private var store = EvidenceStore.shared
    @State private var loaded = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let d = store.doc {
                    if let r = d.real { realSummary(r) }
                    if let rs = d.realStrategies, !rs.isEmpty {
                        BDSectionTitle(text: accountText("Strategies · real money"))
                        ForEach(rs) { r in strategyCard(r) }
                    }
                    if let c = d.cut, !c.isEmpty { cutCard(c) }
                    if let g = d.claude { claudeCard(g) }
                } else if !loaded {
                    ProgressView().frame(maxWidth: .infinity).padding(30)
                } else {
                    BDEmpty(text: "Appears after the next market close.")
                }
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Is it working?")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load() }
        .task { await store.load(); loaded = true }
    }

    /// Real money, all strategies together — the number that matters.
    private func realSummary(_ t: BDEvidenceStats) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(accountText("REAL MONEY · CLOSED TRADES")).font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
            Text(Fmt.money(t.pnl, signed: true)).font(.system(size: 34, weight: .bold, design: .rounded)).foregroundStyle(Fmt.pnlColor(t.pnl))
            HStack {
                BDStat(label: "Closed", value: "\(t.closed)")
                BDStat(label: "Win", value: t.winRate.map { "\(Int($0 * 100))%" } ?? "—")
                BDStat(label: "Avg R", value: t.avgR.map { String(format: "%+.2f", $0) } ?? "—", color: Fmt.pnlColor(t.avgR))
                BDStat(label: "Open", value: Fmt.money(t.openPnl, signed: true), color: Fmt.pnlColor(t.openPnl))
            }
        }
        .vCard()
    }

    private func strategyCard(_ r: BDEvidenceRow) -> some View {
        let early = (r.verdict ?? "").contains("early")
        // Only a clear loser gets the off switch (not a small negative average, not the owner's own asks)
        let bad = r.verdict == "losing" || (r.closed >= 5 && (r.avgR ?? 0) <= -0.25 && (r.pnl ?? 0) < 0)
        return BDCard(stroke: (r.verdict == "losing" ? Color.vantageRed : Color.vantageBorder).opacity(early ? 0.15 : 0.5)) {
            HStack {
                Text(r.label).font(.system(size: 13, weight: .bold)).lineLimit(1)
                Spacer()
                BDBadge(text: (r.verdict ?? "—").uppercased(), color: verdictColor(r.verdict))
            }
            HStack {
                BDStat(label: "Closed", value: "\(r.closed)")
                BDStat(label: "Win", value: r.winRate.map { "\(Int($0 * 100))%" } ?? "—")
                BDStat(label: "Avg R", value: r.avgR.map { String(format: "%+.2f", $0) } ?? "—", color: Fmt.pnlColor(r.avgR))
                BDStat(label: "P&L", value: Fmt.money(r.pnl, signed: true), color: Fmt.pnlColor(r.pnl))
            }
            if let o = r.open, o > 0 {
                Text("\(o) still open · \(Fmt.money(r.openPnl, signed: true)) not yet realised")
                    .font(.system(size: 13)).foregroundStyle(Fmt.pnlColor(r.openPnl))
            }
            if !early, let w = r.why { Text(w).font(.system(size: 13)).foregroundStyle(.secondary).lineLimit(2) }
            if bad, let k = r.key, !["protect", "core", "cash", "ask"].contains(k) {   // act on the verdict
                SwitchPartPill(key: k)          // a direct switch (Controls), not a request to Claude
            }
        }
    }

    /// Strategies the record says to stop: no new real-money openings until the record recovers.
    private func cutCard(_ c: [BDCut]) -> some View {
        BDCard {
            Text("CUT BY THE REPORT CARD").font(.system(size: 12, weight: .heavy)).foregroundStyle(Color.vantageRed)
            ForEach(c) { x in
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text(x.label ?? x.strategy ?? "").font(.system(size: 13, weight: .semibold))
                        BDBadge(text: (x.book ?? "").uppercased(), color: .secondary)
                    }
                    Text(x.why ?? "").font(.system(size: 13)).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Text(accountText("No new real-money orders from these until their record stops losing. Your own asks still go through."))
                .font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }

    /// Claude's review calls checked against what the stock did next (vs SPY, 10 trading days).
    private func claudeCard(_ g: BDClaudeGrade) -> some View {
        BDCard {
            Text("CLAUDE'S CALLS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            Text(g.line ?? "").font(.system(size: 13, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
            ForEach(["ok", "skip", "fix"], id: \.self) { k in
                if let v = g.byVerdict?[k] {
                    HStack {
                        Text(k == "ok" ? "Said buy" : k == "skip" ? "Said skip" : "Changed the order")
                            .font(.system(size: 14))
                        Spacer()
                        Text("\(v.right)/\(v.n) right").font(.system(size: 14, design: .monospaced))
                        Text(String(format: "%+.1f%% vs SPY", (v.avgExcess ?? 0) * 100))
                            .font(.system(size: 13, design: .monospaced))
                            .foregroundStyle(((v.avgExcess ?? 0) >= 0) == (k == "ok") ? Color.vantageGreen : Color.vantageRed)
                    }
                }
            }
        }
    }
}
