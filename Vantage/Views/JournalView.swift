//
//  JournalView.swift
//  Vantage
//
//  Trade journal: Total (all real money) by default, or one account at a time — Active / Income / Long-term /
//  Paper / Manual log. Month calendar of realized P&L, month stats, the trades behind it, open trades,
//  and per-trade notes (grade, emotion, tags, followed the plan).
//

import SwiftUI
import SwiftData
import Combine

struct JournalView: View {
    @ObservedObject private var store = JournalStore.shared
    @Query(sort: \Trade.tradeDate, order: .reverse) private var logTrades: [Trade]
    @State private var month: Date = appToday().startOfMonth
    @State private var selectedDay: Date?
    private let weekdays = ["S", "M", "T", "W", "T", "F", "S"]

    private var all: [JournalEntry] { store.entries(log: logTrades) }
    private var scoped: [JournalEntry] { all.filter { store.scope.includes($0) } }
    private var monthClosed: [JournalEntry] { scoped.filter { !$0.isOpen && ($0.day?.isSameMonth(as: month) ?? false) } }
    private var open: [JournalEntry] { scoped.filter(\.isOpen) }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                scopeChips
                summary
                calendar
                tradeList
                if let n = store.doc?.note {
                    Text(n).font(.system(size: 10)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Journal")
        .navigationBarTitleDisplayMode(.inline)
        .navigationDestination(for: JournalEntry.self) { e in JournalTradeView(entry: e) }
        .vantageRefresh { await store.load() }
        .task { await store.load() }
        .onChange(of: store.scope) { _, _ in selectedDay = nil }
    }

    // MARK: account switcher

    private var scopes: [(JournalScope, String)] {
        var s: [(JournalScope, String)] = [(.total, "Total")]
        for a in store.doc?.accounts ?? [] where a.key != "paper" { s.append((.account(a.key), a.label)) }
        if !logTrades.isEmpty { s.append((.account("log"), "Old log")) }
        s.append((.account("paper"), "Paper"))
        return s
    }

    private var scopeChips: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(scopes, id: \.1) { sc, name in
                    let on = store.scope == sc
                    let p = all.filter { sc.includes($0) && !$0.isOpen && ($0.day?.isSameMonth(as: month) ?? false) }
                        .reduce(0) { $0 + $1.pnl }
                    Button { store.scope = sc } label: {
                        VStack(alignment: .leading, spacing: 1) {
                            Text(name).font(.system(size: 12, weight: .bold))
                            Text(p == 0 ? "—" : Fmt.money(p, signed: true))
                                .font(.system(size: 10, weight: .semibold, design: .monospaced))
                                .foregroundStyle(Fmt.pnlColor(p))
                        }
                        .padding(.horizontal, 12).padding(.vertical, 7)
                        .background(on ? Color.white.opacity(0.12) : Color.vantageCard)
                        .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(on ? Color.white.opacity(0.25) : Color.vantageBorder, lineWidth: 1))
                        .clipShape(RoundedRectangle(cornerRadius: 10))
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    // MARK: month summary

    private var summary: some View {
        let c = monthClosed
        let pnl = c.reduce(0) { $0 + $1.pnl }
        let wins = c.filter { $0.pnl > 0 }, losses = c.filter { $0.pnl < 0 }
        let gw = wins.reduce(0) { $0 + $1.pnl }, gl = -losses.reduce(0) { $0 + $1.pnl }
        let openPnl = open.reduce(0) { $0 + $1.pnl }
        let allTime = scoped.filter { !$0.isOpen }.reduce(0) { $0 + $1.pnl }
        return VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline) {
                Button { shift(-1) } label: { Image(systemName: "chevron.left") }
                Text(month.monthYearString).font(.system(size: 15, weight: .bold)).frame(maxWidth: .infinity)
                Button { shift(1) } label: { Image(systemName: "chevron.right") }.disabled(month >= appToday().startOfMonth)
            }
            .buttonStyle(.plain).font(.system(size: 14, weight: .semibold))
            HStack(alignment: .lastTextBaseline) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("REALIZED").font(.system(size: 9, weight: .heavy)).foregroundStyle(.secondary)
                    Text(c.isEmpty ? "—" : Fmt.money(pnl, signed: true))
                        .font(.system(size: 28, weight: .heavy, design: .monospaced)).foregroundStyle(Fmt.pnlColor(pnl))
                }
                Spacer()
                VStack(alignment: .trailing, spacing: 2) {
                    Text("ALL TIME").font(.system(size: 9, weight: .heavy)).foregroundStyle(.secondary)
                    Text(Fmt.money(allTime, signed: true)).font(.system(size: 13, weight: .semibold, design: .monospaced))
                        .foregroundStyle(Fmt.pnlColor(allTime))
                }
            }
            HStack(spacing: 0) {
                stat("TRADES", "\(c.count)")
                stat("WIN RATE", c.isEmpty ? "—" : "\(Int((Double(wins.count) / Double(c.count) * 100).rounded()))%",
                     .primary)
                stat("AVG WIN", wins.isEmpty ? "—" : Fmt.money(gw / Double(wins.count)), .vantageGreen)
                stat("AVG LOSS", losses.isEmpty ? "—" : Fmt.money(-gl / Double(losses.count)), .vantageRed)
                stat("P. FACTOR", gl > 0 ? String(format: "%.2f", gw / gl) : (gw > 0 ? "∞" : "—"))
            }
            if !open.isEmpty {
                Text("\(open.count) open · \(Fmt.money(openPnl, signed: true)) unrealized")
                    .font(.system(size: 11, weight: .semibold)).foregroundStyle(Fmt.pnlColor(openPnl))
            }
        }
        .padding(13).background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 14))
    }

    private func stat(_ k: String, _ v: String, _ c: Color = .primary) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(k).font(.system(size: 8, weight: .heavy)).foregroundStyle(.secondary)
            Text(v).font(.system(size: 13, weight: .bold, design: .monospaced)).foregroundStyle(c)
                .lineLimit(1).minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func shift(_ n: Int) {
        month = Calendar.current.date(byAdding: .month, value: n, to: month) ?? month
        selectedDay = nil
    }

    // MARK: calendar

    private var calendar: some View {
        let grid = CalendarHelper.daysInMonthGrid(for: month)
        let rows = stride(from: 0, to: grid.count, by: 7).map { Array(grid[$0..<min($0 + 7, grid.count)]) }
        let byDay = Dictionary(grouping: monthClosed) { Calendar.current.startOfDay(for: $0.day!) }
        return VStack(spacing: 4) {
            HStack(spacing: 4) {
                ForEach(weekdays.indices, id: \.self) { i in
                    Text(weekdays[i]).font(.system(size: 9, weight: .bold)).foregroundStyle(.secondary).frame(maxWidth: .infinity)
                }
                Text("WEEK").font(.system(size: 8, weight: .heavy)).foregroundStyle(.secondary).frame(width: 46)
            }
            ForEach(rows.indices, id: \.self) { r in
                HStack(spacing: 4) {
                    ForEach(0..<7, id: \.self) { c in
                        if c < rows[r].count, let d = rows[r][c] {
                            let ts = byDay[Calendar.current.startOfDay(for: d)] ?? []
                            let data = ts.isEmpty ? nil : DayCellData(pnl: ts.reduce(0) { $0 + $1.pnl }, tradeCount: ts.count,
                                                                      winRate: Double(ts.filter { $0.pnl > 0 }.count) / Double(ts.count) * 100)
                            DayCell(date: d, stats: data, isToday: d.isSameDay(as: appToday()))
                                .overlay(RoundedRectangle(cornerRadius: 6)
                                    .stroke(selectedDay.map { d.isSameDay(as: $0) } == true ? Color.white : .clear, lineWidth: 1.5))
                                .onTapGesture {
                                    guard data != nil else { return }
                                    selectedDay = selectedDay.map { d.isSameDay(as: $0) } == true ? nil : d
                                }
                        } else {
                            Color.clear.frame(maxWidth: .infinity, minHeight: 52)
                        }
                    }
                    let wk = rows[r].compactMap { $0 }.flatMap { byDay[Calendar.current.startOfDay(for: $0)] ?? [] }
                    let wp = wk.reduce(0) { $0 + $1.pnl }
                    Text(wk.isEmpty ? "" : PnLFormatter.currencyShort(wp))
                        .font(.system(size: 10, weight: .bold, design: .monospaced)).foregroundStyle(Fmt.pnlColor(wp))
                        .lineLimit(1).minimumScaleFactor(0.6).frame(width: 46)
                }
            }
        }
        .padding(10).background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 14))
    }

    // MARK: trades

    @ViewBuilder private var tradeList: some View {
        let closed = selectedDay.map { d in monthClosed.filter { $0.day?.isSameDay(as: d) ?? false } } ?? monthClosed
        if selectedDay == nil && !open.isEmpty {
            section("OPEN", open)
        }
        if let d = selectedDay {
            HStack {
                Text(d.formatted(.dateTime.weekday(.wide).day().month(.wide)).uppercased())
                    .font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                Button("Show month") { selectedDay = nil }.font(.system(size: 11, weight: .semibold))
            }
        }
        if closed.isEmpty {
            BDEmpty(text: selectedDay == nil ? "No closed trades in \(month.monthYearString) for this view." : "No trades that day.")
        } else {
            section(selectedDay == nil ? "CLOSED THIS MONTH" : "CLOSED", closed)
        }
    }

    private func section(_ title: String, _ rows: [JournalEntry]) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
            VStack(spacing: 0) {
                ForEach(rows) { e in
                    NavigationLink(value: e) { JournalRow(e: e, showAccount: store.scope == .total, note: store.notes[e.id]) }
                        .buttonStyle(.plain)
                    if e.id != rows.last?.id { Divider().overlay(Color.vantageBorder) }
                }
            }
            .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 14))
        }
    }
}

