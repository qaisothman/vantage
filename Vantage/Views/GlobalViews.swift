//
//  GlobalViews.swift
//  Vantage
//
//  24-hour watch (ibkr_bridge/overnight.py, every 5 min outside US hours): US futures, Asia, Europe,
//  rates/FX, oil, gold, crypto, and your positions moving pre-market / after hours. Doc 'global'.
//

import SwiftUI
import Supabase
import Combine

// MARK: - Models

struct BDGlobal: Decodable {
    let asOf: String?
    let session: String
    let board: [BDGlobalRow]
    let held: [BDGlobalHeld]
    let level: String
    let why: [String]
    let futures: Double?
    let alerts: [BDGlobalAlert]
}
struct BDGlobalRow: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let name: String
    let region: String
    let group: String
    let last: Double
    let chg: Double?
    let bp: Double?
    let open: Bool
    let spark: [Double]?
}
struct BDGlobalHeld: Decodable, Identifiable {
    var id: String { "\(book)-\(symbol)" }
    let symbol: String
    let book: String
    let close: Double
    let ext: Double
    let chg: Double
    let session: String
}
struct BDGlobalAlert: Decodable, Identifiable {
    var id: String { (t ?? "") + title }
    let t: String?
    let title: String
    let body: String
    let level: String?
}

@MainActor
final class GlobalStore: ObservableObject {
    static let shared = GlobalStore()
    @Published private(set) var doc: BDGlobal?
    @Published private(set) var updated: Date?
    @Published private(set) var loaded = false
    private struct Row: Decodable { let doc: BDGlobal; let updated_at: String? }

    func load() async {
        let rows: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc,updated_at").eq("kind", value: "global").limit(1).execute().value
        if let r = rows?.first { doc = r.doc; updated = r.updated_at.flatMap { parseISO($0) } }
        loaded = true
    }
}

// MARK: - Helpers

private func sessionLabel(_ s: String) -> String {
    if usMarketWeekendNow() && s != "overnight" { return "Weekend — Friday's last prints" }   // the doc's last run may still say "after"
    switch s {
    case "overnight": return "Overnight — futures, Asia & Europe trading"
    case "pre": return "Pre-market"
    case "regular": return "US market open"
    case "after": return "After hours"
    default: return "Weekend — markets closed"
    }
}

private func levelColor(_ l: String) -> Color {
    switch l {
    case "severe": return .vantageRed
    case "shock": return .orange
    case "watch": return .orange
    default: return .secondary
    }
}

private func chgText(_ r: BDGlobalRow) -> String {
    if r.symbol == "^TNX", let bp = r.bp { return String(format: "%+.0fbp", bp) }
    return r.chg.map { String(format: "%+.2f%%", $0 * 100) } ?? "—"
}

private func lastText(_ r: BDGlobalRow) -> String {
    if r.symbol == "^TNX" { return String(format: "%.2f%%", r.last) }
    if r.symbol.hasSuffix("=X") { return String(format: "%.2f", r.last) }
    return r.last >= 1000 ? String(format: "%.0f", r.last) : String(format: "%.2f", r.last)
}

private struct Spark: View {
    let points: [Double]
    let up: Bool
    var body: some View {
        GeometryReader { g in
            if let lo = points.min(), let hi = points.max(), points.count > 1, hi > lo {
                Path { p in
                    for (i, v) in points.enumerated() {
                        let x = g.size.width * CGFloat(i) / CGFloat(points.count - 1)
                        let y = g.size.height * (1 - CGFloat((v - lo) / (hi - lo)))
                        if i == 0 { p.move(to: CGPoint(x: x, y: y)) } else { p.addLine(to: CGPoint(x: x, y: y)) }
                    }
                }
                .stroke(up ? Color.vantageGreen : Color.vantageRed, lineWidth: 1.2)
            }
        }
    }
}

// MARK: - Card (top of Market pulse)

struct GlobalCard: View {
    @ObservedObject private var store = GlobalStore.shared
    private let keys = ["ES=F", "NQ=F", "^N225", "^STOXX50E"]
    private let short = ["ES=F": "S&P fut", "NQ=F": "Nasdaq fut", "^N225": "Japan", "^STOXX50E": "Europe"]

