//
//  ListsViews.swift
//  Vantage
//
//  Watch lists (ibkr_bridge/universe.py → bridge_docs 'lists'): sectors, indexes, funds and the automatic 'In focus' list.
//  Any ticker opens its own page.
//

import SwiftUI
import Combine
import Supabase

// MARK: - Models

struct BDListSymbol: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let name: String?
    let sector: String?
    let cap: Double?
}
struct BDWatchList: Decodable, Identifiable {
    var id: String { key }
    let key: String
    let title: String
    let group: String
    let symbols: [BDListSymbol]
}
struct BDFocusItem: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let why: [String]
}
struct BDLists: Decodable {
    let lists: [BDWatchList]
    let inFocus: [BDFocusItem]?
    let focusOn: String?
}

// MARK: - Stores

@MainActor
final class ListsStore: ObservableObject {
    static let shared = ListsStore()
    @Published private(set) var doc: BDLists?
    @Published private(set) var loaded = false
    private struct Row: Decodable { let doc: BDLists; let updated_at: String? }

    func load() async {
        let rows: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc,updated_at").eq("kind", value: "lists").limit(1).execute().value
        if let r = rows?.first { doc = r.doc }
        loaded = true
    }

    func info(_ symbol: String) -> BDListSymbol? {
        for l in doc?.lists ?? [] { if let s = l.symbols.first(where: { $0.symbol == symbol }) { return s } }
        return nil
    }
    func focus(_ symbol: String) -> BDFocusItem? { doc?.inFocus?.first { $0.symbol == symbol } }
}

// MARK: - Helpers

private func lpct(_ v: Double?, signed: Bool = false) -> String {
    guard let v else { return "—" }
    return String(format: signed ? "%+.1f%%" : "%.1f%%", v * 100)
}
private let ldDay: DateFormatter = {
    let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd"; f.locale = Locale(identifier: "en_US_POSIX"); return f
}()
private func ldDate(_ s: String) -> Date? { ldDay.date(from: String(s.prefix(10))) }
private func ldDays(_ s: String) -> Int? {
    guard let d = ldDate(s) else { return nil }
    return Calendar.current.dateComponents([.day], from: Calendar.current.startOfDay(for: Date()), to: d).day
}
/// "Tue 28 Oct", "today", "tomorrow".
private func ldDayLabel(_ s: String) -> String {
    guard let d = ldDate(s), let n = ldDays(s) else { return s }
    if n == 0 { return "today" }
    if n == 1 { return "tomorrow" }
    let f = DateFormatter(); f.dateFormat = "EEE d MMM"
    return f.string(from: d)
}
private func capLabel(_ v: Double?) -> String? {
    guard let v, v > 0 else { return nil }
    if v >= 1e12 { return String(format: "$%.1fT", v / 1e12) }
    if v >= 1e9 { return String(format: "$%.0fB", v / 1e9) }
    return String(format: "$%.0fM", v / 1e6)
}
private func whyColor(_ w: String) -> Color {
    w.hasPrefix("earnings") ? .orange : .secondary
}

// MARK: - Lists

struct ListsView: View {
    @ObservedObject private var store = ListsStore.shared
    @ObservedObject private var events = EventsStore.shared
    @State private var group = "focus"
    @State private var query = ""
    @State private var openSymbol: String?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                search
                Picker("", selection: $group) {
                    Text("In focus").tag("focus"); Text("Hot").tag("hot"); Text("Sectors").tag("sector")
                    Text("Indexes").tag("index"); Text("Funds").tag("funds")
                }
                .pickerStyle(.segmented)
                if let d = store.doc {
                    if group == "focus" { focusCard(d) } else { listsCard(d) }
                    Text(footer(d)).font(.system(size: 10)).foregroundStyle(.secondary)
                } else if !store.loaded {
                    ProgressView().frame(maxWidth: .infinity).padding(.vertical, 40)
                } else {
                    BDEmpty(text: "Lists are built with the morning event run (08:15 New York).")
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Watch lists")
        .navigationBarTitleDisplayMode(.inline)
        .navigationDestination(item: $openSymbol) { SymbolHubView(symbol: $0) }
        .vantageRefresh { await store.load(); await events.load() }
        .task {
            await store.load()
            if events.doc == nil { await events.load() }
        }
    }

