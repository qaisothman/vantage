//
//  HomeTabs.swift
//  Vantage
//
//  The five tabs, organised by the question the owner comes with:
//    Today  — what needs me, what happened, Claude, live portfolio
//    Orders — (OrdersView)
//    Market — what's the market doing (status, indexes, around the clock, events, deeper pages)
//    Ideas  — the plans of Claude's desk (IdeasViews.swift)
//    Me     — how am I doing and am I safe (accounts, sleeves, results, what's running, safety, settings)
//  Every ticker opens SymbolHubView; the magnifier on every root opens TickerSearchView.
//
//  Visual kit: monochrome base (black / white / greys), one big number per screen, one white pill action. Colour
//  ONLY for meaning — green = profit / take it / safe, red = loss / skip / stop, orange = needs you / wait. No
//  gradients, no tinted cards, no glows: a meaning colour shows as a hairline border or the text itself.
//

import SwiftUI
import Combine
import Supabase

// MARK: - Visual kit

extension Color {
    /// True for the three colours that carry meaning (green / red / orange); everything else renders grey.
    var isMeaning: Bool {
        self == .vantageGreen || self == .vantageRed || self == .orange || self == .profit || self == .loss
            || self == .warning
    }
}

extension View {
    /// Flat card. A meaning colour (green / red / orange) shows as a hairline border; any other tint is ignored.
    func vCard(_ tint: Color? = nil, padding: CGFloat = 16) -> some View {
        let edge: Color = (tint?.isMeaning ?? false) ? tint!.opacity(0.45) : Color.vantageBorder
        return self.padding(padding)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.vantageCard)
            .overlay(RoundedRectangle(cornerRadius: 18).strokeBorder(edge, lineWidth: 1))
            .clipShape(RoundedRectangle(cornerRadius: 18))
    }
}

/// The one primary action on a screen: white pill, black text. `tone` = a meaning colour for
/// money-moving actions (red Sell, green Take).
struct VPrimaryButton: View {
    let title: String
    var icon: String? = nil
    var tone: Color? = nil
    var busy = false
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                if busy { ProgressView().tint(.black) } else if let i = icon { Image(systemName: i) }
                Text(title)
            }
            .font(.system(size: 17, weight: .bold))
            .frame(maxWidth: .infinity, minHeight: 52)
            .foregroundStyle(tone == nil ? Color.black : Color.white)
            .background(tone ?? Color.white, in: Capsule())
        }
        .buttonStyle(.plain)
        .disabled(busy)
    }
}

/// Secondary action: outlined grey pill. `tone` = a meaning colour (red Retire): coloured outline + text.
struct VSecondaryButton: View {
    let title: String
    var icon: String? = nil
    var tone: Color? = nil
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                if let i = icon { Image(systemName: i) }
                Text(title)
            }
            .font(.system(size: 15, weight: .semibold))
            .frame(maxWidth: .infinity, minHeight: 46)
            .foregroundStyle(tone.map { AnyShapeStyle($0) } ?? AnyShapeStyle(HierarchicalShapeStyle.primary))
            .overlay(Capsule().strokeBorder(tone.map { $0.opacity(0.45) } ?? Color.white.opacity(0.18), lineWidth: 1))
        }
        .buttonStyle(.plain)
    }
}

/// Section title: 20 pt bold + optional subtitle and trailing link.
struct VSectionHeader: View {
    let title: String
    var subtitle: String? = nil
    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title).font(.system(size: 20, weight: .bold))
            if let s = subtitle { Text(s).font(.system(size: 13)).foregroundStyle(.secondary) }
        }
        .padding(.top, 10)
    }
}

/// Grey rounded square with an SF Symbol; the symbol takes a meaning colour (green / red / orange) only.
struct IconBadge: View {
    let icon: String
    var color: Color = .secondary
    var size: CGFloat = 38
    var body: some View {
        Image(systemName: icon)
            .font(.system(size: size * 0.45, weight: .semibold))
            .foregroundStyle(color.isMeaning ? color : Color.white.opacity(0.85))
            .frame(width: size, height: size)
            .background(Color.white.opacity(0.07))
            .clipShape(RoundedRectangle(cornerRadius: size * 0.28))
    }
}

/// Red count bubble — something the system flagged that you haven't opened yet.
struct CountBadge: View {
    let n: Int
    var body: some View {
        if n > 0 {
            Text(n > 99 ? "99+" : "\(n)")
                .font(.system(size: 12, weight: .heavy, design: .rounded)).foregroundStyle(.white)
                .padding(.horizontal, 7).frame(minWidth: 22, minHeight: 22)
                .background(Color.vantageRed, in: Capsule())
        }
    }
}

/// A big tappable tile: icon, live value, title, one line of context; a red count when there are unseen alerts
/// (opening the tile marks the `clears` inbox categories as read).
struct FeatureTile<D: View>: View {
    let title: String
    let icon: String
    var value: String = ""
    var caption: String = ""
    var color: Color = .secondary
    var badge: Int = 0
    var clears: [InboxCategory] = []
    @ViewBuilder let dest: () -> D

