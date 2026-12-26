//
//  AlertNotificationService.swift
//  Vantage
//

import Foundation
import UserNotifications
import Combine
import Supabase
#if os(iOS)
import UIKit
#elseif os(macOS)
import AppKit
#endif

/// Registers the phone for pushes, and refreshes the open app's inbox when a message arrives (Realtime, with a slow poll
/// behind it).
final class AlertNotificationService: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    static let shared = AlertNotificationService()

    private let client = SupabaseConfig.client
    private var pollTimer: Timer?

    // MARK: - Realtime Channel (trade_notifications only)
    private var notificationChannel: RealtimeChannelV2?
    private var realtimeListenTasks: [Task<Void, Never>] = []

    /// Holds the raw APNs token until the user is authenticated
    var pendingDeviceToken: String?

    private override init() {
        super.init()
    }

    // MARK: - Setup

    func setup() {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        PushActions.register()
        guard !vantageSimulation else { return }         // the simulation has no push server
        center.requestAuthorization(options: [.alert, .sound, .badge]) { granted, error in
            if let error {
                print("[AlertNotification] Permission error: \(error.localizedDescription)")
            }
            print("[AlertNotification] Permission granted: \(granted)")
            if granted {
                DispatchQueue.main.async {
                    #if os(iOS)
                    UIApplication.shared.registerForRemoteNotifications()
                    #elseif os(macOS)
                    NSApplication.shared.registerForRemoteNotifications()
                    #endif
                }
            }
        }
    }

    // MARK: - APNs Token Registration

    func registerDeviceToken(_ tokenData: Data) {
        let token = tokenData.map { String(format: "%02x", $0) }.joined()
        print("[AlertNotification] APNs token: \(token)")
        pendingDeviceToken = token

        // Try to save immediately if already authenticated
        Task { await saveDeviceToken(token) }
    }

    /// Saves the device token to Supabase with the authenticated user's ID
    func saveDeviceToken(_ token: String) async {
        guard !vantageSimulation else { return }

        do {
            let session = try await client.auth.session
            let userId = session.user.id.uuidString

            try await client.from("device_tokens")
                .upsert([
                    "token": token,
                    "user_id": userId,
                    "platform": "ios",
                    "updated_at": iso(Date())
                ], onConflict: "token")
                .execute()

            print("[AlertNotification] Device token saved for user \(userId)")
            pendingDeviceToken = nil
        } catch {
            print("[AlertNotification] Token save deferred (not authenticated yet)")
        }
    }

    /// Set when a notification is tapped — dashboard reads and clears this
    @Published var tappedNotificationTicker: String?

    // MARK: - Show notifications even when app is in foreground

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }

    // MARK: - Handle notification tap

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        // Pushes carry the row id (nid) + type; open that notification's detail in the app.
        let info = response.notification.request.content.userInfo
        let nid = info["nid"] as? String
        let ntype = info["ntype"] as? String
        Task { @MainActor in
            // Approve / Skip / Sell / Open pressed on the push itself (PushActions)
            if await PushActions.handle(response) { completionHandler(); return }
            defer { completionHandler() }
            if ntype == "bridge_proposal" {
                // approvals: go straight to Orders
                NotificationCenter.default.post(name: .openTab, object: nil, userInfo: ["tab": 1])
                if let nid { NotificationInbox.shared.markRead(nid) }
            } else {
                NotificationInbox.shared.openId = nid ?? "inbox"
            }
        }
    }

    // MARK: - Start (Realtime + Reduced Polling)

    func startPolling() {
        guard !vantageSimulation else {                  // no Realtime there: ask more often instead
            stopPolling()
            pollTimer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
                Task { await self?.pollAll() }
            }
            return
        }

        Task { await subscribeRealtime() }

        // what came in before Realtime was connected
        Task {
            try? await Task.sleep(for: .seconds(5))
            await pollAll()
        }

        stopPolling()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 300, repeats: true) { [weak self] _ in
            Task { await self?.pollAll() }
        }
    }

    func stopPolling() {
        pollTimer?.invalidate()
        pollTimer = nil
        // Tear down Realtime channels
        for task in realtimeListenTasks { task.cancel() }
        realtimeListenTasks.removeAll()
        Task {
            if let ch = notificationChannel { await client.realtimeV2.removeChannel(ch) }
            notificationChannel = nil
        }
    }

    // MARK: - Supabase Realtime Subscription

    /// Row level security applies to Realtime too: only the owner's own rows arrive.
    private func subscribeRealtime() async {
        let nCh = client.realtimeV2.channel("notifications-realtime")
        notificationChannel = nCh

        let notifInserts = nCh.postgresChange(InsertAction.self, schema: "public", table: "trade_notifications")
        let listenNotifs = Task {
            for await _ in notifInserts {        // APNs shows the banner; the open app only refreshes its inbox
                await NotificationInbox.shared.load(force: true)
            }
        }
        realtimeListenTasks.append(listenNotifs)

        await nCh.subscribe()
    }

    // MARK: - Poll Fallback (catch-up only, every 5 min)

    func pollAll() async {
        // APNs delivers the banners; this only keeps the in-app inbox fresh. It never re-posts local banners and never
        // marks rows read, so the unread state survives.
        await NotificationInbox.shared.load(force: true)
    }

    // MARK: - Helpers

    private func iso(_ date: Date) -> String {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f.string(from: date)
    }

}
