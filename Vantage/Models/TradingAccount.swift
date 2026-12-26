//
//  TradingAccount.swift
//  Vantage
//

import Foundation
import SwiftData

// MARK: - Account Strategy Type

enum AccountStrategy: String, Codable, CaseIterable, Identifiable {
    case dayTrade = "day_trade"
    case swing = "swing"
    case longTerm = "long_term"

    var id: String { rawValue }

    var label: String {
        switch self {
        case .dayTrade: return "Day Trading"
        case .swing: return "Swing"
        case .longTerm: return "Long-Term"
        }
    }

    var icon: String {
        switch self {
        case .dayTrade: return "bolt.fill"
        case .swing: return "chart.xyaxis.line"
        case .longTerm: return "building.columns.fill"
        }
    }

    var subtitle: String {
        switch self {
        case .dayTrade: return "Opened and closed the same day"
        case .swing: return "Multi-day to multi-week holds"
        case .longTerm: return "Weeks to months, larger positions"
        }
    }

    /// Instruments allowed by default for this strategy
    var defaultInstruments: [InstrumentType] {
        switch self {
        case .dayTrade: return [.option, .stock]
        case .swing: return [.option, .stock]
        case .longTerm: return [.stock, .option]
        }
    }

    /// Default risk configs for each strategy
    var defaults: (capital: Double, perTradeRisk: Double, dailyLoss: Double, maxPositions: Int) {
        switch self {
        case .dayTrade: return (capital: 5000, perTradeRisk: 500, dailyLoss: 1000, maxPositions: 3)
        case .swing: return (capital: 10000, perTradeRisk: 1000, dailyLoss: 2000, maxPositions: 5)
        case .longTerm: return (capital: 25000, perTradeRisk: 2500, dailyLoss: 5000, maxPositions: 10)
        }
    }

    var color: String {
        switch self {
        case .dayTrade: return "orange"
        case .swing: return "blue"
        case .longTerm: return "green"
        }
    }
}

// MARK: - Trading Account Model

@Model
final class TradingAccount {
    var id: UUID = UUID()
    var name: String = ""
    var broker: String = ""
    var strategy: AccountStrategy = AccountStrategy.dayTrade

    // MARK: - Capital
    var startingBalance: Double = 0
    var cashBalance: Double = 0
    var realizedPnl: Double = 0

    // MARK: - Risk Rules
    var maxCapital: Double = 0           // Hard cap on total capital allocated
    var maxPerTradeRisk: Double = 0      // Max $ risk per single trade
    var maxDailyLoss: Double = 0         // Stop trading for the day at this loss
    var maxConcurrentPositions: Int = 5  // Max open positions at once

    // MARK: - Allowed Instruments
    var allowedInstrumentsRaw: String = "option,stock"  // Comma-separated

    // MARK: - State
    var isDefault: Bool = false
    var isActive: Bool = true
    var createdAt: Date = Date()

    // MARK: - Supabase sync
    var supabaseId: String?
    var isSynced: Bool = false

    init() {}

    /// Create with strategy defaults
    init(strategy: AccountStrategy, broker: String = "") {
        let d = strategy.defaults
        self.name = strategy.label
        self.strategy = strategy
        self.broker = broker
        self.maxCapital = d.capital
        self.startingBalance = d.capital
        self.cashBalance = d.capital
        self.maxPerTradeRisk = d.perTradeRisk
        self.maxDailyLoss = d.dailyLoss
        self.maxConcurrentPositions = d.maxPositions
        self.allowedInstrumentsRaw = strategy.defaultInstruments.map(\.rawValue).joined(separator: ",")
    }

    // MARK: - Computed

    var allowedInstruments: [InstrumentType] {
        get {
            allowedInstrumentsRaw
                .split(separator: ",")
                .compactMap { InstrumentType(rawValue: String($0)) }
        }
        set {
            allowedInstrumentsRaw = newValue.map(\.rawValue).joined(separator: ",")
        }
    }

    var accountValue: Double { cashBalance }

    var totalReturn: Double {
        guard startingBalance > 0 else { return 0 }
        return ((cashBalance - startingBalance) / startingBalance) * 100
    }

    var capitalUtilization: Double {
        guard maxCapital > 0 else { return 0 }
        let invested = maxCapital - cashBalance
        return (invested / maxCapital) * 100
    }

    var displayName: String {
        broker.isEmpty ? name : "\(name) (\(broker))"
    }

    // MARK: - Risk Checks

    /// Returns true if adding this trade would exceed per-trade risk
    func exceedsPerTradeRisk(cost: Double) -> Bool {
        cost > maxPerTradeRisk && maxPerTradeRisk > 0
    }

    /// Returns true if daily loss limit has been hit
    func dailyLossLimitHit(todayPnl: Double) -> Bool {
        todayPnl < 0 && abs(todayPnl) >= maxDailyLoss && maxDailyLoss > 0
    }

    /// Returns true if max concurrent positions reached
    func atPositionLimit(currentOpenCount: Int) -> Bool {
        currentOpenCount >= maxConcurrentPositions && maxConcurrentPositions > 0
    }

    /// Returns true if this instrument is allowed for this account
    func allows(instrument: InstrumentType) -> Bool {
        allowedInstruments.contains(instrument)
    }
}

// MARK: - Default Account Setup

extension TradingAccount {
    /// Creates the 3 default strategy accounts. Call on first launch.
    static func createDefaults(in modelContext: ModelContext) {
        let existing = (try? modelContext.fetch(FetchDescriptor<TradingAccount>())) ?? []
        guard existing.isEmpty else { return }

        let dayTrade = TradingAccount(strategy: .dayTrade)

        let swing = TradingAccount(strategy: .swing)

        let longTerm = TradingAccount(strategy: .longTerm)
        longTerm.isDefault = true

        modelContext.insert(dayTrade)
        modelContext.insert(swing)
        modelContext.insert(longTerm)

        try? modelContext.save()
    }
}
