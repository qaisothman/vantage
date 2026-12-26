//
//  HealthViews.swift
//  Vantage
//
//  System check (ibkr_bridge/jobhealth.py -> bridge_docs 'health', every 10 min from the server cron): every job
//  against its schedule, a frozen watcher, and data sanity checks. Problems also arrive as one push each.
//

import SwiftUI
import Combine
import Supabase

struct BDHealthProblem: Decodable, Identifiable {
    var id: String { key }
    let key: String
    let what: String
    let fix: String?
}
struct BDHealthJob: Decodable, Identifiable {
    var id: String { kind }
    let kind: String
    let label: String
    let ageMin: Int?
    let maxMin: Int?
    let ok: Bool
    let due: String?
}
struct BDHealth: Decodable {
    let ok: Bool
    let checked: String?
    let headline: String?
    let problems: [BDHealthProblem]
    let jobs: [BDHealthJob]
}

@MainActor
final class HealthStore: ObservableObject {
    static let shared = HealthStore()
    @Published private(set) var doc: BDHealth?
    @Published private(set) var loaded = false
    private struct Row: Decodable { let doc: BDHealth }

    func load() async {
        let r: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc").eq("kind", value: "health").limit(1).execute().value
        if let d = r?.first?.doc { doc = d }
        if !loaded { loaded = true }
    }
    var tileValue: String {
        guard let d = doc else { return "—" }
        return d.ok ? "All good" : "\(d.problems.count) problem\(d.problems.count == 1 ? "" : "s")"
    }
}

struct HealthView: View {
    @ObservedObject private var store = HealthStore.shared

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let d = store.doc {
                    // At the weekend an IBKR logout alone is orange, not red: nothing to do until Monday 07:00 ET
                    let onlyLogin = !d.ok && d.problems.allSatisfy { $0.key == "gateway" || $0.what.contains("IB Gateway") }
                    let tone: Color = d.ok ? .vantageGreen : (onlyLogin && usMarketWeekendNow() ? .orange : .vantageRed)
                    BDCard(stroke: d.ok ? .vantageBorder : tone.opacity(0.5)) {
                        HStack(spacing: 8) {
                            Image(systemName: d.ok ? "checkmark.seal.fill" : "exclamationmark.triangle.fill")
                                .foregroundStyle(tone)
                            Text(d.ok ? "Everything on schedule" : (onlyLogin && usMarketWeekendNow() ? "IBKR login on Monday" : "Needs attention")).font(.system(size: 15, weight: .bold))
                            Spacer()
                            if let c = d.checked { Text(shortStamp(c)).font(.system(size: 12)).foregroundStyle(.secondary) }
                        }
                        Text("Checked every 10 minutes from outside the trading loop.")
                            .font(.system(size: 13)).foregroundStyle(.secondary)
                        ForEach(d.problems) { p in
                            VStack(alignment: .leading, spacing: 2) {
                                Text(p.what).font(.system(size: 13, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
                                if let f = p.fix, !f.isEmpty {
                                    Text(f).font(.system(size: 13)).foregroundStyle(.secondary)
                                }
                                // Claude has get_system / run_job / restart_service — hand it the problem
                                // (not the IBKR login: only the owner can approve it, Claude can't help there)
                                if p.key == "gateway" || p.what.contains("IB Gateway") {
                                    Text("Only you can approve it: tap Log in, then approve the IBKR Key prompt on your phone.")
                                        .font(.system(size: 13, weight: .semibold)).foregroundStyle(.orange)
                                    IBKRLoginButton(compact: true).padding(.top, 4)
                                } else {
                                AskClaudePill(label: "Ask Claude to fix it", icon: "wrench.and.screwdriver",
                                              note: "System check problem: \(p.what). \(p.fix ?? "") Diagnose it with get_system and fix what's yours to fix; tell me exactly what only I can do.",
                                              tone: .orange)
                                    .padding(.top, 4)
                                }
                            }
                        }
                    }
                    let bad = d.jobs.filter { !$0.ok }
                    if !d.jobs.isEmpty {
                        BDCard {
                            DisclosureGroup {
                            ForEach(d.jobs) { j in
                                HStack {
                                    Circle().fill(j.ok ? Color.vantageGreen : Color.vantageRed).frame(width: 7, height: 7)
                                    Text(j.label).font(.system(size: 13))
                                    Spacer()
                                    Text(ageText(j)).font(.system(size: 14, design: .monospaced)).foregroundStyle(.secondary)
                                }
                            }
                            } label: {                      // the all-green list folds; failing jobs show in the title
                                Text(bad.isEmpty ? "All \(d.jobs.count) jobs on schedule" : "\(bad.count) job\(bad.count == 1 ? "" : "s") late: " + bad.map(\.label).joined(separator: ", "))
                                    .font(.system(size: 14, weight: .semibold)).foregroundStyle(bad.isEmpty ? Color.primary : Color.orange)
                            }
                            .tint(.secondary)
                        }
                    }
                } else if store.loaded {
                    BDEmpty(text: "The first check runs within 10 minutes.")
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                }
            }
            .padding(14)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("System check")
        .vantageRefresh { await store.load() }
        .task { await store.load() }
    }

    private func ageText(_ j: BDHealthJob) -> String {
        guard let a = j.ageMin else { return "never" }
        let s = a < 120 ? "\(a) min ago" : a < 2880 ? "\(a / 60) h ago" : "\(a / 1440) d ago"
        if let due = j.due { return "\(s) · due \(due)" }
        return s
    }
}
