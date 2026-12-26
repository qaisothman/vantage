//
//  ActionKit.swift
//  Vantage
//
//  Small shared actions so every screen that SHOWS something also lets the owner act on it.
//   • AskClaudePill  — hands a concrete job to Claude (set a stop, fix a system problem, switch a strategy off…).
//     Claude runs it with its tools; anything that adds risk still waits for the owner's tap in Orders.
//   • TickerLink     — any ticker shown anywhere opens its one page (SymbolHubView).
//   • vOpenTab       — jump to a tab (Orders = 1, Me = 4).
//

import SwiftUI

func vOpenTab(_ i: Int) {
    NotificationCenter.default.post(name: .openTab, object: nil, userInfo: ["tab": i])
}

/// One tap = one concrete job for Claude. Shows progress, then Claude's first lines (or the error).
struct AskClaudePill: View {
    let label: String
    var icon: String = "sparkles"
    var symbol: String = "GENERAL"
    let note: String
    var tone: Color? = nil                    // meaning colour (orange = needs you, red = danger); nil = grey
    @State private var busy = false
    @State private var answer: String?
    @State private var failed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Button {
                guard !busy else { return }
                busy = true; answer = nil
                Task {
                    let out = await BridgeAsk.run(kind: "ask", symbol: symbol, note: note, timeout: 180)
                    busy = false
                    failed = !out.ok
                    answer = out.message.isEmpty ? (out.ok ? "Done." : "Claude didn't answer.") : out.message
                }
            } label: {
                HStack(spacing: 6) {
                    if busy { ProgressView().controlSize(.mini) } else { Image(systemName: icon).font(.system(size: 12, weight: .bold)) }
                    Text(busy ? "Claude is on it…" : label).font(.system(size: 13, weight: .bold)).lineLimit(1)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                .foregroundStyle(tone ?? .primary)
                .background((tone ?? .white).opacity(0.12), in: Capsule())
            }
            .buttonStyle(.plain)
            .disabled(busy)
            if let a = answer {
                Text(a).font(.system(size: 12)).foregroundStyle(failed ? Color.vantageRed : .secondary)
                    .lineLimit(5).fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

/// Wraps any label in a link to the ticker's page.
struct TickerLink<L: View>: View {
    let symbol: String
    @ViewBuilder let label: () -> L
    var body: some View {
        NavigationLink { SymbolHubView(symbol: symbol) } label: { label() }
            .buttonStyle(.plain)
    }
}

/// Long-term funds carry no protective stop on purpose. The server's list is live.long_term_funds.
let noStopSymbols: Set<String> = ["VTI", "VXUS", "BND"]

/// "Is every holding stopped?" — one row per real holding: stop at IBKR + distance, NO STOP with a fix, tap = ticker page.
/// Top of Protection.
struct HoldingsStopsCard: View {
    @ObservedObject private var live = LiveQuotesStore.shared

    var body: some View {
        let ps = (live.doc?.positions ?? []).filter { $0.qty > 0 && !noStopSymbols.contains($0.symbol) }
        let bare = ps.filter { $0.secType != "OPT" && $0.stop == nil }
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("YOUR HOLDINGS").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                Spacer()
                Text(bare.isEmpty ? "all stopped" : "\(bare.count) without a stop").font(.system(size: 12, weight: .bold))
                    .foregroundStyle(bare.isEmpty ? Color.vantageGreen : Color.orange)
            }
            if ps.isEmpty {
                Text(live.doc == nil ? "Loading…" : "No open stock or option positions.").font(.system(size: 14)).foregroundStyle(.secondary)
            }
            ForEach(ps.sorted { ($0.stop == nil ? 0 : 1, -abs($0.value)) < ($1.stop == nil ? 0 : 1, -abs($1.value)) }) { p in
                TickerLink(symbol: p.symbol) {
                    HStack(spacing: 10) {
                        Text(p.secType == "OPT" ? lvContract(p) : p.symbol).font(.system(size: 14, weight: .bold, design: .monospaced))
                            .lineLimit(1)
                        Spacer()
                        if let s = p.stop, let l = p.last, l > 0 {
                            let d = (l - s) / l
                            if d < 0 {
                                Text("UNDER ITS STOP \(Fmt.price(s))").font(.system(size: 12, weight: .heavy)).foregroundStyle(Color.vantageRed)
                            } else {
                                Text("stop \(Fmt.price(s)) · \(String(format: "%.1f", d * 100))%").font(.system(size: 13, design: .monospaced))
                                    .foregroundStyle(d < 0.015 ? Color.orange : .secondary)
                            }
                        } else if p.secType == "OPT" {
                            Text("option exits watched").font(.system(size: 12)).foregroundStyle(.secondary)
                        } else {
                            Text("NO STOP").font(.system(size: 12, weight: .heavy)).foregroundStyle(Color.vantageRed)
                        }
                        Image(systemName: "chevron.right").font(.system(size: 11)).foregroundStyle(.tertiary)
                    }
                    .contentShape(Rectangle())
                }
            }
            if !bare.isEmpty {
                AskClaudePill(label: "Protect " + bare.map(\.symbol).joined(separator: ", "), icon: "shield",
                              symbol: bare.count == 1 ? bare[0].symbol : "GENERAL",
                              note: "These holdings have no stop resting at IBKR: \(bare.map(\.symbol).joined(separator: ", ")). Put protective stops on them now.",
                              tone: .orange)
            }
        }
        .vCard(bare.isEmpty ? nil : .orange)
        .task { if live.doc == nil { await live.load() } }
    }
}

/// "Log in to IBKR": the server restarts its IBKR gateway, which makes IBKR send the login approval to
/// IBKR Key on the owner's phone. Works any day, any time; at most once per 10 minutes (the server says so).
struct IBKRLoginButton: View {
    var compact = false
    @State private var busy = false
    @State private var message: String?
    @State private var ok = true

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if compact {
                Button(action: go) {
                    HStack(spacing: 6) {
                        if busy { ProgressView().controlSize(.small) } else { Image(systemName: "key.fill") }
                        Text("Log in to IBKR")
                    }
                    .font(.system(size: 14, weight: .bold))
                    .padding(.horizontal, 14).padding(.vertical, 9)
                    .foregroundStyle(.black).background(Color.white, in: Capsule())
                }
                .buttonStyle(.plain).disabled(busy)
            } else {
                VPrimaryButton(title: "Log in to IBKR", icon: "key.fill", busy: busy, action: go)
            }
            if let m = message {
                Text(m).font(.system(size: 13)).foregroundStyle(ok ? Color.secondary : Color.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func go() {
        busy = true
        Task {
            let r = await BridgeAsk.run(kind: "ibkr_login", symbol: "IBKR", note: "", timeout: 45)
            ok = r.ok
            message = r.ok ? r.message : (r.message.isEmpty ? "The server didn't answer — try again in a minute." : r.message)
            busy = false
        }
    }
}
