//
//  CheckTradeViews.swift
//  Vantage
//
//  Check a trade: helps the owner decide whether to take a trade (day trade, swing or long term).
//  Ticker and/or a screenshot of an alert + how long the owner would hold it
//  -> server tradecheck.py (request kind 'check_trade' -> doc 'trade_checks') -> TAKE IT / WAIT FOR A PRICE / SKIP,
//  a score, the plan with the worst case, checks for that hold time, the owner's own record and rules, total risk.
//  "Prepare the order" (kind 'check_order') makes a REAL proposal that still waits for the owner's tap in Orders.
//  Monochrome; green / orange / red only for the verdict, pass / fail and money.
//

import SwiftUI
import PhotosUI
import Combine
import Supabase

// MARK: - Model (lenient)

struct LNum: Decodable {
    let v: Double?
    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if let d = try? c.decode(Double.self) { v = d }
        else if let s = try? c.decode(String.self) { v = Double(s.filter { "0123456789.-".contains($0) }) }
        else { v = nil }
    }
}

/// All real trades together with this one, if every stop hits (server heat.py).
struct TCHeat: Decodable {
    let beforeUsd: Double?
    let beforePct: Double?
    let thisUsd: Double?
    let afterUsd: Double?
    let afterPct: Double?
    let gapUsd: Double?
    let gapPct: Double?
    let capPct: Double?
    let roomUsd: Double?
    let fitQty: Int?
}

struct TCItem: Decodable, Hashable { let name: String?; let ok: Bool?; let text: String? }
struct TCRule: Decodable, Hashable { let rule: String?; let ok: Bool?; let why: String? }
struct TCWorst: Decodable { let usd: Double?; let stopUsd: Double?; let gapUsd: Double?; let why: String? }
struct TCGrade: Decodable { let right: Bool?; let outcome: String?; let ret: Double? }
struct TCAlert: Decodable { let text: String?; let contract: String? }

struct TCPlan: Decodable {
    let side: String?
    let entry: Double?
    let stop: Double?
    let targets: [Double]
    let rr: Double?
    let qty: Int?
    let cost: Double?
    let riskUsd: Double?
    let riskPct: Double?
    let sizeWhy: String?
    let worst: TCWorst?
    let heat: TCHeat?
    init(from decoder: Decoder) throws {
        enum K: String, CodingKey { case side, entry, stop, targets, rr, qty, cost, riskUsd, riskPct, sizeWhy, worst, heat }
        let c = try decoder.container(keyedBy: K.self)
        side = try? c.decode(String.self, forKey: .side)
        entry = (try? c.decode(LNum.self, forKey: .entry))?.v
        stop = (try? c.decode(LNum.self, forKey: .stop))?.v
        targets = ((try? c.decode([LNum].self, forKey: .targets)) ?? []).compactMap(\.v)
        rr = (try? c.decode(LNum.self, forKey: .rr))?.v
        qty = (try? c.decode(LNum.self, forKey: .qty))?.v.map { Int($0) }
        cost = (try? c.decode(LNum.self, forKey: .cost))?.v
        riskUsd = (try? c.decode(LNum.self, forKey: .riskUsd))?.v
        riskPct = (try? c.decode(LNum.self, forKey: .riskPct))?.v
        sizeWhy = try? c.decode(String.self, forKey: .sizeWhy)
        worst = try? c.decode(TCWorst.self, forKey: .worst)
        heat = try? c.decode(TCHeat.self, forKey: .heat)
    }
}

struct TradeCheck: Decodable, Identifiable {
    let id: String
    let symbol: String
    let horizon: String
    let horizonLabel: String?
    let asOf: String?
    let price: Double?
    let chg: Double?
    let side: String?
    let verdict: String
    let score: Int
    let conviction: String?
    let headline: String?
    let why: [String]
    let risks: [String]
    let waitFor: String?
    let wrongIf: String?
    let rules: [TCRule]
    let plan: TCPlan?
    let checks: [TCItem]
    let recordLines: [String]
    let claudeError: String?
    let grade: TCGrade?
    let alert: TCAlert?
    let note: String?

