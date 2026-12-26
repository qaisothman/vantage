//
//  ControlsViews.swift
//  Vantage
//
//  One screen for everything that runs on its own: switches for each module, and "hands off" for all positions
//  or one holding, so the system doesn't close what the owner placed.
//  At the top: the changes Claude prepared in the chat, which only the owner's tap makes (WaitingChangesCard).
//  Server: sysctl.controls_doc -> bridge_docs 'controls'; a tap = bridge_requests kind 'control' (the owner's word).
//    Hands off        all my positions / one holding — no rule or Claude sells / stop moves (emergencies still act)
//    Protection       stops, exits and emergency moves on what you hold
//    Claude           acts on alerts, check-ins, desk
//    Cash             money the system moves on its own
//    New buys         one switch per strategy (exits and stops keep working)
//

import SwiftUI
import Combine
import Supabase

struct BDControls: Decodable {
    struct Row: Decodable, Identifiable {
        var id: String { key }
        let key: String
        let title: String
        let what: String
        let group: String
        let on: Bool
        let by: String?
        let why: String?
        let until: String?
        let cut: Bool?
        let emergency: Bool?
    }
    struct Holding: Decodable, Identifiable {
        var id: String { symbol }
        let symbol: String
        let on: Bool
        let yours: Bool?
        let covered: Bool?
    }
    struct Hands: Decodable {
        struct Mine: Decodable { let on: Bool? }
        let mine: Mine?
        let holdings: [Holding]?
        let note: String?
    }
    struct Change: Decodable, Identifiable {
        let id: String
        let text: String
        let why: String?
    }
    let asOf: String?
    let waiting: [Change]?
    let handsOff: Hands?
    let modules: [Row]
    let features: [Row]
    let strategies: [Row]

    var offCount: Int { (modules + features + strategies).filter { !$0.on }.count }
}

@MainActor
final class ControlsStore: ObservableObject {
    static let shared = ControlsStore()
    @Published private(set) var doc: BDControls?
    @Published var busy: Set<String> = []
    @Published var lastError: String?
    private var updatedAt: String?
    private struct Row: Decodable { let doc: BDControls; let updated_at: String }

    func load(force: Bool = false) async {
        guard let r: [Row] = try? await SupabaseConfig.client.from("bridge_docs").select("doc,updated_at")
            .eq("kind", value: "controls").limit(1).execute().value, let first = r.first else { return }
        if !force, first.updated_at == updatedAt { return }
        updatedAt = first.updated_at
        doc = first.doc
    }

    /// One tap = one request; the server answers in seconds (protect process) and republishes the doc.
    func send(_ id: String, _ payload: [String: Any]) async {
        guard let data = try? JSONSerialization.data(withJSONObject: payload),
              let note = String(data: data, encoding: .utf8) else { return }
        busy.insert(id); lastError = nil
        let out = await BridgeAsk.run(kind: "control", symbol: (payload["symbol"] as? String) ?? "CONTROL",
                                      note: note, timeout: 60)
        if !out.ok { lastError = out.message.replacingOccurrences(of: "Couldn't read CONTROL: ", with: "") }
        await load(force: true)
        busy.remove(id)
    }

    func switchPart(_ key: String, on: Bool) async { await send(key, ["what": "switch", "key": key, "on": on]) }
    func handsOff(_ symbol: String, on: Bool) async { await send("hands-" + symbol, ["what": "handsoff", "symbol": symbol, "on": on]) }

    func answer(_ change: BDControls.Change, ok: Bool) async { await send(change.id, ["what": "change", "id": change.id, "on": ok]) }

    func isHandsOff(_ symbol: String) -> Bool {
        doc?.handsOff?.holdings?.first(where: { $0.symbol == symbol })?.covered == true
    }
}