struct JournalRow: View {
    let e: JournalEntry
    let showAccount: Bool
    let note: JournalNote?
    @ObservedObject private var store = JournalStore.shared

    var body: some View {
        HStack(spacing: 10) {
            RoundedRectangle(cornerRadius: 2).fill(Fmt.pnlColor(e.pnl)).frame(width: 3, height: 34)
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Text(e.desc).font(.system(size: 13, weight: .bold)).lineLimit(1)
                    if let g = note?.grade { badge(g, gradeColor(g)) }
                    if note?.note?.isEmpty == false { Image(systemName: "note.text").font(.system(size: 10)).foregroundStyle(.secondary) }
                }
                HStack(spacing: 6) {
                    if showAccount { badge(store.label(e.account), .secondary) }
                    Text([e.side == "short" ? "Short" : "Long", e.strategy, e.isOpen ? nil : e.how].compactMap { $0 }.joined(separator: " · "))
                        .font(.system(size: 10)).foregroundStyle(.secondary).lineLimit(1)
                }
            }
            Spacer(minLength: 6)
            VStack(alignment: .trailing, spacing: 2) {
                Text(Fmt.money(e.pnl, signed: true)).font(.system(size: 13, weight: .bold, design: .monospaced))
                    .foregroundStyle(Fmt.pnlColor(e.pnl))
                Text([e.pnlPct.map { String(format: "%+.1f%%", $0) }, e.R.map { String(format: "%+.1fR", $0) }].compactMap { $0 }.joined(separator: " · "))
                    .font(.system(size: 10, design: .monospaced)).foregroundStyle(.secondary)
            }
        }
        .padding(.horizontal, 12).padding(.vertical, 10)
        .contentShape(Rectangle())
    }

    private func badge(_ t: String, _ c: Color) -> some View {
        Text(t).font(.system(size: 9, weight: .heavy)).padding(.horizontal, 5).padding(.vertical, 2)
            .background(c.opacity(0.15)).foregroundStyle(c).clipShape(RoundedRectangle(cornerRadius: 4))
    }
}

