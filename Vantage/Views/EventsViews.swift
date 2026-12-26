//
//  EventsViews.swift
//  Vantage
//
//  Event calendar (ibkr_bridge/events.py → bridge_docs 'events'): macro dates (FOMC, CPI, jobs, elections, options expiry)
//  and earnings (holdings, orders, watch list, large companies) with the move the options expect, the average past move,
//  and the actual move after the report. News brief (bridge_docs 'news').
//

import SwiftUI
import Combine
import Supabase

// MARK: - Models

struct BDMacroEvent: Decodable, Identifiable {
    var id: String { date + kind + title }
    let date: String
    let time: String?
    let kind: String
    let title: String
    let impact: String?
}

struct BDEarningsEvent: Decodable, Identifiable {
    var id: String { symbol + date }
    let symbol: String
    let date: String
    let when: String?
    let epsEst: Double?
    let why: [String]?
    private let heldReal: Bool?
    private let heldPaper: Bool?
    /// Held in the book the app shows (Real / Paper switch) — paper positions don't count as "you hold" on Real.
    var held: Bool? { UserDefaults.standard.string(forKey: "vantage.book") == "paper" ? heldPaper : heldReal }
    let price: Double?
    let impliedMove: Double?
    let impliedExpiry: String?
    let avgMove: Double?
    let lastMoves: [Double]?
    let reported: Bool?
    let actualMove: Double?

    private enum CodingKeys: String, CodingKey {
        case symbol, date, when, epsEst, why, heldReal = "held", heldPaper, price, impliedMove, impliedExpiry,
             avgMove, lastMoves, reported, actualMove
    }
}

struct BDEvents: Decodable {
    let asOf: String?
    let note: String?
    let macro: [BDMacroEvent]
    let earnings: [BDEarningsEvent]
}

struct BDNewsItem: Decodable, Identifiable {
    var id: String { title + (source ?? "") }
    let title: String
    let summary: String?
    let impact: String?
    let direction: String?
    let tickers: [String]?
    let sectors: [String]?
    let source: String?
    let url: String?
}
struct BDNewsSection: Decodable, Identifiable {
    var id: String { (key ?? "") + (title ?? "") }
    let key: String?
    let title: String?
    let items: [BDNewsItem]?
}
struct BDNewsPosition: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let note: String?
    let direction: String?
    let action: String?
}
struct BDNews: Decodable {
    let date: String
    let headline: String
    let mood: String?
    let sections: [BDNewsSection]?
    let forYourPositions: [BDNewsPosition]?
    let watchToday: [String]?
    let by: String?
    let asOf: String?
}

// MARK: - Stores

@MainActor
final class EventsStore: ObservableObject {
    static let shared = EventsStore()
    @Published private(set) var doc: BDEvents?
    @Published private(set) var updated: Date?
    @Published private(set) var loaded = false
    private struct Row: Decodable { let doc: BDEvents; let updated_at: String? }

    func load() async {
        let rows: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc,updated_at").eq("kind", value: "events").limit(1).execute().value
        if let r = rows?.first { doc = r.doc; updated = r.updated_at.flatMap { parseISO($0) } }
        loaded = true
    }

    var earningsThisWeek: Int {
        let t = appToday(), end = Calendar.current.date(byAdding: .day, value: 7, to: t) ?? t
        let a = evDay.string(from: t), b = evDay.string(from: end)
        return doc?.earnings.filter { $0.date >= a && $0.date <= b && $0.reported != true }.count ?? 0
    }
}

@MainActor
final class NewsStore: ObservableObject {
    static let shared = NewsStore()
    @Published private(set) var doc: BDNews?
    @Published private(set) var updated: Date?
    @Published private(set) var loaded = false
    private struct Row: Decodable { let doc: BDNews; let updated_at: String? }

    @Published private(set) var headlines: BDHeadlines?
    private struct HRow: Decodable { let doc: BDHeadlines }

