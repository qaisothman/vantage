//
//  AppPagesViews.swift
//  Vantage
//
//  Four pages fed by server docs —
//    'holdings'   → HoldingPlanCard on the ticker page: stop at IBKR, what moves it next, what sells it, Claude's last call
//    'activity'   → ActivityFeed on Today + ActivityView: every real fill, stop raise, refusal — who sent it and why
//    'strategies' → StrategiesView: every strategy in one list with its switch, real results and its own page
//    'results'    → ResultsChartCard: you + system vs SPY, day by day
//

import SwiftUI
import Charts
import Combine
import Supabase

// MARK: - Docs

struct HPDoc: Decodable { let at: String?; let headline: String?; let stocks: [HPStock]?; let options: [HPOption]? }
struct HPStock: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let qty: Double?
    let avg: Double?
    let last: Double?
    let pnlPct: Double?
    let pnlUsd: Double?
    let kind: String?
    let owner: String?
    let ownerLabel: String?
    let style: String?
    let stop: HPStop?
    let next: [HPNext]?
    let sellsIf: [HPSell]?
    let claude: HPClaude?
    let problems: [String]?
    let handsOff: Bool?
}
struct HPStop: Decodable { let price: Double?; let qty: Double?; let pct: Double?; let lossUsd: Double?; let note: String? }
struct HPNext: Decodable, Hashable { let now: Bool?; let at: Double?; let stop: Double?; let does: String?; let why: String? }
struct HPSell: Decodable, Hashable { let rule: String?; let line: String? }
struct HPClaude: Decodable { let at: String?; let role: String?; let verdict: String?; let why: String? }
struct HPOption: Decodable, Identifiable {
    var id: String { contract ?? UUID().uuidString }
    let contract: String?; let qty: Double?; let avg: Double?; let exits: [String]?; let line: String?
}

struct ACDoc: Decodable { let at: String?; let days: [ACDay]? }
struct ACDay: Decodable, Identifiable {
    var id: String { day }
    let day: String
    let summary: String?
    let realized: Double?
    let items: [ACItem]?
}
struct ACItem: Decodable, Identifiable, Hashable {
    var id: String { (at ?? "") + (title ?? "") }
    let at: String?
    let symbol: String?
    let kind: String?
    let title: String?
    let who: String?
    let why: String?
    let usd: Double?
    let pnl: Double?
    let locked: Double?
}

struct STDoc: Decodable { let at: String?; let headline: String?; let groups: [STGroup]?; let strategies: [STRow]? }
struct STGroup: Decodable, Identifiable { var id: String { key }; let key: String; let title: String; let what: String? }
struct STRow: Decodable, Identifiable {
    var id: String { key }
    let key: String
    let group: String?
    let title: String
    let what: String?
    let page: String?
    let on: Bool?
    let switchable: Bool?
    let by: String?
    let why: String?
    let cut: Bool?
    let status: String?
    let holding: [String]?
    let waiting: Int?
    let real: STStats?
    let paper: STStats?
}
struct STStats: Decodable { let closed: Int?; let open: Int?; let winRate: Double?; let pnl: Double?; let openPnl: Double?
    let avgR: Double?; let verdict: String? }

struct RCDoc: Decodable { let start: String?; let points: [RCPoint]?; let line: String?; let netLiq: Double?
    let exposure: RCExposure? }
struct RCPoint: Decodable, Identifiable { var id: String { d }; let d: String; let system: Double?; let yours: Double?
    let total: Double?; let spy: Double?; let market: Double? }
/// SPY at your exposure (server yardstick.py) — the market part vs the trading part.
struct RCExposure: Decodable { let actual: Double?; let market: Double?; let trading: Double?; let avgUsd: Double?
    let line: String?; let method: String? }

// MARK: - Store

struct PGDocRow<D: Decodable>: Decodable { let doc: D }