    var body: some View {
        NavigationLink {
            dest().onAppear { if !clears.isEmpty { NotificationInbox.shared.markRead(clears) } }
        } label: {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    IconBadge(icon: icon, color: .gray, size: 36)     // tile icons stay grey
                    Spacer()
                    if badge > 0 {
                        CountBadge(n: badge)
                    } else {
                        Image(systemName: "arrow.up.right").font(.system(size: 11, weight: .bold)).foregroundStyle(.tertiary)
                    }
                }
                Spacer(minLength: 2)
                if !value.isEmpty {
                    Text(value).font(.system(size: 19, weight: .bold, design: .rounded)).foregroundStyle(.primary)
                        .lineLimit(1).minimumScaleFactor(0.6)
                }
                Text(title).font(.system(size: 15, weight: .semibold)).foregroundStyle(.primary).lineLimit(2)
                if !caption.isEmpty {
                    Text(caption).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(2)
                }
            }
            .frame(maxWidth: .infinity, minHeight: 140, alignment: .topLeading)
            .vCard(badge > 0 ? Color.vantageRed : nil, padding: 14)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("page.\(title)")
    }
}

/// One line in a "More" list: the rarely used pages as plain rows, grey icon, live value on the right, a badge
/// when something inside is unread.
struct MoreRow<D: View>: View {
    let title: String
    let icon: String
    var value: String = ""
    var badge: Int = 0
    var clears: [InboxCategory] = []
    @ViewBuilder let dest: () -> D

    var body: some View {
        NavigationLink {
            dest().onAppear { if !clears.isEmpty { NotificationInbox.shared.markRead(clears) } }
        } label: {
            HStack(spacing: 12) {
                Image(systemName: icon).font(.system(size: 15, weight: .semibold)).foregroundStyle(.secondary)
                    .frame(width: 28, height: 28)
                Text(title).font(.system(size: 16, weight: .medium)).foregroundStyle(.primary).lineLimit(1)
                Spacer(minLength: 8)
                if !value.isEmpty {
                    Text(value).font(.system(size: 14)).foregroundStyle(.secondary).lineLimit(1)
                }
                CountBadge(n: badge)
                Image(systemName: "chevron.right").font(.system(size: 12, weight: .semibold)).foregroundStyle(.tertiary)
            }
            .padding(.horizontal, 14).padding(.vertical, 12)
            .overlay(alignment: .bottom) { Rectangle().fill(Color.vantageBorder).frame(height: 1).padding(.leading, 54) }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("page.\(title)")
    }
}

/// A flat card holding MoreRows separated by hairlines.
struct MoreList<Content: View>: View {
    @ViewBuilder let content: Content
    var body: some View {
        VStack(spacing: 0) { content }
            .padding(.bottom, -1)                        // hide the last row's hairline under the card edge
        .background(Color.vantageCard)
        .overlay(RoundedRectangle(cornerRadius: 18).strokeBorder(Color.vantageBorder, lineWidth: 1))
        .clipShape(RoundedRectangle(cornerRadius: 18))
    }
}

/// Section header that folds its content away; the open/closed state is remembered per section.
/// A badge on the header shows unseen alerts inside even while it is closed.
struct FoldSection<Content: View>: View {
    let title: String
    var subtitle: String? = nil
    var badge: Int = 0
    @AppStorage private var open: Bool
    let content: Content

    init(_ title: String, subtitle: String? = nil, badge: Int = 0, key: String, startOpen: Bool = true,
         @ViewBuilder content: () -> Content) {
        self.title = title
        self.subtitle = subtitle
        self.badge = badge
        self._open = AppStorage(wrappedValue: startOpen, "vantage.fold." + key)
        self.content = content()
    }

    var body: some View {
        Button { withAnimation(.easeInOut(duration: 0.2)) { open.toggle() } } label: {
            HStack(alignment: .center, spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).font(.system(size: 20, weight: .bold)).foregroundStyle(.primary)
                    if let s = subtitle { Text(s).font(.system(size: 13)).foregroundStyle(.secondary) }
                }
                Spacer()
                CountBadge(n: badge)
                Image(systemName: "chevron.down").font(.system(size: 14, weight: .bold)).foregroundStyle(.secondary)
                    .rotationEffect(.degrees(open ? 0 : -90))
            }
            .padding(.top, 10)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        if open { content }
    }
}

/// Two-column grid for FeatureTiles (three on wide Mac windows).
struct TileGrid<Content: View>: View {
    @ViewBuilder let content: Content
    var body: some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 158), spacing: 12)], spacing: 12) { content }
    }
}

/// 0-100 score as a ring.
struct ScoreRing: View {
    let score: Int
    var color: Color = .white
    var size: CGFloat = 44
    var body: some View {
        ZStack {
            Circle().stroke(Color.white.opacity(0.08), lineWidth: 4)
            Circle().trim(from: 0, to: CGFloat(max(0, min(100, score))) / 100)
                .stroke(color, style: StrokeStyle(lineWidth: 4, lineCap: .round))
                .rotationEffect(.degrees(-90))
            Text("\(score)").font(.system(size: size * 0.32, weight: .bold, design: .rounded))
        }
        .frame(width: size, height: size)
    }
}

