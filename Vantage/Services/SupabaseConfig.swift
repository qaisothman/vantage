//
//  SupabaseConfig.swift
//
//  One client for the whole app. The project URL and key are set in VantageShared.swift, because the widgets need
//  them too.
//

import Foundation
import Supabase

enum SupabaseConfig {
    static let client = SupabaseClient(supabaseURL: URL(string: vantageServerURL)!, supabaseKey: vantageServerKey)

    /// The signed-in owner. The simulation has no sign-in and one owner.
    static func userId() async throws -> UUID {
        if vantageSimulation { return UUID(uuidString: "00000000-0000-0000-0000-000000000001")! }
        return try await client.auth.session.user.id
    }
}