@MainActor
final class PagesStore: ObservableObject {
    static let shared = PagesStore()
    @Published private(set) var holdings: HPDoc?
    @Published private(set) var activity: ACDoc?
    @Published private(set) var strategies: STDoc?
    @Published private(set) var results: RCDoc?
    @Published private(set) var pnl: PNLDoc?          // P&L so far (PnLViews.swift)
    @Published private(set) var weekscore: WSDoc?     // the week by part (WeekScoreViews.swift)
    /// nil = not tried yet; "" = loaded (doc may be missing); text = why it failed. Assigned only on change.
    @Published private(set) var pnlStatus: String?
    private var seen: [String: String] = [:]
    private struct Meta: Decodable { let kind: String; let updated_at: String }

    /// One small query for the update times, then only the docs that changed.
    func load(force: Bool = false) async {
        let kinds = ["holdings", "activity", "strategies", "results", "pnl", "weekscore"]
        guard let metas: [Meta] = try? await SupabaseConfig.client.from("bridge_docs").select("kind,updated_at")
            .in("kind", values: kinds).execute().value else {
            if pnl == nil { setPnlStatus("Couldn't reach the server — try again in a moment.") }
            return
        }
        if pnl == nil && !metas.contains(where: { $0.kind == "pnl" }) { setPnlStatus("") }
        for m in metas where force || seen[m.kind] != m.updated_at {
            switch m.kind {
            case "holdings": if let d: HPDoc = await fetch(m.kind) { holdings = d; seen[m.kind] = m.updated_at }
            case "activity": if let d: ACDoc = await fetch(m.kind) { activity = d; seen[m.kind] = m.updated_at }
            case "strategies": if let d: STDoc = await fetch(m.kind) { strategies = d; seen[m.kind] = m.updated_at }
            case "results": if let d: RCDoc = await fetch(m.kind) { results = d; seen[m.kind] = m.updated_at }
            case "pnl":
                if let d: PNLDoc = await fetch(m.kind) { pnl = d; seen[m.kind] = m.updated_at; setPnlStatus("") }
                else if pnl == nil { setPnlStatus("The P&L page couldn't be read — the app may need an update.") }
            case "weekscore": if let d: WSDoc = await fetch(m.kind) { weekscore = d; seen[m.kind] = m.updated_at }
            default: break
            }
        }
    }

    private func setPnlStatus(_ s: String) { if pnlStatus != s { pnlStatus = s } }

    private func fetch<T: Decodable>(_ kind: String) async -> T? {
        let r: [PGDocRow<T>]? = try? await SupabaseConfig.client.from("bridge_docs").select("doc")
            .eq("kind", value: kind).limit(1).execute().value
        return r?.first?.doc
    }

    func plan(_ sym: String) -> HPStock? { holdings?.stocks?.first { $0.symbol.uppercased() == sym.uppercased() } }
}

private func pctText(_ v: Double?) -> String { v.map { String(format: "%+.1f%%", $0) } ?? "" }

// MARK: - Holding plan (ticker page)

struct HoldingPlanCard: View {
    let symbol: String
    @ObservedObject private var store = PagesStore.shared

