//
//  VantageWidgets.swift
//  VantageWidgets
//
//  Home Screen + Lock Screen widgets read the server summary (SummaryWidgets.swift); followed trades
//  show as Live Activities (TradeLiveActivity.swift).
//

import WidgetKit
import SwiftUI

@main
struct VantageWidgetBundle: WidgetBundle {
    var body: some Widget {
        VantageWidget()
        VantageLockWidget()
        TradeLiveActivity()
    }
}
