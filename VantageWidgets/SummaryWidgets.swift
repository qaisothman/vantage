//
//  SummaryWidgets.swift
//  VantageWidgets
//
//  Widgets built on one small server summary (RPC widget_summary, read with the per-device key the
//  app registers), so they don't depend on the app's 1-hour session token.
//   • Lock Screen: rectangular (status + next level + today), inline, circular (status letter).
//   • Home Screen: small / medium / large.
//  Monochrome; green / red / orange only for P&L, the market status and "needs you".
//

import WidgetKit
import SwiftUI
import AppIntents

// MARK: - Data

enum SummaryService {
    private static let url = "\(vantageServerURL)/rest/v1/rpc/widget_summary"
    private static let apiKey = vantageServerKey

    static func fetch() async -> WidgetSummary? {
        guard let key = UserDefaults(suiteName: vantageAppGroup)?.string(forKey: "widget_read_key"),
              let u = URL(string: url) else { return cached() }
        var r = URLRequest(url: u)
        r.httpMethod = "POST"
        r.setValue(apiKey, forHTTPHeaderField: "apikey")
        r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        r.httpBody = try? JSONSerialization.data(withJSONObject: ["p_key": key])
        r.timeoutInterval = 12
        guard let (data, resp) = try? await URLSession.shared.data(for: r),
              (resp as? HTTPURLResponse)?.statusCode == 200,
              let s = try? JSONDecoder().decode(WidgetSummary.self, from: data) else { return cached() }
        UserDefaults(suiteName: vantageAppGroup)?.set(data, forKey: "widget_summary_cache")
        return s
    }

    static func cached() -> WidgetSummary? {
        guard let d = UserDefaults(suiteName: vantageAppGroup)?.data(forKey: "widget_summary_cache") else { return nil }
        return try? JSONDecoder().decode(WidgetSummary.self, from: d)
    }
}

struct SummaryEntry: TimelineEntry {
    let date: Date
    let s: WidgetSummary?
}

struct SummaryProvider: TimelineProvider {
    func placeholder(in context: Context) -> SummaryEntry { SummaryEntry(date: Date(), s: nil) }
    func getSnapshot(in context: Context, completion: @escaping (SummaryEntry) -> Void) {
        if context.isPreview { completion(SummaryEntry(date: Date(), s: nil)); return }
        Task { completion(SummaryEntry(date: Date(), s: await SummaryService.fetch())) }
    }
    func getTimeline(in context: Context, completion: @escaping (Timeline<SummaryEntry>) -> Void) {
        Task {
            let s = await SummaryService.fetch()
            let open = ["regular", "pre", "after"].contains(s?.session ?? "")
            let next = Date().addingTimeInterval(open ? 15 * 60 : 60 * 60)
            completion(Timeline(entries: [SummaryEntry(date: Date(), s: s)], policy: .after(next)))
        }
    }
}

// MARK: - Skip from the widget

/// Skips a waiting real order right on the Home Screen (RPC widget_skip with the device's widget key). There is no
/// Approve here on purpose — approving shows the full order in the app first.
struct SkipOrderIntent: AppIntent {
    static var title: LocalizedStringResource = "Skip order"
    static var description = IntentDescription("Skip an order that waits for your tap.")
    @Parameter(title: "Order") var id: String
    init() {}
    init(id: String) { self.id = id }

    func perform() async throws -> some IntentResult {
        guard let key = UserDefaults(suiteName: vantageAppGroup)?.string(forKey: "widget_read_key"),
              let u = URL(string: "\(vantageServerURL)/rest/v1/rpc/widget_skip") else { return .result() }
        var r = URLRequest(url: u)
        r.httpMethod = "POST"
        r.setValue(vantageServerKey, forHTTPHeaderField: "apikey")
        r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        r.httpBody = try? JSONSerialization.data(withJSONObject: ["p_key": key, "p_id": id])
        r.timeoutInterval = 12
        _ = try? await URLSession.shared.data(for: r)
        _ = await SummaryService.fetch()          // refresh the cached summary so the row disappears
        return .result()
    }
}

struct WaitingOrdersRows: View {
    let orders: [WidgetSummary.Ord]
    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            Text("NEEDS YOUR TAP").font(.system(size: 9, weight: .heavy)).foregroundStyle(.orange)
            ForEach(orders, id: \.self) { o in
                HStack(spacing: 6) {
                    Link(destination: URL(string: "vantage://orders")!) {
                        VStack(alignment: .leading, spacing: 0) {
                            Text(o.symbol ?? "").font(.system(size: 12, weight: .bold)).foregroundStyle(.white)
                            Text(o.line ?? "").font(.system(size: 10)).foregroundStyle(.secondary).lineLimit(1)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    if let id = o.id {
                        Button(intent: SkipOrderIntent(id: id)) {
                            Text("Skip").font(.system(size: 11, weight: .bold))
                        }
                        .buttonStyle(.bordered).tint(.gray)
                    }
                }
            }
        }
    }
}

// MARK: - Helpers

private let green = Color(red: 0.24, green: 0.78, blue: 0.52)
private let red = Color(red: 0.93, green: 0.36, blue: 0.36)

func statusColor(_ s: String?) -> Color {
    switch (s ?? "").uppercased() {
    case "GO": return green
    case "WAIT", "SELLOFF": return .orange
    case "CRASH": return red
    default: return .secondary
    }
}
private func pnlColor(_ v: Double?) -> Color { guard let v, v != 0 else { return .secondary }; return v > 0 ? green : red }
private func money(_ v: Double?, signed: Bool = false) -> String {
    guard let v else { return "—" }
    let s = abs(v).formatted(.currency(code: "USD").precision(.fractionLength(0)))
    if signed { return (v >= 0 ? "+" : "−") + s }
    return v < 0 ? "−" + s : s
}
private func pct(_ v: Double?) -> String { v.map { String(format: "%+.2f%%", $0 * 100) } ?? "—" }

