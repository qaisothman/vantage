//
//  IdeasViews.swift
//  Vantage
//
//  The Ideas tab: the plans Claude's desk wrote (server doc 'swing_plans', ibkr_bridge/swingdesk.py) and a page for each.
//  A plan buys shares. It becomes an order after its entry triggers, and the order waits for the owner's tap in Orders.
//

import SwiftUI
import Combine
import Supabase

// MARK: - Model

struct SwingPlan: Decodable, Identifiable {
    struct Check: Decodable, Hashable { let t: String?; let ok: Bool? }
    struct Entry: Decodable { let kind: String?; let level: Double?; let until: String? }
    struct WrongIf: Decodable { let level: Double? }
    struct Fill: Decodable { let at: String?; let qty: Double?; let price: Double? }
    struct DeskNote: Decodable { let at: String?; let action: String?; let why: String? }

    let id: String
    let symbol: String
    let side: String?
    let grade: String?
    let status: String
    let why: String?
    let confirmations: [Check]?
    let entry: Entry?
    let wrongIf: WrongIf?
    let risks: String?
    let createdAt: String?
    let order: String?
    let worstUsd: Double?
    let fill: Fill?
    let stopNow: Double?
    let note: String?
    let deskNote: DeskNote?
    let warn: String?

    var isDone: Bool { ["closed", "cancelled", "expired", "no_order"].contains(status) }

    var statusLabel: String {
        switch status {
        case "armed": return "WAITING FOR ITS PRICE"
        case "proposing": return "TRIGGERED"
        case "ordered": return "IN ORDERS"
        case "working": return "AT THE BROKER"
        case "open": return "BOUGHT"
        case "no_order": return "NO ORDER"
        default: return status.uppercased()
        }
    }
    var statusColor: Color {
        switch status {
        case "ordered": return .orange
        case "open": return .vantageGreen
        default: return .secondary
        }
    }

    /// "Buys now, near 512.40, until 9 Jan".
    @MainActor var entryLine: String? {
        guard let e = entry else { return nil }
        let price = e.level.map(Fmt.price) ?? "—"
        var s: String
        switch e.kind {
        case "now": s = "Buys now, near \(price)"
        default: s = "Buys at \(price)"
        }
        if let u = e.until, let day = ideaDay(u) { s += ", until \(day)" }
        return s
    }
}

private func ideaDay(_ s: String) -> String? {
    let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd"; f.locale = Locale(identifier: "en_US_POSIX")
    return f.date(from: String(s.prefix(10)))?.formatted(.dateTime.day().month(.abbreviated))
}

struct BDSwingPlans: Decodable {
    struct Watch: Decodable, Identifiable { var id: String { symbol }; let symbol: String; let why: String? }
    struct Grade: Decodable { let n: Int?; let won: Int?; let avgR: Double? }

    let at: String?
    let market: String?
    let watch: [Watch]
    let plans: [SwingPlan]
    let record: [String: Grade]
    let rule: String?

    private struct Lenient<T: Decodable>: Decodable {
        let value: T?
        init(from d: Decoder) throws { value = try? T(from: d) }
    }
    private enum K: String, CodingKey { case at, market, watch, plans, record, rule }

    /// One odd plan never hides the others.
    init(from d: Decoder) throws {
        let c = try d.container(keyedBy: K.self)
        at = try? c.decodeIfPresent(String.self, forKey: .at)
        market = try? c.decodeIfPresent(String.self, forKey: .market)
        watch = ((try? c.decodeIfPresent([Lenient<Watch>].self, forKey: .watch)) ?? nil)?.compactMap(\.value) ?? []
        plans = ((try? c.decodeIfPresent([Lenient<SwingPlan>].self, forKey: .plans)) ?? nil)?.compactMap(\.value) ?? []
        record = ((try? c.decodeIfPresent([String: Grade].self, forKey: .record)) ?? nil) ?? [:]
        rule = try? c.decodeIfPresent(String.self, forKey: .rule)
    }
}

// MARK: - Store