    var body: some View {
        Group {
            if let p = store.plan(symbol) {
                VStack(alignment: .leading, spacing: 12) {
                    HStack {
                        Text("THE PLAN FOR \(p.symbol)").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                        Spacer()
                        if let s = p.style { VPill(text: s.uppercased()) }
                    }
                    Text(p.ownerLabel ?? "").font(.system(size: 14, weight: .semibold))
                    if let st = p.stop, let price = st.price {
                        HStack(spacing: 10) {
                            box("Stop at IBKR", Fmt.price(price), pctText(st.pct))
                            box("If it hits", Fmt.money(st.lossUsd, signed: true),
                                (st.lossUsd ?? 0) >= 0 ? "locked in" : "on cost",
                                color: (st.lossUsd ?? 0) >= 0 ? .vantageGreen : .primary)
                        }
                        if let n = st.note { Text(n).font(.system(size: 12)).foregroundStyle(.tertiary) }
                    } else if p.kind == "stock" || p.kind == "leveraged ETF" {
                        Label("No stop at IBKR", systemImage: "exclamationmark.triangle.fill")
                            .font(.system(size: 14, weight: .semibold)).foregroundStyle(Color.vantageRed)
                    } else if let k = p.kind {
                        Text(k == "long-term fund" ? "Long-term fund — held for years, no stop on purpose"
                                              : "Cash fund — no stop on purpose")
                            .font(.system(size: 13)).foregroundStyle(.secondary)
                    }
                    if let nx = p.next, !nx.isEmpty {
                        section("WHAT MOVES THE STOP NEXT")
                        ForEach(nx, id: \.self) { n in
                            bullet(n.does ?? "", icon: n.now == true ? "arrow.up.circle.fill" : "arrow.up.right",
                                   color: n.now == true ? .vantageGreen : .secondary)
                        }
                    }
                    if let s = p.sellsIf, !s.isEmpty {
                        section("WHAT SELLS IT")
                        ForEach(s, id: \.self) { x in
                            bullet(x.line ?? "", icon: x.rule == "hands off" ? "hand.raised.fill" : "arrow.down.right",
                                   color: x.rule == "hands off" ? .orange : .secondary)
                        }
                    }
                    if let c = p.claude {
                        section("CLAUDE'S LAST CALL")
                        VStack(alignment: .leading, spacing: 3) {
                            Text("\((c.verdict ?? "").capitalized) · \(roleName(c.role)) · \(shortStamp(c.at ?? ""))")
                                .font(.system(size: 13, weight: .semibold))
                            if let w = c.why, !w.isEmpty { Text(w).font(.system(size: 13)).foregroundStyle(.secondary) }
                        }
                    }
                    if let pr = p.problems, !pr.isEmpty {
                        ForEach(pr, id: \.self) { t in bullet(t, icon: "exclamationmark.triangle.fill", color: .orange) }
                    }
                }
                .vCard((p.problems ?? []).isEmpty ? nil : .orange)
            }
        }
        .task { await store.load() }
    }

    private func roleName(_ r: String?) -> String {
        switch r ?? "" {
        case "review": return "order review"
        case "judge": return "automatic-order check"
        case "desk": return "desk"
        case "agentic": return "alert"
        case "crash": return "crash plan"
        case "check": return "trade check"
        default: return r ?? "Claude"
        }
    }

    private func section(_ t: String) -> some View {
        Text(t).font(.system(size: 10, weight: .bold)).foregroundStyle(.tertiary).padding(.top, 2)
    }

    private func bullet(_ t: String, icon: String, color: Color) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: icon).font(.system(size: 11)).foregroundStyle(color).frame(width: 14)
            Text(t).font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
        }
    }

    private func box(_ t: String, _ v: String, _ sub: String, color: Color = .primary) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(t.uppercased()).font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
            Text(v).font(.system(size: 18, weight: .bold, design: .rounded)).foregroundStyle(color)
            Text(sub).font(.system(size: 11)).foregroundStyle(.tertiary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 12))
    }
}

// MARK: - Activity

private func activityIcon(_ k: String?) -> (String, Color) {
    switch k ?? "" {
    case "buy": return ("arrow.down.circle.fill", .primary)
    case "sell": return ("arrow.up.circle.fill", .primary)
    case "stop": return ("shield.lefthalf.filled", .orange)
    case "raise": return ("arrow.up.to.line", .vantageGreen)
    case "no": return ("hand.raised.fill", .orange)
    case "error": return ("exclamationmark.triangle.fill", .vantageRed)
    default: return ("circle", .secondary)
    }
}

private func timeOnly(_ iso: String?) -> String {
    guard let d = parseISO(iso ?? "") else { return "" }
    return d.formatted(date: .omitted, time: .shortened)
}

