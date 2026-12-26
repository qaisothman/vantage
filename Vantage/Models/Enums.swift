//
//  Enums.swift
//  Vantage
//

import Foundation

// MARK: - Instrument Type

enum InstrumentType: String, Codable, CaseIterable, Identifiable {
    case option
    case stock

    var id: String { rawValue }

    var label: String {
        switch self {
        case .option: return "Option"
        case .stock: return "Stock"
        }
    }

    var icon: String {
        switch self {
        case .option: return "chart.line.uptrend.xyaxis"
        case .stock: return "building.columns"
        }
    }
}

// MARK: - Trade Direction

enum TradeDirection: String, Codable, CaseIterable, Identifiable {
    case call = "CALL"
    case put = "PUT"
    case long = "LONG"
    case short = "SHORT"

    var id: String { rawValue }

    var label: String { rawValue }

    /// Directions valid for a given instrument type
    static func directions(for type: InstrumentType) -> [TradeDirection] {
        switch type {
        case .option: return [.call, .put]
        case .stock: return [.long, .short]
        }
    }
}

// MARK: - Trade Outcome

enum TradeOutcome: String, Codable, CaseIterable, Identifiable {
    case win = "WIN"
    case loss = "LOSS"
    case scratch = "SCRATCH"

    var id: String { rawValue }

    var label: String { rawValue }
}

// MARK: - Emotion Type

enum EmotionType: String, Codable, CaseIterable, Identifiable {
    case calm
    case confident
    case anxious
    case fomo
    case revenge
    case greedy
    case fearful
    case neutral

    var id: String { rawValue }

    var label: String { rawValue.capitalized }

    var icon: String {
        switch self {
        case .calm: return "leaf"
        case .confident: return "hand.thumbsup"
        case .anxious: return "exclamationmark.triangle"
        case .fomo: return "clock.badge.exclamationmark"
        case .revenge: return "flame"
        case .greedy: return "dollarsign.circle"
        case .fearful: return "eye.slash"
        case .neutral: return "minus.circle"
        }
    }
}

// MARK: - Trade Grade

enum TradeGrade: String, Codable, CaseIterable, Identifiable {
    case a = "A"
    case b = "B"
    case c = "C"
    case d = "D"
    case f = "F"

    var id: String { rawValue }

    var label: String { rawValue }
}