    func load() async {
        let rows: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc,updated_at").eq("kind", value: "news").limit(1).execute().value
        if let r = rows?.first { doc = r.doc; updated = r.updated_at.flatMap { parseISO($0) } }
        let h: [HRow]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc").eq("kind", value: "headlines").limit(1).execute().value
        if let x = h?.first { headlines = x.doc }
        loaded = true
    }
}

/// Always-on headline feed from the server (ibkr_bridge/newsfeed.py, every 15 min).
struct BDHeadlines: Decodable {
    let asOf: String?
    let items: [BDHeadline]
}
struct BDHeadline: Decodable, Identifiable {
    var id: String { (url ?? "") + title }
    let title: String
    let source: String?
    let url: String?
    let at: String?
    let tickers: [String]?
    let impact: String?
    let direction: String?
    let alarm: Bool?
    let held: [String]?
    let heldPaper: [String]?
    /// Tickers you hold in the book the app shows (Real / Paper switch).
    var mine: [String] { (UserDefaults.standard.string(forKey: "vantage.book") == "paper" ? heldPaper : held) ?? [] }
}

struct LiveHeadlinesCard: View {
    let h: BDHeadlines
    @State private var all = false
    var body: some View {
        // "Important only" = alarms + high-impact; other headlines on a held ticker wait in Show all
        let mine = h.items.filter { $0.alarm == true || (!$0.mine.isEmpty && ($0.impact == "high" || all)) }
        let rest = h.items.filter { $0.mine.isEmpty && $0.alarm != true && ($0.impact == "high" || all) }
        BDCard {
            HStack {
                Text("LIVE HEADLINES").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                Text(shortStamp(h.asOf)).font(.system(size: 12)).foregroundStyle(.secondary)
            }
            if mine.isEmpty && rest.isEmpty { Text("Nothing important — tap Show all for every headline.").font(.system(size: 14)).foregroundStyle(.secondary) }
            ForEach(Array((mine + rest).prefix(all ? 60 : 12))) { x in row(x) }
            Button(all ? "Important only" : "Show all") { all.toggle() }.font(.system(size: 13, weight: .semibold))
        }
    }
    private func row(_ x: BDHeadline) -> some View {
        let content = VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 6) {
                if x.alarm == true { BDBadge(text: "ALERT", color: .vantageRed) }
                ForEach(x.mine, id: \.self) { BDBadge(text: "YOU HOLD \($0)", color: .gray) }
                if let t = x.tickers?.first, x.mine.isEmpty { Text(t).font(.system(size: 12, weight: .bold, design: .monospaced)) }
                Spacer()
                Text(shortStamp(x.at)).font(.system(size: 12)).foregroundStyle(.secondary)
            }
            Text(x.title).font(.system(size: 14, weight: x.impact == "high" ? .semibold : .regular))
                .foregroundStyle(x.direction == "bearish" ? Color.vantageRed : x.direction == "bullish" ? Color.vantageGreen : .primary)
                .fixedSize(horizontal: false, vertical: true)
            Text(x.source ?? "").font(.system(size: 12)).foregroundStyle(.secondary)
        }
        .padding(.vertical, 3)
        // The headline opens the ticker's page (your position + what the system does); the article is a small link
        let sym = x.mine.first ?? x.tickers?.first
        return VStack(alignment: .leading, spacing: 4) {
            if let sym { TickerLink(symbol: sym) { content } } else { content }
            if let u = x.url, let url = URL(string: u) {
                Link(destination: url) { Label("Read the article", systemImage: "arrow.up.right.square").font(.system(size: 12)) }
                    .foregroundStyle(.secondary)
            }
        }
    }
}

// MARK: - Helpers

private let evDay: DateFormatter = {
    let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd"; f.locale = Locale(identifier: "en_US_POSIX")
    f.timeZone = TimeZone(identifier: "America/New_York"); return f
}()
private let evLabel: DateFormatter = {
    let f = DateFormatter(); f.dateFormat = "EEE d MMM"; f.locale = Locale(identifier: "en_US_POSIX")
    f.timeZone = TimeZone(identifier: "America/New_York"); return f
}()

