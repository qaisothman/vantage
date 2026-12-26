//
//  VantageApp.swift
//  Vantage
//

import SwiftUI
import SwiftData
#if os(iOS)
import UIKit
#endif

// MARK: - AppDelegate for APNs

#if os(iOS)
class AppDelegate: NSObject, UIApplicationDelegate {
    func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        AlertNotificationService.shared.registerDeviceToken(deviceToken)
    }

    func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: Error
    ) {
        print("[APNs] Registration failed: \(error.localizedDescription)")
    }
}
#endif

// MARK: - App

@main
struct VantageApp: App {
    #if os(iOS)
    @UIApplicationDelegateAdaptor(AppDelegate.self) var appDelegate
    #endif
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var authVM = AuthViewModel()

    init() {
        AlertNotificationService.shared.setup()
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(authVM)
        }
        .modelContainer(for: [
            Trade.self,
            Position.self,
            PortfolioSnapshot.self,
            DailyStats.self,
            TradingAccount.self
        ])
        .onChange(of: scenePhase) { _, newPhase in
            switch newPhase {
            case .active:
                AlertNotificationService.shared.startPolling()
                // Re-register APNs on every foreground so the token never goes stale: a push to a dead token is lost.
                guard !vantageSimulation else { return }
                #if os(iOS)
                UIApplication.shared.registerForRemoteNotifications()
                #elseif os(macOS)
                NSApplication.shared.registerForRemoteNotifications()
                #endif
            case .background, .inactive:
                AlertNotificationService.shared.stopPolling()
            @unknown default:
                break
            }
        }
    }
}
