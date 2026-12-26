//
//  SwingTradesView.swift
//  Vantage
//
//  Open swing positions with their stop, and their record vs SPY. Reached from Me → Strategies.
//

import SwiftUI
import Combine

struct SwingTradesView: View {
    @ObservedObject private var store = BridgeDocsStore.shared
    @ObservedObject private var sleeves = SleevesStore.shared
    private let timer = Timer.publish(every: 30, on: .main, in: .common).autoconnect()

    private var positions: [BDSwing] { store.account?.swing ?? [] }
    private var group: BDGroup? { store.scorecard?.groups.first { $0.name.hasPrefix("Swing") } }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                BDFreshness(account: store.account, updated: store.accountUpdated)
                if store.account == nil && store.loading {
                    ProgressView().frame(maxWidth: .infinity).padding(.vertical, 40)
                } else {
                    BDSectionTitle(text: positions.isEmpty ? "Open positions" : "Open · \(positions.count)")
                    if positions.isEmpty {
                        // None on the account document: show what the Swing sleeve holds.
                        let sw = store.isReal ? (sleeves.doc?.sleeves.first { $0.key == "swing" }?.positions ?? []) : []
                        if sw.isEmpty {
                            BDEmpty(text: "No open swing positions.")
                        } else {
                            BDCard {
                                Text("IN YOUR SWING SLEEVE").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                                ForEach(sw) { p in
                                    TickerLink(symbol: p.symbol) {
                                        HStack {
                                            Text(prettyContracts(p.desc.isEmpty ? p.symbol : p.desc)).font(.system(size: 14, weight: .semibold, design: .monospaced)).lineLimit(1)
                                            Spacer()
                                            Text(Fmt.money(p.usd)).font(.system(size: 13, design: .monospaced)).foregroundStyle(.secondary)
                                        }
                                    }
                                }
                                Text("Each one is managed by its stop at IBKR (Protection).")
                                    .font(.system(size: 12)).foregroundStyle(.secondary)
                            }
                        }
                    }
                    ForEach(positions) { SwingCard(p: $0) }

                    if let g = group {
                        BDSectionTitle(text: "Track record vs SPY")
                        GroupRow(g: g)
                    }

                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Swing")
        .vantageRefresh { await store.load(force: true) }
        .task { await store.load(force: true); await sleeves.load() }
        .onReceive(timer) { _ in Task { await store.load() } }
    }
}

private struct SwingCard: View {
    let p: BDSwing
    var body: some View {
        BDCard(stroke: p.hasStop == false ? Color.vantageRed.opacity(0.5) : .vantageBorder) {
            HStack(alignment: .firstTextBaseline) {
                Text(p.symbol).font(.system(size: 19, weight: .bold, design: .monospaced))
                Text("\(p.qty) sh").font(.system(size: 14)).foregroundStyle(.secondary)
                Spacer()
                if let r = p.r {
                    Text(String(format: "%+.1fR", r)).font(.system(size: 14, weight: .bold, design: .monospaced))
                        .foregroundStyle(Fmt.pnlColor(r))
                }
            }
            HStack {
                BDStat(label: "Entry", value: Fmt.price(p.entry))
                BDStat(label: "Last", value: Fmt.price(p.last))
                BDStat(label: "Stop", value: Fmt.price(p.stop), color: p.stop == nil ? .vantageRed : .primary)
                BDStat(label: "P&L", value: Fmt.money(p.pnl, signed: true), color: Fmt.pnlColor(p.pnl))
            }
            if p.hasStop == false {
                Text("No working stop at IBKR — this position is unprotected.").font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(Color.vantageRed)
                AskClaudePill(label: "Protect it", icon: "shield", symbol: p.symbol,
                              note: "My \(p.symbol) swing position has no stop resting at IBKR. Put a protective stop on it now.", tone: .orange)
            }
        }
    }
}
