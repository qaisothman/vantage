//
//  LockScreen.swift
//  Vantage
//
//  Lock Screen pieces:
//   • LiveActivityManager — follow a held trade on the Lock Screen / Dynamic Island: P&L, distance to stop and
//     target, Sell. The app starts the Activity and registers its push token (live_activity_tokens); the server's
//     stream keeps it current through the 'live-activity' edge function even when the app is closed.
//   • SellNowHandler — the Activity's Sell button: first tap arms for 15 s, second tap sells at the bid (sell_now).
//   • WidgetKeyManager — gives the widget extension its own read key (RPC widget_key_set) so the Lock Screen and
//     Home Screen widgets read the summary without the app's 1-hour session token.
//

import Foundation
import SwiftUI
import Combine
import Supabase
import WidgetKit
#if os(iOS)
import ActivityKit
#endif

// MARK: - Widget key

@MainActor
enum WidgetKeyManager {
    private static let keyName = "widget_read_key"

    /// Makes sure the widget has a working read key (once per install / sign-in). Safe to call often.
    static func ensure() async {
        guard let d = UserDefaults(suiteName: vantageAppGroup) else { return }
        if d.string(forKey: keyName) != nil, d.bool(forKey: keyName + ".ok") { return }
        let key = (0..<4).map { _ in UUID().uuidString.replacingOccurrences(of: "-", with: "") }.joined()
        struct P: Encodable { let p_key: String }
        let ok: Bool? = try? await SupabaseConfig.client.rpc("widget_key_set", params: P(p_key: key)).execute().value
        if ok == true {
            d.set(key, forKey: keyName)
            d.set(true, forKey: keyName + ".ok")
            WidgetCenter.shared.reloadAllTimelines()
        }
    }

    /// Ask the widgets to redraw (at most every 5 minutes — iOS gives widgets a small refresh budget).
    private static var lastReload = Date.distantPast
    static func nudge() {
        guard Date().timeIntervalSince(lastReload) > 300 else { return }
        lastReload = Date()
        WidgetCenter.shared.reloadAllTimelines()
    }
}

// MARK: - Live Activities

#if os(iOS)
@MainActor
final class LiveActivityManager: ObservableObject {
    static let shared = LiveActivityManager()
    @Published private(set) var following: Set<String> = []
    @Published var message: String?
    private var watching: Set<String> = []

    init() { refresh() }

    /// Off in the simulation: only a push server can keep a Live Activity up to date.
    var enabled: Bool { !vantageSimulation && ActivityAuthorizationInfo().areActivitiesEnabled }

    func refresh() {
        following = Set(Activity<TradeActivityAttributes>.activities
            .filter { $0.activityState == .active || $0.activityState == .stale }.map(\.attributes.symbol))
        for a in Activity<TradeActivityAttributes>.activities { watchToken(a) }
    }

    func isFollowing(_ key: String) -> Bool { following.contains(key) }

    func toggle(_ p: LVPosition) {
        if isFollowing(p.key) {
            stop(p.key)
            unfollowed.insert(p.key)                     // auto-follow leaves it alone from now on
        } else {
            unfollowed.remove(p.key)
            start(p)
        }
    }

    // MARK: auto-follow (one Live Activity per open trade, without pinning)

    /// On by default: every open trade (stocks + bought options, not long-term or cash funds) shows on the Lock Screen,
    /// biggest first, at most `maxAuto`. A trade the owner unpins stays off.
    @Published var autoFollow: Bool = UserDefaults.standard.object(forKey: "vantage.la.auto") as? Bool ?? true {
        didSet { UserDefaults.standard.set(autoFollow, forKey: "vantage.la.auto") }
    }
    private let maxAuto = 4
    private var unfollowed: Set<String> {
        get { Set(UserDefaults.standard.stringArray(forKey: "vantage.la.unfollowed") ?? []) }
        set { UserDefaults.standard.set(Array(newValue), forKey: "vantage.la.unfollowed") }
    }

    private func autoStart(_ doc: LVQuotes) {
        guard autoFollow, enabled else { return }
        let skip = unfollowed
        let candidates = doc.positions
            .filter { $0.qty > 0 && !noStopSymbols.contains($0.symbol) && !skip.contains($0.key) && ($0.last ?? 0) > 0 }
            .sorted { abs($0.value) > abs($1.value) }
        for p in candidates where following.count < maxAuto && !following.contains(p.key) {
            start(p)
        }
    }

    static func state(_ p: LVPosition, armedUntil: Double = 0, note: String? = nil) -> TradeActivityAttributes.ContentState {
        let last = p.last ?? 0
        let stopDist = (p.stop != nil && last > 0) ? (last - p.stop!) / last : nil
        return .init(last: last, avg: p.avg ?? 0, qty: p.qty, pnl: p.openPnl ?? 0, pnlPct: p.openPct ?? 0,
                     dayPnl: p.dayPnl ?? 0, stop: p.stop, stopDist: stopDist, target: nil, targetDist: nil,
                     updatedAt: Date().timeIntervalSince1970, armedUntil: armedUntil, note: note)
    }

