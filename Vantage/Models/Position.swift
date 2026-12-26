//
//  Position.swift
//  Vantage
//

import Foundation
import SwiftData

@Model
final class Position {
    var id: UUID = UUID()
    var supabaseId: String?
    var isSynced: Bool = false
    var createdAt: Date = Date()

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

    // MARK: - Entry
    var entryPrice: Double = 0
    var entryDate: Date = Date()
    var commission: Double = 0

    // MARK: - Current (manually updated)
    var currentPrice: Double?
    var lastUpdated: Date?

    // MARK: - Plan
    var thesis: String = ""
    var targetPrice: Double?
    var stopPrice: Double?
    var notes: String = ""

    // MARK: - Status
    var status: String = "open"  // "open" | "closed"
    var closedAt: Date?

    // MARK: - Account
    var accountId: UUID?
    var accountName: String = ""

    // MARK: - Market data at entry
    var spyPriceEntry: Double?
    var qqqPriceEntry: Double?
    var vixEntry: Double?

    init() {}

    // MARK: - Computed

    var isOpen: Bool { status == "open" }

    var unrealizedPnl: Double? {
        guard let currentPrice else { return nil }
        let multiplier: Double
        switch instrumentType {
        case .option: multiplier = Double(contracts ?? 1) * 100
        case .stock: multiplier = shares ?? 1
        }
        let directionMultiplier: Double = (direction == .short || direction == .put) ? -1 : 1
        return directionMultiplier * (currentPrice - entryPrice) * multiplier - commission
    }

    var unrealizedPnlPercent: Double? {
        guard let pnl = unrealizedPnl else { return nil }
        let cost: Double
        switch instrumentType {
        case .option: cost = entryPrice * Double(contracts ?? 1) * 100
        case .stock: cost = entryPrice * (shares ?? 1)
        }
        guard cost > 0 else { return nil }
        return (pnl / cost) * 100
    }

    /// Days to expiry — nil if not an option or no expiry set
    var daysToExpiry: Int? {
        guard instrumentType == .option, let expiry else { return nil }
        return Calendar.current.dateComponents([.day], from: .now, to: expiry).day
    }

    /// True if option expires within 2 days
    var isExpiryWarning: Bool {
        guard let dte = daysToExpiry else { return false }
        return dte <= 2
    }

    var sizeLabel: String {
        switch instrumentType {
        case .option:
            let c = contracts ?? 0
            return "\(c) contract\(c == 1 ? "" : "s")"
        case .stock:
            return "\(Int(shares ?? 0)) shares"
        }
    }
}
