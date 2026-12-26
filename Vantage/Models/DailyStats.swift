//
//  DailyStats.swift
//  Vantage
//

import Foundation
import SwiftData

@Model
final class DailyStats {
    var id: UUID = UUID()
    var supabaseId: String?
    var isSynced: Bool = false

    var statDate: Date = Date()
    var totalPnl: Double = 0
    var tradeCount: Int = 0
    var winCount: Int = 0
    var lossCount: Int = 0
    var winRate: Double = 0

    init() {}

    /// Recompute from a list of trades for this day
    func recompute(from trades: [Trade]) {
        tradeCount = trades.count
        winCount = trades.filter { $0.effectiveOutcome == .win }.count
        lossCount = trades.filter { $0.effectiveOutcome == .loss }.count
        totalPnl = trades.map(\.effectivePnl).reduce(0, +)
        winRate = tradeCount > 0 ? (Double(winCount) / Double(tradeCount)) * 100 : 0
    }
}