private func dayTitle(_ day: String) -> String {
    let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd"; f.timeZone = TimeZone(identifier: "America/New_York")
    guard let d = f.date(from: day) else { return day }
    if Calendar.current.isDateInToday(d) { return "Today" }
    if Calendar.current.isDateInYesterday(d) { return "Yesterday" }
    return d.formatted(.dateTime.weekday(.wide).day().month(.abbreviated))
}

struct ActivityRow: View {
    let item: ACItem
    var body: some View {
        let ic = activityIcon(item.kind)
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: ic.0).font(.system(size: 18)).foregroundStyle(ic.1).frame(width: 24).padding(.top, 2)
            VStack(alignment: .leading, spacing: 3) {
                HStack(alignment: .firstTextBaseline) {
                    Text(item.title ?? "").font(.system(size: 15, weight: .semibold)).lineLimit(2)
                    Spacer(minLength: 6)
                    if let p = item.pnl, p != 0 {
                        Text(Fmt.money(p, signed: true)).font(.system(size: 15, weight: .bold, design: .rounded))
                            .foregroundStyle(Fmt.pnlColor(p))
                    } else if let l = item.locked, l > 0 {
                        Text("+\(Fmt.money(l)) locked").font(.system(size: 13, weight: .semibold)).foregroundStyle(Color.vantageGreen)
                    }
                }
                Text([timeOnly(item.at), item.who].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · "))
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                if let w = item.why, !w.isEmpty {
                    Text(w).font(.system(size: 13)).foregroundStyle(.tertiary).lineLimit(3)
                }
            }
        }
        .padding(.vertical, 6)
    }
}

/// Today: the latest day's real-money story (up to 6 lines) + "All activity".
struct ActivityFeed: View {
    @ObservedObject private var store = PagesStore.shared
    var body: some View {
        let day = store.activity?.days?.first
        VStack(alignment: .leading, spacing: 4) {
            if let day, let items = day.items, !items.isEmpty {
                HStack {
                    Text(dayTitle(day.day).uppercased()).font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                    Spacer()
                    Text(day.summary ?? "").font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
                }
                ForEach(items.prefix(6)) { it in
                    if let s = it.symbol, !s.isEmpty {
                        TickerLink(symbol: s) { ActivityRow(item: it) }
                    } else { ActivityRow(item: it) }
                    if it.id != items.prefix(6).last?.id { Divider().opacity(0.4) }
                }
            } else {
                Text(store.activity == nil ? "Loading…" : "No trades in the last week.")
                    .font(.system(size: 15)).foregroundStyle(.secondary)
            }
            NavigationLink { ActivityView() } label: {
                Text("All activity · last 7 days").font(.system(size: 14, weight: .semibold))
                    .frame(maxWidth: .infinity).padding(.vertical, 10)
                    .background(Color.white.opacity(0.06), in: Capsule())
            }
            .buttonStyle(.plain).padding(.top, 6)
        }
        .vCard()
        .task { await store.load() }
    }
}

struct ActivityView: View {
    @ObservedObject private var store = PagesStore.shared
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text(accountText("Every fill in your real accounts, stops the system raised, and orders Claude or IBKR stopped — ")
                     + "with who sent it and why.")
                    .font(.system(size: 13)).foregroundStyle(.secondary)
                ForEach(store.activity?.days ?? []) { d in
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(dayTitle(d.day)).font(.system(size: 20, weight: .bold))
                            Spacer()
                            if let r = d.realized, r != 0 {
                                Text(Fmt.money(r, signed: true)).font(.system(size: 16, weight: .bold, design: .rounded))
                                    .foregroundStyle(Fmt.pnlColor(r))
                            }
                        }
                        Text(d.summary ?? "").font(.system(size: 12)).foregroundStyle(.secondary)
                        ForEach(d.items ?? []) { it in
                            if let s = it.symbol, !s.isEmpty { TickerLink(symbol: s) { ActivityRow(item: it) } }
                            else { ActivityRow(item: it) }
                        }
                    }
                    .vCard()
                }
                if store.activity == nil { ProgressView().frame(maxWidth: .infinity) }
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Activity")
        .vantageRefresh { await store.load(force: true) }
        .task { await store.load() }
    }
}