/// Small label pill: grey unless the colour carries meaning (green / red / orange).
struct VPill: View {
    let text: String
    var color: Color = .secondary
    var filled = false
    var body: some View {
        let m = color.isMeaning
        Text(text).font(.system(size: 11, weight: .bold))
            .padding(.horizontal, 9).padding(.vertical, 4)
            .foregroundStyle(filled ? Color.black : (m ? color : Color.secondary))
            .background(filled ? (m ? color : Color.white) : (m ? color.opacity(0.14) : Color.white.opacity(0.07)))
            .clipShape(Capsule())
    }
}

/// Plain scrolling page for small cards.
struct SimplePage<V: View>: View {
    let title: String
    @ViewBuilder let content: () -> V
    var body: some View {
        ScrollView { VStack(alignment: .leading, spacing: 12) { content() }.padding(14) }
            .background(Color.vantageBg.ignoresSafeArea())
            .navigationTitle(title)
            .navigationBarTitleDisplayMode(.inline)
    }
}

/// Root page frame: large title, readable spacing, background.
struct TabPage<Content: View>: View {
    let title: String
    var kicker: String? = nil
    @ViewBuilder let content: Content
    var body: some View {
        ScrollView {
            // A plain VStack, not a LazyVStack: lazy estimated heights make the page jump back to the top after Back and
            // on data refreshes (Today / Me). The tab pages are a dozen cards.
            VStack(alignment: .leading, spacing: 14) {
                VStack(alignment: .leading, spacing: 2) {
                    if let k = kicker { Text(k.uppercased()).font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary) }
                    Text(title).font(.system(size: 32, weight: .bold))
                }
                .padding(.top, 4)
                content
            }
            .padding(.horizontal, 16).padding(.bottom, 24)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("")          // the big title is in the page; the bar keeps only search + bell
    }
}

private func pct(_ x: Double?) -> String {
    guard let x else { return "—" }
    return String(format: "%+.2f%%", x * 100)
}

// MARK: - Ticker search (magnifier on every tab)

struct TickerSearchView: View {
    @State private var text = ""
    @State private var go: String?
    @AppStorage("vantage.recentTickers") private var recentRaw = ""

    private var recent: [String] { recentRaw.split(separator: ",").map(String.init).filter { !$0.isEmpty } }

