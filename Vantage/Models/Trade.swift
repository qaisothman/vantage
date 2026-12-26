//
//  Trade.swift
//  Vantage
//

import Foundation
import SwiftData

@Model
final class Trade {
    var id: UUID = UUID()
    var supabaseId: String?
    var isSynced: Bool = false
    var createdAt: Date = Date()

    // MARK: - When
    var tradeDate: Date = Date()
    var entryTime: Date?
    var exitTime: Date?

    // MARK: - What
    var instrumentType: InstrumentType = InstrumentType.option
    var ticker: String = ""
    var direction: TradeDirection = TradeDirection.call

    // MARK: - Options specific
    var strike: Double?
    var expiry: Date?

    // MARK: - Size
    var contracts: Int?
    var shares: Double?
    var quantity: Double?

    // MARK: - Prices
    var entryPrice: Double = 0
    var exitPrice: Double = 0
    var commission: Double = 0

    // MARK: - Result
    var pnl: Double?
    var pnlPercent: Double?
    var outcome: TradeOutcome = TradeOutcome.scratch

    // MARK: - Context
    var marketCatalyst: String = ""
    var thesis: String = ""
    var notes: String = ""
    var emotionEntry: EmotionType?
    var emotionExit: EmotionType?
    var grade: TradeGrade?

    // MARK: - Market data at entry
    var spyPriceEntry: Double?
    var qqqPriceEntry: Double?
    var vixEntry: Double?

    // MARK: - Signal attribution
    var signalNotes: String = ""

    // MARK: - Account
    var accountId: UUID?
    var accountName: String = ""

    init() {}

    // MARK: - Computed

    var calculatedPnl: Double {
        let multiplier: Double
        switch instrumentType {
        case .option: multiplier = Double(contracts ?? 1) * 100
        case .stock: multiplier = shares ?? 1
        }
        let directionMultiplier: Double = (direction == .short || direction == .put) ? -1 : 1
        return directionMultiplier * (exitPrice - entryPrice) * multiplier - commission
    }

    var calculatedPnlPercent: Double {
        let cost: Double
        switch instrumentType {
        case .option: cost = entryPrice * Double(contracts ?? 1) * 100
        case .stock: cost = entryPrice * (shares ?? 1)
        }
        guard cost > 0 else { return 0 }
        return (calculatedPnl / cost) * 100
    }

    var calculatedOutcome: TradeOutcome {
        let pnl = calculatedPnl
        if pnl > 5 { return .win }
        if pnl < -5 { return .loss }
        return .scratch
    }

    /// Returns stored P&L if available, otherwise computes from prices (only if exit exists)
    var effectivePnl: Double {
        if let stored = pnl { return stored }
        guard exitPrice > 0 else { return 0 }
        return calculatedPnl
    }

    /// Returns stored outcome if P&L was computed, otherwise derives from prices
    var effectiveOutcome: TradeOutcome {
        if pnl != nil { return outcome }
        guard exitPrice > 0 else { return .scratch }
        return calculatedOutcome
    }

    /// Call before saving to auto-populate result fields
    func computeResults() {
        guard exitPrice > 0 else { return }
        pnl = calculatedPnl
        pnlPercent = calculatedPnlPercent
        outcome = calculatedOutcome
    }

    // MARK: - Display helpers

    var sizeLabel: String {
        switch instrumentType {
        case .option:
            let c = contracts ?? 0
            return "\(c) contract\(c == 1 ? "" : "s")"
        case .stock:
            return "\(Int(shares ?? 0)) shares"
        }
    }

    var directionBadge: String {
        direction.label
    }
}
