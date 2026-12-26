//
//  AnalysisViews.swift
//  Vantage
//
//  Multi-timeframe technical + sentiment read for every symbol (ibkr_bridge/mtf.py + analysis_run.py):
//  monthly / weekly / daily / 4h / 1h trend, averages, momentum, strength, levels with their sources, and a
//  sentiment gauge. Any ticker can be requested from the search box (bridge_requests kind 'analyze').
//

import SwiftUI
import Combine
import Supabase

// MARK: - Models

struct BDAnalysis: Decodable {
    let asOf: String?
    let market: BDAnalysisMarket?
    let symbols: [String: BDSymbolRead]
}
struct BDAnalysisMarket: Decodable {
    let status: String?
    let statusAction: String?
    let sentiment: BDGauge?
    let notes: [String]?
    let indexes: [String: BDIndexRead]?
}
struct BDIndexRead: Decodable { let bias: String; let score: [String: Int] }
struct BDGauge: Decodable { let gauge: Int; let label: String }
struct BDSymbolRead: Decodable, Identifiable {
    var id: String { symbol }
    let symbol: String
    let price: Double
    let bias: String
    let aligned: BDAligned?
    let lines: [String]
    let support: [BDLevel]
    let resistance: [BDLevel]
    let timeframes: [String: BDTFRead]
    let levels: [BDLevel]
    let sentiment: BDSentiment
}
struct BDAligned: Decodable { let bull: Int; let bear: Int; let of: Int }
struct BDLevel: Decodable, Identifiable {
    var id: String { "\(price)-\(side)" }
    let price: Double
    let lo: Double
    let hi: Double
    let strength: Double
    let sources: [String]
    let side: String
    let dist: Double?
    let atrs: Double?
}
struct BDMA: Decodable { let v: Double?; let pct: Double?; let rising: Bool? }
struct BDTFRead: Decodable {
    let tf: String
    let px: Double?
    let score: Int
    let label: String
    let trending: Bool?
    let structure: String?
    let mas: [String: BDMA]
    let rsi: Double?
    let macd: Double?
    let macdRising: Bool?
    let adx: Double?
    let di: String?
    let stoch: Double?
    let atr: Double?
    let bbPctB: Double?
    let rvol: Double?
    let stretch: Double?
    let flags: [String]
}
struct BDSentiment: Decodable {
    let gauge: Int
    let label: String
    let notes: [String]
    let offHigh: Double?
}

@MainActor
final class AnalysisStore: ObservableObject {
    static let shared = AnalysisStore()
    @Published private(set) var doc: BDAnalysis?
    @Published private(set) var updated: Date?
    private struct Row: Decodable { let doc: BDAnalysis; let updated_at: String? }

    func load() async {
        let rows: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc,updated_at").eq("kind", value: "analysis").limit(1).execute().value
        if let r = rows?.first { doc = r.doc; updated = r.updated_at.flatMap { parseISO($0) } }
    }

    enum ReadState: Equatable { case waiting, failed(String) }
    /// Tickers being read right now, or why the last read failed (no entry = idle / done).
    @Published private(set) var reading: [String: ReadState] = [:]

    /// Ask the server to read any ticker (it also joins the universe for 14 days) and wait for its answer.
    func read(_ symbol: String) async {
        let s = symbol.uppercased()
        guard reading[s] != .waiting else { return }
        reading[s] = .waiting
        let out = await BridgeAsk.run(kind: "analyze", symbol: s, note: "technical read from the app")
        if out.ok { await load() }
        if out.ok && doc?.symbols[s] != nil { reading[s] = nil } else { reading[s] = .failed(out.message) }
    }
}

/// One app → server request (bridge_requests) and its answer. The server marks the row done / error within
/// seconds when it is online; the row is polled every 3 s for up to `timeout`.
enum BridgeAsk {
    struct Outcome { let ok: Bool; let message: String }

