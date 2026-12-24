import Foundation
import Ledger
import XCTest

final class ReceiptTests: XCTestCase {
  func testIdentity() throws {
    let expected = try XCTUnwrap(ProcessInfo.processInfo.environment["PECKISH_EXPECTED"])
    print("WITNESS " + Receipt().text)
    XCTAssertEqual(Receipt().text, "made by " + expected)
  }
}
