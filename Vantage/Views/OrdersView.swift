//
//  OrdersView.swift
//  Vantage
//
//  Phone approval for the IBKR bridge. The server mirrors its proposals here.
//  Approving records your decision; the server then re-runs every risk check
//  against fresh account data before it sends the order. Past the 16:00 ET close
//  the approval lapses and nothing is sent.
//

import SwiftUI
import Supabase
import Combine

struct OrdersView: View {
    @State private var rows: [BridgeProposal] = []
    @State private var loading = false
    @State private var loaded = false
    @State private var errorText: String?
    @State private var confirming: BridgeProposal?
    @State private var confirmQty: Int?           // smaller size picked on the card (nil = as proposed)
    @State private var confirmLimit: Double?      // another limit price typed on the card (nil = as proposed)
    @State private var working: String?          // id being decided
    @State private var reviews: [String: BridgeReview] = [:]
    @State private var propStamp: String?
    @State private var reviewStamp: String?
    @State private var lastFullLoad = Date.distantPast
    @State private var showAll = false
    @State private var showPassed = false
    @State private var side = UserDefaults.standard.string(forKey: "vantage.book") == "paper" ? "paper" : "real"

    private let client = SupabaseConfig.client
    private let timer = Timer.publish(every: vantageSimulation ? 3 : 15, on: .main, in: .common).autoconnect()

    private var shown: [BridgeProposal] { rows.filter { $0.isLive == (side == "real") } }
    private var needsYou: [BridgeProposal] { shown.filter { $0.isActionable } }
    private var waitingForMac: [BridgeProposal] { shown.filter { $0.status == "proposed" && $0.decision != nil } }
    private var recentAll: [BridgeProposal] {
        shown.filter { !$0.isActionable && !($0.status == "proposed" && $0.decision != nil) && !isWorking($0) && !isRestingStop($0) }
    }
    /// Live orders resting at IBKR right now (not protective stops) — each can be cancelled from here.
    private func isWorking(_ p: BridgeProposal) -> Bool {
        p.isLive && (p.status == "submitted" || p.status == "approved") && !isRestingStop(p)
    }
    /// Resting protective stops live on the Protection screen (every holding + its stop), not in Orders,
    /// so they don't fill the "Working" list.
    private func isRestingStop(_ p: BridgeProposal) -> Bool {
        ["stock_stop", "server_stop"].contains(p.type) && (p.status == "submitted" || p.status == "approved")
    }
    private var workingOrders: [BridgeProposal] { shown.filter(isWorking) }

