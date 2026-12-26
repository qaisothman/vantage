//
//  WeekScoreViews.swift
//  Vantage
//
//  "The week by part". Server doc 'weekscore' (ibkr_bridge/partscore.py):
//  what each part of the system made or lost this week (real money, after fees) next to SPY, and a verdict
//  from its whole record. Information only — switches stay in Controls.
//

import SwiftUI

// MARK: - Doc (lenient)

struct WSSymbol: Decodable, Hashable { let symbol: String; let amount: Double? }

struct WSPart: Decodable, Identifiable {
    let key: String
    let label: String?
    let group: String?
    let week: Double?
    let weekFees: Double?
    let weekTrades: Int?
    let weekWins: Int?
    let total: Double?
    let closedNet: Double?
    let candidate: Bool?
    let trades: Int?
    let wins: Int?
    let avg: Double?
    let verdict: String?
    let verdictText: String?
    let off: Bool?
    let note: String?
    let worst: [WSSymbol]?
    let best: [WSSymbol]?
    var id: String { key }
}

struct WSJudge: Decodable, Identifiable {
    let key: String
    let label: String?
    let verdict: String?
    let line: String?
    let old: Bool?
    var id: String { key }
}

struct WSTotals: Decodable {
    let week: Double?; let weekFees: Double?; let system: Double?; let yours: Double?; let trades: Int?; let wins: Int?
}
struct WSQuick: Decodable { let n: Int?; let won: Int?; let net: Double?; let fees: Double? }
struct WSMarket: Decodable { let spyPct: Double?; let spyAtExposure: Double?; let avgExposure: Double? }

struct WSDoc: Decodable {
    let at: String?
    let week: String?
    let through: String?
    let final: Bool?
    let totals: WSTotals?
    let quick: WSQuick?
    let market: WSMarket?
    let parts: [WSPart]?
    let judges: [WSJudge]?
    let gaps: [String]?
    let note: String?

    static let short: DateFormatter = {
        let f = DateFormatter(); f.locale = Locale(identifier: "en_US_POSIX"); f.dateFormat = "d MMM"
        f.timeZone = TimeZone(identifier: "America/New_York"); return f
    }()

    var weekTitle: String {
        guard let w = week, let d = PNLDates.iso.date(from: w) else { return "This week" }
        return "Week of \(WSDoc.short.string(from: d))"
    }
}

// MARK: - Page