// MARK: - Strategies

struct StrategiesView: View {
    @ObservedObject private var store = PagesStore.shared
    @ObservedObject private var controls = ControlsStore.shared
    @State private var confirm: STRow?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                Text("Everything that can put money to work, in one list. Switch one off and it stops opening new "
                     + accountText("real trades — what it already holds keeps its stops."))
                    .font(.system(size: 13)).foregroundStyle(.secondary)
                if let e = controls.lastError { Text(e).font(.system(size: 13)).foregroundStyle(Color.vantageRed) }
                ForEach(store.strategies?.groups ?? []) { g in
                    let rows = (store.strategies?.strategies ?? []).filter { $0.group == g.key }
                    if !rows.isEmpty {
                        VStack(alignment: .leading, spacing: 8) {
                            VSectionHeader(title: g.title, subtitle: g.what)
                            ForEach(rows) { r in row(r) }
                        }
                    }
                }
                if store.strategies == nil { ProgressView().frame(maxWidth: .infinity) }
                VSectionHeader(title: "Positions by kind")
                MoreList {
                    MoreRow(title: "Swing positions", icon: "chart.xyaxis.line") { SwingTradesView() }
                }
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Strategies")
        .vantageRefresh { await store.load(force: true); await controls.load(force: true) }
        .task { await store.load(); await controls.load() }
        .confirmationDialog(confirm.map { ($0.on ?? true) ? "Switch \($0.title) off?" : "Turn \($0.title) back on?" } ?? "",
                            isPresented: Binding(get: { confirm != nil }, set: { if !$0 { confirm = nil } }),
                            titleVisibility: .visible) {
            if let r = confirm {
                Button((r.on ?? true) ? "Switch off" : "Turn on", role: (r.on ?? true) ? .destructive : nil) {
                    Task { await controls.switchPart(r.key, on: !(r.on ?? true)); await store.load(force: true) }
                }
            }
        } message: {
            Text((confirm?.on ?? true) ? accountText("No new real trades from it. Its holdings keep their stops and exits.")
                                       : accountText("It can open new real trades again (within every limit)."))
        }
    }

    @ViewBuilder private func row(_ r: STRow) -> some View {
        let on = (r.on ?? true) && !(r.cut ?? false)
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(r.title).font(.system(size: 16, weight: .semibold)).foregroundStyle(on ? .primary : .secondary)
                    Text(r.what ?? "").font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 8)
                if r.switchable == true && !(r.cut ?? false) {
                    if controls.busy.contains(r.key) { ProgressView() }
                    else {
                        Toggle("", isOn: Binding(get: { r.on ?? true }, set: { _ in confirm = r })).labelsHidden()
                    }
                }
            }
            HStack(spacing: 6) {
                VPill(text: r.status ?? "", color: r.cut == true ? .vantageRed : (on ? .secondary : .orange))
                if let n = r.waiting, n > 0 { VPill(text: "\(n) waiting", color: .orange) }
                if let h = r.holding, !h.isEmpty { VPill(text: "holds \(h.count)") }
            }
            if let rr = r.real, (rr.closed ?? 0) + (rr.open ?? 0) > 0 {
                HStack(spacing: 14) {
                    stat(accountText("Real closed"), "\(rr.closed ?? 0)")
                    stat("Won", rr.winRate.map { String(format: "%.0f%%", $0 * 100) } ?? "—")
                    stat("Realized", Fmt.money(rr.pnl, signed: true), color: Fmt.pnlColor(rr.pnl))
                    if let o = rr.openPnl, o != 0 { stat("Open", Fmt.money(o, signed: true), color: Fmt.pnlColor(o)) }
                }
            } else if let p = r.paper, (p.closed ?? 0) > 0 {
                Text("Paper: \(p.closed ?? 0) closed · \(Fmt.money(p.pnl, signed: true)) · \(p.verdict ?? "")")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
            } else {
                Text(accountText("No real trades yet")).font(.system(size: 12)).foregroundStyle(.tertiary)
            }
            if let h = r.holding, !h.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(h, id: \.self) { s in
                            TickerLink(symbol: s) {
                                Text(s).font(.system(size: 12, weight: .semibold)).padding(.horizontal, 10).padding(.vertical, 5)
                                    .background(Color.white.opacity(0.07), in: Capsule())
                            }
                        }
                    }
                }
            }
            if let page = r.page, ["swing", "protection"].contains(page) {
                NavigationLink { strategyPage(page) } label: {
                    HStack { Text("Open its page"); Spacer(); Image(systemName: "chevron.right") }
                        .font(.system(size: 13, weight: .semibold)).foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
            }
        }
        .vCard(r.cut == true ? .vantageRed : nil)
    }

    private func stat(_ t: String, _ v: String, color: Color = .primary) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(t.uppercased()).font(.system(size: 9, weight: .bold)).foregroundStyle(.tertiary)
            Text(v).font(.system(size: 14, weight: .bold, design: .rounded)).foregroundStyle(color)
        }
    }
}

