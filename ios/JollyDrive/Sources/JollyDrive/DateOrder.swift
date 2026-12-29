import Foundation

/// Shadow Foundation's `@backDeployed(before: iOS 27.2)` `Date >=` / `<=`
/// inside the `JollyDrive` module as well so binaries built with SDK 27.2+
/// never emit weak-imports that crash on early iOS 27.2 betas.
extension Date {
    static func >= (lhs: Date, rhs: Date) -> Bool { !(lhs < rhs) }
    static func <= (lhs: Date, rhs: Date) -> Bool { !(rhs < lhs) }
}
