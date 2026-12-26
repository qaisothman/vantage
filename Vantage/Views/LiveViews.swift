//
//  LiveViews.swift
//  Vantage
//
//  Live IBKR prices in Vantage. IBKR bills market data per login and the server's login holds the subscription,
//  so another IBKR login (e.g. the phone's) only sees delayed / closing prices. The server streams live IBKR
//  quotes and publishes them here:
//    'quotes'  every ~15 s in US hours — real positions (stocks + options) with last, day change, P&L, the session
//    'chains'  an option chain the app asked for (request kind 'chain') — bid/ask/last/IV/delta/OI/volume per strike
//

import SwiftUI
import Combine
import Supabase

// MARK: - Models

struct LVPosition: Decodable, Identifiable {
    var id: String { key }
    let symbol: String
    let key: String
    let secType: String
    let qty: Double
    let expiry: String?
    let strike: Double?
    let right: String?
    let avg: Double?
    let last: Double?
    let bid: Double?
    let ask: Double?
    let chg: Double?
    let dayPnl: Double?
    let value: Double
    let openPnl: Double?
    let openPct: Double?
    let live: Bool?
    let stop: Double?
}

struct LVWatch: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let last: Double
    let chg: Double?
}

/// Traded today and not held any more. Its result is part of "Today".
struct LVClosed: Decodable, Identifiable {
    var id: String { key }
    let key: String
    let dayPnl: Double?
}

struct LVQuotes: Decodable {
    let asOf: String
    let session: String
    let source: String?
    let netLiq: Double?
    let cash: Double?
    let positionsValue: Double?
    let dayPnl: Double?
    let openPnl: Double?
    let closed: [LVClosed]?
    let dayMissing: [String]?
    let positions: [LVPosition]
    let watch: [LVWatch]
}

struct OCSide: Decodable {
    let bid: Double?
    let ask: Double?
    let last: Double?
    let mid: Double?
    let iv: Double?
    let delta: Double?
    let oi: Int?
    let volume: Int?
}

struct OCRow: Decodable, Identifiable {
    var id: Double { strike }
    let strike: Double
    let call: OCSide?
    let put: OCSide?
}

struct OCChain: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let price: Double
    let expiry: String
    let dte: Int
    let expirations: [String]
    let rows: [OCRow]
    let atm: Double?
    let impliedMove: Double?
    let source: String
    let asOf: String
}

private struct LVChainsDoc: Decodable { let chains: [OCChain] }

// MARK: - Stores

@MainActor
final class LiveQuotesStore: ObservableObject {
    static let shared = LiveQuotesStore()
    @Published private(set) var doc: LVQuotes?
    @Published private(set) var loaded = false
    private struct Row: Decodable { let doc: LVQuotes }
    private var stamp: String?

    /// A tiny `updated_at` read first; the prices are downloaded only when the server published
    /// new ones (every ~15 s in a session, every 5 min outside one).
    func load() async {
        let s = await DocStamp.latest("quotes")
        if s != nil, s == stamp, doc != nil { if !loaded { loaded = true }; return }
        let r: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc").eq("kind", value: "quotes").limit(1).execute().value
        if r != nil { stamp = s }
        if let d = r?.first?.doc, d.asOf != doc?.asOf {             // redraw only when the server published anew
            doc = d
            #if os(iOS)
            LiveActivityManager.shared.update(d)                     // followed trades on the Lock Screen
            #endif
            WidgetKeyManager.nudge()
        }
        if !loaded { loaded = true }
    }

    /// Re-reads every 10 s while the calling view is on screen (the server publishes every ~15 s).
    func follow() async {
        while !Task.isCancelled {
            await load()
            try? await Task.sleep(nanoseconds: 10_000_000_000)
        }
    }
}

@MainActor
final class ChainStore: ObservableObject {
    static let shared = ChainStore()
    @Published private(set) var chains: [String: OCChain] = [:]
    @Published private(set) var loading: Set<String> = []
    @Published private(set) var failures: [String: String] = [:]
    private struct Row: Decodable { let doc: LVChainsDoc }

    func load() async {
        let r: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc").eq("kind", value: "chains").limit(1).execute().value
        if let d = r?.first?.doc {
            chains = Dictionary(d.chains.map { ($0.symbol, $0) }, uniquingKeysWith: { a, _ in a })
        }
    }

