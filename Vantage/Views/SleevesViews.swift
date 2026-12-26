//
//  SleevesViews.swift
//  Vantage
//
//  Real money by sleeve — Long / Swing / Income / Bought options + Cash — vs your target split
//  (ibkr_bridge/sleeves.py → bridge_docs 'sleeves'). Targets live in money_settings.sleeve_targets (edited here).
//

import SwiftUI
import Combine
import Supabase

// MARK: - Models

struct BDSleevePos: Decodable, Identifiable {
    var id: String { desc + (account ?? "") }
    let symbol: String
    let desc: String
    let usd: Double
    let account: String?
}
struct BDSleeveWait: Decodable, Identifiable {
    let id: String
    let symbol: String
    let usd: Double
    let type: String?
    let status: String?
}
struct BDSleeve: Decodable, Identifiable {
    var id: String { key }
    let key: String
    let title: String
    let usd: Double
    let pct: Double
    let target: Double
    let gapUsd: Double
    let roomUsd: Double
    let waitingUsd: Double
    let withWaitingPct: Double
    let over: Bool
    let positions: [BDSleevePos]
    let waiting: [BDSleeveWait]
}
struct BDSleeveCash: Decodable {
    let usd: Double
    let pct: Double
    let target: Double
    let afterWaitingUsd: Double?
    let reserveUsd: Double?
}
struct BDSleeves: Decodable {
    let asOf: String?
    let total: Double
    let targets: [String: Double]
    let sleeves: [BDSleeve]
    let cash: BDSleeveCash
    let notes: [String]
    let headline: String?
    let together: BDTogether?
}
/// What moves together (server corrisk.py): groups of holdings + waiting orders whose daily moves correlate.
struct BDTogetherGroup: Decodable, Identifiable {
    var id: String { members.joined(separator: ",") }
    let name: String
    let members: [String]
    let usd: Double
    let pct: Double
    let heldPct: Double?
    let avgCorr: Double?
    let over: Bool
}
struct BDWeekLoss: Decodable { let usd: Double; let pct: Double; let cap: Double }
struct BDTogetherCaps: Decodable { let group: Double; let week: Double; let link: Double }
struct BDTogether: Decodable {
    let groups: [BDTogetherGroup]
    let weekLoss: BDWeekLoss?
    let caps: BDTogetherCaps?
}

let sleeveOrder = ["long", "swing", "income", "options", "cash"]

func sleeveColor(_ key: String) -> Color {
    switch key {
    case "long": return Color.white.opacity(0.85)       // shades of grey; red/green only for over / room
    case "swing": return Color.white.opacity(0.6)
    case "income": return Color.white.opacity(0.42)
    case "options": return Color.white.opacity(0.28)
    default: return Color.white.opacity(0.15)
    }
}

func sleeveTitle(_ key: String) -> String {
    switch key {
    case "long": return "Long"
    case "swing": return "Swing"
    case "income": return "Income"
    case "options": return "Bought options"
    case "cash": return "Cash"
    default: return key.capitalized
    }
}

private func sleeveHint(_ key: String) -> String {
    switch key {
    case "long": return "Funds and shares held for years"
    case "swing": return "Shares held for days to weeks"
    case "income": return "Cash tied up by sold options"
    case "options": return "Calls and puts bought"
    default: return "Kept free"
    }
}

/// "$2.1K", "$950", "$1.2M"
func kUsd(_ v: Double) -> String {
    let a = abs(v)
    let s: String
    if a >= 1_000_000 { s = String(format: "$%.1fM", a / 1_000_000) }
    else if a >= 10_000 { s = String(format: "$%.0fK", a / 1_000) }
    else if a >= 1_000 { s = String(format: "$%.1fK", a / 1_000) }
    else { s = String(format: "$%.0f", a) }
    return v < 0 ? "-" + s : s
}

private func pctText(_ v: Double) -> String { String(format: "%.0f%%", v * 100) }

// MARK: - Store