    init(from decoder: Decoder) throws {
        enum K: String, CodingKey { case id, symbol, horizon, horizonLabel, asOf, price, chg, side, verdict, score, conviction,
                                    headline, why, risks, waitFor, wrongIf, rules, plan, checks, recordLines, claudeError,
                                    grade, alert, note }
        let c = try decoder.container(keyedBy: K.self)
        id = try c.decode(String.self, forKey: .id)
        symbol = (try? c.decode(String.self, forKey: .symbol)) ?? "?"
        horizon = (try? c.decode(String.self, forKey: .horizon)) ?? "swing"
        horizonLabel = try? c.decode(String.self, forKey: .horizonLabel)
        asOf = try? c.decode(String.self, forKey: .asOf)
        price = (try? c.decode(LNum.self, forKey: .price))?.v
        chg = (try? c.decode(LNum.self, forKey: .chg))?.v
        side = try? c.decode(String.self, forKey: .side)
        verdict = (try? c.decode(String.self, forKey: .verdict)) ?? "wait"
        score = Int((try? c.decode(LNum.self, forKey: .score))?.v ?? 0)
        conviction = try? c.decode(String.self, forKey: .conviction)
        headline = try? c.decode(String.self, forKey: .headline)
        why = (try? c.decode([String].self, forKey: .why)) ?? []
        risks = (try? c.decode([String].self, forKey: .risks)) ?? []
        waitFor = try? c.decode(String.self, forKey: .waitFor)
        wrongIf = try? c.decode(String.self, forKey: .wrongIf)
        rules = (try? c.decode([TCRule].self, forKey: .rules)) ?? []
        plan = try? c.decode(TCPlan.self, forKey: .plan)
        checks = (try? c.decode([TCItem].self, forKey: .checks)) ?? []
        recordLines = (try? c.decode([String].self, forKey: .recordLines)) ?? []
        claudeError = try? c.decode(String.self, forKey: .claudeError)
        grade = try? c.decode(TCGrade.self, forKey: .grade)
        alert = try? c.decode(TCAlert.self, forKey: .alert)
        note = try? c.decode(String.self, forKey: .note)
    }

    var verdictWord: String {
        switch verdict { case "take": return "Take it"; case "skip": return "Skip"; default: return "Wait for a price" }
    }
    var verdictColor: Color {
        switch verdict { case "take": return .vantageGreen; case "skip": return .vantageRed; default: return .orange }
    }
    var canOrder: Bool { verdict != "skip" && (side ?? "long") == "long" && plan?.entry != nil && plan?.stop != nil }
}

private struct LossyCheck: Decodable {
    let c: TradeCheck?
    init(from decoder: Decoder) throws { c = try? TradeCheck(from: decoder) }
}

struct TCRate: Decodable { let n: Int?; let right: Int? }
struct TCRecord: Decodable {
    let line: String?
    let byVerdict: [String: TCRate]?
    let byHorizon: [String: TCRate]?
    let open: Int?
}

private struct BDTradeChecks: Decodable {
    let checks: [TradeCheck]
    let record: TCRecord?
    init(from decoder: Decoder) throws {
        enum K: String, CodingKey { case checks, record }
        let c = try decoder.container(keyedBy: K.self)
        checks = ((try? c.decode([LossyCheck].self, forKey: .checks)) ?? []).compactMap(\.c)
        record = try? c.decode(TCRecord.self, forKey: .record)
    }
}

// MARK: - Store

@MainActor
final class TradeCheckStore: ObservableObject {
    static let shared = TradeCheckStore()
    @Published private(set) var checks: [TradeCheck] = []
    @Published private(set) var record: TCRecord?
    @Published private(set) var working: String?          // what is being checked right now
    @Published var error: String?
    @Published var currentId: String?
    private var updatedAt: String?
    private struct Age: Decodable { let updated_at: String }
    private struct Row: Decodable { let doc: BDTradeChecks }

    func load() async {
        let client = SupabaseConfig.client
        guard let a: [Age] = try? await client.from("bridge_docs").select("updated_at")
            .eq("kind", value: "trade_checks").limit(1).execute().value, let u = a.first?.updated_at else { return }
        guard u != updatedAt else { return }
        guard let r: [Row] = try? await client.from("bridge_docs").select("doc")
            .eq("kind", value: "trade_checks").limit(1).execute().value, let d = r.first?.doc else { return }
        updatedAt = u
        checks = d.checks
        record = d.record
    }