    /// Asks the server for a fresh live chain (one expiry; nil = the first one a week or more out).
    func request(_ symbol: String, expiry: String?) async {
        let s = symbol.uppercased()
        loading.insert(s); failures[s] = nil
        let r = await BridgeAsk.run(kind: "chain", symbol: s, note: expiry ?? "", timeout: 120)
        if r.ok { await load() } else { failures[s] = r.message }
        loading.remove(s)
    }

    func isFresh(_ c: OCChain, minutes: Double = 5) -> Bool {
        guard let d = parseStamp(c.asOf) else { return false }
        return Date().timeIntervalSince(d) < minutes * 60
    }
}

// MARK: - Helpers

func lvSessionLabel(_ s: String) -> String {
    switch s {
    case "pre": return "PRE-MARKET"
    case "regular": return "LIVE"
    case "after": return "AFTER HOURS"
    case "overnight": return "OVERNIGHT"
    default: return "CLOSED"
    }
}

func lvContract(_ p: LVPosition) -> String {
    guard p.secType == "OPT", let e = p.expiry, let k = p.strike else { return p.symbol }
    return "\(p.symbol) \(ocExpiryShort(e)) \(Fmt.strike(k))\(p.right ?? "")"
}

func ocExpiryShort(_ e: String) -> String {
    let f = DateFormatter(); f.dateFormat = "yyyyMMdd"
    let o = DateFormatter(); o.dateFormat = "d MMM"
    return f.date(from: e).map { o.string(from: $0) } ?? e
}

private func lvPct(_ v: Double?) -> String {
    guard let v else { return "—" }
    return String(format: "%+.2f%%", v * 100)
}

// MARK: - Live portfolio card (Money tab)

struct LVPositionRow: View {
    let p: LVPosition
    var compact = false
    /// The IBKR stop under each holding — "stop 95.00 · 2.1%" (orange when close), red NO STOP when bare.
    @ViewBuilder private var stopLine: some View {
        if let s = p.stop, let l = p.last, l > 0 {
            let d = (l - s) / l
            Text("stop \(Fmt.price(s)) · \(String(format: "%.1f", d * 100))%").font(.system(size: 10, design: .monospaced))
                .foregroundStyle(d < 0.015 ? Color.orange : .secondary)
        } else if p.secType != "OPT" && !noStopSymbols.contains(p.symbol) {
            Text("NO STOP").font(.system(size: 10, weight: .heavy)).foregroundStyle(Color.vantageRed)
        }
    }
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            VStack(alignment: .leading, spacing: 1) {
                Text(lvContract(p)).font(.system(size: 13, weight: .bold, design: .monospaced)).lineLimit(1)
                if !compact {
                    Text("\(Fmt.strike(p.qty)) @ \(Fmt.price(p.avg))").font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary)
                    stopLine
                }
            }
            Spacer()
            VStack(alignment: .trailing, spacing: 1) {
                Text(Fmt.price(p.last)).font(.system(size: 13, weight: .semibold, design: .monospaced))
                Text(lvPct(p.chg)).font(.system(size: 10, design: .monospaced)).foregroundStyle(Fmt.pnlColor(p.chg))
            }
            .frame(minWidth: 70, alignment: .trailing)
            VStack(alignment: .trailing, spacing: 1) {
                Text(Fmt.money(p.dayPnl, signed: true)).font(.system(size: 12, design: .monospaced))
                    .foregroundStyle(Fmt.pnlColor(p.dayPnl))
                if !compact {
                    Text(Fmt.money(p.openPnl, signed: true)).font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(Fmt.pnlColor(p.openPnl))
                }
            }
            .frame(minWidth: 62, alignment: .trailing)
        }
        .padding(.vertical, 2)
    }
}

/// One tap sells a held stock at the bid (pre/after market too).
/// Server: bridge_requests kind 'sell_now' -> live.sell_now (cancels its stops first).
struct SellNowButton: View {
    let symbol: String
    let qty: Double
    let last: Double?
    @State private var asking = false
    @State private var busy = false
    @State private var result: String?