@MainActor
final class SleevesStore: ObservableObject {
    static let shared = SleevesStore()
    @Published private(set) var doc: BDSleeves?
    @Published private(set) var updated: Date?
    @Published private(set) var savedTargets: [String: Double]?
    @Published var saveError: String?
    private struct Row: Decodable { let doc: BDSleeves; let updated_at: String? }
    private struct SettingsRow: Decodable { let sleeve_targets: [String: Double]? }

    /// Targets as whole percents (the owner's saved split, else what the server used).
    var targetPercents: [String: Int] {
        let src = savedTargets ?? doc?.targets ?? [:]
        var out: [String: Int] = [:]
        for k in sleeveOrder { let v = src[k] ?? 0; out[k] = Int((v > 1 ? v : v * 100).rounded()) }
        return out
    }

    func load() async {
        let client = SupabaseConfig.client
        let rows: [Row]? = try? await client.from("bridge_docs")
            .select("doc,updated_at").eq("kind", value: "sleeves").limit(1).execute().value
        if let r = rows?.first { doc = r.doc; updated = r.updated_at.flatMap { parseISO($0) } }
        let s: [SettingsRow]? = try? await client.from("money_settings").select("sleeve_targets").limit(1).execute().value
        if let t = s?.first?.sleeve_targets { savedTargets = t }
    }

    /// Saves the split (whole percents summing to 100). The server picks it up within a minute.
    func save(_ pct: [String: Int]) async -> Bool {
        struct DTO: Encodable { let user_id: String; let sleeve_targets: [String: Double]; let updated_at: String }
        do {
            let uid = try await SupabaseConfig.userId().uuidString.lowercased()
            let t = Dictionary(uniqueKeysWithValues: sleeveOrder.map { ($0, Double(pct[$0] ?? 0) / 100) })
            try await SupabaseConfig.client.from("money_settings")
                .upsert(DTO(user_id: uid, sleeve_targets: t, updated_at: ISO8601DateFormatter().string(from: Date())),
                        onConflict: "user_id")
                .execute()
            savedTargets = t
            saveError = nil
            return true
        } catch {
            saveError = "Couldn't save the split — check you're signed in."
            return false
        }
    }
}

// MARK: - Bar

/// One stacked bar: each sleeve's share now (waiting orders lighter), white ticks = where the targets end.
struct SleeveBar: View {
    let d: BDSleeves
    var body: some View {
        GeometryReader { g in
            let w = g.size.width
            let parts: [BarPart] = d.sleeves.map { BarPart(key: $0.key, now: $0.pct, waiting: d.total > 0 ? $0.waitingUsd / d.total : 0) }
                + [BarPart(key: "cash", now: max(0, d.cash.pct - partsWaiting(d)), waiting: 0)]
            let sum = max(1, parts.reduce(0) { $0 + $1.now + $1.waiting })
            ZStack(alignment: .leading) {
                HStack(spacing: 1) {
                    ForEach(parts) { p in
                        HStack(spacing: 0) {
                            Rectangle().fill(sleeveColor(p.key)).frame(width: max(0, w * p.now / sum))
                            Rectangle().fill(sleeveColor(p.key).opacity(0.4)).frame(width: max(0, w * p.waiting / sum))
                        }
                    }
                }
                ForEach(Array(cumTargets(d).enumerated()), id: \.offset) { _, x in
                    Rectangle().fill(Color.white.opacity(0.85)).frame(width: 1.5, height: 18).offset(x: w * x - 0.75)
                }
            }
        }
        .frame(height: 14)
        .clipShape(RoundedRectangle(cornerRadius: 4))
    }

    private struct BarPart: Identifiable { var id: String { key }; let key: String; let now: Double; let waiting: Double }

    private func partsWaiting(_ d: BDSleeves) -> Double {
        d.total > 0 ? d.sleeves.reduce(0) { $0 + $1.waitingUsd } / d.total : 0
    }
    private func cumTargets(_ d: BDSleeves) -> [Double] {
        var acc = 0.0, out: [Double] = []
        for s in d.sleeves { acc += s.target; out.append(min(1, acc)) }
        return out
    }
}