private func evDate(_ s: String) -> Date? { evDay.date(from: String(s.prefix(10))) }
private func dayLabel(_ s: String) -> String { evDate(s).map { evLabel.string(from: $0) } ?? s }

/// Whole days from today (New York) to the date: 0 = today.
private func daysUntil(_ s: String) -> Int? {
    guard let d = evDate(s), let t = evDate(evDay.string(from: appToday())) else { return nil }
    return Calendar(identifier: .gregorian).dateComponents([.day], from: t, to: d).day
}
private func countdown(_ s: String) -> String {
    guard let n = daysUntil(s) else { return "" }
    switch n {
    case 0: return "today"
    case 1: return "tomorrow"
    case -1: return "yesterday"
    case let x where x < 0: return "\(-x) days ago"
    default: return "in \(n) days"
    }
}
private func pct(_ v: Double?, signed: Bool = false) -> String {
    guard let v else { return "—" }
    return String(format: signed ? "%+.1f%%" : "%.1f%%", v * 100)
}
private func impactColor(_ s: String?) -> Color {
    switch s { case "high": return .vantageRed; case "medium": return .orange; default: return .secondary }
}
private func directionColor(_ s: String?) -> Color {
    switch s { case "bullish": return .vantageGreen; case "bearish": return .vantageRed; case "mixed": return .secondary; default: return .secondary }   // mixed isn't "needs you"
}
private func moodColor(_ s: String?) -> Color {
    switch s { case "risk-on": return .vantageGreen; case "risk-off": return .vantageRed; default: return .secondary }
}
private func macroIcon(_ k: String) -> String {
    switch k {
    case "fomc": return "building.columns"
    case "cpi", "pce": return "chart.line.uptrend.xyaxis"
    case "jobs": return "person.3"
    case "election": return "checkmark.seal"
    case "opex": return "calendar.badge.clock"
    default: return "calendar"
    }
}

// MARK: - Events screen

struct EventsView: View {
    @ObservedObject private var store = EventsStore.shared
    @State private var range = 0          // 0 this week · 1 next 2 weeks · 2 recent (reported)
    @State private var showHelp = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Picker("", selection: $range) {
                    Text("This week").tag(0); Text("Next 2 weeks").tag(1); Text("Reported").tag(2)
                }
                .pickerStyle(.segmented)
                if let d = store.doc {
                    if range != 2 { macroCard(d) }
                    earningsCards(d)
                    if let n = d.note {
                        Text(n).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(2)
                    }
                } else if !store.loaded {
                    ProgressView().frame(maxWidth: .infinity).padding(.vertical, 40)
                } else {
                    BDEmpty(text: "The calendar refreshes at 08:15, 12:30 and 16:30 New York.")
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Events & earnings")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar { ToolbarItem(placement: .primaryAction) { Button { showHelp = true } label: { Image(systemName: "info.circle") } } }
        .sheet(isPresented: $showHelp) { EventsHelp() }
        .vantageRefresh { await store.load() }
        .task { await store.load() }
    }

    private var window: (String, String) {
        let t = appToday()
        switch range {
        case 2: return (evDay.string(from: Calendar.current.date(byAdding: .day, value: -3, to: t) ?? t), evDay.string(from: t))
        case 1: return (evDay.string(from: t), evDay.string(from: Calendar.current.date(byAdding: .day, value: 14, to: t) ?? t))
        default: return (evDay.string(from: t), evDay.string(from: Calendar.current.date(byAdding: .day, value: 7, to: t) ?? t))
        }
    }