    private func open(_ s: String) {
        let t = s.uppercased().trimmingCharacters(in: .whitespaces)
        guard !t.isEmpty else { return }
        recentRaw = ([t] + recent.filter { $0 != t }).prefix(12).joined(separator: ",")
        go = t
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                HStack(spacing: 10) {
                    Image(systemName: "magnifyingglass").font(.system(size: 18)).foregroundStyle(.secondary)
                    TextField("Ticker — MSFT, SPY, KO…", text: $text)
                        .font(.system(size: 20, weight: .semibold, design: .monospaced))
                        .tickerInput()
                        .onSubmit { open(text) }
                    if !text.isEmpty {
                        Button("Open") { open(text) }.buttonStyle(.borderedProminent).controlSize(.large)
                    }
                }
                .vCard(.accentColor)
                Text("One page per ticker: chart read, option chain, earnings, news and Ask Claude.")
                    .font(.system(size: 13)).foregroundStyle(.secondary)
                if !recent.isEmpty {
                    VSectionHeader(title: "Recent")
                    ChipFlowLayout(spacing: 8) {
                        ForEach(recent, id: \.self) { s in
                            Button { open(s) } label: {
                                Text(s).font(.system(size: 15, weight: .bold, design: .monospaced))
                                    .padding(.horizontal, 14).padding(.vertical, 9)
                                    .background(Color.vantageCard)
                                    .overlay(Capsule().strokeBorder(Color.vantageBorder, lineWidth: 1))
                                    .clipShape(Capsule())
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
            }
            .padding(16)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Find a ticker")
        .navigationBarTitleDisplayMode(.inline)
        .navigationDestination(item: Binding(get: { go.map(TickerID.init) }, set: { go = $0?.id })) { t in
            SymbolHubView(symbol: t.id)
        }
    }
}

private struct TickerID: Identifiable, Hashable { let id: String }

/// Tab-bar badge counts in one place. Publishes only when a number changes, so the tab bar is never redrawn by
/// routine data refreshes. Order: Today, Orders, Market, Ideas, Me.
@MainActor
final class BadgeCenter: ObservableObject {
    static let shared = BadgeCenter()
    @Published private(set) var counts: [Int] = [0, 0, 0, 0, 0]
    private var subs: Set<AnyCancellable> = []

    init() {
        let poke: () -> Void = { [weak self] in DispatchQueue.main.async { self?.recompute() } }
        NotificationInbox.shared.$items.sink { _ in poke() }.store(in: &subs)
        WaitingOrdersStore.shared.$real.sink { _ in poke() }.store(in: &subs)
        SwingPlansStore.shared.$seen.sink { _ in poke() }.store(in: &subs)
        SwingPlansStore.shared.$doc.sink { _ in poke() }.store(in: &subs)
        HealthStore.shared.$doc.sink { _ in poke() }.store(in: &subs)
    }

    func recompute() {
        let inbox = NotificationInbox.shared
        let c = [
            inbox.unread,
            WaitingOrdersStore.shared.real.count,
            inbox.unread([.market]),
            SwingPlansStore.shared.newItems.count,
            inbox.unread([.guardAlert, .exits, .kill, .review, .system]) + ((HealthStore.shared.doc?.ok ?? true) ? 0 : 1),
        ]
        if c != counts { counts = c }
    }

    /// Refreshes the sources every 60 s while the app is open.
    func run() async {
        while !Task.isCancelled {
            await WaitingOrdersStore.shared.load()
            if Refresh.due("ideasBadge", every: 300) { await SwingPlansStore.shared.load() }   // the Ideas tab refreshes itself while open
            await NotificationInbox.shared.load()
            if Refresh.due("health", every: 300) { await HealthStore.shared.load() }
            recompute()
            try? await Task.sleep(nanoseconds: 60_000_000_000)
        }
    }
}

/// Tiny "has it changed?" reads so a poll doesn't re-download what it already has
/// (less traffic to the database).
@MainActor
enum ProposalsStamp {
    private struct Row: Decodable { let updated_at: String }
    /// Newest `updated_at` over all proposals: new ones, decisions (decide_proposal) and server status
    /// changes (bridge_sync / bridge_ack) all set it. nil = couldn't read (callers then download).
    static func latest() async -> String? {
        let r: [Row]? = try? await SupabaseConfig.client.from("bridge_proposals")
            .select("updated_at").order("updated_at", ascending: false).limit(1).execute().value
        return r?.first?.updated_at
    }
}

@MainActor
enum DocStamp {
    private struct Row: Decodable { let updated_at: String }
    /// When a bridge_docs document was last published. nil = couldn't read (callers then download).
    static func latest(_ kind: String) async -> String? {
        let r: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("updated_at").eq("kind", value: kind).limit(1).execute().value
        return r?.first?.updated_at
    }
}

/// Throttle for secondary loads when a tab appears: switching tabs shouldn't re-download every document each time.
@MainActor
enum Refresh {
    private static var last: [String: Date] = [:]
    static func due(_ key: String, every seconds: TimeInterval, force: Bool = false) -> Bool {
        if !force, let t = last[key], Date().timeIntervalSince(t) < seconds { return false }
        last[key] = Date()
        return true
    }
}

// MARK: - Today

/// Real orders waiting for a tap (for the Today card; Orders has the full list).
@MainActor
final class WaitingOrdersStore: ObservableObject {
    static let shared = WaitingOrdersStore()
    @Published private(set) var real: [BridgeProposal] = []
    private var last = Date.distantPast
    private var all: [BridgeProposal] = []
    private var stamp: String?
    private var lastFull = Date.distantPast

    /// A ~100-byte "did any proposal change?" read first; the waiting orders (~6 KB each) are
    /// downloaded only when something changed, on a pull, or every 10 min. Expiry is re-checked locally each time.
    func load(force: Bool = false) async {
        guard force || Date().timeIntervalSince(last) > 15 else { return }
        last = Date()
        let s = await ProposalsStamp.latest()
        if force || s == nil || s != stamp || Date().timeIntervalSince(lastFull) > 600 {
            let r: [BridgeProposal]? = try? await SupabaseConfig.client.from("bridge_proposals")
                .select().eq("status", value: "proposed").order("created_at", ascending: false).limit(150).execute().value
            if let r { all = r; stamp = s; lastFull = Date() }
        }
        let next = all.filter { $0.isLive && $0.isActionable }
        if next.map(\.id) != real.map(\.id) { real = next }     // no redraw when nothing changed
    }
    var symbols: [String] {
        var seen: [String] = []
        for p in real where !seen.contains(p.symbol) { seen.append(p.symbol) }
        return seen
    }
}

private func openTab(_ i: Int) {
    NotificationCenter.default.post(name: .openTab, object: nil, userInfo: ["tab": i])
}

struct TodayView: View {
    @ObservedObject private var inbox = NotificationInbox.shared
    @ObservedObject private var waiting = WaitingOrdersStore.shared
    @ObservedObject private var docs = BridgeDocsStore.shared
    @ObservedObject private var live = LiveQuotesStore.shared
    @ObservedObject private var next = NextStepStore.shared
    private let timer = Timer.publish(every: 30, on: .main, in: .common).autoconnect()

    private var happened: [InboxItem] {
        let cutoff = Date().addingTimeInterval(-86400)
        // Things that touched the owner's money or the market — not system checks / weekly reviews (they have
        // their own pages and the Next step card raises what only the owner can fix)
        let quiet: Set<InboxCategory> = [.system, .review]
        return inbox.items.filter { !$0.isPaper && $0.date > cutoff && !quiet.contains($0.category) }.prefix(6).map { $0 }
    }

    private var greeting: String {
        let h = Calendar.current.component(.hour, from: Date())
        return h < 12 ? "Good morning" : (h < 18 ? "Good afternoon" : "Good evening")
    }

    var body: some View {
        TabPage(title: greeting, kicker: Date().formatted(.dateTime.weekday(.wide).month(.wide).day())) {
            if next.doc?.action != nil { NextStepCard() } else { needsYou }   // decision first
            portfolioHero
            ResultsCard()
            CheckTradeCard()
            HeatStrip()                     // all real trades together if every stop hits (HeatViews.swift)
            marketStrip
            AskAnythingCard()
            VSectionHeader(title: "What happened", subtitle: accountText("What the system and you did with your real money"))
            ActivityFeed()
            HStack(spacing: 12) {
                NavigationLink { InboxView() } label: {
                    HStack(spacing: 8) {
                        Label("All notifications", systemImage: "bell.fill")
                        CountBadge(n: inbox.unread)
                    }
                    .font(.system(size: 14, weight: .semibold)).frame(maxWidth: .infinity).padding(.vertical, 12)
                    .vCard(inbox.unread > 0 ? Color.vantageRed : nil, padding: 0)
                }
                .buttonStyle(.plain)
                if let b = docs.brief {
                    NavigationLink {
                        SimplePage(title: "Day-close brief") { BriefCard(b: b) }
                            .onAppear { inbox.markRead([.brief]) }
                    } label: {
                        HStack(spacing: 8) {
                            Label("Day-close brief", systemImage: "doc.text.fill")
                            CountBadge(n: inbox.unread([.brief]))
                        }
                        .font(.system(size: 14, weight: .semibold)).frame(maxWidth: .infinity).padding(.vertical, 12)
                        .vCard(nil, padding: 0)
                    }
                    .buttonStyle(.plain)
                }
            }
        }
        .vantageRefresh { await reload(true) }
        .task { await reload(false); await live.follow() }
        .onReceive(timer) { _ in Task { await reload(false) } }
    }

    private func reload(_ force: Bool) async {
        await waiting.load(force: force)
        await next.load()
        await inbox.load(force: force, full: force)   // pull = the whole list; timer = new rows only
        await docs.load(force: force)
    }

    /// Net liquidation, big, with today's change.
    @ViewBuilder private var portfolioHero: some View {
        let d = live.doc
        let total = d?.netLiq ?? docs.liveAccount?.totalNetLiq ?? docs.liveAccount?.netLiq
        let day = d?.dayPnl
        let base = (total ?? 0) - (day ?? 0)
        NavigationLink { LivePortfolioView() } label: {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text(accountText("REAL ACCOUNTS")).font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                    if let s = d?.session { VPill(text: lvSessionLabel(s)) }
                    Spacer()
                    Image(systemName: "chevron.right").font(.system(size: 13, weight: .semibold)).foregroundStyle(.tertiary)
                }
                Text(Fmt.money(total)).font(.system(size: 40, weight: .bold, design: .rounded))
                    .lineLimit(1).minimumScaleFactor(0.6)
                HStack(spacing: 10) {
                    if let day {
                        // On a closed day this is the LAST session's change, not "today"
                        VPill(text: "\(Fmt.money(day, signed: true)) \(d?.session == "closed" ? "last session" : "today")" + (base > 0 ? " · \(pct(day / base))" : ""),
                              color: Fmt.pnlColor(day), filled: true)
                    }
                    if let o = d?.openPnl {
                        Text("open \(Fmt.money(o, signed: true))").font(.system(size: 14, weight: .semibold, design: .rounded))
                            .foregroundStyle(Fmt.pnlColor(o))
                    }
                }
                if let ps = d?.positions, !ps.isEmpty {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 8) {
                            ForEach(ps.prefix(8)) { p in
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(p.symbol).font(.system(size: 13, weight: .bold, design: .monospaced))
                                    let ch = p.chg ?? p.openPct                    // no day change (e.g. outside the fund's trading hours) -> since bought
                                    Text(ch == nil ? " " : pct(ch)).font(.system(size: 12, weight: .semibold)).foregroundStyle(Fmt.pnlColor(ch))
                                }
                                .padding(.horizontal, 10).padding(.vertical, 7)
                                .background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 10))
                            }
                        }
                    }
                }
            }
            .vCard(Fmt.pnlColor(day))
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder private var needsYou: some View {
        let n = waiting.real.count
        if n > 0 {
            Button { openTab(1) } label: {
                HStack(spacing: 14) {
                    Text("\(n)").font(.system(size: 44, weight: .heavy, design: .rounded)).foregroundStyle(.orange)
                    VStack(alignment: .leading, spacing: 4) {
                        Text(accountText("real order\(n == 1 ? "" : "s") need\(n == 1 ? "s" : "") your tap"))
                            .font(.system(size: 17, weight: .bold)).foregroundStyle(.primary)
                        Text(waiting.symbols.prefix(6).joined(separator: " · "))
                            .font(.system(size: 13, weight: .semibold, design: .monospaced)).foregroundStyle(.secondary).lineLimit(1)
                    }
                    Spacer()
                    Text("Review").font(.system(size: 14, weight: .bold))
                        .padding(.horizontal, 14).padding(.vertical, 8)
                        .background(Color.orange).foregroundStyle(.black).clipShape(Capsule())
                }
                .vCard(.orange)
            }
            .buttonStyle(.plain)
        } else {
            HStack(spacing: 12) {
                IconBadge(icon: "checkmark.seal.fill", color: .vantageGreen)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Nothing needs you").font(.system(size: 17, weight: .bold))
                    Text("Stops, exits and Claude-approved orders are handled. A push comes if that changes.")
                        .font(.system(size: 13)).foregroundStyle(.secondary)
                }
            }
            .vCard(.vantageGreen)
        }
    }

    /// Market status + SPY / QQQ / VIX at a glance; tap -> Market tab.
    @ViewBuilder private var marketStrip: some View {
        Button { openTab(2) } label: {
            VStack(alignment: .leading, spacing: 12) {
                HStack(spacing: 8) {
                    Circle().fill(heartbeatColor(docs.regime?.state)).frame(width: 10, height: 10)
                    Text("Market · \(docs.regime?.state ?? "—")").font(.system(size: 15, weight: .bold))
                        .foregroundStyle(heartbeatColor(docs.regime?.state))
                    Spacer()
                    Image(systemName: "chevron.right").font(.system(size: 13, weight: .semibold)).foregroundStyle(.tertiary)
                }
                if let a = docs.regime?.action, !a.isEmpty {
                    Text(a).font(.system(size: 13)).foregroundStyle(.secondary).lineLimit(2)
                }
                HStack(spacing: 10) {
                    ForEach((docs.pulse?.instruments ?? []).prefix(2)) { i in
                        MiniQuote(symbol: i.symbol, price: Fmt.price(i.price), change: i.chg)
                    }
                    if let v = docs.pulse?.vix {
                        MiniQuote(symbol: "VIX", price: String(format: "%.2f", v.level), change: v.chg, inverse: true)
                    }
                }
            }
            .vCard(heartbeatColor(docs.regime?.state))
        }
        .buttonStyle(.plain)
    }
}