    func start(_ p: LVPosition) {
        guard enabled else { message = "Live Activities are off for Vantage — Settings → Vantage → Live Activities."; return }
        let label = p.secType == "OPT" ? prettyContracts(p.key) : p.symbol
        let attrs = TradeActivityAttributes(symbol: p.key, label: label, isOption: p.secType == "OPT")
        do {
            let a = try Activity.request(attributes: attrs,
                                         content: .init(state: Self.state(p), staleDate: Date().addingTimeInterval(900)),
                                         pushType: .token)
            following.insert(p.key)
            watchToken(a)
        } catch {
            message = "Couldn't start it: \(error.localizedDescription)"
        }
    }

    func stop(_ key: String) {
        following.remove(key)
        for a in Activity<TradeActivityAttributes>.activities where a.attributes.symbol == key {
            Task { await a.end(nil, dismissalPolicy: .immediate) }
        }
        Task {
            _ = try? await SupabaseConfig.client.from("live_activity_tokens").delete().eq("symbol", value: key).execute()
        }
    }

    /// Registers each push token with the server (it changes now and then; the latest one wins).
    private func watchToken(_ a: Activity<TradeActivityAttributes>) {
        guard !watching.contains(a.id) else { return }
        watching.insert(a.id)
        let key = a.attributes.symbol
        Task {
            for await data in a.pushTokenUpdates {
                let hex = data.map { String(format: "%02x", $0) }.joined()
                struct Row: Encodable { let token: String; let symbol: String; let updated_at: String }
                _ = try? await SupabaseConfig.client.from("live_activity_tokens")
                    .upsert(Row(token: hex, symbol: key, updated_at: ISO8601DateFormatter().string(from: Date())),
                            onConflict: "owner,token").execute()
            }
        }
    }

    /// While the app is open: update from the live portfolio doc; end activities whose position is gone.
    func update(_ doc: LVQuotes) {
        autoStart(doc)
        let by = Dictionary(doc.positions.map { ($0.key, $0) }, uniquingKeysWith: { a, _ in a })
        for a in Activity<TradeActivityAttributes>.activities {
            let k = a.attributes.symbol
            if let p = by[k] {
                let old = a.content.state
                let keepArm = old.armedUntil > Date().timeIntervalSince1970
                let st = Self.state(p, armedUntil: keepArm ? old.armedUntil : 0, note: keepArm ? old.note : nil)
                Task { await a.update(.init(state: st, staleDate: Date().addingTimeInterval(900))) }
            } else if a.activityState == .active {
                var st = a.content.state
                st.note = "Closed"
                let final = st
                Task { await a.end(.init(state: final, staleDate: nil), dismissalPolicy: .after(Date().addingTimeInterval(3600))) }
                following.remove(k)
            }
        }
    }
}

@MainActor
enum SellNowHandler {
    static func handle(symbol: String) async {
        let d = UserDefaults(suiteName: vantageAppGroup) ?? .standard
        let armKey = "sellArm.\(symbol)"
        let now = Date().timeIntervalSince1970
        guard let a = Activity<TradeActivityAttributes>.activities.first(where: { $0.attributes.symbol == symbol }) else { return }
        guard !a.attributes.isOption else { return }                 // options: sell in the app (no one-tap here)
        var st = a.content.state
        if d.double(forKey: armKey) > now - 15 {
            d.removeObject(forKey: armKey)
            st.armedUntil = 0
            st.note = "Selling at the bid…"
            await a.update(.init(state: st, staleDate: nil))
            let out = await BridgeAsk.run(kind: "sell_now", symbol: symbol, note: "\(Int(st.qty))", timeout: 45)
            st.note = out.ok ? "Sell sent — check Orders" : "Couldn't sell — open the app"
            await a.update(.init(state: st, staleDate: nil))
        } else {
            d.set(now, forKey: armKey)
            st.armedUntil = now + 15
            st.note = "Tap Sell again within 15 s"
            await a.update(.init(state: st, staleDate: nil))
        }
    }
}
#endif

/// "Follow on Lock Screen" pin for a live portfolio row (iPhone only).
struct FollowButton: View {
    let p: LVPosition
    #if os(iOS)
    @ObservedObject private var mgr = LiveActivityManager.shared
    #endif
    var body: some View {
        #if os(iOS)
        let on = mgr.isFollowing(p.key)
        Button { mgr.toggle(p) } label: {
            Image(systemName: on ? "pin.fill" : "pin")
                .font(.system(size: 14, weight: .semibold))
                .foregroundStyle(on ? Color.primary : Color.secondary)
                .frame(width: 34, height: 34)
                .background(Color.white.opacity(on ? 0.14 : 0.06), in: Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(on ? "Stop following on the Lock Screen" : "Follow on the Lock Screen")
        #else
        EmptyView()
        #endif
    }
}