    @ViewBuilder private func macroCard(_ d: BDEvents) -> some View {
        let (a, b) = window
        let rows = d.macro.filter { $0.date >= a && $0.date <= b }
        if !rows.isEmpty {
            BDCard {
                Text("MARKET EVENTS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                ForEach(rows) { m in
                    HStack(alignment: .firstTextBaseline, spacing: 10) {
                        Image(systemName: macroIcon(m.kind)).font(.system(size: 14)).foregroundStyle(impactColor(m.impact))
                            .frame(width: 18)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(m.title).font(.system(size: 13, weight: .semibold))
                            Text(dayLabel(m.date) + ((m.time ?? "").isEmpty ? "" : " · \(m.time!) ET"))
                                .font(.system(size: 13, design: .monospaced)).foregroundStyle(.secondary)
                        }
                        Spacer()
                        VStack(alignment: .trailing, spacing: 3) {
                            BDBadge(text: (m.impact ?? "").uppercased(), color: impactColor(m.impact))
                            Text(countdown(m.date)).font(.system(size: 12)).foregroundStyle(.secondary)
                        }
                    }
                }
            }
        }
    }

    @ViewBuilder private func earningsCards(_ d: BDEvents) -> some View {
        let (a, b) = window
        let rows = d.earnings.filter { e in
            range == 2 ? (e.reported == true && e.date >= a) : (e.date >= a && e.date <= b && e.reported != true)
        }
        if rows.isEmpty {
            BDEmpty(text: range == 2 ? "No reports in the last few days." : "No earnings for your names in this window.")
        } else {
            let asc: [String] = Array(Set(rows.map { $0.date })).sorted()
            let days: [String] = range == 2 ? Array(asc.reversed()) : asc
            ForEach(days, id: \.self) { day in
                BDCard {
                    HStack {
                        Text(dayLabel(day).uppercased()).font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                        Spacer()
                        Text(countdown(day)).font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    let items: [BDEarningsEvent] = rows.filter { $0.date == day }.sorted { a, b in
                        let ha = a.held == true ? 0 : 1, hb = b.held == true ? 0 : 1
                        return ha != hb ? ha < hb : a.symbol < b.symbol
                    }
                    ForEach(items) { e in
                        NavigationLink { destination(e.symbol) } label: { EarningsRow(e: e) }
                            .buttonStyle(.plain)
                        if e.id != items.last?.id { Divider().overlay(Color.vantageBorder) }
                    }
                }
            }
        }
    }

    @ViewBuilder private func destination(_ sym: String) -> some View {
        SymbolHubView(symbol: sym)          // the ticker page (position, plan, check a trade)
    }
}

/// One earnings line: symbol, timing, implied vs average move (two bars), and the actual move once reported.
struct EarningsRow: View {
    let e: BDEarningsEvent

    var body: some View {
        HStack(alignment: .center, spacing: 10) {
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Text(e.symbol).font(.system(size: 14, weight: .bold, design: .monospaced))
                    if e.held == true { BDBadge(text: "YOU HOLD", color: .secondary) }
                }
                Text(e.when ?? "").font(.system(size: 12)).foregroundStyle(.secondary)
            }
            Spacer(minLength: 6)
            if e.reported == true, let act = e.actualMove {
                VStack(alignment: .trailing, spacing: 2) {
                    Text(pct(act, signed: true)).font(.system(size: 14, weight: .bold, design: .monospaced))
                        .foregroundStyle(Fmt.pnlColor(act))
                    if let im = e.impliedMove {
                        Text(abs(act) > im ? "beat the priced ±\(pct(im))" : "inside the priced ±\(pct(im))")
                            .font(.system(size: 12)).foregroundStyle(abs(act) > im ? .orange : .secondary)
                    } else if let av = e.avgMove {
                        Text("avg ±\(pct(av))").font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                }
            } else {
                moveBars
            }
            Image(systemName: "chevron.right").font(.system(size: 12)).foregroundStyle(.secondary)
        }
        .padding(.vertical, 4)
        .contentShape(Rectangle())
    }

    private var moveBars: some View {
        let im = e.impliedMove ?? 0, av = e.avgMove ?? 0
        let mx = max(im, av, 0.01)
        return VStack(alignment: .trailing, spacing: 3) {
            bar("±\(pct(e.impliedMove))", im / mx, .secondary, bold: true)
            bar("avg ±\(pct(e.avgMove))", av / mx, .secondary, bold: false)
        }
        .frame(width: 150)
    }

    private func bar(_ label: String, _ frac: Double, _ color: Color, bold: Bool) -> some View {
        HStack(spacing: 6) {
            GeometryReader { g in
                ZStack(alignment: .trailing) {
                    Capsule().fill(Color.white.opacity(0.06))
                    Capsule().fill(color.opacity(bold ? 0.8 : 0.4)).frame(width: max(2, g.size.width * CGFloat(frac)))
                }
            }
            .frame(width: 60, height: 5)
            Text(label).font(.system(size: 13, weight: bold ? .bold : .regular, design: .monospaced))
                .foregroundStyle(bold ? .primary : .secondary).lineLimit(1).minimumScaleFactor(0.8)
                .frame(width: 84, alignment: .trailing)
        }
    }
}

