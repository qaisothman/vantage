//
//  LogTradeIntent.swift
//  Vantage
//

import AppIntents
import SwiftData

// MARK: - Log Trade via Siri

struct LogTradeIntent: AppIntent {
    static var title: LocalizedStringResource = "Log a Trade"
    static var description = IntentDescription("Log a completed trade to your Vantage journal")
    static var openAppWhenRun: Bool = false

    @Parameter(title: "Ticker", description: "e.g. SPY, QQQ, AAPL")
    var ticker: String

    @Parameter(title: "Direction", description: "CALL, PUT, LONG, or SHORT")
    var direction: TradeDirectionEntity

    @Parameter(title: "Entry Price")
    var entryPrice: Double

    @Parameter(title: "Exit Price")
    var exitPrice: Double

    @Parameter(title: "Contracts / Shares", default: 1)
    var size: Int

    @Parameter(title: "Strike Price", default: nil)
    var strike: Double?

    @Parameter(title: "Instrument Type", default: .option)
    var instrumentType: InstrumentTypeEntity

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let directionMultiplier: Double = (direction == .put || direction == .short) ? -1 : 1
        let multiplier: Double
        switch instrumentType {
        case .option: multiplier = Double(size) * 100
        case .stock: multiplier = Double(size)
        }
        let pnl = directionMultiplier * (exitPrice - entryPrice) * multiplier
        let outcome = pnl > 5 ? "WIN" : (pnl < -5 ? "LOSS" : "SCRATCH")

        // Save via SwiftData
        // MUST match the app's full schema — a partial entity list against the
        // same store throws a schema mismatch and the intent fails every time.
        let container = try ModelContainer(for: Trade.self, Position.self, PortfolioSnapshot.self,
                                           DailyStats.self, TradingAccount.self)
        let context = ModelContext(container)

        let trade = Trade()
        trade.ticker = ticker.uppercased()
        trade.direction = direction.toTradeDirection
        trade.instrumentType = instrumentType.toInstrumentType
        trade.entryPrice = entryPrice
        trade.exitPrice = exitPrice
        trade.pnl = pnl
        trade.outcome = pnl > 5 ? .win : (pnl < -5 ? .loss : .scratch)
        trade.tradeDate = Date()
        trade.entryTime = Date()
        trade.exitTime = Date()
        trade.strike = strike

        switch instrumentType {
        case .option: trade.contracts = size
        case .stock: trade.shares = Double(size)
        }

        trade.pnlPercent = {
            let cost: Double
            switch instrumentType {
            case .option: cost = entryPrice * Double(size) * 100
            case .stock: cost = entryPrice * Double(size)
            }
            guard cost > 0 else { return 0 }
            return (pnl / cost) * 100
        }()

        context.insert(trade)
        try context.save()

        let pnlFormatted = String(format: "$%.2f", pnl)
        return .result(dialog: "\(outcome): \(ticker.uppercased()) \(direction.rawValue) — P&L \(pnlFormatted)")
    }
}

// MARK: - App Intents Enums

enum TradeDirectionEntity: String, AppEnum {
    case call = "CALL"
    case put = "PUT"
    case long = "LONG"
    case short = "SHORT"

    static var typeDisplayRepresentation = TypeDisplayRepresentation(name: "Direction")
    static var caseDisplayRepresentations: [TradeDirectionEntity: DisplayRepresentation] = [
        .call: "Call",
        .put: "Put",
        .long: "Long",
        .short: "Short"
    ]

    var toTradeDirection: TradeDirection {
        switch self {
        case .call: return .call
        case .put: return .put
        case .long: return .long
        case .short: return .short
        }
    }
}

enum InstrumentTypeEntity: String, AppEnum {
    case option
    case stock

    static var typeDisplayRepresentation = TypeDisplayRepresentation(name: "Instrument Type")
    static var caseDisplayRepresentations: [InstrumentTypeEntity: DisplayRepresentation] = [
        .option: "Option",
        .stock: "Stock"
    ]

    var toInstrumentType: InstrumentType {
        switch self {
        case .option: return .option
        case .stock: return .stock
        }
    }
}

// MARK: - Shortcuts Provider

struct VantageShortcutsProvider: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: LogTradeIntent(),
            phrases: [
                "Log a trade in \(.applicationName)",
                "Log trade in \(.applicationName)",
                "Record a trade in \(.applicationName)"
            ],
            shortTitle: "Log Trade",
            systemImageName: "chart.line.uptrend.xyaxis"
        )
    }
}