    private var workingList: some View {
        VStack(alignment: .leading, spacing: 8) {
            BDSectionTitle(text: "Working at IBKR · \(workingOrders.count)")
            Text("Buys and sells resting at IBKR. Protective stops are on Me → Protection.")
                .font(.system(size: 12)).foregroundStyle(.secondary)
            ForEach(workingOrders) { p in
                VStack(alignment: .leading, spacing: 6) {
                    HStack(alignment: .firstTextBaseline) {
                        TickerLink(symbol: p.symbol) {
                            Text(p.symbol).font(.system(size: 17, weight: .bold, design: .monospaced))
                        }
                        Text(p.kindLabel).font(.system(size: 12)).foregroundStyle(.secondary)
                        Spacer()
                        if let d = p.createdAt { Text(d, format: .dateTime.weekday().hour().minute()).font(.system(size: 11)).foregroundStyle(.tertiary) }
                    }
                    Text(p.plainLine).font(.system(size: 14, design: .rounded))
                        .foregroundStyle(.secondary).lineLimit(2)
                    if !["stock_stop", "server_stop"].contains(p.type) {
                        AskClaudePill(label: "Cancel it", icon: "xmark", symbol: p.symbol,
                                      note: "Cancel my working order \(p.id) (\(p.displayLines.first ?? p.symbol)) — my word.")
                    }
                }
                .vCard(nil, padding: 14)
            }
        }
    }
    /// Ideas the SYSTEM dropped (rejected / expired / withdrawn without the owner's tap) aren't news —
    /// Recent shows what happened (filled, working, errors, the owner's own decisions); the rest folds into one line.
    private func systemPassed(_ p: BridgeProposal) -> Bool {
        p.decision == nil && ["rejected", "expired", "cancelled"].contains(p.status)
    }
    private var passed: [BridgeProposal] { recentAll.filter(systemPassed) }
    private var recent: [BridgeProposal] { showPassed ? recentAll : recentAll.filter { !systemPassed($0) } }
    /// Needs-you orders grouped by trade type (Protect, Exit, Swing ...), then by symbol.
    private struct KindGroup { let kind: String; let items: [BridgeProposal] }
    private struct SymbolGroup { let symbol: String; let items: [BridgeProposal] }
    private static let kindOrder = ["Protect", "Hedge", "Exit", "Long-term", "Income", "Swing", "Option", "Other"]
    private var kindGroups: [KindGroup] {
        let by = Dictionary(grouping: needsYou) { $0.tradeKind ?? "Other" }
        return by.keys.sorted { (Self.kindOrder.firstIndex(of: $0) ?? 99) < (Self.kindOrder.firstIndex(of: $1) ?? 99) }
            .map { KindGroup(kind: $0, items: by[$0] ?? []) }
    }
    private func symbolGroups(_ ps: [BridgeProposal]) -> [SymbolGroup] {
        var order: [String] = []
        var by: [String: [BridgeProposal]] = [:]
        for p in ps {
            if by[p.symbol] == nil { order.append(p.symbol) }
            by[p.symbol, default: []].append(p)
        }
        return order.map { SymbolGroup(symbol: $0, items: (by[$0] ?? []).sorted { ($0.limit ?? 0) > ($1.limit ?? 0) }) }
    }
    private func pending(_ live: Bool) -> Int { rows.filter { $0.isLive == live && $0.isActionable }.count }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Picker("", selection: $side) {
                    Text(pending(true) > 0 ? accountText("Real · \(pending(true))") : accountText("Real")).tag("real")
                    Text("Paper").tag("paper")
                }
                .pickerStyle(.segmented)
                header
                if !loaded {
                    ProgressView().frame(maxWidth: .infinity).padding(.vertical, 40)
                } else {
                    if side == "paper" { paperSummary }
                    if !waitingForMac.isEmpty {
                        BDSectionTitle(text: "Approved · sending")
                        ForEach(waitingForMac) { WaitingRow(p: $0) }
                    }
                    if side == "real" || !needsYou.isEmpty {
                        BDSectionTitle(text: needsYou.isEmpty ? "Needs you" : "Needs you · \(needsYou.count)")
                    }
                    if needsYou.isEmpty && side == "real" {
                        BDEmpty(text: shown.isEmpty ? accountText("No real orders yet. Claude's plans arrive here on trading days.")
                                                    : "All caught up.")
                    }
                    ForEach(kindGroups, id: \.kind) { g in
                        HStack(spacing: 6) {
                            Text(g.kind.uppercased()).font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                            Text("· \(g.items.count)").font(.system(size: 12, weight: .semibold)).foregroundStyle(.tertiary)
                            Rectangle().fill(Color.white.opacity(0.08)).frame(height: 1)
                        }
                        .padding(.top, 6)
                        ForEach(symbolGroups(g.items), id: \.symbol) { sg in
                            if sg.items.count > 1 {
                                Text("\(sg.symbol) · \(sg.items.count) orders")
                                    .font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary).padding(.leading, 2)
                            }
                            ForEach(sg.items) { p in
                                ProposalCard(p: p, review: reviews[p.id], busy: working == p.id,
                                             onApprove: { q, l in confirmQty = q; confirmLimit = l; confirming = p },
                                             onReject: { Task { await decide(p, "reject") } })
                            }
                        }
                    }
                    if side == "real" && !workingOrders.isEmpty { workingList }
                    if !recentAll.isEmpty { recentList }
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Orders")
        .vantageRefresh { await load(force: true) }
        .task { await load() }
        .onReceive(timer) { _ in Task { await load() } }
        .confirmationDialog(vantageSimulation ? "Send this order to the simulated IBKR?" : confirming?.isLive == true ? "Send a REAL-MONEY order to IBKR?" : "Send to the IBKR paper account?",
                            isPresented: Binding(
            get: { confirming != nil }, set: { if !$0 { confirming = nil } }),
            titleVisibility: .visible, presenting: confirming) { p in
            Button(confirmQty.map { "Approve \($0) & send" } ?? "Approve & send") {
                let q = confirmQty, l = confirmLimit
                Task { await decide(p, "approve", qty: q, limit: l) }
            }
            Button("Cancel", role: .cancel) {}
        } message: { p in
            Text(confirmMessage(p))
        }
        .alert("Couldn't record that", isPresented: Binding(get: { errorText != nil }, set: { if !$0 { errorText = nil } })) {
            Button("OK", role: .cancel) {}
        } message: { Text(errorText ?? "") }
    }

    private var header: some View {
        HStack(spacing: 8) {
            Image(systemName: "checkmark.shield").font(.system(size: 12)).foregroundStyle(.secondary)
            Text(side == "real" ? accountText("Real money · only the orders under Needs you wait for your tap — Claude-approved ones go out on their own")
                                : "Paper money · orders are placed on their own, nothing needs you")
                .font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(2)
            Spacer(minLength: 0)
            if loading && loaded { ProgressView().controlSize(.small) }
        }
    }

    /// Paper: what was placed today (it never waits for a tap).
    private var paperSummary: some View {
        let today = shown.filter { Calendar.current.isDateInToday($0.createdAt ?? .distantPast) }
        let filled = today.filter { $0.status == "filled" }.count
        let open = today.filter { ["submitted", "approved"].contains($0.status) }.count
        let refused = today.filter { ["rejected", "error"].contains($0.status) }.count
        return VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                BDStat(label: "Ideas today", value: "\(today.count)")
                BDStat(label: "Filled", value: "\(filled)", color: .vantageGreen)
                BDStat(label: "Working", value: "\(open)")
                BDStat(label: "Refused", value: "\(refused)", color: refused > 0 ? .orange : .primary)
            }
        }
        .padding(12).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 12))
    }

    /// Recent orders grouped by day, newest first; capped until "Show more".
    private var recentList: some View {
        let shown = showAll ? recent : Array(recent.prefix(30))
        let cal = Calendar.current
        let byDay = Dictionary(grouping: shown) { cal.startOfDay(for: $0.createdAt ?? .distantPast) }
        let days = byDay.keys.sorted(by: >)
        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                BDSectionTitle(text: "Recent")
                Spacer()
                if !passed.isEmpty {
                    Button(showPassed ? "Hide skipped ideas" : "\(passed.count) ideas skipped by the system") { showPassed.toggle() }
                        .font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                }
            }
            ForEach(days, id: \.self) { d in
                VStack(alignment: .leading, spacing: 0) {
                    Text(dayLabel(d)).font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                        .padding(.horizontal, 12).padding(.top, 10).padding(.bottom, 4)
                    let items = byDay[d] ?? []
                    ForEach(items) { p in
                        HistoryRow(p: p)
                        if p.id != items.last?.id { Divider().overlay(Color.vantageBorder).padding(.leading, 12) }
                    }
                }
                .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 12))
            }
            if recent.count > 30 {
                Button(showAll ? "Show less" : "Show \(recent.count - 30) more") { showAll.toggle() }
                    .font(.system(size: 12, weight: .semibold)).frame(maxWidth: .infinity).padding(.vertical, 6)
            }
        }
    }

    private func dayLabel(_ d: Date) -> String {
        if d == .distantPast { return "EARLIER" }
        if Calendar.current.isDateInToday(d) { return "TODAY" }
        if Calendar.current.isDateInYesterday(d) { return "YESTERDAY" }
        return d.formatted(.dateTime.weekday(.abbreviated).day().month(.abbreviated)).uppercased()
    }

    /// Two ~100-byte "changed?" reads first; the lists come down only when something changed,
    /// on a pull, or every 5 min. Reviews are limited to the shown proposals' dates.
    private func load(force: Bool = false) async {
        defer { loaded = true }
        let stamp = await ProposalsStamp.latest()
        if force || rows.isEmpty || stamp == nil || stamp != propStamp || Date().timeIntervalSince(lastFullLoad) > 300 {
            loading = true
            if let r: [BridgeProposal] = try? await client.from("bridge_proposals")
                .select().order("created_at", ascending: false).limit(250).execute().value {
                rows = r; propStamp = stamp; lastFullLoad = Date()
            }                                      // keep the last good list on transient errors
            loading = false
        }
        await loadReviews(force: force)
    }

    private struct ReviewStamp: Decodable { let reviewed_at: String? }

    private func loadReviews(force: Bool) async {
        let s: [ReviewStamp]? = try? await client.from("bridge_reviews")
            .select("reviewed_at").order("reviewed_at", ascending: false).limit(1).execute().value
        let latest = s?.first?.reviewed_at
        guard force || latest == nil || latest != reviewStamp else { return }
        var q = client.from("bridge_reviews").select("proposal_id,verdict,note")
        if let oldest = rows.compactMap(\.createdAt).min() {
            q = q.gte("reviewed_at", value: ISOParsers.frac.string(from: oldest.addingTimeInterval(-60)))
        }
        if let rv: [BridgeReview] = try? await q.execute().value {
            reviews = Dictionary(rv.map { ($0.proposalId, $0) }, uniquingKeysWith: { a, _ in a })
            reviewStamp = latest
        }
    }

    private struct DecideParams: Encodable {
        let p_id: String
        let p_decision: String
        let p_qty: Int?
        let p_limit: Double?
        let p_version: String?       // the exact order on this screen: if it changed meanwhile, nothing is sent
    }

    private func confirmMessage(_ p: BridgeProposal) -> String {
        var parts: [String] = []
        if let q = confirmQty { parts.append("Size changed: \(q) instead of \(p.qty ?? 0)") }
        if let l = confirmLimit { parts.append(String(format: "Price changed: %.2f instead of %.2f", l, p.limit ?? 0)) }
        var s = parts.joined(separator: "\n")
        if !s.isEmpty { s += "\n\n" }
        s += p.displayLines.joined(separator: "\n")
        s += "\n\nRisk limits are re-checked on fresh account data before it's sent. Limits come from the last close — check the live quote."
        return s
    }

    private func decide(_ p: BridgeProposal, _ decision: String, qty: Int? = nil, limit: Double? = nil) async {
        working = p.id
        defer { working = nil; confirmQty = nil; confirmLimit = nil }
        do {
            let q = (qty != nil && qty! >= 1 && qty! != (p.qty ?? 0)) ? qty : nil
            let l = (limit != nil && abs(limit! - (p.limit ?? 0)) >= 0.005) ? limit : nil
            try await client.rpc("decide_proposal", params: DecideParams(p_id: p.id, p_decision: decision, p_qty: q,
                                                                        p_limit: l, p_version: p.version)).execute()
        } catch {
            errorText = (error as? PostgrestError)?.message ?? error.localizedDescription
        }
        await load(force: true)                                    // refused: the order as it is now
        await WaitingOrdersStore.shared.load(force: true)          // Today card + Orders badge at once
    }
}