private struct EventsHelp: View {
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        NavigationStack {
            List {
                item("Priced move (±)", "What the options market expects into the first expiry after the report: the at-the-money straddle divided by the price.")
                item("Average move", "The average absolute close-to-close move over the last 8 reports.")
                item("Beat / inside the priced move", "After the report: did the stock move more or less than the options priced?")
                item("How the system uses it", accountText("The score of a real-money order shows earnings, FOMC, CPI, jobs and elections that are close."))
                item("Market events", "FOMC, CPI, jobs, PCE, elections and options expiry, from the official calendars.")
            }
            .navigationTitle("Events & earnings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
        }
        .presentationDetents([.medium, .large])
    }
    private func item(_ t: String, _ d: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(t).font(.subheadline.weight(.semibold))
            Text(d).font(.footnote).foregroundStyle(.secondary)
        }
    }
}

// MARK: - News screen

struct NewsView: View {
    @ObservedObject private var store = NewsStore.shared

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let n = store.doc {          // Claude's read first, raw headlines after
                    BDCard {
                        HStack(alignment: .firstTextBaseline) {
                            Text(dayLabel(n.date).uppercased()).font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                            Spacer()
                            if let m = n.mood { BDBadge(text: m.uppercased(), color: moodColor(m)) }
                        }
                        Text(n.headline).font(.system(size: 16, weight: .bold)).fixedSize(horizontal: false, vertical: true)
                    }
                    if let ps = n.forYourPositions, !ps.isEmpty {
                        BDCard {
                            Text("FOR YOUR POSITIONS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                            ForEach(ps) { p in
                                HStack(alignment: .firstTextBaseline, spacing: 8) {
                                    TickerLink(symbol: p.symbol) {
                                        Text(p.symbol).font(.system(size: 13, weight: .bold, design: .monospaced))
                                            .foregroundStyle(directionColor(p.direction)).frame(width: 56, alignment: .leading)
                                    }
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(p.note ?? "").font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
                                        if let a = p.action {
                                            Text(a.capitalized).font(.system(size: 12, weight: .bold)).foregroundStyle(directionColor(p.direction))
                                        }
                                    }
                                }
                            }
                        }
                    }
                    ForEach(n.sections ?? []) { s in
                        if let items = s.items, !items.isEmpty {
                            BDCard {
                                Text((s.title ?? s.key ?? "").uppercased()).font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                                ForEach(items) { i in NewsItemRow(i: i) }
                            }
                        }
                    }
                    if let w = n.watchToday, !w.isEmpty {
                        BDCard {
                            Text("WATCH TODAY").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                            ForEach(w, id: \.self) { x in
                                Label(x, systemImage: "clock").font(.system(size: 14))
                            }
                        }
                    }
                } else if !store.loaded {
                    ProgressView().frame(maxWidth: .infinity).padding(.vertical, 40)
                } else if store.headlines == nil {
                    BDEmpty(text: "The morning brief arrives on weekdays before the US open.")
                }
                if let h = store.headlines { LiveHeadlinesCard(h: h) }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("News brief")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load() }
        .task { await store.load() }
    }
}