    var body: some View {
        Button { asking = true } label: {
            Group {
                if busy { ProgressView().controlSize(.small) }
                else { Text("Sell").font(.system(size: 12, weight: .bold)) }
            }
            .frame(width: 52, height: 30)
            .foregroundStyle(.white)
            .background(Color.vantageRed, in: Capsule())
        }
        .buttonStyle(.plain)
        .disabled(busy)
        .confirmationDialog("Sell all \(Fmt.strike(qty)) \(symbol) now?", isPresented: $asking, titleVisibility: .visible) {
            Button("Sell \(Fmt.strike(qty)) \(symbol) at the bid", role: .destructive) { Task { await sell() } }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text(last.map { "Last \(Fmt.price($0)). Limit at the bid −0.2%, works pre/after market. Its stop is cancelled first." }
                 ?? "Limit at the bid −0.2%, works pre/after market. Its stop is cancelled first.")
        }
        .alert("Sell \(symbol)", isPresented: Binding(get: { result != nil }, set: { if !$0 { result = nil } })) {
            Button("OK", role: .cancel) { result = nil }
        } message: { Text(result ?? "") }
    }

    private func sell() async {
        busy = true
        let out = await BridgeAsk.run(kind: "sell_now", symbol: symbol, note: "\(Int(qty))", timeout: 60)
        busy = false
        result = out.ok ? "Sent: \(out.message)" : out.message
    }
}

// MARK: - Live portfolio screen

struct LivePortfolioView: View {
    @ObservedObject private var store = LiveQuotesStore.shared

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let d = store.doc {
                    BDCard {
                        HStack {
                            BDBadge(text: lvSessionLabel(d.session), color: d.session == "regular" ? .vantageGreen : .secondary)
                            Spacer()
                            // With the gateway logged out the prices are the last snapshot, and the line says so
                            Text(((d.source ?? "").contains("snapshot") ? "Last snapshot · live prices offline · " : "IBKR live · ") + shortStamp(d.asOf))
                                .font(.system(size: 12)).foregroundStyle((d.source ?? "").contains("snapshot") ? Color.orange : Color.secondary)
                        }
                        HStack {
                            stat("Net liq", Fmt.money(d.netLiq), .primary)
                            stat("Today", Fmt.money(d.dayPnl, signed: true), Fmt.pnlColor(d.dayPnl))
                            stat("Open P&L", Fmt.money(d.openPnl, signed: true), Fmt.pnlColor(d.openPnl))
                            stat("Cash", Fmt.money(d.cash), .secondary)
                        }
                    }
                    BDSectionTitle(text: "Positions")
                    #if os(iOS)
                    LockScreenFollowToggle()
                    #endif
                    BDCard {
                        HStack {
                            Text("Position").frame(maxWidth: .infinity, alignment: .leading)
                            Text("Last").frame(minWidth: 70, alignment: .trailing)
                            Text("Today / open").frame(minWidth: 62, alignment: .trailing)
                        }
                        .font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary)
                        ForEach(d.positions) { p in
                            HStack(spacing: 8) {
                                NavigationLink {
                                    if p.secType == "OPT" { OptionChainView(symbol: p.symbol, expiry: p.expiry) }
                                    else { SymbolHubView(symbol: p.symbol) }
                                } label: { LVPositionRow(p: p) }.buttonStyle(.plain)
                                FollowButton(p: p)
                                if p.secType != "OPT" && p.qty > 0 { SellNowButton(symbol: p.symbol, qty: p.qty, last: p.last) }
                            }
                            if p.id != d.positions.last?.id { Divider() }
                        }
                    }
                    if let closed = d.closed, !closed.isEmpty {
                        BDSectionTitle(text: "Closed today")
                        BDCard {
                            ForEach(closed) { c in
                                HStack {
                                    Text(c.key).font(.system(size: 13, weight: .bold, design: .monospaced)).lineLimit(1)
                                    Spacer()
                                    Text(Fmt.money(c.dayPnl, signed: true)).font(.system(size: 12, design: .monospaced))
                                        .foregroundStyle(Fmt.pnlColor(c.dayPnl))
                                }
                                .accessibilityElement(children: .combine)
                            }
                        }
                    }
                    if let missing = d.dayMissing, !missing.isEmpty {
                        Text("Today doesn't include \(missing.joined(separator: ", ")): a price is missing.")
                            .font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    if !d.watch.isEmpty {
                        BDSectionTitle(text: "Market")
                        LazyVGrid(columns: [GridItem(.adaptive(minimum: 96), spacing: 8)], spacing: 8) {
                            ForEach(d.watch) { w in
                                NavigationLink {                       // VIX -> market status, the rest -> ticker page
                                    if w.symbol == "VIX" { HeartbeatView() } else { SymbolHubView(symbol: w.symbol) }
                                } label: {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(w.symbol).font(.system(size: 11, weight: .bold))
                                        Text(Fmt.price(w.last)).font(.system(size: 13, weight: .semibold, design: .monospaced))
                                        Text(lvPct(w.chg)).font(.system(size: 10, design: .monospaced)).foregroundStyle(Fmt.pnlColor(w.chg))
                                    }
                                    .padding(8).frame(maxWidth: .infinity, alignment: .leading)
                                    .background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 8))
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                    Text("Prices come from the server's IBKR feed (your subscription) — the phone's IBKR login doesn't need its own.")
                        .font(.system(size: 10)).foregroundStyle(.secondary)
                } else if store.loaded {
                    BDEmpty(text: "No live prices yet — the server publishes them during US hours (04:00–20:00 New York).")
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                }
            }
            .padding(14)
            .readableWidth()
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Live portfolio")
        .vantageRefresh { await store.load() }
        .task { await store.follow() }
    }

    private func stat(_ t: String, _ v: String, _ c: Color) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(t).font(.system(size: 9, weight: .semibold)).foregroundStyle(.secondary)
            Text(v).font(.system(size: 13, weight: .bold, design: .monospaced)).foregroundStyle(c)
                .lineLimit(1).minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

