//
//  AccountsViews.swift
//  Vantage
//
//  One real IBKR account with its positions, and the market status page.
//

import SwiftUI

private func roleColor(_ role: String) -> Color {
    switch role {
    case "income": return .secondary
    case "longterm": return .secondary
    case "paper": return .secondary
    default: return .secondary          // roles aren't meanings — grey
    }
}

private func roleBlurb(_ role: String) -> String {
    switch role {
    case "income": return "Cash held against sold options"
    case "longterm": return "Funds and shares held for years"
    default: return "The account the desk trades in"
    }
}

struct AccountDetailView: View {
    let a: BDRealAccount
    var brake = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                BDCard {
                    HStack {
                        Text(a.label.uppercased()).font(.system(size: 11, weight: .heavy)).foregroundStyle(roleColor(a.role))
                        Text(a.id).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                        Spacer()
                        BDBadge(text: accountText("REAL MONEY"), color: .secondary)
                    }
                    Text(roleBlurb(a.role)).font(.system(size: 12)).foregroundStyle(.secondary)
                    HStack {
                        BDStat(label: "Net liq", value: Fmt.money(a.netLiq))
                        BDStat(label: "Cash", value: Fmt.money(a.cash))
                        BDStat(label: "Positions", value: "\(a.positions?.count ?? 0)")
                    }
                    if let n = a.note { Text(n).font(.system(size: 11, weight: .semibold)).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true) }
                    if let e = a.error { Text("Not readable: \(e)").font(.system(size: 11)).foregroundStyle(Color.vantageRed) }
                    if brake { Text("Loss brake on — no new trades here until you resume.").font(.system(size: 11, weight: .semibold)).foregroundStyle(.orange) }
                }
                if let ps = a.positions, !ps.isEmpty {
                    BDSectionTitle(text: "Positions")
                    ForEach(ps) { p in
                        TickerLink(symbol: p.symbol) { BDCard {
                            HStack {
                                Text(prettyContracts(p.desc)).font(.system(size: 13, weight: .semibold, design: .monospaced)).lineLimit(1)
                                Spacer()
                                Text(Fmt.money(p.value)).font(.system(size: 13, design: .monospaced))
                            }
                            HStack {
                                Text("\(p.qty, specifier: "%g") × \(Fmt.price(p.price))").font(.system(size: 11)).foregroundStyle(.secondary)
                                Spacer()
                                if let c = p.cost, let v = p.value {
                                    Text(Fmt.money(v - c, signed: true)).font(.system(size: 11, design: .monospaced))
                                        .foregroundStyle(Fmt.pnlColor(v - c))
                                }
                            }
                        } }
                    }
                } else {
                    BDEmpty(text: a.funded == false ? "Empty until you fund it (IBKR → Transfer & Pay)." : "No positions.")
                }
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle(a.label)
        .navigationBarTitleDisplayMode(.inline)
    }
}

// MARK: - Market status

func heartbeatColor(_ s: String?) -> Color {
    switch s {
    case "GO": return .vantageGreen
    case "WAIT", "SELLOFF": return .orange
    case "CRASH": return .vantageRed
    default: return .secondary
    }
}

struct HeartbeatBanner: View {
    @ObservedObject private var store = BridgeDocsStore.shared

    var body: some View {
        if let r = store.regime, r.state != "GO" {   // calm = no strip
            NavigationLink { HeartbeatView() } label: {
                HStack(spacing: 8) {
                    Circle().fill(heartbeatColor(r.state)).frame(width: 10, height: 10)
                    Text(r.state).font(.system(size: 12, weight: .heavy)).foregroundStyle(heartbeatColor(r.state))
                    Text(r.action ?? "").font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1)
                    Spacer(minLength: 4)
                    Image(systemName: "chevron.right").font(.system(size: 10)).foregroundStyle(.secondary)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                .background(.ultraThinMaterial)
                .overlay(Rectangle().fill(heartbeatColor(r.state).opacity(0.5)).frame(height: 1), alignment: .bottom)
            }
            .buttonStyle(.plain)
        }
    }
}

struct HeartbeatView: View {
    @ObservedObject private var store = BridgeDocsStore.shared

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let r = store.regime {
                    BDCard(stroke: heartbeatColor(r.state).opacity(0.6)) {
                        HStack {
                            Circle().fill(heartbeatColor(r.state)).frame(width: 14, height: 14)
                            Text(r.state == "SELLOFF" ? "SELL-OFF" : r.state).font(.system(size: 26, weight: .heavy)).foregroundStyle(heartbeatColor(r.state))
                        }
                        Text(r.action ?? "").font(.system(size: 14, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
                        if let s = r.since.flatMap(parseISO) {
                            Text("Since \(s.formatted(.dateTime.weekday().hour().minute())) · updated \((store.regimeUpdated ?? s).formatted(.relative(presentation: .named)))")
                                .font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                    }
                    if let w = r.why, !w.isEmpty {
                        BDCard {
                            Text("WHY").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                            ForEach(w, id: \.self) { Text("• \($0)").font(.system(size: 12)) }
                        }
                    }
                    Text("Exits and stops run in every status.").font(.system(size: 12)).foregroundStyle(.secondary)
                } else {
                    if store.loading { ProgressView().frame(maxWidth: .infinity).padding(30) }
                    else { BDEmpty(text: "No reading yet — updates every 3 minutes in market hours.") }
                }
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Market status")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load(force: true) }
    }
}

extension View {
    /// The market status strip pinned under the navigation bar of a trading tab.
    func heartbeatBanner() -> some View {
        safeAreaInset(edge: .top, spacing: 0) { HeartbeatBanner() }
    }
}
