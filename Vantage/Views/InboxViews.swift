//
//  InboxViews.swift
//  Vantage
//
//  Notification history: bell (with unread count) on every tab -> inbox (last 30 days,
//  filter chips, grouped by day) -> detail (full text, time, and a link to the related screen).
//  A push tap opens the detail directly (ContentView watches NotificationInbox.openId).
//

import SwiftUI

struct InboxButton: View {
    @ObservedObject private var inbox = NotificationInbox.shared
    @State private var open = false

    var body: some View {
        Button { open = true } label: {
            Image(systemName: inbox.unread > 0 ? "bell.badge" : "bell")
                .symbolRenderingMode(.palette)
                .foregroundStyle(inbox.unread > 0 ? Color.orange : Color.primary, Color.primary)
                .overlay(alignment: .topTrailing) {
                    if inbox.unread > 0 {
                        Text(inbox.unread > 9 ? "9+" : "\(inbox.unread)")
                            .font(.system(size: 10, weight: .bold)).foregroundStyle(.white)
                            .padding(.horizontal, 3).padding(.vertical, 1)
                            .background(Color.vantageRed, in: Capsule())
                            .offset(x: 8, y: -6)
                    }
                }
        }
        .accessibilityLabel("Notifications, \(inbox.unread) unread")
        .sheet(isPresented: $open) {
            NavigationStack { InboxView() }
        }
        .onReceive(NotificationCenter.default.publisher(for: .openTab)) { _ in open = false }
        .task { await inbox.load() }
    }
}

struct InboxView: View {
    @ObservedObject private var inbox = NotificationInbox.shared
    @Environment(\.dismiss) private var dismiss
    @State private var filter = "All"
    @State private var unreadOnly = false
    @State private var book = "mine"     // mine = real + market (no paper) · real · paper · all

    private func inBook(_ i: InboxItem) -> Bool {
        switch book {
        case "real": return i.book == "real"
        case "paper": return i.isPaper
        case "all": return true
        default: return !i.isPaper
        }
    }

    private var shown: [InboxItem] {
        let cats = InboxCategory.filters.first { $0.0 == filter }?.1 ?? []
        return inbox.items.filter { inBook($0) && (cats.isEmpty || cats.contains($0.category)) && (!unreadOnly || !$0.read) }
    }

    private var days: [(String, [InboxItem])] {
        let cal = Calendar.current
        let groups = Dictionary(grouping: shown) { cal.startOfDay(for: $0.date) }
        return groups.keys.sorted(by: >).map { d in
            let label = cal.isDateInToday(d) ? "Today" : cal.isDateInYesterday(d) ? "Yesterday"
                : d.formatted(.dateTime.weekday(.wide).day().month(.abbreviated))
            return (label, groups[d]!.sorted { $0.date > $1.date })
        }
    }