/// Symbol, price, change — for strips and grids.
struct MiniQuote: View {
    let symbol: String
    let price: String
    let change: Double?
    var inverse = false            // VIX up = bad
    var big = false
    var body: some View {
        let c: Color = change.map { ($0 >= 0) != inverse ? Color.vantageGreen : Color.vantageRed } ?? .secondary
        VStack(alignment: .leading, spacing: 3) {
            Text(symbol).font(.system(size: 12, weight: .heavy)).foregroundStyle(.secondary)
            Text(price).font(.system(size: big ? 24 : 18, weight: .bold, design: .rounded)).lineLimit(1).minimumScaleFactor(0.6)
            Text(pct(change)).font(.system(size: 13, weight: .bold)).foregroundStyle(c)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(12)
        .background(Color.white.opacity(0.05))
        .clipShape(RoundedRectangle(cornerRadius: 14))
    }
}

/// One thing that happened: coloured icon, title, body, time.
struct MarketView: View {
    @ObservedObject private var store = BridgeDocsStore.shared
    @ObservedObject private var news = NewsStore.shared
    @ObservedObject private var ind = IndicatorsStore.shared
    @ObservedObject private var events = EventsStore.shared
    @ObservedObject private var inbox = NotificationInbox.shared
    private let timer = Timer.publish(every: 60, on: .main, in: .common).autoconnect()

