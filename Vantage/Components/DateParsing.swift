//
//  DateParsing.swift
//  Vantage
//
//  Shared ISO / Postgres timestamp parsing with formatters built once. Never build formatters per call.
//

import Foundation

enum ISOParsers {
    static let frac: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter(); f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]; return f
    }()
    static let plain: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter(); f.formatOptions = [.withInternetDateTime]; return f
    }()
    static let pgFrac: DateFormatter = {
        let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd HH:mm:ss.SSSSSSxxx"; f.locale = Locale(identifier: "en_US_POSIX"); return f
    }()
    static let pg: DateFormatter = {
        let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd HH:mm:ssxxx"; f.locale = Locale(identifier: "en_US_POSIX"); return f
    }()
}

func parseISO(_ s: String) -> Date? {
    if let d = ISOParsers.frac.date(from: s) { return d }
    if let d = ISOParsers.plain.date(from: s) { return d }
    // Postgres "2026-07-24 14:31:00+00" fallback
    if let d = ISOParsers.pgFrac.date(from: s) { return d }
    return ISOParsers.pg.date(from: s)
}