    func check(symbol: String, horizon: String, note: String, image: Data?) async {
        guard working == nil else { return }
        let sym = symbol.uppercased().trimmingCharacters(in: .whitespaces)
        working = sym.isEmpty ? "the screenshot" : sym
        error = nil
        let out = await BridgeAsk.run(kind: "check_trade", symbol: sym.isEmpty ? "IMAGE" : sym,
                                      note: "\(horizon)|\(note)", timeout: 240, image: image.map { $0.base64EncodedString() })
        working = nil
        if out.ok {
            currentId = out.message.split(separator: "|").first.map(String.init)
            await load()
        } else {
            error = out.message
        }
    }

    /// "Prepare the order" -> a REAL proposal that waits for the owner's tap in Orders.
    func prepare(_ c: TradeCheck) async -> BridgeAsk.Outcome {
        await BridgeAsk.run(kind: "check_order", symbol: c.symbol, note: c.id, timeout: 90)
    }

    var current: TradeCheck? { currentId.flatMap { id in checks.first { $0.id == id } } }
}

// MARK: - Entry card (Today / Ideas)

struct CheckTradeCard: View {
    var body: some View {
        NavigationLink { CheckTradeView() } label: {
            HStack(spacing: 14) {
                IconBadge(icon: "checkmark.shield", size: 44)
                VStack(alignment: .leading, spacing: 3) {
                    Text("Check a trade").font(.system(size: 17, weight: .bold))
                    Text("Ticker or an alert screenshot → take it, wait or skip")
                        .font(.system(size: 13)).foregroundStyle(.secondary)
                }
                Spacer()
                Image(systemName: "chevron.right").font(.system(size: 13, weight: .semibold)).foregroundStyle(.tertiary)
            }
            .vCard()
        }
        .buttonStyle(.plain)
    }
}

// MARK: - Page

private let horizons: [(key: String, label: String, hint: String)] = [
    ("day", "Day", "out by the close"), ("swing", "Swing", "days–weeks"), ("long", "Long", "months"),
]

struct CheckTradeView: View {
    var prefill: String = ""
    @ObservedObject private var store = TradeCheckStore.shared
    @AppStorage("vantage.check.horizon") private var horizon = "swing"
    @State private var symbol = ""
    @State private var note = ""
    @State private var picked: PhotosPickerItem?
    @State private var image: Data?
    @FocusState private var focused: Bool