func gradeColor(_ g: String) -> Color {
    switch g { case "A": return .vantageGreen; case "B": return .secondary; case "C": return .orange; case "D": return .orange; default: return .vantageRed }
}

// MARK: - One trade + its notes

struct JournalTradeView: View {
    let entry: JournalEntry
    @ObservedObject private var store = JournalStore.shared
    @Query private var logTrades: [Trade]
    @State private var draft = JournalNote(trade_key: "")
    @State private var saving = false
    @State private var saved = false
    @State private var error: String?

    private static let emotions = ["Calm", "Confident", "Patient", "FOMO", "Anxious", "Greedy", "Revenge", "Bored"]
    private static let tags = ["Followed plan", "Thesis right", "Thesis wrong", "Early exit", "Late exit",
                               "Oversized", "Undersized", "Chased entry", "Good entry", "Lucky", "Stop respected"]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                header
                numbers
                if let w = entry.why {
                    BDCard {
                        Text("WHY IT WAS TAKEN").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                        Text(w).font(.system(size: 12)).fixedSize(horizontal: false, vertical: true)
                    }
                }
                if entry.source == "log", let id = entry.logTradeId, let t = logTrades.first(where: { $0.id == id }) {
                    NavigationLink { TradeDetailView(trade: t) } label: {
                        Label("Original log entry (notes, emotions, AI review)", systemImage: "doc.text")
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.bordered)
                } else {
                    notesCard
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle(entry.symbol)
        .navigationBarTitleDisplayMode(.inline)
        .onAppear { draft = store.notes[entry.id] ?? JournalNote(trade_key: entry.id) }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(entry.desc).font(.system(size: 20, weight: .heavy))
            Text([store.label(entry.account), entry.side == "short" ? "Short" : "Long", entry.strategy,
                  entry.source == "manual" ? "placed by you" : entry.source == "bridge" ? "placed by the bridge" : nil]
                .compactMap { $0 }.joined(separator: " · "))
                .font(.system(size: 11)).foregroundStyle(.secondary)
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text(Fmt.money(entry.pnl, signed: true)).font(.system(size: 30, weight: .heavy, design: .monospaced))
                    .foregroundStyle(Fmt.pnlColor(entry.pnl))
                if let p = entry.pnlPct {
                    Text(String(format: "%+.1f%%", p)).font(.system(size: 14, weight: .bold, design: .monospaced))
                        .foregroundStyle(Fmt.pnlColor(p))
                }
                Spacer()
                Text(entry.isOpen ? "OPEN" : "CLOSED").font(.system(size: 10, weight: .heavy))
                    .padding(.horizontal, 7).padding(.vertical, 3)
                    .background((entry.isOpen ? Color.secondary : Color.secondary).opacity(0.15)).clipShape(Capsule())
            }
        }
        .padding(13).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 14))
    }

    private var numbers: some View {
        let mult = entry.kind == "stock" ? "" : " ×100"
        return BDCard {
            HStack {
                BDStat(label: "Qty", value: entry.qty.map { String(format: "%g", $0) + mult } ?? "—")
                BDStat(label: "Entry", value: Fmt.price(entry.entry))
                BDStat(label: entry.isOpen ? "Now" : "Exit", value: Fmt.price(entry.exit))
            }
            HStack {
                BDStat(label: "Opened", value: entry.opened?.formatted(.dateTime.day().month(.abbreviated)) ?? "before log")
                BDStat(label: "Closed", value: entry.isOpen ? "—" : entry.closed?.formatted(.dateTime.day().month(.abbreviated)) ?? "—")
                BDStat(label: "Days", value: entry.days.map(String.init) ?? "—")
            }
            HStack {
                BDStat(label: "R", value: entry.R.map { String(format: "%+.2f", $0) } ?? "—", color: Fmt.pnlColor(entry.R))
                BDStat(label: "vs SPY", value: entry.edge.map { Fmt.money($0, signed: true) } ?? "—", color: Fmt.pnlColor(entry.edge))
                BDStat(label: "Fees", value: entry.fees.map { Fmt.money($0) } ?? "—")
            }
            if let h = entry.how, !entry.isOpen {
                Text("Exit: \(h)").font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
    }

    private var notesCard: some View {
        BDCard {
            Text("YOUR NOTES").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
            HStack(spacing: 6) {
                Text("Grade").font(.system(size: 12, weight: .semibold)).frame(width: 60, alignment: .leading)
                ForEach(["A", "B", "C", "D", "F"], id: \.self) { g in
                    let on = draft.grade == g
                    Button { draft.grade = on ? nil : g } label: {
                        Text(g).font(.system(size: 13, weight: .heavy)).frame(maxWidth: .infinity).padding(.vertical, 6)
                            .background(on ? gradeColor(g).opacity(0.25) : Color.white.opacity(0.05))
                            .foregroundStyle(on ? gradeColor(g) : .secondary)
                            .clipShape(RoundedRectangle(cornerRadius: 8))
                    }
                    .buttonStyle(.plain)
                }
            }
            chipRow("Feeling", Self.emotions, single: true)
            chipRow("Tags", Self.tags, single: false)
            TextField("What happened, what you'd do differently…", text: Binding(get: { draft.note ?? "" }, set: { draft.note = $0 }),
                      axis: .vertical)
                .lineLimit(3...10).font(.system(size: 13))
                .padding(10).background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 10))
            HStack {
                if let error { Text(error).font(.system(size: 11)).foregroundStyle(.red) }
                if saved { Label("Saved", systemImage: "checkmark").font(.system(size: 11, weight: .semibold)).foregroundStyle(Color.vantageGreen) }
                Spacer()
                Button {
                    Task {
                        saving = true; error = nil
                        do { try await store.save(draft); saved = true } catch { self.error = error.localizedDescription }
                        saving = false
                    }
                } label: {
                    Text(saving ? "Saving…" : "Save").font(.system(size: 13, weight: .bold)).padding(.horizontal, 18)
                }
                .buttonStyle(.borderedProminent)
                .disabled(saving || draft == (store.notes[entry.id] ?? JournalNote(trade_key: entry.id)))
            }
        }
        .onChange(of: draft) { _, _ in saved = false }
    }

    private func chipRow(_ title: String, _ items: [String], single: Bool) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.system(size: 12, weight: .semibold))
            FlowChips(items: items, isOn: { single ? draft.emotion == $0 : draft.tags.contains($0) }) { v in
                if single { draft.emotion = draft.emotion == v ? nil : v }
                else if let i = draft.tags.firstIndex(of: v) { draft.tags.remove(at: i) } else { draft.tags.append(v) }
            }
        }
    }
}

