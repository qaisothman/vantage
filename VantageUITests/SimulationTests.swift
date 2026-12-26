//
//  SimulationTests.swift
//
//  Opens every page and approves an order, on the simulated account.
//  Start the server first: python -m ibkr_bridge sim --app
//

import XCTest

final class SimulationTests: XCTestCase {
    private static let folds = ["market.more", "me.more"]
    /// Pages with a list that fills only after a closed trade or a question to Claude.
    private static let mayBeEmpty: Set = ["Performance vs SPY", "Trade journal"]
    @MainActor private lazy var app = XCUIApplication()

    override func setUp() { continueAfterFailure = true }

    @MainActor func testToday() throws {
        try launch(tab: "Today")
        visit(link("SIMULATED ACCOUNT"), "Account")
        visit(link("Check a trade"), "Check a trade")
        visit(link("All notifications"), "Inbox")
        visit(link("Day-close brief"), "Day-close brief")
    }

    @MainActor func testMarket() throws {
        try launch(tab: "Market")
        visit(["Levels & alerts", "News & Claude's brief", "Indicators & economy", "Option chain",
               "Earnings & events", "Status history"])
    }

    @MainActor func testIdeas() throws {
        try launch(tab: "Ideas")
        visit(app.buttons["idea.MSFT"].firstMatch, "Idea")
        visit(["Watch lists", "All chart reads"])
    }

    @MainActor func testMe() throws {
        try launch(tab: "Me")
        visit(["Strategies", "P&L so far", "The week by part", "Performance vs SPY", "Report card", "Total risk", "Protection",
               "Controls", "Trade journal", "Weekly review", "Claude", "System check", "Settings"])
    }

    @MainActor func testAChangeFromTheChatWaitsForTheTap() throws {
        try launch(tab: "Me")
        let row = app.buttons["page.Controls"]
        scroll(to: row)
        row.tap()
        let change = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH 'Raise new system positions'")).firstMatch
        guard change.waitForExistence(timeout: 20) else {
            throw XCTSkip("The change is already answered. Start the simulation again.")
        }
        picture("Waiting for your OK")
        app.buttons["OK"].firstMatch.tap()
        XCTAssert(change.waitForNonExistence(timeout: 30), "the change still waits after OK")
        XCTAssertFalse(app.staticTexts.containing(NSPredicate(format: "label CONTAINS 'not waiting'")).firstMatch.exists)
    }

    /// Last in the alphabet, so the other tests see the order before it is answered.
    @MainActor func testTheApprovedOrderIsFilled() throws {
        try launch(tab: "Orders")
        let approve = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Approve'")).firstMatch
        guard approve.waitForExistence(timeout: 30) else {
            throw XCTSkip("No order is waiting. Start the simulation again.")
        }
        scroll(to: approve)
        picture("Order")
        approve.tap()
        let send = app.buttons.matching(NSPredicate(format: "label ENDSWITH '& send'")).firstMatch
        XCTAssert(send.waitForExistence(timeout: 5))
        XCTAssert(app.staticTexts["Send this order to the simulated IBKR?"].exists)
        send.tap()
        let gap = app.buttons["simulation.move.gap"]                  // offered once IBKR filled the order
        XCTAssert(gap.waitForExistence(timeout: 60), "the order was not filled")
        picture("Bought")
        app.buttons["simulation.move.stop"].tap()                     // the stop sells the shares
        app.tabBars.buttons["Today"].tap()
        let account = link("SIMULATED ACCOUNT")
        XCTAssert(account.waitForExistence(timeout: 10))
        account.tap()
        XCTAssert(app.staticTexts["Closed today"].waitForExistence(timeout: 60), "the closed position is not in today's result")
        picture("Closed today")
    }

    // MARK: - Steps

    @MainActor private func launch(tab: String) throws {
        app.launchArguments = Self.folds.flatMap { ["-vantage.fold.\($0)", "YES"] }
        app.launch()
        let status = app.staticTexts["simulation.status"]
        let ready = NSPredicate(format: "label CONTAINS 'New York' OR label BEGINSWITH 'Simulation ended'")
        let isReady = XCTNSPredicateExpectation(predicate: ready, object: status)
        guard XCTWaiter.wait(for: [isReady], timeout: 40) == .completed else {
            throw XCTSkip("Start the simulation first: python -m ibkr_bridge sim --app")
        }
        app.tabBars.buttons[tab].tap()
        picture(tab)
    }

    @MainActor private func link(_ words: String) -> XCUIElement {
        app.buttons.matching(NSPredicate(format: "label CONTAINS %@", words)).firstMatch
    }

    @MainActor private func scroll(to element: XCUIElement) {
        for _ in 0..<14 where !element.isHittable {
            if element.exists, element.frame.minY < 150 { app.swipeDown(velocity: .slow) } else { app.swipeUp(velocity: .slow) }
        }
    }

    @MainActor private func visit(_ names: [String]) {
        for name in names { visit(app.buttons["page.\(name)"], name) }
    }

    /// Opens a page, checks that it has content, and goes back.
    @MainActor private func visit(_ row: XCUIElement, _ name: String) {
        scroll(to: row)
        guard row.isHittable else { return XCTFail("\(name): no such row") }
        row.tap()
        let back = app.navigationBars.buttons["BackButton"]
        guard back.waitForExistence(timeout: 10) else { return XCTFail("\(name) did not open") }
        let empty = app.staticTexts["page.empty"].firstMatch
        if !Self.mayBeEmpty.contains(name), !empty.waitForNonExistence(timeout: 5) {
            XCTFail("\(name) is empty: \(empty.label)")
        }
        picture(name)
        back.tap()
        XCTAssert(row.waitForExistence(timeout: 10), "\(name): no way back")
    }

    @MainActor private func picture(_ name: String) {
        let shot = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        shot.name = name
        shot.lifetime = .keepAlways
        add(shot)
    }
}