    var body: some View {
        List {
            Section {
                Picker("", selection: $book) {
                    Text("Important").tag("mine")
                    Text(accountText("Real only")).tag("real")
                    Text("Paper").tag("paper")
                    Text("All").tag("all")
                }
                .pickerStyle(.segmented)
                if book == "paper" {
                    Text("Paper trades land here silently. One digest comes with the day-close brief.")
                        .font(.system(size: 11)).foregroundStyle(.secondary)
                }
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(InboxCategory.filters, id: \.0) { f in
                            let n = inbox.items.filter { !$0.read && inBook($0) && (f.1.isEmpty || f.1.contains($0.category)) }.count
                            Button { filter = f.0 } label: {
                                Text(n > 0 ? "\(f.0) · \(n)" : f.0)
                                    .font(.system(size: 12, weight: filter == f.0 ? .bold : .regular))
                                    .padding(.horizontal, 10).padding(.vertical, 5)
                                    .background(filter == f.0 ? Color.white.opacity(0.18) : Color.vantageCard)
                                    .clipShape(Capsule())
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
                Toggle("Unread only", isOn: $unreadOnly).font(.system(size: 13))
            }
            .listRowBackground(Color.vantageBg)

            if shown.isEmpty {
                Group {
                    if inbox.loading { ProgressView().frame(maxWidth: .infinity) }
                    else { Text(inbox.error.map { "Couldn't load: \($0)" } ?? "Nothing here.").foregroundStyle(.secondary) }
                }
                .listRowBackground(Color.vantageBg)
            }
            ForEach(days, id: \.0) { day in
                Section(day.0) {
                    ForEach(day.1) { n in
                        NavigationLink(value: n) { InboxRow(item: n) }
                            .listRowBackground(Color.vantageCard)
                    }
                }
            }
        }
        .scrollContentBackground(.hidden)
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Notifications")
        .navigationDestination(for: InboxItem.self) { NotificationDetailView(item: $0) }
        .toolbar {
            ToolbarItem(placement: .cancellationAction) { Button("Done") { dismiss() } }
            ToolbarItem(placement: .primaryAction) {
                Button("Read all") { inbox.markAllRead() }.disabled(inbox.unread == 0)
            }
        }
        .vantageRefresh { await inbox.load(force: true, full: true) }
        .task { await inbox.load(force: true) }
    }
}

struct InboxRow: View {
    let item: InboxItem
    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: item.category.icon).foregroundStyle(item.category.color).frame(width: 20).padding(.top, 2)
            VStack(alignment: .leading, spacing: 3) {
                HStack {
                    Text(prettyContracts(item.title)).font(.system(size: 13, weight: item.read ? .regular : .semibold)).lineLimit(2)
                    Spacer(minLength: 4)
                    if !item.read { Circle().fill(Color.orange).frame(width: 7, height: 7) }
                }
                if let b = item.body, !b.isEmpty {
                    Text(prettyContracts(b)).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(2)
                }
                HStack(spacing: 5) {
                    if let b = item.book {
                        Text(b == "paper" ? "PAPER" : accountText("REAL")).font(.system(size: 10, weight: .heavy))
                            .padding(.horizontal, 4).padding(.vertical, 1)
                            .background(Color.secondary.opacity(0.18))
                            .foregroundStyle(Color.secondary).clipShape(Capsule())
                    }
                    Text("\(item.category.label) · \(item.date.formatted(date: .omitted, time: .shortened))")
                        .font(.system(size: 10)).foregroundStyle(.tertiary)
                }
            }
        }
        .padding(.vertical, 2)
    }
}

struct NotificationDetailView: View {
    let item: InboxItem
    @ObservedObject private var inbox = NotificationInbox.shared
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                HStack(spacing: 8) {
                    Image(systemName: item.category.icon).foregroundStyle(item.category.color)
                    Text(item.category.label.uppercased()).font(.system(size: 11, weight: .heavy)).foregroundStyle(item.category.color)
                    Spacer()
                    if let t = tickerSym {
                        TickerLink(symbol: t) { VPill(text: t + " ›") }
                    }
                }
                Text(prettyContracts(item.title)).font(.system(size: 19, weight: .bold)).fixedSize(horizontal: false, vertical: true)
                if let s = item.subtitle, !s.isEmpty {
                    Text(prettyContracts(s)).font(.system(size: 14, weight: .semibold)).foregroundStyle(.secondary)
                }
                Text(item.date.formatted(.dateTime.weekday(.wide).day().month().hour().minute())
                     + " · " + item.date.formatted(.relative(presentation: .named)))
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                if let b = item.body, !b.isEmpty {
                    BDCard {
                        Text(readable(b)).font(.system(size: 14)).textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                if let help = explain { Text(help).font(.system(size: 12)).foregroundStyle(.secondary) }
                related
                // Every alert can be handed to Claude — it reads the book and acts (risk-adding steps wait for you)
                AskClaudePill(label: "What should I do about this?", symbol: tickerSym ?? "GENERAL",
                              note: "About this alert: \(item.title). \(item.body ?? "") — what does it mean for my book, and do it if it's yours to do.")
            }
            .padding(16)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle(item.category.label)
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .onAppear { inbox.markRead(item.id) }
    }