struct WeekScoreView: View {
    @ObservedObject private var store = PagesStore.shared
    @State private var showEarly = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                if let d = store.weekscore {
                    hero(d)
                    let parts = d.parts ?? []
                    let judged = parts.filter { $0.verdict == "losing" || $0.verdict == "earning" }
                    let early = parts.filter { !($0.verdict == "losing" || $0.verdict == "earning") }
                    if !judged.isEmpty { section("JUDGED ON THEIR RECORD", judged) }
                    if let j = d.judges, !j.isEmpty { judges(j) }
                    if !early.isEmpty {
                        Button { showEarly.toggle() } label: {
                            HStack {
                                Text("Too early to judge · \(early.count)").font(.system(size: 15, weight: .semibold))
                                Spacer()
                                Image(systemName: showEarly ? "chevron.up" : "chevron.down").foregroundStyle(.secondary)
                            }
                        }
                        .buttonStyle(.plain)
                        if showEarly { section(nil, early) }
                    }
                    if let n = d.note { Text(accountText(n)).font(.system(size: 12)).foregroundStyle(.tertiary) }
                } else {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("No weekly score yet").font(.system(size: 17, weight: .semibold))
                        Text("The server writes it after each close and sends one push at the end of the week.")
                            .font(.system(size: 14)).foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .vCard()
                }
            }
            .padding(.horizontal, 16).padding(.vertical, 8).padding(.bottom, 30)
            .readableWidth()
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("The week by part")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .vantageRefresh { await PagesStore.shared.load(force: true) }
        .task { await PagesStore.shared.load() }
    }

    private func hero(_ d: WSDoc) -> some View {
        let t = d.totals
        return VStack(alignment: .leading, spacing: 8) {
            Text("\(d.weekTitle.uppercased()) · \(d.final == true ? "FINAL" : "SO FAR")")
                .font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
            Text(Fmt.money(t?.week ?? 0, signed: true))
                .font(.system(size: 40, weight: .bold, design: .rounded))
                .foregroundStyle(Fmt.pnlColor(t?.week)).lineLimit(1).minimumScaleFactor(0.5)
            Text("realized after fees").font(.system(size: 13)).foregroundStyle(.secondary)
            HStack(spacing: 8) {
                VPill(text: "system \(Fmt.money(t?.system, signed: true))", color: Fmt.pnlColor(t?.system))
                VPill(text: "you \(Fmt.money(t?.yours, signed: true))", color: Fmt.pnlColor(t?.yours))
                if let f = t?.weekFees, f > 0 { VPill(text: "fees \(Fmt.money(f))") }
            }
            if let n = t?.trades, n > 0 {
                Text("\(n) trade\(n == 1 ? "" : "s") closed, \(t?.wins ?? 0) won").font(.system(size: 14))
            }
            if let s = d.market?.spyPct {
                Text("SPY \(String(format: "%+.1f%%", s * 100)) the same week"
                     + (d.market?.spyAtExposure.map { " · SPY at your exposure \(Fmt.money($0, signed: true))" } ?? ""))
                    .font(.system(size: 14)).foregroundStyle(.secondary)
            }
            if let q = d.quick, let n = q.n, n > 0 {
                Text("Your trades held under a day: \(n), \(q.won ?? 0) won, \(Fmt.money(q.net, signed: true))")
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle((q.net ?? 0) < 0 ? Color.vantageRed : .primary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .vCard()
    }

    @ViewBuilder
    private func section(_ title: String?, _ parts: [WSPart]) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            if let title { Text(title).font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary) }
            ForEach(parts) { p in row(p) }
        }
    }

    private func row(_ p: WSPart) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline) {
                Text(p.label ?? p.key).font(.system(size: 15, weight: .semibold)).lineLimit(2)
                Spacer()
                Text(Fmt.money(p.week, signed: true)).font(.system(size: 17, weight: .bold, design: .rounded))
                    .foregroundStyle(Fmt.pnlColor(p.week))
            }
            HStack(spacing: 8) {
                verdictPill(p.verdict, p.verdictText)
                if p.off == true { VPill(text: "OFF") }
                if let n = p.weekTrades, n > 0 { Text("\(n) closed this week, \(p.weekWins ?? 0) won").font(.system(size: 12)).foregroundStyle(.secondary) }
            }
            Text("Record: \(Fmt.money(p.closedNet ?? p.total, signed: true)) over \(p.trades ?? 0) closed trades, \(p.wins ?? 0) won"
                 + ((p.total != nil && p.closedNet != nil && abs((p.total ?? 0) - (p.closedNet ?? 0)) >= 1)
                    ? " · realized so far \(Fmt.money(p.total, signed: true))" : ""))
                .font(.system(size: 13)).foregroundStyle(.secondary)
            let w = (p.worst ?? []) + (p.best ?? [])
            if !w.isEmpty {
                HStack(spacing: 10) {
                    ForEach(w, id: \.self) { s in
                        TickerLink(symbol: s.symbol) {
                            Text("\(s.symbol) \(Fmt.money(s.amount, signed: true))").font(.system(size: 12, weight: .medium))
                                .foregroundStyle(Fmt.pnlColor(s.amount))
                        }
                    }
                }
            }
            if let n = p.note {
                Text(n).font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(p.candidate == true ? Color.orange : .secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .vCard(p.candidate == true ? .orange : nil)
    }

    private func judges(_ js: [WSJudge]) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("WHAT DECIDES (ROLLING RECORD)").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
            ForEach(js) { j in
                VStack(alignment: .leading, spacing: 4) {
                    HStack {
                        Text(j.label ?? j.key).font(.system(size: 15, weight: .semibold))
                        Spacer()
                        verdictPill(j.verdict, j.verdict == "earning" ? "working" : j.verdict == "losing" ? "not working" : "too early")
                    }
                    Text(j.line ?? "").font(.system(size: 13)).foregroundStyle(.secondary)
                    if j.old == true { Text("Not refreshed for a few days").font(.system(size: 11)).foregroundStyle(.tertiary) }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .vCard()
            }
        }
    }

    private func verdictPill(_ v: String?, _ text: String?) -> some View {
        let c: Color = v == "earning" ? .vantageGreen : v == "losing" ? .vantageRed : .secondary
        return VPill(text: (text ?? "too early").uppercased(), color: c)
    }
}