    private var search: some View {
        HStack(spacing: 8) {
            Image(systemName: "magnifyingglass").font(.system(size: 13)).foregroundStyle(.secondary)
            TextField("Any ticker", text: $query).tickerInput()
                .font(.system(size: 14, design: .monospaced))
                .onSubmit(open)
            if !query.trimmingCharacters(in: .whitespaces).isEmpty {
                Button("Open", action: open).font(.system(size: 13, weight: .semibold))
            }
        }
        .padding(.horizontal, 12).padding(.vertical, 9)
        .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 10))
    }

    private func open() {
        let s = query.uppercased().trimmingCharacters(in: .whitespaces)
        guard !s.isEmpty else { return }
        openSymbol = s
        query = ""
    }

    private func footer(_ d: BDLists) -> String {
        var parts: [String] = []
        if group == "focus" { parts.append("In focus updates through the day") }
        return parts.joined(separator: " · ")
    }

    @ViewBuilder private func focusCard(_ d: BDLists) -> some View {
        let items = d.inFocus ?? []
        if items.isEmpty {
            BDEmpty(text: "Nothing stands out right now — no earnings this week.")
        } else {
            BDCard {
                Text("MOVING OR SCHEDULED").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                ForEach(items) { it in
                    NavigationLink { SymbolHubView(symbol: it.symbol) } label: {
                        HStack(spacing: 10) {
                            Text(it.symbol).font(.system(size: 14, weight: .bold, design: .monospaced))
                                .frame(width: 64, alignment: .leading)
                            ScrollView(.horizontal, showsIndicators: false) {
                                HStack(spacing: 5) {
                                    ForEach(it.why, id: \.self) { w in BDBadge(text: w.uppercased(), color: whyColor(w)) }
                                }
                            }
                            Image(systemName: "chevron.right").font(.system(size: 10)).foregroundStyle(.secondary)
                        }
                        .padding(.vertical, 3).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    if it.id != items.last?.id { Divider().overlay(Color.vantageBorder) }
                }
            }
        }
    }

    @ViewBuilder private func listsCard(_ d: BDLists) -> some View {
        let lists = d.lists.filter { $0.group == group && !$0.symbols.isEmpty }
        if lists.isEmpty {
            BDEmpty(text: "No lists in this group yet.")
        } else {
            BDCard {
                ForEach(lists) { l in
                    NavigationLink { ListDetailView(list: l) } label: {
                        HStack(spacing: 10) {
                            VStack(alignment: .leading, spacing: 3) {
                                Text(l.title).font(.system(size: 14, weight: .semibold))
                                Text(l.symbols.prefix(4).map(\.symbol).joined(separator: " · "))
                                    .font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary).lineLimit(1)
                            }
                            Spacer(minLength: 6)
                            let n = reporting(l)
                            if n > 0 { BDBadge(text: "\(n) REPORT SOON", color: .orange) }
                            Text("\(l.symbols.count)").font(.system(size: 13, weight: .bold, design: .monospaced))
                                .foregroundStyle(.secondary)
                            Image(systemName: "chevron.right").font(.system(size: 10)).foregroundStyle(.secondary)
                        }
                        .padding(.vertical, 3).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    if l.id != lists.last?.id { Divider().overlay(Color.vantageBorder) }
                }
            }
        }
    }

    /// Members reporting within 7 days.
    private func reporting(_ l: BDWatchList) -> Int {
        let syms = Set(l.symbols.map(\.symbol))
        return (events.doc?.earnings ?? []).filter {
            syms.contains($0.symbol) && $0.reported != true && (ldDays($0.date).map { $0 >= 0 && $0 <= 7 } ?? false)
        }.count
    }
}

struct ListDetailView: View {
    let list: BDWatchList
    @ObservedObject private var events = EventsStore.shared

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                BDCard {
                    ForEach(list.symbols) { s in
                        NavigationLink { SymbolHubView(symbol: s.symbol) } label: { row(s) }
                            .buttonStyle(.plain)
                        if s.id != list.symbols.last?.id { Divider().overlay(Color.vantageBorder) }
                    }
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle(list.title)
        .navigationBarTitleDisplayMode(.inline)
        .task { if events.doc == nil { await events.load() } }
    }