/// Wrapping row of toggle chips.
struct FlowChips: View {
    let items: [String]
    let isOn: (String) -> Bool
    let toggle: (String) -> Void

    var body: some View {
        ChipFlowLayout(spacing: 6) {
            ForEach(items, id: \.self) { s in
                let on = isOn(s)
                Button { toggle(s) } label: {
                    Text(s).font(.system(size: 11, weight: .semibold)).padding(.horizontal, 9).padding(.vertical, 5)
                        .background(on ? Color.white.opacity(0.18) : Color.white.opacity(0.05))
                        .foregroundStyle(on ? .primary : .secondary)
                        .clipShape(Capsule())
                }
                .buttonStyle(.plain)
            }
        }
    }
}

struct ChipFlowLayout: Layout {
    var spacing: CGFloat = 6

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let w = proposal.width ?? 320
        var x: CGFloat = 0, y: CGFloat = 0, row: CGFloat = 0
        for s in subviews {
            let z = s.sizeThatFits(.unspecified)
            if x + z.width > w, x > 0 { x = 0; y += row + spacing; row = 0 }
            x += z.width + spacing; row = max(row, z.height)
        }
        return CGSize(width: w, height: y + row)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var x = bounds.minX, y = bounds.minY, row: CGFloat = 0
        for s in subviews {
            let z = s.sizeThatFits(.unspecified)
            if x + z.width > bounds.maxX, x > bounds.minX { x = bounds.minX; y += row + spacing; row = 0 }
            s.place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(z))
            x += z.width + spacing; row = max(row, z.height)
        }
    }
}