private struct GapChip: View {
    let s: BDSleeve
    var body: some View {
        let text = s.over ? "over by \(pctText(s.pct - s.target))" : s.roomUsd >= 50 ? "+\(kUsd(s.roomUsd)) room" : "full"
        let color: Color = s.over ? Color.vantageRed : s.roomUsd >= 50 ? Color.vantageGreen : Color.secondary
        Text(text).font(.system(size: 10, weight: .bold))
            .padding(.horizontal, 7).padding(.vertical, 3)
            .background(color.opacity(0.15)).foregroundStyle(color).clipShape(Capsule())
    }
}

// MARK: - Card (Strategies dashboard)

struct SleevesCard: View {
    @ObservedObject private var store = SleevesStore.shared

    var body: some View {
        NavigationLink { SleevesView() } label: {
            BDCard {
                HStack {
                    Text("MONEY BY SLEEVE").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                    Spacer()
                    if let d = store.doc {
                        Text(Fmt.money(d.total)).font(.system(size: 12, weight: .semibold, design: .monospaced))
                    }
                    Image(systemName: "chevron.right").font(.system(size: 11)).foregroundStyle(.secondary)
                }
                if let d = store.doc, d.total > 0 {
                    SleeveBar(d: d)
                    VStack(spacing: 6) {
                        ForEach(d.sleeves) { s in row(s) }
                    }
                    if let n = d.notes.first {
                        Text(n).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(2)
                    }
                } else if store.doc == nil {
                    ProgressView().frame(maxWidth: .infinity)
                } else {
                    Text(accountText("Waiting for the real accounts.")).font(.system(size: 12)).foregroundStyle(.secondary)
                }
            }
        }
        .buttonStyle(.plain)
        .task { await store.load() }
    }

    private func row(_ s: BDSleeve) -> some View {
        HStack(spacing: 8) {
            Circle().fill(sleeveColor(s.key)).frame(width: 8, height: 8)
            Text(s.title).font(.system(size: 13, weight: .semibold)).frame(width: 60, alignment: .leading)
            Text(kUsd(s.usd)).font(.system(size: 12, design: .monospaced)).frame(width: 60, alignment: .trailing)
            Text(pctText(s.pct)).font(.system(size: 12, weight: .bold, design: .monospaced)).frame(width: 38, alignment: .trailing)
            Text("of \(pctText(s.target))").font(.system(size: 11)).foregroundStyle(.secondary)
            Spacer(minLength: 4)
            GapChip(s: s)
        }
    }
}

// MARK: - Detail

struct SleevesView: View {
    @ObservedObject private var store = SleevesStore.shared
    @State private var edit: [String: Int] = [:]
    @State private var editing = false
    @State private var saving = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let d = store.doc {
                    BDCard {
                        HStack(alignment: .firstTextBaseline) {
                            Text(Fmt.money(d.total)).font(.system(size: 22, weight: .heavy, design: .monospaced))
                            Text(accountText("real money")).font(.system(size: 12)).foregroundStyle(.secondary)
                            Spacer()
                            if let u = store.updated {
                                Text(u, format: .relative(presentation: .named)).font(.system(size: 10)).foregroundStyle(.secondary)
                            }
                        }
                        SleeveBar(d: d)
                        Text("Bars = now (lighter = waiting orders); white ticks = your targets.")
                            .font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                    ForEach(d.notes, id: \.self) { n in
                        Text(n).font(.system(size: 12)).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                    }
                    if let t = d.together, !t.groups.isEmpty || t.weekLoss != nil { togetherCard(t) }
                    ForEach(d.sleeves) { s in sleeveCard(s, total: d.total) }
                    cashCard(d)
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                }
                targetsCard
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Money by sleeve")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load() }
        .task { await store.load() }
    }