    var body: some View {
        NavigationLink { GlobalView() } label: {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 6) {
                    Text("AROUND THE CLOCK").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                    if let d = store.doc, d.level != "none" {
                        BDBadge(text: d.level.uppercased(), color: levelColor(d.level))
                    }
                    Spacer()
                    if let d = store.doc { Text(sessionLabel(d.session)).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1) }
                    Image(systemName: "chevron.right").font(.system(size: 12)).foregroundStyle(.secondary)
                }
                if let d = store.doc {
                    let by = Dictionary(d.board.map { ($0.symbol, $0) }, uniquingKeysWith: { a, _ in a })
                    HStack(spacing: 8) {
                        ForEach(keys, id: \.self) { k in
                            if let r = by[k] {
                                VStack(alignment: .leading, spacing: 2) {
                                    HStack(spacing: 4) {
                                        Circle().fill(r.open ? Color.vantageGreen : Color.white.opacity(0.2)).frame(width: 5, height: 5)
                                        Text(short[k] ?? r.name).font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary).lineLimit(1)
                                    }
                                    Text(chgText(r)).font(.system(size: 13, weight: .bold, design: .monospaced))
                                        .foregroundStyle(Fmt.pnlColor(r.chg ?? 0))
                                }
                                .frame(maxWidth: .infinity, alignment: .leading)
                            }
                        }
                    }
                    if d.level != "none", let w = d.why.first {
                        Text(w).font(.system(size: 13, weight: .semibold)).foregroundStyle(levelColor(d.level)).lineLimit(1)
                    } else if let h = shownHeld(d).first, abs(h.chg) >= 0.02 {
                        Text("\(h.symbol) \(String(format: "%+.1f%%", h.chg * 100)) \(h.session == "pre" ? "pre-market" : "after hours")")
                            .font(.system(size: 13, weight: .semibold)).foregroundStyle(Fmt.pnlColor(h.chg)).lineLimit(1)
                    }
                } else if store.loaded {
                    Text("Futures, Asia and Europe appear here outside US hours.").font(.system(size: 13)).foregroundStyle(.secondary)
                } else {
                    ProgressView().frame(maxWidth: .infinity)
                }
            }
            .padding(12).background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 14))
        }
        .buttonStyle(.plain)
        .task { await store.load() }
    }
}

// MARK: - Full board

