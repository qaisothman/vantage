//
//  DayCell.swift
//  Vantage
//

import SwiftUI

struct DayCell: View {
    let date: Date
    let stats: DayCellData?
    let isToday: Bool

    var body: some View {
        VStack(spacing: 2) {
            // Day number
            Text("\(date.dayNumber)")
                .font(.caption2)
                .foregroundStyle(isToday ? .white : .secondary)

            if let stats {
                // P&L
                Text(PnLFormatter.currencyShort(stats.pnl))
                    .font(.system(size: 11, weight: .bold).monospacedDigit())
                    .foregroundStyle(Color.pnlColor(stats.pnl))
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)

                // Trade count + win rate
                HStack(spacing: 2) {
                    Text("\(stats.tradeCount)")
                        .font(.system(size: 9))
                    if stats.tradeCount > 0 {
                        Text("· \(Int(stats.winRate))%")
                            .font(.system(size: 9))
                    }
                }
                .foregroundStyle(.secondary)
            } else {
                Spacer()
            }
        }
        .frame(maxWidth: .infinity, minHeight: 52)
        .background(
            RoundedRectangle(cornerRadius: 6)
                .fill(cellBackground)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 6)
                .stroke(isToday ? Color.accentColor : Color.clear, lineWidth: 1.5)
        )
    }

    private var cellBackground: Color {
        if let stats, stats.tradeCount > 0 {
            return Color.pnlColor(stats.pnl).opacity(0.08)
        }
        return Color.clear
    }
}

// MARK: - Data for a day cell

struct DayCellData {
    let pnl: Double
    let tradeCount: Int
    let winRate: Double
}
