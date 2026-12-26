//
//  DesignSystem.swift
//  Vantage
//

import SwiftUI

// MARK: - Cross-platform helpers

#if os(macOS)
enum UIKeyboardType { case decimalPad, numberPad, emailAddress, `default` }
enum NavBarTitleDisplayMode { case inline, large, automatic }
extension View {
    func keyboardType(_ type: UIKeyboardType) -> some View { self }
    func navigationBarTitleDisplayMode(_ mode: NavBarTitleDisplayMode) -> some View { self }
}
#endif

extension View {
    /// Ticker entry: all caps, no autocorrect (iOS); plain field on the Mac.
    func tickerInput() -> some View {
        #if os(iOS)
        self.textInputAutocapitalization(.characters).autocorrectionDisabled()
        #else
        self.autocorrectionDisabled()
        #endif
    }
}

// MARK: - Readable text helpers (use instead of showing raw server strings)

private let occRegex = try! NSRegularExpression(pattern: "\\b([A-Z]{1,6})\\s?(\\d{2})(\\d{2})(\\d{2})([CP])(\\d{8})\\b")
private let monthNames = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]

/// "QQQ261218P00600000" -> "QQQ 18 Dec 600P", anywhere inside a text.
func prettyContracts(_ text: String) -> String {
    let ns = text as NSString
    var out = text
    for m in occRegex.matches(in: text, range: NSRange(location: 0, length: ns.length)).reversed() {
        let sym = ns.substring(with: m.range(at: 1))
        let mo = Int(ns.substring(with: m.range(at: 3))) ?? 1
        let day = Int(ns.substring(with: m.range(at: 4))) ?? 1
        let right = ns.substring(with: m.range(at: 5))
        let k = (Double(ns.substring(with: m.range(at: 6))) ?? 0) / 1000
        let ks = k.truncatingRemainder(dividingBy: 1) == 0 ? String(Int(k)) : String(format: "%.1f", k)
        let label = "\(sym) \(day) \(monthNames[max(0, min(11, mo - 1))]) \(ks)\(right)"
        out = (out as NSString).replacingCharacters(in: m.range, with: label)
    }
    // The server's position keys read "SPY 20261218 700C" (liveview / greeks) -> "SPY 18 Dec 700C"
    let ns2 = out as NSString
    for m in keyRegex.matches(in: out, range: NSRange(location: 0, length: ns2.length)).reversed() {
        let mo = Int(ns2.substring(with: m.range(at: 3))) ?? 1
        let day = Int(ns2.substring(with: m.range(at: 4))) ?? 1
        let label = "\(ns2.substring(with: m.range(at: 1))) \(day) \(monthNames[max(0, min(11, mo - 1))]) \(ns2.substring(with: m.range(at: 5)))"
        out = (out as NSString).replacingCharacters(in: m.range, with: label)
    }
    return out
}
private let keyRegex = try! NSRegularExpression(pattern: "\\b([A-Z]{1,6}) (20\\d\\d)(\\d\\d)(\\d\\d) (\\d+(?:\\.\\d+)?[CP])\\b")

/// Server timestamp (ISO, any offset) -> "Oct 20 · 09:58" in the user's time zone; "" if unparseable.
func shortStamp(_ iso: String?) -> String {
    guard let d = parseStamp(iso) else { return "" }
    return Calendar.current.isDateInToday(d) ? d.formatted(date: .omitted, time: .shortened)
        : d.formatted(.dateTime.month(.abbreviated).day()) + " · " + d.formatted(date: .omitted, time: .shortened)
}

/// Server timestamp (ISO, any offset, with or without seconds) -> Date.
func parseStamp(_ iso: String?) -> Date? {
    guard let iso else { return nil }
    let f = ISO8601DateFormatter()
    var d: Date?
    for opts: ISO8601DateFormatter.Options in [[.withInternetDateTime, .withFractionalSeconds], [.withInternetDateTime]] {
        f.formatOptions = opts
        if let x = f.date(from: iso) { d = x; break }
    }
    if d == nil {                                   // "2026-10-20 13:58+00:00" / "2026-10-20T13:58+00:00"
        let g = DateFormatter(); g.locale = Locale(identifier: "en_US_POSIX")
        for fmt in ["yyyy-MM-dd HH:mmXXXXX", "yyyy-MM-dd'T'HH:mmXXXXX", "yyyy-MM-dd HH:mm:ssXXXXX", "yyyy-MM-dd"] {
            g.dateFormat = fmt
            if let x = g.date(from: iso) { d = x; break }
        }
    }
    return d
}

extension View {
    /// Keeps content at a readable width on the Mac (full width on iPhone).
    func readableWidth(_ max: CGFloat = 1040) -> some View {
        #if os(macOS)
        self.frame(maxWidth: max).frame(maxWidth: .infinity)
        #else
        self
        #endif
    }

