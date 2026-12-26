//
//  PnLViews.swift
//  Vantage
//
//  "P&L so far": what each stock and option has made or lost.
//  Server doc 'pnl' (ibkr_bridge/pnlbook.py): every real IBKR fill — the owner's trades and the system's — after fees,
//  realized on the New York day of each closing fill, for today / this week / this month / all time, plus open P&L.
//

import SwiftUI

// MARK: - Doc (lenient: one odd field never hides the page)

struct PNLSplit: Decodable {
    let realized: Double?
    let n: Int?
    let wins: Int?
}

struct PNLWindow: Decodable {
    let realized: Double?
    let fees: Double?
    let stocks: PNLSplit?
    let options: PNLSplit?
    let system: Double?
    let yours: Double?
    let by: PNLByOwner?
    let strategies: [PNLStrategy]?
}

/// Split between the system and the owner: whoever BOUGHT owns the result.
struct PNLOwnerPart: Decodable {
    let label: String?
    let realized: Double?
    let stocks: Double?
    let options: Double?
}

struct PNLByOwner: Decodable {
    let system: PNLOwnerPart?
    let asked: PNLOwnerPart?
    let app: PNLOwnerPart?
}

struct PNLStrategy: Decodable, Identifiable {
    let key: String
    let label: String?
    let realized: Double?
    var id: String { key }
}

struct PNLOpenBy: Decodable {
    let system: Double?
    let asked: Double?
    let app: Double?
}

struct PNLOpen: Decodable {
    let total: Double?
    let stocks: Double?
    let options: Double?
    let by: PNLOpenBy?
}

struct PNLPart: Decodable {
    let realized: Double?
    let open: Double?
}

struct PNLWindows: Decodable {
    let today: PNLWindow?
    let week: PNLWindow?
    let month: PNLWindow?
    let all: PNLWindow?
}

struct PNLRealized: Decodable {
    let today: Double?
    let week: Double?
    let month: Double?
    let all: Double?
}

struct PNLSymbol: Decodable, Identifiable {
    let symbol: String
    let realized: PNLRealized?
    let open: Double?
    let stocks: PNLPart?
    let options: PNLPart?
    let trades: Int?
    let wins: Int?
    let lastClosed: String?
    let owners: [String]?
    let by: [String: PNLRealized]?
    var id: String { symbol }
}

struct PNLDay: Decodable {
    let d: String
    let stocks: Double?
    let options: Double?
    let total: Double?
}

struct PNLDoc: Decodable {
    let asOf: String?
    let since: String?
    let note: String?
    let windows: PNLWindows?
    let open: PNLOpen?
    let symbols: [PNLSymbol]?
    let days: [PNLDay]?
    let gaps: [String]?

    func window(_ p: PNLPeriod) -> PNLWindow? {
        switch p {
        case .today: return windows?.today
        case .week: return windows?.week
        case .month: return windows?.month
        case .all: return windows?.all
        }
    }

    /// "Since 1 Jan 2026 · all real accounts · after fees"
    var sourceLine: String {
        var s = accountText("All real accounts · after fees")
        if let since, let d = PNLDates.iso.date(from: since) {
            s = accountText("Since \(PNLDates.long.string(from: d)) · all real accounts · after fees")
        }
        return s
    }
}

enum PNLPeriod: String, CaseIterable, Identifiable {
    case today = "Today", week = "Week", month = "Month", all = "All"
    var id: String { rawValue }
}

extension PNLSymbol {
    func realized(_ p: PNLPeriod) -> Double {
        switch p {
        case .today: return realized?.today ?? 0
        case .week: return realized?.week ?? 0
        case .month: return realized?.month ?? 0
        case .all: return realized?.all ?? 0
        }
    }
}