/// The whole screen (Me → Controls).
struct ControlsView: View {
    @ObservedObject private var store = ControlsStore.shared
    @ObservedObject private var docs = BridgeDocsStore.shared
    @State private var confirm: BDControls.Row?
    @State private var showAllHoldings = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                ControlsCard(g: docs.guardDoc, updated: docs.guardUpdated)
                if let e = store.lastError {
                    Text(e).font(.system(size: 13)).foregroundStyle(Color.vantageRed)
                }
                if let d = store.doc {
                    if let changes = d.waiting, !changes.isEmpty {
                        WaitingChangesCard(changes: changes, busy: store.busy) { change, ok in
                            Task { await store.answer(change, ok: ok) }
                        }
                    }
                    handsOffCard(d)
                    group("Protecting what you hold", "Sells and stop moves on positions you already have.",
                          d.modules.filter { $0.group == "protect" } + d.features.filter { $0.group == "protect" })
                    group("Claude", "What Claude does without being asked.", d.modules.filter { $0.group == "claude" })
                    group("Cash", "Money the system moves on its own.", d.features.filter { $0.group == "cash" })
                    group("New buys by strategy", accountText("Off = no new real-money buys from it. Exits and stops keep working."),
                          d.strategies)
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                }
            }
            .padding(16)
            .readableWidth()
        }
        .navigationTitle("Controls")
        .vantageRefresh { await store.load(force: true) }
        .task { await store.load() }
        .confirmationDialog(confirm.map { "Switch off \($0.title)?" } ?? "", isPresented: Binding(
            get: { confirm != nil }, set: { if !$0 { confirm = nil } }), titleVisibility: .visible) {
            if let r = confirm {
                Button("Switch it off", role: .destructive) { Task { await store.switchPart(r.key, on: false) } }
            }
        } message: {
            if let r = confirm {
                Text(r.emergency == true
                     ? "This is an emergency protection. With it off, a crash or a gap won't be handled for you."
                     : "\(r.what)\nIt stays off until you turn it back on.")
            }
        }
    }

    // MARK: hands off

    @ViewBuilder private func handsOffCard(_ d: BDControls) -> some View {
        let h = d.handsOff
        let mineOn = h?.mine?.on == true
        VStack(alignment: .leading, spacing: 12) {
            Text("HANDS OFF").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
            Text("Stop the system closing or tightening positions.").font(.system(size: 17, weight: .bold))
            toggleRow(id: "hands-*mine*", title: "Everything I opened myself",
                      sub: "Trades you placed in IBKR and orders you asked Claude for.", on: mineOn,
                      tint: .orange) { v in Task { await store.handsOff("*mine*", on: v) } }
            // Yours + already-on first, then A–Z; 8 shown until "Show all"
            let hsAll = (h?.holdings ?? []).filter { !noStopSymbols.contains($0.symbol) }
                .sorted { ($0.on ? 0 : 1, $0.yours == true ? 0 : 1, $0.symbol) < ($1.on ? 0 : 1, $1.yours == true ? 0 : 1, $1.symbol) }
            let hs = showAllHoldings ? hsAll : Array(hsAll.prefix(8))
            if !hs.isEmpty {
                Divider().overlay(Color.white.opacity(0.08))
                Text("ONE HOLDING").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                ForEach(hs) { x in
                    HStack(spacing: 10) {
                        TickerLink(symbol: x.symbol) {
                            HStack(spacing: 6) {
                                Text(x.symbol).font(.system(size: 15, weight: .bold, design: .monospaced))
                                if x.yours == true { VPill(text: "YOURS") }
                                if x.covered == true && !x.on { Text("by the switch above").font(.system(size: 12)).foregroundStyle(.secondary) }
                            }
                        }
                        Spacer()
                        if store.busy.contains("hands-" + x.symbol) { ProgressView().controlSize(.small) }
                        Toggle("", isOn: Binding(get: { x.on }, set: { v in Task { await store.handsOff(x.symbol, on: v) } }))
                            .labelsHidden().tint(.orange)
                    }
                }
            }
            if hsAll.count > 8 {
                Button(showAllHoldings ? "Show fewer" : "Show all \(hsAll.count) holdings") { showAllHoldings.toggle() }
                    .font(.system(size: 13, weight: .semibold))
            }
            Text(h?.note ?? "The stop already at IBKR stays and still fires. Emergencies and your own Sell still act.")
                .font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
        .vCard(mineOn || (h?.holdings ?? []).contains { $0.on } ? .orange : nil)
    }

    // MARK: switches

    @ViewBuilder private func group(_ title: String, _ sub: String, _ rows: [BDControls.Row]) -> some View {
        if !rows.isEmpty {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text(title.uppercased()).font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                    Spacer()
                    let off = rows.filter { !$0.on }.count
                    if off > 0 { Text("\(off) off").font(.system(size: 12, weight: .bold)).foregroundStyle(.orange) }
                }
                Text(sub).font(.system(size: 13)).foregroundStyle(.secondary)
                ForEach(rows) { r in
                    VStack(alignment: .leading, spacing: 4) {
                        toggleRow(id: r.key, title: r.title, sub: r.what, on: r.on,
                                  tint: .vantageGreen, badge: r.emergency == true ? "EMERGENCY" : (r.cut == true ? "CUT" : nil)) { v in
                            if !v && (r.group == "protect" || r.emergency == true) { confirm = r }
                            else { Task { await store.switchPart(r.key, on: v) } }
                        }
                        if !r.on {
                            Text(offLine(r)).font(.system(size: 12)).foregroundStyle(.orange)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    if r.id != rows.last?.id { Divider().overlay(Color.white.opacity(0.06)) }
                }
            }
            .vCard(nil)
        }
    }

    private func offLine(_ r: BDControls.Row) -> String {
        var t = "Off · by \(r.by ?? "you")"
        if let u = r.until, let d = parseISO(u) { t += " until \(d.formatted(.dateTime.weekday().hour().minute()))" }
        if let w = r.why, !w.isEmpty, w != "from the Controls screen" { t += " — \(w)" }
        return t
    }

    @ViewBuilder private func toggleRow(id: String, title: String, sub: String, on: Bool, tint: Color,
                                        badge: String? = nil, set: @escaping (Bool) -> Void) -> some View {
        HStack(alignment: .top, spacing: 10) {
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Text(title).font(.system(size: 15, weight: .semibold))
                    if let b = badge { VPill(text: b) }
                }
                Text(sub).font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 8)
            if store.busy.contains(id) { ProgressView().controlSize(.small) }
            Toggle("", isOn: Binding(get: { on }, set: set)).labelsHidden().tint(tint)
                .disabled(store.busy.contains(id))
        }
    }
}

