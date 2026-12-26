//
//  ProtectionViews.swift
//  Vantage
//
//  The daily brief, the kill switch, and the Protection screen (stops, guard, managed positions).
//  Data: bridge_docs 'guard' and 'brief' published by the server
//  (ibkr_bridge/guardview.py, brief.py). Kill-switch taps go to bridge_requests (ibkr_bridge/control.py).
//

import SwiftUI
import Supabase

extension BridgeRequests {
    /// kind: pause | resume | close_all; scope: paper | live | all
    static func control(_ kind: String, scope: String) async -> Bool {
        struct Req: Encodable { let kind: String; let symbol: String; let amount_usd: Double; let note: String? }
        do {
            try await SupabaseConfig.client.from("bridge_requests")
                .insert(Req(kind: kind, symbol: scope, amount_usd: 1, note: "kill switch from the app"))
                .execute()
            return true
        } catch {
            return false
        }
    }
}

// MARK: - Daily brief

struct BriefCard: View {
    let b: BDBrief

    var body: some View {
        BDCard {
            HStack {
                Text("DAILY BRIEF").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                Text(b.date).font(.system(size: 12)).foregroundStyle(.secondary)
            }
            Text(prettyContracts(b.headline)).font(.system(size: 15, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
        }
        ForEach(["live", "paper"].filter { b.sides[$0] != nil } + b.sides.keys.sorted().filter { $0 != "live" && $0 != "paper" }, id: \.self) { name in
            if let s = b.sides[name] { side(name, s) }
        }
        section("Waiting for your tap", b.waiting, .orange)
        section(usMarketWeekendNow() ? "Guard alerts that day" : "Guard alerts today", b.alerts, .secondary)
        section("Tomorrow", b.tomorrow, .secondary)
        if !b.did.isEmpty {
            BDCard {
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(b.did, id: \.self) { Text(prettyContracts($0)).font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
                    }
                    .padding(.top, 4)
                } label: {
                    Text("What the system did (\(b.did.count))").font(.system(size: 14, weight: .semibold))
                }
            }
        }
    }

    private func side(_ name: String, _ s: BDBriefSide) -> some View {
        BDCard(stroke: Color.vantageBorder) {
            HStack(alignment: .firstTextBaseline) {
                BDBadge(text: name == "live" ? accountText("REAL") : name.uppercased(), color: .secondary)
                Spacer()
                Text("\(Fmt.money(s.change ?? 0, signed: true)) \(usMarketWeekendNow() ? "that day" : "today")").font(.system(size: 16, weight: .bold, design: .monospaced))
                    .foregroundStyle(Fmt.pnlColor(s.change))
            }
            HStack {
                BDStat(label: "Open (\(s.open))", value: Fmt.money(s.openPnl, signed: true), color: Fmt.pnlColor(s.openPnl))
                BDStat(label: "\(usMarketWeekendNow() ? "Closed that day" : "Closed today") (\(s.closedToday))", value: Fmt.money(s.realisedToday, signed: true), color: Fmt.pnlColor(s.realisedToday))
                BDStat(label: "Realised", value: Fmt.money(s.realised, signed: true), color: Fmt.pnlColor(s.realised))
            }
            let rows = s.strategies.filter { $0.open > 0 || $0.closedToday > 0 }
            if !rows.isEmpty {
                DisclosureGroup {
                    VStack(spacing: 4) {
                        ForEach(rows) { st in
                            HStack {
                                Text(st.label).font(.system(size: 13)).lineLimit(1)
                                Spacer()
                                Text("\(st.open) open").font(.system(size: 12)).foregroundStyle(.secondary)
                                Text(Fmt.money(st.openPnl, signed: true)).font(.system(size: 13, design: .monospaced))
                                    .foregroundStyle(Fmt.pnlColor(st.openPnl)).frame(width: 70, alignment: .trailing)
                            }
                        }
                    }
                    .padding(.top, 4)
                } label: {
                    Text("By strategy (\(rows.count))").font(.system(size: 14, weight: .semibold))
                }
            }
        }
    }

    @ViewBuilder
    private func section(_ title: String, _ items: [String], _ color: Color) -> some View {
        if !items.isEmpty {
            BDCard {
                Text(title.uppercased()).font(.system(size: 12, weight: .heavy)).foregroundStyle(color)
                ForEach(items.prefix(6), id: \.self) { x in
                    Text(prettyContracts(x)).font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
                }
                if items.count > 6 { Text("+\(items.count - 6) more").font(.system(size: 12)).foregroundStyle(.secondary) }
            }
        }
    }
}

// MARK: - Kill switch

struct ControlsCard: View {
    let g: BDGuard?
    let updated: Date?
    @State private var sending = false
    @State private var note: String?
    @State private var confirmClose: String?        // scope waiting for confirmation
    @State private var confirmLive = false

