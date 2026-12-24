import Foundation

@main
enum RetentionCheck {
  static func main() {
    let gib = UInt64(1 << 30)
    let policy = CodevisorRetention(keep: 4, reserve: 16 * gib)
    precondition(policy.low == 12 * gib)
    precondition(CodevisorRetention(keep: 1, reserve: 8 * gib).low == 6 * gib)
    precondition(CodevisorRetention(keep: 1, reserve: 0).low == 0)
    precondition(CodevisorRetention(keep: 2, reserve: 64 * gib).low == 60 * gib)

    func victim(
      _ owners: [String], _ available: UInt64, _ allocating: Bool,
      _ busy: Set<String> = []
    ) -> Int? {
      policy.victim(owners: owners, free: available, allocating: allocating) { busy.contains($0) }
    }
    let newest = "latest"
    let other = "older"
    let pair = [newest, other]
    precondition(victim([], 0, true) == nil)
    precondition(victim(pair, 16 * gib, true) == nil)
    precondition(victim(pair, 16 * gib - 1, false) == 1)
    precondition(victim([newest], 16 * gib - 1, false) == nil)
    precondition(victim([newest], 16 * gib - 1, true) == 0)
    precondition(victim(pair, 13 * gib, true, [other]) == 0)
    precondition(victim(pair, 13 * gib, false, [other]) == nil)
    precondition(victim(pair, 12 * gib, true, Set(pair)) == nil)
    precondition(victim(pair, 12 * gib - 1, true, Set(pair)) == 1)
    precondition(victim(pair, 12 * gib - 1, false, [other]) == 0)
    precondition(victim(pair, 0, false, Set(pair)) == 1)
    precondition(victim(pair + ["c", "d"], 50 * gib, false, ["c", "d"]) == 1)
    precondition(victim(pair + ["c", "d"], 50 * gib, false, Set(pair + ["c", "d"])) == 3)

    // Every reclamation step must progress when over count or critically
    // low, and it must stop as soon as the previously selected work fits.
    var cases = 0
    for keep in 1...6 {
      for n in 0...6 {
        for mask in 0..<(1 << n) {
          for allocating in [false, true] {
            for free in [0, 11, 12, 15, 16, 17] {
              let test = CodevisorRetention(keep: keep, reserve: 16 * gib)
              let owners = (0..<n).map { String($0) }
              func busy(_ s: String) -> Bool { (mask & (1 << Int(s)!)) != 0 }
              let index = test.victim(
                owners: owners, free: UInt64(free) * gib,
                allocating: allocating, requested: busy)
              let required = n >= keep || free < 12
              if let index {
                precondition(owners.indices.contains(index))
                if !required {
                  precondition(free < 16 && (allocating || index > 0) && !busy(owners[index]))
                }
                if busy(owners[index]) {
                  precondition(required && owners.allSatisfy(busy))
                }
              } else {
                precondition(n == 0 || !required)
              }
              cases += 1
            }
          }
        }
      }
    }
    print(
      "✓ Checked \(cases) retention cases, including queue priority, count limits and low space.")
  }
}