    private func row(_ s: BDListSymbol) -> some View {
        HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text(s.symbol).font(.system(size: 14, weight: .bold, design: .monospaced))
                if let n = s.name, n != s.symbol {
                    Text(n).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1)
                }
            }
            Spacer(minLength: 6)
            if let e = nextEarnings(s.symbol) {
                VStack(alignment: .trailing, spacing: 2) {
                    Text(ldDayLabel(e.date)).font(.system(size: 11, weight: .semibold)).foregroundStyle(.orange)
                    if let im = e.impliedMove {
                        Text("±\(lpct(im))").font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                    }
                }
            } else if let c = capLabel(s.cap) {
                Text(c).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
            }
            Image(systemName: "chevron.right").font(.system(size: 10)).foregroundStyle(.secondary)
        }
        .padding(.vertical, 3).contentShape(Rectangle())
    }

    private func nextEarnings(_ sym: String) -> BDEarningsEvent? {
        events.doc?.earnings.first {
            $0.symbol == sym && $0.reported != true && (ldDays($0.date).map { $0 >= 0 && $0 <= 21 } ?? false)
        }
    }
}

// MARK: - Symbol hub

struct SymbolHubView: View {
    let symbol: String
    @ObservedObject private var lists = ListsStore.shared
    @ObservedObject private var events = EventsStore.shared
    @ObservedObject private var reads = AnalysisStore.shared
    @ObservedObject private var live = LiveQuotesStore.shared
    @ObservedObject private var waiting = WaitingOrdersStore.shared
    @ObservedObject private var plans = SwingPlansStore.shared
    @ObservedObject private var checks = TradeCheckStore.shared