    private var canCheck: Bool {
        store.working == nil && (!symbol.trimmingCharacters(in: .whitespaces).isEmpty || image != nil)
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("Check a trade").font(.system(size: 32, weight: .bold)).padding(.top, 4)
                input
                if let w = store.working { workingCard(w) }
                if let e = store.error {
                    Text(e).font(.system(size: 14)).foregroundStyle(Color.vantageRed).vCard(.vantageRed)
                }
                if let c = store.current, store.working == nil {
                    CheckResultView(check: c)
                }
                history
            }
            .padding(.horizontal, 16).padding(.bottom, 30)
            .readableWidth()
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("")
        .navigationBarTitleDisplayMode(.inline)
        .keyboardDone($focused)
        .task {
            if symbol.isEmpty, !prefill.isEmpty { symbol = prefill }
            await store.load()
        }
        .vantageRefresh { await store.load() }
        .onChange(of: picked) { _, item in
            guard let item else { return }
            Task { if let raw = try? await item.loadTransferable(type: Data.self) { image = chatJPEG(raw) } }
        }
    }

    private var input: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                TextField("Ticker", text: $symbol)
                    .font(.system(size: 28, weight: .bold, design: .monospaced))
                    .tickerInput().focused($focused)
                    .onSubmit { go() }
                PhotosPicker(selection: $picked, matching: .images) {
                    Group {
                        if let d = image, let img = chatThumb(d) {
                            img.resizable().scaledToFill().frame(width: 44, height: 44).clipShape(RoundedRectangle(cornerRadius: 10))
                        } else {
                            Image(systemName: "photo.badge.plus").font(.system(size: 19)).frame(width: 44, height: 44)
                                .background(Color.white.opacity(0.07), in: RoundedRectangle(cornerRadius: 10))
                        }
                    }
                }
                .buttonStyle(.plain).foregroundStyle(.secondary)
                if image != nil {
                    Button { image = nil; picked = nil } label: {
                        Image(systemName: "xmark.circle.fill").font(.system(size: 18)).foregroundStyle(.secondary)
                    }
                    .buttonStyle(.plain)
                }
            }
            Text("HOW LONG WOULD YOU HOLD IT").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
            HStack(spacing: 8) {
                ForEach(horizons, id: \.key) { h in
                    Button { horizon = h.key } label: {
                        VStack(spacing: 2) {
                            Text(h.label).font(.system(size: 15, weight: .bold))
                            Text(h.hint).font(.system(size: 10)).lineLimit(1).minimumScaleFactor(0.7)
                        }
                        .frame(maxWidth: .infinity, minHeight: 50)
                        .foregroundStyle(horizon == h.key ? Color.black : Color.primary)
                        .background(horizon == h.key ? Color.white : Color.white.opacity(0.06), in: RoundedRectangle(cornerRadius: 14))
                    }
                    .buttonStyle(.plain)
                }
            }
            TextField("Anything to add — your entry, your idea… (optional)", text: $note, axis: .vertical)
                .font(.system(size: 15)).lineLimit(1...4).focused($focused)
                .padding(12).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 12))
            VPrimaryButton(title: "Check it", icon: "checkmark.shield", busy: store.working != nil) { go() }
                .opacity(canCheck || store.working != nil ? 1 : 0.4)
                .disabled(!canCheck)
        }
        .vCard()
    }

    private func go() {
        guard canCheck else { return }
        focused = false
        let s = symbol, n = note, i = image
        Task { await store.check(symbol: s, horizon: horizon, note: n, image: i) }
    }

    private func workingCard(_ w: String) -> some View {
        HStack(spacing: 14) {
            ProgressView()
            VStack(alignment: .leading, spacing: 3) {
                Text("Checking \(w)").font(.system(size: 16, weight: .bold))
                Text("Chart, levels, business, events, your record, your rules, total risk, then Claude — about a minute.")
                    .font(.system(size: 13)).foregroundStyle(.secondary)
            }
        }
        .vCard()
    }

    @ViewBuilder private var history: some View {
        let past = store.checks.filter { $0.id != store.currentId }
        if !past.isEmpty || store.record?.line != nil {
            VSectionHeader(title: "Earlier checks", subtitle: store.record?.line)
            ForEach(past.prefix(15)) { c in
                Button { store.currentId = c.id } label: { CheckRow(check: c) }.buttonStyle(.plain)
            }
        }
    }
}

/// One past check: symbol, hold time, verdict, and how it turned out.
struct CheckRow: View {
    let check: TradeCheck
    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 8) {
                    Text(check.symbol).font(.system(size: 17, weight: .bold, design: .monospaced))
                    VPill(text: check.horizonLabel ?? check.horizon.capitalized)
                }
                Text(check.headline ?? "").font(.system(size: 13)).foregroundStyle(.secondary).lineLimit(1)
            }
            Spacer()
            VStack(alignment: .trailing, spacing: 3) {
                Text(check.verdictWord).font(.system(size: 14, weight: .bold)).foregroundStyle(check.verdictColor)
                if let g = check.grade, let r = g.right {
                    Label(r ? "called right" : "called wrong", systemImage: r ? "checkmark" : "xmark")
                        .font(.system(size: 11, weight: .semibold)).foregroundStyle(r ? Color.vantageGreen : Color.vantageRed)
                } else {
                    Text(shortStamp(check.asOf)).font(.system(size: 11)).foregroundStyle(.tertiary)
                }
            }
        }
        .vCard(nil, padding: 14)
    }
}

// MARK: - Result