// MARK: - Option chain

struct OptionChainView: View {
    let symbol: String
    var expiry: String? = nil
    @ObservedObject private var store = ChainStore.shared
    @State private var picked: String?
    @State private var detail: OCDetail?

    private var sym: String { symbol.uppercased() }

    private var chain: OCChain? { store.chains[sym] }
    private var busy: Bool { store.loading.contains(sym) }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let c = chain {
                    header(c)
                    expiryChips(c)
                    table(c)
                } else if busy {
                    VStack(spacing: 8) {
                        ProgressView()
                        Text("Reading \(sym) options from IBKR…").font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity).padding(.top, 40)
                }
                if let f = store.failures[sym] {
                    Text(f).font(.system(size: 12)).foregroundStyle(.orange)
                }
            }
            .padding(14)
            .readableWidth()
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("\(sym) options")
        .toolbar {
            ToolbarItem(placement: .primaryAction) {
                Button { Task { await store.request(sym, expiry: picked ?? chain?.expiry) } } label: {
                    if busy { ProgressView() } else { Label("Refresh", systemImage: "arrow.clockwise") }
                }
                .disabled(busy)
            }
        }
        .vantageRefresh { await store.request(sym, expiry: picked ?? chain?.expiry) }
        .task {
            await store.load()
            let want = expiry ?? picked
            if let c = chain, store.isFresh(c), want == nil || want == c.expiry { return }
            await store.request(sym, expiry: want)
        }
        .sheet(item: $detail) { d in OCDetailSheet(d: d) }
    }

    private func header(_ c: OCChain) -> some View {
        BDCard {
            HStack(alignment: .firstTextBaseline) {
                Text(Fmt.price(c.price)).font(.system(size: 22, weight: .bold, design: .monospaced))
                if let m = c.impliedMove {
                    Text(String(format: "±%.1f%% by expiry", m * 100)).font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Spacer()
                BDBadge(text: c.source.hasPrefix("IBKR") ? "LIVE" : "DELAYED", color: c.source.hasPrefix("IBKR") ? .vantageGreen : .orange)
            }
            let at = parseISO(c.asOf)
            let mins = at.map { Int(Date().timeIntervalSince($0) / 60) } ?? 0
            let old = usRegularHoursNow() && mins > 10
            Text("\(ocExpiryShort(c.expiry)) · \(c.dte) days · read \(shortStamp(c.asOf))" + (old ? " · \(mins) min old — tap Refresh" : ""))
                .font(.system(size: 12)).foregroundStyle(old ? Color.orange : Color.secondary)
            if let m = c.impliedMove {
                Text("Boxed strike = inside the expected move to this expiry (\(Fmt.price(c.price * (1 - m))) – \(Fmt.price(c.price * (1 + m)))).")
                    .font(.system(size: 11)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func expiryChips(_ c: OCChain) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(c.expirations, id: \.self) { e in
                    let on = e == c.expiry
                    Button {
                        picked = e
                        Task { await store.request(sym, expiry: e) }
                    } label: {
                        Text(ocExpiryShort(e)).font(.system(size: 12, weight: on ? .bold : .regular))
                            .padding(.horizontal, 10).padding(.vertical, 6)
                            .background(on ? Color.secondary.opacity(0.25) : Color.white.opacity(0.06), in: Capsule())
                    }
                    .buttonStyle(.plain)
                    .disabled(busy)
                }
            }
        }
    }

    private func table(_ c: OCChain) -> some View {
        BDCard {
            HStack(spacing: 0) {
                Text("CALLS  bid / ask").frame(maxWidth: .infinity, alignment: .leading)
                Text("STRIKE").frame(width: 64)
                Text("bid / ask  PUTS").frame(maxWidth: .infinity, alignment: .trailing)
            }
            .font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
            ForEach(Array(c.rows.enumerated()), id: \.element.id) { i, r in
                if i > 0, c.rows[i - 1].strike < c.price, r.strike >= c.price {
                    HStack {
                        Rectangle().fill(Color.secondary.opacity(0.6)).frame(height: 1)
                        Text(Fmt.price(c.price)).font(.system(size: 10, weight: .bold, design: .monospaced)).foregroundStyle(.secondary)
                        Rectangle().fill(Color.secondary.opacity(0.6)).frame(height: 1)
                    }
                }
                let inMove = c.impliedMove.map { abs(r.strike / c.price - 1) <= $0 } ?? false
                HStack(spacing: 0) {
                    side(r.call, itm: r.strike < c.price, align: .leading) {
                        detail = OCDetail(symbol: c.symbol, expiry: c.expiry, strike: r.strike, right: "C", s: r.call)
                    }
                    Text(Fmt.strike(r.strike)).font(.system(size: 13, weight: r.strike == c.atm ? .heavy : .semibold, design: .monospaced))
                    .frame(width: 70)
                    .overlay(RoundedRectangle(cornerRadius: 4).strokeBorder(inMove ? Color.white.opacity(0.22) : Color.clear, lineWidth: 1))
                    side(r.put, itm: r.strike > c.price, align: .trailing) {
                        detail = OCDetail(symbol: c.symbol, expiry: c.expiry, strike: r.strike, right: "P", s: r.put)
                    }
                }
            }
            Text("Tap a price for IV, delta, volume and open interest. Shaded price = in the money.")
                .font(.system(size: 10)).foregroundStyle(.secondary)
        }
    }

    private func side(_ s: OCSide?, itm: Bool, align: HorizontalAlignment, tap: @escaping () -> Void) -> some View {
        Button(action: tap) {
            VStack(alignment: align, spacing: 1) {
                Text("\(Fmt.price(s?.bid)) / \(Fmt.price(s?.ask))").font(.system(size: 12, design: .monospaced))
                Text(s?.delta.map { String(format: "Δ %.2f", $0) } ?? " ").font(.system(size: 9, design: .monospaced))
                    .foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity, alignment: align == .leading ? .leading : .trailing)
            .padding(.vertical, 4).padding(.horizontal, 4)
            .background(itm ? Color.secondary.opacity(0.10) : Color.clear, in: RoundedRectangle(cornerRadius: 4))
        }
        .buttonStyle(.plain)
    }
}

struct OCDetail: Identifiable {
    var id: String { "\(symbol)\(expiry)\(strike)\(right)" }
    let symbol: String
    let expiry: String
    let strike: Double
    let right: String
    let s: OCSide?
}

private struct OCDetailSheet: View {
    let d: OCDetail
    @Environment(\.dismiss) private var dismiss
    @State private var asking = false
    @State private var answer: String?

    var body: some View {
        NavigationStack {
            List {
                Section {
                    row("Bid / ask", "\(Fmt.price(d.s?.bid)) / \(Fmt.price(d.s?.ask))")
                    row("Last", Fmt.price(d.s?.last))
                    row("Mid", Fmt.price(d.s?.mid))
                    row("Implied vol", d.s?.iv.map { String(format: "%.1f%%", $0 * 100) } ?? "—")
                    row("Delta", d.s?.delta.map { String(format: "%.2f", $0) } ?? "—")
                    row("Volume today", d.s?.volume.map { "\($0)" } ?? "—")
                    row("Open interest", d.s?.oi.map { "\($0)" } ?? "—")
                    row("One contract", Fmt.money((d.s?.mid ?? d.s?.last).map { $0 * 100 }))
                }
                Section {
                    Button(asking ? "Asking Claude…" : "Ask Claude about this contract") { Task { await ask() } }
                        .disabled(asking)
                    if let a = answer { Text(a).font(.system(size: 13)) }
                }
            }
            .navigationTitle("\(d.symbol) \(ocExpiryShort(d.expiry)) \(Fmt.strike(d.strike))\(d.right)")
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
        }
    }

    private func row(_ k: String, _ v: String) -> some View {
        HStack { Text(k).foregroundStyle(.secondary); Spacer(); Text(v).font(.system(.body, design: .monospaced)) }
    }

    private func ask() async {
        asking = true
        let q = "What do you think of the \(d.symbol) \(d.expiry) \(Fmt.strike(d.strike))\(d.right == "C" ? " call" : " put") "
            + "at \(Fmt.price(d.s?.mid ?? d.s?.last))? Use the live chain, the chart, events and my account. Should I buy it, how many, and where's the exit?"
        let r = await BridgeAsk.run(kind: "ask", symbol: d.symbol, note: q, timeout: 180)
        answer = r.message
        asking = false
    }
}

// MARK: - Ticker search (Strategies tile)

struct OptionChainSearchView: View {
    @ObservedObject private var store = ChainStore.shared
    @State private var ticker = ""
    @State private var go: String?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                BDCard {
                    HStack {
                        TextField("Ticker, e.g. SPY, MSFT, KO", text: $ticker).tickerInput()
                            .onSubmit { open() }
                        Button("Open") { open() }.disabled(ticker.trimmingCharacters(in: .whitespaces).isEmpty)
                    }
                    Text("Live from IBKR through the server — no extra market-data fee on your phone.")
                        .font(.system(size: 11)).foregroundStyle(.secondary)
                }
                if !store.chains.isEmpty {
                    BDSectionTitle(text: "Recent")
                    ForEach(store.chains.values.sorted { $0.asOf > $1.asOf }) { c in
                        NavigationLink { OptionChainView(symbol: c.symbol) } label: {
                            HStack {
                                Text(c.symbol).font(.system(size: 14, weight: .bold, design: .monospaced))
                                Text(Fmt.price(c.price)).font(.system(size: 13, design: .monospaced))
                                Spacer()
                                Text("\(ocExpiryShort(c.expiry)) · \(shortStamp(c.asOf))").font(.system(size: 11)).foregroundStyle(.secondary)
                            }
                            .padding(10).background(Color.white.opacity(0.04), in: RoundedRectangle(cornerRadius: 8))
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
            .padding(14)
            .readableWidth()
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Option chain")
        .navigationDestination(item: $go) { s in OptionChainView(symbol: s) }
        .task { await store.load() }
    }

    private func open() {
        let s = ticker.trimmingCharacters(in: .whitespaces).uppercased()
        if !s.isEmpty { go = s }
    }
}


#if os(iOS)
/// "Show my trades on the Lock Screen" — auto Live Activities (LockScreen.swift). The pin on a row unfollows one.
struct LockScreenFollowToggle: View {
    @ObservedObject private var mgr = LiveActivityManager.shared
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Toggle(isOn: $mgr.autoFollow) {
                Text("Show my trades on the Lock Screen").font(.system(size: 14, weight: .semibold))
            }
            Text("P&L, distance to the stop, and Sell (tap twice). Unpin a row to hide just that one.")
                .font(.system(size: 12)).foregroundStyle(.secondary)
            if let m = mgr.message { Text(m).font(.system(size: 12)).foregroundStyle(.orange) }
        }
        .padding(.vertical, 4)
    }
}
#endif
