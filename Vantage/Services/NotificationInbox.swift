//
//  NotificationInbox.swift
//  Vantage
//
//  Every push the server sends is a row in Supabase `trade_notifications` (owner-only RLS).
//  This keeps the last 30 days for the in-app inbox, tracks read state, and holds the
//  notification a push tap asked to open (`openId`, set by AlertNotificationService).
//

import Foundation
import SwiftUI
import Combine
import Supabase

/// trade_notifications.action: {category ORDER|ORDERS|HOLDING, symbol, ...}
struct InboxAction: Decodable, Hashable {
    let category: String?
    let symbol: String?
}

struct InboxItem: Decodable, Identifiable, Hashable {
    let id: String
    let ticker: String?
    let notificationType: String?
    let kind: String?
    let book: String?              // "real" | "paper" | nil (market-wide / system)
    let title: String
    let body: String?
    let subtitle: String?
    let priority: String?
    var isRead: Bool?
    let createdAt: String
    let action: InboxAction?       // push buttons / where it leads (trade_notifications.action)

    enum CodingKeys: String, CodingKey {
        case id, ticker, kind, book, title, body, subtitle, priority, action
        case notificationType = "notification_type"
        case isRead = "is_read"
        case createdAt = "created_at"
    }

    /// Parsed once at decode time: badges read it on every redraw.
    let date: Date
    var read: Bool { isRead ?? false }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        ticker = try c.decodeIfPresent(String.self, forKey: .ticker)
        notificationType = try c.decodeIfPresent(String.self, forKey: .notificationType)
        kind = try c.decodeIfPresent(String.self, forKey: .kind)
        book = try c.decodeIfPresent(String.self, forKey: .book)
        title = try c.decode(String.self, forKey: .title)
        body = try c.decodeIfPresent(String.self, forKey: .body)
        subtitle = try c.decodeIfPresent(String.self, forKey: .subtitle)
        priority = try c.decodeIfPresent(String.self, forKey: .priority)
        isRead = try c.decodeIfPresent(Bool.self, forKey: .isRead)
        createdAt = try c.decode(String.self, forKey: .createdAt)
        action = try? c.decodeIfPresent(InboxAction.self, forKey: .action)
        date = parseISO(createdAt) ?? Date.distantPast
    }
    var isPaper: Bool { book == "paper" }

    /// Where it came from — server `kind`, else derived from the row (rows without `kind`).
    var category: InboxCategory {
        if let k = kind, let c = InboxCategory(rawValue: k) { return c }
        switch notificationType {
        case "bridge_proposal": return .orders
        case "bridge_offline": return .system
        case "bridge_evaluation": return .review
        default: break
        }
        let t = title, tk = (ticker ?? "").uppercased()
        if tk == "BRIEF" { return .brief }
        if tk == "KILL" { return .kill }
        if t.hasPrefix("Guard:") { return .guardAlert }
        if t.hasPrefix("IBKR login") { return .system }
        if ["MARKET", "SPY", "QQQ", "IWM", "VIX"].contains(tk) { return .market }
        return .other
    }
}

enum InboxCategory: String, CaseIterable, Identifiable {
    case market, orders, exits, brief, review, kill, system, other
    case guardAlert = "guard"
    var id: String { rawValue }

    var label: String {
        switch self {
        case .market: return "Market"
        case .guardAlert: return "Guard"
        case .orders: return "Orders"
        case .exits: return "Exits"
        case .brief: return "Daily brief"
        case .review: return "Review"
        case .kill: return "Kill switch"
        case .system: return "System"
        case .other: return "Other"
        }
    }

    var icon: String {
        switch self {
        case .market: return "waveform.path.ecg"
        case .guardAlert: return "shield.lefthalf.filled"
        case .orders: return "checkmark.seal"
        case .exits: return "flag.checkered"
        case .brief: return "doc.text"
        case .review: return "text.magnifyingglass"
        case .kill: return "power"
        case .system: return "gearshape"
        case .other: return "bell"
        }
    }