    private func togetherCard(_ t: BDTogether) -> some View {
        let cap = t.caps?.group ?? 0.4
        let shown = t.groups.filter { $0.members.count > 1 || $0.pct >= 0.1 }.prefix(5)
        let anyOver = t.groups.contains(where: { $0.over })
        return BDCard(stroke: anyOver ? Color.vantageRed.opacity(0.5) : .vantageBorder) {
            HStack {
                Text("Moves together").font(.system(size: 15, weight: .bold))
                Spacer()
                if let w = t.weekLoss {
                    Text("Bad week ≈ \(kUsd(w.usd)) · \(pctText(w.pct))")
                        .font(.system(size: 11, weight: .semibold, design: .monospaced))
                        .foregroundStyle(w.pct > w.cap ? Color.vantageRed : .secondary)
                }
            }
            Text(accountText("One group ≤ \(pctText(cap)) of real money; buys that break it are cut."))
                .font(.system(size: 11)).foregroundStyle(.secondary)
            ForEach(Array(shown)) { g in
                VStack(alignment: .leading, spacing: 3) {
                    HStack {
                        Text(g.name).font(.system(size: 13, weight: .semibold)).lineLimit(1)
                        Spacer()
                        Text(pctText(g.pct)).font(.system(size: 13, weight: .bold, design: .monospaced))
                            .foregroundStyle(g.over ? Color.vantageRed : .primary)
                    }
                    GeometryReader { geo in
                        ZStack(alignment: .leading) {
                            Capsule().fill(Color.white.opacity(0.08))
                            Capsule().fill(g.over ? Color.vantageRed : Color.white.opacity(0.5))
                                .frame(width: geo.size.width * min(1, g.pct / max(cap * 1.5, 0.01)))
                            Rectangle().fill(Color.white.opacity(0.7)).frame(width: 1.5)
                                .offset(x: geo.size.width * (1 / 1.5))
                        }
                    }.frame(height: 6)
                    Text(g.members.prefix(8).joined(separator: " · ")
                         + (g.avgCorr.map { String(format: "  ·  ρ %.2f", $0) } ?? ""))
                        .font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary).lineLimit(2)
                }
            }
        }
    }

    private func sleeveCard(_ s: BDSleeve, total: Double) -> some View {
        BDCard(stroke: s.over ? Color.vantageRed.opacity(0.5) : .vantageBorder) {
            HStack(spacing: 8) {
                Circle().fill(sleeveColor(s.key)).frame(width: 9, height: 9)
                Text(s.title).font(.system(size: 15, weight: .bold))
                Spacer()
                GapChip(s: s)
            }
            Text(sleeveHint(s.key)).font(.system(size: 11)).foregroundStyle(.secondary)
            HStack(spacing: 16) {
                stat("Now", "\(kUsd(s.usd)) · \(pctText(s.pct))")
                stat("Target", "\(kUsd(s.target * total)) · \(pctText(s.target))")
                if s.waitingUsd > 0 { stat("With waiting", pctText(s.withWaitingPct)) }
            }
            if !s.positions.isEmpty {
                VStack(spacing: 4) { ForEach(s.positions.prefix(12)) { p in posRow(p) } }
            }
            if s.over {                                            // over target -> a trim plan, the owner's tap
                AskClaudePill(label: "Trim plan", icon: "scissors",
                              note: "My \(s.title) sleeve is \(pctText(s.pct)) vs a \(pctText(s.target)) target. Propose trims to bring it back (sells wait for my tap); keep the best holdings and say why.",
                              tone: .orange)
            }
            if !s.waiting.isEmpty {
                Text("WAITING IN ORDERS").font(.system(size: 9, weight: .heavy)).foregroundStyle(.secondary).padding(.top, 2)
                VStack(spacing: 4) {
                    ForEach(s.waiting) { w in
                        HStack {
                            Text(w.symbol).font(.system(size: 12, weight: .semibold, design: .monospaced))
                            Text(waitLabel(w.type)).font(.system(size: 11)).foregroundStyle(.secondary)
                            Spacer()
                            Text(kUsd(w.usd)).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                        }
                    }
                }
            }
        }
    }

    private func cashCard(_ d: BDSleeves) -> some View {
        BDCard {
            HStack(spacing: 8) {
                Circle().fill(sleeveColor("cash")).frame(width: 9, height: 9)
                Text("Cash").font(.system(size: 15, weight: .bold))
                Spacer()
                Text("\(kUsd(d.cash.usd)) · \(pctText(d.cash.pct))").font(.system(size: 13, design: .monospaced))
            }
            Text("Target \(pctText(d.cash.target)) is kept free — new buys never spend it. It can differ from your split below.")
                .font(.system(size: 11)).foregroundStyle(.secondary)
            if let a = d.cash.afterWaitingUsd {
                Text("After the waiting orders: \(kUsd(a))").font(.system(size: 11)).foregroundStyle(a < (d.cash.reserveUsd ?? 0) ? Color.orange : Color.secondary)
            }
        }
    }

    private var targetsCard: some View {
        BDCard {
            HStack {
                Text("YOUR SPLIT").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                Button(editing ? "Cancel" : "Edit") {
                    if !editing { edit = store.targetPercents }
                    editing.toggle()
                }
                .font(.system(size: 12, weight: .semibold))
            }
            if editing {
                ForEach(sleeveOrder, id: \.self) { k in
                    Stepper(value: Binding(get: { edit[k] ?? 0 }, set: { edit[k] = $0 }), in: 0...100, step: 5) {
                        HStack {
                            Circle().fill(sleeveColor(k)).frame(width: 8, height: 8)
                            Text(sleeveTitle(k)).font(.system(size: 13))
                            Spacer()
                            Text("\(edit[k] ?? 0)%").font(.system(size: 13, weight: .bold, design: .monospaced))
                        }
                    }
                }
                let sum = sleeveOrder.reduce(0) { $0 + (edit[$1] ?? 0) }
                HStack {
                    Text("Total \(sum)%").font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(sum == 100 ? Color.secondary : Color.vantageRed)
                    Spacer()
                    Button {
                        saving = true
                        Task {
                            if await store.save(edit) { editing = false }
                            saving = false
                        }
                    } label: {
                        if saving { ProgressView().controlSize(.small) } else { Text("Save").font(.system(size: 13, weight: .semibold)) }
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(sum != 100 || saving)
                }
                if let e = store.saveError { Text(e).font(.system(size: 11)).foregroundStyle(Color.vantageRed) }
            } else {
                let t = store.targetPercents
                HStack(spacing: 10) {
                    ForEach(sleeveOrder, id: \.self) { k in
                        VStack(spacing: 2) {
                            Text("\(t[k] ?? 0)%").font(.system(size: 14, weight: .bold, design: .monospaced))
                            Text(sleeveTitle(k)).font(.system(size: 10)).foregroundStyle(.secondary)
                        }
                        .frame(maxWidth: .infinity)
                    }
                }
                Text("New buys go into a sleeve only while it is under its share.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
    }

    private func stat(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label).font(.system(size: 10)).foregroundStyle(.secondary)
            Text(value).font(.system(size: 12, weight: .semibold, design: .monospaced))
        }
    }

    private func posRow(_ p: BDSleevePos) -> some View {
        TickerLink(symbol: p.symbol) { HStack {
            Text(prettyContracts(p.desc)).font(.system(size: 12, design: .monospaced)).lineLimit(1)
            if let a = p.account, a != "active" {
                Text(a == "longterm" ? "Long-term" : a.capitalized).font(.system(size: 10)).foregroundStyle(.secondary)
            }
            Spacer()
            Text(kUsd(p.usd)).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
            Image(systemName: "chevron.right").font(.system(size: 10)).foregroundStyle(.tertiary)
        }.contentShape(Rectangle()) }
    }


    private func waitLabel(_ t: String?) -> String {
        switch t {
        case "stock_buy": return "buy"
        case "option_buy": return "buy option"
        case "csp_open": return "sell put"
        case "cc_open": return "sell call"
        case "put_spread_open": return "put spread"
        case "debit_spread_open": return "debit spread"
        default: return ""
        }
    }
}
