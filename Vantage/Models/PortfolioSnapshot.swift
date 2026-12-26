//
//  PortfolioSnapshot.swift
//  Vantage
//

import Foundation
import SwiftData

@Model
final class PortfolioSnapshot {
    var id: UUID = UUID()
    var supabaseId: String?
    var isSynced: Bool = false

    var snapshotDate: Date = Date()
    var totalValue: Double = 0
    var cashBalance: Double = 0
    var investedValue: Double = 0
    var dailyPnl: Double = 0
    var totalRealizedPnl: Double = 0
    var totalUnrealizedPnl: Double = 0

    init() {}
}