    var color: Color {
        switch self {
        // Colour = meaning only (red = danger, orange = needs you); everything else grey
        case .guardAlert, .kill: return .vantageRed
        case .orders: return .orange
        default: return .secondary
        }
    }

    /// Chips in the inbox (several categories share one chip).
    static let filters: [(String, [InboxCategory])] = [
        ("All", []), ("Market", [.market]), ("Guard", [.guardAlert, .kill]),
        ("Orders", [.orders, .exits]),
        ("Briefs", [.brief, .review]), ("System", [.system, .other]),
    ]
}

@MainActor
final class NotificationInbox: ObservableObject {
    static let shared = NotificationInbox()

    @Published private(set) var items: [InboxItem] = [] { didSet { recount() } }
    @Published private(set) var loading = false
    /// Unread counts per category (real / market only, last 3 days) — computed once per change, read by every badge.
    private(set) var unreadByCategory: [InboxCategory: Int] = [:]
    private(set) var unreadTotal = 0
    @Published var openId: String?          // set by a push tap -> ContentView shows that notification
    @Published var error: String?

    private let client = SupabaseConfig.client
    private var lastLoad = Date.distantPast

    /// Badge: unread from the last 3 days only (older alerts are history, not news). Paper never badges.
    var unread: Int { unreadTotal }

    private func recount() {
        let cutoff = Date().addingTimeInterval(-3 * 86400)
        var by: [InboxCategory: Int] = [:]
        var total = 0
        for it in items where !it.read && !it.isPaper && it.date > cutoff {
            by[it.category, default: 0] += 1
            total += 1
        }
        unreadByCategory = by
        unreadTotal = total
    }

    func item(_ id: String) -> InboxItem? { items.first { $0.id == id } }

    private static let columns = "id,ticker,notification_type,kind,book,title,body,subtitle,priority,is_read,created_at,action"
    private static let maxRows = 500
    private var lastReadSync = Date()

    /// A refresh asks only for rows newer than the newest one shown, to keep Supabase traffic low; read marks made on
    /// the other device come in every 15 min (ids + read flag only). The full list loads when the inbox is empty or on
    /// `full` (pull to refresh).
    func load(force: Bool = false, full: Bool = false) async {
        guard force || Date().timeIntervalSince(lastLoad) > 20 else { return }
        lastLoad = Date()
        if full || items.isEmpty {
            await loadAll()
        } else {
            await loadNew()
            if Date().timeIntervalSince(lastReadSync) > 15 * 60 { await syncRead() }
        }
    }

    private func loadAll() async {
        loading = true
        defer { loading = false }
        let cutoff = ISOParsers.plain.string(from: Date().addingTimeInterval(-30 * 86400))
        do {
            let rows: [InboxItem] = try await client.from("trade_notifications")
                .select(Self.columns)
                .gte("created_at", value: cutoff)
                .order("created_at", ascending: false)
                .limit(Self.maxRows)
                .execute().value
            if rows != items { items = rows }          // no redraw when nothing changed
            lastReadSync = Date()
            if error != nil { error = nil }
        } catch {
            self.error = error.localizedDescription
        }
    }

    /// Rows created since the newest one shown (1 s overlap; known ids are dropped).
    private func loadNew() async {
        guard let newest = items.map(\.date).max(), newest > .distantPast else { await loadAll(); return }
        let since = ISOParsers.frac.string(from: newest.addingTimeInterval(-1))
        let batch = 200
        do {
            let rows: [InboxItem] = try await client.from("trade_notifications")
                .select(Self.columns)
                .gte("created_at", value: since)
                .order("created_at", ascending: false)
                .limit(batch)
                .execute().value
            if rows.count >= batch { await loadAll(); return }       // a long gap: start over
            let known = Set(items.map(\.id))
            let fresh = rows.filter { !known.contains($0.id) }
            if !fresh.isEmpty {
                var next = fresh + items
                next.sort { $0.date > $1.date }
                if next.count > Self.maxRows { next = Array(next.prefix(Self.maxRows)) }
                items = next
            }
            if error != nil { error = nil }
        } catch {
            self.error = error.localizedDescription
        }
    }