@MainActor
final class SwingPlansStore: ObservableObject {
    static let shared = SwingPlansStore()
    @Published private(set) var doc: BDSwingPlans?
    @Published private(set) var loaded = false
    /// Plans already shown to the owner (id|status). A plan with a new status counts as new.
    @Published private(set) var seen: Set<String>
    private struct Row: Decodable { let doc: BDSwingPlans }
    private static let seenKey = "vantage.plansSeen"
    private var stamp: String?

    init() {
        seen = Set(UserDefaults.standard.stringArray(forKey: Self.seenKey) ?? [])
    }

    /// Downloaded only when the server published a new one (a tiny `updated_at` read first).
    func load() async {
        let s = await DocStamp.latest("swing_plans")
        if s != nil, s == stamp, doc != nil { if !loaded { loaded = true }; return }
        let r: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc").eq("kind", value: "swing_plans").limit(1).execute().value
        if r != nil { stamp = s }
        if let d = r?.first?.doc {
            doc = d
            if UserDefaults.standard.stringArray(forKey: Self.seenKey) == nil { markSeen() }   // first launch: no flood
        }
        if !loaded { loaded = true }
    }

    var plans: [SwingPlan] { doc?.plans ?? [] }
    func plan(_ symbol: String) -> SwingPlan? { plans.first { $0.symbol.uppercased() == symbol && !$0.isDone } }

    func key(_ p: SwingPlan) -> String { "\(p.id)|\(p.status)" }
    var newItems: [SwingPlan] { plans.filter { !$0.isDone && !seen.contains(key($0)) } }

    func markSeen() {
        let ks = Set(plans.map(key))
        guard !ks.isSubset(of: seen) else { return }        // nothing new -> no redraw
        seen.formUnion(ks)
        UserDefaults.standard.set(Array(seen.suffix(3000)), forKey: Self.seenKey)
    }
}

// MARK: - Ideas tab

struct IdeasView: View {
    @ObservedObject private var store = SwingPlansStore.shared
    @State private var fresh: Set<String> = []        // new on this visit (NEW pills stay while you look)
    private let timer = Timer.publish(every: 120, on: .main, in: .common).autoconnect()

    var body: some View {
        let current = store.plans.filter { !$0.isDone }
        let done = store.plans.filter(\.isDone)
        TabPage(title: "Ideas", kicker: "Claude's plans") {
            CheckTradeCard()
            if let m = store.doc?.market, !m.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text("THE MARKET, BY CLAUDE").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                    Text(m).font(.system(size: 15)).fixedSize(horizontal: false, vertical: true)
                    if let a = store.doc?.at { Text(shortStamp(a)).font(.system(size: 12)).foregroundStyle(.tertiary) }
                }
                .vCard()
            }

            VSectionHeader(title: "Plans", subtitle: "A plan becomes an order after its entry triggers. You approve it in Orders.")
            if store.doc == nil {
                if store.loaded { BDEmpty(text: "No plans yet. Claude's desk writes them on the server.") }
                else { ProgressView().frame(maxWidth: .infinity).padding(30) }
            } else if current.isEmpty {
                BDEmpty(text: "No plan right now.")
            }
            ForEach(current) { PlanCard(plan: $0, isNew: fresh.contains(store.key($0))) }
            ScanNowButton()