private struct NewsItemRow: View {
    let i: BDNewsItem
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Circle().fill(impactColor(i.impact)).frame(width: 6, height: 6)
                Text(i.title).font(.system(size: 13, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
            }
            if let s = i.summary {
                Text(s).font(.system(size: 14)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            HStack(spacing: 6) {
                ForEach((i.tickers ?? []).prefix(5), id: \.self) { t in
                    Text(t).font(.system(size: 12, weight: .bold, design: .monospaced))
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(directionColor(i.direction).opacity(0.15)).foregroundStyle(directionColor(i.direction))
                        .clipShape(Capsule())
                }
                Spacer()
                if let src = i.source {
                    if let u = i.url, let url = URL(string: u) {
                        Link(src, destination: url).font(.system(size: 12))
                    } else {
                        Text(src).font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                }
            }
        }
        .padding(.vertical, 3)
    }
}

// MARK: - Compact card (top of Market pulse)

struct EventsCard: View {
    @ObservedObject private var store = EventsStore.shared
    @ObservedObject private var news = NewsStore.shared

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            NavigationLink { EventsView() } label: {
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text("COMING UP").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                        Spacer()
                        Image(systemName: "chevron.right").font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    if let d = store.doc {
                        let t = evDay.string(from: appToday())
                        let macro = d.macro.filter { $0.impact == "high" && $0.date >= t }.prefix(3)
                        ForEach(Array(macro)) { m in
                            line(m.title, countdown(m.date), color: impactColor(m.impact))
                        }
                        ForEach(soonEarnings(d)) { e in
                            line("\(e.symbol) earnings \(e.when ?? "")" + (e.impliedMove.map { " · ±\(pct($0))" } ?? ""),
                                 countdown(e.date), color: e.held == true ? .secondary : .secondary)
                        }
                        if macro.isEmpty && soonEarnings(d).isEmpty {
                            Text("Nothing big in the next days.").font(.system(size: 13)).foregroundStyle(.secondary)
                        }
                    } else {
                        Text("Calendar loads at 08:15 New York.").font(.system(size: 13)).foregroundStyle(.secondary)
                    }
                }
            }
            .buttonStyle(.plain)
            if let n = news.doc {
                Divider().overlay(Color.vantageBorder)
                NavigationLink { NewsView() } label: {
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Image(systemName: "newspaper").font(.system(size: 13)).foregroundStyle(moodColor(n.mood))
                        Text(n.headline).font(.system(size: 14)).lineLimit(2).foregroundStyle(.primary)
                        Spacer(minLength: 4)
                        Image(systemName: "chevron.right").font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                }
                .buttonStyle(.plain)
            }
        }
        .padding(12).background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 14))
        .task { await store.load(); await news.load() }
    }

    /// Today's / tomorrow's reports: held names first, else the 4 with the biggest priced move.
    private func soonEarnings(_ d: BDEvents) -> [BDEarningsEvent] {
        let soon = d.earnings.filter { e in
            guard e.reported != true, let n = daysUntil(e.date) else { return false }
            return n == 0 || n == 1
        }
        let held = soon.filter { $0.held == true }
        if !held.isEmpty { return Array(held.prefix(4)) }
        return Array(soon.sorted { ($0.impliedMove ?? 0) > ($1.impliedMove ?? 0) }.prefix(4))
    }

    private func line(_ text: String, _ when: String, color: Color) -> some View {
        HStack(spacing: 8) {
            Circle().fill(color).frame(width: 6, height: 6)
            Text(text).font(.system(size: 14)).lineLimit(1)
            Spacer(minLength: 4)
            Text(when).font(.system(size: 13, design: .monospaced)).foregroundStyle(.secondary)
        }
    }
}