    /// Pull to refresh on iPhone; on the Mac (no pull gesture) a toolbar refresh button + ⌘R.
    func vantageRefresh(_ action: @escaping @Sendable () async -> Void) -> some View {
        #if os(macOS)
        self.toolbar { ToolbarItem(placement: .primaryAction) { MacRefreshButton(action: action) } }
        #else
        self.refreshable(action: action)
        #endif
    }
}

#if os(macOS)
private struct MacRefreshButton: View {
    let action: @Sendable () async -> Void
    @State private var busy = false
    var body: some View {
        Button {
            guard !busy else { return }
            busy = true
            Task { await action(); busy = false }
        } label: {
            if busy { ProgressView().controlSize(.small) } else { Image(systemName: "arrow.clockwise") }
        }
        .keyboardShortcut("r", modifiers: .command)
        .help("Refresh (⌘R)")
    }
}
#endif

// MARK: - Colors (true black canvas, green / red accents)

extension Color {
    /// Near-black app canvas. Not pure #000, so OLED smearing and border contrast stay controllable.
    static let vantageBg = Color(red: 0.016, green: 0.016, blue: 0.02)      // ≈ #040405
    /// Card surface: one step above the canvas
    static let vantageCard = Color(red: 0.055, green: 0.055, blue: 0.066)   // ≈ #0E0E11
    /// Hairline card border
    static let vantageBorder = Color.white.opacity(0.06)
    /// Muted mint / soft red, readable on true black
    static let vantageGreen = Color(red: 0.24, green: 0.78, blue: 0.52)     // ≈ #3DC785
    static let vantageRed = Color(red: 0.93, green: 0.36, blue: 0.36)       // ≈ #ED5C5C

    static let profit = Color.vantageGreen
    static let loss = Color.vantageRed
    static let scratch = Color.gray
    static let warning = Color.orange

    static func pnlColor(_ value: Double) -> Color {
        if value > 5 { return .profit }
        if value < -5 { return .loss }
        return .scratch
    }
}

// MARK: - P&L Formatting

struct PnLFormatter {
    static func currency(_ value: Double) -> String {
        let formatted = abs(value).formatted(.currency(code: "USD").precision(.fractionLength(2)))
        if value >= 0 {
            return "+\(formatted)"
        } else {
            return "-\(formatted)"
        }
    }

    static func currencyShort(_ value: Double) -> String {
        let abs = abs(value)
        let sign = value >= 0 ? "+" : "-"
        // Whole dollars from $10 up: cents don't fit in a calendar cell
        if abs >= 10_000 { return "\(sign)$\(String(format: "%.0fK", abs / 1000))" }
        if abs >= 10 { return "\(sign)$\(String(format: "%.0f", abs))" }
        return "\(sign)$\(String(format: "%.2f", abs))"
    }

    static func percent(_ value: Double) -> String {
        let sign = value >= 0 ? "+" : ""
        return "\(sign)\(String(format: "%.1f", value))%"
    }
}

// MARK: - Date Helpers

extension Date {
    var startOfDay: Date {
        Calendar.current.startOfDay(for: self)
    }

    var startOfMonth: Date {
        let comps = Calendar.current.dateComponents([.year, .month], from: self)
        return Calendar.current.date(from: comps) ?? self
    }

    var endOfMonth: Date {
        guard let next = Calendar.current.date(byAdding: .month, value: 1, to: startOfMonth) else { return self }
        return Calendar.current.date(byAdding: .day, value: -1, to: next) ?? self
    }

    var monthYearString: String {
        formatted(.dateTime.month(.wide).year())
    }

    var shortDate: String {
        formatted(.dateTime.month(.abbreviated).day())
    }

    var dayNumber: Int {
        Calendar.current.component(.day, from: self)
    }

    func isSameDay(as other: Date) -> Bool {
        Calendar.current.isDate(self, inSameDayAs: other)
    }

    func isSameMonth(as other: Date) -> Bool {
        let cal = Calendar.current
        return cal.component(.year, from: self) == cal.component(.year, from: other)
            && cal.component(.month, from: self) == cal.component(.month, from: other)
    }
}

// MARK: - Calendar Helpers

struct CalendarHelper {
    static let calendar = Calendar.current

    /// All dates in the month grid (includes leading days from previous month for alignment)
    static func daysInMonthGrid(for date: Date) -> [Date?] {
        let start = date.startOfMonth
        let weekday = calendar.component(.weekday, from: start) // 1 = Sunday
        let leadingBlanks = weekday - 1

        let range = calendar.range(of: .day, in: .month, for: start)!
        let daysInMonth = range.count

        var grid: [Date?] = Array(repeating: nil, count: leadingBlanks)
        for day in 0..<daysInMonth {
            if let d = calendar.date(byAdding: .day, value: day, to: start) {
                grid.append(d)
            }
        }
        // Pad to fill last row
        while grid.count % 7 != 0 {
            grid.append(nil)
        }
        return grid
    }
}