// MARK: - Lock Screen

struct VantageLockWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "VantageLock", provider: SummaryProvider()) { e in
            LockView(s: e.s).containerBackground(.clear, for: .widget)
        }
        .configurationDisplayName("Vantage · Lock Screen")
        .description("What needs you, the market status and your day.")
        .supportedFamilies([.accessoryRectangular, .accessoryInline, .accessoryCircular])
    }
}

struct LockView: View {
    @Environment(\.widgetFamily) var family
    let s: WidgetSummary?

    private var act: WidgetSummary.Todo.Action? { s?.todo?.action }
    private var allSet: Bool { (act?.tone ?? "green") == "green" }

    var body: some View {
        Group {
            switch family {
            case .accessoryInline:
                Label(act?.title ?? "Vantage", systemImage: toneIcon(act?.tone))
            case .accessoryCircular:
                ZStack {
                    AccessoryWidgetBackground()
                    VStack(spacing: 1) {
                        Image(systemName: toneIcon(act?.tone)).font(.system(size: 16, weight: .bold))
                        Text(circleText).font(.system(size: 10, weight: .heavy)).minimumScaleFactor(0.6)
                    }
                }
            default:
                VStack(alignment: .leading, spacing: 1) {
                    Label(act?.title ?? "Open Vantage once", systemImage: toneIcon(act?.tone))
                        .font(.system(size: 14, weight: .bold)).lineLimit(1).minimumScaleFactor(0.8)
                    if !allSet, let d = act?.detail, !d.isEmpty {
                        Text(d).font(.system(size: 12)).lineLimit(1).minimumScaleFactor(0.8)
                    }
                    if allSet {
                        Text("\(s?.state ?? "—") · \(money(s?.dayPnl, signed: true)) today").font(.system(size: 12))
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .widgetURL(URL(string: "vantage://\(act?.link ?? "today")"))
    }

    private var circleText: String {
        if let w = s?.waiting, w > 0 { return "\(w) tap" }
        return allSet ? (s?.state ?? "OK") : "!"
    }
}

func toneIcon(_ tone: String?) -> String {
    switch tone {
    case "red": return "exclamationmark.triangle.fill"
    case "orange": return "hand.tap.fill"
    default: return "checkmark.circle.fill"
    }
}

func toneColor(_ tone: String?) -> Color {
    switch tone {
    case "red": return red
    case "orange": return .orange
    default: return green
    }
}

// MARK: - Home Screen

struct VantageWidget: Widget {
    let kind: String = "VantageWidget"
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: SummaryProvider()) { e in
            HomeView(s: e.s).containerBackground(Color(red: 0.016, green: 0.016, blue: 0.02), for: .widget)
        }
        .configurationDisplayName("Vantage")
        .description("What needs you, the market status and your day.")
        .supportedFamilies([.systemSmall, .systemMedium, .systemLarge])
    }
}

struct HomeView: View {
    @Environment(\.widgetFamily) var family
    let s: WidgetSummary?

    private var act: WidgetSummary.Todo.Action? { s?.todo?.action }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top, spacing: 8) {
                Image(systemName: toneIcon(act?.tone)).font(.system(size: 15, weight: .bold)).foregroundStyle(toneColor(act?.tone))
                VStack(alignment: .leading, spacing: 1) {
                    Text(act?.title ?? "Open Vantage once").font(.system(size: 15, weight: .bold)).foregroundStyle(.white)
                        .lineLimit(2).minimumScaleFactor(0.8)
                    if let d = act?.detail, !d.isEmpty {
                        Text(d).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(2)
                    }
                }
            }
            if family == .systemSmall {
                Spacer(minLength: 0)
                Text(s?.state ?? "—").font(.system(size: 11, weight: .heavy)).foregroundStyle(statusColor(s?.state))
                Text("\(money(s?.dayPnl, signed: true)) today").font(.system(size: 11, weight: .bold)).foregroundStyle(pnlColor(s?.dayPnl))
            } else {
                Divider().overlay(Color.white.opacity(0.1))
                if let ords = s?.orders, !ords.isEmpty {
                    WaitingOrdersRows(orders: Array(ords.prefix(family == .systemLarge ? 3 : 1)))
                    if family == .systemMedium { Spacer(minLength: 0) }
                }
                if family == .systemLarge || (s?.orders ?? []).isEmpty {
                    Text("MARKET STATUS").font(.system(size: 9, weight: .heavy)).foregroundStyle(.secondary)
                    Text(s?.action ?? "No status yet.").font(.system(size: 12)).foregroundStyle(.white)
                        .lineLimit(family == .systemLarge ? 5 : 2)
                }
                Spacer(minLength: 0)
                HStack {
                    Text(s?.state ?? "—").font(.system(size: 11, weight: .heavy)).foregroundStyle(statusColor(s?.state))
                    Text(s?.todo?.session?.label ?? "").font(.system(size: 11)).foregroundStyle(.secondary)
                    Spacer()
                    Text(money(s?.netLiq)).font(.system(size: 11, weight: .semibold)).foregroundStyle(.white)
                    Text("\(money(s?.dayPnl, signed: true))").font(.system(size: 11, weight: .bold)).foregroundStyle(pnlColor(s?.dayPnl))
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .widgetURL(URL(string: "vantage://\(act?.link ?? "today")"))
    }
}
