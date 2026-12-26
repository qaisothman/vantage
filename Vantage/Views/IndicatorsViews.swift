//
//  IndicatorsViews.swift
//  Vantage
//
//  Market indicators board (ibkr_bridge/indicators.py -> bridge_docs 'indicators'): public market
//  measures in groups, each with its zone and its place in its own history.
//

import SwiftUI
import Combine
import Supabase

struct BDIndicator: Decodable, Identifiable {
    var id: String { key }
    let key: String
    let name: String
    let group: String
    let value: Double
    let unit: String?
    let zone: String
    let tone: String
    let pct: Double?
    let says: String?
    let explain: String?
}
struct BDIndicators: Decodable {
    let asOf: String?
    let headline: String?
    let rows: [BDIndicator]
    let groups: [String]?
    let note: String?
}

@MainActor
final class IndicatorsStore: ObservableObject {
    static let shared = IndicatorsStore()
    @Published private(set) var doc: BDIndicators?
    @Published private(set) var loaded = false
    private struct Row: Decodable { let doc: BDIndicators }

    func load() async {
        let r: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc").eq("kind", value: "indicators").limit(1).execute().value
        if let d = r?.first?.doc { doc = d }
        loaded = true
    }
    var tileValue: String {
        guard let d = doc else { return "—" }
        let w = d.rows.filter { $0.tone == "warn" || $0.tone == "danger" }.count
        return w == 0 ? "all normal" : "\(w) warning"
    }
}

func toneColor(_ t: String) -> Color {
    switch t {
    case "danger": return .vantageRed
    case "warn": return .orange
    case "opportunity": return .vantageGreen
    case "calm": return .secondary
    default: return .secondary
    }
}

struct IndicatorsView: View {
    @ObservedObject private var store = IndicatorsStore.shared
    @AppStorage("vantage.ind.onlyFlags") private var onlyFlags = true   // start with what matters

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let d = store.doc {
                    if let h = d.headline {
                        BDCard {
                            Text("MARKET INDICATORS").font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                            Text(h).font(.system(size: 13, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
                            Toggle("Only what's flashing", isOn: $onlyFlags).font(.system(size: 14))
                        }
                    }
                    ForEach(d.groups ?? Array(Set(d.rows.map(\.group))).sorted(), id: \.self) { g in
                        let rows = d.rows.filter { $0.group == g && (!onlyFlags || $0.tone != "normal") }
                        if !rows.isEmpty {
                            BDCard {
                                Text(g.uppercased()).font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
                                ForEach(rows) { r in IndicatorRow(r: r) }
                            }
                        }
                    }
                    if let n = d.note { Text(n).font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
                    Text("Updated \(shortStamp(d.asOf))").font(.system(size: 12)).foregroundStyle(.secondary)
                } else if !store.loaded {
                    ProgressView().frame(maxWidth: .infinity).padding(.vertical, 40)
                } else {
                    BDEmpty(text: "Indicators update at 09:10 and 16:50 New York.")
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Indicators")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load() }
        .task { await store.load() }
    }
}

private struct IndicatorRow: View {
    let r: BDIndicator
    @State private var open = false
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Button { open.toggle() } label: {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(r.name).font(.system(size: 14, weight: .semibold)).lineLimit(2)
                    Spacer()
                    Text(valueText).font(.system(size: 14, design: .monospaced))
                    BDBadge(text: r.zone.uppercased(), color: toneColor(r.tone))
                }
            }
            .buttonStyle(.plain)
            if let p = r.pct {
                GeometryReader { geo in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Color.white.opacity(0.08))
                        Capsule().fill(toneColor(r.tone).opacity(0.7)).frame(width: max(4, geo.size.width * p))
                    }
                }
                .frame(height: 4)
            }
            if open {
                if let s = r.says { Text(s).font(.system(size: 13)).fixedSize(horizontal: false, vertical: true) }
                if let e = r.explain { Text(e).font(.system(size: 13)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
            }
        }
        .padding(.vertical, 3)
    }
    private var valueText: String {
        let u = r.unit ?? ""
        let v = abs(r.value) >= 100 ? String(format: "%.0f", r.value) : String(format: "%.2f", r.value)
        return u == "x" ? v + "×" : u.isEmpty ? v : "\(v) \(u)"
    }
}
