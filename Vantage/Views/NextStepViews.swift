//
//  NextStepViews.swift
//  Vantage
//
//  Decision first. The top of Today answers the same two questions as the Lock Screen, from the same server doc 'widget'
//  (widgetdoc.py): do I need to do something?
//

import SwiftUI
import Combine
import Supabase

struct BDNextStep: Decodable {
    struct Action: Decodable { let title: String?; let detail: String?; let tone: String?; let link: String? }
    struct Session: Decodable { let open: Bool?; let label: String? }
    let asOf: String?
    let action: Action?
    let session: Session?
    let otherProblems: [String]?
    let results: Results?
    let near: [Near]?
    struct Near: Decodable, Identifiable { var id: String { symbol }; let symbol: String; let dist: Double?; let stop: Double?; let last: Double?; let qty: Double? }

    struct Part: Decodable { let n: Int?; let wins: Int?; let pnl: Double? }
    struct Results: Decodable { let since: String?; let system: Part?; let own: Part?; let total: Double?; let spyPct: Double? }
}

@MainActor
final class NextStepStore: ObservableObject {
    static let shared = NextStepStore()
    @Published private(set) var doc: BDNextStep?
    private var updatedAt: String?
    private struct Row: Decodable { let doc: BDNextStep; let updated_at: String }

    func load() async {
        guard let r: [Row] = try? await SupabaseConfig.client.from("bridge_docs").select("doc,updated_at")
            .eq("kind", value: "widget").limit(1).execute().value, let first = r.first else { return }
        guard first.updated_at != updatedAt else { return }
        updatedAt = first.updated_at
        doc = first.doc
    }
}

private func toneColor(_ t: String?) -> Color {
    switch t { case "red": return .vantageRed; case "orange": return .orange; default: return .vantageGreen }
}
private func toneIcon(_ t: String?) -> String {
    switch t { case "red": return "exclamationmark.triangle.fill"; case "orange": return "hand.tap.fill"; default: return "checkmark.circle.fill" }
}

/// One card: what needs you (or "All set").
struct NextStepCard: View {
    @ObservedObject private var store = NextStepStore.shared
    @ObservedObject private var waiting = WaitingOrdersStore.shared

    var body: some View {
        if let d = store.doc, let a = d.action {
            VStack(alignment: .leading, spacing: 14) {
                // "system" (IBKR login, gateway, data) opens the System check page, not the Me tab
                if a.link == "system" {
                    NavigationLink { HealthView() } label: { header(a) }.buttonStyle(.plain)
                } else if a.link == "login" {                   // IBKR logged out -> log in right here
                    header(a)
                    IBKRLoginButton()
                } else {
                    Button { go(a.link) } label: { header(a) }.buttonStyle(.plain)
                }
                // A holding near its stop gets the actions right here — sell, or open its page
                if a.tone == "orange", let x = d.near?.first, waiting.real.isEmpty {
                    HStack(spacing: 8) {
                        if let q = x.qty, q > 0 { SellNowButton(symbol: x.symbol, qty: q, last: x.last) }
                        TickerLink(symbol: x.symbol) {
                            Text("Open \(x.symbol)").font(.system(size: 13, weight: .bold))
                                .padding(.horizontal, 12).padding(.vertical, 8).background(Color.white.opacity(0.12), in: Capsule())
                        }
                    }
                }
                if a.tone == "green", let probs = d.otherProblems, let first = probs.first {
                    NavigationLink { HealthView() } label: {
                        Text("System note: \(first)\(probs.count > 1 ? " (+\(probs.count - 1))" : "") ›").font(.system(size: 12))
                            .foregroundStyle(.secondary).lineLimit(2)
                    }.buttonStyle(.plain)
                }
                if let s = d.session?.label, d.session?.open != true {
                    Text(s).font(.system(size: 12, weight: .semibold)).foregroundStyle(.tertiary)
                }
            }
            .vCard(toneColor(a.tone))
        }
    }

