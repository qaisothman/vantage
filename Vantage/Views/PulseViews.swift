//
//  PulseViews.swift
//  Vantage
//
//  Market pulse (ibkr_bridge/pulse.py, on the server): trend of the main indexes and the next
//  levels, VIX, macro, and today's alerts and briefs.
//

import SwiftUI
import Combine

private func trendColor(_ t: String) -> Color {
    let x = t.lowercased()
    if x.contains("downtrend") || x.contains("bear") { return Color.vantageRed }
    if x.contains("uptrend") { return x.contains("pullback") ? Color.orange : Color.vantageGreen }
    return Color.secondary
}

struct PulseView: View {
    @ObservedObject private var store = BridgeDocsStore.shared
    @State private var openAlert: String?
    private let timer = Timer.publish(every: 60, on: .main, in: .common).autoconnect()

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let p = store.pulse {
                    tiles(p)
                    if !p.alerts.isEmpty { alertsCard(p.alerts) }
                    if let b = p.briefs, !b.isEmpty { briefsCard(b) }
                    ForEach(p.instruments) { i in ladder(i) }
                    if let v = p.vix { volCard(v, p.expectedMove) }
                    if let m = p.macro, !m.isEmpty { macroCard(m) }
                } else if store.loading {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                } else {
                    BDEmpty(text: "No pulse yet — it refreshes every 3 minutes, 08:30–16:20 New York.")
                }
            }
            .padding(.horizontal, 12).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Market pulse")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load(force: true) }
        .task { if store.pulse == nil { await store.load() } }
        .onReceive(timer) { _ in Task { await store.load() } }
    }

    // MARK: index tiles

    private func tiles(_ p: BDPulse) -> some View {
        let cols = [GridItem(.adaptive(minimum: 150), spacing: 8)]
        return LazyVGrid(columns: cols, spacing: 8) {
            ForEach(p.instruments) { i in
                tile(i.symbol, Fmt.price(i.price), String(format: "%+.2f%%", i.chg * 100), Fmt.pnlColor(i.chg),
                     i.priceNote.map { "\($0) · \(i.trend)" } ?? i.trend, .secondary)   // no colour for a label
            }
            if let v = p.vix {
                tile("VIX", String(format: "%.2f", v.level), v.chg.map { String(format: "%+.0f%%", $0 * 100) } ?? "",
                     (v.chg ?? 0) > 0 ? Color.vantageRed : Color.vantageGreen, v.band, vixColor(v.level))
            }
        }
    }

    private func tile(_ sym: String, _ px: String, _ chg: String, _ chgColor: Color, _ status: String, _ stColor: Color) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(sym).font(.system(size: 13, weight: .heavy)).foregroundStyle(.secondary)
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(px).font(.system(size: 17, weight: .bold, design: .monospaced)).lineLimit(1).minimumScaleFactor(0.7)
                Text(chg).font(.system(size: 13, weight: .semibold, design: .monospaced)).foregroundStyle(chgColor)
            }
            Text(status).font(.system(size: 12, weight: .semibold)).foregroundStyle(stColor).lineLimit(1).minimumScaleFactor(0.8)
        }
        .padding(10).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 12))
    }

    // MARK: alerts (time · headline; tap for the detail)

    private func alertsCard(_ alerts: [BDPulseAlert]) -> some View {
        BDCard {
            Text(usMarketWeekendNow() ? "FRIDAY'S ALERTS" : "TODAY'S ALERTS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            VStack(spacing: 0) {
                ForEach(alerts) { a in
                    let parts = a.body.components(separatedBy: " | ").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
                    let open = openAlert == a.id
                    Button { withAnimation(.easeInOut(duration: 0.15)) { openAlert = open ? nil : a.id } } label: {
                        VStack(alignment: .leading, spacing: 3) {
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                Text(a.t ?? a.at ?? "").font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                                    .frame(width: 40, alignment: .leading)
                                Text(prettyContracts(a.title)).font(.system(size: 14, weight: .semibold))
                                    .lineLimit(open ? nil : 1).frame(maxWidth: .infinity, alignment: .leading)
                                if parts.count > 1 {
                                    Image(systemName: open ? "chevron.up" : "chevron.down").font(.system(size: 11)).foregroundStyle(.secondary)
                                }
                            }
                            if let first = parts.first {
                                Text(prettyContracts(first)).font(.system(size: 12)).foregroundStyle(.secondary)
                                    .lineLimit(open ? nil : 1).padding(.leading, 48)
                            }
                            if open {
                                ForEach(parts.dropFirst(), id: \.self) { line in
                                    Text(prettyContracts(line)).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                                        .fixedSize(horizontal: false, vertical: true).padding(.leading, 48)
                                }
                            }
                        }
                        .padding(.vertical, 6).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    if a.id != alerts.last?.id { Divider().overlay(Color.vantageBorder) }
                }
            }
        }
    }

    // MARK: briefs (latest open, older collapsed)

    private func briefsCard(_ b: [String: BDPulseAlert]) -> some View {
        let order = ["close", "mid", "pre"].filter { b[$0] != nil }
        return BDCard {
            Text("BRIEFS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            ForEach(Array(order.enumerated()), id: \.element) { n, k in
                let x = b[k]!
                if n == 0 {
                    briefBody(x)
                } else {
                    DisclosureGroup {
                        briefBody(x, showTitle: false)
                    } label: {
                        Text("\(x.at ?? "") · \(x.title)").font(.system(size: 13, weight: .semibold)).lineLimit(1)
                    }
                    .tint(Color.secondary)
                }
            }
        }
    }

    private func briefBody(_ x: BDPulseAlert, showTitle: Bool = true) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            if showTitle {
                Text("\(x.at ?? "") · \(x.title)").font(.system(size: 14, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
            }
            ForEach(x.body.components(separatedBy: " | ").filter { !$0.isEmpty }, id: \.self) { line in
                Text(prettyContracts(line)).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    // MARK: levels

    private func ladder(_ i: BDPulseInst) -> some View {
        BDCard {
            HStack(alignment: .firstTextBaseline) {
                Text(i.symbol).font(.system(size: 15, weight: .bold))
                Text(Fmt.price(i.price)).font(.system(size: 13, design: .monospaced))
                Text(String(format: "%+.2f%%", i.chg * 100)).foregroundStyle(Fmt.pnlColor(i.chg)).font(.system(size: 14, design: .monospaced))
                Spacer()
                BDBadge(text: i.trend.uppercased(), color: trendColor(i.trend))
            }
            HStack(spacing: 12) {
                if let n = i.priceNote { Text(n).foregroundStyle(Color.secondary) }
                if let r = i.rsi { Text("RSI \(r)") }
                if let lo = i.low, let hi = i.high { Text("day \(Fmt.price(lo)) – \(Fmt.price(hi))") }
            }
            .font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
            let near = i.levels.sorted { abs($0.price - i.price) < abs($1.price - i.price) }.prefix(10).sorted { $0.price > $1.price }
            let firstBelow = near.firstIndex { $0.price <= i.price }
            VStack(spacing: 3) {
                ForEach(Array(near.enumerated()), id: \.element.id) { n, lv in
                    if n == firstBelow { priceLine(i.price) }
                    HStack(spacing: 8) {
                        Circle().fill(lv.price > i.price ? Color.vantageRed : Color.vantageGreen).frame(width: 6, height: 6)
                        Text(lv.name).font(.system(size: 13)).lineLimit(1).frame(maxWidth: .infinity, alignment: .leading)
                        Text(Fmt.price(lv.price)).font(.system(size: 13, weight: .semibold, design: .monospaced))
                        Text(String(format: "%+.1f%%", (lv.price / i.price - 1) * 100)).font(.system(size: 12, design: .monospaced))
                            .foregroundStyle(lv.price > i.price ? Color.vantageRed : Color.vantageGreen).frame(width: 46, alignment: .trailing)
                    }
                }
                if firstBelow == nil { priceLine(i.price) }
            }
        }
    }

    private func priceLine(_ px: Double) -> some View {
        HStack(spacing: 6) {
            Text(Fmt.price(px)).font(.system(size: 12, weight: .heavy, design: .monospaced)).foregroundStyle(.primary)
            Rectangle().fill(Color.white.opacity(0.6)).frame(height: 1)
            Text("NOW").font(.system(size: 10, weight: .heavy)).foregroundStyle(.primary)
        }
        .padding(.vertical, 2)
    }

    // MARK: volatility + macro

    private func volCard(_ v: BDPulseVix, _ em: Double?) -> some View {
        BDCard {
            HStack {
                Text("VOLATILITY").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                Spacer()
                BDBadge(text: v.band.uppercased(), color: vixColor(v.level))
            }
            HStack {
                BDStat(label: "VIX", value: String(format: "%.2f", v.level), color: vixColor(v.level))
                BDStat(label: "9-day", value: v.nine.map { String(format: "%.2f", $0) } ?? "—")
                BDStat(label: "3-month", value: v.three.map { String(format: "%.2f", $0) } ?? "—")
                BDStat(label: "VIX/3M", value: v.ratio.map { String(format: "%.2f", $0) } ?? "—",
                       color: (v.ratio ?? 0) > 1 ? Color.vantageRed : Color.primary)
            }
            if let em { Text("SPY expected daily move ±\(String(format: "%.1f", em * 100))%").font(.system(size: 13)) }
            DisclosureGroup {
                Text("Bands: calm <15 · normal 15–20 · elevated 20–25 · stress 25–30 · panic 30+. VIX/3M above 1 = the market fears the next weeks more than the next months.")
                    .font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            } label: {
                Text("How to read it").font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
            }
            .tint(Color.secondary)
        }
    }

    private func macroCard(_ m: [String: BDPulseMacro]) -> some View {
        BDCard {
            Text("MACRO").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            ForEach(m.keys.sorted(), id: \.self) { k in
                HStack {
                    Text(k).font(.system(size: 13))
                    Spacer()
                    Text(String(format: "%.2f", m[k]!.last)).font(.system(size: 13, design: .monospaced))
                    Text(String(format: "%+.2f%%", m[k]!.chg * 100)).font(.system(size: 12, design: .monospaced))
                        .foregroundStyle(Fmt.pnlColor(m[k]!.chg)).frame(width: 56, alignment: .trailing)
                }
            }
        }
    }

    private func vixColor(_ l: Double) -> Color { l >= 25 ? Color.vantageRed : (l >= 20 ? Color.orange : Color.vantageGreen) }
}