    private var paperPaused: Bool { g?.control.paper.paused == true }
    private var livePaused: Bool { g?.control.live.paused == true }

    var body: some View {
        BDCard(stroke: (paperPaused || livePaused) ? Color.orange.opacity(0.6) : Color.vantageBorder) {
            HStack {
                Text("CONTROLS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                if let u = updated {
                    Text("server \(u, format: .relative(presentation: .named))").font(.system(size: 12))
                        .foregroundStyle(Date().timeIntervalSince(u) > 900 && usRegularHoursNow() ? Color.vantageRed : Color.secondary)
                }
            }
            HStack(spacing: 8) {
                pill("Paper", paused: paperPaused)
                pill("Live", paused: livePaused)
                if g?.brake?.on == true { BDBadge(text: "LIVE BRAKE ON", color: .orange) }
            }
            if g?.brake?.on == true {
                Text(g?.brake?.why ?? "The brake stopped new trades after a drawdown.").font(.system(size: 13, weight: .semibold))
                    .fixedSize(horizontal: false, vertical: true)
                Button("Resume live trading") {
                    Task {
                        sending = true
                        note = await BridgeRequests.resumeLive() ? "Sent — the server resumes within a minute."
                                                                 : "Couldn't send. Try again."
                        sending = false
                    }
                }
                .buttonStyle(.borderedProminent).tint(.orange).disabled(sending)
            }
            HStack(spacing: 8) {
                if paperPaused || livePaused {
                    Button("Resume all") { send("resume", "all") }.buttonStyle(.borderedProminent).tint(.vantageGreen)
                } else {
                    Button("Pause new trades") { send("pause", "all") }.buttonStyle(.bordered).tint(.orange)
                }
                Menu {
                    Button("Close all PAPER positions", role: .destructive) { confirmClose = "paper" }
                    Button(accountText("Close all LIVE positions (real money)"), role: .destructive) { confirmClose = "live" }
                    Button("Close EVERYTHING (paper + live)", role: .destructive) { confirmClose = "all" }
                } label: {
                    Label("Close everything", systemImage: "xmark.octagon.fill")
                }
                .buttonStyle(.borderedProminent).tint(.vantageRed)
            }
            .disabled(sending)
            Text("Pause blocks new trades; exits and stops keep running.").font(.system(size: 13)).foregroundStyle(.secondary)
            DisclosureGroup {
                Text(accountText("Close everything cancels working entries and closes every position with limit orders near the market. Core funds on the real account are never sold."))
                    .font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true).padding(.top, 4)
            } label: {
                Text("What close everything does").font(.system(size: 13, weight: .semibold))
            }
            if let n = note { Text(n).font(.system(size: 13, weight: .semibold)).foregroundStyle(.orange) }
        }
        .confirmationDialog("Close \(confirmClose ?? "") positions?", isPresented: Binding(
            get: { confirmClose != nil }, set: { if !$0 && !confirmLive { confirmClose = nil } })) {
            Button("Close them now", role: .destructive) {
                if confirmClose == "paper" { send("close_all", "paper"); confirmClose = nil } else { confirmLive = true }
            }
            Button("Cancel", role: .cancel) { confirmClose = nil }
        } message: {
            Text("New trades are paused too. You can resume later.")
        }
        .alert(accountText("REAL MONEY"), isPresented: $confirmLive) {
            Button("Yes, close live positions", role: .destructive) {
                send("close_all", confirmClose ?? "live"); confirmClose = nil
            }
            Button("Cancel", role: .cancel) { confirmClose = nil }
        } message: {
            Text(accountText("This sells / buys back every active position in your real IBKR account now (long-term funds are kept). This tap is the approval — no second tap."))
        }
    }

    private func pill(_ name: String, paused: Bool) -> some View {
        BDBadge(text: "\(name.uppercased()) \(paused ? "PAUSED" : "ON")", color: paused ? .orange : .vantageGreen)
    }

