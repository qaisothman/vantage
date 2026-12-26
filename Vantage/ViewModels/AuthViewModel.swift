//
//  AuthViewModel.swift
//  Vantage
//

import Foundation
import Combine
import Supabase

@MainActor
final class AuthViewModel: ObservableObject {
    @Published var isAuthenticated = false
    @Published var isLoading = true
    @Published var errorMessage: String?

    private let client = SupabaseConfig.client

    init() {
        Task { await checkSession() }
    }

    /// App Group for sharing auth token with widget extension
    private static let appGroupID = "group.com.example.vantage"

    // MARK: - Check existing session

    func checkSession() async {
        guard !vantageSimulation else {
            isAuthenticated = true
            isLoading = false
            return
        }
        isLoading = true
        do {
            let session = try await client.auth.session
            isAuthenticated = true
            print("[Auth] Restored session for \(session.user.email ?? "unknown")")
            Self.shareTokenWithWidget(session.accessToken)
            await saveDeviceTokenIfNeeded()
        } catch {
            isAuthenticated = false
            print("[Auth] No existing session")
        }
        isLoading = false
    }

    // MARK: - Sign In

    func signIn(email: String, password: String) async {
        errorMessage = nil
        isLoading = true
        do {
            let session = try await client.auth.signIn(
                email: email,
                password: password
            )
            isAuthenticated = true
            print("[Auth] Signed in: \(session.user.email ?? "")")
            Self.shareTokenWithWidget(session.accessToken)
            await saveDeviceTokenIfNeeded()
        } catch {
            errorMessage = error.localizedDescription
            print("[Auth] Sign in error: \(error.localizedDescription)")
        }
        isLoading = false
    }

    // MARK: - Sign Out

    func signOut() async {
        do {
            try await client.auth.signOut()
        } catch {
            print("[Auth] Sign out error: \(error.localizedDescription)")
        }
        isAuthenticated = false
        Self.clearWidgetToken()
    }

    // MARK: - Widget Token Sharing

    /// Save the access token to App Group UserDefaults so the widget can authenticate
    private static func shareTokenWithWidget(_ token: String) {
        guard let defaults = UserDefaults(suiteName: appGroupID) else { return }
        defaults.set(token, forKey: "supabase_access_token")
        print("[Auth] Shared token with widget via App Group")
    }

    /// Clear the token on sign out
    private static func clearWidgetToken() {
        guard let defaults = UserDefaults(suiteName: appGroupID) else { return }
        defaults.removeObject(forKey: "supabase_access_token")
    }

    // MARK: - Save device token after auth

    private func saveDeviceTokenIfNeeded() async {
        guard let tokenData = AlertNotificationService.shared.pendingDeviceToken else { return }
        await AlertNotificationService.shared.saveDeviceToken(tokenData)
    }
}