@ViewBuilder private func strategyPage(_ key: String) -> some View {
    if key == "protection" { ProtectionView() } else { SwingTradesView() }
}

// MARK: - Results chart

struct ResultsChartCard: View {
    @ObservedObject private var store = PagesStore.shared
    @State private var range = 0          // 0 all, 1 last 30 days, 2 last 7 days

    private var pts: [RCPoint] {
        let all = store.results?.points ?? []
        switch range {
        case 1: return Array(all.suffix(22))
        case 2: return Array(all.suffix(5))
        default: return all
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(accountText("YOU VS SPY · REAL MONEY")).font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                Spacer()
                Picker("", selection: $range) {
                    Text("All").tag(0); Text("30d").tag(1); Text("7d").tag(2)
                }
                .pickerStyle(.segmented).frame(width: 150)
            }
            if pts.count >= 2 {
                let rebased = rebase(pts)
                let last = rebased[rebased.count - 1]
                HStack(spacing: 14) {
                    legend("You + system", Fmt.money(last.total, signed: true), Fmt.pnlColor(last.total))
                    if let m = last.market { legend("SPY at your exposure", Fmt.money(m, signed: true), .gray) }
                    if let s = last.spy { legend("All of it in SPY", Fmt.money(s, signed: true), .gray, small: last.market != nil) }
                }
                Chart {
                    ForEach(rebased) { r in
                        LineMark(x: .value("Day", r.date), y: .value("$", r.total), series: .value("Line", "You + system"))
                            .foregroundStyle(Color.white).lineStyle(StrokeStyle(lineWidth: 2.5))
                    }
                    ForEach(rebased.filter { $0.spy != nil }) { r in
                        LineMark(x: .value("Day", r.date), y: .value("$", r.spy ?? 0), series: .value("Line", "SPY"))
                            .foregroundStyle(Color.gray).lineStyle(StrokeStyle(lineWidth: 1.5, dash: [4, 3]))
                    }
                    ForEach(rebased.filter { $0.market != nil }) { r in
                        LineMark(x: .value("Day", r.date), y: .value("$", r.market ?? 0), series: .value("Line", "Market"))
                            .foregroundStyle(Color.gray.opacity(0.9)).lineStyle(StrokeStyle(lineWidth: 2, dash: [1, 3]))
                    }
                    RuleMark(y: .value("zero", 0)).foregroundStyle(Color.white.opacity(0.15))
                }
                .chartLegend(.hidden)
                .frame(height: 170)
                HStack(spacing: 14) {
                    legend("System", Fmt.money(last.system, signed: true), Fmt.pnlColor(last.system), small: true)
                    legend("Your own trades", Fmt.money(last.yours, signed: true), Fmt.pnlColor(last.yours), small: true)
                }
                if let m = last.market {
                    let trading = last.total - m
                    VStack(alignment: .leading, spacing: 6) {
                        Text("MARKET OR TRADING?").font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
                        HStack(spacing: 18) {
                            legend("The market did", Fmt.money(m, signed: true), Fmt.pnlColor(m), small: true)
                            legend("Your trading did", Fmt.money(trading, signed: true), Fmt.pnlColor(trading), small: true)
                        }
                        Text(trading < 0
                             ? "SPY moving what you held would have made \(Fmt.money(m, signed: true)). The other \(Fmt.money(trading, signed: true)) came from picks, timing, option decay and fees."
                             : "SPY moving what you held would have made \(Fmt.money(m, signed: true)). Your picks and timing added \(Fmt.money(trading, signed: true)) on top.")
                            .font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    }
                    .padding(10).frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color.white.opacity(0.04), in: RoundedRectangle(cornerRadius: 10))
                }
                if range == 0, let l = store.results?.line { Text(l).font(.system(size: 12)).foregroundStyle(.secondary) }
                Text(store.results?.exposure?.method ?? "Realized P&L of closed trades, open P&L added on the last day. SPY line = the account's money in SPY over the same days.")
                    .font(.system(size: 11)).foregroundStyle(.tertiary).fixedSize(horizontal: false, vertical: true)
            } else {
                Text(store.results == nil ? "Loading…" : "Not enough days yet.").font(.system(size: 14)).foregroundStyle(.secondary)
            }
        }
        .vCard()
        .task { await store.load() }
    }

    struct Pt: Identifiable { let id: String; let date: Date; let total: Double; let system: Double; let yours: Double; let spy: Double?
        let market: Double? }

    /// Lines start at 0 on the first day shown, so 30d / 7d read as "since then".
    private func rebase(_ pts: [RCPoint]) -> [Pt] {
        let b = pts[0]
        return pts.map { p in
            Pt(id: p.d, date: dayDate(p.d), total: (p.total ?? 0) - (b.total ?? 0), system: (p.system ?? 0) - (b.system ?? 0),
               yours: (p.yours ?? 0) - (b.yours ?? 0), spy: p.spy.map { $0 - (b.spy ?? 0) },
               market: p.market.map { $0 - (b.market ?? 0) })
        }
    }

    private func dayDate(_ s: String) -> Date {
        let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd"
        return f.date(from: s) ?? Date()
    }

    private func legend(_ t: String, _ v: String, _ c: Color, small: Bool = false) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(t.uppercased()).font(.system(size: 9, weight: .bold)).foregroundStyle(.secondary)
            Text(v).font(.system(size: small ? 14 : 20, weight: .bold, design: .rounded)).foregroundStyle(c)
        }
    }
}

// MARK: - Chat about a ticker

struct OpenChatAboutButton: View {
    let symbol: String
    @State private var open = false
    var body: some View {
        Button { open = true } label: {
            Label("Chat with Claude about \(symbol)", systemImage: "bubble.left.and.text.bubble.right")
                .font(.system(size: 14, weight: .semibold))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(12).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 10))
        }
        .buttonStyle(.plain)
        #if os(iOS)
        .fullScreenCover(isPresented: $open) { NavigationStack { ClaudeChatView(prefill: "About \(symbol): ") } }
        #else
        .sheet(isPresented: $open) { NavigationStack { ClaudeChatView(prefill: "About \(symbol): ") }.frame(minWidth: 620, minHeight: 720) }
        #endif
    }
}