    var body: some View {
        TabPage(title: "Market") {
            statusHero
            indexGrid
            GlobalCard()
            EventsCard()
            FoldSection("More", subtitle: nil, badge: inbox.unread([.market]), key: "market.more", startOpen: false) {
                MoreList {
                    MoreRow(title: "Levels & alerts", icon: "waveform.path.ecg",
                            value: store.pulse.map { "\($0.alerts.count) today" } ?? "",
                            badge: inbox.unread([.market]), clears: [.market]) { PulseView() }
                    MoreRow(title: "News & Claude's brief", icon: "newspaper",
                            value: news.doc?.mood.map { $0.capitalized } ?? "") { NewsView() }
                    MoreRow(title: "Indicators & economy", icon: "gauge.with.dots.needle.67percent", value: ind.tileValue) { IndicatorsView() }
                    MoreRow(title: "Option chain", icon: "list.number", value: "live from IBKR") { OptionChainSearchView() }
                    MoreRow(title: "Earnings & events", icon: "calendar",
                            value: events.doc == nil ? "" : "\(events.earningsThisWeek) this week") { EventsView() }
                    MoreRow(title: "Status history", icon: "heart.text.square", value: store.regime?.state ?? "") { HeartbeatView() }
                }
            }
        }
        .vantageRefresh { await reload(true) }
        .task { await reload(false) }
        .onReceive(timer) { _ in Task { await store.load() } }
    }

