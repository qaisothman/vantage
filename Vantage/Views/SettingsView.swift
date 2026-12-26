//
//  SettingsView.swift
//  Vantage
//
//  Settings: sign-in + sync, the real accounts as IBKR reports them (roles are set on the
//  server), the Real / Paper default, and a CSV export of the whole journal.
//

import SwiftUI
import SwiftData
import Supabase

struct SettingsView: View {
    @Environment(\.modelContext) private var modelContext
    @Query(sort: \Trade.tradeDate, order: .reverse) private var logTrades: [Trade]
    @EnvironmentObject var authVM: AuthViewModel
    @ObservedObject private var docs = BridgeDocsStore.shared
    @ObservedObject private var journal = JournalStore.shared
    private var syncService: SupabaseSyncService { SupabaseSyncService.shared }
    @State private var copied = false

    var body: some View {
        List {
            Section("Sign-in & sync") {
                HStack {
                    Label(syncService.isSyncing ? "Syncing…" : vantageSimulation ? "Simulation, no sign-in" : "Connected",
                          systemImage: syncService.isSyncing ? "arrow.triangle.2.circlepath" : "checkmark.icloud")
                        .foregroundStyle(syncService.isSyncing ? .orange : .green)
                    Spacer()
                    if let d = syncService.lastSyncDate {
                        Text(d.formatted(.dateTime.hour().minute())).font(.caption).foregroundStyle(.secondary)
                    }
                }
                if let error = syncService.lastError {
                    Text(error).font(.caption).foregroundStyle(.red)
                }
                Button {
                    Task {
                        await syncService.sync(modelContext: modelContext)
                        await docs.load(force: true)
                        await journal.load()
                    }
                } label: { Label("Refresh everything", systemImage: "arrow.triangle.2.circlepath") }
                .disabled(syncService.isSyncing)
                if !vantageSimulation {
                    Button(role: .destructive) { Task { await authVM.signOut() } } label: {
                        Label("Sign out", systemImage: "rectangle.portrait.and.arrow.right")
                    }
                }
            }

            Section {
                ForEach(docs.liveAccount?.accounts ?? []) { a in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(a.label).font(.subheadline.weight(.semibold))
                            Text(a.id).font(.caption.monospaced()).foregroundStyle(.secondary)
                        }
                        Spacer()
                        VStack(alignment: .trailing, spacing: 2) {
                            // Same live-priced total as Today / Me for the main account
                            Text(Fmt.money(a.role == "active" ? (LiveQuotesStore.shared.doc?.netLiq ?? a.netLiq) : a.netLiq)).font(.subheadline.monospaced())
                            Text(a.error != nil ? "not readable" : (a.funded == false ? "not funded" : "connected"))
                                .font(.caption).foregroundStyle(a.error != nil ? Color.vantageRed : .secondary)
                        }
                    }
                }
                HStack {
                    Text("Paper account").font(.subheadline.weight(.semibold))
                    Spacer()
                    Text(Fmt.money(docs.paperAccount?.netLiq)).font(.subheadline.monospaced())
                }
                Picker("Default view", selection: Binding(get: { docs.book }, set: { docs.book = $0 })) {
                    Text(accountText("Real money")).tag("real"); Text("Paper").tag("paper")
                }
                // Log the server in again any time (it restarts its gateway; IBKR Key asks you to approve)
                IBKRLoginButton(compact: true)
            } header: {
                Text("IBKR accounts")
            } footer: {
                Text("Claude judges every automatic order; risky ones wait for your tap — see Me → Controls.")
            }

            Section {
                LabeledContent("Journal trades", value: "\(journal.entries(log: logTrades).count)")
                LabeledContent("Old manual log", value: "\(logTrades.count) trades")
                if let s = journal.doc?.fillsSince {
                    LabeledContent("Own IBKR fills recorded since", value: parseISO(s).map { $0.formatted(.dateTime.day().month(.abbreviated).year()) } ?? String(s.prefix(10)))
                }
                Button(copied ? "Copied to clipboard" : "Export journal to CSV") {
                    copyToClipboard(csv()); copied = true
                }
            } header: {
                Text("Journal")
            } footer: {
                Text("All accounts, including the old manual log and paper, one row per trade.")
            }
        }
        .navigationTitle("Settings")
        .navigationBarTitleDisplayMode(.inline)
        .task {
            await syncService.refreshAuthState()
            await docs.load(force: false)
            await journal.load()
        }
    }

    private func csv() -> String {
        var out = "account,source,symbol,trade,side,qty,entry,exit,opened,closed,days,pnl,pnl_pct,R,vs_spy,status,exit_how,strategy,grade,note\n"
        func q(_ s: String?) -> String { "\"" + (s ?? "").replacingOccurrences(of: "\"", with: "\"\"") + "\"" }
        func d(_ x: Date?) -> String { x.map { journalDay.string(from: $0) } ?? "" }
        func n(_ x: Double?) -> String { x.map { String(format: "%.2f", $0) } ?? "" }
        for e in journal.entries(log: logTrades) {
            let note = journal.notes[e.id]
            out += [journal.label(e.account), e.source, e.symbol, q(e.desc), e.side, n(e.qty), n(e.entry), n(e.exit),
                    d(e.opened), d(e.closed), e.days.map(String.init) ?? "", n(e.pnl), n(e.pnlPct), n(e.R), n(e.edge),
                    e.isOpen ? "open" : "closed", q(e.how), q(e.strategy), note?.grade ?? "", q(note?.note)]
                .joined(separator: ",") + "\n"
        }
        return out
    }

    private func copyToClipboard(_ text: String) {
        #if os(iOS)
        UIPasteboard.general.string = text
        #elseif os(macOS)
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        #endif
    }
}