    @MainActor
    static func run(kind: String, symbol: String, note: String, timeout: Int = 120, image: String? = nil) async -> Outcome {
        struct Req: Encodable { let kind: String; let symbol: String; let amount_usd: Double; let note: String?; let image: String? }
        struct Ret: Decodable { let id: String; let status: String?; let message: String? }
        let client = SupabaseConfig.client
        guard let made: Ret = try? await client.from("bridge_requests")
            .insert(Req(kind: kind, symbol: symbol, amount_usd: 1, note: note, image: image))
            .select("id,status,message").single().execute().value
        else { return Outcome(ok: false, message: "Couldn't reach the server — check you're signed in.") }
        for _ in 0..<(timeout / 3) {
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            guard let r: Ret = try? await client.from("bridge_requests").select("id,status,message")
                .eq("id", value: made.id).single().execute().value else { continue }
            switch r.status {
            case "done": return Outcome(ok: true, message: r.message ?? "")
            case "error", "rejected", "refused": return Outcome(ok: false, message: friendly(r.message, symbol))
            default: continue
            }
        }
        return Outcome(ok: false, message: "The server didn't answer in \(timeout / 60) min — it may be offline.")
    }

    static func friendly(_ msg: String?, _ symbol: String) -> String {
        let m = (msg ?? "").lowercased()
        if m.hasPrefix("claude") { return msg ?? "" }
        if m.contains("no price") || m.contains("isn't a ticker") || m.contains("not found") {
            return "No price data for \(symbol) — check the ticker (class shares use a dash, e.g. BRK-B)."
        }
        return msg.map { "Couldn't read \(symbol): \($0)" } ?? "Couldn't read \(symbol)."
    }
}

// MARK: - Colors / helpers

func scoreColor(_ s: Int) -> Color {
    s >= 55 ? .vantageGreen : s >= 20 ? Color.vantageGreen.opacity(0.7) : s <= -55 ? .vantageRed
        : s <= -20 ? Color.vantageRed.opacity(0.7) : .secondary
}

func biasColor(_ b: String) -> Color {
    if b.contains("strong uptrend") || b == "uptrend" { return .vantageGreen }
    if b.contains("pullback") { return .secondary }
    if b.contains("strong downtrend") || b == "downtrend" { return .vantageRed }
    if b.contains("bounce") || b.contains("breaking") { return .orange }
    return .secondary
}

private let tfOrder = ["M", "W", "D", "4H", "1H"]
private let tfShort = ["M": "Month", "W": "Week", "D": "Day", "4H": "4H", "1H": "1H"]

// MARK: - List

struct AnalysisListView: View {
    @ObservedObject private var store = AnalysisStore.shared
    @State private var query = ""
    @State private var requested: String?
    @State private var sort = "bias"
    @State private var loaded = false

    private var rows: [BDSymbolRead] {
        let all = Array((store.doc?.symbols ?? [:]).values)
        let f = query.isEmpty ? all : all.filter { $0.symbol.contains(query.uppercased()) }
        switch sort {
        case "az": return f.sorted { $0.symbol < $1.symbol }
        default: return f.sorted { score($0) > score($1) }
        }
    }
    private func score(_ a: BDSymbolRead) -> Int {
        tfOrder.compactMap { a.timeframes[$0]?.score }.reduce(0, +)
    }

