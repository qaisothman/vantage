//
//  ContentView.swift
//  Vantage
//

import SwiftUI
import SwiftData

struct ContentView: View {
    @EnvironmentObject var authVM: AuthViewModel
    @Environment(\.modelContext) private var modelContext
    @State private var showSplash = true
    @State private var hasSyncStarted = false
    @State private var selectedTab = 0
    @State private var tickerSheet: String?
    @ObservedObject private var inbox = NotificationInbox.shared
    /// Tab badges come from one small store that only publishes when a count changes, so refreshing data
    /// never redraws the whole tab bar.
    @ObservedObject private var badges = BadgeCenter.shared
    private let syncService = SupabaseSyncService.shared

    var body: some View {
        ZStack {
            Group {
                if authVM.isLoading {
                    Color.vantageBg
                        .ignoresSafeArea()
                } else if !authVM.isAuthenticated {
                    LoginView()
                } else {
                    mainTabView
                }
            }

            if showSplash {
                SplashView()
                    .transition(.opacity)
                    .zIndex(1)
            }
        }
        .onAppear {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                withAnimation(.easeOut(duration: 0.4)) {
                    showSplash = false
                }
            }
            TradingAccount.createDefaults(in: modelContext)
        }
        .onChange(of: authVM.isAuthenticated) { _, isAuth in
            if isAuth { Task { await WidgetKeyManager.ensure() } }
            if isAuth && !hasSyncStarted {
                hasSyncStarted = true
                Task {
                    await syncService.refreshAuthState()
                    syncService.startBackgroundSync(modelContext: modelContext)
                    await syncService.sync(modelContext: modelContext)
                }
            }
        }
        .task {
            if authVM.isAuthenticated { await WidgetKeyManager.ensure() }
            #if os(iOS)
            LiveActivityManager.shared.refresh()               // re-attach push tokens of running Live Activities
            #endif
            // Also start sync if already authenticated on launch
            if authVM.isAuthenticated && !hasSyncStarted {
                hasSyncStarted = true
                await syncService.refreshAuthState()
                syncService.startBackgroundSync(modelContext: modelContext)
                await syncService.sync(modelContext: modelContext)
            }
        }
    }

    private var mainTabView: some View {
        VStack(spacing: 0) {
            if vantageSimulation { SimulationBanner() }
            tabsOrSidebar
        }
        .background(Color.vantageBg)
        .preferredColorScheme(.dark)
        .task { await badges.run() }              // keep the tab badges current
        // Widget / Live Activity tap: vantage://orders | portfolio | system | today | ticker/SYM
        .onOpenURL { url in
            inbox.openId = nil
            switch url.host ?? "" {
            case "orders": selectedTab = 1
            case "system": selectedTab = 4
            case "ticker":
                let sym = url.lastPathComponent.uppercased()
                if !sym.isEmpty && sym != "/" { tickerSheet = sym }
            default: selectedTab = 0
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .openTab)) { note in
            if let t = note.userInfo?["tab"] as? Int { selectedTab = t }
            inbox.openId = nil
        }
        // push "Open" on a holding alert -> that ticker's page
        .onReceive(NotificationCenter.default.publisher(for: .openTicker)) { note in
            if let s = note.userInfo?["symbol"] as? String, !s.isEmpty { tickerSheet = s.uppercased() }
        }
        .sheet(item: Binding(get: { inbox.openId.map(PushedID.init) },
                             set: { inbox.openId = $0?.id })) { p in
            NavigationStack {
                if p.id == "inbox" { InboxView() } else { PushedNotificationView(id: p.id) }
            }
        }
        .sheet(item: Binding(get: { tickerSheet.map(PushedID.init) }, set: { tickerSheet = $0?.id })) { t in
            NavigationStack {
                SymbolHubView(symbol: t.id)
                    .toolbar {
                        ToolbarItem(placement: .cancellationAction) { Button("Done") { tickerSheet = nil } }
                    }
            }
            #if os(macOS)
            .frame(minWidth: 560, minHeight: 640)
            #endif
        }
    }

    private static let tabs: [(title: String, icon: String)] = [
        ("Today", "sun.max.fill"), ("Orders", "checkmark.seal"), ("Market", "chart.line.uptrend.xyaxis"),
        ("Ideas", "lightbulb"), ("Me", "person.crop.circle"),
    ]

    @ViewBuilder private func tabRoot(_ i: Int) -> some View {
        switch i {
        case 0: TodayView().inboxToolbar().heartbeatBanner()
        case 1: OrdersView().inboxToolbar().heartbeatBanner()
        case 2: MarketView().inboxToolbar().heartbeatBanner()
        case 3: IdeasView().inboxToolbar()
        default: MeView().inboxToolbar()
        }
    }

    @ViewBuilder private var tabsOrSidebar: some View {
        #if os(macOS)
        // macOS: a sidebar with the five sections + badges; the page gets the full window (capped for reading in the
        // middle, see readableWidth).
        NavigationSplitView {
            List(selection: Binding<Int?>(get: { selectedTab }, set: { selectedTab = $0 ?? 0 })) {
                ForEach(0..<Self.tabs.count, id: \.self) { i in
                    Label(Self.tabs[i].title, systemImage: Self.tabs[i].icon)
                        .badge(badges.counts[i])
                        .tag(i)
                }
            }
            .navigationSplitViewColumnWidth(min: 170, ideal: 190, max: 240)
            .navigationTitle("Vantage")
        } detail: {
            NavigationStack { tabRoot(selectedTab) }
                .id(selectedTab)
                .readableWidth().background(Color.vantageBg)
        }
        #else
        TabView(selection: $selectedTab) {
            // Tabs by the question the owner comes with (see Views/HomeTabs.swift). Tag 1 = Orders (pushes / openTab).
            ForEach(0..<Self.tabs.count, id: \.self) { i in
                NavigationStack { tabRoot(i) }
                    .readableWidth().background(Color.vantageBg)
                    .tabItem { Label(Self.tabs[i].title, systemImage: Self.tabs[i].icon) }
                    .badge(badges.counts[i])
                    .tag(i)
            }
        }
        #endif
    }
}

private struct PushedID: Identifiable { let id: String }

extension View {
    /// Ticker search + bell with unread count -> notification inbox, on every tab's root screen.
    func inboxToolbar() -> some View {
        #if os(iOS)
        self.navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    NavigationLink { TickerSearchView() } label: { Image(systemName: "magnifyingglass") }
                }
                ToolbarItem(placement: .topBarTrailing) { InboxButton() }
            }
        #else
        self.toolbar {
            ToolbarItem(placement: .automatic) {
                NavigationLink { TickerSearchView() } label: { Image(systemName: "magnifyingglass") }
            }
            ToolbarItem(placement: .automatic) { InboxButton() }
        }
        #endif
    }
}

#Preview {
    ContentView()
        .environmentObject(AuthViewModel())
        .modelContainer(for: [
            Trade.self,
            Position.self,
            PortfolioSnapshot.self,
            DailyStats.self,
            TradingAccount.self
        ], inMemory: true)
        .preferredColorScheme(.dark)
}