    private struct ReadRow: Decodable {
        let id: String
        let isRead: Bool?
        enum CodingKeys: String, CodingKey { case id; case isRead = "is_read" }
    }

    /// Read marks set on the other device (Mac vs iPhone): ids + flag only, not the full rows.
    private func syncRead() async {
        lastReadSync = Date()
        guard let oldest = items.map(\.date).filter({ $0 > .distantPast }).min() else { return }
        let rows: [ReadRow]? = try? await client.from("trade_notifications")
            .select("id,is_read")
            .gte("created_at", value: ISOParsers.frac.string(from: oldest.addingTimeInterval(-1)))
            .eq("is_read", value: true)
            .limit(Self.maxRows)
            .execute().value
        guard let rows, !rows.isEmpty else { return }
        let readIds = Set(rows.map(\.id))
        guard items.contains(where: { !$0.read && readIds.contains($0.id) }) else { return }
        var copy = items
        for i in copy.indices where !copy[i].read && readIds.contains(copy[i].id) { copy[i].isRead = true }
        items = copy                                   // one change, one redraw
    }

    /// Fetch one row directly (a push can arrive before the list refreshes).
    func fetch(_ id: String) async -> InboxItem? {
        if let i = item(id) { return i }
        let rows: [InboxItem]? = try? await client.from("trade_notifications")
            .select("id,ticker,notification_type,kind,book,title,body,subtitle,priority,is_read,created_at,action")
            .eq("id", value: id).limit(1).execute().value
        if let r = rows?.first {
            if let i = item(id) { return i }           // a list load landed meanwhile: no duplicate row
            items.insert(r, at: 0)
            return r
        }
        return nil
    }

    func markRead(_ id: String) {
        guard let i = items.firstIndex(where: { $0.id == id }), !items[i].read else { return }
        items[i].isRead = true
        Task { try? await client.from("trade_notifications").update(["is_read": true]).eq("id", value: id).execute() }
    }

    /// Mark read even when the row isn't loaded yet (a push tapped on a cold start).
    /// Unread real/market items of these categories from the last 3 days (badges on tabs, tiles, sections).
    func unread(_ cats: [InboxCategory]) -> Int {
        cats.reduce(0) { $0 + (unreadByCategory[$1] ?? 0) }
    }

    /// Opening the page a badge points to counts as seeing those alerts.
    func markRead(_ cats: [InboxCategory]) {
        let ids = items.filter { !$0.read && cats.contains($0.category) }.map(\.id)
        guard !ids.isEmpty else { return }
        let idSet = Set(ids)
        var copy = items
        for i in copy.indices where idSet.contains(copy[i].id) { copy[i].isRead = true }
        items = copy                                  // one change, one redraw
        Task {
            for chunk in stride(from: 0, to: ids.count, by: 100).map({ Array(ids[$0..<min($0 + 100, ids.count)]) }) {
                try? await client.from("trade_notifications").update(["is_read": true]).in("id", values: chunk).execute()
            }
        }
    }

    func markAllRead() {
        let ids = items.filter { !$0.read }.map(\.id)
        guard !ids.isEmpty else { return }
        var copy = items
        for i in copy.indices { copy[i].isRead = true }
        items = copy
        Task {
            for chunk in stride(from: 0, to: ids.count, by: 100).map({ Array(ids[$0..<min($0 + 100, ids.count)]) }) {
                try? await client.from("trade_notifications").update(["is_read": true]).in("id", values: chunk).execute()
            }
        }
    }
}

extension Notification.Name {
    /// userInfo["tab"] = Int — switch the main tab (e.g. from a notification's "Open" button)
    static let openTab = Notification.Name("openTab")
}