    private func send(_ kind: String, _ scope: String) {
        Task {
            sending = true
            let ok = await BridgeRequests.control(kind, scope: scope)
            note = ok ? "Sent — the server acts within a minute." : "Couldn't send. Check your connection."
            sending = false
            await BridgeDocsStore.shared.load(force: true)
        }
    }
}

// MARK: - Protection screen

struct ProtectionView: View {
    @ObservedObject private var store = BridgeDocsStore.shared
    @State private var showAllAlerts = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                HoldingsStopsCard()                  // the question first — is every holding stopped?
                if let g = store.guardDoc {
                    guardCard(g)
                    if !g.guardInfo.alerts.isEmpty { alertsCard(g) }
                } else if store.loading {
                    ProgressView().frame(maxWidth: .infinity).padding(30)
                } else {
                    BDEmpty(text: "Nothing published yet — the server sends this every few minutes.")
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Protection")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load(force: true) }
        .task { if store.guardDoc == nil { await store.load(force: false) } }
    }

    private func guardCard(_ g: BDGuard) -> some View {
        BDCard {
            HStack {
                Text("MARKET GUARD").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                BDBadge(text: g.guardInfo.enabled ? "ON" : "OFF", color: g.guardInfo.enabled ? .vantageGreen : .secondary)
            }
            HStack {
                BDStat(label: "Watching", value: "\(g.guardInfo.watching ?? 0)")
                BDStat(label: "Every", value: "\((g.guardInfo.intervalSec ?? 120) / 60) min")
                BDStat(label: "Last check", value: shortStamp(g.guardInfo.checkedAt).isEmpty ? "—" : shortStamp(g.guardInfo.checkedAt))
            }
            if !g.guardInfo.rules.isEmpty {
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 3) {
                        ForEach(g.guardInfo.rules, id: \.self) { Text($0).font(.system(size: 13)).foregroundStyle(.secondary) }
                    }
                    .padding(.top, 4)
                } label: {
                    Text("Triggers (\(g.guardInfo.rules.count))").font(.system(size: 14, weight: .semibold))
                }
            }
        }
    }

    private func alertsCard(_ g: BDGuard) -> some View {
        let all = g.guardInfo.alerts
        let shown = showAllAlerts ? all : Array(all.prefix(8))
        var days: [String] = []
        // Group by the LOCAL day (a UTC prefix would put evening alerts under tomorrow)
        func dayKey(_ s: String?) -> String {
            guard let d = parseISO(s ?? "") else { return String((s ?? "").prefix(10)) }
            let c = Calendar.current.dateComponents([.year, .month, .day], from: d)
            return String(format: "%04d-%02d-%02d", c.year ?? 0, c.month ?? 0, c.day ?? 0)
        }
        for a in shown { let d = dayKey(a.at); if !days.contains(d) { days.append(d) } }
        let dayList = days
        return BDCard {
            Text("RECENT ALERTS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            ForEach(dayList, id: \.self) { d in
                Text(dayLabel(d)).font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary).padding(.top, 2)
                ForEach(shown.filter { dayKey($0.at) == d }) { a in
                    VStack(alignment: .leading, spacing: 1) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(prettyContracts(a.title)).font(.system(size: 14, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: 6)
                            Text(timeOnly(a.at)).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                        }
                        if let b = a.body, !b.isEmpty {
                            Text(prettyContracts(b)).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(2)
                        }
                    }
                }
            }
            if all.count > 8 {
                Button(showAllAlerts ? "Show less" : "Show all \(all.count)") { showAllAlerts.toggle() }
                    .font(.system(size: 14, weight: .semibold)).buttonStyle(.plain).foregroundStyle(.secondary)
            }
        }
    }

    private func dayLabel(_ d: String) -> String {
        let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd"; f.locale = Locale(identifier: "en_US_POSIX")
        guard let x = f.date(from: d) else { return d }
        if Calendar.current.isDateInToday(x) { return "TODAY" }
        if Calendar.current.isDateInYesterday(x) { return "YESTERDAY" }
        return x.formatted(.dateTime.weekday(.abbreviated).day().month(.abbreviated)).uppercased()
    }

    private func timeOnly(_ iso: String?) -> String {
        let s = shortStamp(iso)
        return s.components(separatedBy: " · ").last ?? s
    }
}
