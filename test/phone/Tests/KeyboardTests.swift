import XCTest

/// The board in iPhone Safari with the real keyboard, which no desktop browser can stand in for.
final class KeyboardTests: XCTestCase {
  let safari = XCUIApplication(bundleIdentifier: "com.apple.mobilesafari")
  var field: XCUIElement { safari.webViews.textViews.firstMatch }

  override func setUp() {
    continueAfterFailure = false
    safari.launch()
    safari.open(URL(string: ProcessInfo.processInfo.environment["BOARD_URL"]!)!)
    XCTAssert(field.waitForExistence(timeout: 90), "the board did not open in Safari")
  }

  func check(_ moment: String) {
    let tabs = safari.webViews.buttons["@ben"].firstMatch.frame
    let keyboard = safari.keyboards.firstMatch.frame, gap = keyboard.minY - field.frame.maxY
    print("PHONE \(moment): tabs at \(Int(tabs.minY)), field \(Int(gap)) above the keyboard")
    XCTAssertGreaterThanOrEqual(tabs.minY, 0, "\(moment): the tabs left the screen")
    // Safari's own address bar and its row of arrows sit between the two.
    XCTAssert((0...150).contains(gap), "\(moment): the field is \(gap) from the keyboard")
  }

  /// Taps Send once typing's own slide of the keyboard, away and back, has ended: a tap during it misses.
  func send() {
    let button = safari.webViews.buttons["Send"].firstMatch, keyboard = safari.keyboards.firstMatch
    var last = CGRect.null
    let still = XCTNSPredicateExpectation(predicate: NSPredicate { _, _ in
      guard button.exists, keyboard.exists, keyboard.frame.minY < self.safari.frame.maxY - 100 else { last = .null; return false }
      defer { last = button.frame }
      return button.frame == last
    }, object: nil)
    XCTAssertEqual(XCTWaiter.wait(for: [still], timeout: 15), .completed, "Send never came to rest above the keyboard")
    button.tap()
    XCTAssert(button.waitForNonExistence(timeout: 5), "the text was still in the box after Send")
  }

  func drag(_ from: (Double, Double), _ to: (Double, Double)) {
    let page = safari.webViews.firstMatch
    page.coordinate(withNormalizedOffset: CGVector(dx: from.0, dy: from.1))
      .press(forDuration: 0.05, thenDragTo: page.coordinate(withNormalizedOffset: CGVector(dx: to.0, dy: to.1)))
    sleep(2)
  }

  func testASwipeOpensTheTabBeside() {
    let first = "the first room", other = "the other room"
    func shows(_ text: String) -> Bool {
      safari.webViews.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", text)).firstMatch.exists
    }
    XCTAssert(shows(first) && shows(other), "it did not open on @ben, which holds what is addressed to Ben in every room")
    let typing = safari.keyboards.firstMatch.exists
    drag((0.2, 0.4), (0.8, 0.42))
    XCTAssert(shows(first), "a swipe past the first tab left it")
    drag((0.8, 0.4), (0.2, 0.42))
    print("PHONE swiped left: first \(shows(first)), beside \(shows(other)); keyboard before \(typing), after \(safari.keyboards.firstMatch.exists)")
    XCTAssert(shows(other) && !shows(first), "a swipe left did not go from @ to the last room")
    XCTAssertEqual(safari.keyboards.firstMatch.exists, typing, "a swipe opened or closed the keyboard")
    drag((0.5, 0.3), (0.55, 0.6))
    XCTAssert(shows(other), "a pull down changed the room")
    drag((0.2, 0.4), (0.8, 0.42))
    print("PHONE swiped right: first \(shows(first)), beside \(shows(other))")
    XCTAssert(shows(first) && shows(other), "a swipe right did not go back")
  }

  func testFieldStaysAboveTheKeyboard() {
    field.tap()
    XCTAssert(safari.keyboards.firstMatch.waitForExistence(timeout: 10))
    sleep(2); check("tapped")
    field.typeText("hello from the phone test")
    send()
    sleep(3); check("sent")
    XCTAssert(safari.keyboards.firstMatch.exists, "Send closed the keyboard")
    XCTAssert(safari.webViews.staticTexts["hello from the phone test"].firstMatch.exists, "the message is not in the chat")
    let page = safari.webViews.firstMatch
    page.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.3))
      .press(forDuration: 0.05, thenDragTo: page.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.1)))
    sleep(2); check("pulled past the end")
  }

  func testATextBoxThatGrowsLeavesTheChatInPlace() {
    func message(_ n: Int) -> CGRect {
      safari.webViews.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "Message \(n),")).firstMatch.frame
    }
    let more = String(repeating: "more words to fill the box ", count: 5)
    safari.webViews.buttons["Rooms"].firstMatch.tap(); sleep(1)
    safari.webViews.descendants(matching: .any).matching(NSPredicate(format: "label BEGINSWITH '#team'")).firstMatch.tap(); sleep(2)
    if !safari.keyboards.firstMatch.exists { field.tap() }
    XCTAssert(safari.keyboards.firstMatch.waitForExistence(timeout: 10))
    sleep(2)
    // A room with unread messages opens at the first of them; sending one goes to the end.
    field.typeText("to the end"); send(); sleep(3)
    let short = field.frame, gap = short.minY - message(30).maxY
    field.typeText(more); sleep(1)
    let tall = field.frame, after = tall.minY - message(30).maxY
    print("PHONE typing at the end: box \(Int(short.height)) to \(Int(tall.height)), newest message \(Int(gap)) then \(Int(after)) above it")
    XCTAssertGreaterThan(tall.height, short.height + 30, "the box did not grow")
    XCTAssertEqual(after, gap, accuracy: 3, "the newest message moved behind the box")

    send(); sleep(3)
    print("PHONE sent the long one: box \(Int(field.frame.height)), holding \((field.value as? String ?? "").count) letters")
    XCTAssertEqual(field.frame.height, short.height, accuracy: 1, "the box did not shrink after Send")
    drag((0.5, 0.25), (0.5, 0.5))
    if !safari.keyboards.firstMatch.exists { field.tap(); sleep(2) }
    let page = safari.webViews.firstMatch.frame
    let read = (1...30).first { message($0).minY > page.minY + 100 && message($0).height > 0 }!
    let before = message(read).minY, small = field.frame.height
    field.typeText(more); sleep(1)
    print("PHONE typing scrolled back: box \(Int(small)) to \(Int(field.frame.height)), message \(read) at \(Int(before)) then \(Int(message(read).minY))")
    XCTAssertGreaterThan(field.frame.height, small + 30, "the box did not grow")
    XCTAssertEqual(message(read).minY, before, accuracy: 3, "what he was reading moved")
    send(); sleep(2)
  }
}