/// Built once (never a formatter per call).
enum PNLDates {
    static let iso: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = TimeZone(identifier: "America/New_York")
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()
    static let long: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_GB")
        f.timeZone = TimeZone(identifier: "America/New_York")
        f.dateFormat = "d MMM yyyy"
        return f
    }()
    static let short: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_GB")
        f.timeZone = TimeZone(identifier: "America/New_York")
        f.dateFormat = "d MMM"
        return f
    }()
    static func shortDay(_ iso: String?) -> String? {
        guard let iso, let d = self.iso.date(from: iso) else { return nil }
        return short.string(from: d)
    }
}

/// A loss is never green; zero is grey.
private func pnlTint(_ v: Double?) -> Color { Fmt.pnlColor(v) }

// MARK: - Page

struct PnLView: View {
    @ObservedObject private var store = PagesStore.shared
    @State private var period: PNLPeriod = .month
    @State private var showAll = false
    @State private var showStrategies = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Picker("Period", selection: $period) {
                    ForEach(PNLPeriod.allCases) { Text($0.rawValue).tag($0) }
                }
                .pickerStyle(.segmented)
                .padding(.top, 8)

                if let d = store.pnl {
                    hero(d)
                    who(d)
                    splits(d)
                    bySymbol(d)
                    if let g = d.gaps, !g.isEmpty { gaps(g) }
                    Text(d.sourceLine).font(.system(size: 12)).foregroundStyle(.tertiary)
                } else if let why = store.pnlStatus {
                    // Never a spinner forever — missing doc, unreadable doc or no connection
                    VStack(alignment: .leading, spacing: 6) {
                        Text(why.isEmpty ? "No P&L data yet" : "Not loaded").font(.system(size: 17, weight: .semibold))
                        Text(why.isEmpty ? "The server publishes it every few minutes." : why)
                            .font(.system(size: 14)).foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .vCard()
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(40)
                }
            }
            .padding(.horizontal, 16).padding(.bottom, 30)
            .readableWidth()
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("P&L so far")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .vantageRefresh { await PagesStore.shared.load(force: true) }
        .task { await PagesStore.shared.load() }
    }

    private func hero(_ d: PNLDoc) -> some View {
        let w = d.window(period)
        return VStack(alignment: .leading, spacing: 6) {
            Text("REALIZED · \(period.rawValue.uppercased())").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
            Text(Fmt.money(w?.realized ?? 0, signed: true))
                .font(.system(size: 40, weight: .bold, design: .rounded))
                .foregroundStyle(pnlTint(w?.realized)).lineLimit(1).minimumScaleFactor(0.5)
            HStack(spacing: 8) {
                if let f = w?.fees, f > 0 { VPill(text: "fees \(Fmt.money(f))") }
                if w?.by == nil {               // older server: only system / yours
                    if let s = w?.system { VPill(text: "system \(Fmt.money(s, signed: true))", color: pnlTint(s)) }
                    if let y = w?.yours { VPill(text: "yours \(Fmt.money(y, signed: true))", color: pnlTint(y)) }
                }
            }
            if let o = d.open?.total {
                HStack(spacing: 6) {
                    Text("Open now").font(.system(size: 14)).foregroundStyle(.secondary)
                    Text(Fmt.money(o, signed: true)).font(.system(size: 14, weight: .semibold)).foregroundStyle(pnlTint(o))
                    Text("not yet realized").font(.system(size: 12)).foregroundStyle(.tertiary)
                }
                .padding(.top, 2)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .vCard()
    }

    /// Who made it: the system, you through Claude, you in the IBKR app.
    @ViewBuilder
    private func who(_ d: PNLDoc) -> some View {
        if let by = d.window(period)?.by {
            let rows: [(String, String, PNLOwnerPart?, Double?)] = [
                ("system", "System", by.system, d.open?.by?.system),
                ("asked", "You through Claude", by.asked, d.open?.by?.asked),
                ("app", "You in the IBKR app", by.app, d.open?.by?.app)]
            let strats = (d.window(period)?.strategies ?? []).filter { abs($0.realized ?? 0) >= 0.5 }
            VStack(alignment: .leading, spacing: 10) {
                Text("WHO MADE IT").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                ForEach(rows, id: \.0) { key, title, part, open in
                    HStack(alignment: .firstTextBaseline, spacing: 10) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(part?.label ?? title).font(.system(size: 15, weight: .semibold))
                            Text(ownerDetail(part, open: open)).font(.system(size: 12)).foregroundStyle(.secondary)
                                .lineLimit(1).minimumScaleFactor(0.8)
                        }
                        Spacer()
                        Text(Fmt.money(part?.realized ?? 0, signed: true))
                            .font(.system(size: 18, weight: .bold, design: .rounded))
                            .foregroundStyle(pnlTint(part?.realized))
                    }
                    if key == "system", !strats.isEmpty {
                        Button {
                            withAnimation(.easeInOut(duration: 0.15)) { showStrategies.toggle() }
                        } label: {
                            HStack(spacing: 4) {
                                Text(showStrategies ? "Hide the system's strategies" : "By strategy")
                                Image(systemName: showStrategies ? "chevron.up" : "chevron.down")
                            }
                            .font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                        if showStrategies {
                            VStack(spacing: 6) {
                                ForEach(strats) { st in
                                    HStack {
                                        Text(st.label ?? st.key).font(.system(size: 13)).foregroundStyle(.secondary)
                                            .lineLimit(1)
                                        Spacer()
                                        Text(Fmt.money(st.realized ?? 0, signed: true))
                                            .font(.system(size: 13, weight: .semibold, design: .rounded))
                                            .foregroundStyle(pnlTint(st.realized))
                                    }
                                }
                            }
                            .padding(.leading, 10)
                        }
                    }
                    if key != "app" { Divider().opacity(0.4) }
                }
                Text("A result belongs to whoever bought — even when a stop or the other side sold it.")
                    .font(.system(size: 12)).foregroundStyle(.tertiary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .vCard()
        }
    }

    private func ownerDetail(_ p: PNLOwnerPart?, open: Double?) -> String {
        var bits: [String] = []
        let st = p?.stocks ?? 0, op = p?.options ?? 0
        if st != 0 { bits.append("stocks \(Fmt.money(st, signed: true))") }
        if op != 0 { bits.append("options \(Fmt.money(op, signed: true))") }
        if bits.isEmpty { bits.append("nothing closed") }
        if let o = open, abs(o) >= 0.5 { bits.append("open \(Fmt.money(o, signed: true))") }
        return bits.joined(separator: " · ")
    }

    private func splits(_ d: PNLDoc) -> some View {
        let w = d.window(period)
        return HStack(spacing: 12) {
            box("Stocks", w?.stocks, open: d.open?.stocks)
            box("Options", w?.options, open: d.open?.options)
        }
    }

    private func box(_ title: String, _ s: PNLSplit?, open: Double?) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title.uppercased()).font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
            Text(Fmt.money(s?.realized ?? 0, signed: true)).font(.system(size: 22, weight: .bold, design: .rounded))
                .foregroundStyle(pnlTint(s?.realized)).lineLimit(1).minimumScaleFactor(0.6)
            Text(tradesLine(s)).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
            if let o = open, o != 0 {
                Text("open \(Fmt.money(o, signed: true))").font(.system(size: 12)).foregroundStyle(pnlTint(o)).lineLimit(1)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .vCard(padding: 14)
    }

    private func tradesLine(_ s: PNLSplit?) -> String {
        let n = s?.n ?? 0
        if n == 0 { return "no closed trades" }
        return "\(n) closed · \(s?.wins ?? 0) won"
    }

    private func bySymbol(_ d: PNLDoc) -> some View {
        let rows = (d.symbols ?? [])
            .filter { period == .all ? true : ($0.realized(period) != 0) || ($0.open ?? 0) != 0 }
            .sorted { abs($0.realized(period)) + abs($0.open ?? 0) > abs($1.realized(period)) + abs($1.open ?? 0) }
        let shown = showAll ? rows : Array(rows.prefix(12))
        return VStack(alignment: .leading, spacing: 10) {
            VSectionHeader(title: "By symbol", subtitle: "Realized \(period.rawValue.lowercased()) · open now")
            if rows.isEmpty {
                Text("Nothing closed or open in this period.").font(.system(size: 14)).foregroundStyle(.secondary)
            }
            VStack(spacing: 0) {
                ForEach(Array(shown.enumerated()), id: \.element.id) { i, r in
                    if i > 0 { Divider().opacity(0.4) }
                    symbolRow(r)
                }
            }
            .vCard(padding: 6)
            if rows.count > shown.count {
                Button("Show all \(rows.count)") { showAll = true }
                    .font(.system(size: 13, weight: .semibold)).foregroundStyle(.secondary)
            }
        }
    }

    private func symbolRow(_ r: PNLSymbol) -> some View {
        let rz = r.realized(period)
        return TickerLink(symbol: r.symbol) {
            HStack(alignment: .center, spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(r.symbol).font(.system(size: 16, weight: .bold))
                    Text(detail(r)).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer()
                VStack(alignment: .trailing, spacing: 2) {
                    Text(Fmt.money(rz, signed: true)).font(.system(size: 16, weight: .semibold, design: .rounded))
                        .foregroundStyle(pnlTint(rz))
                    if let o = r.open, o != 0 {
                        Text("open \(Fmt.money(o, signed: true))").font(.system(size: 12)).foregroundStyle(pnlTint(o))
                    }
                }
                Image(systemName: "chevron.right").font(.system(size: 11, weight: .bold)).foregroundStyle(.tertiary)
            }
            .padding(.horizontal, 10).padding(.vertical, 10)
            .contentShape(Rectangle())
        }
    }

    private func detail(_ r: PNLSymbol) -> String {
        var bits: [String] = []
        let so = (r.stocks?.realized ?? 0) != 0 || (r.stocks?.open ?? 0) != 0
        let oo = (r.options?.realized ?? 0) != 0 || (r.options?.open ?? 0) != 0
        bits.append(so && oo ? "stock + options" : (oo ? "options" : "stock"))
        if let n = r.trades, n > 0 { bits.append("\(n) closed · \(r.wins ?? 0) won") }
        if let by = r.by, !by.isEmpty {
            let names = ["system": "system", "asked": "via Claude", "app": "IBKR app", "yours": "yours"]
            let parts = by.compactMap { (k, v) -> (String, Double)? in
                let x: Double
                switch period {
                case .today: x = v.today ?? 0
                case .week: x = v.week ?? 0
                case .month: x = v.month ?? 0
                case .all: x = v.all ?? 0
                }
                return abs(x) >= 0.5 ? (names[k] ?? k, x) : nil
            }
            if parts.count > 1 {
                bits.append(parts.sorted { $0.1 < $1.1 }.map { "\($0.0) \(Fmt.money($0.1, signed: true))" }
                    .joined(separator: " / "))
            } else if let o = r.owners, !o.isEmpty {
                bits.append(o.map { names[$0] ?? $0 }.joined(separator: " + "))
            }
        } else if let o = r.owners, !o.isEmpty {
            bits.append(o.count > 1 ? "you + system" : (o.first == "system" ? "system" : "yours"))
        }
        if let l = PNLDates.shortDay(r.lastClosed) { bits.append("last \(l)") }
        return bits.joined(separator: " · ")
    }

    private func gaps(_ g: [String]) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("WHAT THESE NUMBERS CAN'T SEE").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
            ForEach(Array(g.enumerated()), id: \.offset) { _, t in
                Text("· " + t).font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .vCard(padding: 14)
    }
}