    @ViewBuilder private var statusHero: some View {
        let st = store.regime?.state ?? "—"
        let c = heartbeatColor(store.regime?.state)
        NavigationLink { HeartbeatView() } label: {
            VStack(alignment: .leading, spacing: 8) {
                Text("MARKET STATUS").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Text(st).font(.system(size: 38, weight: .heavy, design: .rounded)).foregroundStyle(c)
                    Spacer()
                    Image(systemName: "chevron.right").font(.system(size: 13, weight: .semibold)).foregroundStyle(.tertiary)
                }
                if let a = store.regime?.action, !a.isEmpty {
                    Text(a).font(.system(size: 15, weight: .medium)).foregroundStyle(.primary).fixedSize(horizontal: false, vertical: true)
                }
                if let w = store.regime?.why?.first {
                    Text(w).font(.system(size: 13)).foregroundStyle(.secondary).lineLimit(2)
                }
            }
            .vCard(c)
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder private var indexGrid: some View {
        if let p = store.pulse {
            NavigationLink { PulseView() } label: {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 150), spacing: 10)], spacing: 10) {
                    ForEach(p.instruments) { i in
                        MiniQuote(symbol: i.symbol + (i.priceNote.map { " · \($0)" } ?? ""), price: Fmt.price(i.price), change: i.chg, big: true)
                    }
                    if let v = p.vix {
                        MiniQuote(symbol: "VIX · \(v.band)", price: String(format: "%.2f", v.level), change: v.chg, inverse: true, big: true)
                    }
                }
            }
            .buttonStyle(.plain)
        }
    }

    private func reload(_ force: Bool) async {
        await store.load(force: force)
        guard Refresh.due("market.aux", every: 120, force: force) else { return }
        await news.load(); await ind.load(); await events.load()
    }
}

// MARK: - Me

/// Real accounts total + one card per account (paper: its own numbers).
struct AccountsSummaryCard: View {
    @ObservedObject private var store = BridgeDocsStore.shared
    @ObservedObject private var live = LiveQuotesStore.shared
    var body: some View {
        if store.isReal {
            let l = store.liveAccount
            // One total everywhere — the same live-priced net liq Today shows (snapshot as fallback)
            let liveNl = live.doc?.netLiq
            let others = (l?.accounts ?? []).filter { $0.role != "active" }.reduce(0.0) { $0 + ($1.netLiq ?? 0) }
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text(accountText("ALL REAL ACCOUNTS")).font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                    Spacer()
                    if l?.brake == true { VPill(text: "BRAKE ON", color: .vantageRed) }
                }
                Text(Fmt.money(liveNl ?? l?.totalNetLiq ?? l?.netLiq)).font(.system(size: 38, weight: .bold, design: .rounded))
                    .lineLimit(1).minimumScaleFactor(0.6)
                ForEach(l?.accounts ?? []) { a in
                    NavigationLink { AccountDetailView(a: a, brake: a.role == "active" && l?.brake == true) } label: {
                        HStack(spacing: 10) {
                            IconBadge(icon: a.role == "longterm" ? "leaf.fill" : (a.role == "income" ? "dollarsign" : "bolt.fill"),
                                      color: .gray, size: 32)
                            VStack(alignment: .leading, spacing: 1) {
                                Text(a.label).font(.system(size: 15, weight: .semibold)).foregroundStyle(.primary)
                                if let n = a.positions?.count, n > 0 {
                                    Text("\(n) positions").font(.system(size: 12)).foregroundStyle(.secondary)
                                } else if a.funded == false {
                                    Text("Not funded").font(.system(size: 12)).foregroundStyle(.secondary)
                                }
                            }
                            Spacer()
                            Text(Fmt.money(a.role == "active" && liveNl != nil ? liveNl! - others : a.netLiq))
                                .font(.system(size: 16, weight: .bold, design: .rounded)).foregroundStyle(.primary)
                            Image(systemName: "chevron.right").font(.system(size: 12, weight: .semibold)).foregroundStyle(.tertiary)
                        }
                        .padding(10).background(Color.white.opacity(0.04)).clipShape(RoundedRectangle(cornerRadius: 12))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
                if l == nil {
                    if store.loading { ProgressView().controlSize(.small) }
                    else { Text(accountText("Real accounts not readable right now.")).font(.system(size: 13)).foregroundStyle(.orange) }
                }
            }
            .vCard(.accentColor)
        } else {
            VStack(alignment: .leading, spacing: 10) {
                Text("PAPER ACCOUNT").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                Text(Fmt.money(store.paperAccount?.netLiq)).font(.system(size: 38, weight: .bold, design: .rounded))
                HStack {
                    BDStat(label: "Cash", value: Fmt.money(store.paperAccount?.cash))
                    BDStat(label: "Open orders", value: "\(store.paperAccount?.openOrders ?? 0)")
                }
                Text("Simulated money.").font(.system(size: 13)).foregroundStyle(.secondary)
            }
            .vCard()
        }
    }
}

struct MeView: View {
    @ObservedObject private var store = BridgeDocsStore.shared
    @ObservedObject private var evidence = EvidenceStore.shared
    @ObservedObject private var controls = ControlsStore.shared
    @ObservedObject private var heat = HeatStore.shared          // data for the Total risk + Protection tiles
    @ObservedObject private var journal = JournalStore.shared
    @ObservedObject private var health = HealthStore.shared
    @ObservedObject private var claude = ClaudeStore.shared
    @ObservedObject private var inbox = NotificationInbox.shared
    @ObservedObject private var pages = PagesStore.shared
    private let timer = Timer.publish(every: 60, on: .main, in: .common).autoconnect()
    private static let safetyCats: [InboxCategory] = [.guardAlert, .exits, .kill]

    private var healthBadge: Int { inbox.unread([.system]) + ((health.doc?.ok ?? true) ? 0 : 1) }

