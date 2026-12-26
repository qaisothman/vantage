//
//  TradeLiveActivity.swift
//  VantageWidgets
//
//  Lock Screen + Dynamic Island for one followed trade: P&L now, how far the stop and target are,
//  and Sell (tap twice). Updated by the server through the 'live-activity' edge function (ibkr_bridge/liveact.py),
//  so it stays current with the app closed. Monochrome; green / red only for money, red for a stop that is close.
//

import ActivityKit
import WidgetKit
import SwiftUI
import AppIntents

private let green = Color(red: 0.24, green: 0.78, blue: 0.52)
private let red = Color(red: 0.93, green: 0.36, blue: 0.36)

private func pc(_ v: Double) -> Color { v > 0 ? green : v < 0 ? red : .secondary }
private func usd(_ v: Double) -> String {
    (v >= 0 ? "+" : "−") + abs(v).formatted(.currency(code: "USD").precision(.fractionLength(0)))
}
private func px(_ v: Double) -> String { String(format: v >= 1000 ? "%.0f" : "%.2f", v) }

struct TradeLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: TradeActivityAttributes.self) { ctx in
            TradeLockView(a: ctx.attributes, s: ctx.state)
                .activityBackgroundTint(Color.black.opacity(0.85))
                .activitySystemActionForegroundColor(.white)
        } dynamicIsland: { ctx in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(ctx.attributes.label).font(.system(size: 15, weight: .bold, design: .monospaced))
                        Text(px(ctx.state.last)).font(.system(size: 13, weight: .semibold, design: .rounded)).foregroundStyle(.secondary)
                    }
                }
                DynamicIslandExpandedRegion(.trailing) {
                    VStack(alignment: .trailing, spacing: 2) {
                        Text(usd(ctx.state.pnl)).font(.system(size: 17, weight: .bold, design: .rounded)).foregroundStyle(pc(ctx.state.pnl))
                        Text(String(format: "%+.1f%%", ctx.state.pnlPct * 100)).font(.system(size: 12, weight: .semibold)).foregroundStyle(pc(ctx.state.pnl))
                    }
                }
                DynamicIslandExpandedRegion(.bottom) {
                    HStack {
                        DistanceLine(s: ctx.state, isOption: ctx.attributes.isOption)
                        Spacer()
                        if !ctx.attributes.isOption { SellButton(symbol: ctx.attributes.symbol, s: ctx.state) }
                    }
                }
            } compactLeading: {
                Text(ctx.attributes.label).font(.system(size: 12, weight: .bold, design: .monospaced)).lineLimit(1)
            } compactTrailing: {
                Text(usd(ctx.state.pnl)).font(.system(size: 12, weight: .bold, design: .rounded)).foregroundStyle(pc(ctx.state.pnl))
            } minimal: {
                Image(systemName: ctx.state.pnl >= 0 ? "arrow.up" : "arrow.down").foregroundStyle(pc(ctx.state.pnl))
            }
            .widgetURL(URL(string: "vantage://today"))
        }
    }
}

struct TradeLockView: View {
    let a: TradeActivityAttributes
    let s: TradeActivityAttributes.ContentState
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(a.label).font(.system(size: 17, weight: .bold, design: .monospaced)).foregroundStyle(.white)
                    Text("\(String(format: "%g", s.qty)) @ \(px(s.avg)) · now \(px(s.last))")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Spacer()
                VStack(alignment: .trailing, spacing: 2) {
                    Text(usd(s.pnl)).font(.system(size: 26, weight: .bold, design: .rounded)).foregroundStyle(pc(s.pnl))
                    Text(String(format: "%+.1f%% · today %@", s.pnlPct * 100, usd(s.dayPnl)))
                        .font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                }
            }
            RiskBar(s: s)
            HStack {
                DistanceLine(s: s, isOption: a.isOption)
                Spacer()
                if !a.isOption { SellButton(symbol: a.symbol, s: s) }
            }
            if let n = s.note, !n.isEmpty {
                Text(n).font(.system(size: 11, weight: .semibold)).foregroundStyle(s.armedUntil > Date().timeIntervalSince1970 ? .orange : .secondary)
            }
        }
        .padding(16)
    }
}

/// Stop ← price → target on one bar.
struct RiskBar: View {
    let s: TradeActivityAttributes.ContentState
    var body: some View {
        GeometryReader { g in
            let lo = s.stop ?? min(s.avg, s.last) * 0.95
            let hi = s.target ?? max(s.avg, s.last) * 1.05
            let span = max(hi - lo, 0.0001)
            let x = { (v: Double) in CGFloat(min(max((v - lo) / span, 0), 1)) * g.size.width }
            ZStack(alignment: .leading) {
                Capsule().fill(Color.white.opacity(0.12)).frame(height: 4)
                Rectangle().fill(Color.white.opacity(0.5)).frame(width: 1.5, height: 10).offset(x: x(s.avg))
                Circle().fill(Color.white).frame(width: 9, height: 9).offset(x: x(s.last) - 4.5)
            }
            .frame(maxHeight: .infinity)
        }
        .frame(height: 12)
    }
}

struct DistanceLine: View {
    let s: TradeActivityAttributes.ContentState
    var isOption = false
    var body: some View {
        HStack(spacing: 10) {
            if let d = s.stopDist {
                Label(String(format: "stop %.1f%% away", d * 100), systemImage: "shield")
                    .foregroundStyle(d < 0.01 ? red : .secondary)
            } else if isOption {                    // option exits are watched by the system, not a resting stop
                Label("exits watched", systemImage: "eye").foregroundStyle(.secondary)
            } else {
                Label("no stop", systemImage: "exclamationmark.shield").foregroundStyle(red)
            }
            if let t = s.targetDist { Text(String(format: "target %+.1f%%", t * 100)).foregroundStyle(.secondary) }
        }
        .font(.system(size: 12, weight: .semibold))
        .lineLimit(1)
    }
}

struct SellButton: View {
    let symbol: String
    let s: TradeActivityAttributes.ContentState
    var body: some View {
        let armed = s.armedUntil > Date().timeIntervalSince1970
        Button(intent: SellNowIntent(symbol: symbol)) {
            Text(armed ? "Tap to confirm" : "Sell")
                .font(.system(size: 13, weight: .bold))
                .padding(.horizontal, 14).padding(.vertical, 6)
                .foregroundStyle(armed ? Color.white : Color.black)
                .background(armed ? red : Color.white, in: Capsule())
        }
        .buttonStyle(.plain)
    }
}