/// A switch for one part of the system, for any screen (e.g. the report card's "Switch it off for now").
struct SwitchPartPill: View {
    let key: String
    var label: String = "Switch it off for now"
    @ObservedObject private var store = ControlsStore.shared
    @State private var asked = false

    var body: some View {
        let row = store.doc.flatMap { d in (d.modules + d.features + d.strategies).first { $0.key == key } }
        let isOn = row?.on ?? true
        Button {
            asked = true
        } label: {
            HStack(spacing: 6) {
                if store.busy.contains(key) { ProgressView().controlSize(.mini) }
                else { Image(systemName: isOn ? "pause.circle" : "play.circle").font(.system(size: 13, weight: .bold)) }
                Text(isOn ? label : "Off — turn it back on").font(.system(size: 13, weight: .bold))
            }
            .padding(.horizontal, 12).padding(.vertical, 8)
            .foregroundStyle(isOn ? Color.vantageRed : Color.vantageGreen)
            .background((isOn ? Color.vantageRed : Color.vantageGreen).opacity(0.12), in: Capsule())
        }
        .buttonStyle(.plain)
        .disabled(store.busy.contains(key))
        .confirmationDialog(isOn ? accountText("Stop new real-money buys from this strategy?") : "Turn it back on?",
                            isPresented: $asked, titleVisibility: .visible) {
            Button(isOn ? "Switch it off" : "Turn it on", role: isOn ? .destructive : nil) {
                Task { await store.switchPart(key, on: !isOn) }
            }
        } message: {
            Text(isOn ? "Exits and stops on what it already holds keep working. Turn it back on any time in Controls."
                      : accountText("It can open new real-money trades again."))
        }
        .task { if store.doc == nil { await store.load() } }
    }
}

/// "Hands off this holding" on the ticker page.
struct HandsOffToggle: View {
    let symbol: String
    @ObservedObject private var store = ControlsStore.shared

    var body: some View {
        let h = store.doc?.handsOff?.holdings?.first { $0.symbol == symbol }
        let own = h?.on ?? false
        let byAll = (h?.covered ?? false) && !own
        HStack(alignment: .top, spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Hands off").font(.system(size: 14, weight: .semibold))
                Text(byAll ? "On for everything you opened (Controls)."
                           : "The system won't sell it or move its stop. Its IBKR stop and emergencies still act.")
                    .font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            Spacer()
            if store.busy.contains("hands-" + symbol) { ProgressView().controlSize(.small) }
            Toggle("", isOn: Binding(get: { own || byAll }, set: { v in Task { await store.handsOff(symbol, on: v) } }))
                .labelsHidden().tint(.orange).disabled(byAll)
        }
        .task { if store.doc == nil { await store.load() } }
    }
}