// MARK: - Cards

private struct AccountChip: View {
    let live: Bool
    var body: some View {
        BDBadge(text: live ? accountText("REAL") : "PAPER", color: live && !vantageSimulation ? .vantageRed : .secondary)
    }
}

private struct QuickSize: Identifiable, Hashable {
    var id: Int { qty }
    let label: String
    let qty: Int
}

private struct ProposalCard: View {
    let p: BridgeProposal
    var review: BridgeReview? = nil
    let busy: Bool
    let onApprove: (Int?, Double?) -> Void
    let onReject: () -> Void
    @State private var size: Int?                 // nil = the proposed quantity
    @State private var qtyText = ""               // typed quantity ("" = as proposed)
    @State private var priceText = ""             // edited limit price ("" = as proposed)
    @FocusState private var priceFocused: Bool
    @FocusState private var qtyFocused: Bool
    private var editedLimit: Double? {
        let t = priceText.replacingOccurrences(of: ",", with: ".").trimmingCharacters(in: .whitespaces)
        guard let v = Double(t), v > 0, let l = p.limit, abs(v - l) >= 0.005 else { return nil }
        return v
    }

    @State private var details = false

    private var verdictWord: String? {
        guard let rv = review else { return nil }
        switch rv.verdict {
        case "ok": return "Claude: take it"
        case "skip": return "Claude: skip"
        case "fix": return "Claude: fixed it"
        default: return "Claude: check"
        }
    }
    private var verdictColor: Color {
        switch review?.verdict { case "ok": return .vantageGreen; case "skip": return .vantageRed; default: return .orange }
    }
    private func scoreColor(_ v: Int) -> Color { v >= 75 ? .vantageGreen : v >= 50 ? .orange : .vantageRed }