    @ObservedObject private var liveQ = LiveQuotesStore.shared
    /// Same source as Protection's holdings card: what is resting at IBKR right now.
    private var protectionValue: String {
        guard let d = liveQ.doc else { return "" }
        let bare = d.positions.filter { $0.qty > 0 && $0.secType != "OPT" && $0.stop == nil && !noStopSymbols.contains($0.symbol) }
        return bare.isEmpty ? "All stopped" : "\(bare.count) without a stop"
    }

    var body: some View {
        TabPage(title: "Me") {
            BDFreshness(account: store.account, updated: store.accountUpdated)
            AccountsSummaryCard()
            SleevesCard()

            VSectionHeader(title: "Is it working?")
            ResultsChartCard()
            TileGrid {
                FeatureTile(title: "Strategies", icon: "square.stack.3d.up",
                            value: pages.strategies?.headline ?? "",
                            caption: accountText("Each one: on/off, real results, what it holds")) { StrategiesView() }
                FeatureTile(title: "P&L so far", icon: "dollarsign.circle",
                            value: pages.pnl?.windows?.all?.realized.map { Fmt.money($0, signed: true) } ?? "",
                            caption: "Realized + open, per stock and option, after fees") { PnLView() }
                FeatureTile(title: "The week by part", icon: "list.bullet.rectangle",
                            value: pages.weekscore?.totals?.week.map { Fmt.money($0, signed: true) } ?? "",
                            caption: "What each part made or lost this week, and its verdict") { WeekScoreView() }
                FeatureTile(title: "Performance vs SPY", icon: "chart.line.uptrend.xyaxis", value: perfValue,
                            caption: perfCaption) { PerformanceView() }
                FeatureTile(title: "Report card", icon: "checkmark.seal",
                            value: evidence.doc?.real.map { accountText("\($0.closed) real trades") } ?? "",
                            caption: "Each strategy's verdict, Claude's graded calls",
                            badge: inbox.unread([.review]), clears: [.review]) { EvidenceView() }
                FeatureTile(title: "Total risk", icon: "flame",
                            value: heat.doc.map { "−" + Fmt.money($0.total) } ?? "",
                            caption: "If every stop hits") { HeatView() }
                FeatureTile(title: "Protection", icon: "shield.lefthalf.filled",
                            value: protectionValue,
                            caption: "Stops at IBKR and the market guard",
                            badge: inbox.unread(Self.safetyCats), clears: Self.safetyCats) { ProtectionView() }
                FeatureTile(title: "Controls", icon: "switch.2",
                            value: controls.doc.map { d in
                                let ho = (d.handsOff?.mine?.on == true) ? 1 : (d.handsOff?.holdings ?? []).filter { $0.on }.count
                                return d.offCount == 0 && ho == 0 ? "All on" : "\(d.offCount) off" + (ho > 0 ? " · hands off" : "")
                            } ?? "",
                            caption: "What runs on its own; hands off a holding") { ControlsView() }
            }

            FoldSection("More", subtitle: nil, badge: healthBadge, key: "me.more", startOpen: false) {
                MoreList {
                    MoreRow(title: "Trade journal", icon: "calendar", value: journalValue) { JournalView() }
                    MoreRow(title: "Weekly review", icon: "text.magnifyingglass", value: store.evaluation?.overall?.capitalized ?? "") {
                        SimplePage(title: "Weekly review") {
                            if let ev = store.evaluation { EvaluationCard(ev: ev, updated: store.evaluationUpdated) }
                            else { BDEmpty(text: "Runs once a week.") }
                        }
                    }
                    MoreRow(title: "Claude", icon: "sparkles", value: claude.tileValue) { ClaudeView() }
                    MoreRow(title: "System check", icon: "stethoscope", value: health.tileValue,
                            badge: healthBadge, clears: [.system]) { HealthView() }
                    MoreRow(title: "Settings", icon: "gearshape") { SettingsView() }
                }
            }
        }
        .vantageRefresh { await reload(true) }
        .task { await reload(false) }
        .onReceive(timer) { _ in Task { await store.load() } }
    }

    private var perfValue: String {
        guard let sc = store.scorecard, sc.closed + sc.open > 0 else { return "No trades yet" }
        return Fmt.money(sc.pnl, signed: true)
    }

    private var perfCaption: String {
        guard let sc = store.scorecard, sc.closed + sc.open > 0 else { return accountText("Real money vs holding SPY") }
        return "vs SPY \(Fmt.money(sc.edge, signed: true))"
    }

    /// This month's realized P&L across the real accounts.
    private var journalValue: String {
        let m = journal.entries(log: []).filter { $0.account != "paper" && !$0.isOpen && ($0.day?.isSameMonth(as: Date()) ?? false) }
        return m.isEmpty ? "" : "\(Fmt.money(m.reduce(0) { $0 + $1.pnl }, signed: true)) this month"
    }

    private func reload(_ force: Bool) async {
        await store.load(force: force)
        await controls.load(force: force)
        await heat.load()
        if liveQ.doc == nil { await liveQ.load() }
        guard Refresh.due("me.aux", every: 120, force: force) else { return }
        await evidence.load(); await journal.load(); await health.load(); await claude.load();
        await SleevesStore.shared.load()
    }
}