    private func header(_ a: BDNextStep.Action) -> some View {
                    HStack(alignment: .top, spacing: 12) {
                        Image(systemName: toneIcon(a.tone)).font(.system(size: 22, weight: .bold)).foregroundStyle(toneColor(a.tone))
                        VStack(alignment: .leading, spacing: 3) {
                            Text(a.title ?? "").font(.system(size: 20, weight: .bold)).foregroundStyle(.primary)
                            if let det = a.detail, !det.isEmpty {
                                Text(det).font(.system(size: 14)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        Spacer()
                        if (a.link ?? "today") != "today" && a.link != "login" {
                            Text(a.link == "orders" ? "Review" : "Open").font(.system(size: 14, weight: .bold))
                                .padding(.horizontal, 14).padding(.vertical, 8)
                                .foregroundStyle(.black).background(Color.white, in: Capsule())
                        }
                    }
    }

    private func go(_ link: String?) {
        switch link {
        case "orders": NotificationCenter.default.post(name: .openTab, object: nil, userInfo: ["tab": 1])
        case "system": NotificationCenter.default.post(name: .openTab, object: nil, userInfo: ["tab": 4])
        default: break
        }
    }
}


/// "Is it working?" — real money, last 30 days: the system's closed trades vs your own vs SPY.
struct ResultsCard: View {
    @ObservedObject private var store = NextStepStore.shared
    @ObservedObject private var pages = PagesStore.shared          // doc 'pnl' (PnLViews.swift)
    var body: some View {
        let r = store.doc?.results
        let hasResults = r != nil && (r?.system != nil || r?.own != nil)
        if hasResults || pages.pnl != nil {
            NavigationLink { PnLView() } label: {
                VStack(alignment: .leading, spacing: 12) {
                    HStack {
                        Text("IS IT WORKING?").font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
                        Spacer()
                        Text("P&L so far").font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                        Image(systemName: "chevron.right").font(.system(size: 11, weight: .bold)).foregroundStyle(.tertiary)
                    }
                    if let p = pages.pnl {
                        HStack(spacing: 8) {
                            pnlBox("Today", p.windows?.today)
                            pnlBox("This month", p.windows?.month)
                        }
                    }
                    if let r, hasResults {
                        Text("LAST 30 DAYS").font(.system(size: 10, weight: .bold)).foregroundStyle(.tertiary)
                        HStack(spacing: 8) {
                            box("System", r.system)
                            box("Your trades", r.own)
                            VStack(alignment: .leading, spacing: 2) {
                                Text("SPY").font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
                                Text(r.spyPct.map { String(format: "%+.1f%%", $0 * 100) } ?? "—")
                                    .font(.system(size: 18, weight: .bold, design: .rounded)).foregroundStyle(Fmt.pnlColor(r.spyPct))
                                Text("same days").font(.system(size: 10)).foregroundStyle(.tertiary)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(10).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 12))
                        }
                    }
                    Text(pages.pnl != nil ? accountText("Realized after fees, all real accounts. Tap for every stock and option.")
                                          : accountText("Closed real trades only. Open positions and cash are not in these numbers."))
                        .font(.system(size: 11)).foregroundStyle(.tertiary)
                }
                .vCard()
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
        }
    }

    /// Realized for a window with the stocks / options split underneath.
    private func pnlBox(_ t: String, _ w: PNLWindow?) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(t.uppercased()).font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
            Text(Fmt.money(w?.realized ?? 0, signed: true)).font(.system(size: 20, weight: .bold, design: .rounded))
                .foregroundStyle(Fmt.pnlColor(w?.realized)).lineLimit(1).minimumScaleFactor(0.6)
            Text("stocks \(Fmt.money(w?.stocks?.realized ?? 0, signed: true)) · options \(Fmt.money(w?.options?.realized ?? 0, signed: true))")
                .font(.system(size: 10)).foregroundStyle(.tertiary).lineLimit(1).minimumScaleFactor(0.8)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 12))
    }

    private func box(_ t: String, _ p: BDNextStep.Part?) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(t.uppercased()).font(.system(size: 10, weight: .bold)).foregroundStyle(.secondary)
            Text(Fmt.money(p?.pnl, signed: true)).font(.system(size: 18, weight: .bold, design: .rounded))
                .foregroundStyle(Fmt.pnlColor(p?.pnl)).lineLimit(1).minimumScaleFactor(0.6)
            Text(p.map { "\($0.n ?? 0) trades · \($0.wins ?? 0) won" } ?? "no trades")
                .font(.system(size: 10)).foregroundStyle(.tertiary).lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10).background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 12))
    }
}