            if let w = store.doc?.watch, !w.isEmpty {
                VSectionHeader(title: "Watching", subtitle: "Not a plan yet")
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(w) { x in
                        TickerLink(symbol: x.symbol) {
                            HStack(alignment: .firstTextBaseline, spacing: 10) {
                                Text(x.symbol).font(.system(size: 15, weight: .bold, design: .monospaced)).frame(width: 64, alignment: .leading)
                                Text(x.why ?? "").font(.system(size: 14)).foregroundStyle(.secondary)
                                    .frame(maxWidth: .infinity, alignment: .leading).fixedSize(horizontal: false, vertical: true)
                            }
                        }
                    }
                }
                .vCard()
            }

            if !done.isEmpty {
                FoldSection("Finished plans", key: "ideas.finished", startOpen: false) {
                    ForEach(done.prefix(20)) { PlanCard(plan: $0) }
                }
            }
            recordCard

            VSectionHeader(title: "Look up a name")
            TileGrid {
                FeatureTile(title: "Watch lists", icon: "list.bullet.rectangle.fill", caption: "Sectors, indexes, funds") { ListsView() }
                FeatureTile(title: "All chart reads", icon: "chart.bar.doc.horizontal.fill",
                            caption: "Every ticker's technical read") { AnalysisListView() }
            }
        }
        .vantageRefresh { await refresh() }
        .task { await refresh() }
        .onReceive(timer) { _ in Task { await refresh() } }
    }

    @ViewBuilder private var recordCard: some View {
        let grades = ["A", "B", "C"].compactMap { g in store.doc?.record[g].map { (g, $0) } }.filter { ($0.1.n ?? 0) > 0 }
        if !grades.isEmpty || store.doc?.rule != nil {
            VStack(alignment: .leading, spacing: 8) {
                Text("RECORD AND RULE").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                ForEach(grades, id: \.0) { g, r in
                    HStack {
                        Text("Grade \(g)").font(.system(size: 14, weight: .semibold))
                        Spacer()
                        Text("\(r.won ?? 0) of \(r.n ?? 0) won" + (r.avgR.map { String(format: " · average %+.2f × the risk", $0) } ?? ""))
                            .font(.system(size: 14)).foregroundStyle(.secondary)
                    }
                }
                if grades.isEmpty { Text("No finished plan yet.").font(.system(size: 14)).foregroundStyle(.secondary) }
                if let r = store.doc?.rule {
                    Text(r).font(.system(size: 12)).foregroundStyle(.tertiary).fixedSize(horizontal: false, vertical: true)
                }
            }
            .vCard()
        }
    }

    /// Load, remember what's new for this visit, then count it as seen (clears the tab badge).
    private func refresh() async {
        await store.load()
        fresh.formUnion(store.newItems.map(store.key))
        store.markSeen()
    }
}

struct PlanCard: View {
    let plan: SwingPlan
    var isNew = false

    var body: some View {
        NavigationLink { PlanDetailView(plan: plan) } label: {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 6) {
                    Text(plan.symbol).font(.system(size: 19, weight: .heavy, design: .monospaced))
                    if let g = plan.grade { VPill(text: "GRADE \(g)") }
                    if isNew { VPill(text: "NEW", color: .orange, filled: true) }
                    Spacer(minLength: 4)
                    VPill(text: plan.statusLabel, color: plan.statusColor)
                }
                if let e = plan.entryLine { Text(e).font(.system(size: 14, weight: .semibold)).multilineTextAlignment(.leading) }
                if let w = plan.why {
                    Text(w).font(.system(size: 14)).foregroundStyle(.secondary).lineLimit(2).multilineTextAlignment(.leading)
                }
            }
            .vCard(isNew ? .orange : nil, padding: 14)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("idea.\(plan.symbol)")
    }
}

/// Runs Claude's desk over the whole list now (request kind 'scan').
private struct ScanNowButton: View {
    @State private var scanning = false
    @State private var answer: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            VSecondaryButton(title: scanning ? "Looking for plans…" : "Look for plans now", icon: "arrow.clockwise") {
                guard !scanning else { return }
                Task { await scan() }
            }
            .disabled(scanning)
            if scanning {
                Text("Claude is reading the market. This takes 2 to 4 minutes.").font(.system(size: 12)).foregroundStyle(.secondary)
            } else if let a = answer {
                Text(a).font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func scan() async {
        scanning = true
        let r = await BridgeAsk.run(kind: "scan", symbol: "SCAN", note: "", timeout: 360)
        scanning = false
        answer = r.ok || !r.message.hasPrefix("The server didn't answer")
            ? r.message.replacingOccurrences(of: "Couldn't read SCAN: ", with: "")
            : "Still looking. New plans ring you when they are ready."
        await SwingPlansStore.shared.load()
    }
}

// MARK: - One plan

struct PlanDetailView: View {
    let plan: SwingPlan
    @ObservedObject private var store = SwingPlansStore.shared
    /// The newest version of this plan while the page is open.
    private var p: SwingPlan { store.plans.first { $0.id == plan.id } ?? plan }

