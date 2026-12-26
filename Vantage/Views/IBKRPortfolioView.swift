//
//  IBKRPortfolioView.swift
//  Vantage
//
//  Pages reached from the Me tab (HomeTabs.swift): Performance, Weekly review.
//

import SwiftUI
import Combine
import Supabase

/// Scorecard of the selected book (Real / Paper): totals, by strategy, every trade.
struct PerformanceView: View {
    @ObservedObject private var store = BridgeDocsStore.shared
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                BDFreshness(account: store.account, updated: store.accountUpdated)
                if let sc = store.scorecard, sc.closed + sc.open > 0 {
                    BDCard {
                        HStack {
                            BDStat(label: "Closed", value: "\(sc.closed)")
                            BDStat(label: "Win", value: sc.closed > 0 ? "\(Int(Double(sc.wins) / Double(sc.closed) * 100))%" : "—")
                            BDStat(label: "P&L", value: Fmt.money(sc.pnl, signed: true), color: Fmt.pnlColor(sc.pnl))
                            BDStat(label: "vs SPY", value: Fmt.money(sc.edge, signed: true), color: Fmt.pnlColor(sc.edge))
                        }
                        if sc.open > 0 {
                            Text("\(sc.open) still open · \(Fmt.money(sc.openPnl, signed: true)) not yet realised")
                                .font(.system(size: 13)).foregroundStyle(Fmt.pnlColor(sc.openPnl))
                        }
                        Text("vs SPY = the closed trades' P&L minus what the same money would have made in SPY over the same days.")
                            .font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    if !sc.groups.isEmpty {
                        BDSectionTitle(text: "By strategy")
                        ForEach(sc.groups) { GroupRow(g: $0) }
                    }
                    if !sc.trades.isEmpty {
                        BDSectionTitle(text: "Trades")
                        VStack(spacing: 0) {
                            ForEach(sc.trades) { t in
                                // desc = "10 XYZ @ 100.00" -> the ticker is the first word made of letters
                                if let sym = t.desc.split(separator: " ").first(where: { $0.allSatisfy { $0.isLetter || $0 == "." } }) {
                                    TickerLink(symbol: String(sym)) { TradeRowBD(t: t) }
                                } else {
                                    TradeRowBD(t: t)
                                }
                                if t.id != sc.trades.last?.id { Divider().overlay(Color.vantageBorder) }
                            }
                        }
                        .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 12))
                    }
                } else if store.loading && store.scorecard == nil {
                    ProgressView().frame(maxWidth: .infinity).padding(30)
                } else {
                    BDEmpty(text: store.isReal ? accountText("No real-money trades yet.") : "No paper trades yet.")
                }
                if let other = store.account?.other, !other.isEmpty {
                    BDSectionTitle(text: "Other holdings")
                    ForEach(other) { o in
                        HStack {
                            Text(prettyContracts(o.desc)).font(.system(size: 12, design: .monospaced))
                            Spacer()
                            Text("\(o.qty, specifier: "%g") · \(Fmt.money(o.value))").font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                        }
                        .padding(10).background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 10))
                    }
                }
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Performance")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load(force: true) }
    }
}

struct GroupRow: View {
    let g: BDGroup
    var body: some View {
        BDCard {
            Text(g.name).font(.system(size: 13, weight: .semibold))
            HStack {
                BDStat(label: "Closed", value: "\(g.closed)")
                BDStat(label: "Win", value: g.closed > 0 ? "\(Int(Double(g.wins) / Double(g.closed) * 100))%" : "—")
                BDStat(label: "P&L", value: Fmt.money(g.pnl, signed: true), color: Fmt.pnlColor(g.pnl))
                BDStat(label: "vs SPY", value: Fmt.money(g.edge, signed: true), color: Fmt.pnlColor(g.edge))
            }
            if g.open > 0 {
                Text("\(g.open) still open · \(Fmt.money(g.openPnl, signed: true)) not yet realised")
                    .font(.system(size: 13)).foregroundStyle(.secondary)
            }
        }
    }
}

struct EvaluationCard: View {
    let ev: BDEvaluation
    let updated: Date?

    private func color(_ v: String?) -> Color {
        switch v {
        case "keep": return .vantageGreen
        case "cut", "pause": return .vantageRed
        default: return .orange
        }
    }

