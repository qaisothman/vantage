//
//  PushActions.swift
//  Vantage
//
//  Act from the notification itself. The server marks pushes with a category
//  (trade_notifications.action → aps.category, set by the push-notification function):
//    ORDER   — exactly one real order waits for the owner's tap: Approve / Skip / Review
//    ORDERS  — several: Review
//    HOLDING — an alert about a stock the owner holds: Sell all / Open
//  Approve and Sell need Face ID (authenticationRequired) — the action IS the owner's tap, same as in the app.
//  The outcome comes back as a local notification ("Sent: …" / "Couldn't: …").
//

import Foundation
import UserNotifications
import Supabase

enum PushActions {
    static let approve = "VANTAGE_APPROVE"
    static let skip = "VANTAGE_SKIP"
    static let review = "VANTAGE_REVIEW"
    static let sell = "VANTAGE_SELL"
    static let open = "VANTAGE_OPEN"

    static func register() {
        let approveA = UNNotificationAction(identifier: approve, title: "Approve",
                                            options: [.authenticationRequired],
                                            icon: UNNotificationActionIcon(systemImageName: "checkmark.circle"))
        let skipA = UNNotificationAction(identifier: skip, title: "Skip",
                                         options: [.authenticationRequired],
                                         icon: UNNotificationActionIcon(systemImageName: "xmark.circle"))
        let reviewA = UNNotificationAction(identifier: review, title: "Review in Vantage",
                                           options: [.foreground],
                                           icon: UNNotificationActionIcon(systemImageName: "list.bullet"))
        let sellA = UNNotificationAction(identifier: sell, title: "Sell all at the bid",
                                         options: [.destructive, .authenticationRequired],
                                         icon: UNNotificationActionIcon(systemImageName: "arrow.down.circle"))
        let openA = UNNotificationAction(identifier: open, title: "Open",
                                         options: [.foreground],
                                         icon: UNNotificationActionIcon(systemImageName: "chart.xyaxis.line"))
        let cats: Set<UNNotificationCategory> = [
            UNNotificationCategory(identifier: "ORDER", actions: [approveA, skipA, reviewA], intentIdentifiers: []),
            UNNotificationCategory(identifier: "ORDERS", actions: [reviewA], intentIdentifiers: []),
            UNNotificationCategory(identifier: "HOLDING", actions: [sellA, openA], intentIdentifiers: []),
        ]
        UNUserNotificationCenter.current().setNotificationCategories(cats)
    }

    /// True when the response was one of our buttons (handled here); false = a plain tap.
    @MainActor
    static func handle(_ response: UNNotificationResponse) async -> Bool {
        let info = response.notification.request.content.userInfo
        let pid = info["pid"] as? String
        let sym = (info["psym"] as? String) ?? (info["ticker"] as? String) ?? ""
        let nid = info["nid"] as? String
        switch response.actionIdentifier {
        case approve, skip:
            guard let pid else { return false }
            let ok = response.actionIdentifier == approve
            do {
                struct P: Encodable { let p_id: String; let p_decision: String; let p_version: String? }
                try await SupabaseConfig.client.rpc("decide_proposal",
                                                    params: P(p_id: pid, p_decision: ok ? "approve" : "reject",
                                                              p_version: info["pver"] as? String)).execute()
                if let nid { NotificationInbox.shared.markRead(nid) }
                await confirm(ok ? "Sent: \(sym)" : "Skipped: \(sym)",
                              ok ? "Approved from the notification. Risk limits are re-checked before it goes to IBKR — "
                                   + "you'll get a push if it's refused."
                                 : "That order won't be sent.")
            } catch {
                await confirm("Couldn't \(ok ? "approve" : "skip") \(sym)",
                              ((error as? PostgrestError)?.message ?? error.localizedDescription)
                              + " — open Orders to do it there.")
            }
            return true
        case sell:
            guard !sym.isEmpty else { return false }
            let qty = Double(info["pqty"] as? String ?? "") ?? 0
            let out = await BridgeAsk.run(kind: "sell_now", symbol: sym, note: qty > 0 ? "\(Int(qty))" : "", timeout: 25)
            await confirm(out.ok ? "Selling \(sym)" : "Couldn't sell \(sym)",
                          out.ok ? out.message : out.message + " — open Live portfolio to sell there.")
            return true
        case review:
            NotificationCenter.default.post(name: .openTab, object: nil, userInfo: ["tab": 1])
            if let nid { NotificationInbox.shared.markRead(nid) }
            return true
        case open:
            if !sym.isEmpty {
                NotificationCenter.default.post(name: .openTicker, object: nil, userInfo: ["symbol": sym])
            }
            if let nid { NotificationInbox.shared.markRead(nid) }
            return true
        default:
            return false
        }
    }

    private static func confirm(_ title: String, _ body: String) async {
        let c = UNMutableNotificationContent()
        c.title = title
        c.body = body
        c.sound = .default
        try? await UNUserNotificationCenter.current()
            .add(UNNotificationRequest(identifier: "action-\(UUID().uuidString)", content: c, trigger: nil))
    }
}

extension Notification.Name {
    /// Open a ticker's page from anywhere (push "Open", widget, deep link).
    static let openTicker = Notification.Name("vantage.openTicker")
}