struct CheckResultView: View {
    let check: TradeCheck
    @State private var confirm = false
    @State private var sending = false
    @State private var sent: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            hero
            if let p = check.plan, p.entry != nil { planCard(p) }
            if let w = check.wrongIf, !w.isEmpty { line("Wrong if", w, icon: "xmark.octagon") }
            if check.verdict == "wait", let w = check.waitFor, !w.isEmpty { line("Wait for", w, icon: "clock") }
            bullets("Why it can work", check.why)
            bullets("What can go wrong", check.risks)
            checksCard
            if !check.recordLines.isEmpty { recordCard }
            if !check.rules.isEmpty { rulesCard }
            if let h = check.plan?.heat, let a = h.afterPct { heatCard(h, after: a) }
            actions
        }
    }

    private var hero: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                Text(check.symbol).font(.system(size: 15, weight: .bold, design: .monospaced)).foregroundStyle(.secondary)
                if let p = check.price { Text(Fmt.price(p)).font(.system(size: 15, weight: .semibold, design: .rounded)).foregroundStyle(.secondary) }
                if let c = check.chg {
                    Text(String(format: "%+.2f%%", c * 100)).font(.system(size: 13, weight: .bold)).foregroundStyle(Fmt.pnlColor(c))
                }
                Spacer()
                VPill(text: check.horizonLabel ?? check.horizon.capitalized)
            }
            HStack(alignment: .center, spacing: 16) {
                VStack(alignment: .leading, spacing: 6) {
                    Text(check.verdictWord).font(.system(size: 38, weight: .heavy, design: .rounded))
                        .foregroundStyle(check.verdictColor).lineLimit(1).minimumScaleFactor(0.6)
                    if let c = check.conviction { Text("\(c.capitalized) conviction").font(.system(size: 13)).foregroundStyle(.secondary) }
                }
                Spacer()
                ScoreRing(score: check.score, color: check.verdictColor, size: 72)
            }
            if let h = check.headline {
                Text(h).font(.system(size: 17, weight: .medium)).fixedSize(horizontal: false, vertical: true)
            }
            if let a = check.alert?.text, !a.isEmpty {
                Text("Alert: \(a)")
                    .font(.system(size: 13)).foregroundStyle(.secondary)
            }
            if let e = check.claudeError, !e.isEmpty {
                Text("Claude didn't answer — this is the engine's checks alone.").font(.system(size: 12)).foregroundStyle(.orange)
            }
        }
        .vCard(check.verdictColor)
    }

    private func planCard(_ p: TCPlan) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("THE PLAN").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                Spacer()
                if let rr = p.rr { Text(String(format: "%.1f : 1", rr)).font(.system(size: 13, weight: .bold, design: .rounded)) }
            }
            HStack(spacing: 8) {
                box("Entry", Fmt.price(p.entry), nil)
                box("Stop", Fmt.price(p.stop), p.entry.flatMap { e in p.stop.map { String(format: "%.1f%%", ($0 / e - 1) * 100) } })
                box("Target", Fmt.price(p.targets.first), p.entry.flatMap { e in p.targets.first.map { String(format: "+%.1f%%", ($0 / e - 1) * 100) } })
                box("Size", p.qty.map { "\($0)" } ?? "—", p.cost.map { Fmt.money($0) })
            }
            if let e = p.entry, let s = p.stop {
                PriceLadder(now: check.price, entry: e, stop: s, targets: p.targets).frame(height: 56)
            }
            VStack(alignment: .leading, spacing: 6) {
                if let r = p.riskUsd {
                    HStack {
                        Text("If the stop hits").font(.system(size: 14)).foregroundStyle(.secondary)
                        Spacer()
                        Text(Fmt.money(-r) + (p.riskPct.map { String(format: " · %.1f%%", $0 * 100) } ?? ""))
                            .font(.system(size: 15, weight: .bold, design: .rounded)).foregroundStyle(Color.vantageRed)
                    }
                }
                if let w = p.worst, let u = w.usd {
                    HStack(alignment: .firstTextBaseline) {
                        Text("Worst case").font(.system(size: 14)).foregroundStyle(.secondary)
                        Spacer()
                        Text(Fmt.money(-u)).font(.system(size: 15, weight: .bold, design: .rounded)).foregroundStyle(Color.vantageRed)
                    }
                    if let why = w.why { Text(why).font(.system(size: 12)).foregroundStyle(.tertiary) }
                }
                if let sw = p.sizeWhy { Text(sw).font(.system(size: 12)).foregroundStyle(.tertiary).lineLimit(3) }
            }
        }
        .vCard()
    }

    private func box(_ t: String, _ v: String, _ sub: String?) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(t.uppercased()).font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
            Text(v).font(.system(size: 18, weight: .bold, design: .rounded)).lineLimit(1).minimumScaleFactor(0.6)
            Text(sub ?? " ").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary).lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 12))
    }

    private func line(_ t: String, _ v: String, icon: String) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: icon).font(.system(size: 16, weight: .semibold)).foregroundStyle(.secondary).frame(width: 22)
            VStack(alignment: .leading, spacing: 2) {
                Text(t.uppercased()).font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                Text(v).font(.system(size: 15)).fixedSize(horizontal: false, vertical: true)
            }
        }
        .vCard(nil, padding: 14)
    }

    @ViewBuilder private func bullets(_ t: String, _ xs: [String]) -> some View {
        if !xs.isEmpty {
            VStack(alignment: .leading, spacing: 8) {
                Text(t.uppercased()).font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                ForEach(xs, id: \.self) { x in
                    HStack(alignment: .top, spacing: 10) {
                        Circle().fill(Color.white.opacity(0.5)).frame(width: 5, height: 5).padding(.top, 7)
                        Text(x).font(.system(size: 15)).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            .vCard()
        }
    }

    private var checksCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("CHECKS FOR A \((check.horizonLabel ?? check.horizon).uppercased())").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
            ForEach(check.checks, id: \.self) { c in
                HStack(alignment: .top, spacing: 10) {
                    mark(c.ok)
                    VStack(alignment: .leading, spacing: 1) {
                        Text(c.name ?? "").font(.system(size: 14, weight: .semibold))
                        Text(c.text ?? "").font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
        }
        .vCard()
    }

    private var recordCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("YOUR RECORD").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
            ForEach(check.recordLines, id: \.self) { l in
                Text(l).font(.system(size: 14, design: .rounded))
                    .foregroundStyle(l.contains("$-") || l.contains("$−") ? Color.vantageRed : Color.primary)
            }
        }
        .vCard()
    }

    private var rulesCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("YOUR RULES").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
            ForEach(check.rules, id: \.self) { r in
                HStack(alignment: .top, spacing: 10) {
                    mark(r.ok)
                    VStack(alignment: .leading, spacing: 1) {
                        Text(r.rule ?? "").font(.system(size: 14, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
                        if let w = r.why { Text(w).font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
                    }
                }
            }
        }
        .vCard()
    }

    private func heatCard(_ h: TCHeat, after: Double) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("ALL YOUR TRADES TOGETHER").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
            Text(String(format: "%.1f%% → %.1f%%", (h.beforePct ?? 0) * 100, after * 100))
                .font(.system(size: 22, weight: .bold, design: .rounded))
            HeatBar(pct: h.beforePct ?? 0, gapPct: nil, adding: max(0, after - (h.beforePct ?? 0)))
            Text(accountText("Lost if every stop of every real trade hit, this one included. For information — no limit on it."))
                .font(.system(size: 12)).foregroundStyle(.tertiary)
        }
        .vCard()
    }

    private func mark(_ ok: Bool?) -> some View {
        Image(systemName: ok == true ? "checkmark.circle.fill" : ok == false ? "xmark.circle.fill" : "info.circle")
            .font(.system(size: 17))
            .foregroundStyle(ok == true ? Color.vantageGreen : ok == false ? Color.vantageRed : Color.secondary)
            .frame(width: 22)
    }

    private var actions: some View {
        VStack(spacing: 10) {
            if let s = sent {
                Text(s).font(.system(size: 14)).foregroundStyle(.secondary).frame(maxWidth: .infinity, alignment: .leading).vCard()
                VSecondaryButton(title: "Open Orders", icon: "checkmark.seal") { vOpenTab(1) }
            }
            // A WAIT gets a watcher — Claude arms an alert at the entry that prepares this order when it hits
            if check.verdict == "wait", let e = check.plan?.entry {
                AskClaudePill(label: "Alert me at \(Fmt.price(e))", icon: "bell.badge", symbol: check.symbol,
                              note: "Set an alert on \(check.symbol) at \(Fmt.price(e)) (\(check.horizonLabel ?? check.horizon) trade check \(check.id)). When it hits, prepare the order from that plan for my tap\(check.plan?.stop.map { ", stop \(Fmt.price($0))" } ?? "").",
                              tone: .orange)
            }
            if check.canOrder {
                VPrimaryButton(title: check.verdict == "take" ? "Prepare the order" : "Prepare a limit at \(Fmt.price(check.plan?.entry))",
                               icon: "arrow.right.circle.fill", busy: sending) { confirm = true }
            }
            NavigationLink { SymbolHubView(symbol: check.symbol) } label: {
                Text("Everything on \(check.symbol)").font(.system(size: 15, weight: .semibold))
                    .frame(maxWidth: .infinity, minHeight: 46)
                    .overlay(Capsule().strokeBorder(Color.white.opacity(0.18), lineWidth: 1))
            }
            .buttonStyle(.plain)
        }
        .confirmationDialog("Prepare this order?", isPresented: $confirm, titleVisibility: .visible) {
            Button("Prepare — I'll approve it in Orders") {
                sending = true
                Task {
                    let r = await TradeCheckStore.shared.prepare(check)
                    sending = false
                    sent = r.ok ? (r.message.isEmpty ? "Prepared — it waits for your tap in Orders." : prettyContracts(r.message))
                                : r.message
                    await WaitingOrdersStore.shared.load(force: true)
                }
            }
        } message: {
            Text("Buy \(check.plan?.qty.map(String.init) ?? "") \(check.symbol) at \(Fmt.price(check.plan?.entry)), stop \(Fmt.price(check.plan?.stop)). The engine sizes it again; nothing is sent until you approve it in Orders.")
        }
    }
}