    var body: some View {
        SimplePage(title: p.symbol) {
            summary
            levels
            if let c = p.confirmations, !c.isEmpty { checks(c) }
            if let r = p.risks, !r.isEmpty { text("RISKS", r) }
            if p.order != nil || p.fill != nil { orderCard }
            if let d = p.deskNote, let w = d.why, !w.isEmpty {
                text("CLAUDE'S LAST NOTE" + (d.at.map { " · " + shortStamp($0).uppercased() } ?? ""), w)
            }
            if let n = p.note, !n.isEmpty, n != p.warn { text("NOTE", n) }
            HStack(spacing: 10) {
                NavigationLink { CheckTradeView(prefill: p.symbol) } label: { action("Check a trade", "checkmark.shield") }
                NavigationLink { SymbolHubView(symbol: p.symbol) } label: { action("\(p.symbol) page", "chart.xyaxis.line") }
            }
            .buttonStyle(.plain)
        }
        .vantageRefresh { await store.load() }
    }

    private var summary: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 6) {
                if let s = p.side { VPill(text: s.uppercased()) }
                if let g = p.grade { VPill(text: "GRADE \(g)") }
                VPill(text: p.statusLabel, color: p.statusColor)
            }
            if let w = p.why { Text(w).font(.system(size: 15)).fixedSize(horizontal: false, vertical: true) }
            if let w = p.warn, !w.isEmpty {
                Label(w, systemImage: "exclamationmark.triangle.fill").font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
            }
            if let c = p.createdAt { Text("Written \(shortStamp(c))").font(.system(size: 12)).foregroundStyle(.tertiary) }
        }
        .vCard()
    }

    private var levels: some View {
        VStack(alignment: .leading, spacing: 10) {
            if let e = p.entryLine { row("Entry", e) }
            if let l = p.wrongIf?.level { row("Exit: a daily close under", Fmt.price(l)) }
            if let s = p.stopNow { row("Stop now", Fmt.price(s)) }
            if let w = p.worstUsd, w > 0 { row("Worst case", Fmt.money(w)) }
        }
        .vCard()
    }

    private func checks(_ c: [SwingPlan.Check]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            head("CHECKS")
            ForEach(c, id: \.self) { x in
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Image(systemName: x.ok == true ? "checkmark" : x.ok == false ? "xmark" : "questionmark")
                        .font(.system(size: 12, weight: .bold)).frame(width: 16)
                        .foregroundStyle(x.ok == true ? Color.vantageGreen : x.ok == false ? Color.vantageRed : .secondary)
                    Text(x.t ?? "").font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .vCard()
    }

    private var orderCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            head("ORDER")
            if let o = p.order { row("Order", o) }
            if let f = p.fill, let q = f.qty, let price = f.price {
                row("Bought", "\(Fmt.strike(q)) at \(Fmt.price(price))" + (f.at.map { " · " + shortStamp($0) } ?? ""))
            }
            if p.status == "ordered" {
                VPrimaryButton(title: "Review it in Orders", icon: "hand.tap.fill") { vOpenTab(1) }
            }
        }
        .vCard()
    }

    private func head(_ t: String) -> some View { Text(t).font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary) }

    private func text(_ title: String, _ body: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            head(title)
            Text(body).font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
        }
        .vCard()
    }

    private func row(_ label: String, _ value: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 12) {
            Text(label).font(.system(size: 14)).foregroundStyle(.secondary)
            Spacer(minLength: 8)
            Text(value).font(.system(size: 14, weight: .semibold)).multilineTextAlignment(.trailing)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private func action(_ t: String, _ icon: String) -> some View {
        Label(t, systemImage: icon).font(.system(size: 14, weight: .bold))
            .frame(maxWidth: .infinity, minHeight: 44).background(Color.white.opacity(0.10), in: Capsule())
    }
}