    /// Briefs use " | " / " · " separators — one fact per line reads better.
    private func readable(_ b: String) -> String {
        let t = prettyContracts(b)
        return item.category == .brief || (item.category == .market && t.contains(" | "))
            ? t.replacingOccurrences(of: " | ", with: "\n") : t
    }

    private var tickerSym: String? {
        guard let t = item.ticker, !t.isEmpty,
              !["MARKET", "BRIEF", "KILL", "VANTAGE", "ORDERS", "PORTFOLIO", "IBKR", "STATUS", "SYSTEM", "GENERAL", "ALERTS"].contains(t.uppercased())
        else { return nil }
        return t.uppercased()
    }

    private var explain: String? {
        switch item.category {
        case .guardAlert: return accountText("Positions with a stop resting at IBKR only get an alert; anything that sells real money goes through Claude first.")
        case .system where item.notificationType == "bridge_offline":
            return "Usually the weekly IBKR re-login — approve it in IBKR Mobile."
        default: return nil
        }
    }

    @ViewBuilder private var related: some View {
        switch item.category {
        case .market:
            link("Open Market pulse", "waveform.path.ecg") { PulseView() }
        case .guardAlert, .kill, .exits:
            link("Open Protection", "shield.lefthalf.filled") { ProtectionView() }
            tab("Open Orders", "checkmark.seal", 1)
        case .orders:
            // Claude's reports land in 'orders' even when they're about the server ("IB Gateway down…")
            let t = (item.title + " " + (item.body ?? "")).lowercased()
            if ["gateway", "system check", "server", "ibkr login", "job"].contains(where: { t.contains($0) }) {
                link("Open System check", "stethoscope") { HealthView() }
            }
            if ["order", "approve", "placed", "filled", "buy", "sell", "stop", "bid"].contains(where: { t.contains($0) }) {
                tab("Open Orders", "checkmark.seal", 1)
            }
        case .review:
            link("Open Report card", "checkmark.seal") { EvidenceView() }
        case .brief:
            tab("Open Market", "chart.line.uptrend.xyaxis", 2)
        case .system:
            link("Open System check", "stethoscope") { HealthView() }
        case .other:
            EmptyView()
        }
    }

    private func link<D: View>(_ title: String, _ icon: String, @ViewBuilder _ dest: @escaping () -> D) -> some View {
        NavigationLink { dest() } label: {
            Label(title, systemImage: icon).font(.system(size: 14, weight: .semibold)).frame(maxWidth: .infinity, minHeight: 40)
                .background(Color.white.opacity(0.08), in: Capsule())
        }
        .buttonStyle(.plain)
    }

    private func tab(_ title: String, _ icon: String, _ index: Int) -> some View {
        Button {
            NotificationInbox.shared.openId = nil
            NotificationCenter.default.post(name: .openTab, object: nil, userInfo: ["tab": index])
        } label: { Label(title, systemImage: icon).frame(maxWidth: .infinity) }
            .buttonStyle(.bordered)
    }
}

/// Shown when a push is tapped: loads that row (even before the list refresh) and shows it.
struct PushedNotificationView: View {
    let id: String
    @ObservedObject private var inbox = NotificationInbox.shared
    @Environment(\.dismiss) private var dismiss
    @State private var item: InboxItem?
    @State private var missing = false

    var body: some View {
        Group {
            if let item {
                NotificationDetailView(item: item)
            } else if missing {
                InboxView()
            } else {
                ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity).background(Color.vantageBg)
            }
        }
        .toolbar {
            if item != nil {
                ToolbarItem(placement: .cancellationAction) { Button("Done") { dismiss() } }
                ToolbarItem(placement: .primaryAction) {
                    NavigationLink { InboxView() } label: { Label("All", systemImage: "tray.full") }
                }
            }
        }
        .task {
            item = await inbox.fetch(id)
            missing = item == nil
            await inbox.load(force: true)
        }
    }
}