    private var sym: String { symbol.uppercased() }
    private var eventRow: BDEarningsEvent? { events.doc?.earnings.first { $0.symbol == sym } }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                header
                positionCard                       // do I own it? (live, with Sell)
                if !held.isEmpty { HoldingPlanCard(symbol: sym) }   // its stop, next raise, what sells it, Claude's call
                waitingCard                        // orders on it that need the owner's tap
                systemCard                         // what the system thinks: idea + last check
                NavigationLink { CheckTradeView(prefill: sym) } label: {
                    Label("Check a trade on \(sym)", systemImage: "checkmark.shield")
                        .font(.system(size: 15, weight: .bold)).foregroundStyle(held.isEmpty ? Color.black : Color.primary)
                        .frame(maxWidth: .infinity, minHeight: 46)
                        .background(held.isEmpty ? Color.white : Color.white.opacity(0.08), in: Capsule())
                }
                .buttonStyle(.plain)
                AskClaudeCard(symbol: sym)
                OpenChatAboutButton(symbol: sym)        // the full chat, started on this ticker
                NavigationLink { OptionChainView(symbol: sym) } label: {
                    Label("Option chain · live from IBKR", systemImage: "list.number")
                        .font(.system(size: 14, weight: .semibold))
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(12).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 10))
                }
                .buttonStyle(.plain)
                earningsCard
                readCard
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle(sym)
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await live.load(); await events.load(); await reads.load(); await plans.load() }
        .task {
            if lists.doc == nil { await lists.load() }
            if events.doc == nil { await events.load() }
            if reads.doc == nil { await reads.load() }
            await waiting.load()
            if plans.doc == nil { await plans.load() }
            if checks.checks.isEmpty { await checks.load() }
            if live.doc == nil { await live.load() }
        }
    }

    // MARK: the page answers "do I own it, what's waiting, what does the system think" first

    private var held: [LVPosition] { (live.doc?.positions ?? []).filter { $0.symbol.uppercased() == sym && $0.qty != 0 } }
    private var price: (Double, Double?)? {
        // Live first (IBKR stream / last snapshot); the chart read's price can be from an earlier session
        if let p = held.first(where: { $0.secType != "OPT" }), let l = p.last { return (l, p.chg) }
        if let w = live.doc?.watch.first(where: { $0.symbol == sym }) { return (w.last, w.chg) }
        if let p = reads.doc?.symbols[sym]?.price { return (p, nil) }
        return nil
    }

    @ViewBuilder private var positionCard: some View {
        if !held.isEmpty {
            VStack(alignment: .leading, spacing: 10) {
                Text("YOU HOLD").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                ForEach(held) { p in
                    VStack(alignment: .leading, spacing: 6) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(p.secType == "OPT" ? lvContract(p) : "\(Fmt.strike(p.qty)) sh @ \(Fmt.price(p.avg))")
                                .font(.system(size: 14, weight: .semibold, design: .rounded))
                            Spacer()
                            Text(Fmt.money(p.openPnl, signed: true)).font(.system(size: 22, weight: .bold, design: .rounded))
                                .foregroundStyle(Fmt.pnlColor(p.openPnl))
                        }
                        HStack(spacing: 8) {
                            if let s = p.stop, let l = p.last, l > 0 {
                                let d = (l - s) / l
                                Text("Stop \(Fmt.price(s)) · \(String(format: "%.1f", d * 100))% away")
                                    .font(.system(size: 13)).foregroundStyle(d < 0.015 ? Color.orange : .secondary)
                            } else if p.secType != "OPT" && !noStopSymbols.contains(sym) {
                                Text("No stop at IBKR").font(.system(size: 13, weight: .semibold)).foregroundStyle(Color.vantageRed)
                            }
                            Spacer()
                            Text("today \(Fmt.money(p.dayPnl, signed: true))").font(.system(size: 12)).foregroundStyle(Fmt.pnlColor(p.dayPnl))
                        }
                        HStack(spacing: 8) {
                            if p.secType != "OPT" {
                                SellNowButton(symbol: p.symbol, qty: p.qty, last: p.last)
                                if p.stop == nil && !noStopSymbols.contains(sym) {
                                    AskClaudePill(label: "Protect it", icon: "shield", symbol: sym,
                                                  note: "Put a protective stop on my \(sym) shares now (no stop is resting at IBKR).", tone: .orange)
                                } else {
                                    AskClaudePill(label: "Raise the stop?", icon: "arrow.up", symbol: sym,
                                                  note: "Look at my \(sym) position and its stop. Should the stop go up now? If yes, raise it (stops only up) and tell me where.")
                                }
                            } else {
                                NavigationLink { OptionChainView(symbol: sym, expiry: p.expiry) } label: {
                                    Label("Chain", systemImage: "list.number").font(.system(size: 13, weight: .bold))
                                        .padding(.horizontal, 12).padding(.vertical, 8).background(Color.white.opacity(0.12), in: Capsule())
                                }.buttonStyle(.plain)
                            }
                        }
                    }
                }
                if !noStopSymbols.contains(sym) {        // hands off this holding (ControlsViews.swift)
                    Divider().overlay(Color.white.opacity(0.08))
                    HandsOffToggle(symbol: sym)
                }
            }
            .vCard()
        }
    }

    @ViewBuilder private var waitingCard: some View {
        let w = waiting.real.filter { $0.symbol.uppercased() == sym }
        if !w.isEmpty {
            Button { vOpenTab(1) } label: {
                HStack {
                    Image(systemName: "hand.tap.fill").foregroundStyle(.orange)
                    Text("\(w.count) order\(w.count == 1 ? "" : "s") on \(sym) need\(w.count == 1 ? "s" : "") your tap")
                        .font(.system(size: 15, weight: .bold))
                    Spacer()
                    Text("Review").font(.system(size: 13, weight: .bold)).padding(.horizontal, 12).padding(.vertical, 6)
                        .foregroundStyle(.black).background(Color.white, in: Capsule())
                }
                .vCard(.orange)
            }
            .buttonStyle(.plain)
        }
    }

    @ViewBuilder private var systemCard: some View {
        let plan = plans.plan(sym)
        let check = checks.checks.first { $0.symbol.uppercased() == sym }
        if plan != nil || check != nil {
            VStack(alignment: .leading, spacing: 10) {
                Text("WHAT THE SYSTEM THINKS").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                if let p = plan {
                    NavigationLink { PlanDetailView(plan: p) } label: {
                        HStack(alignment: .top, spacing: 10) {
                            VStack(alignment: .leading, spacing: 3) {
                                Text("Plan\(p.grade.map { " · grade \($0)" } ?? "") · \(p.statusLabel.lowercased())")
                                    .font(.system(size: 14, weight: .bold))
                                if let w = p.why { Text(w).font(.system(size: 13)).foregroundStyle(.secondary).lineLimit(2) }
                            }
                            Spacer()
                            Image(systemName: "chevron.right").font(.system(size: 12, weight: .semibold)).foregroundStyle(.tertiary)
                        }
                    }.buttonStyle(.plain)
                }
                if let c = check {
                    NavigationLink { CheckResultView(check: c) } label: {
                        HStack(alignment: .top, spacing: 10) {
                            VStack(alignment: .leading, spacing: 3) {
                                Text("Your last check · \(c.verdict.capitalized) (\(c.horizonLabel ?? c.horizon))")
                                    .font(.system(size: 14, weight: .bold))
                                    .foregroundStyle(c.verdict == "take" ? Color.vantageGreen : c.verdict == "skip" ? Color.vantageRed : Color.orange)
                                if let h = c.headline { Text(h).font(.system(size: 13)).foregroundStyle(.secondary).lineLimit(2) }
                            }
                            Spacer()
                            ScoreRing(score: c.score, size: 38)
                        }
                    }.buttonStyle(.plain)
                }
            }
            .vCard()
        }
    }

    // header: name, sector, why it's in focus
    private var header: some View {
        let info = lists.info(sym)
        return VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(sym).font(.system(size: 24, weight: .heavy, design: .monospaced))
                if let pr = price {
                    Text(Fmt.price(pr.0)).font(.system(size: 15, weight: .semibold, design: .monospaced))
                    if let c = pr.1 {
                        Text(lpct(c, signed: true)).font(.system(size: 13, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Fmt.pnlColor(c))
                    }
                }
            }
            let sub = [info?.name, info?.sector, capLabel(info?.cap)].compactMap { $0 }.filter { $0 != sym }
            if !sub.isEmpty {
                Text(sub.joined(separator: " · ")).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
            }
            if let f = lists.focus(sym) {
                HStack(spacing: 5) { ForEach(f.why, id: \.self) { BDBadge(text: $0.uppercased(), color: whyColor($0)) } }
            }
        }
    }

    // earnings: date, timing, implied vs average, last reactions, actual once reported
    @ViewBuilder private var earningsCard: some View {
        if let ev = eventRow {
            let after = ev.when.map { $0.contains("after") }
            let implied = ev.impliedMove
            let last = ev.lastMoves ?? []
            let reported = ev.reported == true
            BDCard {
                HStack {
                    Text(reported ? "LAST EARNINGS" : "EARNINGS").font(.system(size: 11, weight: .heavy)).foregroundStyle(.secondary)
                    Spacer()
                    Text((reported ? "reported " : "") + ldDayLabel(ev.date) + (reported ? "" : (after.map { $0 ? " · after close" : " · before open" } ?? "")))
                        .font(.system(size: 12, weight: .semibold)).foregroundStyle(reported ? Color.secondary : Color.orange)
                }
                if reported, let act = ev.actualMove {
                    HStack(alignment: .firstTextBaseline) {
                        Text(lpct(act, signed: true)).font(.system(size: 22, weight: .bold, design: .monospaced))
                            .foregroundStyle(Fmt.pnlColor(act))
                        if let im = implied {
                            Text(abs(act) > im ? "moved more than the priced ±\(lpct(im))" : "inside the priced ±\(lpct(im))")
                                .font(.system(size: 12)).foregroundStyle(abs(act) > im ? .orange : .secondary)
                        }
                    }
                } else {
                    HStack(spacing: 18) {
                        stat("Options price", implied.map { "±\(lpct($0))" } ?? "—", .secondary)
                        stat("Average move", ev.avgMove.map { "±\(lpct($0))" } ?? "—", .primary)
                    }
                }
                if !last.isEmpty {
                    HStack(spacing: 5) {
                        Text("Last reports").font(.system(size: 11)).foregroundStyle(.secondary)
                        ForEach(Array(last.prefix(8).enumerated()), id: \.offset) { _, m in
                            Text(lpct(m, signed: true)).font(.system(size: 10, weight: .semibold, design: .monospaced))
                                .padding(.horizontal, 5).padding(.vertical, 2)
                                .background(Fmt.pnlColor(m).opacity(0.15)).foregroundStyle(Fmt.pnlColor(m))
                                .clipShape(Capsule())
                        }
                    }
                    .lineLimit(1).minimumScaleFactor(0.7)
                }
            }
        }
    }

    private func stat(_ label: String, _ value: String, _ color: Color) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label).font(.system(size: 10)).foregroundStyle(.secondary)
            Text(value).font(.system(size: 17, weight: .bold, design: .monospaced)).foregroundStyle(color)
        }
    }

    private var readCard: some View {
        NavigationLink { SymbolReadView(symbol: sym) } label: {
            BDCard {
                HStack {
                    VStack(alignment: .leading, spacing: 3) {
                        Text("TECHNICAL READ").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                        Text("Month to hour trend, levels and a trade map").font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Image(systemName: "chevron.right").font(.system(size: 10)).foregroundStyle(.secondary)
                }
            }
        }
        .buttonStyle(.plain)
    }
}
