//
//  Simulation.swift
//  Vantage
//
//  With blank server settings the app shows a simulated day: `python -m ibkr_bridge sim --app` on this Mac answers in
//  the place of Supabase (ibkr_bridge/sim/app.py). Nothing on the screen is real, and the app says so.
//

import SwiftUI
import Combine
import Supabase

/// "Real" becomes "Simulated" in the simulation, so no page calls the made-up account real.
nonisolated func accountText(_ text: String) -> String {
    guard vantageSimulation else { return text }
    return [("REAL[- ]MONEY", "SIMULATED"), ("Real[- ]money", "Simulated"), ("real[- ]money", "simulated"),
            ("\\bREAL\\b", "SIMULATED"), ("\\bReal\\b", "Simulated"), ("\\breal\\b", "simulated")]
        .reduce(text) { $0.replacingOccurrences(of: $1.0, with: $1.1, options: .regularExpression) }
}

/// Today, or the simulated day: calendars and "this week" follow the made-up market.
nonisolated func appToday() -> Date { simulatedDay ?? Date() }
nonisolated(unsafe) private var simulatedDay: Date?

@MainActor
final class SimulationStore: ObservableObject {
    static let shared = SimulationStore()

    struct Status: Decodable, Equatable {
        struct Move: Decodable, Equatable, Identifiable {
            let key: String
            let label: String
            var id: String { key }
        }
        let ready: Bool
        let clock: String           // "22 Dec, 10:15", New York time in the simulated day
        let day: String             // "2026-12-22"
        let moves: [Move]           // what the price can do next: the owner chooses
        let result: String?
    }
    @Published private(set) var status: Status?
    @Published private(set) var reachable = true

    func load() async {
        let s: Status? = try? await SupabaseConfig.client.rpc("simulation_status").execute().value
        if s?.day != status?.day { simulatedDay = s.flatMap { try? Date($0.day + "T12:00:00Z", strategy: .iso8601) } }
        if s != status { status = s }
        if (s != nil) != reachable { reachable = s != nil }
    }

    func choose(_ move: Status.Move) async {
        _ = try? await SupabaseConfig.client.rpc("simulation_move", params: ["p_move": move.key]).execute()
        await load()
    }

    /// Runs while the banner is on the screen.
    func run() async {
        while !Task.isCancelled {
            await load()
            try? await Task.sleep(for: .seconds(2))
        }
    }
}

/// On every tab in the simulation: the simulated time, and the choice of what the price does next.
struct SimulationBanner: View {
    @ObservedObject private var store = SimulationStore.shared

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(line)
                .font(.footnote.weight(.semibold))
                .foregroundStyle(store.reachable ? Color.primary : Color.orange)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("simulation.status")
            if let moves = store.status?.moves, !moves.isEmpty {
                Text("You hold the shares. What does the price do next?").font(.footnote).foregroundStyle(.secondary)
                ForEach(moves) { m in
                    Button(m.label) { Task { await store.choose(m) } }
                        .font(.footnote.weight(.semibold))
                        .buttonStyle(.bordered).tint(.white)
                        .accessibilityIdentifier("simulation.move.\(m.key)")
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 14).padding(.vertical, 8)
        .background(Color.vantageCard)
        .task { await store.run() }
    }

    private var line: String {
        guard store.reachable else { return "The simulation isn't running. Start it with: python -m ibkr_bridge sim --app" }
        guard let s = store.status, s.ready else { return "Simulation · starting" }
        if let r = s.result { return "Simulation ended · \(r)" }
        return "Simulation · made-up prices · \(s.clock) New York"
    }
}