    var body: some View {
        BDCard(stroke: color(ev.overall).opacity(0.4)) {
            HStack {
                Text("CLAUDE'S WEEKLY REVIEW").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                if let o = ev.overall { BDBadge(text: o.uppercased(), color: color(o)) }
            }
            Text(ev.headline).font(.system(size: 14, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
            if let s = ev.sampleNote {
                Text(s).font(.system(size: 11)).foregroundStyle(.orange).lineLimit(2)
            }
        }
        if let ss = ev.strategies, !ss.isEmpty {
            BDCard {
                Text("BY STRATEGY").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                ForEach(ss) { st in
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        BDBadge(text: st.verdict.uppercased(), color: color(st.verdict)).fixedSize().frame(width: 64, alignment: .leading)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(st.name).font(.system(size: 12, weight: .semibold))
                            Text(st.note).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(2)
                        }
                    }
                }
            }
        }
        if let a = ev.actions, !a.isEmpty {
            BDCard {
                Text("TO DO").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                ForEach(a, id: \.self) { x in
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(alignment: .firstTextBaseline, spacing: 6) {
                            Image(systemName: "circle").font(.system(size: 6)).foregroundStyle(.secondary)
                            Text(x).font(.system(size: 13)).fixedSize(horizontal: false, vertical: true)
                        }
                        // A review item is a job — hand it to Claude (it does what it may do itself, asks for the rest)
                        AskClaudePill(label: "Do it", icon: "checkmark.circle", note: "From your weekly review: \(x). Do what's yours to do now and tell me what needs my tap.")
                    }
                }
            }
        }
        if ev.reviewerNote != nil {
            BDCard {
                DisclosureGroup {
                    Text(ev.reviewerNote ?? "").font(.system(size: 11)).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true).padding(.top, 4)
                } label: {
                    Text("Reviewer notes").font(.system(size: 12, weight: .semibold))
                }
            }
        }
        HStack {
            if let w = ev.weekOf { Text("Week of \(tradeDay(w))").font(.system(size: 12)).foregroundStyle(.secondary) }
            Spacer()
            if let u = updated { Text(u, format: .dateTime.month(.abbreviated).day().hour().minute()).font(.system(size: 10)).foregroundStyle(.secondary) }
        }
    }
}

/// "2026-11-04" -> "4 Nov"
func tradeDay(_ s: String) -> String {
    let p = s.prefix(10).split(separator: "-")
    guard p.count == 3, let m = Int(p[1]), let d = Int(p[2]), (1...12).contains(m) else { return s }
    let months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
    return "\(d) \(months[m - 1])"
}

/// Any "2026-11-06" inside server text -> "6 Nov".
func prettyDates(_ text: String) -> String {
    guard let re = try? NSRegularExpression(pattern: "\\b(20\\d\\d-\\d\\d-\\d\\d)\\b") else { return text }
    var out = text
    for m in re.matches(in: text, range: NSRange(location: 0, length: (text as NSString).length)).reversed() {
        let d = (text as NSString).substring(with: m.range(at: 1))
        out = (out as NSString).replacingCharacters(in: m.range, with: tradeDay(d))
    }
    return out
}

private struct TradeRowBD: View {
    let t: BDTrade
    var body: some View {
        HStack(spacing: 10) {
            RoundedRectangle(cornerRadius: 2).fill(t.status == "open" ? Color.secondary : Fmt.pnlColor(t.pnl)).frame(width: 3, height: 30)
            VStack(alignment: .leading, spacing: 3) {
                Text(prettyContracts(t.desc)).font(.system(size: 14, weight: .semibold, design: .monospaced)).lineLimit(1)
                Text([tradeDay(t.opened), t.days == 1 ? "1 day" : "\(t.days) days", t.status == "open" ? "still open" : t.exit].joined(separator: " · "))
                    .font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
            }
            Spacer(minLength: 6)
            VStack(alignment: .trailing, spacing: 3) {
                Text(Fmt.money(t.pnl, signed: true)).font(.system(size: 14, weight: .bold, design: .monospaced))
                    .foregroundStyle(Fmt.pnlColor(t.pnl))
                if let e = t.edge {
                    Text("vs SPY \(Fmt.money(e, signed: true))").font(.system(size: 11, design: .monospaced)).foregroundStyle(Fmt.pnlColor(e))
                }
            }
        }
        .padding(.horizontal, 12).padding(.vertical, 9)
    }
}

/// App -> server requests that aren't orders.
enum BridgeRequests {
    static func resumeLive() async -> Bool {
        struct Req: Encodable { let kind: String; let symbol: String; let amount_usd: Double; let note: String? }
        do {
            try await SupabaseConfig.client.from("bridge_requests")
                .insert(Req(kind: "resume_live", symbol: "LIVE", amount_usd: 1, note: "resume after brake"))
                .execute()
            return true
        } catch {
            return false
        }
    }
}