/// Stop · entry · now · targets on one line, to scale.
struct PriceLadder: View {
    let now: Double?
    let entry: Double
    let stop: Double
    let targets: [Double]

    var body: some View {
        let pts = [stop, entry] + targets + (now.map { [$0] } ?? [])
        let lo = (pts.min() ?? 0), hi = (pts.max() ?? 1)
        let span = max(hi - lo, 0.0001)
        GeometryReader { g in
            let w = g.size.width - 16
            let x: (Double) -> CGFloat = { CGFloat(($0 - lo) / span) * w + 8 }
            ZStack(alignment: .topLeading) {
                // risk zone (stop -> entry) red, reward zone (entry -> last target) green
                Capsule().fill(Color.vantageRed.opacity(0.35))
                    .frame(width: abs(x(entry) - x(stop)), height: 8)
                    .offset(x: min(x(entry), x(stop)), y: 24)
                if let t = targets.last {
                    Capsule().fill(Color.vantageGreen.opacity(0.35))
                        .frame(width: abs(x(t) - x(entry)), height: 8)
                        .offset(x: min(x(t), x(entry)), y: 24)
                }
                mark("STOP", stop, .vantageRed, x, top: false)
                mark("ENTRY", entry, .primary, x, top: true)
                ForEach(Array(targets.enumerated()), id: \.offset) { i, t in mark("T\(i + 1)", t, .vantageGreen, x, top: false) }
                if let n = now {
                    Circle().fill(Color.white).frame(width: 12, height: 12)
                        .offset(x: x(n) - 6, y: 22)
                    Text("NOW").font(.system(size: 9, weight: .heavy)).foregroundStyle(Color.white)
                        .fixedSize().offset(x: x(n) - 11, y: 4)
                }
            }
        }
    }

    private func mark(_ label: String, _ v: Double, _ c: Color, _ x: (Double) -> CGFloat, top: Bool) -> some View {
        ZStack(alignment: .topLeading) {
            Rectangle().fill(c).frame(width: 2, height: 16).offset(x: x(v) - 1, y: 20)
            Text(label).font(.system(size: 9, weight: .heavy)).foregroundStyle(c).fixedSize()
                .offset(x: x(v) - 10, y: top ? 4 : 40)
        }
    }
}