    var body: some View {
        List {
            if let m = store.doc?.market {
                Section {
                    VStack(alignment: .leading, spacing: 6) {
                        HStack(spacing: 8) {
                            if let st = m.status {
                                Circle().fill(heartbeatColor(st)).frame(width: 8, height: 8)
                                Text(st).font(.system(size: 12, weight: .heavy)).foregroundStyle(heartbeatColor(st))
                            }
                            Spacer()
                            if let s = m.sentiment {
                                Text("Sentiment").font(.system(size: 11)).foregroundStyle(.secondary)
                                Text("\(s.gauge)").font(.system(size: 13, weight: .bold, design: .monospaced))
                                Text(s.label).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                            }
                        }
                        if let notes = m.notes, !notes.isEmpty {
                            DisclosureGroup {
                                VStack(alignment: .leading, spacing: 3) {
                                    ForEach(notes, id: \.self) { Text($0).font(.system(size: 11)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
                                }
                            } label: {
                                Text(notes.first ?? "").font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1)
                            }
                            .tint(Color.secondary)
                        }
                    }
                    .listRowBackground(Color.vantageCard)
                }
            }
            Section {
                HStack {
                    Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                    TextField("Find or read any ticker", text: $query).tickerInput()
                    if !query.isEmpty && store.doc?.symbols[query.uppercased()] == nil {
                        Button("Read it") {
                            let q = query.uppercased()
                            requested = q
                            Task { await store.read(q) }
                        }
                        .buttonStyle(.borderedProminent)
                    }
                }
                if let r = requested { ReadStatusLine(symbol: r) }
                Picker("", selection: $sort) {
                    Text("Strongest").tag("bias"); Text("A–Z").tag("az")
                }
                .pickerStyle(.segmented)
            }
            .listRowBackground(Color.vantageCard)
            Section {
                if store.doc == nil && !loaded {
                    ProgressView().frame(maxWidth: .infinity).listRowBackground(Color.clear)
                }
                ForEach(rows) { a in
                    NavigationLink { SymbolReadView(symbol: a.symbol) } label: { row(a) }
                        .listRowBackground(Color.vantageCard)
                }
            }
        }
        .scrollContentBackground(.hidden)
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Technical read")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load() }
        .task { await store.load(); loaded = true }
    }

    private func row(_ a: BDSymbolRead) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Text(a.symbol).font(.system(size: 14, weight: .bold)).lineLimit(1)
                Text(Fmt.price(a.price)).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary).lineLimit(1)
                Spacer(minLength: 4)
                HStack(spacing: 3) {
                    ForEach(tfOrder, id: \.self) { t in
                        Text(t).font(.system(size: 8, weight: .bold)).foregroundStyle(.white)
                            .frame(width: 22, height: 16)
                            .background((a.timeframes[t].map { scoreColor($0.score) } ?? Color.white.opacity(0.08)).opacity(0.85),
                                        in: RoundedRectangle(cornerRadius: 3))
                    }
                }
            }
            Text(a.bias).font(.system(size: 11, weight: .semibold)).foregroundStyle(biasColor(a.bias)).lineLimit(1)
        }
        .padding(.vertical, 2)
    }
}

/// "Reading X…" spinner / done / why it failed, for a ticker sent to the server.
struct ReadStatusLine: View {
    let symbol: String
    @ObservedObject private var store = AnalysisStore.shared
    var body: some View {
        switch store.reading[symbol] {
        case .waiting:
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("Reading \(symbol)…").font(.system(size: 11)).foregroundStyle(.secondary)
            }
        case .failed(let why):
            Text(why).font(.system(size: 11)).foregroundStyle(Color.vantageRed)
        case nil:
            if store.doc?.symbols[symbol] != nil {
                NavigationLink { SymbolReadView(symbol: symbol) } label: {
                    Text("\(symbol) is ready").font(.system(size: 11, weight: .semibold)).foregroundStyle(Color.vantageGreen)
                }
            }
        }
    }
}

// MARK: - One symbol