    /// The decision first — what, Claude's call, the three numbers, Approve / Skip.
    /// Everything else (order lines, score reasons, rationale, size + price editing) folds under Details.
    var body: some View {
        let full = p.qty ?? 0
        let n = size ?? full
        let isStock = p.type.hasPrefix("stock")
        let mult = isStock ? 1.0 : 100.0
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top, spacing: 12) {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 8) {
                        TickerLink(symbol: p.symbol) {                // the ticker opens its page (price, position, plan)
                            HStack(spacing: 4) {
                                Text(p.symbol).font(.system(size: 24, weight: .bold, design: .monospaced))
                                Image(systemName: "chevron.right").font(.system(size: 11, weight: .bold)).foregroundStyle(.tertiary)
                            }
                        }
                        if !p.isLive { VPill(text: "PAPER") }
                    }
                    Text(p.displayLines.first ?? p.kindLabel).font(.system(size: 14, weight: .semibold))
                        .lineLimit(2).fixedSize(horizontal: false, vertical: true)
                    Text([p.tradeKind, p.kindLabel].compactMap { $0 }.joined(separator: " · "))
                        .font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer(minLength: 0)
                if let sc = p.scoreValue { ScoreRing(score: sc, color: scoreColor(sc), size: 50) }
            }
            if let w = verdictWord, let rv = review {
                VStack(alignment: .leading, spacing: 3) {
                    Text(w).font(.system(size: 13, weight: .bold)).foregroundStyle(verdictColor)
                    Text(rv.note).font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
                        .lineLimit(details ? nil : 3)
                }
            } else if let r = p.rationale, !r.isEmpty {
                Text(prettyContracts(r)).font(.system(size: 14)).foregroundStyle(.secondary)
                    .lineLimit(details ? nil : 2).fixedSize(horizontal: false, vertical: true)
            }
            HStack(spacing: 8) {
                if let lim = p.limit, full >= 1, p.type != "put_spread_open" {
                    numberBox("Cost", Fmt.money(lim * Double(n) * mult), nil)
                }
                if p.type == "stock_buy", let lim = p.limit, let st = p.stop, lim > st {
                    numberBox("If stop hits", "−" + Fmt.money((lim - st) * Double(n)),
                              String(format: "stop %.1f%%", (st / lim - 1) * 100))
                }
                if let ap = p.heatAfterPct {
                    numberBox("All trades", String(format: "%.1f%%", ap * 100), "if every stop hits")
                }
            }
            if !p.overLimit.isEmpty {
                Label("Over a limit — only your tap sends it", systemImage: "exclamationmark.triangle.fill")
                    .font(.system(size: 12, weight: .semibold)).foregroundStyle(.orange)
            }
            Button { withAnimation(.easeInOut(duration: 0.2)) { details.toggle() } } label: {
                HStack(spacing: 6) {
                    Text(details ? "Hide details" : "Details, size & price").font(.system(size: 13, weight: .semibold))
                    Image(systemName: "chevron.down").font(.system(size: 11, weight: .bold))
                        .rotationEffect(.degrees(details ? 180 : 0))
                    Spacer()
                    if let e = p.expiresAt { Text(expiryText(e)).font(.system(size: 11)).foregroundStyle(.tertiary) }
                }
                .foregroundStyle(.secondary).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            if details { detailBlock(full) }
            HStack(spacing: 10) {
                Button(action: onReject) {
                    Text("Skip").font(.system(size: 15, weight: .semibold)).frame(maxWidth: .infinity, minHeight: 46)
                        .overlay(Capsule().strokeBorder(Color.white.opacity(0.18), lineWidth: 1)).contentShape(Capsule())
                }
                .buttonStyle(.plain).foregroundStyle(.primary)
                Button(action: { priceFocused = false; qtyFocused = false; onApprove(size, editedLimit) }) {
                    HStack(spacing: 6) {
                        if busy { ProgressView().controlSize(.small).tint(.black) }
                        Text(size.map { "Approve \($0)" } ?? "Approve").font(.system(size: 15, weight: .bold))
                    }
                    .frame(maxWidth: .infinity, minHeight: 46)
                    .background(Color.white, in: Capsule()).foregroundStyle(.black).contentShape(Capsule())
                }
                .buttonStyle(.plain)
            }
            .disabled(busy)
        }
        .vCard(p.overLimit.isEmpty ? nil : .orange, padding: 16)
    }

    private func numberBox(_ t: String, _ v: String, _ sub: String?, warn: Bool = false) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(t.uppercased()).font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
            Text(v).font(.system(size: 16, weight: .bold, design: .rounded))
                .foregroundStyle(warn ? Color.orange : Color.primary).lineLimit(1).minimumScaleFactor(0.6)
            if let s = sub { Text(s).font(.system(size: 10)).foregroundStyle(.tertiary).lineLimit(1) }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 12))
    }

    @ViewBuilder private func detailBlock(_ full: Int) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            VStack(alignment: .leading, spacing: 3) {
                ForEach(p.displayLines, id: \.self) {
                    Text($0).font(.system(size: 12, design: .monospaced)).fixedSize(horizontal: false, vertical: true)
                }
                if let sl = p.stopLine {
                    Text(sl).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                }
            }
            .padding(10).frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.white.opacity(0.04), in: RoundedRectangle(cornerRadius: 10))
            if full >= 1, p.isResizable { sizeRow(full) }
            if p.limit != nil, p.isResizable { priceRow }
            if !p.scoreReasons.isEmpty {
                VStack(alignment: .leading, spacing: 3) {
                    Text("WHY THIS SCORE").font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
                    ForEach(Array(p.scoreReasons.prefix(6).enumerated()), id: \.offset) { _, r in
                        Text(r).font(.system(size: 12))
                            .foregroundStyle(r.hasPrefix("−") ? Color.vantageRed : r.hasPrefix("+") ? Color.vantageGreen : .secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            if !p.overLimit.isEmpty {
                VStack(alignment: .leading, spacing: 3) {
                    Text("OVER THESE LIMITS").font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
                    ForEach(p.overLimit, id: \.self) {
                        Text("· " + $0).font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            if review != nil, let r = p.rationale, !r.isEmpty {
                Text(prettyContracts(r)).font(.system(size: 12)).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack(spacing: 6) {
                if let sec = p.sector, sec != "Other" { VPill(text: sec) }
                if p.tier == "auto" { VPill(text: "Can be placed without a tap") }
            }
        }
    }

    /// Limit price: type another one (within 15%; a buy stays above its stop — the server checks).
    private var priceRow: some View {
        HStack(spacing: 8) {
            Text("Price").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
            TextField(String(format: "%.2f", p.limit ?? 0), text: $priceText)
                #if os(iOS)
                .keyboardType(.decimalPad)
                #endif
                .focused($priceFocused)
                .font(.system(size: 14, weight: .bold, design: .monospaced))
                .padding(.horizontal, 10).padding(.vertical, 5).frame(width: 110)
                .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 7))
            if let e = editedLimit, let l = p.limit {
                Text(String(format: "%+.1f%%", (e / l - 1) * 100)).font(.system(size: 11, design: .monospaced))
                    .foregroundStyle(.orange)
                Button("Reset") { priceText = "" }.font(.system(size: 11)).buttonStyle(.plain).foregroundStyle(.secondary)
            } else {
                Text("tap to change").font(.system(size: 10)).foregroundStyle(.tertiary)
            }
            Spacer(minLength: 0)
        }
    }

    /// Size before approving: type it, or tap a quick size;
    /// smaller or up to 3x the engine's size — the server re-runs every risk rule (risk per trade, share of
    /// one name, cash) on whatever is picked.
    private func sizeRow(_ full: Int) -> some View {
        let n = size ?? full
        let cap = max(full * 3, full + 2)
        let isStock = p.type.hasPrefix("stock")
        let unit = isStock ? (n == 1 ? "share" : "shares") : (n == 1 ? "contract" : "contracts")
        let mult = isStock ? 1.0 : 100.0
        var seen = Set<Int>()
        let quick: [QuickSize] = [QuickSize(label: "¼", qty: full / 4), QuickSize(label: "½", qty: full / 2),
                                  QuickSize(label: "¾", qty: full * 3 / 4), QuickSize(label: "Engine", qty: full),
                                  QuickSize(label: "1.5×", qty: full * 3 / 2), QuickSize(label: "2×", qty: full * 2)]
            .filter { $0.qty >= 1 && $0.qty <= cap && seen.insert($0.qty).inserted }
        return VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Text("Size").font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                stepButton("minus", enabled: n > 1) { set(n - 1, full) }
                TextField("\(full)", text: Binding(
                    get: { qtyText.isEmpty ? "\(n)" : qtyText },
                    set: { t in
                        let digits = t.filter(\.isNumber)
                        qtyText = digits
                        if let v = Int(digits), v >= 1 { set(min(v, cap), full, keepText: true) }
                    }))
                    #if os(iOS)
                    .keyboardType(.numberPad)
                    #endif
                    .focused($qtyFocused)
                    .multilineTextAlignment(.center)
                    .font(.system(size: 17, weight: .bold, design: .rounded))
                    .frame(width: 70).padding(.vertical, 8)
                    .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
                    .onChange(of: qtyFocused) { _, f in if !f { qtyText = "" } }
                stepButton("plus", enabled: n < cap) { set(n + 1, full) }
                Text(unit).font(.system(size: 12)).foregroundStyle(.secondary)
                Spacer(minLength: 0)
                VStack(alignment: .trailing, spacing: 1) {
                    if let lim = p.limit, p.type != "put_spread_open" {
                        Text("≈ \(Fmt.money(lim * Double(n) * mult))").font(.system(size: 12, weight: .semibold, design: .rounded))
                    }
                    if isStock, p.type == "stock_buy", let lim = p.limit, let st = p.stop, lim > st {
                        Text("risk \(Fmt.money((lim - st) * Double(n)))").font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                }
            }
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    ForEach(quick) { q in
                        let on = n == q.qty
                        Button { qtyFocused = false; set(q.qty, full) } label: {
                            Text(q.label == "Engine" ? "Engine \(full)" : "\(q.label) · \(q.qty)")
                                .font(.system(size: 12, weight: .semibold))
                                .padding(.horizontal, 10).padding(.vertical, 6)
                                .foregroundStyle(on ? Color.black : (q.qty > full ? Color.orange : Color.primary))
                                .background(on ? Color.vantageGreen : Color.white.opacity(0.08), in: Capsule())
                                .contentShape(Capsule())
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
            if n > full {
                Text("Bigger than the engine's size — the server re-checks every risk limit before it goes out.")
                    .font(.system(size: 11)).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func set(_ v: Int, _ full: Int, keepText: Bool = false) {
        let cap = max(full * 3, full + 2)
        let c = min(max(1, v), cap)
        size = c == full ? nil : c
        if !keepText { qtyText = "" }
    }

    private func stepButton(_ icon: String, enabled: Bool, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon).font(.system(size: 15, weight: .bold))
                .frame(width: 40, height: 36).contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .background(Color.white.opacity(enabled ? 0.10 : 0.03), in: RoundedRectangle(cornerRadius: 10))
        .foregroundStyle(enabled ? Color.primary : Color.secondary.opacity(0.4))
        .disabled(!enabled)
    }

    private func expiryText(_ e: Date) -> String {
        let s = Int(e.timeIntervalSinceNow)
        if s <= 0 { return "expired" }
        return s >= 3600 ? "expires in \(s / 3600)h \((s % 3600) / 60)m" : "expires in \(s / 60)m"
    }
}

private struct WaitingRow: View {
    let p: BridgeProposal
    var body: some View {
        let mins = Int(-(p.decidedAt ?? Date()).timeIntervalSinceNow / 60)
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                AccountChip(live: p.isLive)
                Text("\(p.decision == "approve" ? "Approved" : "Rejected") · \(p.symbol)").font(.system(size: 13, weight: .semibold))
                Spacer()
                ProgressView().controlSize(.small)
            }
            Text(p.displayLines.first ?? "").font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary).lineLimit(1)
            if mins >= 2 {
                Text("Not picked up for \(mins) min — the server may be offline. Day orders lapse at the end of the session.")
                    .font(.system(size: 11)).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(12).background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 12))
    }
}

private struct HistoryRow: View {
    let p: BridgeProposal
    @State private var open = false

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(p.symbol).font(.system(size: 15, weight: .bold, design: .monospaced))
                Text(p.kindLabel).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
                Spacer(minLength: 4)
                Text(p.statusLabel).font(.system(size: 12, weight: .bold)).foregroundStyle(p.statusColor)
                if let c = p.createdAt {
                    Text(c, format: .dateTime.hour().minute()).font(.system(size: 11)).foregroundStyle(.tertiary)
                }
            }
            Text(p.plainLine).font(.system(size: 13, design: .rounded)).foregroundStyle(.secondary)
                .lineLimit(open ? nil : 1)
            if let why = p.shortReason {
                Text(why).font(.system(size: 12)).foregroundStyle(p.reasonColor)
                    .lineLimit(open ? nil : 1)
            }
            if open {
                if let r = p.rationale, !r.isEmpty {
                    Text(prettyContracts(r)).font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                TickerLink(symbol: p.symbol) {
                    Text("Everything on \(p.symbol) ›").font(.system(size: 12, weight: .semibold))
                }
            }
        }
        .padding(.horizontal, 14).padding(.vertical, 11)
        .contentShape(Rectangle())
        .onTapGesture { withAnimation(.easeOut(duration: 0.15)) { open.toggle() } }
    }
}

// MARK: - Model

extension BridgeProposal {
    /// "Buy 10 at 100.00 · ≈ $1,000 · until filled · stop 90.00" instead of the raw IBKR order line.
    var plainLine: String {
        let raw = displayLines.first ?? ""
        let verbs = ["stock_buy": "Buy", "stock_sell": "Sell", "stock_cover": "Buy back", "stock_stop": "Stop for",
                     "server_stop": "Stop for"]
        guard let verb = verbs[type], let q = qty else { return prettyContracts(raw) }
        if type == "stock_stop" || type == "server_stop" {
            return "\(verb) \(q) sh at \(Fmt.price(stop ?? limit))" + (raw.contains("GTC") ? " · until cancelled" : "")
        }
        guard let l = limit else { return prettyContracts(raw) }
        var t = "\(verb) \(q) at \(Fmt.price(l)) · ≈ \(Fmt.money(Double(q) * l))"
        t += raw.contains("GTC") ? " · until filled" : " · today only"
        if type == "stock_buy", let s = stop { t += " · stop \(Fmt.price(s))" }
        return t
    }
}

struct BridgeProposal: Decodable, Identifiable {
    let id: String
    let version: String?          // which exact order this is (server: orderversion.py)
    let status: String
    let type: String
    let symbol: String
    let orderLines: [String]
    let rationale: String?
    let message: String?
    let decision: String?
    let createdAt: Date?
    let expiresAt: Date?
    let decidedAt: Date?
    let sector: String?
    let qty: Int?
    let limit: Double?
    let stop: Double?             // stock buys: the stop the size is measured against
    let tradeKind: String?        // Long-term / Swing / Income / Option / Hedge / Protect / Exit
    let tier: String?             // auto | approve
    let scoreValue: Int?
    let scoreReasons: [String]
    let overLimit: [String]       // soft limits this good idea is over — only the owner's tap sends it
    let heatLine: String?         // all real trades together after this one, if every stop hits (heat.py)
    let heatAfterPct: Double?
    let heatCapPct: Double?

    /// Sizes the owner can shrink before approving (server: remote.resize).
    var isResizable: Bool {
        ["stock_buy", "stock_sell", "stock_cover", "option_buy", "csp_open", "cc_open", "put_spread_open", "option_close",
         "put_spread_close", "debit_spread_open", "debit_spread_close"].contains(type)
    }

    enum CodingKeys: String, CodingKey {
        case id, version, status, type, symbol, rationale, message, decision, intent
        case orderLines = "order_lines", createdAt = "created_at", expiresAt = "expires_at", decidedAt = "decided_at"
    }
    let stopLine: String?
    private struct IntentSize: Decodable {
        let qty: Double?; let limit: Double?; let stop: Double?
        enum K: String, CodingKey { case qty, limit, stop }
        init(from d: Decoder) throws {
            let c = try d.container(keyedBy: K.self)
            qty = (try? c.decodeIfPresent(Double.self, forKey: .qty)) ?? nil
            limit = (try? c.decodeIfPresent(Double.self, forKey: .limit)) ?? nil
            stop = (try? c.decodeIfPresent(Double.self, forKey: .stop)) ?? nil
        }
    }
    private struct IntentMeta: Decodable {
        let meta: Meta?
        struct Meta: Decodable {
            let sector: String?; let stop: StopInfo?
            let kind: String?; let tier: String?; let score: Score?; let overLimit: [String]?; let heat: Heat?
            enum K: String, CodingKey { case sector, stop, kind, tier, score, heat, overLimit = "over_limit" }
            init(from d: Decoder) throws {          // lenient: one odd field never hides the others
                let c = try d.container(keyedBy: K.self)
                sector = try? c.decodeIfPresent(String.self, forKey: .sector)
                stop = (try? c.decodeIfPresent(StopInfo.self, forKey: .stop)) ?? nil
                kind = try? c.decodeIfPresent(String.self, forKey: .kind)
                tier = try? c.decodeIfPresent(String.self, forKey: .tier)
                score = (try? c.decodeIfPresent(Score.self, forKey: .score)) ?? nil
                overLimit = (try? c.decodeIfPresent([String].self, forKey: .overLimit)) ?? nil
                heat = (try? c.decodeIfPresent(Heat.self, forKey: .heat)) ?? nil
            }
        }
        struct Heat: Decodable { let afterUsd: Double?; let afterPct: Double?; let capPct: Double?; let thisUsd: Double?; let shrunkFrom: Int? }
        struct Score: Decodable { let value: Double?; let grade: String?; let reasons: [String]? }
        struct StopInfo: Decodable { let stop: Double?; let riskPct: Double?; let mult: Double?; let rule: String? }
    }

    /// "Stop 94.00 (−6.0%) · 2.0×ATR".
    private static func stopText(_ s: IntentMeta.StopInfo?) -> String? {
        guard let s, let px = s.stop else { return nil }
        var t = "Stop " + Fmt.price(px)
        if let r = s.riskPct { t += String(format: " (−%.1f%%)", r * 100) }
        if let m = s.mult { t += String(format: " · %.1f×ATR", m) }
        if s.rule == "close" { t += " · on the close" }
        return t
    }

    init(from d: Decoder) throws {
        let c = try d.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        version = try? c.decodeIfPresent(String.self, forKey: .version)
        status = (try? c.decode(String.self, forKey: .status)) ?? "?"
        type = (try? c.decode(String.self, forKey: .type)) ?? "?"
        symbol = (try? c.decode(String.self, forKey: .symbol)) ?? ""
        orderLines = (try? c.decode([String].self, forKey: .orderLines)) ?? []
        rationale = try? c.decodeIfPresent(String.self, forKey: .rationale)
        message = try? c.decodeIfPresent(String.self, forKey: .message)
        decision = try? c.decodeIfPresent(String.self, forKey: .decision)
        func date(_ k: CodingKeys) -> Date? { (try? c.decodeIfPresent(String.self, forKey: k)).flatMap { parseISO($0) } }
        createdAt = date(.createdAt); expiresAt = date(.expiresAt); decidedAt = date(.decidedAt)
        let im = ((try? c.decodeIfPresent(IntentMeta.self, forKey: .intent)) ?? nil)?.meta
        sector = im?.sector
        stopLine = Self.stopText(im?.stop)
        tier = im?.tier
        scoreValue = im?.score?.value.map { Int($0) }
        scoreReasons = im?.score?.reasons ?? []
        overLimit = im?.overLimit ?? []
        if let h = im?.heat, let a = h.afterUsd, let ap = h.afterPct {
            var t = "All trades together if every stop hits: −\(Fmt.money(a)) (\(String(format: "%.1f", ap * 100))% of the account, for information)"
            if let f = h.shrunkFrom { t += " · size cut from \(f)" }
            heatLine = t
        } else { heatLine = nil }
        heatAfterPct = im?.heat?.afterPct
        heatCapPct = im?.heat?.capPct
        tradeKind = im?.kind ?? Self.guessKind(type)
        let sz = (try? c.decodeIfPresent(IntentSize.self, forKey: .intent)) ?? nil
        qty = sz?.qty.map { Int($0) }
        limit = sz?.limit
        stop = sz?.stop
    }

    /// Proposals without meta.kind: the trade type from the order type.
    private static func guessKind(_ type: String) -> String? {
        switch type {
        case "stock_stop": return "Protect"
        case "stock_sell", "stock_cover", "option_close", "put_spread_close", "debit_spread_close", "option_roll": return "Exit"
        case "debit_spread_open": return "Option"
        case "csp_open", "cc_open", "put_spread_open": return "Income"
        case "option_buy": return "Option"
        case "stock_buy": return "Swing"
        default: return nil
        }
    }

    /// Real-money orders: the server puts "LIVE ACCOUNT — REAL MONEY" as the first order line.
    var isLive: Bool { orderLines.first?.hasPrefix("LIVE") == true }

    /// Proposed, undecided, and not past the 16:00 ET expiry.
    var isActionable: Bool {
        status == "proposed" && decision == nil && (expiresAt.map { $0 > Date() } ?? false)
    }

    /// Order lines without the "LIVE ACCOUNT — REAL MONEY" banner line (the REAL chip shows that), with readable contracts.
    var displayLines: [String] {
        orderLines.filter { !$0.hasPrefix("LIVE") }.map { prettyContracts($0) }
    }

    /// What kind of order this is, in plain words (the REAL / PAPER chip is shown separately).
    var kindLabel: String {
        let r = rationale ?? ""
        if r.hasPrefix("Claude (Ask)") {
            if type == "stock_stop" { return "Protective stop · your ask" }
            if type == "stock_sell" { return "Sell · your ask" }
            return r.contains("Sized by the engine") ? "Your ask · engine-sized" : "Your ask"
        }
        if r.hasPrefix("KILL SWITCH") { return "Kill-switch close" }
        if type == "option_roll" || r.hasPrefix("ROLL") { return "Roll" }
        if r.hasPrefix("GUARD") { return "Guard close" }
        if isLive && orderLines.first?.contains("sleeve") == true { return "Sleeve trade" }
        if type == "stock_buy", r.hasPrefix("PLAN") { return "Plan buy" }
        switch type {
        case "csp_open": return "Sell put"
        case "cc_open": return "Covered call"
        case "put_spread_open": return "Put spread"
        case "debit_spread_open": return "Debit spread"
        case "debit_spread_close": return "Close spread"
        case "stock_buy": return isLive ? "Buy" : "Swing buy"
        case "option_buy": return "Option buy"
        case "option_close", "put_spread_close": return "Close"
        case "stock_sell": return "Sell"
        case "stock_cover": return "Buy to cover"
        case "server_stop", "stock_stop": return "Protective stop"
        default: return type.replacingOccurrences(of: "_", with: " ").capitalized
        }
    }

    var statusLabel: String {
        switch status {
        case "filled": return "Filled"
        case "submitted", "approved": return "Working"
        case "rejected": return "Rejected"
        case "expired": return "Expired"
        case "cancelled": return "Cancelled"
        case "error": return "Error"
        case "proposed": return decision == nil ? "Waiting" : "Sending"
        default: return status.capitalized
        }
    }

    /// The order flow's prefixes on a message, stripped (in this order) before its reason is read.
    static func reasonBody(_ text: String) -> String {
        var m = text
        for pre in ["NOT SENT:", "NOT SENT", "failed re-check at approval:"] where m.hasPrefix(pre) {
            m = String(m.dropFirst(pre.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return m
    }

    /// One short, human reason for anything that didn't go through (nil for routine IBKR status text).
    var shortReason: String? {
        guard status != "filled", status != "submitted",
              var m = message?.trimmingCharacters(in: .whitespacesAndNewlines), !m.isEmpty else { return nil }
        if m.range(of: #"^\d+:\w+(,\s*\d+:\w+)*$"#, options: .regularExpression) != nil { return nil }
        if m.hasPrefix("order ids") { return nil }
        m = Self.reasonBody(m)
        let low = m.lowercased()
        if low.contains("cash is free") { return "Not enough free cash" }
        if low.contains("daily order limit") { return "Daily order limit reached" }
        if low.contains("already working") { return "Already an order working for this name" }
        if low.contains("could not identify contract") { return "IBKR didn't recognise the contract" }
        if low.hasPrefix("ibkr rejected") { return "Rejected by IBKR" }
        if low.contains("not approved before the session close") { return "Not approved before the close" }
        if low.contains("after the session close") { return "Didn't fill before the close" }
        let first = m.split(separator: ";").first.map(String.init) ?? m
        let clean = prettyContracts(first.trimmingCharacters(in: .whitespaces))
        return clean.prefix(1).uppercased() + String(clean.dropFirst().prefix(90))
    }

    var statusColor: Color {
        switch status {
        case "filled": return .vantageGreen
        case "submitted", "approved": return .secondary
        case "error": return .vantageRed
        case "rejected": return .orange
        default: return .secondary
        }
    }

    /// The colour of a Recent row's short reason: an error red, anything else orange.
    var reasonColor: Color { status == "error" ? .vantageRed : .orange }
}

// MARK: - Claude review (advisory; written by the scheduled review task)

struct BridgeReview: Decodable {
    let proposalId: String
    let verdict: String
    let note: String
    enum CodingKeys: String, CodingKey { case proposalId = "proposal_id", verdict, note }

}