struct GlobalView: View {
    @ObservedObject private var store = GlobalStore.shared
    private let timer = Timer.publish(every: 120, on: .main, in: .common).autoconnect()
    private let groups: [(String, String)] = [("us", "US futures"), ("asia", "Asia"), ("europe", "Europe"),
                                              ("rates", "Rates & currencies"), ("commod", "Oil, gold & crypto")]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let d = store.doc {
                    header(d)
                    if !shownHeld(d).isEmpty { heldCard(shownHeld(d)) }
                    ForEach(groups, id: \.0) { g in
                        let rows = d.board.filter { $0.group == g.0 }
                        if !rows.isEmpty { groupCard(g.1, rows) }
                    }
                    if !d.alerts.isEmpty { alertsCard(d.alerts) }
                    howItWorks
                } else if store.loaded {
                    BDEmpty(text: "No global board yet — it refreshes every 5 minutes outside US hours.")
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                }
            }
            .padding(.horizontal, 12).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Around the clock")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load() }
        .task { await store.load() }
        .onReceive(timer) { _ in Task { await store.load() } }
    }

    private func header(_ d: BDGlobal) -> some View {
        BDCard(stroke: d.level == "none" ? .vantageBorder : levelColor(d.level).opacity(0.6)) {
            HStack {
                Text(sessionLabel(d.session)).font(.system(size: 14, weight: .bold))
                Spacer()
                if d.level != "none" { BDBadge(text: d.level.uppercased(), color: levelColor(d.level)) }
            }
            if let f = d.futures {
                Text("US futures \(String(format: "%+.1f%%", f * 100)) vs the US close")
                    .font(.system(size: 14, design: .monospaced)).foregroundStyle(Fmt.pnlColor(f))
            }
            ForEach(d.why.prefix(3), id: \.self) { w in
                Text(w).font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            if let u = store.updated {
                Text("updated \(u.formatted(.relative(presentation: .named)))").font(.system(size: 12)).foregroundStyle(.secondary)
            }
        }
    }

    private func heldCard(_ held: [BDGlobalHeld]) -> some View {
        BDCard {
            Text("YOUR POSITIONS OUTSIDE US HOURS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            ForEach(held) { h in
                TickerLink(symbol: h.symbol) { HStack(spacing: 8) {
                    Text(h.symbol).font(.system(size: 13, weight: .bold, design: .monospaced)).frame(width: 56, alignment: .leading)
                    Spacer()
                    Text("\(Fmt.price(h.close)) → \(Fmt.price(h.ext))").font(.system(size: 13, design: .monospaced)).foregroundStyle(.secondary)
                    Text(String(format: "%+.1f%%", h.chg * 100)).font(.system(size: 14, weight: .bold, design: .monospaced))
                        .foregroundStyle(Fmt.pnlColor(h.chg)).frame(width: 60, alignment: .trailing)
                }.contentShape(Rectangle()) }
            }
        }
    }

    private func groupCard(_ title: String, _ rows: [BDGlobalRow]) -> some View {
        BDCard {
            Text(title.uppercased()).font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            ForEach(rows) { r in
                HStack(spacing: 8) {
                    Circle().fill(r.open ? Color.vantageGreen : Color.white.opacity(0.2)).frame(width: 6, height: 6)
                    VStack(alignment: .leading, spacing: 1) {
                        Text(r.name).font(.system(size: 14, weight: .semibold)).lineLimit(1)
                        Text(r.open ? "trading" : "closed").font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                    Spacer(minLength: 6)
                    if let s = r.spark, s.count > 2 {
                        Spark(points: s, up: (r.chg ?? 0) >= 0).frame(width: 60, height: 18)
                    }
                    Text(lastText(r)).font(.system(size: 14, design: .monospaced)).frame(width: 78, alignment: .trailing)
                    Text(chgText(r)).font(.system(size: 14, weight: .bold, design: .monospaced))
                        .foregroundStyle(r.symbol == "^TNX" || r.symbol.hasPrefix("USD") ? Color.primary : Fmt.pnlColor(r.chg ?? 0))
                        .frame(width: 64, alignment: .trailing)
                }
            }
        }
    }

    private func alertsCard(_ alerts: [BDGlobalAlert]) -> some View {
        BDCard {
            Text("TONIGHT'S ALERTS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            ForEach(alerts) { a in
                VStack(alignment: .leading, spacing: 2) {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(a.t ?? "").font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary).frame(width: 64, alignment: .leading)
                        Text(a.title).font(.system(size: 14, weight: .semibold)).foregroundStyle(levelColor(a.level ?? "none") == .secondary ? Color.primary : levelColor(a.level ?? "none"))
                    }
                    Text(a.body).font(.system(size: 13)).foregroundStyle(.secondary).padding(.leading, 72).fixedSize(horizontal: false, vertical: true)
                }
            }
        }
    }

    private var howItWorks: some View {
        BDCard {
            DisclosureGroup {
                VStack(alignment: .leading, spacing: 4) {
                    Text("US futures −1% = heads-up, −2% = shock, −4% = severe, measured against the 4pm New York close. A 3% drop in Japan, Korea or Europe also counts as a shock.")
                    Text(accountText("Shock: new buys at half size until the open. Severe: leveraged funds and stocks in free fall also get an order to trim them."))
                    Text("Stops at IBKR work 04:00–20:00 New York.")
                }
                .font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            } label: {
                Text("How this works").font(.system(size: 14, weight: .semibold))
            }
            .tint(Color.secondary)
        }
    }
}

/// Positions moving outside US hours for the book the app shows (Real / Paper switch).
func shownHeld(_ d: BDGlobal) -> [BDGlobalHeld] {
    let paper = UserDefaults.standard.string(forKey: "vantage.book") == "paper"
    return d.held.filter { paper ? $0.book == "paper" : $0.book != "paper" }
}