struct SymbolReadView: View {
    let symbol: String
    @ObservedObject private var store = AnalysisStore.shared
    @State private var tf = "D"
    @State private var loaded = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let a = store.doc?.symbols[symbol] {
                    header(a)
                    tfGrid(a)
                    if !a.lines.isEmpty {
                        BDCard {
                            Text("READ").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                            ForEach(a.lines, id: \.self) { line in
                                HStack(alignment: .top, spacing: 8) {
                                    RoundedRectangle(cornerRadius: 1).fill(Color.white.opacity(0.25)).frame(width: 2)
                                    Text(line).font(.system(size: 12)).fixedSize(horizontal: false, vertical: true)
                                }
                            }
                        }
                    }
                    NavigationLink { CheckTradeView(prefill: symbol) } label: {        // the read ends in a decision
                        Label("Check this trade", systemImage: "checkmark.shield").font(.system(size: 15, weight: .bold))
                            .foregroundStyle(.black).frame(maxWidth: .infinity, minHeight: 44).background(Color.white, in: Capsule())
                    }.buttonStyle(.plain)
                    levelsCard(a)
                    tfDetail(a)
                    sentimentCard(a.sentiment)
                } else {
                    switch store.reading[symbol] {
                    case .waiting:
                        BDCard {
                            HStack(spacing: 10) {
                                ProgressView().controlSize(.small)
                                Text("Reading \(symbol)… usually under a minute.").font(.system(size: 12)).foregroundStyle(.secondary)
                            }
                        }
                    case .failed(let why):
                        BDEmpty(text: why)
                        Button("Try again") { Task { await store.read(symbol) } }.buttonStyle(.bordered)
                    case nil:
                        if loaded {
                            BDEmpty(text: "No read for \(symbol) yet.")
                            Button("Read \(symbol) now") { Task { await store.read(symbol) } }.buttonStyle(.borderedProminent)
                        } else {
                            ProgressView().frame(maxWidth: .infinity)
                        }
                    }
                }
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle(symbol)
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.read(symbol) }            // pulling re-reads the ticker, not just the cached doc
        .task {
            await store.load(); loaded = true
            if store.doc?.symbols[symbol] == nil && store.reading[symbol] == nil { await store.read(symbol) }
        }
    }

    private func header(_ a: BDSymbolRead) -> some View {
        BDCard(stroke: biasColor(a.bias).opacity(0.5)) {
            HStack(alignment: .firstTextBaseline) {
                Text(a.symbol).font(.system(size: 22, weight: .heavy))
                Text(Fmt.price(a.price)).font(.system(size: 18, design: .monospaced))
                Spacer()
                if let al = a.aligned {
                    Text("\(al.bull)↑ \(al.bear)↓ of \(al.of)").font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                }
            }
            Text(a.bias.capitalized(with: nil)).font(.system(size: 14, weight: .bold)).foregroundStyle(biasColor(a.bias))
        }
    }

    private func tfGrid(_ a: BDSymbolRead) -> some View {
        BDCard {
            Text("TIMEFRAMES").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
            HStack(spacing: 6) {
                ForEach(tfOrder, id: \.self) { t in
                    if let r = a.timeframes[t] {
                        Button { tf = t } label: {
                            VStack(spacing: 2) {
                                Text(tfShort[t] ?? t).font(.system(size: 10, weight: .bold))
                                Text("\(r.score > 0 ? "+" : "")\(r.score)").font(.system(size: 13, weight: .heavy, design: .monospaced))
                                Text(r.label.replacingOccurrences(of: " in ", with: "\nin ")).font(.system(size: 8)).multilineTextAlignment(.center).lineLimit(2)
                            }
                            .foregroundStyle(.white)
                            .frame(maxWidth: .infinity).padding(.vertical, 6)
                            .background(scoreColor(r.score).opacity(tf == t ? 1 : 0.55), in: RoundedRectangle(cornerRadius: 8))
                            .overlay(RoundedRectangle(cornerRadius: 8).stroke(tf == t ? Color.white : .clear, lineWidth: 1))
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
        }
    }

    private func tfDetail(_ a: BDSymbolRead) -> some View {
        let r = a.timeframes[tf]
        return BDCard {
            Text("\((tfShort[tf] ?? tf).uppercased()) — DETAIL").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
            if let r {
                HStack {
                    BDStat(label: "RSI", value: r.rsi.map { String(format: "%.0f", $0) } ?? "—",
                           color: (r.rsi ?? 50) >= 70 ? .vantageRed : (r.rsi ?? 50) <= 30 ? .vantageGreen : .primary)
                    BDStat(label: "ADX", value: r.adx.map { String(format: "%.0f%@", $0, r.di ?? "") } ?? "—")
                    BDStat(label: "MACD", value: r.macd.map { ($0 >= 0 ? "+" : "−") + ((r.macdRising ?? false) ? "↑" : "↓") } ?? "—",
                           color: (r.macd ?? 0) >= 0 ? .vantageGreen : .vantageRed)
                    BDStat(label: "Structure", value: r.structure ?? "—")
                }
                HStack {
                    BDStat(label: "Stoch", value: r.stoch.map { String(format: "%.0f", $0) } ?? "—")
                    BDStat(label: "BB %b", value: r.bbPctB.map { String(format: "%.2f", $0) } ?? "—")
                    BDStat(label: "Rel vol", value: r.rvol.map { String(format: "%.1fx", $0) } ?? "—")
                    BDStat(label: "ATR", value: r.atr.map { Fmt.price($0) } ?? "—")
                }
                Text("AVERAGES").font(.system(size: 9, weight: .heavy)).foregroundStyle(.secondary).padding(.top, 4)
                ForEach(["ema8", "ema21", "sma10", "sma20", "sma50", "sma100", "sma200"], id: \.self) { k in
                    if let m = r.mas[k], let v = m.v {
                        HStack {
                            Text(maName(k)).font(.system(size: 11)).frame(width: 70, alignment: .leading)
                            Text(Fmt.price(v)).font(.system(size: 11, design: .monospaced))
                            if let up = m.rising { Image(systemName: up ? "arrow.up.right" : "arrow.down.right").font(.system(size: 9)).foregroundStyle(up ? Color.vantageGreen : Color.vantageRed) }
                            Spacer()
                            Text(m.pct.map { String(format: "price %+.1f%%", $0 * 100) } ?? "").font(.system(size: 10, design: .monospaced))
                                .foregroundStyle((m.pct ?? 0) >= 0 ? Color.vantageGreen : Color.vantageRed)
                        }
                    }
                }
                if !r.flags.isEmpty {
                    Text(r.flags.joined(separator: " · ")).font(.system(size: 11, weight: .semibold)).foregroundStyle(.orange)
                }
            }
        }
    }

    private func maName(_ k: String) -> String {
        let n = k.dropFirst(3)
        let unit = ["M": "month", "W": "week", "D": "day"][tf] ?? "bar"
        return (k.hasPrefix("ema") ? "EMA " : "SMA ") + n + " \(unit)"
    }

    private func levelsCard(_ a: BDSymbolRead) -> some View {
        BDCard {
            HStack {
                Text("LEVELS").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                Text("bar = sources agreeing").font(.system(size: 9)).foregroundStyle(.secondary)
            }
            let mx = max(a.levels.map(\.strength).max() ?? 1, 1)
            ForEach(a.levels) { l in
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Circle().fill(l.side == "support" ? Color.vantageGreen : Color.vantageRed).frame(width: 6, height: 6)
                        Text(l.hi - l.lo > 0.001 * a.price ? "\(Fmt.price(l.lo))–\(Fmt.price(l.hi))" : Fmt.price(l.price))
                            .font(.system(size: 12, weight: l.strength >= 4 ? .bold : .regular, design: .monospaced))
                        Text(l.dist.map { String(format: "%+.1f%%", $0 * 100) } ?? "").font(.system(size: 10, design: .monospaced)).foregroundStyle(.secondary)
                        Spacer()
                        RoundedRectangle(cornerRadius: 2).fill((l.side == "support" ? Color.vantageGreen : Color.vantageRed).opacity(0.7))
                            .frame(width: 60 * CGFloat(l.strength / mx), height: 6)
                    }
                    Text(l.sources.prefix(4).joined(separator: " · ") + (l.sources.count > 4 ? " +\(l.sources.count - 4)" : ""))
                        .font(.system(size: 9)).foregroundStyle(.secondary).lineLimit(2)
                }
                .padding(.vertical, 2)
                .background(abs(l.dist ?? 1) < 0.003 ? Color.orange.opacity(0.08) : .clear)
            }
        }
    }

    private func sentimentCard(_ s: BDSentiment) -> some View {
        BDCard {
            HStack {
                Text("SENTIMENT").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                Text("\(s.gauge)/100 · \(s.label)").font(.system(size: 12, weight: .bold))
                    .foregroundStyle(s.gauge >= 60 ? Color.orange : s.gauge <= 40 ? Color.secondary : .primary)
            }
            GeometryReader { g in
                ZStack(alignment: .leading) {
                    LinearGradient(colors: [.teal, .gray.opacity(0.4), .orange], startPoint: .leading, endPoint: .trailing)
                        .frame(height: 6).clipShape(Capsule())
                    Circle().fill(Color.white).frame(width: 10, height: 10).offset(x: g.size.width * CGFloat(s.gauge) / 100 - 5)
                }
            }
            .frame(height: 10)
            ForEach(s.notes, id: \.self) { Text("• \($0)").font(.system(size: 11)).foregroundStyle(.secondary) }
        }
    }
}
